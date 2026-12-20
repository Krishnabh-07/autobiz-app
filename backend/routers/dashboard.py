from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List
from datetime import date, timedelta, datetime
from decimal import Decimal
from collections import defaultdict

import models
import schemas
import auth
from database import get_db
from routers.shared import record_audit

router = APIRouter(tags=["Analytics"])


@router.get("/gyms/me/overview")
def get_analytics_overview(
    days: int = 30,
    branch_id: str = "all",
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    end_date = date.today()
    start_date = end_date - timedelta(days=days)

    base_members = db.query(models.Member)
    base_leads = db.query(models.Lead)
    base_payments = db.query(models.Payment)
    base_attendance = db.query(models.Attendance)

    if branch_id == "all":
        owner_email = current_user.owner_email or current_user.email
        branches = db.query(models.Gym).filter(
            (models.Gym.email == owner_email) | (models.Gym.owner_email == owner_email)
        ).all()
        branch_ids = [b.id for b in branches]
        base_members = base_members.filter(models.Member.gym_id.in_(branch_ids))
        base_leads = base_leads.filter(models.Lead.gym_id.in_(branch_ids))
        base_payments = base_payments.filter(models.Payment.gym_id.in_(branch_ids))
        base_attendance = base_attendance.filter(models.Attendance.gym_id.in_(branch_ids))
    else:
        try:
            target_branch_id = int(branch_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid branch_id")
        from routers.shared import _ensure_branch_access
        _ensure_branch_access(db, target_branch_id, current_user)
        branch_ids = [target_branch_id]
        base_members = base_members.filter(models.Member.gym_id == branch_ids[0])
        base_leads = base_leads.filter(models.Lead.gym_id == branch_ids[0])
        base_payments = base_payments.filter(models.Payment.gym_id == branch_ids[0])
        base_attendance = base_attendance.filter(models.Attendance.gym_id == branch_ids[0])

    members = base_members.all()
    leads = base_leads.filter(models.Lead.created_at >= start_date).all()
    payments = base_payments.filter(models.Payment.payment_date >= start_date).all()
    attendances = base_attendance.filter(models.Attendance.check_in_time >= start_date).all()

    rev_trend = defaultdict(float)
    for p in payments:
        if p.payment_status == "completed" and p.payment_date:
            rev_trend[str(p.payment_date)] += float(p.amount)
    trend_list = [{"date": k, "amount": v} for k, v in sorted(rev_trend.items())]

    total_leads = len(leads)
    trial_leads = sum(1 for l in leads if l.status == "trial_booked" or l.trial_date is not None)
    converted_leads = sum(1 for l in leads if l.status == "converted")
    lost_leads = sum(1 for l in leads if l.status == "lost")

    active_customers = sum(1 for m in members if m.is_active)
    inactive_customers = len(members) - active_customers

    branch_stats = []
    if branch_id == "all":
        for b in branches:
            b_rev = sum(float(p.amount) for p in payments if p.gym_id == b.id and p.payment_status == "completed")
            b_mems = sum(1 for m in members if m.gym_id == b.id)
            branch_stats.append({"name": b.name, "revenue": b_rev, "members": b_mems})

    footfall_trend = defaultdict(int)
    for a in attendances:
        if a.check_in_time:
            footfall_trend[str(a.check_in_time.date())] += 1
    footfall_list = [{"date": k, "count": v} for k, v in sorted(footfall_trend.items())]

    services_map = defaultdict(int)
    for m in members:
        services_map[m.membership_type or "Unknown"] += 1
    services_list = [{"service": k, "count": v} for k, v in sorted(services_map.items(), key=lambda item: item[1], reverse=True)]

    thirty_days_later = end_date + timedelta(days=30)
    upcoming_renewals = [
        {"id": m.id, "name": m.full_name, "phone": m.phone, "expire_date": str(m.end_date)}
        for m in members
        if m.end_date and end_date <= m.end_date <= thirty_days_later and m.is_active
    ]
    upcoming_renewals.sort(key=lambda x: x["expire_date"])

    return {
        "revenue_trend": trend_list,
        "total_revenue": sum(v for k, v in rev_trend.items()),
        "pending_revenue": sum(float(p.amount) for p in payments if p.payment_status == "pending"),
        "total_leads": total_leads,
        "trial_leads": trial_leads,
        "converted_leads": converted_leads,
        "lost_leads": lost_leads,
        "active_customers": active_customers,
        "inactive_customers": inactive_customers,
        "branch_comparison": branch_stats,
        "footfall_trend": footfall_list,
        "popular_services": services_list,
        "upcoming_renewals": upcoming_renewals
    }


@router.get("/gyms/me/dashboard")
def get_my_dashboard(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    members = db.query(models.Member).filter(models.Member.gym_id == current_user.id).order_by(models.Member.id.desc()).all()
    leads = db.query(models.Lead).filter(models.Lead.gym_id == current_user.id).order_by(models.Lead.id.desc()).all()
    payments = db.query(models.Payment).filter(models.Payment.gym_id == current_user.id).order_by(models.Payment.id.desc()).all()

    total_rev = db.query(func.sum(models.Payment.amount)).filter(
        models.Payment.gym_id == current_user.id, models.Payment.payment_status == "completed"
    ).scalar() or Decimal("0.00")
    total_trans = db.query(func.count(models.Payment.id)).filter(
        models.Payment.gym_id == current_user.id, models.Payment.payment_status == "completed"
    ).scalar() or 0

    today = date.today()
    if not current_user.subscription_end:
        join_date = current_user.created_at.date() if current_user.created_at else today
        current_user.subscription_start = join_date
        current_user.subscription_end = join_date + timedelta(days=14)
        current_user.subscription_status = "trial"
        db.commit()
        db.refresh(current_user)

    days_left = (current_user.subscription_end - today).days
    is_locked = days_left < 0
    sub_status = "expired" if is_locked else (current_user.subscription_status or "trial")

    plan_prices = {"monthly": 1500.0, "quarterly": 4000.0, "yearly": 14400.0}
    selected_plan = current_user.selected_plan or "monthly"
    monthly_price = plan_prices.get(selected_plan, 1500.0)

    from routers.shared import KRISHNABH_PLATFORM_UPI

    return {
        "business": {
            "id": current_user.id,
            "name": current_user.name,
            "owner_name": current_user.owner_name,
            "phone": current_user.phone,
            "email": current_user.email,
            "business_type": current_user.business_type or "gym",
            "city": current_user.city or "Guwahati",
            "upi_id": current_user.upi_id or "",
            "autopilot_enabled": current_user.autopilot_enabled if hasattr(current_user, 'autopilot_enabled') else True
        },
        "members": [
            {
                "id": m.id, "full_name": m.full_name, "phone": m.phone, "email": m.email,
                "membership_type": m.membership_type, "start_date": str(m.start_date) if m.start_date else None,
                "end_date": str(m.end_date) if m.end_date else None, "is_active": m.is_active
            } for m in members
        ],
        "leads": [
            {
                "id": l.id, "name": l.name, "phone": l.phone, "email": l.email,
                "source": l.source, "status": l.status, "notes": l.notes,
                "time_slot": l.time_slot or "Standard Batch",
                "trial_date": str(l.trial_date) if l.trial_date else None
            } for l in leads
        ],
        "payments": [
            {
                "id": p.id, "amount": float(p.amount), "payment_mode": p.payment_mode,
                "payment_status": p.payment_status, "payment_date": str(p.payment_date) if p.payment_date else "Today",
                "notes": p.notes or ""
            } for p in payments
        ],
        "revenue": {
            "total_revenue": float(total_rev),
            "total_transactions": total_trans
        },
        "subscription": {
            "status": sub_status,
            "payment_status": current_user.payment_status or "pending",
            "selected_plan": selected_plan,
            "payment_amount": float(current_user.payment_amount) if current_user.payment_amount else monthly_price,
            "payment_mode": current_user.payment_mode or "UPI",
            "payment_utr": current_user.payment_utr,
            "payment_date": str(current_user.payment_date) if current_user.payment_date else None,
            "transaction_id": current_user.transaction_id,
            "days_remaining": max(0, days_left),
            "start_date": str(current_user.subscription_start) if current_user.subscription_start else str(today),
            "end_date": str(current_user.subscription_end) if current_user.subscription_end else str(today),
            "is_locked": is_locked,
            "monthly_price": monthly_price,
            "platform_upi_id": KRISHNABH_PLATFORM_UPI
        }
    }


# --- Audit Logs ---
@router.get("/audit-logs", response_model=List[schemas.AuditLogResponse])
def get_audit_logs(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    logs = db.query(models.AuditLog).filter(models.AuditLog.gym_id == current_user.id).order_by(models.AuditLog.created_at.desc()).limit(50).all()
    return logs


# --- Notifications ---
@router.get("/notifications/unread")
def get_unread_notifications(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    today = date.today()
    in_7d = today + timedelta(days=7)

    expiring = db.query(models.Member).filter(
        models.Member.gym_id == current_user.id,
        models.Member.is_active == True,
        models.Member.end_date <= in_7d
    ).all()

    new_leads = db.query(models.Lead).filter(
        models.Lead.gym_id == current_user.id,
        models.Lead.status == "booked"
    ).all()

    recent_reviews = db.query(models.Review).filter(
        models.Review.gym_id == current_user.id
    ).order_by(models.Review.created_at.desc()).limit(3).all()

    notifications = []
    for m in expiring[:5]:
        notifications.append({
            "id": f"exp_{m.id}",
            "type": "warning",
            "title": f"Membership Expiring: {m.full_name}",
            "message": f"Plan '{m.membership_type}' expires on {m.end_date}. Tap to send WhatsApp renewal offer.",
            "time": "Today",
            "action_link": "/dashboard.html#members"
        })

    for l in new_leads[:5]:
        notifications.append({
            "id": f"lead_{l.id}",
            "type": "info",
            "title": f"New Inquiry: {l.name}",
            "message": f"Booked slot '{l.time_slot or 'General'}'. AI Bot dispatched trial pass.",
            "time": "Recent",
            "action_link": "/dashboard.html#leads"
        })

    for r in recent_reviews:
        notifications.append({
            "id": f"rev_{r.id}",
            "type": "success" if r.rating >= 4 else "danger",
            "title": f"{r.rating}★ Review from {r.customer_name}",
            "message": f"\"{r.feedback_text or 'No comment'}\"",
            "time": "Recent",
            "action_link": "/dashboard.html#reputation"
        })

    return {
        "count": len(notifications),
        "notifications": notifications
    }
