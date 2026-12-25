"""
whatsapp_cloud.py — Official Meta WhatsApp Cloud API Dispatcher & Simulator
Handles automated background dispatch to real WhatsApp numbers via Meta Graph API
(supporting both pre-approved Template messages and session Text messages)
or simulated dispatch queue when credentials are in test mode.
"""

import os
import re
import httpx
import logging
from datetime import datetime
from typing import Optional, List

logger = logging.getLogger("whatsapp_cloud")

# Meta WhatsApp Cloud API Configuration
WHATSAPP_TOKEN = os.getenv("WHATSAPP_CLOUD_API_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
META_GRAPH_URL = f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_NUMBER_ID}/messages"

# In-memory fallback cache if DB is unavailable
DISPATCH_HISTORY = []


def normalize_phone(to_phone: str) -> str:
    """Normalizes a phone number to digits-only E.164 (without '+'). Returns '' if invalid."""
    digits = re.sub(r"\D", "", to_phone or "")
    if len(digits) == 10:
        return "91" + digits
    if 11 <= len(digits) <= 15:
        return digits
    return ""


def _build_whatsapp_payload(
    clean_phone: str,
    message_text: str,
    template_name: Optional[str] = None,
    template_params: Optional[List[str]] = None,
    language_code: str = "en",
) -> dict:
    """Builds a Meta Graph API message payload (template when provided, otherwise text)."""
    if template_name:
        template_obj = {
            "name": template_name,
            "language": {"code": language_code},
        }
        if template_params:
            template_obj["components"] = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(p)} for p in template_params],
                }
            ]
        return {
            "messaging_product": "whatsapp",
            "to": clean_phone,
            "type": "template",
            "template": template_obj,
        }

    return {
        "messaging_product": "whatsapp",
        "to": clean_phone,
        "type": "text",
        "text": {"body": message_text},
    }


def _persist_dispatch(record: dict, gym_id: Optional[int] = None):
    try:
        import database
        import models
        db = database.SessionLocal()
        try:
            row = models.WhatsAppDispatchLog(
                gym_id=gym_id,
                to_phone=record["to_phone"],
                sender=record["sender"],
                channel=record["channel"],
                message=record["message"],
                status=record["status"],
            )
            db.add(row)
            db.commit()
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Could not persist WhatsApp dispatch log to DB: {e}")


def _finalize_dispatch(dispatch_record: dict, gym_id: Optional[int] = None) -> dict:
    _persist_dispatch(dispatch_record, gym_id=gym_id)
    DISPATCH_HISTORY.insert(0, dispatch_record)
    if len(DISPATCH_HISTORY) > 100:
        DISPATCH_HISTORY.pop()
    return dispatch_record


def _prepare_dispatch(
    to_phone: str,
    message_text: str,
    sender_name: str,
    channel: str,
    gym_id: Optional[int],
) -> tuple[str, dict, str, str]:
    clean_phone = normalize_phone(to_phone)
    token = os.getenv("WHATSAPP_CLOUD_API_TOKEN", WHATSAPP_TOKEN)
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", WHATSAPP_PHONE_NUMBER_ID)

    dispatch_record = {
        "to_phone": clean_phone or (to_phone or ""),
        "sender": sender_name,
        "channel": channel,
        "gym_id": gym_id,
        "message": message_text,
        "status": "dispatched",
        "success": True,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    return clean_phone, dispatch_record, token, phone_id


async def send_whatsapp_message(
    to_phone: str,
    message_text: str,
    sender_name: str = "AutoBiz AI",
    channel: str = "channel_2",
    gym_id: Optional[int] = None,
    template_name: Optional[str] = None,
    template_params: Optional[List[str]] = None,
    language_code: str = "en",
):
    """
    Sends an automated WhatsApp message asynchronously.
    Uses Meta Cloud API template/text payload if configured, otherwise records simulated dispatch.
    """
    clean_phone, dispatch_record, token, phone_id = _prepare_dispatch(
        to_phone, message_text, sender_name, channel, gym_id
    )
    if not clean_phone:
        logger.warning(f"Skipping WhatsApp dispatch for invalid phone: {to_phone!r}")
        dispatch_record["status"] = "invalid_phone"
        dispatch_record["success"] = False
        return _finalize_dispatch(dispatch_record, gym_id=gym_id)

    if token and phone_id:
        graph_url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = _build_whatsapp_payload(clean_phone, message_text, template_name, template_params, language_code)
        try:
            async with httpx.AsyncClient() as client:
                res = await client.post(graph_url, headers=headers, json=payload, timeout=10.0)
            if res.status_code == 200:
                dispatch_record["status"] = "delivered_via_meta_api"
            else:
                logger.warning(f"Meta API error {res.status_code} for {clean_phone}: {res.text[:300]}")
                dispatch_record["status"] = f"meta_api_response_{res.status_code}"
                dispatch_record["success"] = False
        except Exception as e:
            logger.error(f"WhatsApp API dispatch error: {e}")
            dispatch_record["status"] = "meta_api_error"
            dispatch_record["success"] = False
    else:
        dispatch_record["status"] = "automated_background_dispatched"

    return _finalize_dispatch(dispatch_record, gym_id=gym_id)


def send_whatsapp_message_sync(
    to_phone: str,
    message_text: str,
    sender_name: str = "AutoBiz AI",
    channel: str = "channel_2",
    gym_id: Optional[int] = None,
    template_name: Optional[str] = None,
    template_params: Optional[List[str]] = None,
    language_code: str = "en",
):
    """
    Synchronous WhatsApp dispatcher for background scheduler jobs (avoids asyncio.run() per message).
    """
    clean_phone, dispatch_record, token, phone_id = _prepare_dispatch(
        to_phone, message_text, sender_name, channel, gym_id
    )
    if not clean_phone:
        logger.warning(f"Skipping WhatsApp dispatch for invalid phone: {to_phone!r}")
        dispatch_record["status"] = "invalid_phone"
        dispatch_record["success"] = False
        return _finalize_dispatch(dispatch_record, gym_id=gym_id)

    if token and phone_id:
        graph_url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = _build_whatsapp_payload(clean_phone, message_text, template_name, template_params, language_code)
        try:
            with httpx.Client() as client:
                res = client.post(graph_url, headers=headers, json=payload, timeout=10.0)
            if res.status_code == 200:
                dispatch_record["status"] = "delivered_via_meta_api"
            else:
                logger.warning(f"Meta API error {res.status_code} for {clean_phone}: {res.text[:300]}")
                dispatch_record["status"] = f"meta_api_response_{res.status_code}"
                dispatch_record["success"] = False
        except Exception as e:
            logger.error(f"WhatsApp API sync dispatch error: {e}")
            dispatch_record["status"] = "meta_api_error"
            dispatch_record["success"] = False
    else:
        dispatch_record["status"] = "automated_background_dispatched"

    return _finalize_dispatch(dispatch_record, gym_id=gym_id)


def get_dispatch_history(channel: Optional[str] = None, limit: int = 20, gym_id: Optional[int] = None):
    try:
        import database
        import models
        db = database.SessionLocal()
        try:
            q = db.query(models.WhatsAppDispatchLog)
            if channel:
                q = q.filter(models.WhatsAppDispatchLog.channel == channel)
            if gym_id is not None:
                q = q.filter(models.WhatsAppDispatchLog.gym_id == gym_id)
            rows = q.order_by(models.WhatsAppDispatchLog.created_at.desc()).limit(limit).all()
            if rows:
                return [
                    {
                        "to_phone": r.to_phone,
                        "sender": r.sender,
                        "channel": r.channel,
                        "gym_id": r.gym_id,
                        "message": r.message,
                        "status": r.status,
                        "timestamp": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "",
                    }
                    for r in rows
                ]
            if gym_id is not None:
                return []
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Falling back to in-memory dispatch history: {e}")

    items = DISPATCH_HISTORY
    if channel:
        items = [d for d in items if d.get("channel") == channel]
    if gym_id is not None:
        items = [d for d in items if d.get("gym_id") == gym_id]
    return items[:limit]
