from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import date
from pydantic import BaseModel

import models
import schemas
import auth
from database import get_db
from routers.shared import _ensure_branch_access, record_audit

router = APIRouter(tags=["Members"])


@router.post("/members/add", response_model=schemas.MemberResponse)
def add_member(member: schemas.MemberCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    db_member = models.Member(
        gym_id=current_user.id,
        full_name=member.full_name,
        phone=member.phone, email=member.email,
        membership_type=member.membership_type,
        start_date=member.start_date, end_date=member.end_date
    )
    db.add(db_member)
    db.commit()
    db.refresh(db_member)
    return db_member


@router.get("/members", response_model=List[schemas.MemberResponse])
def all_members(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    return db.query(models.Member).filter(models.Member.gym_id == current_user.id).all()


@router.get("/gyms/{gym_id}/members", response_model=List[schemas.MemberResponse])
def gym_members(gym_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    _ensure_branch_access(db, gym_id, current_user)
    return db.query(models.Member).filter(models.Member.gym_id == gym_id).all()


class MemberUpdate(BaseModel):
    full_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    membership_type: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    is_active: Optional[bool] = None


@router.patch("/members/{member_id}")
def update_member(member_id: int, data: MemberUpdate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    member = db.query(models.Member).filter(
        models.Member.id == member_id,
        models.Member.gym_id == current_user.id
    ).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    if data.full_name is not None: member.full_name = data.full_name
    if data.phone is not None: member.phone = data.phone
    if data.email is not None: member.email = data.email
    if data.membership_type is not None: member.membership_type = data.membership_type
    if data.start_date is not None: member.start_date = data.start_date
    if data.end_date is not None: member.end_date = data.end_date
    if data.is_active is not None: member.is_active = data.is_active

    db.commit()
    db.refresh(member)
    record_audit(db, current_user.id, current_user.owner_name, "UPDATE_MEMBER", "member", member.id, f"Updated customer {member.full_name} details")
    return {"message": "Member updated successfully", "member": {
        "id": member.id, "full_name": member.full_name, "phone": member.phone,
        "membership_type": member.membership_type, "is_active": member.is_active
    }}


@router.delete("/members/{member_id}")
def delete_member(member_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    member = db.query(models.Member).filter(
        models.Member.id == member_id,
        models.Member.gym_id == current_user.id
    ).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    mem_name = member.full_name
    db.delete(member)
    db.commit()
    record_audit(db, current_user.id, current_user.owner_name, "DELETE_MEMBER", "member", member_id, f"Removed customer {mem_name} (#{member_id})")
    return {"message": "Member removed successfully", "id": member_id}
