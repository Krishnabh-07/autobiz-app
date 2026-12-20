from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List

import models
import schemas
import auth
from database import get_db
from routers.shared import record_audit

router = APIRouter(tags=["Staff & RBAC"])


@router.get("/staff", response_model=List[schemas.StaffResponse])
def get_staff_members(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    return db.query(models.Staff).filter(models.Staff.gym_id == current_user.id).order_by(models.Staff.id.desc()).all()


@router.post("/staff", response_model=schemas.StaffResponse)
def create_staff_member(data: schemas.StaffCreate, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    if not data.password or len(data.password) < 6:
        raise HTTPException(status_code=400, detail="Staff password is required and must be at least 6 characters long.")
    staff = models.Staff(
        gym_id=current_user.id,
        full_name=data.full_name,
        phone=data.phone,
        email=data.email,
        role=data.role or "trainer",
        password_hash=auth.get_password_hash(data.password),
        is_active=True
    )
    db.add(staff)
    db.commit()
    db.refresh(staff)
    return staff


@router.delete("/staff/{staff_id}")
def delete_staff_member(staff_id: int, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    staff = db.query(models.Staff).filter(
        models.Staff.id == staff_id,
        models.Staff.gym_id == current_user.id
    ).first()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff member not found")
    db.delete(staff)
    db.commit()
    return {"message": "Staff member removed successfully", "id": staff_id}
