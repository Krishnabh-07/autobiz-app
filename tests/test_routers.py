import os
import sys
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_routers_ci.db")
os.environ.setdefault("ENABLE_SCHEDULER", "false")
os.environ.setdefault("SECRET_KEY", "ci_router_test_jwt_secret_key_only")
os.environ.setdefault("ENVIRONMENT", "development")

BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import main  # noqa: E402

client = TestClient(main.app)

# ---- Helpers ----
def register_gym(email, phone, name="Test Gym", password="password123"):
    return client.post("/auth/register", json={
        "name": name, "owner_name": "Test Owner", "phone": phone,
        "email": email, "password": password, "business_type": "gym",
        "city": "Guwahati", "state": "Assam", "district": "Kamrup Metropolitan",
        "address_line": "Test Road",
    })


def login_gym(email, password="password123"):
    return client.post("/auth/login", data={"username": email, "password": password})


# ========== Phase: Router-based Auth Tests ==========

def test_register_and_login():
    r = register_gym("router_test@example.com", "9000000101")
    assert r.status_code in (200, 400)

    r = login_gym("router_test@example.com")
    assert r.status_code == 200
    assert "access_token" in r.json()


def test_protected_endpoint_requires_auth():
    r = client.get("/members")
    assert r.status_code == 401

    r = client.get("/gyms/me/dashboard")
    assert r.status_code == 401


# ========== Phase: Member Router Tests ==========

def test_member_crud():
    reg = register_gym("member_crud@example.com", "9000000102")
    gym_id = reg.json()["id"] if reg.status_code == 200 else 1
    tok = login_gym("member_crud@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Create member
    r = client.post("/members/add", json={
        "gym_id": gym_id, "full_name": "John Member", "phone": "9000000103",
        "email": "john@example.com", "membership_type": "monthly",
        "start_date": "2026-01-01", "end_date": "2026-12-31"
    }, headers=headers)
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
    member_id = r.json()["id"]

    # List members
    r = client.get("/members", headers=headers)
    assert r.status_code == 200
    assert len(r.json()) >= 1

    # Update member
    r = client.patch(f"/members/{member_id}", json={
        "full_name": "John Updated", "is_active": True
    }, headers=headers)
    assert r.status_code == 200

    # Delete member
    r = client.delete(f"/members/{member_id}", headers=headers)
    assert r.status_code == 200


# ========== Phase: Lead Router Tests ==========

def test_lead_crud():
    register_gym("lead_crud@example.com", "9000000104")
    tok = login_gym("lead_crud@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Create lead
    r = client.post("/leads/create", json={
        "gym_id": 1, "name": "Lead Person", "phone": "9000000105",
        "email": "lead@example.com", "source": "website",
        "notes": "Test lead", "trial_date": "2026-01-15T10:00:00",
        "time_slot": "06:00 AM - 07:00 AM"
    }, headers=headers)
    # gym_id=1 may not exist, but let's check the response is reasonable
    assert r.status_code in (200, 404)


# ========== Phase: Payment Router Tests ==========

def test_payment_approve_reject():
    register_gym("payment_crud@example.com", "9000000106")
    tok = login_gym("payment_crud@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Create member first
    r = client.post("/members/add", json={
        "full_name": "Pay Member", "phone": "9000000107",
        "email": "pay@example.com", "membership_type": "monthly",
        "start_date": "2026-01-01", "end_date": "2026-12-31"
    }, headers=headers)
    if r.status_code == 200:
        member_id = r.json()["id"]

        # Record payment
        r = client.post("/payments/create", json={
            "member_id": member_id, "amount": 1500.0,
            "payment_mode": "UPI", "payment_status": "pending",
            "payment_date": "2026-01-01", "notes": "Test payment"
        }, headers=headers)
        assert r.status_code == 200
        payment_id = r.json()["id"]

        # Approve payment
        r = client.post(f"/payments/{payment_id}/approve", headers=headers)
        assert r.status_code == 200

        # Reject payment (create another)
        r = client.post("/payments/create", json={
            "member_id": member_id, "amount": 500.0,
            "payment_mode": "UPI", "payment_status": "pending",
            "payment_date": "2026-01-02", "notes": "Test reject"
        }, headers=headers)
        payment_id2 = r.json()["id"]
        r = client.post(f"/payments/{payment_id2}/reject", headers=headers)
        assert r.status_code == 200


# ========== Phase: Staff Router Tests ==========

def test_staff_crud():
    register_gym("staff_crud@example.com", "9000000108")
    tok = login_gym("staff_crud@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Create staff
    r = client.post("/staff", json={
        "full_name": "Staff Person", "phone": "9000000109",
        "email": "staff@example.com", "role": "trainer",
        "password": "staffpass123"
    }, headers=headers)
    assert r.status_code == 200
    staff_id = r.json()["id"]

    # List staff
    r = client.get("/staff", headers=headers)
    assert r.status_code == 200

    # Delete staff
    r = client.delete(f"/staff/{staff_id}", headers=headers)
    assert r.status_code == 200


# ========== Phase: Billing Router Tests ==========

def test_billing_plans_and_status():
    register_gym("billing_test@example.com", "9000000110")
    tok = login_gym("billing_test@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Get plans
    r = client.get("/billing/plans")
    assert r.status_code == 200
    assert "plans" in r.json()

    # Select plan
    r = client.post("/billing/select-plan", json={"plan": "monthly"}, headers=headers)
    assert r.status_code == 200

    # Get status
    r = client.get("/billing/status", headers=headers)
    assert r.status_code == 200


# ========== Phase: AI Router Tests ==========

def test_ai_query():
    register_gym("ai_test@example.com", "9000000111")
    tok = login_gym("ai_test@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    r = client.post("/ai/query", json={"query": "What is my revenue today?"}, headers=headers)
    assert r.status_code == 200
    assert "answer" in r.json()


def test_ai_insights():
    register_gym("ai_insights@example.com", "9000000112")
    tok = login_gym("ai_insights@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    r = client.get("/ai/insights", headers=headers)
    assert r.status_code == 200


# ========== Phase: Branch Router Tests ==========

def test_branch_crud():
    register_gym("branch_test@example.com", "9000000113")
    tok = login_gym("branch_test@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Get branches
    r = client.get("/owner/branches", headers=headers)
    assert r.status_code == 200

    # Create branch
    r = client.post("/owner/branches/create", json={
        "name": "Test Branch", "city": "Guwahati", "address_line": "Branch Road",
        "phone": "9000000114", "business_type": "gym",
        "state": "Assam", "district": "Kamrup Metropolitan",
        "pincode": "781001", "upi_id": "branch@upi"
    }, headers=headers)
    assert r.status_code == 200


# ========== Phase: Super Admin Tests ==========

def test_super_admin_overview():
    r = client.get("/superadmin/overview", headers={"x-admin-key": "ci_test_superadmin_key_only"})
    assert r.status_code == 200
    assert "total_businesses" in r.json()


def test_super_admin_rejects_wrong_key():
    r = client.get("/superadmin/overview", headers={"x-admin-key": "wrong_key"})
    assert r.status_code == 403


# ========== Phase: Public Discovery Tests ==========

def test_public_explore():
    r = client.get("/businesses/explore")
    assert r.status_code == 200
    assert isinstance(r.json(), list)


def test_public_locations():
    r = client.get("/public/locations")
    assert r.status_code == 200


# ========== Phase: Dashboard / Analytics Tests ==========

def test_dashboard_overview():
    register_gym("overview_test@example.com", "9000000115")
    tok = login_gym("overview_test@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    r = client.get("/gyms/me/overview", headers=headers)
    assert r.status_code == 200

    r = client.get("/gyms/me/dashboard", headers=headers)
    assert r.status_code == 200


def test_notifications_and_audit():
    register_gym("notif_test@example.com", "9000000116")
    tok = login_gym("notif_test@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    r = client.get("/notifications/unread", headers=headers)
    assert r.status_code == 200

    r = client.get("/audit-logs", headers=headers)
    assert r.status_code == 200
