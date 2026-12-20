from fastapi import APIRouter, Depends, HTTPException, Header
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from datetime import date, datetime
from decimal import Decimal
import random
import hmac
import os

import models
import schemas
import auth
import admin
from database import get_db
from routers.shared import _ensure_branch_access, record_audit

router = APIRouter(tags=["Multi-Branch"])


@router.get("/gyms", response_model=List[schemas.GymResponse])
def get_all(db: Session = Depends(get_db), _=Depends(admin.verify_admin)):
    return db.query(models.Gym).all()


@router.get("/owner/branches", response_model=List[schemas.BranchResponse])
def get_owner_branches(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    o_email = current_user.owner_email or current_user.email
    branches = db.query(models.Gym).filter(
        (models.Gym.owner_email == o_email) | (models.Gym.email == o_email) | (models.Gym.id == current_user.id)
    ).all()

    res = []
    for b in branches:
        m_count = db.query(func.count(models.Member.id)).filter(models.Member.gym_id == b.id).scalar() or 0
        rev = db.query(func.sum(models.Payment.amount)).filter(models.Payment.gym_id == b.id, models.Payment.payment_status == "completed").scalar() or Decimal("0.00")
        pending = db.query(func.sum(models.Payment.amount)).filter(models.Payment.gym_id == b.id, models.Payment.payment_status == "pending").scalar() or Decimal("0.00")
        res.append(schemas.BranchResponse(
            id=b.id,
            name=b.name,
            owner_name=b.owner_name,
            owner_email=b.owner_email or b.email,
            phone=b.phone,
            business_type=b.business_type or "gym",
            state=b.state or "Assam",
            district=b.district or "Kamrup",
            city=b.city or b.village_or_town or "Guwahati",
            pincode=b.pincode or "781001",
            upi_id=b.upi_id or "Not set",
            subscription_status=b.subscription_status or "trial",
            is_main_branch=b.is_main_branch if hasattr(b, 'is_main_branch') and b.is_main_branch is not None else True,
            total_members=m_count,
            total_revenue=float(rev),
            pending_revenue=float(pending)
        ))
    return res


@router.post("/owner/branches/create", response_model=schemas.BranchResponse)
def create_branch(data: schemas.BranchCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    if not data.name.strip() or not data.city.strip() or not data.address_line.strip():
        raise HTTPException(status_code=400, detail="Branch name, full address, and city/village are mandatory.")

    o_email = current_user.owner_email or current_user.email

    branch = models.Gym(
        name=data.name.strip(),
        owner_name=current_user.owner_name,
        owner_email=o_email,
        phone=data.phone,
        email=f"branch_{random.randint(10000, 99999)}_{current_user.email}",
        password_hash=current_user.password_hash,
        business_type=data.business_type,
        address_line=data.address_line,
        state=data.state,
        district=data.district,
        city=data.city,
        pincode=data.pincode,
        upi_id=data.upi_id or current_user.upi_id,
        doctor_specialization=data.doctor_specialization,
        consultation_fee=data.consultation_fee,
        is_main_branch=False,
        parent_id=current_user.id,
        subscription_status="active" if current_user.subscription_status == "active" else "trial",
        subscription_start=current_user.subscription_start,
        subscription_end=current_user.subscription_end,
        is_onboarded=True
    )
    db.add(branch)
    db.commit()
    db.refresh(branch)

    record_audit(db, current_user.id, current_user.owner_name, "CREATE_BRANCH", "gym", branch.id, f"Added branch: {branch.name} ({branch.city})")

    return schemas.BranchResponse(
        id=branch.id,
        name=branch.name,
        owner_name=branch.owner_name,
        owner_email=o_email,
        phone=branch.phone,
        business_type=branch.business_type,
        state=branch.state,
        district=branch.district,
        city=branch.city,
        pincode=branch.pincode,
        upi_id=branch.upi_id,
        subscription_status=branch.subscription_status,
        is_main_branch=False,
        total_members=0,
        total_revenue=0.0,
        pending_revenue=0.0
    )


@router.post("/owner/branches/switch/{branch_id}")
def switch_active_branch(branch_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    o_email = current_user.owner_email or current_user.email
    branch = db.query(models.Gym).filter(
        models.Gym.id == branch_id,
        (models.Gym.owner_email == o_email) | (models.Gym.email == o_email) | (models.Gym.id == current_user.id)
    ).first()
    if not branch:
        raise HTTPException(status_code=404, detail="Branch not found or unauthorized")

    access_token = auth.create_access_token(data={"sub": branch.email})
    return {
        "status": "success",
        "access_token": access_token,
        "token_type": "bearer",
        "branch": {
            "id": branch.id,
            "name": branch.name,
            "business_type": branch.business_type,
            "city": branch.city
        }
    }


@router.post("/owner/branches/pay-bulk-subscription")
def pay_bulk_subscription(req: schemas.BulkSubscriptionRequest, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    if not req.utr_number or len(req.utr_number.strip()) < 6:
        raise HTTPException(status_code=400, detail="Please enter a valid UTR / Transaction reference number.")
    o_email = current_user.owner_email or current_user.email
    branches = db.query(models.Gym).filter(
        (models.Gym.owner_email == o_email) | (models.Gym.email == o_email)
    ).all()

    utr = req.utr_number.strip()
    for b in branches:
        b.payment_status = "pending"
        b.payment_utr = utr
        b.payment_date = date.today()

    bulk_pay = models.BulkSubscriptionPayment(
        owner_email=o_email,
        total_branches=len(branches),
        total_amount=req.total_amount,
        utr_number=utr,
        status="pending",
        notes=f"Bulk Renewal submission for {len(branches)} branches — awaiting admin verification"
    )
    db.add(bulk_pay)
    db.commit()

    record_audit(db, current_user.id, current_user.owner_name, "BULK_SUBSCRIPTION_SUBMITTED", "bulk_payment", bulk_pay.id, f"Submitted ₹{req.total_amount} for {len(branches)} branches (UTR: {utr}) — pending verification")

    return {
        "status": "pending_verification",
        "message": f"Bulk payment reference submitted for {len(branches)} branches! Access will be extended once verified by the platform admin.",
        "branches_count": len(branches),
        "total_amount": float(req.total_amount)
    }


# --- Onboarding ---
@router.post("/gyms/me/onboarding")
def complete_onboarding(data: schemas.OnboardingData, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    current_user.business_type = data.business_type
    if data.upi_id:
        current_user.upi_id = data.upi_id
    current_user.is_onboarded = True

    if data.primary_service and data.primary_price:
        plan = models.ServicePlan(
            gym_id=current_user.id,
            name=data.primary_service,
            price=data.primary_price,
            duration_days=30,
            description=f"Standard {data.primary_service} for {current_user.name}"
        )
        db.add(plan)

    db.commit()
    record_audit(db, current_user.id, current_user.owner_name, "COMPLETE_ONBOARDING", "gym", current_user.id, f"Completed initial onboarding for {current_user.name} ({data.business_type})")

    return {
        "status": "success",
        "message": f"Welcome aboard! {current_user.name} is 100% configured.",
        "business_id": current_user.id
    }


# --- AI Autopilot ---
@router.patch("/gyms/me/autopilot")
def toggle_autopilot(enabled: bool, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    current_user.autopilot_enabled = enabled
    db.commit()
    record_audit(db, current_user.id, current_user.owner_name, "TOGGLE_AUTOPILOT", "gym", current_user.id, f"Switched AI AutoPilot to {'ACTIVE' if enabled else 'PAUSED'}")
    return {
        "status": "success",
        "autopilot_enabled": current_user.autopilot_enabled,
        "message": f"🤖 AI AutoPilot is now {'ACTIVE (Automating WhatsApp renewals, leads & digest)' if enabled else 'PAUSED'}"
    }
