"""
razorpay_service.py — Real Razorpay Checkout & Webhook Signature Verification
Gracefully reports unconfigured status when RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET
are not set in environment variables.
"""

import hashlib
import hmac
import logging
import os
from typing import Optional

logger = logging.getLogger("razorpay_service")

try:
    import razorpay
except ImportError:
    razorpay = None


def is_configured() -> bool:
    return bool(
        razorpay is not None
        and os.getenv("RAZORPAY_KEY_ID", "").strip()
        and os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    )


def get_client():
    if not is_configured():
        return None
    return razorpay.Client(
        auth=(os.getenv("RAZORPAY_KEY_ID", "").strip(), os.getenv("RAZORPAY_KEY_SECRET", "").strip())
    )


def create_order(amount_inr: float, receipt: str, notes: Optional[dict] = None) -> dict:
    """Creates a Razorpay order in paise. Raises RuntimeError if not configured."""
    client = get_client()
    if client is None:
        raise RuntimeError("Razorpay is not configured. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET.")

    amount_paise = int(round(float(amount_inr) * 100))
    if amount_paise < 100:
        raise ValueError("Minimum order amount is ₹1.00")

    return client.order.create({
        "amount": amount_paise,
        "currency": "INR",
        "receipt": receipt[:40],
        "notes": notes or {},
    })


def verify_payment_signature(order_id: str, payment_id: str, signature: str) -> bool:
    """Verifies Razorpay Checkout callback signature using HMAC-SHA256."""
    secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not secret or not order_id or not payment_id or not signature:
        return False
    body = f"{order_id}|{payment_id}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(raw_body: bytes, signature_header: str) -> bool:
    """Verifies Razorpay webhook X-Razorpay-Signature header using HMAC-SHA256."""
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not webhook_secret or not signature_header:
        return False
    expected = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)
