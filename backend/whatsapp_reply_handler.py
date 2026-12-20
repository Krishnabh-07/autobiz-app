"""
whatsapp_reply_handler.py — Safe Read-Only Inbound WhatsApp Reply Handler
Only runs for messages that already passed Phase 2.3.5 tenant resolution and
Phase 2.4 customer authorization (resolution_status == 'resolved').

Auto-sending is disabled by default unless ENABLE_INBOUND_AUTO_REPLY=true.
"""

import asyncio
import logging
import os
from datetime import date
from typing import Optional
from sqlalchemy.orm import Session

import models
import whatsapp_cloud

logger = logging.getLogger("whatsapp_reply_handler")


def _build_safe_reply(db: Session, msg: models.InboundWebhookMessage) -> Optional[str]:
    text = (msg.text_body or "").strip().lower()
    if not text or not msg.gym_id or not msg.sender_phone:
        return None

    gym = db.query(models.Gym).filter(models.Gym.id == msg.gym_id).first()
    if not gym or gym.autopilot_enabled is False:
        return None

    member = db.query(models.Member).filter(
        models.Member.gym_id == gym.id,
        models.Member.phone.contains(msg.sender_phone[-10:])
    ).order_by(models.Member.id.desc()).first()

    if any(k in text for k in ("expiry", "expire", "validity", "plan", "membership")):
        if member and member.end_date:
            days_left = (member.end_date - date.today()).days
            status_str = f"{days_left} din bache hain" if days_left >= 0 else "expire ho chuka hai"
            return (
                f"Namaste {member.full_name} ji! 🙏\n"
                f"*{gym.name}* mein aapka plan: *{member.membership_type}*\n"
                f"Valid till: *{member.end_date}* ({status_str})."
            )
        return f"Namaste! *{gym.name}* mein abhi koi active membership date nahi mili. Reception se sampark karein."

    if any(k in text for k in ("timing", "time", "open", "hours", "slot")):
        start = gym.start_time or "06:00 AM"
        end = gym.end_time or "10:00 PM"
        days = gym.working_days or "Mon-Sat"
        return f"*{gym.name}* timings: {start} - {end} ({days})."

    if any(k in text for k in ("hi", "hello", "namaste", "help")):
        return (
            f"Namaste! *{gym.name}* AutoBiz Assistant mein aapka swagat hai.\n"
            f"Aap pooch sakte hain:\n"
            f"• *plan / expiry* — aapki membership validity\n"
            f"• *timing* — business hours"
        )

    return None


def handle_verified_inbound_message(db: Session, msg: models.InboundWebhookMessage) -> str:
    """Action handler compatible with whatsapp_processor.process_inbound_message()."""
    reply_text = _build_safe_reply(db, msg)
    if not reply_text:
        return "no_matching_intent"

    auto_reply_enabled = os.getenv("ENABLE_INBOUND_AUTO_REPLY", "false").lower() in ("true", "1", "yes")
    if not auto_reply_enabled:
        logger.info(f"Inbound auto-reply drafted for msg {msg.message_id} (sending disabled via env).")
        return "reply_drafted_sending_disabled"

    asyncio.run(whatsapp_cloud.send_whatsapp_message(
        to_phone=msg.sender_phone,
        message_text=reply_text,
        sender_name="AutoBiz AI",
        channel="channel_2",
        gym_id=msg.gym_id,
    ))
    return "reply_dispatched"
