"""
whatsapp_worker.py — Reliable Background Processing Worker for Inbound WhatsApp Messages
Phase 2.5 — Background Worker Infrastructure

Design decisions:
- Uses APScheduler IntervalTrigger, matching the project's existing scheduler pattern
  (APScheduler 3.11.3 BackgroundScheduler already runs cron jobs for Channel 1/2).
- No new external dependency (no Celery, Redis, or RabbitMQ).
- Polls the database at a configurable interval for messages in 'received' state.
- Recovers stale 'processing' messages left behind by worker crashes using a
  configurable staleness threshold.
- Bounded retry: messages that fail processing are retried up to MAX_RETRIES.
  After exhausting retries, they remain in 'failed' state permanently.
- Uses the existing atomic acquisition logic (Phase 2.4) to prevent two workers
  from processing the same message concurrently.
- Does NOT call Gemini, send outbound WhatsApp messages, or create bookings.
"""

import os
import sys
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Callable, List

from sqlalchemy.orm import Session
from sqlalchemy.sql import func

_current_dir = os.path.dirname(os.path.abspath(__file__))
if _current_dir not in sys.path:
    sys.path.insert(0, _current_dir)

import models
import database
import whatsapp_processor
from whatsapp_processor import InboundMessageStatus, ProcessingResult

logger = logging.getLogger("whatsapp_worker")

# --- Configuration ---
WORKER_POLL_INTERVAL_SECONDS = int(os.environ.get("WORKER_POLL_INTERVAL_SECONDS", "5"))
WORKER_BATCH_SIZE = int(os.environ.get("WORKER_BATCH_SIZE", "20"))
MAX_RETRIES = int(os.environ.get("WORKER_MAX_RETRIES", "3"))
STALE_PROCESSING_THRESHOLD_SECONDS = int(os.environ.get("STALE_PROCESSING_THRESHOLD_SECONDS", "300"))

# Job ID constant — used for scheduler registration and deduplication
WORKER_JOB_ID = "inbound_whatsapp_worker"

# Flag for clean shutdown
_shutdown_requested = False


def request_shutdown():
    """Signal the worker loop to stop processing after the current batch."""
    global _shutdown_requested
    _shutdown_requested = True
    logger.info("Worker shutdown requested.")


def reset_shutdown():
    """Reset the shutdown flag (used in testing)."""
    global _shutdown_requested
    _shutdown_requested = False


def is_shutdown_requested() -> bool:
    return _shutdown_requested


def recover_stale_processing_messages(
    db: Session,
    threshold_seconds: Optional[int] = None,
    max_retries: Optional[int] = None
) -> int:
    """
    Recovers messages stuck in 'processing' state due to worker crashes.

    A message is considered stale if it has been in 'processing' for longer than
    threshold_seconds (defaults to STALE_PROCESSING_THRESHOLD_SECONDS) without being completed.

    Recovery policy:
    - If retry_count < max_retries: reset to 'received' and increment retry_count.
    - If retry_count >= max_retries: transition to 'failed' permanently.

    Returns the number of messages recovered.
    """
    sec = threshold_seconds if threshold_seconds is not None else STALE_PROCESSING_THRESHOLD_SECONDS
    retries_limit = max_retries if max_retries is not None else MAX_RETRIES
    threshold = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=sec)
    recovered = 0

    check_time_col = func.coalesce(models.InboundWebhookMessage.processed_at, models.InboundWebhookMessage.received_at)
    stale_messages = db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.status == InboundMessageStatus.PROCESSING,
        check_time_col < threshold
    ).all()

    for msg in stale_messages:
        retry_count = msg.retry_count if msg.retry_count is not None else 0
        if retry_count < retries_limit:
            msg.status = InboundMessageStatus.RECEIVED
            msg.retry_count = retry_count + 1
            msg.error_message = (
                f"Recovered from stale 'processing' state (attempt {retry_count + 1}/{retries_limit}). "
                f"Previous processing did not complete within {sec}s."
            )
            logger.warning(
                f"Recovered stale message {msg.message_id}: "
                f"retry {retry_count + 1}/{retries_limit}"
            )
            recovered += 1
        else:
            msg.status = InboundMessageStatus.FAILED
            msg.processed_at = func.now()
            msg.error_message = (
                f"Permanently failed after {retries_limit} retries. "
                f"Exceeded maximum retry limit."
            )
            logger.error(
                f"Message {msg.message_id} permanently failed: "
                f"exceeded {retries_limit} retries."
            )

    if stale_messages:
        db.commit()

    return recovered


def fetch_pending_message_ids(db: Session, batch_size: int = WORKER_BATCH_SIZE) -> List[str]:
    """
    Fetches message_ids for messages in 'received' state, ordered by received_at.
    Returns at most batch_size message IDs.
    """
    rows = db.query(models.InboundWebhookMessage.message_id).filter(
        models.InboundWebhookMessage.status == InboundMessageStatus.RECEIVED
    ).order_by(
        models.InboundWebhookMessage.received_at.asc()
    ).limit(batch_size).all()

    return [r[0] for r in rows]


def process_pending_batch(
    db: Session,
    action_handler: Optional[Callable] = None,
    batch_size: int = WORKER_BATCH_SIZE,
    stale_threshold_seconds: Optional[int] = None,
    max_retries: Optional[int] = None
) -> List[ProcessingResult]:
    """
    Processes a batch of pending inbound messages.

    Steps:
    1. Recover any stale 'processing' messages from previous crashes.
    2. Fetch up to batch_size messages in 'received' state.
    3. Process each through the Phase 2.4 pipeline (atomic acquisition,
       authorization gate, action handler).
    4. Respects shutdown requests between messages.

    Returns list of ProcessingResults for all attempted messages.
    """
    results: List[ProcessingResult] = []

    # Step 1: Recover stale messages
    recovered_count = recover_stale_processing_messages(
        db,
        threshold_seconds=stale_threshold_seconds,
        max_retries=max_retries
    )
    if recovered_count > 0:
        logger.info(f"Recovered {recovered_count} stale 'processing' message(s).")

    # Step 2: Fetch pending messages
    message_ids = fetch_pending_message_ids(db, batch_size)
    if not message_ids:
        return results

    logger.info(f"Worker picked up {len(message_ids)} pending message(s) for processing.")

    # Step 3: Process each message
    for msg_id in message_ids:
        if is_shutdown_requested():
            logger.info("Shutdown requested — stopping batch processing.")
            break

        result = whatsapp_processor.process_inbound_message(
            db=db,
            message_id=msg_id,
            action_handler=action_handler
        )
        results.append(result)

        logger.info(
            f"Worker processed message {msg_id}: "
            f"status={result.status}, action={result.action_taken}"
        )

    return results


def run_worker_cycle(action_handler: Optional[Callable] = None):
    """
    Executes a single worker cycle: opens a DB session, processes a batch,
    and closes the session. This is the function registered with APScheduler.

    Safe error handling ensures a single cycle failure doesn't crash the scheduler.
    """
    if is_shutdown_requested():
        return

    if action_handler is None and os.getenv("ENABLE_INBOUND_AUTO_REPLY", "false").lower() in ("true", "1", "yes"):
        try:
            import whatsapp_reply_handler
            action_handler = whatsapp_reply_handler.handle_verified_inbound_message
        except Exception as e:
            logger.error(f"Failed loading inbound reply handler: {e}")

    db: Session = database.SessionLocal()
    try:
        results = process_pending_batch(db, action_handler=action_handler)
        if results:
            processed = sum(1 for r in results if r.status == InboundMessageStatus.PROCESSED)
            ignored = sum(1 for r in results if r.status == InboundMessageStatus.IGNORED)
            failed = sum(1 for r in results if r.status == InboundMessageStatus.FAILED)
            logger.info(
                f"Worker cycle complete: {len(results)} attempted, "
                f"{processed} processed, {ignored} ignored, {failed} failed."
            )
    except Exception as e:
        logger.error(f"Worker cycle error: {type(e).__name__}: {e}")
    finally:
        db.close()


def register_worker_job(scheduler_instance, interval_seconds: int = WORKER_POLL_INTERVAL_SECONDS):
    """
    Registers the inbound message worker as an APScheduler interval job.

    Safety:
    - Uses a fixed job ID to prevent duplicate registration.
    - Checks if job already exists before adding.
    - Does not modify existing Channel 1/2 cron jobs.
    """
    existing_job = scheduler_instance.get_job(WORKER_JOB_ID)
    if existing_job:
        logger.info(f"Worker job '{WORKER_JOB_ID}' already registered — skipping duplicate.")
        return

    scheduler_instance.add_job(
        run_worker_cycle,
        trigger="interval",
        seconds=interval_seconds,
        id=WORKER_JOB_ID,
        name="Inbound WhatsApp Message Processing Worker",
        max_instances=1,  # Prevent overlapping runs
        coalesce=True,    # Collapse missed runs into one
        replace_existing=False
    )
    logger.info(
        f"Inbound message worker registered: interval={interval_seconds}s, "
        f"batch_size={WORKER_BATCH_SIZE}, max_retries={MAX_RETRIES}, "
        f"stale_threshold={STALE_PROCESSING_THRESHOLD_SECONDS}s"
    )


def retry_failed_message(
    db: Session,
    message_id: str,
    max_retries: Optional[int] = None
) -> bool:
    """
    Re-queues a failed message to 'received' state if its retry_count is below max_retries.
    Returns True if re-queued, False if max_retries reached, not found, or not in 'failed' state.
    """
    if not message_id:
        return False

    limit = max_retries if max_retries is not None else MAX_RETRIES
    msg = db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.message_id == message_id
    ).first()

    if not msg:
        return False

    if msg.status != InboundMessageStatus.FAILED:
        return False

    current_retries = msg.retry_count if msg.retry_count is not None else 0
    if current_retries >= limit:
        logger.warning(
            f"Cannot retry message {message_id}: "
            f"retry_count ({current_retries}) >= limit ({limit})."
        )
        return False

    msg.status = InboundMessageStatus.RECEIVED
    msg.error_message = f"Re-queued for retry (previous attempts: {current_retries})."
    db.commit()
    logger.info(f"Message {message_id} re-queued for retry (attempt {current_retries + 1}/{limit}).")
    return True
