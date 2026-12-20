import hashlib
import hmac
import os
import sys
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_autobiz_ci.db")
os.environ.setdefault("ENABLE_SCHEDULER", "false")
os.environ.setdefault("SECRET_KEY", "ci_test_jwt_secret_key_for_pytest_only")
os.environ.setdefault("SUPER_ADMIN_KEY", "ci_test_superadmin_key_only")
os.environ.setdefault("ENVIRONMENT", "development")

BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import main  # noqa: E402
import razorpay_service  # noqa: E402

client = TestClient(main.app)


def test_public_explore_works_without_auth():
    res = client.get("/businesses/explore")
    assert res.status_code == 200
    assert isinstance(res.json(), list)


def test_protected_endpoints_require_auth():
    assert client.get("/members").status_code == 401
    assert client.get("/gyms").status_code == 403
    assert client.get("/whatsapp/scan-due-reminders").status_code == 403
    assert client.get("/whatsapp/dispatch-history").status_code == 403
    assert client.post("/whatsapp/trigger-automation-now").status_code == 403
    assert client.get("/auth/member/status/9999999999").status_code == 401
    assert client.get("/invoices/1").status_code == 401


def test_superadmin_rejects_wrong_key_and_accepts_configured_key():
    bad = client.get("/superadmin/overview", headers={"x-admin-key": "krishnabh_god_mode_2024_secret"})
    assert bad.status_code == 403

    good = client.get("/superadmin/overview", headers={"x-admin-key": "ci_test_superadmin_key_only"})
    assert good.status_code == 200
    assert "total_businesses" in good.json()


def test_register_login_and_branch_isolation():
    payload_a = {
        "name": "CI Gym A",
        "owner_name": "Owner A",
        "phone": "9000000001",
        "email": "ci_a@example.com",
        "password": "password123",
        "business_type": "gym",
        "city": "Guwahati",
        "state": "Assam",
        "district": "Kamrup Metropolitan",
        "address_line": "Road A",
    }
    payload_b = {
        "name": "CI Gym B",
        "owner_name": "Owner B",
        "phone": "9000000002",
        "email": "ci_b@example.com",
        "password": "password123",
        "business_type": "gym",
        "city": "Guwahati",
        "state": "Assam",
        "district": "Kamrup Metropolitan",
        "address_line": "Road B",
    }
    r_a = client.post("/auth/register", json=payload_a)
    r_b = client.post("/auth/register", json=payload_b)
    assert r_a.status_code in (200, 400)
    assert r_b.status_code in (200, 400)

    tok_a = client.post("/auth/login", data={"username": "ci_a@example.com", "password": "password123"}).json()["access_token"]
    tok_b = client.post("/auth/login", data={"username": "ci_b@example.com", "password": "password123"}).json()["access_token"]

    gym_b_id = client.get("/auth/me", headers={"Authorization": f"Bearer {tok_b}"}).json()["id"]
    idor = client.get(f"/gyms/me/overview?branch_id={gym_b_id}", headers={"Authorization": f"Bearer {tok_a}"})
    assert idor.status_code == 403


def test_otp_and_forgot_password_do_not_leak_secrets():
    r_otp = client.post("/auth/member/request-otp", json={"phone": "9000000099"})
    assert r_otp.status_code == 200
    assert "mock_otp" not in r_otp.json()

    r_fp = client.post("/auth/forgot-password", json={"email": "ci_a@example.com"})
    assert r_fp.status_code == 200
    assert "mock_link" not in r_fp.json()


def test_razorpay_signature_verification(monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "test_rzp_secret")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "test_wh_secret")

    sig = hmac.new(b"test_rzp_secret", b"order_123|pay_456", hashlib.sha256).hexdigest()
    assert razorpay_service.verify_payment_signature("order_123", "pay_456", sig) is True
    assert razorpay_service.verify_payment_signature("order_123", "pay_456", "wrong") is False

    body = b'{"event":"payment.captured"}'
    wh_sig = hmac.new(b"test_wh_secret", body, hashlib.sha256).hexdigest()
    assert razorpay_service.verify_webhook_signature(body, wh_sig) is True
    assert razorpay_service.verify_webhook_signature(body, "bad") is False


def test_ai_chat_blocks_spoofed_owner_role():
    res = client.post("/ai/chat-assistant", json={"role": "owner", "query": "Aaj kitna revenue hua?", "gym_id": 1})
    assert res.status_code == 200
    assert res.json()["role"] == "customer"
    assert "Security Guardrail" in res.json()["answer"]
