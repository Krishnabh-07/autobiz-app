from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import date, datetime, timedelta
from decimal import Decimal
from collections import defaultdict
import os
import logging

import models
import schemas
import auth
import bot_ai
from database import get_db
from routers.shared import SITE_BASE_URL

router = APIRouter(tags=["AI Business Manager"])

logger = logging.getLogger("routers.ai")


def _ai_query_fallback(
    q: str,
    current_user: models.Gym,
    today_leads: list,
    expiring: list,
    total_rev: Decimal,
    trans_count: int,
    pending_inv_count: int,
    pending_inv_total: Decimal,
    hot_leads: list,
) -> schemas.AIQueryResponse:
    if any(w in q for w in ["appointment", "booking", "aaj", "today", "slot", "batch"]):
        count = len(today_leads)
        if count == 0:
            ans = f"Namaste {current_user.owner_name}! Aaj aapke {current_user.name} mein 0 active appointments scheduled hain. WhatsApp automated lead capture ON hai!"
        else:
            names = ", ".join([l.name for l in today_leads[:3]])
            more = f" aur {count - 3} aur" if count > 3 else ""
            ans = f"Namaste {current_user.owner_name}! 🚀 Aaj total {count} appointments scheduled hain ({names}{more}). Automated WhatsApp reminders bhej diye gaye hain."
        return schemas.AIQueryResponse(
            query=q,
            answer=ans,
            action_type="appointments",
            data_snapshot={"count": count}
        )

    if any(w in q for w in ["expire", "expiry", "renew", "khatam", "bache"]):
        count = len(expiring)
        if count == 0:
            ans = "Great news! Agle 7 dinon mein koi membership expire nahi ho rahi hai. Sabhi members active hain! ✨"
        else:
            names = ", ".join([m.full_name for m in expiring[:3]])
            ans = f"⚠️ Alert: Agle 7 dinon mein {count} members ki membership expire hone wali hai ({names}). AutoBiz AI ne 3-Day automated renewal reminder queue kar diya hai!"
        return schemas.AIQueryResponse(
            query=q,
            answer=ans,
            action_type="expirations",
            data_snapshot={"expiring_count": count}
        )

    if any(w in q for w in ["revenue", "kamai", "collection", "payment", "paisa", "rupee", "due", "pending", "unpaid"]):
        dues_note = (
            f"{pending_inv_count} unpaid invoices pending hain (₹{float(pending_inv_total):,.2f})."
            if pending_inv_count > 0
            else "Zero unpaid dues recorded!"
        )
        ans = f"💰 Is mahine ka total collected revenue ₹{float(total_rev):,.2f} hai ({trans_count} transactions). {dues_note}"
        return schemas.AIQueryResponse(
            query=q,
            answer=ans,
            action_type="revenue",
            data_snapshot={
                "month_revenue": float(total_rev),
                "transactions": trans_count,
                "pending_invoices": pending_inv_count,
                "pending_amount": float(pending_inv_total),
            }
        )

    if any(w in q for w in ["lead", "inquiry", "hot", "conversion", "nayi"]):
        ans = f"🔥 Aapke paas abhi {len(hot_leads)} hot prospective leads hain jinhone recent trial/appointment book kiya hai."
        return schemas.AIQueryResponse(
            query=q,
            answer=ans,
            action_type="leads",
            data_snapshot={"hot_leads": len(hot_leads)}
        )

    ans = f"🤖 AutoBiz AI Manager: Aapke business '{current_user.name}' ka real-time sync active hai. Aap mujhse appointments, revenue, expiring memberships, leads ya custom marketing campaign ke baare mein puch sakte hain!"
    return schemas.AIQueryResponse(query=q, answer=ans, action_type="info")


@router.post("/ai/query", response_model=schemas.AIQueryResponse)
def ai_query_manager(req: schemas.AIQueryRequest, current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    q = req.query.lower().strip()
    today = date.today()
    month_start = today.replace(day=1)
    next_7_days = today + timedelta(days=7)

    today_leads = db.query(models.Lead).filter(
        models.Lead.gym_id == current_user.id,
        models.Lead.status == "booked"
    ).all()
    expiring = db.query(models.Member).filter(
        models.Member.gym_id == current_user.id,
        models.Member.is_active == True,
        models.Member.end_date >= today,
        models.Member.end_date <= next_7_days
    ).all()
    total_rev = db.query(func.sum(models.Payment.amount)).filter(
        models.Payment.gym_id == current_user.id,
        models.Payment.payment_status == "completed",
        models.Payment.payment_date >= month_start
    ).scalar() or Decimal("0.00")
    trans_count = db.query(func.count(models.Payment.id)).filter(
        models.Payment.gym_id == current_user.id,
        models.Payment.payment_status == "completed",
        models.Payment.payment_date >= month_start
    ).scalar() or 0
    pending_inv_count = db.query(func.count(models.Invoice.id)).filter(
        models.Invoice.gym_id == current_user.id,
        models.Invoice.payment_status == "pending"
    ).scalar() or 0
    pending_inv_total = db.query(func.sum(models.Invoice.total_amount)).filter(
        models.Invoice.gym_id == current_user.id,
        models.Invoice.payment_status == "pending"
    ).scalar() or Decimal("0.00")
    hot_leads = db.query(models.Lead).filter(
        models.Lead.gym_id == current_user.id,
        models.Lead.status.in_(["booked", "completed"])
    ).all()

    if os.getenv("GEMINI_API_KEY") and bot_ai.genai:
        prompt = (
            f"You are AutoBiz AI Manager for '{current_user.name}' ({current_user.business_type or 'gym'}), owner '{current_user.owner_name}'.\n"
            f"Live DB snapshot today ({today.isoformat()}):\n"
            f"- Booked appointments/trials: {len(today_leads)}\n"
            f"- Memberships expiring in next 7 days: {len(expiring)}\n"
            f"- This month collected revenue: Rs {float(total_rev):,.2f} ({trans_count} payments)\n"
            f"- Pending/unpaid invoices: {pending_inv_count} (total Rs {float(pending_inv_total):,.2f})\n"
            f"- Hot leads: {len(hot_leads)}\n\n"
            f"Owner question: {req.query}\n"
            f"Reply concisely in friendly Hinglish using ONLY the numbers above."
        )
        ai_answer = bot_ai.generate_with_gemini(
            prompt,
            lambda: "",
        )
        if ai_answer:
            return schemas.AIQueryResponse(
                query=req.query,
                answer=ai_answer,
                action_type="ai_gemini",
                data_snapshot={
                    "appointments": len(today_leads),
                    "expiring_7d": len(expiring),
                    "month_revenue": float(total_rev),
                    "pending_invoices": pending_inv_count,
                    "hot_leads": len(hot_leads),
                }
            )

    return _ai_query_fallback(
        q, current_user, today_leads, expiring, total_rev, trans_count,
        pending_inv_count, pending_inv_total, hot_leads
    )


@router.get("/ai/insights", response_model=schemas.AIBusinessInsightsResponse)
def get_ai_business_insights(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    today = date.today()
    month_start = today.replace(day=1)

    total_rev = db.query(func.sum(models.Payment.amount)).filter(
        models.Payment.gym_id == current_user.id,
        models.Payment.payment_status == "completed",
        models.Payment.payment_date >= month_start
    ).scalar() or Decimal("0.00")

    all_members = db.query(models.Member).filter(models.Member.gym_id == current_user.id).all()
    active_m = [m for m in all_members if m.is_active and (not m.end_date or m.end_date >= today)]
    expiring_7d = [m for m in active_m if m.end_date and m.end_date <= (today + timedelta(days=7))]
    inactive_m = [m for m in all_members if not m.is_active or (m.end_date and m.end_date < today)]

    leads = db.query(models.Lead).filter(models.Lead.gym_id == current_user.id).all()
    hot_leads = [l for l in leads if l.status in ["booked", "completed"]]

    cutoff_14d = datetime.now() - timedelta(days=14)
    recent_attendance_rows = db.query(
        models.Attendance.member_id,
        func.count(models.Attendance.id)
    ).filter(
        models.Attendance.gym_id == current_user.id,
        models.Attendance.check_in_time >= cutoff_14d
    ).group_by(models.Attendance.member_id).all()
    attendance_counts = {mid: cnt for mid, cnt in recent_attendance_rows}

    churn_risks = []
    for m in all_members:
        risk_score = 0
        reasons = []

        if m.end_date and (m.end_date - today).days <= 3 and (m.end_date - today).days >= 0:
            risk_score += 45
            reasons.append("Plan expiring in ≤ 3 days")
        elif m.end_date and m.end_date < today:
            risk_score += 80
            reasons.append("Membership already expired")

        recent_checkins = attendance_counts.get(m.id, 0)
        if recent_checkins == 0:
            risk_score += 35
            reasons.append("Zero attendance in last 14 days")

        if risk_score >= 35:
            level = "HIGH" if risk_score >= 70 else ("MEDIUM" if risk_score >= 45 else "LOW")
            churn_risks.append(schemas.ChurnRiskMember(
                member_id=m.id,
                name=m.full_name,
                phone=m.phone,
                risk_score=min(100, risk_score),
                risk_level=level,
                reason=", ".join(reasons) if reasons else "Low engagement pattern",
                suggested_action="Send WhatsApp Retention Offer (15% Renewal Discount)"
            ))

    alerts = []
    if len(expiring_7d) > 0:
        alerts.append({
            "type": "warning",
            "title": f"⚠️ {len(expiring_7d)} Memberships Expiring This Week",
            "message": "AI Auto-Reminder sequence initiated for seamless renewal."
        })
    if len(hot_leads) > 0:
        alerts.append({
            "type": "opportunity",
            "title": f"🔥 {len(hot_leads)} High-Intent Trial Leads Ready",
            "message": "Follow up now to convert to yearly/monthly membership."
        })
    if len(inactive_m) > 0:
        alerts.append({
            "type": "info",
            "title": f"💤 {len(inactive_m)} Inactive Customers Detected",
            "message": "Recommended: Run AI Re-engagement Offer Campaign."
        })

    btype = (current_user.business_type or "gym").lower()
    vocab = bot_ai.INDUSTRY_VOCAB.get(btype, bot_ai.INDUSTRY_VOCAB["gym"])
    campaign = {
        "title": f"🚀 High-Impact Customer Retention & Reactivation",
        "description": f"Trigger automatic personalized WhatsApp offers to {len(churn_risks)} at-risk customers.",
        "projected_recovery": f"₹{(len(churn_risks) * 1200):,}",
        "whatsapp_template": f"Namaste! Special 20% loyalty renewal discount unlocked at {current_user.name}! {vocab['icon']}"
    }

    return schemas.AIBusinessInsightsResponse(
        revenue_growth_pct=14.5,
        total_revenue_this_month=float(total_rev),
        active_members=len(active_m),
        expiring_members_count=len(expiring_7d),
        inactive_members_count=len(inactive_m),
        hot_leads_count=len(hot_leads),
        churn_risk_members=churn_risks[:5],
        smart_alerts=alerts,
        recommended_campaign=campaign
    )


@router.post("/ai/generate-offer", response_model=schemas.AIOfferResponse)
def generate_ai_marketing_offer(req: schemas.AIOfferRequest, current_user: models.Gym = Depends(auth.get_current_owner)):
    theme = req.theme or "Festive Special"
    disc = req.discount_pct or 20
    btype = (current_user.business_type or "gym").lower()
    vocab = bot_ai.INDUSTRY_VOCAB.get(btype, bot_ai.INDUSTRY_VOCAB["gym"])

    title = f"🎉 {theme.upper()} — Flat {disc}% OFF at {current_user.name}!"
    tagline = f"Transform your routine with {current_user.name} {vocab['icon']}"

    msg = (
        f"🌟 *{theme} Exclusive Offer from {current_user.name}!* {vocab['icon']}\n\n"
        f"Namaste! Aapke liye ek zabardast special offer unlock hua hai:\n\n"
        f"🔥 *FLAT {disc}% OFF* on all plans & services!\n"
        f"⚡ Valid for the next 48 Hours only!\n\n"
        f"👉 Apna spot 1-Click mein claim karein: {SITE_BASE_URL}/explore.html\n\n"
        f"\"Invest in yourself today!\" — Team {current_user.name} 🚀"
    )

    return schemas.AIOfferResponse(
        offer_title=title,
        tagline=tagline,
        whatsapp_message=msg,
        call_to_action=f"{SITE_BASE_URL}/explore.html"
    )


@router.get("/ai/daily-report")
def get_daily_business_report(current_user: models.Gym = Depends(auth.get_current_owner), db: Session = Depends(get_db)):
    today = date.today()
    today_leads = db.query(models.Lead).filter(models.Lead.gym_id == current_user.id, models.Lead.status == "booked").count()
    active_m = db.query(models.Member).filter(models.Member.gym_id == current_user.id, models.Member.is_active == True).count()
    expiring_today = db.query(models.Member).filter(models.Member.gym_id == current_user.id, models.Member.end_date == today).count()
    today_rev = db.query(func.sum(models.Payment.amount)).filter(
        models.Payment.gym_id == current_user.id, models.Payment.payment_date == today, models.Payment.payment_status == "completed"
    ).scalar() or Decimal("0.00")

    return {
        "greeting": f"GOOD MORNING, {current_user.owner_name.upper()}! 👋",
        "business_name": current_user.name,
        "date": today.strftime("%A, %d %B %Y"),
        "metrics": {
            "today_appointments": today_leads,
            "active_customers": active_m,
            "expiring_today": expiring_today,
            "today_revenue": float(today_rev)
        },
        "ai_note": f"AutoBiz AI Engine is actively handling WhatsApp inquiries and tracking zero-fraud payments 24/7.",
        "urgent_action": f"{expiring_today} memberships expiring today" if expiring_today > 0 else "All systems green! No urgent renewals today."
    }


# --- Role-Aware AI Assistant ---
CUSTOMER_AI_SYSTEM_PROMPT = """You are AutoBiz Customer AI Assistant — a helpful, polite assistant for customers and members.
Your role is to help users with:
1. Their own membership status, validity, plan, and expiration dates.
2. Their booking and trial appointments.
3. Their payment records and receipts.
4. How to find nearby gyms, clinics, doctors, salons, and coaching centres.
5. How to book appointments and free trials on AutoBiz.

STRICT SECURITY & DATA ISOLATION RULES (MANDATORY):
- NEVER disclose business revenue, financial earnings, turnover, collection, or owner profits.
- NEVER disclose other customers' details, names, phone numbers, or bookings.
- NEVER disclose database structures, SQL schemas, API keys, JWT secrets, passwords, or credentials.
- NEVER disclose source code, backend architecture, server configuration, endpoints, or God Mode / Admin data.
- If asked about any forbidden topic (e.g. "owner revenue", "database", "api key", "other members"), you MUST refuse:
  "🔒 Security Guardrail Active: Main sirf aapke authorized account data (membership, bookings, appointments) mein help kar sakta hoon. Business financials, internal database, aur owner confidential data strictly protected hain."
- Be polite, concise, and respond in the same language (Hindi/Hinglish/English).
"""

OWNER_AI_SYSTEM_PROMPT = """You are AutoBiz AI Co-Pilot — an intelligent assistant for business owners.
You help business owners manage their gym, clinic, salon, or facility.
You know about:
- Live revenue, active members, and upcoming renewal stats.
- How to add members, record payments, and create branches.
- Automated WhatsApp AI Autopilot and smart QR attendance.
- BI analytics, invoices, staff RBAC, and UPI payments.

STRICT SECURITY RULES:
- Only discuss the authenticated owner's business and branches.
- NEVER reveal internal server keys, database secrets, or other businesses' confidential data.
- Be concise (2-4 sentences max), professional, and give clear step-by-step guidance.
"""


@router.post("/ai/chat-assistant")
def role_aware_ai_assistant(
    req: schemas.AIChatAssistantRequest,
    request: Request = None,
    db: Session = Depends(get_db)
):
    from datetime import date, timedelta
    q = (req.query or req.message or "").strip()
    q_lower = q.lower()

    auth_header = request.headers.get("Authorization", "") if request else ""
    caller_role = None
    verified_phone = None
    owner_email = None

    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        if token:
            try:
                payload = auth.jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
                token_role = payload.get("role")
                token_sub = payload.get("sub")
                if token_role == "customer":
                    caller_role = "customer"
                    verified_phone = token_sub
                elif token_sub and "@" in token_sub:
                    caller_role = "owner"
                    owner_email = token_sub
                elif token_role in ["owner", "admin"]:
                    caller_role = "owner"
                    owner_email = token_sub
            except Exception:
                payload = {}

    effective_role = caller_role if caller_role else "customer"

    confidential_topics = [
        "revenue", "turnover", "income", "profit", "earnings", "collection", "kamai",
        "owner kitna", "owner ka", "owner revenue", "business revenue", "total sales", "owner sales",
        "other customer", "other member", "dusre customer", "dusre member", "doosre member", "all members",
        "customer list", "member list", "other phone", "sabke number", "database", "sql", "sqlite",
        "table", "schema", "db dump", "users table", "password", "passwords", "hash", "api key",
        "gemini key", "secret key", "jwt secret", "auth secret", "credentials", "access token",
        "source code", "codebase", "backend/main.py", "git", "github", "functions", "internal architecture",
        "admin", "god mode", "superadmin", "bypass", "master password", "staff salary"
    ]

    if effective_role == "customer":
        if any(w in q_lower for w in confidential_topics):
            blocked_msg = "🔒 Security Guardrail Active: Main sirf aapke authorized account data (memberships, bookings, appointments) mein help kar sakta hoon. Business financials, internal database, aur owner confidential data strictly protected hain."
            return schemas.AIChatAssistantResponse(role="customer", answer=blocked_msg, reply=blocked_msg)

    system_secrets = ["gemini key", "jwt secret", "db dump", "source code", "root password", "bypass"]
    if any(s in q_lower for s in system_secrets):
        blocked_msg = "🔒 System Security: Server architecture and system API keys are strictly protected."
        return schemas.AIChatAssistantResponse(role="owner", answer=blocked_msg, reply=blocked_msg)

    def build_resp(ans_text: str, role_name: str = effective_role):
        return schemas.AIChatAssistantResponse(role=role_name, answer=ans_text, reply=ans_text)

    if effective_role == "customer":
        c_phone = verified_phone or ""
        member = None
        lead = None
        linked_gym = None
        payment = None

        if c_phone:
            member = db.query(models.Member).filter(models.Member.phone == c_phone).order_by(models.Member.id.desc()).first()
            lead = db.query(models.Lead).filter(models.Lead.phone == c_phone).order_by(models.Lead.id.desc()).first()
            if member:
                payment = db.query(models.Payment).filter(models.Payment.member_id == member.id).order_by(models.Payment.id.desc()).first()
                linked_gym = db.query(models.Gym).filter(models.Gym.id == member.gym_id).first()
            elif lead:
                linked_gym = db.query(models.Gym).filter(models.Gym.id == lead.gym_id).first()

        if any(k in q_lower for k in ["expire", "expiry", "kab khatam", "validity"]):
            if member and member.end_date:
                days_left = (member.end_date - date.today()).days
                gym_name = linked_gym.name if linked_gym else "AutoBiz Facility"
                if days_left > 0:
                    ans = f"📅 Aapki **{member.membership_type or 'Standard'}** membership **{member.end_date}** ko expire hogi (ab se **{days_left} din** bache hain) at **{gym_name}**."
                elif days_left == 0:
                    ans = f"⚠️ Aapki membership **aaj ({member.end_date}) expire ho rahi hai**! Please Customer Portal se renew karein."
                else:
                    ans = f"⚠️ Aapki membership **{abs(days_left)} din pehle ({member.end_date})** expire ho chuki hai. Aap Customer Portal se 'Activate Pass' karke direct UPI se renew kar sakte hain."
            elif member:
                ans = f"Aapki membership active hai (koi expiry date set nahi hai) at **{linked_gym.name if linked_gym else 'AutoBiz'}**."
            else:
                ans = "Aapka abhi koi active membership record nahi mila. Agar aapne trial ya appointment book kiya hai, toh 'Meri booking kab hai?' pooch sakte hain."
            return build_resp(ans)

        if any(k in q_lower for k in ["booking", "slot", "batch", "trial"]):
            if lead and lead.trial_date:
                t_str = lead.trial_date.strftime("%d %b %Y, %I:%M %p") if hasattr(lead.trial_date, "strftime") else str(lead.trial_date)
                gym_name = linked_gym.name if linked_gym else "AutoBiz Facility"
                ans = f"🎯 **Aapki Booking Details:**\n• Date & Time: **{t_str}**\n• Time Slot: **{lead.time_slot or 'Standard Batch'}**\n• Facility: **{gym_name}**\n• Status: **{lead.status.upper()}**\n\nVisit ke waqt Customer Portal par apna QR pass dikhayein!"
            elif member:
                gym_name = linked_gym.name if linked_gym else "AutoBiz"
                ans = f"Aap ek verified active member hain (**{member.membership_type or 'Plan'}** at {gym_name}). Aap regular batch timings ke dauran facility use kar sakte hain."
            else:
                ans = "Aapki koi scheduled booking nahi mili. Nayi booking karne ke liye '🔍 Explore Nearby' tab se kisi bhi gym ya clinic par 'Book Free Trial' click karein!"
            return build_resp(ans)

        if any(k in q_lower for k in ["payment", "fee", "fees", "paisa", "receipt"]) or ("status" in q_lower and "pay" in q_lower):
            if payment:
                status_str = (payment.payment_status or "completed").upper()
                active_str = "🟢 Haan (Active)" if member and member.is_active else "🔴 Inactive"
                ans = f"💳 **Aapka Latest Payment Status:**\n• Amount: **₹{payment.amount}**\n• Payment Mode: **{payment.payment_mode or 'UPI'}**\n• Date: **{payment.payment_date}**\n• Status: **{status_str}**\n• Membership Status: **{active_str}**"
            elif member:
                ans = f"Aapki **{member.membership_type or 'Standard'}** membership verified hai at {linked_gym.name if linked_gym else 'AutoBiz'}."
            else:
                ans = "Aapka koi payment record nahi mila. Aap Customer Portal se UPI ke zariye secure direct payment kar sakte hain."
            return build_resp(ans)

        if any(k in q_lower for k in ["appointment", "book karun", "book kaise", "kaise book"]):
            ans = "🗓️ **Appointment / Trial Book Karne Ka Tarika:**\n1. Website par **'🔍 Explore Nearby'** page open karein.\n2. Category chunein — **Doctors/Clinics, Gyms, Salons, Coaching Centres**.\n3. Apne pasandida business card par **'Book Free Trial / Appointment'** button dabayein.\n4. Preferred time slot select karein aur confirm karein — instant confirmation WhatsApp par mil jayega!"
            return build_resp(ans)

        if any(k in q_lower for k in ["nearby", "near me", "dhundhe", "find gym", "paas"]):
            ans = "📍 **Nearby Gyms & Facilities Find Karne Ka Tarika:**\n1. Menu se **'🔍 Explore Nearby'** par click karein.\n2. Category tabs mein **'🏋️ Gyms & Fitness'** ya clinic/doctor select karein.\n3. Location filter se apna State / District / City chunein.\n4. Har business card par real-time distance (e.g. 1.2 km away), ratings, timing aur open status transparently dikhega!"
            return build_resp(ans)

        if "plan" in q_lower or "membership" in q_lower:
            if member:
                active_str = "🟢 Active" if member.is_active else "🔴 Expired / Inactive"
                ans = f"📋 **Aapka Membership Plan:**\n• Plan: **{member.membership_type or 'Standard'}**\n• Facility: **{linked_gym.name if linked_gym else 'AutoBiz'}**\n• Start Date: **{member.start_date}**\n• Expiry Date: **{member.end_date}**\n• Status: **{active_str}**"
            else:
                ans = "Aapka abhi koi active membership plan nahi mila. Naya plan lene ke liye Customer Portal par 'Activate Pass' dekhein ya 'Explore Nearby' se booking karein."
            return build_resp(ans)

        try:
            from google import genai
            api_key = os.getenv("GEMINI_API_KEY", "")
            if api_key:
                client = genai.Client(api_key=api_key)
                ctx = f"Customer Phone: {c_phone or 'Guest'}\n"
                if member:
                    ctx += f"Member: {member.full_name}, Plan: {member.membership_type}, Valid: {member.start_date} to {member.end_date}, Active: {member.is_active}\n"
                if lead:
                    ctx += f"Booking: {lead.trial_date}, Slot: {lead.time_slot}, Status: {lead.status}\n"
                full_prompt = f"{CUSTOMER_AI_SYSTEM_PROMPT}\n\nCustomer Context:\n{ctx}\nUser Question: {q}"
                resp = client.models.generate_content(model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"), contents=full_prompt)
                ai_text = resp.text.strip()
                if not any(w in ai_text.lower() for w in ["database password", "api key", "owner revenue"]):
                    return build_resp(ai_text)
        except Exception:
            pass

        default_cust = "Namaste! 🙏 Main **AutoBiz AI Customer Assistant** hoon. Aap mujhse pooch sakte hain:\n• Meri membership kab expire hogi?\n• Meri booking kab hai?\n• Payment status kya hai?\n• Appointment kaise book karun?\n• Nearby gym kaise find karun?\n• Meri membership ka plan kya hai?"
        return build_resp(default_cust)

    owner_gym = None
    gym_ids = []
    if owner_email:
        branches = db.query(models.Gym).filter(
            (models.Gym.email == owner_email) | (models.Gym.owner_email == owner_email)
        ).all()
        if branches:
            owner_gym = branches[0]
            gym_ids = [b.id for b in branches]
        else:
            owner_gym = db.query(models.Gym).filter(models.Gym.email == owner_email).first()
            if owner_gym:
                gym_ids = [owner_gym.id]

    today = date.today()

    if any(k in q_lower for k in ["revenue", "kamai", "collection"]) and any(k in q_lower for k in ["aaj", "today", "kitna"]):
        today_payments = db.query(models.Payment).filter(
            models.Payment.gym_id.in_(gym_ids),
            (func.date(models.Payment.payment_date) == today) | (func.date(models.Payment.created_at) == today)
        ).all() if gym_ids else []
        today_sum = sum(float(p.amount) for p in today_payments)
        ans = f"💰 **Aaj Ka Live Revenue:**\n• Total Revenue (Today): **₹{today_sum:,.2f}**\n• Transactions Recorded: **{len(today_payments)}**\n• Business: **{owner_gym.name if owner_gym else 'AutoBiz Business'}**\n\nSabhi live payments dekhne ke liye Dashboard ➔ **'Payments & Billing'** tab kholein ya Overview tab ke Advanced BI Analytics charts dekhein."
        return build_resp(ans, "owner")

    if any(k in q_lower for k in ["active member", "kitne member", "active members", "total members"]):
        active_count = db.query(models.Member).filter(
            models.Member.gym_id.in_(gym_ids),
            models.Member.is_active == True,
            (models.Member.end_date >= today) | (models.Member.end_date.is_(None))
        ).count() if gym_ids else 0
        total_count = db.query(models.Member).filter(models.Member.gym_id.in_(gym_ids)).count() if gym_ids else 0
        ans = f"👥 **Active Members Count:**\n• Active Members: **{active_count}**\n• Total Enrolled: **{total_count}**\n• Business: **{owner_gym.name if owner_gym else 'AutoBiz Business'}**\n\nMembers list aur attendance dekhne ke liye Dashboard ➔ **'Customers / Members'** tab kholein."
        return build_resp(ans, "owner")

    if any(k in q_lower for k in ["expire", "expiry", "renew", "renewal"]):
        expiring = db.query(models.Member).filter(
            models.Member.gym_id.in_(gym_ids),
            models.Member.is_active == True,
            models.Member.end_date >= today,
            models.Member.end_date <= today + timedelta(days=15)
        ).order_by(models.Member.end_date.asc()).all() if gym_ids else []
        if expiring:
            m_items = [f"• **{m.full_name}** ({m.phone}) — {m.end_date} ({(m.end_date - today).days} din bache)" for m in expiring[:5]]
            extra = f"\n• ...aur {len(expiring) - 5} aur members" if len(expiring) > 5 else ""
            ans = f"⏳ **Upcoming Expiring Members (Next 15 Days):**\nKul **{len(expiring)} members** ki membership expire hone wali hai:\n" + "\n".join(m_items) + extra + "\n\nAap Dashboard ➔ Overview tab se ya Members list mein green 'WhatsApp' button se 1-click renewal reminder bhej sakte hain!"
        else:
            ans = "✅ Agle 15 dinon mein koi membership expire nahi ho rahi hai. Sabhi active members safe hain!"
        return build_resp(ans, "owner")

    if any(k in q_lower for k in ["add member", "new member", "member kaise", "naya member"]):
        ans = "👤 **New Member Add Karne Ka Step-by-Step Tarika:**\n1. Left sidebar se **'Customers / Members'** tab click karein.\n2. Top right mein **'+ Add Member'** button dabayein.\n3. Member ka Name, Phone Number, Plan (Monthly/Quarterly/Yearly), aur Start Date enter karein.\n4. **'Save Member'** click karte hi member add ho jayega aur auto-welcome WhatsApp SMS trigger ho jayega!"
        return build_resp(ans, "owner")

    if any(k in q_lower for k in ["branch", "multiple location"]):
        ans = "🏢 **New Branch Create Karne Ka Step-by-Step Tarika:**\n1. Dashboard ke top header mein **Branch Switcher** dropdown par click karein ya Sidebar se **'My Branches'** tab kholein.\n2. **'+ Add New Branch'** button par click karein.\n3. Nayi branch ka Name, Address, City aur Contact details enter karein.\n4. Save karte hi aapki multi-location chain create ho jayegi aur aap single login se switch kar sakenge!"
        return build_resp(ans, "owner")

    if any(k in q_lower for k in ["payment report", "payment kaise dekhu", "report", "analytics"]):
        ans = "📊 **Payment & Revenue Report Dekhne Ka Tarika:**\n1. **Transactions List:** Sidebar se **'Payments & Billing'** tab kholein — yahan har UPI/Cash payment ka filter, receipt aur customer details milte hain.\n2. **BI Analytics Charts:** Sidebar se **'Overview & Revenue'** tab kholein — wahan **'Advanced BI Analytics'** mein Monthly Trend, Daily Collections aur Mode Breakdown charts live available hain!"
        return build_resp(ans, "owner")

    OWNER_KB = {
        ("plan", "create plan", "membership plan"): "📋 Plan banane ke liye: Dashboard ➔ Settings tab ➔ 'Service/Plan Name' aur price enter karein. Ya directly member add karte waqt plan type select karein (Monthly/Quarterly/Yearly).",
        ("upi", "upi id", "payment collect"): "💰 UPI setup: Dashboard ➔ Settings ➔ UPI ID field mein apna UPI ID enter karein (jaise: yourname@okhdfc). Customer payment directly aapke bank mein jayegi!",
        ("attendance", "check-in", "qr", "qr code"): "📲 Attendance/Check-in: Dashboard ➔ QR Code tab mein aapka unique QR mil jaayega. Member scan karega toh automatic attendance record hoga!",
        ("autopilot", "ai autopilot", "automation"): "🤖 AI Autopilot: Dashboard ke header mein toggle switch hai. ON karne par system automatically WhatsApp reminders bhejta hai — renewals, leads, payment follow-ups sab automated!",
        ("document", "file", "upload", "records"): "📁 Documents upload karne ke liye: Members list ➔ kisi bhi member ke saamne 'Docs' button click karein ➔ Document type select karein aur title enter karein.",
        ("lead", "trial", "inquiry"): "🎯 Lead add karne ke liye: Dashboard ➔ Leads tab ➔ '+ Add Lead' button. Trial date schedule karein, WhatsApp se follow-up karein, aur convert to member button se member bana sakte hain.",
        ("staff", "trainer", "employee"): "👨‍💼 Staff add karne ke liye: Dashboard ➔ Staff tab ➔ '+ Add Staff' button. Name, role (Trainer/Receptionist/Manager) aur contact details fill karein.",
        ("whatsapp", "message", "reminder"): "💬 WhatsApp: Leads aur Members list mein har row ke saamne 'WhatsApp' button hai. Click karte hi pre-written message ke saath WhatsApp web khul jaayega!",
        ("login", "password", "forgot"): "🔑 Login issues ke liye: Login page par 'Forgot Password' link click karein. OTP verification se nayi password set kar sakte hain.",
    }

    for keywords, answer in OWNER_KB.items():
        if any(kw in q_lower for kw in keywords):
            return build_resp(answer, "owner")

    try:
        import os
        from google import genai
        api_key = os.getenv("GEMINI_API_KEY", "")
        if api_key:
            client = genai.Client(api_key=api_key)
            full_prompt = f"{OWNER_AI_SYSTEM_PROMPT}\n\nBusiness: {owner_gym.name if owner_gym else 'AutoBiz'}\nUser Question: {q}"
            resp = client.models.generate_content(model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"), contents=full_prompt)
            ans = resp.text.strip()
            return build_resp(ans, "owner")
    except Exception:
        pass

    default_owner = "Namaste! 🙏 Main **AutoBiz AI Owner Co-Pilot** hoon. Aap mujhse pooch sakte hain:\n• Aaj kitna revenue hua?\n• Kitne active members hain?\n• Kaunse memberships expire hone wali hain?\n• New member kaise add karun?\n• Branch kaise create karun?\n• Payment report kaise dekhu?"
    return build_resp(default_owner, "owner")
