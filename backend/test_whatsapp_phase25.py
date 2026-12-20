"""
test_whatsapp_phase25.py — Unit and Integration Tests for Phase 2.5 Background Worker

Tests:
1. Worker pickup of pending messages ('received' -> 'processed').
2. Application restart recovery: messages left in 'received' state are picked up.
3. Concurrent workers: race conditions prevented via atomic acquisition.
4. Stale 'processing' message recovery after simulated worker crashes.
5. Bounded retry policy: messages exceeding MAX_RETRIES transition permanently to 'failed'.
6. Clean shutdown behavior: worker halts batch processing when shutdown requested.
7. Scheduler registration and job deduplication: no duplicate scheduler jobs or instances.
8. Tenant authorization gates preserved in background worker.
9. Failure logging safety: no secrets or customer message text exposed.
"""

import unittest
import os
import sys
import logging
from datetime import date, datetime, timedelta
from typing import Optional, List
from concurrent.futures import ThreadPoolExecutor, as_completed

_backend_dir = os.path.dirname(os.path.abspath(__file__))
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from apscheduler.schedulers.background import BackgroundScheduler

import models
import whatsapp_processor
from whatsapp_processor import InboundMessageStatus, InboundResolutionStatus
import whatsapp_worker
from whatsapp_worker import (
    WORKER_JOB_ID,
    MAX_RETRIES,
    STALE_PROCESSING_THRESHOLD_SECONDS,
    recover_stale_processing_messages,
    fetch_pending_message_ids,
    process_pending_batch,
    register_worker_job,
    request_shutdown,
    reset_shutdown,
    is_shutdown_requested
)


class BasePhase25TestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool
        )
        models.Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()
        reset_shutdown()

    def tearDown(self):
        reset_shutdown()
        self.db.close()
        models.Base.metadata.drop_all(bind=self.engine)

    def _create_active_gym(self, name="Alpha Gym") -> models.Gym:
        gym = models.Gym(
            name=name,
            owner_name="Alice Owner",
            phone="919999999999",
            subscription_status="active",
            subscription_end=date.today() + timedelta(days=30)
        )
        self.db.add(gym)
        self.db.commit()
        self.db.refresh(gym)
        return gym

    def _create_active_member(self, gym_id: int, name="Bob Member", phone="919876543210") -> models.Member:
        member = models.Member(
            gym_id=gym_id,
            full_name=name,
            phone=phone,
            is_active=True
        )
        self.db.add(member)
        self.db.commit()
        self.db.refresh(member)
        return member

    def _create_inbound_message(
        self,
        message_id: str,
        phone: str = "919876543210",
        gym_id: Optional[int] = None,
        resolution_status: str = "resolved",
        status: str = "received",
        retry_count: int = 0,
        text_body: str = "Hello",
        received_at: Optional[datetime] = None,
        processed_at: Optional[datetime] = None
    ) -> models.InboundWebhookMessage:
        msg = models.InboundWebhookMessage(
            message_id=message_id,
            sender_phone=phone,
            phone_number_id="12345",
            message_type="text",
            text_body=text_body,
            status=status,
            gym_id=gym_id,
            resolution_status=resolution_status,
            resolution_method="PHONE" if resolution_status == "resolved" else "UNRESOLVED",
            retry_count=retry_count,
            received_at=received_at or datetime.utcnow(),
            processed_at=processed_at
        )
        self.db.add(msg)
        self.db.commit()
        self.db.refresh(msg)
        return msg


class TestWorkerPickup(BasePhase25TestCase):
    """Verifies worker picks up newly received messages and batch ordering."""

    def test_worker_picks_up_and_processes_pending_message(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        msg = self._create_inbound_message("wamid.worker_pickup_1", phone=member.phone, gym_id=gym.id)

        results = process_pending_batch(self.db)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, InboundMessageStatus.PROCESSED)
        self.assertEqual(results[0].message_id, "wamid.worker_pickup_1")

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.worker_pickup_1").first()
        self.assertEqual(rec.status, InboundMessageStatus.PROCESSED)
        self.assertIsNotNone(rec.processed_at)

    def test_worker_respects_batch_size(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        for i in range(5):
            self._create_inbound_message(
                f"wamid.batch_msg_{i}",
                phone=member.phone,
                gym_id=gym.id,
                received_at=datetime.utcnow() + timedelta(seconds=i)
            )

        # Process with batch_size=2
        results = process_pending_batch(self.db, batch_size=2)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].message_id, "wamid.batch_msg_0")
        self.assertEqual(results[1].message_id, "wamid.batch_msg_1")

        # 3 messages remain in received
        remaining = self.db.query(models.InboundWebhookMessage).filter_by(status=InboundMessageStatus.RECEIVED).count()
        self.assertEqual(remaining, 3)

    def test_run_worker_cycle_executes_successfully(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        self._create_inbound_message("wamid.cycle_test_1", phone=member.phone, gym_id=gym.id)

        import database
        orig_session_local = database.SessionLocal
        database.SessionLocal = self.Session
        try:
            whatsapp_worker.run_worker_cycle()
        finally:
            database.SessionLocal = orig_session_local

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.cycle_test_1").first()
        self.assertEqual(rec.status, InboundMessageStatus.PROCESSED)


class TestRestartRecovery(BasePhase25TestCase):
    """Verifies that messages left in 'received' across an application restart are picked up."""

    def test_messages_left_in_received_state_picked_up_after_restart(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        # Simulate messages stored prior to app shutdown
        t0 = datetime.utcnow() - timedelta(minutes=10)
        self._create_inbound_message("wamid.pre_restart_1", phone=member.phone, gym_id=gym.id, received_at=t0)
        self._create_inbound_message("wamid.pre_restart_2", phone=member.phone, gym_id=gym.id, received_at=t0 + timedelta(seconds=5))

        # "New worker starts up" — processes pending batch
        results = process_pending_batch(self.db)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.status == InboundMessageStatus.PROCESSED for r in results))

        rec1 = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.pre_restart_1").first()
        rec2 = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.pre_restart_2").first()
        self.assertEqual(rec1.status, InboundMessageStatus.PROCESSED)
        self.assertEqual(rec2.status, InboundMessageStatus.PROCESSED)


class TestStaleProcessingRecovery(BasePhase25TestCase):
    """Verifies recovery of messages stuck in 'processing' state when workers crash."""

    def test_stale_processing_recovered_to_received_with_incremented_retry(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        # Simulate message stuck in 'processing' from a crashed worker 10 minutes ago
        crashed_time = datetime.utcnow() - timedelta(minutes=10)
        self._create_inbound_message(
            "wamid.crashed_worker_1",
            phone=member.phone,
            gym_id=gym.id,
            status=InboundMessageStatus.PROCESSING,
            retry_count=0,
            received_at=crashed_time,
            processed_at=crashed_time
        )

        recovered = recover_stale_processing_messages(self.db, threshold_seconds=60)
        self.assertEqual(recovered, 1)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.crashed_worker_1").first()
        self.assertEqual(rec.status, InboundMessageStatus.RECEIVED)
        self.assertEqual(rec.retry_count, 1)
        self.assertIn("Recovered from stale 'processing' state", rec.error_message)

    def test_non_stale_processing_message_not_recovered(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        # Message that just started processing 2 seconds ago (not stale)
        fresh_time = datetime.utcnow() - timedelta(seconds=2)
        self._create_inbound_message(
            "wamid.fresh_processing_1",
            phone=member.phone,
            gym_id=gym.id,
            status=InboundMessageStatus.PROCESSING,
            retry_count=0,
            received_at=fresh_time,
            processed_at=fresh_time
        )

        recovered = recover_stale_processing_messages(self.db, threshold_seconds=300)
        self.assertEqual(recovered, 0)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.fresh_processing_1").first()
        self.assertEqual(rec.status, InboundMessageStatus.PROCESSING)


class TestBoundedRetryPolicy(BasePhase25TestCase):
    """Verifies bounded retry limits: messages do not retry indefinitely."""

    def test_exceeded_retries_transition_permanently_to_failed(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        # Message that has already reached MAX_RETRIES (3) and is stale again
        crashed_time = datetime.utcnow() - timedelta(minutes=10)
        self._create_inbound_message(
            "wamid.max_retries_exceeded",
            phone=member.phone,
            gym_id=gym.id,
            status=InboundMessageStatus.PROCESSING,
            retry_count=3,
            received_at=crashed_time,
            processed_at=crashed_time
        )

        recovered = recover_stale_processing_messages(self.db, threshold_seconds=60, max_retries=3)
        # Should NOT be recovered to 'received'
        self.assertEqual(recovered, 0)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.max_retries_exceeded").first()
        self.assertEqual(rec.status, InboundMessageStatus.FAILED)
        self.assertIn("Permanently failed after 3 retries", rec.error_message)

    def test_recovered_message_processed_on_next_worker_cycle(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        crashed_time = datetime.utcnow() - timedelta(minutes=10)
        self._create_inbound_message(
            "wamid.recover_then_process",
            phone=member.phone,
            gym_id=gym.id,
            status=InboundMessageStatus.PROCESSING,
            retry_count=1,
            received_at=crashed_time,
            processed_at=crashed_time
        )

        # process_pending_batch automatically runs recovery first, then processes
        results = process_pending_batch(self.db, stale_threshold_seconds=60)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, InboundMessageStatus.PROCESSED)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.recover_then_process").first()
        self.assertEqual(rec.status, InboundMessageStatus.PROCESSED)
        self.assertEqual(rec.retry_count, 2)

    def test_retry_failed_message_success_when_under_limit(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        msg = self._create_inbound_message(
            "wamid.failed_retry_ok",
            phone=member.phone,
            gym_id=gym.id,
            status=InboundMessageStatus.FAILED,
            retry_count=1
        )

        ok = whatsapp_worker.retry_failed_message(self.db, "wamid.failed_retry_ok", max_retries=3)
        self.assertTrue(ok)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.failed_retry_ok").first()
        self.assertEqual(rec.status, InboundMessageStatus.RECEIVED)

    def test_retry_failed_message_rejected_when_max_retries_reached(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        msg = self._create_inbound_message(
            "wamid.failed_retry_blocked",
            phone=member.phone,
            gym_id=gym.id,
            status=InboundMessageStatus.FAILED,
            retry_count=3
        )

        ok = whatsapp_worker.retry_failed_message(self.db, "wamid.failed_retry_blocked", max_retries=3)
        self.assertFalse(ok)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.failed_retry_blocked").first()
        self.assertEqual(rec.status, InboundMessageStatus.FAILED)


class TestConcurrentWorkers(unittest.TestCase):
    """Verifies that concurrent workers do not double-process messages."""

    def test_concurrent_worker_batches_claim_each_message_once(self):
        import tempfile
        temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(temp_dir, "concurrent_workers_test.db")
        concurrent_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False, "timeout": 30.0}
        )
        models.Base.metadata.create_all(bind=concurrent_engine)
        ConcurrentSession = sessionmaker(autocommit=False, autoflush=False, bind=concurrent_engine)

        init_session = ConcurrentSession()
        try:
            gym = models.Gym(
                name="Race Gym",
                owner_name="Alice Owner",
                phone="919999999999",
                subscription_status="active",
                subscription_end=date.today() + timedelta(days=30)
            )
            init_session.add(gym)
            init_session.commit()
            init_session.refresh(gym)

            member = models.Member(
                gym_id=gym.id,
                full_name="Bob Member",
                phone="919876543210",
                is_active=True
            )
            init_session.add(member)
            init_session.commit()

            # Create 10 pending messages
            for i in range(10):
                msg = models.InboundWebhookMessage(
                    message_id=f"wamid.worker_race_{i}",
                    sender_phone=member.phone,
                    phone_number_id="12345",
                    message_type="text",
                    text_body="Test",
                    status="received",
                    gym_id=gym.id,
                    resolution_status="resolved",
                    resolution_method="PHONE"
                )
                init_session.add(msg)
            init_session.commit()
        finally:
            init_session.close()

        action_counter = {"count": 0}

        def worker_task(worker_id):
            session = ConcurrentSession()
            try:
                def custom_action(db, msg):
                    action_counter["count"] += 1
                    return f"worker_{worker_id}_handled"

                res = process_pending_batch(session, action_handler=custom_action, batch_size=10)
                return res
            finally:
                session.close()

        # Run 4 concurrent workers trying to process the same 10 messages
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(worker_task, i) for i in range(4)]
            all_results = [f.result() for f in as_completed(futures)]

        # Across all workers, exactly 10 actions should have executed
        self.assertEqual(action_counter["count"], 10)

        # In DB, all 10 messages are processed, none failed
        verify_session = ConcurrentSession()
        try:
            processed_count = verify_session.query(models.InboundWebhookMessage).filter_by(
                status=InboundMessageStatus.PROCESSED
            ).count()
            self.assertEqual(processed_count, 10)
        finally:
            verify_session.close()
            concurrent_engine.dispose()
            try:
                os.remove(db_path)
                os.rmdir(temp_dir)
            except Exception:
                pass


class TestShutdownBehavior(BasePhase25TestCase):
    """Verifies that clean shutdown halts worker processing without dropping messages."""

    def test_shutdown_request_stops_batch_processing(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        for i in range(4):
            self._create_inbound_message(f"wamid.shutdown_msg_{i}", phone=member.phone, gym_id=gym.id)

        execution_order = []

        def shutdown_handler(db, msg):
            execution_order.append(msg.message_id)
            if len(execution_order) == 2:
                request_shutdown()
            return "processed"

        results = process_pending_batch(self.db, action_handler=shutdown_handler, batch_size=4)

        # Worker processed 2 messages, then halted on shutdown signal
        self.assertEqual(len(execution_order), 2)
        self.assertEqual(len(results), 2)

        # Remaining 2 messages stay safely in 'received' for the next run
        remaining = self.db.query(models.InboundWebhookMessage).filter_by(
            status=InboundMessageStatus.RECEIVED
        ).count()
        self.assertEqual(remaining, 2)


class TestSchedulerRegistrationAndDeduplication(unittest.TestCase):
    """Verifies APScheduler job registration and duplicate prevention."""

    def test_register_worker_job_creates_single_job(self):
        sched = BackgroundScheduler()
        try:
            register_worker_job(sched, interval_seconds=10)
            job = sched.get_job(WORKER_JOB_ID)
            self.assertIsNotNone(job)
            self.assertEqual(job.id, WORKER_JOB_ID)

            # Registering again does NOT duplicate or crash
            register_worker_job(sched, interval_seconds=10)
            jobs = [j for j in sched.get_jobs() if j.id == WORKER_JOB_ID]
            self.assertEqual(len(jobs), 1)
        finally:
            if sched.running:
                sched.shutdown(wait=False)

    def test_scheduler_does_not_modify_unrelated_jobs(self):
        sched = BackgroundScheduler()
        try:
            # Register a dummy unrelated job
            def dummy_task(): pass
            sched.add_job(dummy_task, 'cron', hour=9, id='channel_1_daily')

            # Register worker job
            register_worker_job(sched)

            # Both jobs exist cleanly
            self.assertIsNotNone(sched.get_job('channel_1_daily'))
            self.assertIsNotNone(sched.get_job(WORKER_JOB_ID))
            self.assertEqual(len(sched.get_jobs()), 2)
        finally:
            if sched.running:
                sched.shutdown(wait=False)

    def test_scheduler_disabled_via_env_var(self):
        import scheduler
        old_env = os.environ.get("ENABLE_SCHEDULER")
        try:
            os.environ["ENABLE_SCHEDULER"] = "false"
            # Attempt to start
            was_running = scheduler.scheduler.running
            if not was_running:
                scheduler.start_scheduler()
                # Should NOT have started
                self.assertFalse(scheduler.scheduler.running)
        finally:
            if old_env is None:
                os.environ.pop("ENABLE_SCHEDULER", None)
            else:
                os.environ["ENABLE_SCHEDULER"] = old_env


class TestAuthorizationGatingInWorker(BasePhase25TestCase):
    """Verifies unresolved, ambiguous, and untrusted senders are ignored by the worker."""

    def test_untrusted_lead_ignored_by_worker(self):
        gym = self._create_active_gym()
        self._create_inbound_message(
            "wamid.worker_untrusted",
            phone="910000000000",
            gym_id=gym.id,
            resolution_status="untrusted_lead",
            text_body="[BIZ:1] I want to join"
        )

        results = process_pending_batch(self.db)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, InboundMessageStatus.IGNORED)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.worker_untrusted").first()
        self.assertEqual(rec.status, InboundMessageStatus.IGNORED)

    def test_unresolved_message_ignored_by_worker(self):
        self._create_inbound_message(
            "wamid.worker_unresolved",
            phone="910000000000",
            gym_id=None,
            resolution_status="unresolved"
        )

        results = process_pending_batch(self.db)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, InboundMessageStatus.IGNORED)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.worker_unresolved").first()
        self.assertEqual(rec.status, InboundMessageStatus.IGNORED)


class TestFailureLoggingSafety(BasePhase25TestCase):
    """Verifies that worker processing failure logging does not leak sensitive information."""

    def test_processing_failure_does_not_log_secrets(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        msg_id = "wamid.worker_fail_safety"

        self._create_inbound_message(
            msg_id,
            phone=member.phone,
            gym_id=gym.id,
            text_body="secret_customer_token_xyz"
        )

        def failing_action(db, msg):
            raise RuntimeError("Database connection timeout during processing")

        with self.assertLogs("whatsapp_processor", level="ERROR") as cm:
            results = process_pending_batch(self.db, action_handler=failing_action)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, InboundMessageStatus.FAILED)

        # Check logs: message_id and error type logged, secret text NOT in error message
        log_output = " ".join(cm.output)
        self.assertIn("RuntimeError", log_output)
        self.assertNotIn("secret_customer_token_xyz", log_output)


if __name__ == "__main__":
    unittest.main()
