import os
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
import models
from database import get_db

logger = logging.getLogger("routers.shared")

SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "http://127.0.0.1:8000")
KRISHNABH_PLATFORM_UPI = os.environ.get("PLATFORM_UPI_ID", "krishnabh@upi")
PLATFORM_ADMIN_PHONE = os.environ.get("PLATFORM_ADMIN_PHONE", "").strip()

PLAN_PRICES = {
    "monthly": Decimal("1500.00"),
    "quarterly": Decimal("4000.00"),
    "yearly": Decimal("14400.00"),
}
PLAN_DAYS = {"monthly": 30, "quarterly": 90, "yearly": 365}

DEFAULT_SLOTS = [
    {"slot": "06:00 AM - 07:00 AM", "label": "Early Morning Batch", "max_capacity": 4},
    {"slot": "07:00 AM - 08:00 AM", "label": "Morning Peak Batch", "max_capacity": 4},
    {"slot": "08:00 AM - 09:00 AM", "label": "Mid Morning Batch", "max_capacity": 4},
    {"slot": "09:00 AM - 10:00 AM", "label": "Late Morning Batch", "max_capacity": 4},
    {"slot": "05:00 PM - 06:00 PM", "label": "Evening Kickoff", "max_capacity": 4},
    {"slot": "06:00 PM - 07:00 PM", "label": "Prime Evening Rush", "max_capacity": 4},
    {"slot": "07:00 PM - 08:00 PM", "label": "Power Hour Batch", "max_capacity": 4},
    {"slot": "08:00 PM - 09:00 PM", "label": "Late Night Session", "max_capacity": 4},
]


def record_audit(db: Session, gym_id: int, actor_name: str, action: str, target_type: str = None, target_id: int = None, details: str = "", ip: str = "127.0.0.1"):
    try:
        log_entry = models.AuditLog(
            gym_id=gym_id,
            actor_name=actor_name,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=details,
            ip_address=ip
        )
        db.add(log_entry)
        db.commit()
    except Exception as e:
        print("Audit log err:", e)


def _ensure_branch_access(db: Session, branch_id: int, current_user: models.Gym):
    o_email = (current_user.owner_email or current_user.email or "").strip().lower()
    branch = db.query(models.Gym).filter(models.Gym.id == branch_id).first()
    if not branch:
        raise HTTPException(status_code=404, detail="Branch not found")

    branch_owner = (branch.owner_email or branch.email or "").strip().lower()
    current_email = (current_user.email or "").strip().lower()

    is_owner_branch = (
        branch.id == current_user.id
        or branch.parent_id == current_user.id
        or (branch_owner and branch_owner == o_email)
        or (branch_owner and current_email and branch_owner == current_email)
        or (current_email and branch.email and branch.email == current_email)
    )
    if not is_owner_branch:
        raise HTTPException(status_code=403, detail="Access denied. You do not own this branch/business.")

    return branch
