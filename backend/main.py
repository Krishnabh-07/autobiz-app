import os
import sys

# Ensure backend directory is in sys.path
_current_dir = os.path.dirname(os.path.abspath(__file__))
if _current_dir not in sys.path:
    sys.path.insert(0, _current_dir)

from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from decimal import Decimal
import models
import schemas
import auth
import admin
import whatsapp_routes
import bot_ai
from database import engine, get_db
from routers import (
    auth as auth_router,
    members as members_router,
    leads as leads_router,
    payments as payments_router,
    billing as billing_router,
    attendance as attendance_router,
    invoices as invoices_router,
    ai as ai_router,
    branches as branches_router,
    public as public_router,
    staff as staff_router,
    dashboard as dashboard_router,
)

models.Base.metadata.create_all(bind=engine)

# Dynamic site base URL — use env var on cloud, fallback to localhost for dev
SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "http://127.0.0.1:8000")

from contextlib import asynccontextmanager


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    import scheduler
    scheduler.start_scheduler()
    try:
        yield
    finally:
        scheduler.stop_scheduler()


app = FastAPI(title="AutoBiz AI — Universal Business Automation SaaS", version="2.0.0", lifespan=app_lifespan)

# CORS — on production set ALLOWED_ORIGINS env var; dev allows all (without credentials)
_allowed_origins = os.environ.get("ALLOWED_ORIGINS", "*").strip()
_is_wildcard_cors = (_allowed_origins == "*" or not _allowed_origins)
_origins = ["*"] if _is_wildcard_cors else [o.strip() for o in _allowed_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=not _is_wildcard_cors,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Global Error Handler ---
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    import traceback
    print(f"[GLOBAL ERROR] {request.method} {request.url}: {exc}\n{traceback.format_exc()}")
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred. Please try again."}
    )

# Register Super Admin router
app.include_router(admin.router)
# Register WhatsApp AI router
app.include_router(whatsapp_routes.router)

# --- Modular Routers ---
app.include_router(auth_router.router)
app.include_router(members_router.router)
app.include_router(leads_router.router)
app.include_router(payments_router.router)
app.include_router(billing_router.router)
app.include_router(attendance_router.router)
app.include_router(invoices_router.router)
app.include_router(ai_router.router)
app.include_router(branches_router.router)
app.include_router(public_router.router)
app.include_router(staff_router.router)
app.include_router(dashboard_router.router)

FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")


# --- Static / UI Routes ---
@app.get("/", tags=["UI"])
def serve_home():
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

@app.get("/dashboard.html", tags=["UI"])
def serve_dashboard():
    return FileResponse(os.path.join(FRONTEND_DIR, "dashboard.html"))

@app.get("/superadmin.html", tags=["UI"])
def serve_superadmin():
    return FileResponse(os.path.join(FRONTEND_DIR, "superadmin.html"))

@app.get("/explore.html", tags=["UI"])
def serve_explore():
    return FileResponse(os.path.join(FRONTEND_DIR, "explore.html"))

@app.get("/customer_portal.html", tags=["UI"])
def serve_customer_portal():
    return FileResponse(os.path.join(FRONTEND_DIR, "customer_portal.html"))

@app.get("/privacy.html", tags=["UI"])
def serve_privacy():
    return FileResponse(os.path.join(FRONTEND_DIR, "privacy.html"))

@app.get("/terms.html", tags=["UI"])
def serve_terms():
    return FileResponse(os.path.join(FRONTEND_DIR, "terms.html"))

@app.get("/support.html", tags=["UI"])
def serve_support():
    return FileResponse(os.path.join(FRONTEND_DIR, "support.html"))

@app.get("/business_storefront.html", tags=["UI"])
def serve_storefront_html():
    return FileResponse(os.path.join(FRONTEND_DIR, "business_storefront.html"))

@app.get("/b/{business_id}", tags=["UI"])
def serve_storefront_short(business_id: str):
    return FileResponse(os.path.join(FRONTEND_DIR, "business_storefront.html"))

@app.get("/business/{business_id}", tags=["UI"])
def serve_storefront_slug(business_id: str):
    return FileResponse(os.path.join(FRONTEND_DIR, "business_storefront.html"))

@app.get("/manifest.json", tags=["PWA"])
def serve_manifest():
    return FileResponse(os.path.join(FRONTEND_DIR, "manifest.json"), media_type="application/manifest+json")

@app.get("/sw.js", tags=["PWA"])
def serve_sw():
    return FileResponse(os.path.join(FRONTEND_DIR, "sw.js"), media_type="application/javascript")

@app.get("/robots.txt", tags=["SEO"])
def get_robots_txt():
    return FileResponse(os.path.join(FRONTEND_DIR, "robots.txt"), media_type="text/plain")

@app.get("/sitemap.xml", tags=["SEO"])
def get_sitemap_xml():
    return FileResponse(os.path.join(FRONTEND_DIR, "sitemap.xml"), media_type="application/xml")

app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
