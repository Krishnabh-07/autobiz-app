from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List
from datetime import date, timedelta
from decimal import Decimal
import secrets

import models
import schemas
import auth
from database import get_db
from routers.shared import _ensure_branch_access, record_audit, KRISHNABH_PLATFORM_UPI
from whatsapp_cloud import send_whatsapp_message

router = APIRouter(tags=["Payments"])


@router.post("/payments/customer-confirm")
async def customer_confirm_payment(
    data: schemas.CustomerPaymentConfirm,
    current_phone: str = Depends(auth.get_current_customer),
    db: Session = Depends(get_db)
):
    phone = current_phone.strip()
    if data.phone and data.phone.strip() != phone:
        raise HTTPException(status_code=403, detail="You can only submit payment for your own account.")

    gym = db.query(models.Gym).filter(models.Gym.id == data.gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Gym/Business not found")

    if not data.utr_number or len(data.utr_number.strip()) < 6:
        raise HTTPException(status_code=400, detail="Please enter a valid UPI Ref / UTR number (minimum 6 characters).")

    start = date.today()
    plan_lower = data.plan_name.lower()
    if "7 month" in plan_lower:
        duration_days = 210
    elif "3 month" in plan_lower:
        duration_days = 90
    elif "1 year" in plan_lower or "12 month" in plan_lower:
        duration_days = 365
    else:
        duration_days = 30
    end = start + timedelta(days=duration_days)

    lead = db.query(models.Lead).filter(
        models.Lead.gym_id == data.gym_id,
        models.Lead.phone == phone
    ).order_by(models.Lead.id.desc()).first()
    member = db.query(models.Member).filter(
        models.Member.gym_id == data.gym_id,
        models.Member.phone == phone
    ).first()

    customer_name = (member.full_name if member else (lead.name if lead else "Member"))
    customer_email = (member.email if member else (lead.email if lead else None))

    if member:
        member.membership_type = data.plan_name
    else:
        member = models.Member(
            gym_id=data.gym_id,
            full_name=customer_name,
            phone=phone,
            email=customer_email,
            membership_type=data.plan_name,
            start_date=start,
            end_date=end,
            is_active=False
        )
        db.add(member)

    db.commit()
    db.refresh(member)

    utr_text = f" | UTR: {data.utr_number.strip()}"
    payment = models.Payment(
        gym_id=data.gym_id,
        member_id=member.id,
        amount=data.amount,
        payment_mode=data.payment_mode or "UPI",
        payment_status="pending",
        payment_date=start,
        notes=f"Plan: {data.plan_name}{utr_text} (awaiting owner verification)"
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)

    gym_name = gym.name
    msg = (
        f"🧾 *Payment Submitted for Verification*\n\n"
        f"Hey {customer_name}! Your UPI payment reference for *₹{int(data.amount)}* ({data.plan_name}) "
        f"at *{gym_name}* has been received (UTR: {data.utr_number.strip()}).\n\n"
        f"⏳ Once the owner verifies the payment, your digital pass will be activated!"
    )
    await send_whatsapp_message(phone, msg, sender_name=gym_name, channel="channel_2")

    return {
        "status": "pending_verification",
        "message": "Payment reference submitted! Waiting for business owner verification to activate your pass.",
        "payment_id": payment.id,
        "member": {
            "id": member.id,
            "full_name": member.full_name,
            "phone": member.phone,
            "membership_type": member.membership_type,
            "start_date": str(member.start_date),
            "end_date": str(member.end_date),
            "is_active": member.is_active
        },
        "gym_name": gym_name
    }


@router.post("/payments/create", response_model=schemas.PaymentResponse)
def record_payment(payment: schemas.PaymentCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    member = db.query(models.Member).filter(
        models.Member.id == payment.member_id,
        models.Member.gym_id == current_user.id
    ).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found or does not belong to your business")
    db_payment = models.Payment(
        gym_id=current_user.id,
        member_id=payment.member_id,
        amount=payment.amount, payment_mode=payment.payment_mode or "UPI",
        payment_status=payment.payment_status or "completed",
        payment_date=payment.payment_date, notes=payment.notes
    )
    db.add(db_payment)
    db.commit()
    db.refresh(db_payment)
    record_audit(db, current_user.id, current_user.owner_name, "RECORD_PAYMENT", "payment", db_payment.id, f"Recorded payment of ₹{db_payment.amount} via {db_payment.payment_mode} for customer #{db_payment.member_id}")
    return db_payment


@router.get("/gyms/{gym_id}/payments", response_model=List[schemas.PaymentResponse])
def gym_payments(gym_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    _ensure_branch_access(db, gym_id, current_user)
    return db.query(models.Payment).filter(models.Payment.gym_id == gym_id).all()


@router.get("/gyms/{gym_id}/revenue", response_model=schemas.RevenueSummaryResponse)
def gym_revenue(gym_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    gym = db.query(models.Gym).filter(models.Gym.id == gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Business not found")
    _ensure_branch_access(db, gym_id, current_user)
    total = db.query(func.sum(models.Payment.amount)).filter(
        models.Payment.gym_id == gym_id, models.Payment.payment_status == "completed"
    ).scalar() or Decimal("0.00")
    count = db.query(func.count(models.Payment.id)).filter(
        models.Payment.gym_id == gym_id, models.Payment.payment_status == "completed"
    ).scalar() or 0
    return schemas.RevenueSummaryResponse(gym_id=gym_id, total_revenue=total, total_transactions=count)


@router.post("/payments/{payment_id}/approve")
async def approve_customer_payment(
    payment_id: int,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    payment = db.query(models.Payment).filter(
        models.Payment.id == payment_id,
        models.Payment.gym_id == current_user.id
    ).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")
    if payment.payment_status == "completed":
        return {"status": "already_approved", "message": "Payment is already approved.", "payment_id": payment_id}

    payment.payment_status = "completed"
    member = db.query(models.Member).filter(
        models.Member.id == payment.member_id,
        models.Member.gym_id == current_user.id
    ).first()
    if member:
        today = date.today()
        member.is_active = True
        if not member.start_date:
            member.start_date = today
        if not member.end_date or member.end_date < today:
            plan_lower = (member.membership_type or "").lower()
            days = 210 if "7 month" in plan_lower else (90 if "3 month" in plan_lower else (365 if ("year" in plan_lower or "12 month" in plan_lower) else 30))
            member.end_date = today + timedelta(days=days)
        lead = db.query(models.Lead).filter(
            models.Lead.gym_id == current_user.id,
            models.Lead.phone == member.phone
        ).order_by(models.Lead.id.desc()).first()
        if lead and lead.status != "converted":
            lead.status = "converted"

    db.commit()

    if member:
        msg = (
            f"🎉 *Payment Verified & Pass Activated!*\n\n"
            f"Hey {member.full_name}! Your payment of *₹{float(payment.amount):,.0f}* at *{current_user.name}* has been verified!\n\n"
            f"🪪 *Digital QR Access Pass:* ACTIVE\n"
            f"📅 *Valid Till:* {member.end_date.strftime('%d %b %Y') if member.end_date else 'Active'}\n\n"
            f"Access your live pass anytime: {SITE_BASE_URL}/customer_portal.html"
        )
        await send_whatsapp_message(member.phone, msg, sender_name=current_user.name, channel="channel_2")

    record_audit(db, current_user.id, current_user.owner_name, "APPROVE_PAYMENT", "payment", payment_id, f"Approved payment of ₹{payment.amount} for member #{payment.member_id}")
    return {"status": "success", "message": "Payment approved and member pass activated!", "payment_id": payment_id}


@router.post("/payments/{payment_id}/reject")
def reject_customer_payment(
    payment_id: int,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    payment = db.query(models.Payment).filter(
        models.Payment.id == payment_id,
        models.Payment.gym_id == current_user.id
    ).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")

    payment.payment_status = "rejected"
    db.commit()
    record_audit(db, current_user.id, current_user.owner_name, "REJECT_PAYMENT", "payment", payment_id, f"Rejected payment of ₹{payment.amount} (#{payment_id})")
    return {"status": "success", "message": "Payment rejected.", "payment_id": payment_id}


@router.delete("/payments/{payment_id}")
def delete_payment(payment_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    payment = db.query(models.Payment).filter(
        models.Payment.id == payment_id,
        models.Payment.gym_id == current_user.id
    ).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")
    amt = payment.amount
    db.delete(payment)
    db.commit()
    record_audit(db, current_user.id, current_user.owner_name, "DELETE_PAYMENT", "payment", payment_id, f"Deleted payment record of ₹{amt} (#{payment_id})")
    return {"message": "Payment record deleted", "id": payment_id}
