"""
scheduler.py — Automated Background AI Scheduler for Channel 1 & Channel 2
Runs 24/7 in background to trigger automated WhatsApp messages:
Channel 1: Krishnabh -> Owner (Subscription Expiry & Defaulter alerts)
Channel 2: Gym Owner -> Member / Lead (3-day expiry & Post-trial follow-up)
"""

import os
import sys

_current_dir = os.path.dirname(os.path.abspath(__file__))
if _current_dir not in sys.path:
    sys.path.insert(0, _current_dir)

from datetime import date, datetime, timedelta
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
import database
import models
import bot_ai
import whatsapp_cloud
import logging

logger = logging.getLogger("scheduler")
scheduler = BackgroundScheduler()


def _already_sent(db: Session, reminder_key: str) -> bool:
    return db.query(models.SentReminder.id).filter(
        models.SentReminder.reminder_key == reminder_key
    ).first() is not None


def _record_sent_reminder(db: Session, reminder_key: str, gym_id, channel: str, target_phone: str) -> bool:
    """Persists SentReminder after a successful dispatch, handling concurrent inserts safely."""
    db.add(models.SentReminder(
        reminder_key=reminder_key,
        gym_id=gym_id,
        channel=channel,
        target_phone=target_phone,
        sent_date=date.today(),
    ))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def run_channel_1_superadmin_jobs():
    """
    CHANNEL 1 (Krishnabh to Owner):
    Scans business owners with subscription expiring in 3 days or expired.
    Deduplicated daily via SentReminder table.
    """
    db: Session = database.SessionLocal()
    tpl_expiry = os.getenv("WHATSAPP_TEMPLATE_OWNER_EXPIRY", "").strip() or None
    tpl_expired = os.getenv("WHATSAPP_TEMPLATE_OWNER_EXPIRED", "").strip() or None
    try:
        today = date.today()
        three_days = today + timedelta(days=3)

        # 1. Expiring in 3 days
        expiring_gyms = db.query(models.Gym).filter(
            models.Gym.subscription_end.between(today, three_days)
        ).all()

        for gym in expiring_gyms:
            r_key = f"owner_expiry:{gym.id}:{today.isoformat()}"
            if _already_sent(db, r_key):
                continue
            days_left = max((gym.subscription_end - today).days if gym.subscription_end else 0, 1)
            msg = bot_ai.get_owner_subscription_reminder(
                owner_name=gym.owner_name,
                business_name=gym.name,
                days_left=days_left,
            )
            res = whatsapp_cloud.send_whatsapp_message_sync(
                to_phone=gym.phone,
                message_text=msg,
                sender_name="Krishnabh (Platform Owner)",
                channel="channel_1",
                gym_id=gym.id,
                template_name=tpl_expiry,
                template_params=[gym.owner_name, gym.name, str(days_left)] if tpl_expiry else None,
            )
            if res.get("success"):
                _record_sent_reminder(db, r_key, gym.id, "channel_1", gym.phone)

        # 2. Defaulters / Expired
        expired_gyms = db.query(models.Gym).filter(
            models.Gym.subscription_status == "expired"
        ).all()

        for gym in expired_gyms:
            r_key = f"owner_expired:{gym.id}:{today.isoformat()}"
            if _already_sent(db, r_key):
                continue
            msg = bot_ai.get_defaulter_nudge_message(
                owner_name=gym.owner_name,
                business_name=gym.name,
            )
            res = whatsapp_cloud.send_whatsapp_message_sync(
                to_phone=gym.phone,
                message_text=msg,
                sender_name="Krishnabh (Platform Owner)",
                channel="channel_1",
                gym_id=gym.id,
                template_name=tpl_expired,
                template_params=[gym.owner_name, gym.name] if tpl_expired else None,
            )
            if res.get("success"):
                _record_sent_reminder(db, r_key, gym.id, "channel_1", gym.phone)

    except Exception as e:
        logger.error(f"Channel 1 automation error: {e}")
    finally:
        db.close()


def run_channel_2_owner_to_member_jobs():
    """
    CHANNEL 2 (Gym Owner to Member):
    1. Scans members whose plan expires in 3 days -> Sends alert on Gym's behalf.
    2. Scans leads who took trial in last 24h -> Sends follow-up with plans on Gym's behalf.
    """
    db: Session = database.SessionLocal()
    tpl_member_expiry = os.getenv("WHATSAPP_TEMPLATE_MEMBER_EXPIRY", "").strip() or None
    tpl_trial_followup = os.getenv("WHATSAPP_TEMPLATE_TRIAL_FOLLOWUP", "").strip() or None
    try:
        today = date.today()
        three_days = today + timedelta(days=3)

        # 1. Members Expiring in 3 Days
        expiring_members = db.query(models.Member).filter(
            models.Member.end_date.between(today, three_days),
            models.Member.is_active == True,
        ).all()

        for m in expiring_members:
            gym = m.gym
            if gym is not None and gym.autopilot_enabled is False:
                continue
            r_key = f"member_expiry:{m.id}:{today.isoformat()}"
            if _already_sent(db, r_key):
                continue
            days_left = max((m.end_date - today).days if m.end_date else 0, 1)
            business_name = gym.name if gym else "Our Club"
            msg = bot_ai.get_customer_expiry_reminder(
                customer_name=m.full_name,
                business_name=business_name,
                business_type=gym.business_type if gym else "gym",
                days_left=days_left,
            )
            res = whatsapp_cloud.send_whatsapp_message_sync(
                to_phone=m.phone,
                message_text=msg,
                sender_name=business_name,
                channel="channel_2",
                gym_id=m.gym_id,
                template_name=tpl_member_expiry,
                template_params=[m.full_name, business_name, str(days_left)] if tpl_member_expiry else None,
            )
            if res.get("success"):
                _record_sent_reminder(db, r_key, m.gym_id, "channel_2", m.phone)

        # 2. Post-Trial Follow-up for recent Leads (last 24h only to avoid daily spam)
        yesterday = datetime.now() - timedelta(days=1)
        trial_leads = db.query(models.Lead).filter(
            models.Lead.status.in_(["trial_done", "new"]),
            models.Lead.created_at >= yesterday,
        ).all()

        for l in trial_leads:
            gym = l.gym
            if gym is not None and gym.autopilot_enabled is False:
                continue
            r_key = f"lead_followup:{l.id}:{today.isoformat()}"
            if _already_sent(db, r_key):
                continue
            business_name = gym.name if gym else "Our Club"
            msg = bot_ai.get_trial_followup_message(
                customer_name=l.name,
                business_name=business_name,
                business_type=gym.business_type if gym else "gym",
            )
            res = whatsapp_cloud.send_whatsapp_message_sync(
                to_phone=l.phone,
                message_text=msg,
                sender_name=business_name,
                channel="channel_2",
                gym_id=l.gym_id,
                template_name=tpl_trial_followup,
                template_params=[l.name, business_name] if tpl_trial_followup else None,
            )
            if res.get("success"):
                _record_sent_reminder(db, r_key, l.gym_id, "channel_2", l.phone)

    except Exception as e:
        logger.error(f"Channel 2 automation error: {e}")
    finally:
        db.close()


def trigger_all_automations_now():
    """Manual or API-triggered immediate execution of both channels."""
    run_channel_1_superadmin_jobs()
    run_channel_2_owner_to_member_jobs()
    return {"status": "success", "message": "Channel 1 & Channel 2 automated dispatches executed successfully!"}


def start_scheduler():
    """Starts the background scheduler running daily at 09:00 AM and every hour."""
    enable_sched = os.environ.get("ENABLE_SCHEDULER", "true").lower() in ("true", "1", "yes")
    if not enable_sched:
        logger.info("Background scheduler disabled via ENABLE_SCHEDULER environment variable.")
        return

    if not scheduler.running:
        scheduler.add_job(run_channel_1_superadmin_jobs, 'cron', hour=9, minute=0, id='channel_1_daily')
        scheduler.add_job(run_channel_2_owner_to_member_jobs, 'cron', hour=9, minute=5, id='channel_2_daily')
        try:
            import whatsapp_worker
            whatsapp_worker.register_worker_job(scheduler)
        except Exception as e:
            logger.error(f"Failed registering inbound WhatsApp worker job: {e}")
        scheduler.start()
        logger.info("AutoBiz Background Scheduler Started Successfully!")


def stop_scheduler():
    """Stops the background scheduler cleanly."""
    if scheduler.running:
        try:
            import whatsapp_worker
            whatsapp_worker.request_shutdown()
        except Exception:
            pass
        scheduler.shutdown(wait=False)
        logger.info("AutoBiz Background Scheduler Stopped Cleanly!")
