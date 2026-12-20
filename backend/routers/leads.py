from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, date
import asyncio

import models
import schemas
import auth
from database import get_db
from routers.shared import _ensure_branch_access, record_audit
from whatsapp_cloud import send_whatsapp_message

router = APIRouter(tags=["Leads"])


@router.post("/leads/create", response_model=schemas.LeadResponse)
async def create_lead(lead: schemas.LeadCreate, db: Session = Depends(get_db)):
    gym = db.query(models.Gym).filter(models.Gym.id == lead.gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Business not found")

    if lead.time_slot:
        existing_booked = db.query(models.Lead).filter(
            models.Lead.gym_id == lead.gym_id,
            models.Lead.time_slot == lead.time_slot,
            models.Lead.status == "booked"
        ).count()
        if existing_booked >= 4:
            raise HTTPException(status_code=400, detail=f"Slot '{lead.time_slot}' is currently full! Please choose another batch.")

    db_lead = models.Lead(
        gym_id=lead.gym_id, name=lead.name, phone=lead.phone,
        email=lead.email, source=lead.source, notes=lead.notes,
        status="booked", trial_date=lead.trial_date, time_slot=lead.time_slot
    )
    db.add(db_lead)
    db.commit()
    db.refresh(db_lead)

    gym_name = gym.name if gym else "our club"
    slot_info = f" for the *{lead.time_slot}* batch" if lead.time_slot else ""
    msg = f"Hey {lead.name}! 🎉\n\nYour Free Workout Trial at *{gym_name}*{slot_info} has been successfully booked!\n\n📍 We've reserved your spot. Please arrive 10 mins early.\n\nSee you soon! 💪"
    await send_whatsapp_message(lead.phone, msg, sender_name=gym_name, channel="channel_2")

    return db_lead


@router.get("/gyms/{gym_id}/leads", response_model=List[schemas.LeadResponse])
def gym_leads(gym_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    _ensure_branch_access(db, gym_id, current_user)
    return db.query(models.Lead).filter(models.Lead.gym_id == gym_id).all()


@router.patch("/leads/{lead_id}/status", response_model=schemas.LeadResponse)
async def update_lead(
    lead_id: int,
    update_data: schemas.LeadUpdateStatus,
    current_user: models.Gym = Depends(auth.get_current_owner),
    db: Session = Depends(get_db)
):
    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    _ensure_branch_access(db, lead.gym_id, current_user)

    old_status = lead.status
    lead.status = update_data.status
    if update_data.notes:
        lead.notes = update_data.notes
    if update_data.trial_date:
        lead.trial_date = update_data.trial_date
    if update_data.time_slot:
        lead.time_slot = update_data.time_slot

    db.commit()
    db.refresh(lead)

    if old_status != "completed" and lead.status == "completed":
        gym = db.query(models.Gym).filter(models.Gym.id == lead.gym_id).first()
        gym_name = gym.name if gym else "our club"
        from routers.shared import SITE_BASE_URL
        msg = f"Hey {lead.name}! 🔥\n\nHope you enjoyed your workout session at {gym_name} today!\n\nReady to crush your goals? 💪 We have special membership offers unlocked just for you.\n\nClick here to choose your plan and activate your digital ID instantly: {SITE_BASE_URL}/customer_portal.html\n\nSee you tomorrow!"
        await send_whatsapp_message(lead.phone, msg, sender_name=gym_name, channel="channel_2")

    return lead


@router.delete("/leads/{lead_id}")
def delete_lead(lead_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    lead = db.query(models.Lead).filter(
        models.Lead.id == lead_id,
        models.Lead.gym_id == current_user.id
    ).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    db.delete(lead)
    db.commit()
    return {"message": "Lead removed successfully", "id": lead_id}
