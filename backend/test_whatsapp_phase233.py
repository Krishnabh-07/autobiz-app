"""
test_whatsapp_phase233.py — Phase 2.3.5 Security Hardening & Tenant Resolution Tests

Comprehensive test suite covering Phase 2.3.3 and Phase 2.3.5 security requirements:
- A spoofed [BIZ:id] or [GYM:id] cannot authorize private tenant access.
- An unknown sender with a valid-looking tag cannot become an authenticated customer.
- Existing eligible single-tenant phone routing still works.
- Multi-tenant phone collisions fail closed.
- Inactive-only member matches do not authorize active-member routing.
- Migration failures are logged and surfaced safely.
- Existing GET verification, POST HMAC validation, parser, and deduplication tests still pass.

Designed for standard library unittest with zero additional network or socket requirements.
"""

import os
import sys
import hmac
import hashlib
import json
import logging
import unittest
from datetime import date, timedelta
from unittest.mock import patch, MagicMock

# Ensure backend dir is on sys.path
_backend_dir = os.path.dirname(os.path.abspath(__file__))
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from fastapi import HTTPException

from database import Base
import models
import whatsapp_routes
from main import run_schema_migrations, _migrate_table_columns
from whatsapp_parser import parse_whatsapp_webhook
from whatsapp_tenant_resolver import (
    TenantResolutionResult,
    normalize_phone_variants,
    is_gym_subscription_eligible,
    resolve_tenant,
    _DEDICATED_PHONE_NUMBER_MAP,
)


def create_gym(db: Session, **kwargs) -> models.Gym:
    """Helper to create a Gym with sensible defaults."""
    defaults = {
        "name": "Test Gym",
        "owner_name": "Test Owner",
        "phone": "9876543210",
        "email": f"test_{os.urandom(4).hex()}@example.com",
        "subscription_status": "active",
        "subscription_start": date.today() - timedelta(days=30),
        "subscription_end": date.today() + timedelta(days=30),
    }
    defaults.update(kwargs)
    gym = models.Gym(**defaults)
    db.add(gym)
    db.commit()
    db.refresh(gym)
    return gym


def create_member(db: Session, gym_id: int, phone: str, **kwargs) -> models.Member:
    """Helper to create a Member."""
    defaults = {
        "gym_id": gym_id,
        "full_name": "Test Member",
        "phone": phone,
        "is_active": True,
        "start_date": date.today() - timedelta(days=10),
        "end_date": date.today() + timedelta(days=20),
    }
    defaults.update(kwargs)
    member = models.Member(**defaults)
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


def create_lead(db: Session, gym_id: int, phone: str, **kwargs) -> models.Lead:
    """Helper to create a Lead."""
    defaults = {
        "gym_id": gym_id,
        "name": "Test Lead",
        "phone": phone,
    }
    defaults.update(kwargs)
    lead = models.Lead(**defaults)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def build_webhook_payload(
    message_id: str = "wamid.test123",
    from_phone: str = "919876543210",
    text_body: str = "Hello",
    phone_number_id: str = "shared_platform_number_789",
) -> dict:
    """Builds a valid Meta WhatsApp Cloud API webhook payload."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "entry_id_1",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "display_phone_number": "+1234567890",
                        "phone_number_id": phone_number_id
                    },
                    "contacts": [{
                        "profile": {"name": "Test User"},
                        "wa_id": from_phone
                    }],
                    "messages": [{
                        "id": message_id,
                        "from": from_phone,
                        "timestamp": "1698700000",
                        "type": "text",
                        "text": {"body": text_body}
                    }]
                },
                "field": "messages"
            }]
        }]
    }


def sign_payload(payload_bytes: bytes, secret: str = "test_app_secret_456") -> str:
    """Creates a valid X-Hub-Signature-256 header value."""
    h = hmac.new(secret.encode("utf-8"), msg=payload_bytes, digestmod=hashlib.sha256).hexdigest()
    return f"sha256={h}"


class DirectTestClient:
    """
    Direct in-process test client for whatsapp routes.
    Invokes route functions synchronously without requiring loopback sockets or anyio.
    """
    def __init__(self, db: Session):
        self.db = db

    def get(self, path: str, params: dict = None):
        params = params or {}
        if path == "/whatsapp/webhook":
            try:
                res = whatsapp_routes.verify_webhook(
                    hub_mode=params.get("hub.mode"),
                    hub_verify_token=params.get("hub.verify_token"),
                    hub_challenge=params.get("hub.challenge")
                )
                class SuccessResp:
                    status_code = res.status_code
                    text = res.body.decode("utf-8") if isinstance(res.body, bytes) else str(res.body)
                return SuccessResp()
            except HTTPException as e:
                class ErrorResp:
                    status_code = e.status_code
                    text = str(e.detail)
                return ErrorResp()
        raise ValueError(f"Unknown GET path: {path}")

    def post(self, path: str, content: bytes = b"", headers: dict = None):
        headers = headers or {}
        if path == "/whatsapp/webhook":
            class MockRequest:
                def __init__(self, c: bytes, h: dict):
                    self._c = c
                    self.headers = {k.lower(): v for k, v in h.items()}

                async def body(self):
                    return self._c

            req = MockRequest(content, headers)
            try:
                coro = whatsapp_routes.receive_webhook(req, self.db)
                try:
                    res = coro.send(None)
                except StopIteration as si:
                    res = si.value
                class SuccessResp:
                    status_code = 200
                    def json(self):
                        return res
                return SuccessResp()
            except HTTPException as e:
                class ErrorResp:
                    status_code = e.status_code
                    text = str(e.detail)
                return ErrorResp()
        raise ValueError(f"Unknown POST path: {path}")


class BaseDBTestCase(unittest.TestCase):
    """Base test case providing an isolated in-memory SQLite database per test."""

    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

        self.env_patcher = patch.dict(os.environ, {
            "WHATSAPP_WEBHOOK_VERIFY_TOKEN": "test_verify_token_123",
            "WHATSAPP_APP_SECRET": "test_app_secret_456",
            "WHATSAPP_PHONE_NUMBER_ID": "shared_platform_number_789",
        })
        self.env_patcher.start()

        self.client = DirectTestClient(self.db)

    def tearDown(self):
        self.env_patcher.stop()
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()
        _DEDICATED_PHONE_NUMBER_MAP.clear()


# =====================================================================
# --- 1. PHONE NORMALIZATION TESTS ---
# =====================================================================

class TestPhoneNormalization(unittest.TestCase):
    def test_10_digit_generates_91_prefix(self):
        variants = normalize_phone_variants("9876543210")
        self.assertIn("9876543210", variants)
        self.assertIn("919876543210", variants)

    def test_12_digit_91_prefix_generates_10_digit(self):
        variants = normalize_phone_variants("919876543210")
        self.assertIn("919876543210", variants)
        self.assertIn("9876543210", variants)

    def test_with_country_code_plus(self):
        variants = normalize_phone_variants("+919876543210")
        self.assertIn("919876543210", variants)
        self.assertIn("9876543210", variants)

    def test_with_dashes_and_spaces(self):
        variants = normalize_phone_variants("+91-987-654-3210")
        self.assertIn("919876543210", variants)

    def test_empty_returns_empty(self):
        self.assertEqual(normalize_phone_variants(""), set())
        self.assertEqual(normalize_phone_variants(None), set())

    def test_non_10_non_12_digit_stays_as_is(self):
        variants = normalize_phone_variants("12345678901")
        self.assertIn("12345678901", variants)
        self.assertEqual(len(variants), 1)

    def test_whitespace_only_returns_empty(self):
        self.assertEqual(normalize_phone_variants("   "), set())


# =====================================================================
# --- 2. GYM SUBSCRIPTION ELIGIBILITY TESTS ---
# =====================================================================

class TestGymSubscriptionEligibility(BaseDBTestCase):
    def test_active_gym_is_eligible(self):
        gym = create_gym(self.db, subscription_status="active")
        self.assertTrue(is_gym_subscription_eligible(gym))

    def test_trial_gym_is_eligible(self):
        gym = create_gym(self.db, subscription_status="trial")
        self.assertTrue(is_gym_subscription_eligible(gym))

    def test_expired_status_not_eligible(self):
        gym = create_gym(self.db, subscription_status="expired")
        self.assertFalse(is_gym_subscription_eligible(gym))

    def test_expired_date_not_eligible(self):
        gym = create_gym(
            self.db,
            subscription_status="active",
            subscription_end=date.today() - timedelta(days=1)
        )
        self.assertFalse(is_gym_subscription_eligible(gym))

    def test_none_gym_not_eligible(self):
        self.assertFalse(is_gym_subscription_eligible(None))


# =====================================================================
# --- 3. TENANT RESOLUTION: SINGLE MATCH & AUTHENTICATION (FIX 1) ---
# =====================================================================

class TestTenantResolutionSingleMatch(BaseDBTestCase):
    def test_single_member_match_resolves_and_authenticates(self):
        """Existing eligible single-tenant phone routing still works and authenticates customer."""
        gym = create_gym(self.db, name="Gym Alpha")
        create_member(self.db, gym.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym.id)
        self.assertEqual(result.resolution_method, "PHONE")
        self.assertTrue(result.is_authenticated_customer)
        self.assertTrue(result.can_access_private_data)
        self.assertFalse(result.is_ambiguous)

    def test_single_lead_match_resolves(self):
        """Single active lead resolves via phone matching."""
        gym = create_gym(self.db, name="Gym Beta")
        create_lead(self.db, gym.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym.id)
        self.assertEqual(result.resolution_method, "PHONE")
        self.assertTrue(result.is_authenticated_customer)
        self.assertTrue(result.can_access_private_data)

    def test_member_and_lead_same_gym_resolves_single(self):
        """Phone shared between Member and Lead for the same gym resolves to one distinct gym."""
        gym = create_gym(self.db, name="Gym Gamma")
        create_member(self.db, gym.id, "919876543210")
        create_lead(self.db, gym.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym.id)
        self.assertTrue(result.is_authenticated_customer)
        self.assertTrue(result.can_access_private_data)
        self.assertFalse(result.is_ambiguous)

    def test_member_matching_own_tag_authenticates(self):
        """Member providing tag of their own gym authenticates cleanly."""
        gym = create_gym(self.db, name="Tagged Gym")
        create_member(self.db, gym.id, "919876543210")
        tag_text = f"Hello [BIZ:{gym.id}] booking question"

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=tag_text)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym.id)
        self.assertEqual(result.resolution_method, "PHONE")
        self.assertTrue(result.is_authenticated_customer)
        self.assertTrue(result.can_access_private_data)


# =====================================================================
# --- 4. PHASE 2.3.5 FIX 1: UNTRUSTED BUSINESS-TAG HARDENING ---
# =====================================================================

class TestUntrustedBusinessTagHardening(BaseDBTestCase):
    def test_unknown_sender_valid_tag_cannot_become_authenticated_customer(self):
        """An unknown sender with a valid-looking tag cannot become an authenticated customer."""
        gym = create_gym(self.db, name="Target Gym")
        # Sender 910000000000 is not in Member or Lead records of any gym
        result = resolve_tenant(self.db, from_phone="910000000000", text_body=f"[BIZ:{gym.id}]")

        # Classifies as untrusted public lead candidate
        self.assertEqual(result.gym_id, gym.id)
        self.assertEqual(result.resolution_method, "TAG")
        self.assertFalse(result.is_authenticated_customer, "Tag alone must not prove customer identity")
        self.assertFalse(result.can_access_private_data, "Tag alone must not authorize private data access")
        self.assertFalse(result.can_proceed, "Tag-only resolution must not proceed with automated replies/bookings")

    def test_spoofed_tag_cannot_authorize_private_tenant_access(self):
        """A customer of Gym 1 sending tag [BIZ:gym2.id] cannot authorize private access to Gym 2."""
        gym1 = create_gym(self.db, name="Gym One", email="g1@test.com")
        gym2 = create_gym(self.db, name="Gym Two", email="g2@test.com")
        create_member(self.db, gym1.id, "919876543210")

        # Member of gym 1 attempts to use gym 2's tag
        result = resolve_tenant(
            self.db,
            from_phone="919876543210",
            text_body=f"Hello [BIZ:{gym2.id}] show me private records"
        )
        self.assertFalse(result.can_access_private_data, "Spoofed tag must never authorize private data access")
        self.assertFalse(result.is_authenticated_customer, "Spoofed tag must not authenticate customer for target gym")
        self.assertFalse(result.can_proceed, "Spoofed tag processing must not proceed")
        self.assertNotEqual(result.gym_id, gym2.id, "Must not route to spoofed gym")

    def test_tag_alone_cannot_access_private_data(self):
        """Tag-only resolution strictly denies private tenant access."""
        gym = create_gym(self.db, name="Private Gym")
        result = resolve_tenant(self.db, from_phone="918888888888", text_body=f"[GYM:{gym.id}]")
        self.assertFalse(result.can_access_private_data)
        self.assertFalse(result.is_authenticated_customer)
        self.assertFalse(result.can_proceed)


# =====================================================================
# --- 5. PHASE 2.3.5 FIX 3: HISTORICAL INACTIVE MEMBERS ---
# =====================================================================

class TestHistoricalInactiveMembers(BaseDBTestCase):
    def test_inactive_only_member_matches_do_not_authorize_active_member_routing(self):
        """Inactive-only member matches do not authorize active-member routing."""
        gym = create_gym(self.db, name="Old Gym")
        # Historical churned member with is_active = False
        create_member(self.db, gym.id, "919876543210", is_active=False)

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertFalse(result.can_proceed, "Inactive-only member must fail closed")
        self.assertFalse(result.is_authenticated_customer)
        self.assertFalse(result.can_access_private_data)
        self.assertIsNone(result.gym_id)
        self.assertEqual(result.resolution_method, "UNRESOLVED")

    def test_inactive_in_one_active_in_another_resolves_to_active(self):
        """Inactive member in Gym 1 + Active member in Gym 2 resolves cleanly to Gym 2 without false collision."""
        gym1 = create_gym(self.db, name="Past Gym", email="past@test.com")
        gym2 = create_gym(self.db, name="Current Gym", email="curr@test.com")
        create_member(self.db, gym1.id, "919876543210", is_active=False)
        create_member(self.db, gym2.id, "919876543210", is_active=True)

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym2.id, "Must resolve to the currently active gym")
        self.assertTrue(result.is_authenticated_customer)
        self.assertTrue(result.can_access_private_data)
        self.assertFalse(result.is_ambiguous)

    def test_inactive_member_and_active_lead_resolves_to_lead(self):
        """Inactive member at Gym 1 + active Lead at Gym 2 resolves to Gym 2."""
        gym1 = create_gym(self.db, name="Churned Gym", email="churn@test.com")
        gym2 = create_gym(self.db, name="Lead Gym", email="lead@test.com")
        create_member(self.db, gym1.id, "919876543210", is_active=False)
        create_lead(self.db, gym2.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym2.id)


# =====================================================================
# --- 6. MULTI-TENANT AMBIGUITY (FAIL CLOSED) ---
# =====================================================================

class TestTenantResolutionMultipleMatch(BaseDBTestCase):
    def test_multiple_active_gym_match_fails_closed(self):
        """Multi-tenant phone collisions fail closed."""
        gym1 = create_gym(self.db, name="Gym One", email="one@test.com")
        gym2 = create_gym(self.db, name="Gym Two", email="two@test.com")
        create_member(self.db, gym1.id, "919876543210", is_active=True)
        create_member(self.db, gym2.id, "919876543210", is_active=True)

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertFalse(result.can_proceed)
        self.assertTrue(result.is_ambiguous)
        self.assertIsNone(result.gym_id)
        self.assertFalse(result.can_access_private_data)
        self.assertFalse(result.is_authenticated_customer)
        self.assertEqual(result.resolution_method, "PHONE")

    def test_active_member_in_one_lead_in_another_fails_closed(self):
        """Active member in gym1, lead in gym2 -> ambiguous -> fail closed."""
        gym1 = create_gym(self.db, name="Gym A", email="a@test.com")
        gym2 = create_gym(self.db, name="Gym B", email="b@test.com")
        create_member(self.db, gym1.id, "919876543210", is_active=True)
        create_lead(self.db, gym2.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertFalse(result.can_proceed)
        self.assertTrue(result.is_ambiguous)
        self.assertIsNone(result.gym_id)


# =====================================================================
# --- 7. NO-MATCH RESOLUTION ---
# =====================================================================

class TestTenantResolutionNoMatch(BaseDBTestCase):
    def test_unknown_phone_fails_closed(self):
        """No match -> fail closed."""
        create_gym(self.db, name="Some Gym")

        result = resolve_tenant(self.db, from_phone="910000000000", text_body=None)
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)
        self.assertEqual(result.resolution_method, "UNRESOLVED")
        self.assertFalse(result.is_ambiguous)

    def test_no_text_no_phone_fails_closed(self):
        """Completely empty inputs fail closed."""
        result = resolve_tenant(self.db, from_phone=None, text_body=None)
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)

    def test_empty_phone_fails_closed(self):
        result = resolve_tenant(self.db, from_phone="", text_body=None)
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)


# =====================================================================
# --- 8. BUSINESS TAG DELIMITER & ELIGIBILITY VALIDATION ---
# =====================================================================

class TestTagValidation(BaseDBTestCase):
    def test_malformed_tag_not_matched(self):
        """Tags without strict delimiters are not recognized."""
        create_gym(self.db, name="Gym")
        bad_tags = [
            "BIZ:1",          # no brackets
            "(BIZ:1)",        # wrong brackets
            "{BIZ:1}",        # wrong brackets
            "[BIZ1]",         # no colon
            "[BIZ: 1]",       # space after colon
            "[BUSINESS:1]",   # wrong prefix
            "[biz:]",         # no ID
            "[BIZ:abc]",      # non-numeric
            "[[BIZ:1]]",      # double brackets
            "[BIZ:1 ]",       # trailing space in brackets
        ]
        for tag in bad_tags:
            result = resolve_tenant(self.db, from_phone="910000000000", text_body=tag)
            self.assertFalse(result.can_proceed, f"Malformed tag '{tag}' should not resolve")

    def test_forged_tag_nonexistent_gym(self):
        """Tag referencing a non-existent gym ID fails closed."""
        result = resolve_tenant(self.db, from_phone="910000000000", text_body="[BIZ:999999]")
        self.assertFalse(result.can_proceed)
        self.assertEqual(result.resolution_method, "TAG")
        self.assertIsNone(result.gym_id)

    def test_forged_tag_overflow_id(self):
        """Tag with excessively large ID is rejected by regex (max 8 digits)."""
        result = resolve_tenant(self.db, from_phone="910000000000", text_body="[BIZ:123456789]")
        self.assertFalse(result.can_proceed)

    def test_tag_with_inactive_gym(self):
        """Tag referencing an expired gym fails closed."""
        gym = create_gym(
            self.db,
            name="Expired Gym",
            subscription_status="expired"
        )
        result = resolve_tenant(
            self.db,
            from_phone="910000000000",
            text_body=f"[BIZ:{gym.id}]"
        )
        self.assertFalse(result.can_proceed)
        self.assertEqual(result.resolution_method, "TAG")
        self.assertIsNone(result.gym_id)

    def test_tag_with_expired_subscription_end(self):
        """Tag referencing a gym with past subscription_end fails closed."""
        gym = create_gym(
            self.db,
            name="Past Gym",
            subscription_status="active",
            subscription_end=date.today() - timedelta(days=1)
        )
        result = resolve_tenant(
            self.db,
            from_phone="910000000000",
            text_body=f"[GYM:{gym.id}]"
        )
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)


# =====================================================================
# --- 9. SHARED phone_number_id SAFETY ---
# =====================================================================

class TestSharedPhoneNumberId(BaseDBTestCase):
    def test_shared_platform_number_does_not_identify_gym(self):
        """The shared WHATSAPP_PHONE_NUMBER_ID must NOT be used to identify an individual gym."""
        create_gym(self.db, name="Gym X")
        result = resolve_tenant(
            self.db,
            from_phone="910000000000",
            text_body=None,
            phone_number_id="shared_platform_number_789"
        )
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)

    def test_unknown_phone_number_id_does_not_resolve(self):
        """An unknown phone_number_id that's not in the dedicated map doesn't resolve."""
        create_gym(self.db, name="Gym Y")
        result = resolve_tenant(
            self.db,
            from_phone="910000000000",
            text_body=None,
            phone_number_id="some_random_pnid_999"
        )
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)

    def test_dedicated_number_resolves_when_configured(self):
        """If a dedicated number IS in the map, it resolves to the gym."""
        gym = create_gym(self.db, name="Dedicated Gym")
        _DEDICATED_PHONE_NUMBER_MAP["dedicated_pnid_42"] = gym.id
        try:
            result = resolve_tenant(
                self.db,
                from_phone="910000000000",
                text_body=None,
                phone_number_id="dedicated_pnid_42"
            )
            self.assertTrue(result.can_proceed)
            self.assertEqual(result.gym_id, gym.id)
            self.assertEqual(result.resolution_method, "DEDICATED_NUMBER")
            self.assertFalse(result.can_access_private_data)
        finally:
            _DEDICATED_PHONE_NUMBER_MAP.pop("dedicated_pnid_42", None)


# =====================================================================
# --- 10. PARSER TESTS ---
# =====================================================================

class TestWhatsAppParser(unittest.TestCase):
    def test_valid_text_message_parsed(self):
        payload = build_webhook_payload(
            message_id="wamid.abc123",
            from_phone="919876543210",
            text_body="Hello world"
        )
        result = parse_whatsapp_webhook(payload)
        self.assertTrue(result.is_valid_structure)
        self.assertEqual(len(result.messages), 1)
        msg = result.messages[0]
        self.assertEqual(msg.message_id, "wamid.abc123")
        self.assertEqual(msg.from_phone, "919876543210")
        self.assertEqual(msg.text_body, "Hello world")
        self.assertEqual(msg.phone_number_id, "shared_platform_number_789")

    def test_empty_payload_returns_valid_empty(self):
        result = parse_whatsapp_webhook({})
        self.assertTrue(result.is_valid_structure)
        self.assertEqual(len(result.messages), 0)

    def test_non_dict_payload_returns_invalid(self):
        result = parse_whatsapp_webhook("not a dict")
        self.assertFalse(result.is_valid_structure)

    def test_status_update_parsed(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "123"},
                        "statuses": [{
                            "id": "wamid.status1",
                            "status": "delivered",
                            "recipient_id": "919876543210",
                            "timestamp": "1698700000"
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        result = parse_whatsapp_webhook(payload)
        self.assertEqual(len(result.statuses), 1)
        self.assertEqual(result.statuses[0].status, "delivered")


# =====================================================================
# --- 11. WEBHOOK GET VERIFICATION TESTS ---
# =====================================================================

class TestWebhookGetVerification(BaseDBTestCase):
    def test_valid_verification_returns_challenge(self):
        response = self.client.get(
            "/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "test_verify_token_123",
                "hub.challenge": "challenge_value_42"
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "challenge_value_42")

    def test_wrong_token_rejected(self):
        response = self.client.get(
            "/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong_token",
                "hub.challenge": "challenge_value_42"
            }
        )
        self.assertEqual(response.status_code, 403)

    def test_missing_mode_rejected(self):
        response = self.client.get(
            "/whatsapp/webhook",
            params={
                "hub.verify_token": "test_verify_token_123",
                "hub.challenge": "challenge_value_42"
            }
        )
        self.assertEqual(response.status_code, 403)

    def test_missing_challenge_rejected(self):
        response = self.client.get(
            "/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "test_verify_token_123",
            }
        )
        self.assertEqual(response.status_code, 403)


# =====================================================================
# --- 12. WEBHOOK POST HMAC SECURITY TESTS ---
# =====================================================================

class TestWebhookPostHMAC(BaseDBTestCase):
    def test_valid_hmac_accepted(self):
        payload = build_webhook_payload()
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)

        response = self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )
        self.assertEqual(response.status_code, 200)

    def test_invalid_hmac_rejected(self):
        payload = build_webhook_payload()
        body = json.dumps(payload).encode("utf-8")

        response = self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=invalid_hash"
            }
        )
        self.assertEqual(response.status_code, 403)

    def test_missing_signature_rejected(self):
        payload = build_webhook_payload()
        body = json.dumps(payload).encode("utf-8")

        response = self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={"Content-Type": "application/json"}
        )
        self.assertEqual(response.status_code, 403)

    def test_malformed_json_rejected(self):
        body = b"this is not json"
        signature = sign_payload(body)

        response = self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )
        self.assertEqual(response.status_code, 400)


# =====================================================================
# --- 13. DEDUPLICATION TESTS ---
# =====================================================================

class TestDeduplication(BaseDBTestCase):
    def test_first_message_recorded(self):
        payload = build_webhook_payload(message_id="wamid.first_msg")
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)

        response = self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )
        self.assertEqual(response.status_code, 200)

        record = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.first_msg"
        ).first()
        self.assertIsNotNone(record)
        self.assertEqual(record.sender_phone, "919876543210")

    def test_duplicate_delivery_preserves_existing_record(self):
        """
        Duplicate webhook delivery preserves the existing record and resolution.
        The second delivery must NOT overwrite the first.
        """
        gym = create_gym(self.db, name="Dedup Gym")
        create_member(self.db, gym.id, "919876543210")

        payload = build_webhook_payload(
            message_id="wamid.dedup_test",
            from_phone="919876543210",
            text_body="Test dedup"
        )
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": signature
        }

        # First delivery
        resp1 = self.client.post("/whatsapp/webhook", content=body, headers=headers)
        self.assertEqual(resp1.status_code, 200)

        record1 = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.dedup_test"
        ).first()
        self.assertIsNotNone(record1)
        self.assertEqual(record1.gym_id, gym.id)
        self.assertEqual(record1.resolution_status, "resolved")
        original_id = record1.id

        # Second delivery (duplicate)
        resp2 = self.client.post("/whatsapp/webhook", content=body, headers=headers)
        self.assertEqual(resp2.status_code, 200)

        # Verify the same record is preserved
        record2 = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.dedup_test"
        ).first()
        self.assertEqual(record2.id, original_id)
        self.assertEqual(record2.gym_id, gym.id)
        self.assertEqual(record2.resolution_status, "resolved")

        # Only one record exists
        count = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.dedup_test"
        ).count()
        self.assertEqual(count, 1)


# =====================================================================
# --- 14. RESOLUTION PERSISTENCE & UNTRUSTED LEAD CLASSIFICATION ---
# =====================================================================

class TestResolutionPersistence(BaseDBTestCase):
    def test_resolved_message_has_gym_id(self):
        gym = create_gym(self.db, name="Persist Gym")
        create_member(self.db, gym.id, "919876543210")

        payload = build_webhook_payload(
            message_id="wamid.resolved_msg",
            from_phone="919876543210"
        )
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)

        self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )

        record = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.resolved_msg"
        ).first()
        self.assertIsNotNone(record)
        self.assertEqual(record.gym_id, gym.id)
        self.assertEqual(record.resolution_status, "resolved")
        self.assertEqual(record.resolution_method, "PHONE")

    def test_unresolved_message_has_no_gym_id(self):
        payload = build_webhook_payload(
            message_id="wamid.unresolved_msg",
            from_phone="910000000000"
        )
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)

        self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )

        record = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.unresolved_msg"
        ).first()
        self.assertIsNotNone(record)
        self.assertIsNone(record.gym_id)
        self.assertEqual(record.resolution_status, "unresolved")

    def test_ambiguous_message_persisted(self):
        gym1 = create_gym(self.db, name="Amb Gym 1", email="amb1@test.com")
        gym2 = create_gym(self.db, name="Amb Gym 2", email="amb2@test.com")
        create_member(self.db, gym1.id, "919876543210")
        create_member(self.db, gym2.id, "919876543210")

        payload = build_webhook_payload(
            message_id="wamid.ambiguous_msg",
            from_phone="919876543210"
        )
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)

        self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )

        record = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.ambiguous_msg"
        ).first()
        self.assertIsNotNone(record)
        self.assertIsNone(record.gym_id)
        self.assertEqual(record.resolution_status, "ambiguous")

    def test_tag_resolved_message_persisted_as_untrusted_lead(self):
        """Unknown sender with valid tag is persisted with resolution_status='untrusted_lead'."""
        gym = create_gym(self.db, name="Tag Persist Gym")

        payload = build_webhook_payload(
            message_id="wamid.tag_resolved",
            from_phone="910000000000",
            text_body=f"Hi [BIZ:{gym.id}] booking please"
        )
        body = json.dumps(payload).encode("utf-8")
        signature = sign_payload(body)

        self.client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": signature
            }
        )

        record = self.db.query(models.InboundWebhookMessage).filter(
            models.InboundWebhookMessage.message_id == "wamid.tag_resolved"
        ).first()
        self.assertIsNotNone(record)
        self.assertEqual(record.gym_id, gym.id)
        self.assertEqual(record.resolution_status, "untrusted_lead")
        self.assertEqual(record.resolution_method, "TAG")


# =====================================================================
# --- 15. PHASE 2.3.5 FIX 2: MIGRATION ERROR VISIBILITY TESTS ---
# =====================================================================

class TestMigrationErrorVisibility(unittest.TestCase):
    def test_idempotent_migration_succeeds(self):
        """Migration runs idempotently on fresh and existing schemas."""
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=engine)
        try:
            # First run: applies any missing columns
            run_schema_migrations(engine)
            # Second run: idempotent, must not fail or duplicate
            run_schema_migrations(engine)
        finally:
            engine.dispose()

    def test_migration_failure_logged_and_surfaced_safely(self):
        """Migration failures are logged with operation details and raised without silent swallowing."""
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=engine)
        try:
            with engine.connect() as conn:
                # Deliberately attempt an invalid ALTER TABLE column definition
                with self.assertLogs("db_migrations", level="ERROR") as log_capture:
                    with self.assertRaises(RuntimeError) as cm:
                        _migrate_table_columns(
                            conn=conn,
                            dialect="sqlite",
                            table_name="gyms",
                            cols=[("test_broken_col", "INVALID_SQL_SYNTAX !!!")]
                        )

                    # Verify exception was raised
                    self.assertIn("Schema migration failed", str(cm.exception))
                    # Verify logger captured table and column name
                    log_output = "\n".join(log_capture.output)
                    self.assertIn("test_broken_col", log_output)
                    self.assertIn("gyms", log_output)
                    self.assertIn("Schema migration error", log_output)
                    # Verify no sensitive customer data or auth secrets leaked
                    self.assertNotIn("password", log_output.lower())
                    self.assertNotIn("api_key", log_output.lower())
                    self.assertNotIn("secret", log_output.lower())
                    self.assertNotIn("jwt", log_output.lower())
        finally:
            engine.dispose()


# =====================================================================
# --- 16. EDGE CASES ---
# =====================================================================

class TestEdgeCases(BaseDBTestCase):
    def test_only_inactive_gym_matches_phone_fails_closed(self):
        """A phone matching only expired gyms fails closed."""
        gym = create_gym(
            self.db,
            name="Dead Gym",
            subscription_status="expired"
        )
        create_member(self.db, gym.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertFalse(result.can_proceed)
        self.assertIsNone(result.gym_id)

    def test_mixed_active_inactive_resolves_to_active(self):
        """Phone matches 2 gyms, but only 1 is active -> resolves to the active one."""
        active_gym = create_gym(
            self.db,
            name="Active Gym",
            email="active@test.com",
            subscription_status="active"
        )
        expired_gym = create_gym(
            self.db,
            name="Expired Gym",
            email="expired@test.com",
            subscription_status="expired"
        )
        create_member(self.db, active_gym.id, "919876543210")
        create_member(self.db, expired_gym.id, "919876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, active_gym.id)
        self.assertTrue(result.is_authenticated_customer)

    def test_phone_normalization_matches_10digit_member(self):
        """A 12-digit sender phone matches a member stored as 10 digits."""
        gym = create_gym(self.db, name="Norm Gym")
        create_member(self.db, gym.id, "9876543210")

        result = resolve_tenant(self.db, from_phone="919876543210", text_body=None)
        self.assertTrue(result.can_proceed)
        self.assertEqual(result.gym_id, gym.id)
        self.assertTrue(result.is_authenticated_customer)

    def test_tag_with_embedded_text_classified_as_untrusted_lead(self):
        """Tag embedded in longer text for unknown sender is classified as untrusted public lead."""
        gym = create_gym(self.db, name="Embedded Gym")
        text = f"Hi there, I saw your ad [BIZ:{gym.id}] and want to join"

        result = resolve_tenant(self.db, from_phone="910000000000", text_body=text)
        self.assertEqual(result.gym_id, gym.id)
        self.assertEqual(result.resolution_method, "TAG")
        self.assertFalse(result.can_proceed)
        self.assertFalse(result.can_access_private_data)
        self.assertFalse(result.is_authenticated_customer)


if __name__ == "__main__":
    unittest.main(verbosity=2)
