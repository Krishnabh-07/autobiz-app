import os
import sys
import secrets
import random
import logging
from datetime import date, datetime, timedelta
from typing import Optional
from decimal import Decimal
from pydantic import BaseModel

from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import func

import models
import schemas
import auth
from database import get_db
from routers.shared import SITE_BASE_URL

router = APIRouter(tags=["Authentication"])

logger = logging.getLogger("routers.auth")


class OTPRequest(BaseModel):
    phone: str
    email: Optional[str] = None


class OTPVerify(BaseModel):
    phone: str
    otp: str


def check_rate_limit(key: str, max_attempts: int, period_seconds: int):
    from database import SessionLocal
    now = datetime.now()
    cutoff = now - timedelta(seconds=period_seconds)
    db_rl = SessionLocal()
    try:
        db_rl.query(models.RateLimitEvent).filter(
            models.RateLimitEvent.limit_key == key,
            models.RateLimitEvent.created_at <= cutoff
        ).delete(synchronize_session=False)
        recent_count = db_rl.query(func.count(models.RateLimitEvent.id)).filter(
            models.RateLimitEvent.limit_key == key,
            models.RateLimitEvent.created_at > cutoff
        ).scalar() or 0
        if recent_count >= max_attempts:
            db_rl.commit()
            raise HTTPException(
                status_code=429,
                detail=f"Too many requests. Please try again after {period_seconds} seconds."
            )
        db_rl.add(models.RateLimitEvent(limit_key=key, created_at=now))
        db_rl.commit()
    except HTTPException:
        raise
    except Exception as rl_err:
        db_rl.rollback()
        logging.getLogger("rate_limit").warning(f"Rate limit check failed open: {rl_err}")
    finally:
        db_rl.close()


@router.post("/auth/register", response_model=schemas.GymResponse)
def register_business(data: schemas.BusinessRegister, db: Session = Depends(get_db)):
    check_rate_limit(f"register:{data.email.strip().lower()}", 5, 3600)
    if len(data.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long")

    existing_email = db.query(models.Gym).filter(models.Gym.email == data.email).first()
    if existing_email:
        raise HTTPException(status_code=400, detail="An account with this email already exists")

    existing_phone = db.query(models.Gym).filter(models.Gym.phone == data.phone).first()
    if existing_phone:
        raise HTTPException(status_code=400, detail="An account with this phone number already exists")

    hashed_pwd = auth.get_password_hash(data.password)
    join_date = date.today()
    db_business = models.Gym(
        name=data.name,
        owner_name=data.owner_name,
        phone=data.phone,
        email=data.email,
        password_hash=hashed_pwd,
        business_type=data.business_type or "gym",
        city=data.city,
        state=data.state,
        district=data.district,
        address_line=data.address_line,
        subscription_status="trial",
        subscription_start=join_date,
        subscription_end=join_date + timedelta(days=14),
        subscription_plan="monthly"
    )
    db.add(db_business)
    db.commit()
    db.refresh(db_business)
    return db_business


@router.post("/auth/staff/login", response_model=schemas.StaffTokenResponse)
def staff_login(req: schemas.StaffLoginRequest, db: Session = Depends(get_db)):
    ident = (req.identifier or "").strip()
    if not ident:
        raise HTTPException(status_code=400, detail="Email or phone is required.")
    check_rate_limit(f"staff_login:{ident}", 5, 300)

    staff = db.query(models.Staff).filter(
        ((models.Staff.email == ident) | (models.Staff.phone == ident)),
        models.Staff.is_active == True
    ).first()
    if not staff or not staff.password_hash or not auth.verify_password(req.password, staff.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid staff credentials.")

    gym = db.query(models.Gym).filter(models.Gym.id == staff.gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Associated business not found.")

    access_token = auth.create_access_token(data={
        "sub": f"staff:{staff.id}",
        "role": (staff.role or "trainer").lower(),
        "gym_id": staff.gym_id,
    })
    return schemas.StaffTokenResponse(
        access_token=access_token,
        staff_id=staff.id,
        staff_name=staff.full_name,
        role=(staff.role or "trainer").lower(),
        gym_id=staff.gym_id,
        business_name=gym.name,
    )


@router.post("/auth/login", response_model=schemas.Token)
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    check_rate_limit(f"login:{form_data.username}", 5, 300)

    business = db.query(models.Gym).filter(models.Gym.email == form_data.username).first()
    if not business or not business.password_hash or not auth.verify_password(form_data.password, business.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password")
    access_token = auth.create_access_token(data={"sub": business.email})
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "business_id": business.id,
        "business_name": business.name,
        "business_type": business.business_type or "gym"
    }


@router.post("/auth/forgot-password")
async def forgot_password(req_data: schemas.ForgotPasswordRequest, db: Session = Depends(get_db)):
    check_rate_limit(f"forgot_pass:{req_data.email}", 3, 3600)

    gym = db.query(models.Gym).filter(models.Gym.email == req_data.email).first()
    if not gym:
        return {"message": "If this email is registered, a password reset link has been generated."}

    token = secrets.token_urlsafe(32)
    expires_at = datetime.now() + timedelta(minutes=30)

    reset_entry = models.PasswordResetToken(
        email=req_data.email,
        token=token,
        expires_at=expires_at
    )
    db.add(reset_entry)
    db.commit()

    reset_link = f"{SITE_BASE_URL}/index.html?reset_token={token}"
    if os.environ.get("ENVIRONMENT", "development").lower() != "production":
        logging.getLogger("auth").info(f"[DEV] Password reset link generated for {req_data.email}")

    from whatsapp_cloud import send_whatsapp_message
    import asyncio
    msg_text = f"🔐 *AutoBiz Security Reset*:\nA password reset request was initiated for your business account.\n\nClick this link to change your password (valid for 30 minutes):\n{reset_link}"
    await send_whatsapp_message(gym.phone, msg_text, sender_name="AutoBiz Auth", channel="channel_2")

    resp = {"message": "If this email is registered, a password reset link has been sent."}
    if os.environ.get("EXPOSE_DEV_SECRETS", "false").lower() == "true":
        resp["mock_link"] = reset_link
    return resp


@router.post("/auth/reset-password")
def reset_password(req_data: schemas.ResetPasswordRequest, db: Session = Depends(get_db)):
    check_rate_limit(f"reset_pass:{req_data.token}", 5, 900)

    token_entry = db.query(models.PasswordResetToken).filter(
        models.PasswordResetToken.token == req_data.token,
        models.PasswordResetToken.used == False,
        models.PasswordResetToken.expires_at > datetime.now()
    ).first()

    if not token_entry:
        raise HTTPException(status_code=400, detail="Invalid, expired or already used reset token")

    gym = db.query(models.Gym).filter(models.Gym.email == token_entry.email).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Associated business account not found")

    if len(req_data.new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long")

    gym.password_hash = auth.get_password_hash(req_data.new_password)
    token_entry.used = True
    db.commit()

    return {"message": "Password has been successfully reset. You can now login."}


@router.post("/auth/member/request-otp")
async def request_member_otp(req: OTPRequest, db: Session = Depends(get_db)):
    now = datetime.now()
    phone = req.phone.strip()
    email_address = req.email.strip() if req.email else None

    if not phone:
        raise HTTPException(status_code=400, detail="Phone number is required")

    last_verification = db.query(models.OTPVerification).filter(
        models.OTPVerification.phone == phone
    ).order_by(models.OTPVerification.id.desc()).first()

    if last_verification and (now - last_verification.last_sent_at).total_seconds() < 60:
        remaining = 60 - int((now - last_verification.last_sent_at).total_seconds())
        raise HTTPException(
            status_code=429,
            detail=f"Please wait {remaining} seconds before requesting another OTP."
        )

    check_rate_limit(f"otp_phone:{phone}", 5, 3600)

    otp_code = str(secrets.randbelow(900000) + 100000)

    verification = models.OTPVerification(
        phone=phone,
        otp=otp_code,
        expires_at=now + timedelta(minutes=5),
        attempts=0,
        last_sent_at=now,
        verified=False
    )
    db.add(verification)
    db.commit()

    from whatsapp_cloud import send_whatsapp_message
    msg_text = f"🤖 AutoBiz Pass:\nAapka login OTP hai: *{otp_code}*\n\nApne portal me access ke liye ise darj karein! 🚀"
    await send_whatsapp_message(phone, msg_text, sender_name="AutoBiz Auth", channel="channel_2")

    email_sent_ok = False
    if email_address:
        import email_service
        email_body = f"Hello,\n\nYour OTP for AutoBiz Login is: {otp_code}\n\nDo not share this OTP with anyone.\n\nThanks,\nAutoBiz Team"
        email_sent_ok = email_service.send_email(to_email=email_address, subject="Your AutoBiz Login OTP", body=email_body, is_html=False)
        if not email_sent_ok:
            logging.getLogger("auth").warning("OTP email delivery failed or SMTP not configured; continuing with WhatsApp OTP.")
    else:
        member = db.query(models.Member).filter(models.Member.phone == phone).first()
        if member and member.email:
            import email_service
            email_body = f"Hello {member.full_name},\n\nYour OTP for AutoBiz Login is: {otp_code}\n\nDo not share this OTP with anyone.\n\nThanks,\nAutoBiz Team"
            email_sent_ok = email_service.send_email(to_email=member.email, subject="Your AutoBiz Login OTP", body=email_body, is_html=False)
            if not email_sent_ok:
                logging.getLogger("auth").warning("Member OTP email delivery failed or SMTP not configured; continuing with WhatsApp OTP.")

    msg_out = "OTP Sent successfully via WhatsApp and Email" if email_sent_ok else "OTP Sent via WhatsApp"
    resp = {"message": msg_out}
    if os.environ.get("EXPOSE_DEV_SECRETS", "false").lower() == "true":
        resp["mock_otp"] = otp_code
    return resp


@router.post("/auth/member/verify-otp")
def verify_member_otp(req: OTPVerify, db: Session = Depends(get_db)):
    now = datetime.now()
    phone = req.phone.strip()

    verification = db.query(models.OTPVerification).filter(
        models.OTPVerification.phone == phone,
        models.OTPVerification.verified == False
    ).order_by(models.OTPVerification.id.desc()).first()

    if not verification:
        raise HTTPException(status_code=400, detail="No active OTP request found for this phone number")

    if verification.attempts >= 3:
        raise HTTPException(status_code=400, detail="Too many incorrect attempts. Please request a new OTP.")

    if verification.expires_at < now:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    verification.attempts += 1
    db.commit()

    if verification.otp != req.otp:
        remaining_attempts = max(0, 3 - verification.attempts)
        if remaining_attempts == 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid OTP. Attempts limit reached. Please request a new one."
            )
        raise HTTPException(status_code=400, detail=f"Invalid OTP. {remaining_attempts} attempts remaining.")

    verification.verified = True
    db.commit()

    access_token = auth.create_access_token(data={"sub": phone, "role": "customer"})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "phone": phone
    }


@router.get("/auth/member/status/{phone}")
def get_customer_status(
    phone: str,
    current_phone: str = Depends(auth.get_current_customer),
    db: Session = Depends(get_db)
):
    if current_phone.strip() != phone.strip():
        raise HTTPException(status_code=403, detail="Access denied. You can only view your own status.")

    def gym_to_dict(g):
        return {"id": g.id, "name": g.name, "owner_name": g.owner_name, "phone": g.phone, "upi_id": g.upi_id or ""} if g else None

    member = db.query(models.Member).filter(models.Member.phone == phone).order_by(models.Member.id.desc()).first()
    if member:
        state = "ACTIVE_MEMBER"
        if member.end_date and member.end_date < date.today():
            state = "EXPIRED_MEMBER"
        gym = db.query(models.Gym).filter(models.Gym.id == member.gym_id).first()
        return {
            "phone": phone, "state": state,
            "data": {
                "id": member.id, "full_name": member.full_name, "phone": member.phone,
                "membership_type": member.membership_type or "Plan",
                "start_date": str(member.start_date) if member.start_date else None,
                "end_date": str(member.end_date) if member.end_date else None,
                "is_active": member.is_active
            },
            "gym_data": gym_to_dict(gym)
        }

    lead = db.query(models.Lead).filter(models.Lead.phone == phone).order_by(models.Lead.id.desc()).first()
    if lead:
        state = "TRIAL_BOOKED" if lead.status == "booked" else ("TRIAL_COMPLETED" if lead.status == "completed" else "NEW_LEAD")
        gym = db.query(models.Gym).filter(models.Gym.id == lead.gym_id).first()
        return {
            "phone": phone, "state": state,
            "data": {
                "id": lead.id, "name": lead.name, "phone": lead.phone,
                "status": lead.status, "notes": lead.notes,
                "trial_date": str(lead.trial_date) if lead.trial_date else None,
                "time_slot": lead.time_slot or "Standard Batch"
            },
            "gym_data": gym_to_dict(gym)
        }

    return {"phone": phone, "state": "NEW_LEAD", "data": None, "gym_data": None}


@router.get("/auth/me", response_model=schemas.GymResponse)
def get_profile(current_user: models.Gym = Depends(auth.get_current_owner)):
    return current_user


@router.post("/auth/refresh")
def refresh_owner_token(current_user: models.Gym = Depends(auth.get_current_owner)):
    """Issues a fresh access token for an authenticated business owner."""
    access_token = auth.create_access_token(data={"sub": current_user.email})
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "business_id": current_user.id,
        "business_name": current_user.name,
        "business_type": current_user.business_type or "gym",
    }
