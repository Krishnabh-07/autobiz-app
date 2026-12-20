"""
whatsapp_parser.py — Meta WhatsApp Cloud API Webhook Event Parser
Safely extracts inbound messages, delivery statuses, and sender metadata
from raw Meta webhook JSON payloads.
"""

from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any
import logging

logger = logging.getLogger("whatsapp_parser")


@dataclass
class ParsedWhatsAppMessage:
    message_id: str
    from_phone: str
    phone_number_id: Optional[str] = None
    timestamp: Optional[str] = None
    message_type: str = "text"
    text_body: Optional[str] = None
    sender_name: Optional[str] = None
    raw_message: Optional[Dict[str, Any]] = field(default=None, repr=False)


@dataclass
class ParsedWhatsAppStatus:
    status_id: str
    status: str
    recipient_id: str
    timestamp: Optional[str] = None
    phone_number_id: Optional[str] = None
    raw_status: Optional[Dict[str, Any]] = field(default=None, repr=False)


@dataclass
class ParsedWebhookPayload:
    messages: List[ParsedWhatsAppMessage] = field(default_factory=list)
    statuses: List[ParsedWhatsAppStatus] = field(default_factory=list)
    is_valid_structure: bool = True
    error_detail: Optional[str] = None


def parse_whatsapp_webhook(payload: Any) -> ParsedWebhookPayload:
    """
    Parses a raw Meta WhatsApp Cloud API webhook JSON payload.
    Safely iterates through multiple entries, changes, messages, and statuses.
    Handles non-text messages without throwing exceptions.
    """
    if not isinstance(payload, dict):
        return ParsedWebhookPayload(
            messages=[],
            statuses=[],
            is_valid_structure=False,
            error_detail="Payload must be a JSON object"
        )

    parsed_messages: List[ParsedWhatsAppMessage] = []
    parsed_statuses: List[ParsedWhatsAppStatus] = []

    entries = payload.get("entry")
    if not isinstance(entries, list):
        # Empty or non-standard structure (e.g., test ping or empty object)
        return ParsedWebhookPayload(
            messages=[],
            statuses=[],
            is_valid_structure=True
        )

    for entry in entries:
        if not isinstance(entry, dict):
            continue

        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue

        for change in changes:
            if not isinstance(change, dict):
                continue

            value = change.get("value")
            if not isinstance(value, dict):
                continue

            # Extract phone_number_id from metadata if present
            metadata = value.get("metadata")
            phone_number_id: Optional[str] = None
            if isinstance(metadata, dict):
                raw_pnid = metadata.get("phone_number_id")
                if raw_pnid is not None:
                    phone_number_id = str(raw_pnid).strip() or None

            # Build contacts lookup map: wa_id -> profile name
            contacts_map: Dict[str, str] = {}
            contacts = value.get("contacts")
            if isinstance(contacts, list):
                for contact in contacts:
                    if isinstance(contact, dict):
                        wa_id = str(contact.get("wa_id", "")).strip()
                        profile = contact.get("profile")
                        if isinstance(profile, dict):
                            name = profile.get("name")
                            if wa_id and name:
                                contacts_map[wa_id] = str(name).strip()

            # 1. Parse incoming customer messages
            raw_messages = value.get("messages")
            if isinstance(raw_messages, list):
                for msg in raw_messages:
                    if not isinstance(msg, dict):
                        continue

                    msg_id = msg.get("id")
                    from_phone = msg.get("from")
                    if not msg_id or not from_phone:
                        # Malformed or missing essential identifiers
                        continue

                    msg_id_str = str(msg_id).strip()
                    from_phone_str = str(from_phone).strip()
                    msg_type = str(msg.get("type", "unknown")).lower()
                    timestamp_str = str(msg.get("timestamp", "")) if msg.get("timestamp") else None
                    sender_name = contacts_map.get(from_phone_str)

                    # Extract text content safely based on message type
                    text_body: Optional[str] = None
                    if msg_type == "text":
                        text_obj = msg.get("text")
                        if isinstance(text_obj, dict):
                            raw_body = text_obj.get("body")
                            if raw_body is not None:
                                text_body = str(raw_body).strip()
                    elif msg_type == "interactive":
                        # Interactive button or list reply
                        interactive_obj = msg.get("interactive")
                        if isinstance(interactive_obj, dict):
                            btn_reply = interactive_obj.get("button_reply")
                            list_reply = interactive_obj.get("list_reply")
                            if isinstance(btn_reply, dict) and btn_reply.get("title"):
                                text_body = str(btn_reply.get("title")).strip()
                            elif isinstance(list_reply, dict) and list_reply.get("title"):
                                text_body = str(list_reply.get("title")).strip()
                    elif msg_type == "button":
                        btn_obj = msg.get("button")
                        if isinstance(btn_obj, dict) and btn_obj.get("text"):
                            text_body = str(btn_obj.get("text")).strip()

                    parsed_messages.append(
                        ParsedWhatsAppMessage(
                            message_id=msg_id_str,
                            from_phone=from_phone_str,
                            phone_number_id=phone_number_id,
                            timestamp=timestamp_str,
                            message_type=msg_type,
                            text_body=text_body,
                            sender_name=sender_name,
                            raw_message=msg
                        )
                    )

            # 2. Parse delivery status updates
            raw_statuses = value.get("statuses")
            if isinstance(raw_statuses, list):
                for st in raw_statuses:
                    if not isinstance(st, dict):
                        continue

                    st_id = st.get("id")
                    st_status = st.get("status")
                    st_recipient = st.get("recipient_id")
                    if not st_id or not st_status:
                        continue

                    parsed_statuses.append(
                        ParsedWhatsAppStatus(
                            status_id=str(st_id).strip(),
                            status=str(st_status).strip(),
                            recipient_id=str(st_recipient).strip() if st_recipient else "",
                            timestamp=str(st.get("timestamp", "")) if st.get("timestamp") else None,
                            phone_number_id=phone_number_id,
                            raw_status=st
                        )
                    )

    return ParsedWebhookPayload(
        messages=parsed_messages,
        statuses=parsed_statuses,
        is_valid_structure=True
    )
