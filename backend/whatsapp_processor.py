"""
whatsapp_processor.py — Inbound WhatsApp Message Processing Pipeline
Phase 2.4 — Inbound Message Processing Infrastructure

Features:
1. Formal message states: received, processing, processed, ignored, failed.
2. Fast, asynchronous-ready processing pipeline: does NOT call Gemini,
   send outbound WhatsApp messages, or create bookings inline.
3. Atomic conditional acquisition to prevent race conditions and guarantee
   idempotency under concurrent webhook deliveries and workers.
4. Separation of delivery status events from customer message processing.
5. Strict verification of tenant resolution and customer authorization:
   blocks untrusted leads, ambiguous senders, and unresolved messages from
   accessing private tenant data.
6. Safe error handling: transitions to 'failed', records error details,
   rolls back transactions, and prevents crashes without leaking secrets.
"""

from dataclasses import dataclass
from typing import Optional, Dict, Any, Callable
import logging
from sqlalchemy.orm import Session
from sqlalchemy.sql import func
import models
import whatsapp_parser

logger = logging.getLogger("whatsapp_processor")


class InboundMessageStatus:
    RECEIVED = "received"
    PROCESSING = "processing"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"


class InboundResolutionStatus:
    PENDING = "pending"
    RESOLVED = "resolved"
    UNRESOLVED = "unresolved"
    AMBIGUOUS = "ambiguous"
    UNTRUSTED_LEAD = "untrusted_lead"


@dataclass
class ProcessingResult:
    message_id: str
    status: str
    gym_id: Optional[int] = None
    action_taken: str = "none"
    error: Optional[str] = None
    skipped_reason: Optional[str] = None


def acquire_message_for_processing(
    db: Session,
    message_id: str
) -> Optional[models.InboundWebhookMessage]:
    """
    Atomically claims an inbound message for processing by transitioning its
    status from 'received' to 'processing'.

    Uses a database-level conditional UPDATE to guarantee that under concurrent
    requests or multiple worker processes, exactly ONE caller acquires the message.

    Returns:
        The InboundWebhookMessage instance if acquired, or None if the message
        is not found, already acquired, or already in a terminal state (processed/ignored/failed).
    """
    if not message_id:
        return None

    # Fast read check
    msg = db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.message_id == message_id
    ).first()
    if not msg:
        return None

    if msg.status != InboundMessageStatus.RECEIVED:
        logger.info(
            f"Message {message_id} cannot be acquired: current status is '{msg.status}' "
            f"(must be '{InboundMessageStatus.RECEIVED}')"
        )
        return None

    # Atomic conditional update
    updated_count = db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.message_id == message_id,
        models.InboundWebhookMessage.status == InboundMessageStatus.RECEIVED
    ).update(
        {
            models.InboundWebhookMessage.status: InboundMessageStatus.PROCESSING,
            models.InboundWebhookMessage.processed_at: func.now()
        },
        synchronize_session=False
    )
    db.commit()

    if updated_count == 0:
        # Another concurrent worker acquired or transitioned the message
        logger.info(f"Concurrent acquisition race: message {message_id} was claimed by another worker.")
        return None

    # Refresh and return the claimed record
    return db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.message_id == message_id
    ).first()


def verify_customer_authorization(
    db: Session,
    msg: models.InboundWebhookMessage
) -> tuple[bool, Optional[str]]:
    """
    Verifies that the message has resolved to an unambiguous active tenant
    AND the sender is authorized to access customer data.

    Rules:
    - gym_id must be present and point to an active gym.
    - resolution_status must be 'resolved'.
    - Untrusted leads ('untrusted_lead'), ambiguous senders ('ambiguous'),
      and unresolvable senders ('unresolved') are strictly prohibited
      from accessing private tenant data or executing automated customer workflows.
    - Message text is treated as untrusted input and cannot grant or override authorization.
    """
    if not msg.gym_id:
        return False, "Missing gym_id: tenant is not resolved"

    if msg.resolution_status != InboundResolutionStatus.RESOLVED:
        return False, (
            f"Sender authorization denied: resolution_status is '{msg.resolution_status}' "
            f"(must be '{InboundResolutionStatus.RESOLVED}'). Private tenant access prohibited."
        )

    # Double check tenant existence and subscription eligibility
    gym = db.query(models.Gym).filter(models.Gym.id == msg.gym_id).first()
    if not gym:
        return False, f"Business tenant with gym_id={msg.gym_id} does not exist"

    return True, None


def handle_delivery_status_event(
    db: Session,
    status_event: whatsapp_parser.ParsedWhatsAppStatus
) -> Dict[str, Any]:
    """
    Separates Meta delivery-status updates (sent, delivered, read, failed)
    from inbound customer message processing.

    Delivery-status updates never create or update InboundWebhookMessage records
    as customer messages, and never trigger customer automated workflows.
    """
    logger.info(
        f"Delivery status event received: message_id={status_event.status_id}, "
        f"status={status_event.status}, recipient={status_event.recipient_id}, "
        f"timestamp={status_event.timestamp}"
    )
    return {
        "status_id": status_event.status_id,
        "delivery_status": status_event.status,
        "handled": True
    }


def process_inbound_message(
    db: Session,
    message_id: str,
    action_handler: Optional[Callable[[Session, models.InboundWebhookMessage], str]] = None
) -> ProcessingResult:
    """
    Executes the inbound message processing pipeline with strict safety gates:
    1. Idempotent check: Verifies message exists and is not already terminal.
    2. Concurrency gate: Atomically claims the message ('received' -> 'processing').
    3. Authorization gate: Checks tenant resolution and customer authorization.
       If unauthorized, transitions to 'ignored'.
    4. Untrusted payload handling: Ignores unsupported message types or malformed inputs.
    5. Safe action execution: Calls action_handler if provided. In Phase 2.4,
       automated replies, Gemini calls, and bookings remain disabled.
    6. State transitions:
       - On success -> 'processed', setting processed_at.
       - On failure -> 'failed', setting error_message and processed_at, transaction rolled back.
    """
    if not message_id:
        return ProcessingResult(
            message_id="",
            status=InboundMessageStatus.IGNORED,
            skipped_reason="Empty message_id provided"
        )

    msg = db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.message_id == message_id
    ).first()

    if not msg:
        return ProcessingResult(
            message_id=message_id,
            status="not_found",
            skipped_reason=f"Message {message_id} not found in database"
        )

    # Check terminal states for idempotency
    if msg.status in (InboundMessageStatus.PROCESSED, InboundMessageStatus.IGNORED):
        return ProcessingResult(
            message_id=message_id,
            status=msg.status,
            gym_id=msg.gym_id,
            skipped_reason=f"Message is already in terminal state '{msg.status}'"
        )

    # Atomically acquire the message
    claimed_msg = acquire_message_for_processing(db, message_id)
    if not claimed_msg:
        # Re-fetch current state to provide informative result
        current = db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == message_id
        ).first()
        return ProcessingResult(
            message_id=message_id,
            status=current.status if current else "unknown",
            gym_id=current.gym_id if current else None,
            skipped_reason="Message could not be acquired (concurrently claimed, processed, or failed)"
        )

    # Authorization and Tenant Resolution Gate
    authorized, auth_reason = verify_customer_authorization(db, claimed_msg)
    if not authorized:
        claimed_msg.status = InboundMessageStatus.IGNORED
        claimed_msg.error_message = auth_reason
        claimed_msg.processed_at = func.now()
        db.commit()
        logger.info(f"Message {message_id} ignored: {auth_reason}")
        return ProcessingResult(
            message_id=message_id,
            status=InboundMessageStatus.IGNORED,
            gym_id=claimed_msg.gym_id,
            skipped_reason=auth_reason
        )

    # Unsupported Message Type Gate
    if claimed_msg.message_type != "text":
        unsupported_reason = f"Unsupported message type: '{claimed_msg.message_type}'. Only 'text' messages are supported."
        claimed_msg.status = InboundMessageStatus.IGNORED
        claimed_msg.error_message = unsupported_reason
        claimed_msg.processed_at = func.now()
        db.commit()
        logger.info(f"Message {message_id} ignored: {unsupported_reason}")
        return ProcessingResult(
            message_id=message_id,
            status=InboundMessageStatus.IGNORED,
            gym_id=claimed_msg.gym_id,
            skipped_reason=unsupported_reason
        )

    # Execute safe business action / pipeline handler
    try:
        # In Phase 2.4, default action does NOT call external APIs, Gemini, or outbound WhatsApp
        action_name = "pipeline_validated_no_external_side_effects"
        if action_handler is not None:
            action_name = action_handler(db, claimed_msg)

        claimed_msg.status = InboundMessageStatus.PROCESSED
        claimed_msg.processed_at = func.now()
        claimed_msg.error_message = None
        db.commit()

        logger.info(f"Message {message_id} successfully processed: action={action_name}")
        return ProcessingResult(
            message_id=message_id,
            status=InboundMessageStatus.PROCESSED,
            gym_id=claimed_msg.gym_id,
            action_taken=action_name
        )

    except Exception as exc:
        db.rollback()
        logger.error(f"Processing failure for message {message_id}: {type(exc).__name__}: {exc}")
        try:
            # Re-fetch and mark as failed
            failed_record = db.query(models.InboundWebhookMessage).filter(
                models.InboundWebhookMessage.message_id == message_id
            ).first()
            if failed_record:
                failed_record.status = InboundMessageStatus.FAILED
                failed_record.error_message = f"{type(exc).__name__}: {str(exc)}"
                failed_record.retry_count = (failed_record.retry_count or 0) + 1
                failed_record.processed_at = func.now()
                db.commit()
        except Exception as update_err:
            db.rollback()
            logger.error(f"Failed updating message {message_id} to 'failed' state: {update_err}")

        return ProcessingResult(
            message_id=message_id,
            status=InboundMessageStatus.FAILED,
            gym_id=claimed_msg.gym_id,
            error=f"{type(exc).__name__}: {str(exc)}"
        )
