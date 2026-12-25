from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from datetime import datetime
import os

import models
import schemas
import auth
from database import get_db
from routers.shared import SITE_BASE_URL

router = APIRouter(tags=["Public Discovery"])


def _parse_time_str(val: Optional[str]):
    if not val:
        return None
    for fmt in ("%I:%M %p", "%H:%M", "%I %p"):
        try:
            return datetime.strptime(val.strip().upper(), fmt).time()
        except ValueError:
            continue
    return None


def _is_open_now(gym: models.Gym) -> str:
    start_t = _parse_time_str(gym.start_time)
    end_t = _parse_time_str(gym.end_time)
    if not start_t or not end_t:
        return "Open Now"
    now_t = datetime.now().time()
    if start_t <= end_t:
        return "Open Now" if start_t <= now_t <= end_t else "Closed"
    return "Open Now" if (now_t >= start_t or now_t <= end_t) else "Closed"


@router.get("/businesses/explore")
def explore_businesses(
    state: Optional[str] = None,
    district: Optional[str] = None,
    city: Optional[str] = None,
    business_type: Optional[str] = None,
    search: Optional[str] = None,
    request: Request = None,
    db: Session = Depends(get_db)
):
    auth_header = request.headers.get("Authorization", "") if request else ""
    if auth_header.startswith("Bearer "):
        try:
            tok = auth_header.split(" ", 1)[1]
            payload = auth.jwt.decode(tok, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
            if payload.get("role") != "customer" and payload.get("role") is not None:
                raise HTTPException(status_code=403, detail="Owner accounts cannot use customer Explore. Please log in as a customer.")
        except HTTPException:
            raise
        except Exception:
            pass

    query = db.query(models.Gym)
    if state and state.lower() != "all":
        query = query.filter(models.Gym.state.ilike(f"%{state}%"))
    if district and district.lower() != "all":
        query = query.filter(models.Gym.district.ilike(f"%{district}%"))
    if city and city.lower() != "all":
        query = query.filter(models.Gym.city.ilike(f"%{city}%"))
    if business_type and business_type.lower() != "all":
        query = query.filter(models.Gym.business_type == business_type.lower())
    if search:
        query = query.filter(
            (models.Gym.name.ilike(f"%{search}%")) |
            (models.Gym.city.ilike(f"%{search}%")) |
            (models.Gym.owner_name.ilike(f"%{search}%"))
        )

    gyms = query.all()
    gym_ids = [g.id for g in gyms]

    min_prices = {}
    ratings_map = {}
    if gym_ids:
        min_prices = dict(
            db.query(models.ServicePlan.gym_id, func.min(models.ServicePlan.price))
            .filter(models.ServicePlan.gym_id.in_(gym_ids), models.ServicePlan.is_active == True)
            .group_by(models.ServicePlan.gym_id)
            .all()
        )
        ratings_map = {
            gid: round(float(avg_r), 1)
            for gid, avg_r in db.query(models.Review.gym_id, func.avg(models.Review.rating))
            .filter(models.Review.gym_id.in_(gym_ids))
            .group_by(models.Review.gym_id)
            .all()
            if avg_r is not None
        }

    results = []

    defaults = {
        "gym": {"timings": "06:00 AM - 10:00 PM", "starting_price": "₹800/mo", "rating": 4.9, "badge": "Smart 3D Facility", "image": "https://images.unsplash.com/photo-1534438327276-14e5300c3a48?auto=format&fit=crop&w=600&q=80"},
        "clinic": {"timings": "09:00 AM - 08:00 PM", "starting_price": "₹500 / Visit", "rating": 4.9, "badge": "Verified Doctor", "image": "https://images.unsplash.com/photo-1629909613654-28e377c37b09?auto=format&fit=crop&w=600&q=80"},
        "salon": {"timings": "10:00 AM - 09:00 PM", "starting_price": "₹300 / Service", "rating": 4.8, "badge": "Top Rated Spa", "image": "https://images.unsplash.com/photo-1560066984-138dadb4c035?auto=format&fit=crop&w=600&q=80"},
        "coaching": {"timings": "08:00 AM - 07:00 PM", "starting_price": "₹1,200/mo", "rating": 4.9, "badge": "Expert Faculty", "image": "https://images.unsplash.com/photo-1524178232363-1fb2b075b655?auto=format&fit=crop&w=600&q=80"},
        "dental": {"timings": "09:30 AM - 08:30 PM", "starting_price": "₹400 / Checkup", "rating": 4.9, "badge": "Painless Care", "image": "https://images.unsplash.com/photo-1588776814546-1ffcf47267a5?auto=format&fit=crop&w=600&q=80"},
        "cafe": {"timings": "11:00 AM - 11:00 PM", "starting_price": "₹200 avg", "rating": 4.7, "badge": "Table Booking", "image": "https://images.unsplash.com/photo-1554118811-1e0d58224f24?auto=format&fit=crop&w=600&q=80"},
        "service": {"timings": "09:00 AM - 07:00 PM", "starting_price": "₹350 / Checkup", "rating": 4.8, "badge": "Express Service", "image": "https://images.unsplash.com/photo-1486006920555-c77dce18193b?auto=format&fit=crop&w=600&q=80"},
        "realestate": {"timings": "10:00 AM - 07:00 PM", "starting_price": "Free Site Visit", "rating": 4.9, "badge": "Verified Properties", "image": "https://images.unsplash.com/photo-1560518883-ce09059eeffa?auto=format&fit=crop&w=600&q=80"}
    }

    for g in gyms:
        btype = (g.business_type or "gym").lower()
        meta = defaults.get(btype, defaults["gym"])
        location_parts = [p for p in [g.city, g.district, g.state] if p]
        location_display = ", ".join(location_parts[:2]) if location_parts else "India"
        timings_display = f"{g.start_time} - {g.end_time}" if (g.start_time and g.end_time) else meta["timings"]
        min_p = min_prices.get(g.id)
        price_display = f"₹{int(min_p):,}" if min_p is not None else meta["starting_price"]
        rating_display = ratings_map.get(g.id, meta["rating"])

        results.append({
            "id": g.id,
            "name": g.name,
            "business_type": btype,
            "city": location_display,
            "timings": timings_display,
            "starting_price": price_display,
            "rating": rating_display,
            "badge": meta["badge"],
            "image": meta["image"],
            "availability": _is_open_now(g),
            "phone": g.phone,
        })

    return results


@router.get("/public/locations")
def get_public_locations(db: Session = Depends(get_db)):
    registered_cities = db.query(models.Gym.city).filter(models.Gym.city.isnot(None)).distinct().all()
    registered_districts = db.query(models.Gym.district).filter(models.Gym.district.isnot(None)).distinct().all()
    registered_states = db.query(models.Gym.state).filter(models.Gym.state.isnot(None)).distinct().all()

    cities = {r[0].strip() for r in registered_cities if r[0] and r[0].strip()}
    districts = {r[0].strip() for r in registered_districts if r[0] and r[0].strip()}
    states = {r[0].strip() for r in registered_states if r[0] and r[0].strip()}

    default_hubs = [
        "Guwahati", "Dibrugarh", "Silchar", "Jorhat", "Nagaon", "Tinsukia", "Tezpur", "Bongaigaon",
        "Delhi NCR", "Mumbai", "Bengaluru", "Kolkata", "Hyderabad", "Pune", "Jaipur", "Lucknow", "Patna", "Chandigarh", "Ahmedabad", "Chennai"
    ]
    all_locations = sorted(list(cities.union(districts).union(set(default_hubs))))

    return {
        "locations": all_locations,
        "states": sorted(list(states.union({"Assam", "Delhi", "Maharashtra", "Karnataka", "West Bengal", "Uttar Pradesh", "Bihar", "Rajasthan"}))),
        "total_registered": len(cities)
    }


@router.get("/locations/states-and-districts")
def get_states_and_districts(db: Session = Depends(get_db)):
    data = {
        "Assam": {
            "Kamrup Metropolitan": ["Guwahati", "Dispur", "Chandmari", "Panbazar", "Beltola", "Zoo Road", "Six Mile"],
            "Kamrup Rural": ["Rangia", "Hajo", "Palasbari"],
            "Dibrugarh": ["Dibrugarh", "Chabua", "Naharkatia"],
            "Jorhat": ["Jorhat", "Mariani", "Titabor"],
            "Silchar / Cachar": ["Silchar", "Lakhipur", "Sonai"],
            "Nagaon": ["Nagaon", "Kaliabor", "Dhing"],
            "Sonitpur": ["Tezpur", "Dhekiajuli", "Rangapara"],
            "Tinsukia": ["Tinsukia", "Digboi", "Doomdooma"],
            "Nalbari": ["Nalbari", "Tihu", "Belsor"],
            "Barpeta": ["Barpeta", "Howly", "Sarthebari"],
            "Bongaigaon": ["Bongaigaon", "Abhayapion"]
        },
        "Delhi NCR": {
            "Central Delhi": ["Connaught Place", "Karol Bagh", "Pahar Ganj"],
            "South Delhi": ["Hauz Khas", "Saket", "Greater Kailash", "Lajpat Nagar"],
            "North Delhi": ["Civil Lines", "Pitampura", "Rohini"],
            "Gurugram": ["Cyber City", "Golf Course Road", "Sector 29", "Sohna Road"],
            "Noida": ["Sector 18", "Sector 62", "Sector 137"]
        },
        "Maharashtra": {
            "Mumbai": ["Bandra", "Andheri", "Juhu", "Colaba", "Dadar", "Powai"],
            "Pune": ["Kothrud", "Koregaon Park", "Viman Nagar", "Hinjawadi", "Baner"],
            "Nagpur": ["Sitabuldi", "Dharampeth", "Ramdaspeth"]
        },
        "Karnataka": {
            "Bengaluru Urban": ["Indiranagar", "Koramangala", "HSR Layout", "Whitefield", "Jayanagar", "MG Road"],
            "Mysuru": ["Gokulam", "Jayalakshmipuram", "Kuvempunagar"]
        },
        "West Bengal": {
            "Kolkata": ["Park Street", "Salt Lake", "New Town", "Ballygunge", "Alipore"],
            "Howrah": ["Howrah AC Market", "Shibpur"],
            "Darjeeling": ["Darjeeling", "Siliguri"]
        },
        "Uttar Pradesh": {
            "Lucknow": ["Hazratganj", "Gomti Nagar", "Alambagh", "Indira Nagar"],
            "Kanpur": ["Civil Lines", "Swaroop Nagar", "Mall Road"],
            "Varanasi": ["Lanka", "Assi Ghat", "Cantonment"]
        },
        "Bihar": {
            "Patna": ["Boring Road", "Kankarbagh", "Bailey Road", "Fraser Road"]
        },
        "Rajasthan": {
            "Jaipur": ["Malviya Nagar", "Vaishali Nagar", "C-Scheme", "Mansarovar"]
        }
    }

    gyms = db.query(models.Gym).all()
    for g in gyms:
        st = (g.state or "Assam").strip()
        dist = (g.district or "Kamrup Metropolitan").strip()
        city = (g.city or g.village_or_town or "Guwahati").strip()
        if st and dist and city:
            if st not in data:
                data[st] = {}
            if dist not in data[st]:
                data[st][dist] = []
            if city not in data[st][dist]:
                data[st][dist].append(city)

    return data


@router.get("/public/businesses/{gym_id}")
def get_public_business_profile(gym_id: int, db: Session = Depends(get_db)):
    gym = db.query(models.Gym).filter(models.Gym.id == gym_id).first()
    if not gym:
        raise HTTPException(status_code=404, detail="Business not found")
    location_parts = [p for p in [gym.city, gym.district, gym.state] if p]
    return {
        "id": gym.id,
        "name": gym.name,
        "owner_name": gym.owner_name,
        "business_type": gym.business_type or "gym",
        "city": ", ".join(location_parts[:2]) if location_parts else "India",
        "phone": gym.phone,
        "upi_id": gym.upi_id or "",
        "address_line": gym.address_line or "",
    }
