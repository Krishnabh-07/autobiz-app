import os
import sys
import logging

_current_dir = os.path.dirname(os.path.abspath(__file__))
if _current_dir not in sys.path:
    sys.path.insert(0, _current_dir)

from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
import bcrypt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
import models
from database import get_db

logger = logging.getLogger("auth")

_ENV = os.environ.get("ENVIRONMENT", "development").lower()
_raw_secret = os.environ.get("SECRET_KEY", "").strip()
if _ENV == "production" and not _raw_secret:
    raise RuntimeError("SECRET_KEY environment variable must be set in production!")
if not _raw_secret:
    logger.warning("SECRET_KEY not set — using development-only key. Set SECRET_KEY in production!")
    _raw_secret = "dev_only_autobiz_local_secret_change_me"

SECRET_KEY = _raw_secret
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", str(60 * 24 * 7)))  # 7 Days default

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode('utf-8')[:72],
            hashed_password.encode('utf-8')
        )
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    # Use direct standard bcrypt salt hashing
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode('utf-8')[:72], salt)
    return hashed.decode('utf-8')


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        if email is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    
    gym = db.query(models.Gym).filter(models.Gym.email == email).first()
    if gym is None:
        raise credentials_exception
    return gym


def get_current_owner(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """
    Strict owner-only dependency.
    Rejects customer JWT tokens (role='customer') with 403 Forbidden.
    Only allows Gym/business owner tokens.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    forbidden_exception = HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access denied. This section is for Business Owners only. Customers please use the Customer Portal.",
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub: str = payload.get("sub")
        role: str = payload.get("role", "owner")
        if sub is None:
            raise credentials_exception
        # Block customer tokens from accessing owner APIs
        if role == "customer":
            raise forbidden_exception
    except JWTError:
        raise credentials_exception
    
    gym = db.query(models.Gym).filter(models.Gym.email == sub).first()
    if gym is None:
        raise credentials_exception
    return gym


def get_current_customer(token: str = Depends(oauth2_scheme)) -> str:
    """
    Strict customer-only dependency.
    Accepts customer JWT tokens (role='customer') and returns the verified phone number.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub: str = payload.get("sub")
        role: str = payload.get("role")
        if sub is None or role != "customer":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customer authentication required.",
            )
    except JWTError:
        raise credentials_exception
    return sub


def require_roles(allowed_roles: set[str]):
    """
    RBAC dependency factory for Owner + Staff endpoints.
    Returns (gym, role, actor_name).
    Owner tokens default to role='owner'.
    Staff tokens carry role in ('manager', 'receptionist', 'trainer') and gym_id.
    """
    def _dependency(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
        credentials_exception = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            sub: str = payload.get("sub")
            role: str = (payload.get("role") or "owner").lower()
            if not sub or role == "customer":
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Staff or owner access required.")
        except JWTError:
            raise credentials_exception

        if role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized for this action."
            )

        if sub.startswith("staff:"):
            try:
                staff_id = int(sub.split(":", 1)[1])
            except ValueError:
                raise credentials_exception
            staff = db.query(models.Staff).filter(
                models.Staff.id == staff_id,
                models.Staff.is_active == True
            ).first()
            if not staff:
                raise credentials_exception
            gym = db.query(models.Gym).filter(models.Gym.id == staff.gym_id).first()
            if not gym:
                raise credentials_exception
            return gym, (staff.role or role).lower(), staff.full_name

        gym = db.query(models.Gym).filter(models.Gym.email == sub).first()
        if not gym:
            raise credentials_exception
        return gym, "owner", gym.owner_name

    return _dependency