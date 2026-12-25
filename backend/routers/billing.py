from pydantic import BaseModel

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import date, timedelta
from decimal import Decimal
import secrets
import os
import logging

import models
import schemas
import auth
import razorpay_service
from database import get_db
from routers.shared import (
    _ensure_branch_access, record_audit, KRISHNABH_PLATFORM_UPI,
    PLAN_PRICES, PLAN_DAYS, SITE_BASE_URL, PLATFORM_ADMIN_PHONE
)
from whatsapp_cloud import send_whatsapp_message

router = APIRouter(tags=["Platform SaaS Billing"])

logger = logging.getLogger("routers.billing")


class RazorpayOrderRequest(BaseModel):
    plan: str = "monthly"


class RazorpayVerifyCallbackRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    plan: str = "monthly"


@router.get("/gyms/{gym_id}/platform-subscription", response_model=schemas.PlatformSubscriptionStatus)
def get_gym_platform_subscription(gym_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    gym = _ensure_branch_access(db, gym_id, current_user)

    today = date.today()
    if not gym.subscription_end:
        join_date = gym.created_at.date() if gym.created_at else today
        gym.subscription_start = join_date
        gym.subscription_end = join_date + timedelta(days=14)
        gym.subscription_status = "trial"
        db.commit()
        db.refresh(gym)

    days_left = (gym.subscription_end - today).days
    is_locked = days_left < 0
    status = "expired" if is_locked else (gym.subscription_status or "trial")

    return schemas.PlatformSubscriptionStatus(
        gym_id=gym.id,
        gym_name=gym.name,
        status=status,
        plan=gym.subscription_plan or "Monthly SaaS",
        start_date=gym.subscription_start,
        end_date=gym.subscription_end,
        days_remaining=max(0, days_left),
        is_locked=is_locked,
        platform_upi_id=KRISHNABH_PLATFORM_UPI,
        monthly_price=Decimal("1500.00")
    )


@router.post("/gyms/{gym_id}/renew-platform-subscription")
async def renew_platform_subscription(
    gym_id: int,
    req: schemas.PlatformRenewRequest,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    gym = _ensure_branch_access(db, gym_id, current_user)
    if not req.utr_number or len(req.utr_number.strip()) < 6:
        raise HTTPException(status_code=400, detail="Please enter a valid UTR / Transaction reference number.")

    gym.payment_status = "pending"
    gym.payment_utr = req.utr_number.strip()
    gym.payment_amount = Decimal("1500.00")
    gym.payment_date = date.today()
    db.commit()
    db.refresh(gym)

    if PLATFORM_ADMIN_PHONE:
        admin_msg = f"💰 *New SaaS Renewal Request (Pending Verification)!*\n\nBusiness *{gym.name}* (Owner: {gym.owner_name}, Phone: {gym.phone}) submitted UTR: {req.utr_number.strip()} for ₹1,500 Monthly AutoBiz SaaS Subscription.\n\nPlease verify in Super Admin God Mode to activate."
        await send_whatsapp_message(PLATFORM_ADMIN_PHONE, admin_msg, sender_name="AutoBiz Billing", channel="channel_1")

    record_audit(db, gym.id, current_user.owner_name, "SUBSCRIPTION_RENEWAL_SUBMITTED", "gym", gym.id, f"Submitted renewal UTR: {req.utr_number.strip()} (pending admin verification)")

    return {
        "status": "pending_verification",
        "message": "Renewal payment reference submitted! Your subscription will be extended once verified by the platform admin."
    }


@router.get("/billing/plans")
def get_billing_plans():
    return {
        "plans": [
            {"name": "monthly", "label": "Monthly", "price": float(PLAN_PRICES["monthly"]), "days": 30, "per_month": 1500, "save": "0%"},
            {"name": "quarterly", "label": "Quarterly", "price": float(PLAN_PRICES["quarterly"]), "days": 90, "per_month": 1333, "save": "11%"},
            {"name": "yearly", "label": "Yearly", "price": float(PLAN_PRICES["yearly"]), "days": 365, "per_month": 1200, "save": "20%"},
        ],
        "platform_upi": KRISHNABH_PLATFORM_UPI,
        "currency": "INR"
    }


@router.post("/billing/select-plan")
def select_plan(req: schemas.PlanSelectionRequest, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    plan = (req.plan or "monthly").lower()
    if plan not in PLAN_PRICES:
        raise HTTPException(status_code=400, detail="Invalid plan. Choose monthly / quarterly / yearly.")

    current_user.selected_plan = plan
    current_user.payment_status = "pending"
    current_user.payment_amount = PLAN_PRICES[plan]
    current_user.subscription_status = "awaiting_payment"
    db.commit()
    db.refresh(current_user)

    return {
        "status": "success",
        "message": f"Plan '{plan}' selected. Amount ₹{PLAN_PRICES[plan]} — complete UPI payment to activate.",
        "gym_id": current_user.id,
        "selected_plan": plan,
        "amount": float(PLAN_PRICES[plan]),
        "platform_upi": KRISHNABH_PLATFORM_UPI,
        "account_status": "Awaiting Payment"
    }


@router.post("/billing/verify-payment")
async def verify_owner_payment(req: schemas.OwnerPaymentVerifyRequest, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    if current_user.id != req.gym_id:
        raise HTTPException(status_code=403, detail="Access denied. You can only submit your own business payment.")
    if not req.utr_number or len(req.utr_number.strip()) < 6:
        raise HTTPException(status_code=400, detail="Please enter a valid UTR / Transaction reference number.")

    plan = current_user.selected_plan or "monthly"
    expected = current_user.payment_amount or PLAN_PRICES.get(plan, Decimal("1500.00"))
    utr = req.utr_number.strip()

    current_user.payment_status = "pending"
    current_user.payment_mode = req.payment_mode or "UPI"
    current_user.payment_utr = utr
    current_user.transaction_id = req.transaction_id or f"TXN-{secrets.token_hex(4).upper()}"
    current_user.payment_date = date.today()
    current_user.subscription_status = "awaiting_payment"
    db.commit()
    db.refresh(current_user)

    try:
        from models import BulkSubscriptionPayment
        bulk_pay = BulkSubscriptionPayment(
            owner_email=current_user.owner_email or current_user.email,
            total_branches=1,
            total_amount=float(expected),
            utr_number=utr,
            status="pending",
            notes=f"Registration payment for {current_user.name} ({plan} plan) — awaiting admin verification"
        )
        db.add(bulk_pay)
        db.commit()
    except Exception:
        pass

    if PLATFORM_ADMIN_PHONE:
        try:
            admin_msg = f"💰 *New SaaS Registration Payment (Pending Verification)!*\n\nBusiness *{current_user.name}* (Owner: {current_user.owner_name}, {current_user.phone}) submitted *₹{float(expected)}* for *{plan}* AutoBiz plan.\nUTR: {utr}"
            await send_whatsapp_message(PLATFORM_ADMIN_PHONE, admin_msg, sender_name="AutoBiz Billing", channel="channel_1")
        except Exception:
            pass

    record_audit(db, current_user.id, current_user.owner_name, "REGISTRATION_PAYMENT_SUBMITTED", "gym", current_user.id, f"Submitted ₹{float(expected)} {plan} plan payment (UTR: {utr}) — pending verification")

    return {
        "status": "pending_verification",
        "message": f"Payment reference submitted! Your AutoBiz {plan} plan will be activated once verified by the platform admin.",
        "gym_id": current_user.id,
        "account_status": "Awaiting Verification"
    }


@router.post("/billing/razorpay/create-order")
def create_razorpay_saas_order(
    req: RazorpayOrderRequest,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    plan = (req.plan or "monthly").lower()
    if plan not in PLAN_PRICES:
        raise HTTPException(status_code=400, detail="Invalid plan. Choose monthly / quarterly / yearly.")
    if not razorpay_service.is_configured():
        raise HTTPException(status_code=503, detail="Razorpay is not configured on the server. Use manual UPI submission or set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET.")

    amount = float(PLAN_PRICES[plan])
    receipt = f"saas_{current_user.id}_{secrets.token_hex(4)}"
    try:
        order = razorpay_service.create_order(
            amount_inr=amount,
            receipt=receipt,
            notes={"gym_id": str(current_user.id), "plan": plan, "owner_email": current_user.owner_email or current_user.email}
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed creating Razorpay order: {e}")

    current_user.selected_plan = plan
    current_user.payment_amount = PLAN_PRICES[plan]
    current_user.transaction_id = order.get("id")
    current_user.payment_status = "pending"
    db.commit()
    return {
        "order_id": order.get("id"),
        "amount": order.get("amount"),
        "currency": order.get("currency", "INR"),
        "key_id": os.getenv("RAZORPAY_KEY_ID", ""),
        "plan": plan,
    }


@router.post("/billing/razorpay/verify")
def verify_razorpay_saas_callback(
    req: RazorpayVerifyCallbackRequest,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    if not razorpay_service.verify_payment_signature(req.razorpay_order_id, req.razorpay_payment_id, req.razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid Razorpay payment signature.")

    plan = (req.plan or current_user.selected_plan or "monthly").lower()
    if plan not in PLAN_PRICES:
        plan = "monthly"
    today = date.today()
    current_user.payment_status = "verified"
    current_user.payment_mode = "Razorpay"
    current_user.payment_utr = req.razorpay_payment_id
    current_user.transaction_id = req.razorpay_order_id
    current_user.payment_date = today
    current_user.subscription_status = "active"
    current_user.subscription_plan = plan
    current_user.subscription_start = today
    current_user.subscription_end = today + timedelta(days=PLAN_DAYS.get(plan, 30))
    db.commit()
    record_audit(db, current_user.id, current_user.owner_name, "RAZORPAY_PAYMENT_VERIFIED", "gym", current_user.id, f"Verified Razorpay {req.razorpay_payment_id} for {plan}")
    return {"status": "success", "message": f"Razorpay payment verified! Plan active till {current_user.subscription_end}.", "subscription_end": str(current_user.subscription_end)}


@router.post("/billing/razorpay/webhook")
async def razorpay_webhook(request: Request, db: Session = Depends(get_db)):
    import json
    raw_body = await request.body()
    sig = request.headers.get("x-razorpay-signature", "")
    if not razorpay_service.verify_webhook_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Invalid Razorpay webhook signature.")
    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    if event.get("event") == "payment.captured":
        entity = event.get("payload", {}).get("payment", {}).get("entity", {})
        notes = entity.get("notes") or {}
        gym_id = notes.get("gym_id")
        plan = (notes.get("plan") or "monthly").lower()
        if gym_id and str(gym_id).isdigit():
            gym = db.query(models.Gym).filter(models.Gym.id == int(gym_id)).first()
            if gym and plan in PLAN_PRICES:
                today = date.today()
                gym.payment_status = "verified"
                gym.payment_mode = "Razorpay"
                gym.payment_utr = entity.get("id")
                gym.transaction_id = entity.get("order_id")
                gym.payment_date = today
                gym.subscription_status = "active"
                gym.subscription_plan = plan
                gym.subscription_start = today
                gym.subscription_end = today + timedelta(days=PLAN_DAYS.get(plan, 30))
                db.commit()
    return {"status": "ok"}


@router.get("/billing/status", response_model=schemas.OwnerPaymentStatusResponse)
def get_owner_billing_status(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    today = date.today()
    plan = current_user.selected_plan or current_user.subscription_plan or "monthly"
    payment_status = current_user.payment_status or "pending"
    sub_status = current_user.subscription_status or "trial"

    if sub_status == "awaiting_payment":
        account_status = "Awaiting Payment"
    elif sub_status == "active":
        account_status = "Active"
    elif sub_status == "trial":
        account_status = "Trial"
    else:
        account_status = "Expired"

    days_left = 0
    if current_user.subscription_end:
        days_left = (current_user.subscription_end - today).days

    return schemas.OwnerPaymentStatusResponse(
        gym_id=current_user.id,
        business_name=current_user.name,
        registration_status="Completed",
        payment_status=payment_status,
        account_status=account_status,
        selected_plan=plan,
        amount=current_user.payment_amount or PLAN_PRICES.get(plan),
        payment_date=current_user.payment_date,
        utr_number=current_user.payment_utr,
        transaction_id=current_user.transaction_id,
        subscription_start=current_user.subscription_start,
        subscription_expiry=current_user.subscription_end,
        platform_upi=KRISHNABH_PLATFORM_UPI,
    )
