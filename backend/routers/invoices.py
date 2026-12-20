from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import date, datetime, timedelta
from decimal import Decimal
import secrets

import models
import schemas
import auth
from database import get_db
from routers.shared import record_audit
from whatsapp_cloud import send_whatsapp_message
from routers.shared import SITE_BASE_URL

router = APIRouter(tags=["Invoices"])


@router.get("/invoices")
def get_all_invoices(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    invoices = db.query(models.Invoice).filter(models.Invoice.gym_id == current_user.id).order_by(models.Invoice.id.desc()).all()
    result = []
    for inv in invoices:
        m = db.query(models.Member).filter(models.Member.id == inv.member_id).first()
        result.append({
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "member_id": inv.member_id,
            "member_name": m.full_name if m else "Customer",
            "member_phone": m.phone if m else "-",
            "service_name": inv.service_name,
            "subtotal": float(inv.subtotal),
            "tax_amount": float(inv.tax_amount),
            "total_amount": float(inv.total_amount),
            "payment_status": inv.payment_status,
            "payment_mode": inv.payment_mode,
            "created_at": inv.created_at.strftime("%d %b %Y")
        })
    return result


@router.post("/invoices/generate")
async def generate_invoice(data: schemas.InvoiceCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    member = db.query(models.Member).filter(
        models.Member.id == data.member_id,
        models.Member.gym_id == current_user.id
    ).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    seq = db.query(models.Invoice).filter(models.Invoice.gym_id == current_user.id).count() + 1
    inv_num = f"INV-{current_user.id}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{seq:04d}-{secrets.token_hex(2).upper()}"

    invoice = models.Invoice(
        gym_id=current_user.id,
        member_id=member.id,
        payment_id=data.payment_id,
        invoice_number=inv_num,
        service_name=data.service_name or "Service / Membership",
        subtotal=data.subtotal,
        tax_amount=data.tax_amount or Decimal("0.00"),
        total_amount=data.total_amount,
        payment_status=data.payment_status or "paid",
        payment_mode=data.payment_mode or "UPI"
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)

    msg = f"🧾 *Official Tax Invoice:* {inv_num}\n\nDear {member.full_name},\nThank you for choosing *{current_user.name}*!\n\n📌 *Service:* {invoice.service_name}\n💰 *Amount:* ₹{float(invoice.total_amount):,.2f}\n💳 *Payment Mode:* {invoice.payment_mode}\n📅 *Date:* {invoice.created_at.strftime('%d %b %Y')}\n\nView digital receipt anytime in your portal: {SITE_BASE_URL}/customer_portal.html"
    await send_whatsapp_message(member.phone, msg, sender_name=current_user.name, channel="channel_2")

    return {
        "status": "success",
        "invoice_number": inv_num,
        "invoice_id": invoice.id,
        "total_amount": float(invoice.total_amount)
    }


@router.get("/invoices/{invoice_id}")
def get_invoice_detail(invoice_id: int, request: Request, db: Session = Depends(get_db)):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required to view invoice.")
    token = auth_header.split(" ", 1)[1]
    try:
        payload = auth.jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token.")

    inv = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    gym = db.query(models.Gym).filter(models.Gym.id == inv.gym_id).first()
    member = db.query(models.Member).filter(models.Member.id == inv.member_id).first()

    sub = payload.get("sub")
    role = payload.get("role", "owner")
    authorized = False
    if role == "customer":
        if member and sub and sub.strip() == (member.phone or "").strip():
            authorized = True
    else:
        owner = db.query(models.Gym).filter(models.Gym.email == sub).first()
        if owner:
            try:
                from routers.shared import _ensure_branch_access
                _ensure_branch_access(db, inv.gym_id, owner)
                authorized = True
            except HTTPException:
                authorized = False
    if not authorized:
        raise HTTPException(status_code=403, detail="Access denied to this invoice.")

    return {
        "invoice_number": inv.invoice_number,
        "business": {
            "name": gym.name if gym else "AutoBiz",
            "owner": gym.owner_name if gym else "",
            "phone": gym.phone if gym else "",
            "city": gym.city if gym else "Guwahati",
            "upi_id": gym.upi_id if gym else ""
        },
        "customer": {
            "name": member.full_name if member else "Customer",
            "phone": member.phone if member else "",
            "email": member.email if member else ""
        },
        "service_name": inv.service_name,
        "subtotal": float(inv.subtotal),
        "tax_amount": float(inv.tax_amount),
        "total_amount": float(inv.total_amount),
        "payment_status": inv.payment_status,
        "payment_mode": inv.payment_mode,
        "date": inv.created_at.strftime("%d %B %Y, %I:%M %p")
    }


@router.get("/invoices/customer/{phone}")
def get_customer_invoices(
    phone: str,
    current_phone: str = Depends(auth.get_current_customer),
    db: Session = Depends(get_db)
):
    if current_phone.strip() != phone.strip():
        raise HTTPException(status_code=403, detail="Access denied. You can only view your own invoices.")
    member = db.query(models.Member).filter(models.Member.phone == phone.strip()).first()
    if not member:
        return []
    invoices = db.query(models.Invoice).filter(models.Invoice.member_id == member.id).order_by(models.Invoice.id.desc()).all()
    return [
        {
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "service_name": inv.service_name,
            "total_amount": float(inv.total_amount),
            "payment_status": inv.payment_status,
            "date": inv.created_at.strftime("%d %b %Y")
        } for inv in invoices
    ]


# --- Service Plans ---
@router.get("/plans", response_model=List[schemas.ServicePlanResponse])
def get_plans(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    return db.query(models.ServicePlan).filter(models.ServicePlan.gym_id == current_user.id, models.ServicePlan.is_active == True).all()


@router.post("/plans", response_model=schemas.ServicePlanResponse)
def create_plan(data: schemas.ServicePlanCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    plan = models.ServicePlan(
        gym_id=current_user.id,
        name=data.name,
        price=data.price,
        duration_days=data.duration_days or 30,
        description=data.description
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


@router.delete("/plans/{plan_id}")
def delete_plan(plan_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    plan = db.query(models.ServicePlan).filter(
        models.ServicePlan.id == plan_id,
        models.ServicePlan.gym_id == current_user.id
    ).first()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    plan.is_active = False
    db.commit()
    return {"message": "Plan removed successfully", "id": plan_id}


# --- Reviews ---
@router.post("/reviews/feedback", response_model=schemas.ReviewResponse)
def submit_customer_review(review: schemas.ReviewCreate, gym_id: Optional[int] = None, db: Session = Depends(get_db)):
    target_gym_id = review.gym_id or gym_id or 1
    sentiment = "POSITIVE" if review.rating >= 4 else "CRITICAL"
    is_google = (review.rating >= 4)

    db_rev = models.Review(
        gym_id=target_gym_id,
        customer_name=review.customer_name,
        customer_phone=review.customer_phone,
        rating=review.rating,
        feedback_text=review.feedback_text,
        sentiment=sentiment,
        is_google_shared=is_google
    )
    db.add(db_rev)
    db.commit()
    db.refresh(db_rev)

    record_audit(db, target_gym_id, review.customer_name, "SUBMIT_REVIEW", "review", db_rev.id, f"Submitted {review.rating}★ review ({sentiment})")
    return db_rev


@router.get("/reviews", response_model=List[schemas.ReviewResponse])
def get_business_reviews(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    return db.query(models.Review).filter(models.Review.gym_id == current_user.id).order_by(models.Review.created_at.desc()).all()


# --- Documents ---
@router.get("/documents", response_model=List[schemas.DocumentResponse])
def get_documents(member_id: Optional[int] = None, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    q = db.query(models.DocumentRecord).filter(models.DocumentRecord.gym_id == current_user.id)
    if member_id:
        q = q.filter(models.DocumentRecord.member_id == member_id)
    return q.order_by(models.DocumentRecord.created_at.desc()).all()


@router.post("/documents/upload", response_model=schemas.DocumentResponse)
def upload_document(doc: schemas.DocumentCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    db_doc = models.DocumentRecord(
        gym_id=current_user.id,
        member_id=doc.member_id,
        doc_type=doc.doc_type,
        title=doc.title,
        file_url=doc.file_url or "/static/mock_doc.pdf",
        notes=doc.notes
    )
    db.add(db_doc)
    db.commit()
    db.refresh(db_doc)
    record_audit(db, current_user.id, current_user.owner_name, "UPLOAD_DOCUMENT", "document", db_doc.id, f"Uploaded {doc.doc_type}: {doc.title}")
    return db_doc


# --- Timeline ---
@router.get("/members/{member_id}/timeline", response_model=List[schemas.TimelineEventResponse])
def get_customer_timeline(member_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    events = db.query(models.CustomerTimelineEvent).filter(
        models.CustomerTimelineEvent.gym_id == current_user.id,
        models.CustomerTimelineEvent.member_id == member_id
    ).order_by(models.CustomerTimelineEvent.created_at.desc()).all()

    if not events:
        mem = db.query(models.Member).filter(models.Member.id == member_id, models.Member.gym_id == current_user.id).first()
        if mem:
            e1 = models.CustomerTimelineEvent(
                gym_id=current_user.id, member_id=member_id, event_type="LEAD_CAPTURED",
                title="Lead Captured via AutoBiz", description="Customer discovered business & registered contact", staff_name="AI Bot"
            )
            e2 = models.CustomerTimelineEvent(
                gym_id=current_user.id, member_id=member_id, event_type="MEMBERSHIP_PURCHASED",
                title=f"Subscribed to {mem.membership_type}", description=f"Active membership started on {mem.start_date}", staff_name=current_user.owner_name
            )
            db.add_all([e1, e2])
            db.commit()
            return [e2, e1]
    return events


@router.post("/members/{member_id}/timeline", response_model=schemas.TimelineEventResponse)
def add_timeline_event(member_id: int, event: schemas.TimelineEventCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    db_event = models.CustomerTimelineEvent(
        gym_id=current_user.id,
        member_id=member_id,
        event_type=event.event_type,
        title=event.title,
        description=event.description,
        staff_name=event.staff_name or current_user.owner_name,
        amount=event.amount
    )
    db.add(db_event)
    db.commit()
    db.refresh(db_event)
    return db_event
