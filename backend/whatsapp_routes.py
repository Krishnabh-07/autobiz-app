"""
whatsapp_routes.py — WhatsApp Automation, AI Message Generation & 3-Day Expiry Engine
"""

import os
import sys

_current_dir = os.path.dirname(os.path.abspath(__file__))
if _current_dir not in sys.path:
    sys.path.insert(0, _current_dir)

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from datetime import date, timedelta
from typing import Optional, List
import hmac
import hashlib
import json
import logging
import models
import auth
import admin
import bot_ai
import whatsapp_parser
import whatsapp_tenant_resolver
import whatsapp_processor
from database import get_db

logger = logging.getLogger("whatsapp_routes")

router = APIRouter(prefix="/whatsapp", tags=["WhatsApp AI Automation"])


# =====================================================================
# --- META WHATSAPP CLOUD API WEBHOOK VERIFICATION (GET) ---
# =====================================================================

@router.get("/webhook", response_class=PlainTextResponse)
def verify_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """
    Meta WhatsApp Cloud API Webhook Verification (Handshake).
    Meta sends a GET request with hub.mode, hub.verify_token, and hub.challenge.
    Returns hub.challenge as plain text only when hub.mode == 'subscribe'
    and hub.verify_token matches WHATSAPP_WEBHOOK_VERIFY_TOKEN using constant-time comparison.
    """
    expected_token = os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "")

    # If verification token is not configured on the server, reject securely
    if not expected_token:
        logger.warning("WhatsApp webhook verification failed: WHATSAPP_WEBHOOK_VERIFY_TOKEN not set.")
        raise HTTPException(status_code=403, detail="Webhook verification token not configured")

    # Mode must be 'subscribe', token must match, challenge must be provided
    if (
        hub_mode == "subscribe"
        and hub_verify_token is not None
        and hub_challenge is not None
        and hmac.compare_digest(hub_verify_token, expected_token)
    ):
        logger.info("WhatsApp webhook verified successfully by Meta.")
        return PlainTextResponse(content=hub_challenge, status_code=200)

    logger.warning("WhatsApp webhook verification failed: Invalid mode or token mismatch.")
    raise HTTPException(status_code=403, detail="Verification failed")


# =====================================================================
# --- META WHATSAPP CLOUD API WEBHOOK EVENT RECEIVER (POST) ---
# =====================================================================

def record_inbound_message(
    db: Session,
    message_id: str,
    sender_phone: Optional[str] = None,
    phone_number_id: Optional[str] = None,
    message_type: str = "text",
    text_body: Optional[str] = None,
    gym_id: Optional[int] = None,
    resolution_status: str = "pending",
    resolution_method: Optional[str] = None
) -> tuple[bool, Optional[models.InboundWebhookMessage]]:
    """
    Atomically records an inbound message ID to prevent duplicate processing.
    Handles concurrency via database-level UNIQUE constraint and IntegrityError rollback.

    On duplicate delivery: preserves the existing record and its resolution outcome.
    A previous successful resolution is NEVER overwritten by an unresolved duplicate.

    Returns:
        (is_new, record): (True, record) if first seen, (False, existing_or_None) if duplicate.
    """
    if not message_id:
        return False, None

    # Fast read check — preserves existing record on duplicate delivery
    existing = db.query(models.InboundWebhookMessage).filter(
        models.InboundWebhookMessage.message_id == message_id
    ).first()
    if existing:
        return False, existing

    new_msg = models.InboundWebhookMessage(
        message_id=message_id,
        phone_number_id=phone_number_id,
        sender_phone=sender_phone,
        message_type=message_type,
        text_body=text_body,
        status="received",
        gym_id=gym_id,
        resolution_status=resolution_status,
        resolution_method=resolution_method
    )
    db.add(new_msg)
    try:
        db.commit()
        db.refresh(new_msg)
        return True, new_msg
    except IntegrityError:
        db.rollback()
        # Concurrent request inserted the same message_id — preserve that record
        return False, None
    except Exception as e:
        db.rollback()
        logger.error(f"Database error recording message {message_id}: {e}")
        return False, None


@router.post("/webhook")
async def receive_webhook(request: Request, db: Session = Depends(get_db)):
    """
    Meta WhatsApp Cloud API Webhook Event Receiver (POST).
    Receives incoming webhook events (messages, status updates) from Meta.
    Validates X-Hub-Signature-256 HMAC-SHA256 signature against WHATSAPP_APP_SECRET.
    Parses payload and persists message IDs with atomic deduplication.
    Returns HTTP 200 immediately to acknowledge receipt and prevent Meta retry storms.
    """
    app_secret = os.getenv("WHATSAPP_APP_SECRET", "")
    if not app_secret:
        logger.warning("WhatsApp webhook event rejected: WHATSAPP_APP_SECRET not configured.")
        raise HTTPException(status_code=403, detail="Webhook app secret not configured")

    signature_header = request.headers.get("x-hub-signature-256", "")
    if not signature_header or not signature_header.startswith("sha256="):
        logger.warning("WhatsApp webhook event rejected: Missing or invalid X-Hub-Signature-256 header.")
        raise HTTPException(status_code=403, detail="Missing or invalid signature header")

    body_bytes = await request.body()

    expected_hash = hmac.new(
        app_secret.encode("utf-8"),
        msg=body_bytes,
        digestmod=hashlib.sha256
    ).hexdigest()

    expected_signature = f"sha256={expected_hash}"

    if not hmac.compare_digest(signature_header, expected_signature):
        logger.warning("WhatsApp webhook event rejected: Signature validation failed.")
        raise HTTPException(status_code=403, detail="Signature validation failed")

    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except Exception as e:
        logger.warning(f"WhatsApp webhook event rejected: Malformed JSON ({e}).")
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    # Parse through inbound parser
    parsed = whatsapp_parser.parse_whatsapp_webhook(payload)
    if not parsed.is_valid_structure:
        logger.warning(f"WhatsApp webhook event rejected: {parsed.error_detail}")
        raise HTTPException(status_code=400, detail=parsed.error_detail or "Invalid payload structure")

    # Process and deduplicate incoming messages
    for msg in parsed.messages:
        # --- Phase 2.3.5: Resolve tenant before recording ---
        resolution = whatsapp_tenant_resolver.resolve_tenant(
            db=db,
            from_phone=msg.from_phone,
            text_body=msg.text_body,
            phone_number_id=msg.phone_number_id
        )

        # Map resolution outcome to persistence status
        if resolution.can_proceed and resolution.is_authenticated_customer:
            res_status = "resolved"
        elif resolution.resolution_method == "TAG" and resolution.gym_id is not None:
            # Phase 2.3.5 FIX 1: Explicitly classified as untrusted public-lead candidate
            res_status = "untrusted_lead"
        elif resolution.is_ambiguous:
            res_status = "ambiguous"
        else:
            res_status = "unresolved"

        is_new, record = record_inbound_message(
            db=db,
            message_id=msg.message_id,
            sender_phone=msg.from_phone,
            phone_number_id=msg.phone_number_id,
            message_type=msg.message_type,
            text_body=msg.text_body,
            gym_id=resolution.gym_id if (resolution.can_proceed or resolution.resolution_method == "TAG") else None,
            resolution_status=res_status,
            resolution_method=resolution.resolution_method
        )
        if is_new:
            logger.info(
                f"Inbound WhatsApp message recorded: id={msg.message_id}, "
                f"type={msg.message_type}, resolution={res_status}, "
                f"gym_id={resolution.gym_id}, method={resolution.resolution_method}"
            )
            # On unresolved, ambiguous, or untrusted: do NOT query tenant data, invoke Gemini,
            # create bookings, or send outbound messages.
            if not resolution.can_proceed or not resolution.can_access_private_data:
                logger.info(
                    f"Message {msg.message_id} not eligible for authenticated tenant actions: {resolution.reason}. "
                    f"Skipping tenant-specific processing."
                )
        else:
            logger.info(f"Duplicate WhatsApp message ignored: id={msg.message_id}")

    # Process delivery status updates separately from inbound messages
    for st in parsed.statuses:
        whatsapp_processor.handle_delivery_status_event(db, st)

    return {"status": "received"}



def _assert_owner_gym_access(db: Session, gym_id: int, current_user: models.Gym) -> models.Gym:
    gym = db.query(models.Gym).filter(models.Gym.id == gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Business not found")
    o_email = (current_user.owner_email or current_user.email or "").strip().lower()
    branch_owner = (gym.owner_email or gym.email or "").strip().lower()
    if not (
        gym.id == current_user.id
        or gym.parent_id == current_user.id
        or (o_email and branch_owner == o_email)
    ):
        raise HTTPException(status_code=403, detail="Access denied to this business.")
    return gym


@router.get("/generate/trial-followup")
def generate_trial_followup(
    gym_id: int,
    customer_name: str,
    phone: str,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    gym = _assert_owner_gym_access(db, gym_id, current_user)
    
    msg = bot_ai.get_trial_followup_message(
        customer_name=customer_name,
        business_name=gym.name,
        business_type=gym.business_type or "gym"
    )
    
    clean_phone = phone.replace("+", "").replace("-", "").replace(" ", "")
    if len(clean_phone) == 10:
        clean_phone = "91" + clean_phone
        
    import urllib.parse
    wa_url = f"https://wa.me/{clean_phone}?text={urllib.parse.quote(msg)}"
    
    return {
        "customer_name": customer_name,
        "phone": phone,
        "business_name": gym.name,
        "message": msg,
        "whatsapp_url": wa_url
    }


@router.get("/generate/customer-reminder")
def generate_customer_reminder(
    member_id: int,
    days_left: int = 3,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    member = db.query(models.Member).filter(models.Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    gym = _assert_owner_gym_access(db, member.gym_id, current_user)
    msg = bot_ai.get_customer_expiry_reminder(
        customer_name=member.full_name,
        business_name=gym.name if gym else "Our Club",
        business_type=gym.business_type if gym else "gym",
        days_left=days_left
    )
    
    clean_phone = member.phone.replace("+", "").replace("-", "").replace(" ", "")
    if len(clean_phone) == 10:
        clean_phone = "91" + clean_phone
        
    import urllib.parse
    wa_url = f"https://wa.me/{clean_phone}?text={urllib.parse.quote(msg)}"
    
    return {
        "member_id": member.id,
        "member_name": member.full_name,
        "phone": member.phone,
        "end_date": str(member.end_date),
        "days_left": days_left,
        "message": msg,
        "whatsapp_url": wa_url
    }


@router.get("/generate/owner-reminder")
def generate_owner_reminder(
    gym_id: int,
    days_left: int = 3,
    _=Depends(admin.verify_admin),
    db: Session = Depends(get_db)
):
    gym = db.query(models.Gym).filter(models.Gym.id == gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Business not found")
    
    msg = bot_ai.get_owner_subscription_reminder(
        owner_name=gym.owner_name,
        business_name=gym.name,
        days_left=days_left
    )
    
    clean_phone = gym.phone.replace("+", "").replace("-", "").replace(" ", "")
    if len(clean_phone) == 10:
        clean_phone = "91" + clean_phone
        
    import urllib.parse
    wa_url = f"https://wa.me/{clean_phone}?text={urllib.parse.quote(msg)}"
    
    return {
        "gym_id": gym.id,
        "owner_name": gym.owner_name,
        "phone": gym.phone,
        "subscription_end": str(gym.subscription_end),
        "days_left": days_left,
        "message": msg,
        "whatsapp_url": wa_url
    }


@router.get("/scan-due-reminders")
def scan_due_reminders(_=Depends(admin.verify_admin), db: Session = Depends(get_db)):
    """
    Automated Scan Engine:
    Finds:
    1. Members whose plan expires in 3 days (or today/tomorrow)
    2. Business owners whose subscription expires in 3 days
    Generates personalized meme reminders and creates a ready dispatch queue.
    """
    today = date.today()
    three_days_later = today + timedelta(days=3)
    
    # 1. Check Members expiring soon
    expiring_members = db.query(models.Member).filter(
        models.Member.end_date.between(today, three_days_later),
        models.Member.is_active == True
    ).all()
    
    member_reminders = []
    for m in expiring_members:
        days_left = (m.end_date - today).days if m.end_date else 0
        gym = m.gym
        msg = bot_ai.get_customer_expiry_reminder(
            customer_name=m.full_name,
            business_name=gym.name if gym else "Our Fitness Club",
            business_type=gym.business_type if gym else "gym",
            days_left=max(days_left, 1)
        )
        clean_phone = m.phone.replace("+", "").replace("-", "").replace(" ", "")
        if len(clean_phone) == 10:
            clean_phone = "91" + clean_phone
        import urllib.parse
        wa_url = f"https://wa.me/{clean_phone}?text={urllib.parse.quote(msg)}"
        
        member_reminders.append({
            "type": "customer_membership_expiry",
            "name": m.full_name,
            "phone": m.phone,
            "business": gym.name if gym else "Club",
            "end_date": str(m.end_date),
            "days_left": days_left,
            "message": msg,
            "whatsapp_url": wa_url
        })

    # 2. Check Business Owners expiring soon
    expiring_owners = db.query(models.Gym).filter(
        models.Gym.subscription_end.between(today, three_days_later)
    ).all()
    
    owner_reminders = []
    for g in expiring_owners:
        days_left = (g.subscription_end - today).days if g.subscription_end else 0
        msg = bot_ai.get_owner_subscription_reminder(
            owner_name=g.owner_name,
            business_name=g.name,
            days_left=max(days_left, 1)
        )
        clean_phone = g.phone.replace("+", "").replace("-", "").replace(" ", "")
        if len(clean_phone) == 10:
            clean_phone = "91" + clean_phone
        import urllib.parse
        wa_url = f"https://wa.me/{clean_phone}?text={urllib.parse.quote(msg)}"
        
        owner_reminders.append({
            "type": "owner_subscription_expiry",
            "owner_name": g.owner_name,
            "business_name": g.name,
            "phone": g.phone,
            "subscription_end": str(g.subscription_end),
            "days_left": days_left,
            "message": msg,
            "whatsapp_url": wa_url
        })
        
    return {
        "scanned_at": str(today),
        "total_member_reminders": len(member_reminders),
        "total_owner_reminders": len(owner_reminders),
        "member_reminders": member_reminders,
        "owner_reminders": owner_reminders
    }


@router.post("/trigger-automation-now")
def trigger_automation_now(_=Depends(admin.verify_admin)):
    """Immediately runs background Channel 1 & Channel 2 automated AI dispatch."""
    import scheduler
    return scheduler.trigger_all_automations_now()


@router.get("/dispatch-history")
def get_dispatch_history(channel: Optional[str] = None, _=Depends(admin.verify_admin)):
    """Returns the live audit log of automated WhatsApp dispatches (Super Admin)."""
    import whatsapp_cloud
    return whatsapp_cloud.get_dispatch_history(channel=channel, limit=30)


@router.get("/my-dispatch-history")
def get_my_dispatch_history(
    channel: Optional[str] = "channel_2",
    current_user: models.Gym = Depends(auth.get_current_owner)
):
    """Returns the authenticated owner's WhatsApp dispatch audit logs only."""
    import whatsapp_cloud
    return whatsapp_cloud.get_dispatch_history(channel=channel, limit=30, gym_id=current_user.id)

