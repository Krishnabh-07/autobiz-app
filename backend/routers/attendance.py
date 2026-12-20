from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from datetime import date, datetime, timedelta

import models
import schemas
import auth
from database import get_db
from routers.shared import record_audit

router = APIRouter(tags=["Attendance"])


@router.post("/attendance/check-in")
async def attendance_check_in(
    req: schemas.AttendanceCheckIn,
    principal=Depends(auth.require_roles({"owner", "manager", "receptionist", "trainer"})),
    db: Session = Depends(get_db)
):
    current_user, actor_role, actor_name = principal
    member = None
    if req.member_id:
        member = db.query(models.Member).filter(
            models.Member.id == req.member_id,
            models.Member.gym_id == current_user.id
        ).first()
    elif req.phone:
        member = db.query(models.Member).filter(
            models.Member.phone == req.phone.strip(),
            models.Member.gym_id == current_user.id
        ).first()

    if not member:
        raise HTTPException(status_code=404, detail="Customer / Member record not found for your business")

    today = date.today()
    if member.end_date and member.end_date < today:
        raise HTTPException(status_code=400, detail="Membership expired. Please renew to check in.")

    now = datetime.now()
    attendance_record = models.Attendance(
        gym_id=member.gym_id,
        member_id=member.id,
        check_in_time=now,
        method=req.method or "QR",
        notes=req.notes
    )
    db.add(attendance_record)
    db.commit()
    db.refresh(attendance_record)

    gym = db.query(models.Gym).filter(models.Gym.id == member.gym_id).first()
    gym_name = gym.name if gym else "our facility"

    return {
        "status": "success",
        "message": f"Welcome {member.full_name}! Check-in verified successfully at {gym_name}.",
        "attendance_id": attendance_record.id,
        "member_name": member.full_name,
        "member_phone": member.phone,
        "check_in_time": now.strftime("%I:%M %p, %d %b %Y"),
        "method": req.method or "QR"
    }


@router.get("/attendance/today")
def get_today_attendance(
    principal=Depends(auth.require_roles({"owner", "manager", "receptionist", "trainer"})),
    db: Session = Depends(get_db)
):
    current_user, _, _ = principal
    today_start = datetime.combine(date.today(), datetime.min.time())
    records = db.query(models.Attendance).filter(
        models.Attendance.gym_id == current_user.id,
        models.Attendance.check_in_time >= today_start
    ).order_by(models.Attendance.check_in_time.desc()).all()

    result = []
    for r in records:
        m = db.query(models.Member).filter(models.Member.id == r.member_id).first()
        result.append({
            "id": r.id,
            "member_id": r.member_id,
            "member_name": m.full_name if m else "Unknown",
            "member_phone": m.phone if m else "-",
            "check_in_time": r.check_in_time.strftime("%I:%M %p"),
            "method": r.method,
            "notes": r.notes
        })
    return result


@router.get("/attendance/history")
def get_attendance_history(days: int = 30, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    cutoff = datetime.now() - timedelta(days=days)
    records = db.query(models.Attendance).filter(
        models.Attendance.gym_id == current_user.id,
        models.Attendance.check_in_time >= cutoff
    ).order_by(models.Attendance.check_in_time.desc()).all()

    result = []
    for r in records:
        m = db.query(models.Member).filter(models.Member.id == r.member_id).first()
        result.append({
            "id": r.id,
            "member_id": r.member_id,
            "member_name": m.full_name if m else "Unknown",
            "member_phone": m.phone if m else "-",
            "check_in_time": r.check_in_time.strftime("%d %b %Y, %I:%M %p"),
            "method": r.method
        })
    return result


@router.get("/attendance/member/{phone}")
def get_member_attendance_portal(
    phone: str,
    current_phone: str = Depends(auth.get_current_customer),
    db: Session = Depends(get_db)
):
    if current_phone.strip() != phone.strip():
        raise HTTPException(status_code=403, detail="Access denied. You can only view your own attendance.")
    member = db.query(models.Member).filter(models.Member.phone == phone.strip()).first()
    if not member:
        return []
    records = db.query(models.Attendance).filter(
        models.Attendance.member_id == member.id
    ).order_by(models.Attendance.check_in_time.desc()).limit(20).all()

    return [
        {
            "id": r.id,
            "check_in_time": r.check_in_time.strftime("%d %b %Y, %I:%M %p"),
            "method": r.method
        } for r in records
    ]
