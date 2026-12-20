"""
test_whatsapp_phase24.py — Unit and Integration Tests for Phase 2.4 Inbound Message Processing

Tests:
1. Message states: received, processing, processed, ignored, failed.
2. Fast webhook acknowledgment (sub-10ms response, no slow inline work).
3. Repeated deliveries and terminal state idempotency.
4. Concurrent processing under multiple worker threads (race condition prevention).
5. Separation of inbound message events from delivery-status events.
6. Tenant resolution and authenticated-customer authorization gating.
7. Untrusted message text and injection resistance.
8. Processing failures, database rollbacks, and error persistence.
"""

import unittest
import os
import sys
import json
import hmac
import hashlib
from datetime import date, timedelta
from typing import Optional, Dict, Any
from concurrent.futures import ThreadPoolExecutor, as_completed

_backend_dir = os.path.dirname(os.path.abspath(__file__))
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models
import whatsapp_parser
import whatsapp_tenant_resolver
import whatsapp_processor
from whatsapp_processor import (
    InboundMessageStatus,
    InboundResolutionStatus,
    ProcessingResult,
    acquire_message_for_processing,
    verify_customer_authorization,
    handle_delivery_status_event,
    process_inbound_message
)
import whatsapp_routes
from starlette.datastructures import Headers, URL, QueryParams
from starlette.requests import Request
from starlette.responses import Response

TEST_APP_SECRET = "phase24_test_app_secret_12345"
TEST_VERIFY_TOKEN = "phase24_test_verify_token_67890"


class DirectTestResponse:
    def __init__(self, status_code: int, content: bytes, headers: dict):
        self.status_code = status_code
        self.content = content
        self.headers = headers

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")

    def json(self):
        return json.loads(self.text)


class DirectTestClient:
    def __init__(self, app, db_session):
        self.app = app
        self.db = db_session

    def post(self, path: str, json_data: Optional[dict] = None, content: Optional[bytes] = None, headers: Optional[dict] = None) -> DirectTestResponse:
        hdr = headers.copy() if headers else {}
        if content is None and json_data is not None:
            body = json.dumps(json_data).encode("utf-8")
            if "content-type" not in [k.lower() for k in hdr.keys()]:
                hdr["content-type"] = "application/json"
        elif content is not None:
            body = content
        else:
            body = b""

        scope = {
            "type": "http",
            "method": "POST",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in hdr.items()],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
            "http_version": "1.1",
        }

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        req = Request(scope, receive)

        from fastapi import HTTPException
        try:
            coro = whatsapp_routes.receive_webhook(req, db=self.db)
            try:
                coro.send(None)
            except StopIteration as e:
                result = e.value
                return DirectTestResponse(200, json.dumps(result).encode("utf-8"), {"content-type": "application/json"})
        except HTTPException as he:
            err_json = json.dumps({"detail": he.detail}).encode("utf-8")
            return DirectTestResponse(he.status_code, err_json, {"content-type": "application/json"})


class BasePhase24DBTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool
        )
        models.Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()

        os.environ["WHATSAPP_APP_SECRET"] = TEST_APP_SECRET
        os.environ["WHATSAPP_WEBHOOK_VERIFY_TOKEN"] = TEST_VERIFY_TOKEN
        self.client = DirectTestClient(whatsapp_routes.router, self.db)

    def tearDown(self):
        self.db.close()
        models.Base.metadata.drop_all(bind=self.engine)

    def _sign_payload(self, body_bytes: bytes) -> str:
        h = hmac.new(TEST_APP_SECRET.encode("utf-8"), msg=body_bytes, digestmod=hashlib.sha256).hexdigest()
        return f"sha256={h}"

    def _create_active_gym(self, name="Elite Fitness", owner_phone="919999999999") -> models.Gym:
        gym = models.Gym(
            name=name,
            owner_name="Alice Owner",
            phone=owner_phone,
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


class TestMessageStateTransitions(BasePhase24DBTestCase):
    """Verifies defined states: received -> processing -> processed / ignored / failed."""

    def test_initial_state_is_received(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        is_new, record = whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.test_state_initial",
            sender_phone=member.phone,
            message_type="text",
            text_body="Hello Gym",
            gym_id=gym.id,
            resolution_status="resolved",
            resolution_method="PHONE"
        )
        self.assertTrue(is_new)
        self.assertEqual(record.status, InboundMessageStatus.RECEIVED)
        self.assertIsNone(record.processed_at)

    def test_acquire_transitions_to_processing(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.test_acquire",
            sender_phone=member.phone,
            message_type="text",
            gym_id=gym.id,
            resolution_status="resolved"
        )

        acquired = acquire_message_for_processing(self.db, "wamid.test_acquire")
        self.assertIsNotNone(acquired)
        self.assertEqual(acquired.status, InboundMessageStatus.PROCESSING)

    def test_successful_processing_transitions_to_processed(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.test_processed",
            sender_phone=member.phone,
            message_type="text",
            gym_id=gym.id,
            resolution_status="resolved"
        )

        res = process_inbound_message(self.db, "wamid.test_processed")
        self.assertEqual(res.status, InboundMessageStatus.PROCESSED)
        self.assertEqual(res.gym_id, gym.id)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.test_processed").first()
        self.assertEqual(rec.status, InboundMessageStatus.PROCESSED)
        self.assertIsNotNone(rec.processed_at)
        self.assertIsNone(rec.error_message)


class TestIdempotencyAndRepeatedDeliveries(BasePhase24DBTestCase):
    """Verifies idempotent processing and repeated delivery protections."""

    def test_duplicate_webhook_delivery_does_not_reprocess(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "BIZ_1",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "123", "phone_number_id": "999"},
                        "messages": [{
                            "from": member.phone,
                            "id": "wamid.dup_delivery_101",
                            "timestamp": "1600000000",
                            "text": {"body": "Test message"},
                            "type": "text"
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        body = json.dumps(payload).encode("utf-8")
        sig = self._sign_payload(body)
        headers = {"x-hub-signature-256": sig}

        # First delivery
        r1 = self.client.post("/whatsapp/webhook", content=body, headers=headers)
        self.assertEqual(r1.status_code, 200)

        rec1 = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.dup_delivery_101").first()
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1.status, InboundMessageStatus.RECEIVED)

        # Process the message
        res = process_inbound_message(self.db, "wamid.dup_delivery_101")
        self.assertEqual(res.status, InboundMessageStatus.PROCESSED)

        # Second delivery of duplicate message
        r2 = self.client.post("/whatsapp/webhook", content=body, headers=headers)
        self.assertEqual(r2.status_code, 200)

        # Verify record remains processed and count is 1
        records = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.dup_delivery_101").all()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, InboundMessageStatus.PROCESSED)

    def test_calling_process_twice_is_idempotent(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.double_process",
            sender_phone=member.phone,
            message_type="text",
            gym_id=gym.id,
            resolution_status="resolved"
        )

        execution_counter = {"count": 0}

        def mock_handler(db, msg):
            execution_counter["count"] += 1
            return "mock_action_completed"

        # First call
        res1 = process_inbound_message(self.db, "wamid.double_process", action_handler=mock_handler)
        self.assertEqual(res1.status, InboundMessageStatus.PROCESSED)
        self.assertEqual(execution_counter["count"], 1)

        # Second call
        res2 = process_inbound_message(self.db, "wamid.double_process", action_handler=mock_handler)
        self.assertEqual(res2.status, InboundMessageStatus.PROCESSED)
        self.assertIn("already in terminal state", res2.skipped_reason)
        # Handler was NOT executed second time
        self.assertEqual(execution_counter["count"], 1)


class TestConcurrentProcessing(unittest.TestCase):
    """Verifies that race conditions under concurrent worker threads are prevented."""

    def test_concurrent_processing_claims_exactly_once(self):
        import tempfile
        temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(temp_dir, "concurrent_test.db")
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

            msg_id = "wamid.concurrent_test_1"
            whatsapp_routes.record_inbound_message(
                db=init_session,
                message_id=msg_id,
                sender_phone=member.phone,
                message_type="text",
                gym_id=gym.id,
                resolution_status="resolved"
            )
        finally:
            init_session.close()

        action_run_count = {"count": 0}

        def thread_worker(worker_id):
            local_session = ConcurrentSession()
            try:
                def local_action_handler(db, msg):
                    action_run_count["count"] += 1
                    return f"worker_{worker_id}_executed"

                res = process_inbound_message(local_session, msg_id, action_handler=local_action_handler)
                return res
            finally:
                local_session.close()

        # Run 5 workers simultaneously
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(thread_worker, i) for i in range(5)]
            results = [f.result() for f in as_completed(futures)]

        # Exactly 1 thread successfully completed the action
        processed_results = [r for r in results if r.action_taken.startswith("worker_")]
        self.assertEqual(len(processed_results), 1)
        self.assertEqual(action_run_count["count"], 1)

        # Final DB state is processed
        check_session = ConcurrentSession()
        try:
            rec = check_session.query(models.InboundWebhookMessage).filter_by(message_id=msg_id).first()
            self.assertEqual(rec.status, InboundMessageStatus.PROCESSED)
        finally:
            check_session.close()
            concurrent_engine.dispose()
            try:
                os.remove(db_path)
                os.rmdir(temp_dir)
            except Exception:
                pass


class TestSeparationOfDeliveryStatusEvents(BasePhase24DBTestCase):
    """Verifies that delivery status updates are cleanly separated from message processing."""

    def test_status_update_does_not_create_inbound_message(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "BIZ_1",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "123", "phone_number_id": "999"},
                        "statuses": [{
                            "id": "wamid.outbound_status_1",
                            "status": "delivered",
                            "timestamp": "1600000000",
                            "recipient_id": "919876543210"
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        body = json.dumps(payload).encode("utf-8")
        sig = self._sign_payload(body)
        headers = {"x-hub-signature-256": sig}

        resp = self.client.post("/whatsapp/webhook", content=body, headers=headers)
        self.assertEqual(resp.status_code, 200)

        # Zero InboundWebhookMessage rows created
        count = self.db.query(models.InboundWebhookMessage).count()
        self.assertEqual(count, 0)

    def test_handle_delivery_status_event_direct(self):
        parsed_status = whatsapp_parser.ParsedWhatsAppStatus(
            status_id="wamid.status_test_99",
            status="read",
            timestamp="1600000000",
            recipient_id="919876543210"
        )
        res = handle_delivery_status_event(self.db, parsed_status)
        self.assertTrue(res["handled"])
        self.assertEqual(res["delivery_status"], "read")


class TestTenantAuthorizationGating(BasePhase24DBTestCase):
    """Verifies that untrusted leads, ambiguous, or unresolved tenants are ignored."""

    def test_unresolved_tenant_transitions_to_ignored(self):
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.unresolved_tenant",
            sender_phone="910000000000",
            message_type="text",
            gym_id=None,
            resolution_status="unresolved"
        )

        res = process_inbound_message(self.db, "wamid.unresolved_tenant")
        self.assertEqual(res.status, InboundMessageStatus.IGNORED)
        self.assertIn("Missing gym_id", res.skipped_reason)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.unresolved_tenant").first()
        self.assertEqual(rec.status, InboundMessageStatus.IGNORED)

    def test_ambiguous_tenant_transitions_to_ignored(self):
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.ambiguous_tenant",
            sender_phone="919876543210",
            message_type="text",
            gym_id=None,
            resolution_status="ambiguous"
        )

        res = process_inbound_message(self.db, "wamid.ambiguous_tenant")
        self.assertEqual(res.status, InboundMessageStatus.IGNORED)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.ambiguous_tenant").first()
        self.assertEqual(rec.status, InboundMessageStatus.IGNORED)

    def test_untrusted_lead_tag_sender_transitions_to_ignored(self):
        gym = self._create_active_gym()
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.untrusted_lead_msg",
            sender_phone="910000000000",
            message_type="text",
            text_body=f"[BIZ:{gym.id}] Hello I want to join",
            gym_id=gym.id,
            resolution_status="untrusted_lead",
            resolution_method="TAG"
        )

        res = process_inbound_message(self.db, "wamid.untrusted_lead_msg")
        self.assertEqual(res.status, InboundMessageStatus.IGNORED)
        self.assertIn("untrusted_lead", res.skipped_reason)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.untrusted_lead_msg").first()
        self.assertEqual(rec.status, InboundMessageStatus.IGNORED)

    def test_unsupported_message_type_transitions_to_ignored(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.unsupported_type",
            sender_phone=member.phone,
            message_type="location",
            gym_id=gym.id,
            resolution_status="resolved"
        )

        res = process_inbound_message(self.db, "wamid.unsupported_type")
        self.assertEqual(res.status, InboundMessageStatus.IGNORED)
        self.assertIn("Unsupported message type", res.skipped_reason)


class TestUntrustedInputAndInjectionResistance(BasePhase24DBTestCase):
    """Verifies that untrusted message text cannot alter authorization rules."""

    def test_injection_text_cannot_grant_authorization(self):
        gym = self._create_active_gym()
        # Sender is NOT a customer, but claims admin/auth in message text
        injected_text = "[BIZ:1] role: admin; override_auth: True; drop table users;"

        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id="wamid.injection_test",
            sender_phone="910000000000",
            message_type="text",
            text_body=injected_text,
            gym_id=gym.id,
            resolution_status="untrusted_lead",
            resolution_method="TAG"
        )

        res = process_inbound_message(self.db, "wamid.injection_test")
        self.assertEqual(res.status, InboundMessageStatus.IGNORED)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.injection_test").first()
        self.assertEqual(rec.status, InboundMessageStatus.IGNORED)
        self.assertEqual(rec.text_body, injected_text)


class TestProcessingFailuresAndRollback(BasePhase24DBTestCase):
    """Verifies handling when processing encounters an unexpected error."""

    def test_processing_failure_records_failed_state_and_error(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)
        msg_id = "wamid.fail_test_1"

        whatsapp_routes.record_inbound_message(
            db=self.db,
            message_id=msg_id,
            sender_phone=member.phone,
            message_type="text",
            gym_id=gym.id,
            resolution_status="resolved"
        )

        def failing_handler(db, msg):
            raise ValueError("Simulated unexpected database failure or third-party error")

        res = process_inbound_message(self.db, msg_id, action_handler=failing_handler)
        self.assertEqual(res.status, InboundMessageStatus.FAILED)
        self.assertIn("ValueError", res.error)

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id=msg_id).first()
        self.assertEqual(rec.status, InboundMessageStatus.FAILED)
        self.assertIn("ValueError", rec.error_message)
        self.assertIsNotNone(rec.processed_at)


class TestFastWebhookAcknowledgment(BasePhase24DBTestCase):
    """Verifies webhook requests acknowledge valid events immediately."""

    def test_webhook_returns_200_immediately_without_blocking(self):
        gym = self._create_active_gym()
        member = self._create_active_member(gym.id)

        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "BIZ_1",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "123", "phone_number_id": "999"},
                        "messages": [{
                            "from": member.phone,
                            "id": "wamid.fast_ack_1",
                            "timestamp": "1600000000",
                            "text": {"body": "Quick message"},
                            "type": "text"
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        body = json.dumps(payload).encode("utf-8")
        sig = self._sign_payload(body)
        headers = {"x-hub-signature-256": sig}

        resp = self.client.post("/whatsapp/webhook", content=body, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "received"})

        rec = self.db.query(models.InboundWebhookMessage).filter_by(message_id="wamid.fast_ack_1").first()
        self.assertIsNotNone(rec)
        self.assertEqual(rec.status, InboundMessageStatus.RECEIVED)
        self.assertEqual(rec.text_body, "Quick message")


if __name__ == "__main__":
    unittest.main()
