# =============================================================================
# routers/auth_router.py  –  Login endpoint with Rate Limiting
# =============================================================================
from datetime import datetime
import time
import threading
from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from auth import verify_password, create_access_token, hash_password, revoke_token_persistent, get_trusted_client_ip
from config import get_settings
from database import get_session_factory
from dependencies import get_current_user
from models import User, Student, ClassRoom, Department
from sqlalchemy import select, or_, func

router = APIRouter(prefix="/auth", tags=["Auth"])

_WEAK_PASSWORDS = {
    "12345678", "password", "password123", "password@123", "pass@123",
    "attendtrax@2026", "principal@2026", "vp@2026", "chairman@2026",
    "ceo@2026", "hod@2026", "faculty@2026", "student@2026", "qwerty123",
}


# ── Sliding-Window Login Rate Limiter ─────────────────────────────────────────
class LoginRateLimiter:
    """Thread-safe bounded in-memory rate limiter tracking failed logins per IP and username."""
    def __init__(self, max_attempts: int = 5, window_seconds: int = 180, max_tracked: int = 5000):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_tracked = max_tracked
        self._ip_attempts: Dict[str, List[float]] = {}
        self._user_attempts: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def _clean_old(self, timestamps: List[float], now: float) -> List[float]:
        return [t for t in timestamps if now - t < self.window_seconds]

    def _evict_if_full(self, store: Dict[str, List[float]], now: float) -> None:
        if len(store) >= self.max_tracked:
            stale = [k for k, v in store.items() if not self._clean_old(v, now)]
            for k in stale:
                store.pop(k, None)
            if len(store) >= self.max_tracked:
                # Drop oldest entries cleanly to prevent unbounded OOM
                for k in list(store.keys())[:len(store) // 4]:
                    store.pop(k, None)

    def check(self, ip: str, username: str) -> None:
        now = time.time()
        with self._lock:
            ip_records = self._clean_old(self._ip_attempts.get(ip, []), now)
            if ip_records:
                self._ip_attempts[ip] = ip_records
            else:
                self._ip_attempts.pop(ip, None)
            if len(ip_records) >= self.max_attempts:
                oldest = ip_records[0]
                retry_after = int(self.window_seconds - (now - oldest)) + 1
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many failed login attempts. Please try again in {retry_after} seconds.",
                    headers={"Retry-After": str(retry_after)},
                )

            user_key = username.strip().lower()
            if user_key:
                user_records = self._clean_old(self._user_attempts.get(user_key, []), now)
                if user_records:
                    self._user_attempts[user_key] = user_records
                else:
                    self._user_attempts.pop(user_key, None)
                if len(user_records) >= self.max_attempts:
                    oldest = user_records[0]
                    retry_after = int(self.window_seconds - (now - oldest)) + 1
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Too many failed login attempts for this account. Please try again in {retry_after} seconds.",
                        headers={"Retry-After": str(retry_after)},
                    )

    def record_failure(self, ip: str, username: str) -> None:
        now = time.time()
        user_key = username.strip().lower()
        with self._lock:
            self._evict_if_full(self._ip_attempts, now)
            self._ip_attempts.setdefault(ip, []).append(now)
            if user_key:
                self._evict_if_full(self._user_attempts, now)
                self._user_attempts.setdefault(user_key, []).append(now)

    def record_success(self, ip: str, username: str) -> None:
        user_key = username.strip().lower()
        with self._lock:
            self._ip_attempts.pop(ip, None)
            if user_key:
                self._user_attempts.pop(user_key, None)


login_rate_limiter = LoginRateLimiter(max_attempts=5, window_seconds=180)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=80)
    password: str = Field(..., min_length=1, max_length=128)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    name: str
    user_id: str
    username: str = ""
    class_id: str = ""


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, request: Request):
    client_ip = get_trusted_client_ip(request)
    uname = body.username.replace("\x00", "").strip()
    if not uname or not body.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username and password are required.",
        )

    # Rate limit check before verification
    login_rate_limiter.check(client_ip, uname)

    # ── Database Lookup: PostgreSQL / SQLAlchemy ─────────────────────────────
    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            stmt = (
                select(User, Student, ClassRoom.class_code, Department.code)
                .outerjoin(Student, Student.user_id == User.id)
                .outerjoin(ClassRoom, Student.class_id == ClassRoom.id)
                .outerjoin(Department, User.department_id == Department.id)
                .where(or_(User.username == uname, Student.reg_no == uname))
            )
            res = await session.execute(stmt)
            match_row = res.first()
            if match_row:
                u_obj, st_obj, cls_code, dept_code = match_row

                if str(u_obj.status or "").upper() != "ACTIVE":
                    login_rate_limiter.record_failure(client_ip, uname)
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Invalid username or password.",
                    )

                pwd_ok = verify_password(body.password, u_obj.password_hash)

                # Legacy uninitialized student accounts (empty password_hash ONLY)
                # Never allow fallback defaults if the student already has a password hash!
                if not pwd_ok and u_obj.role == "STUDENT" and not (u_obj.password_hash and u_obj.password_hash.strip()):
                    reg_val = (st_obj.reg_no if st_obj else u_obj.username).strip()
                    allowed_defaults = {
                        f"{reg_val}@2026".upper(),
                        f"{u_obj.username}@2026".upper(),
                    }
                    if body.password.strip().upper() in allowed_defaults:
                        pwd_ok = True
                        u_obj.password_hash = hash_password(body.password.strip())

                if pwd_ok:
                    login_rate_limiter.record_success(client_ip, uname)
                    try:
                        u_obj.last_login_at = datetime.utcnow()
                        await session.commit()
                    except Exception:
                        await session.rollback()

                    token = create_access_token({
                        "sub": u_obj.username,
                        "role": u_obj.role,
                        "user_id": u_obj.id,
                        "department_id": u_obj.department_id,
                        "department_code": dept_code or "",
                    })

                    return LoginResponse(
                        access_token=token,
                        role=u_obj.role,
                        name=u_obj.full_name,
                        user_id=str(u_obj.id),
                        username=u_obj.username,
                        class_id=cls_code or "",
                    )
                else:
                    login_rate_limiter.record_failure(client_ip, uname)
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Invalid username or password.",
                    )
    except HTTPException:
        raise
    except Exception as exc:
        print(f"[AUTH ERROR] {type(exc).__name__}")

    login_rate_limiter.record_failure(client_ip, uname)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid username or password.",
    )


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=72)


@router.post("/change-password")
async def change_password(
    body: ChangePasswordRequest,
    current_user: dict = Depends(get_current_user),
):
    new_pwd = body.new_password.replace("\x00", "").strip()
    if len(new_pwd) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be at least 8 characters long.",
        )
    if len(new_pwd.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must not exceed 72 bytes.",
        )
    if new_pwd.lower() in _WEAK_PASSWORDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please choose a stronger password; common defaults are not permitted.",
        )

    username = current_user.get("Username") or current_user.get("sub") or ""
    raw_uid = current_user.get("user_id") or current_user.get("UserID")
    uid_int = int(raw_uid) if (raw_uid is not None and str(raw_uid).isdigit()) else None

    cfg = get_settings()
    if username.strip().lower() == cfg.ADMIN_USERNAME.strip().lower():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Master Administrator credentials cannot be changed through this portal.",
        )

    session_factory = get_session_factory()
    async with session_factory() as session:
        conditions = [func.lower(User.username) == username.strip().lower()]
        if uid_int:
            conditions.append(User.id == uid_int)
        stmt = select(User).where(or_(*conditions))
        u_obj = (await session.execute(stmt)).scalars().first()
        if not u_obj:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User account not found.",
            )
        if not verify_password(body.current_password, u_obj.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Current password is incorrect.",
            )
        if body.current_password.strip() == new_pwd:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="New password must be different from your current password.",
            )
        u_obj.password_hash = hash_password(new_pwd)
        await session.commit()

    return {"message": "Password changed successfully!"}


_optional_bearer = HTTPBearer(auto_error=False)


@router.post("/logout")
async def logout(
    response: Response,
    credentials: HTTPAuthorizationCredentials = Depends(_optional_bearer),
):
    """Revoke the caller's active JWT persistently and mark response non-cacheable."""
    revoked = False
    if credentials and credentials.credentials:
        revoked = await revoke_token_persistent(credentials.credentials)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "signed_out", "revoked": revoked}


@router.get("/session")
async def verify_session(
    response: Response,
    current_user: dict = Depends(get_current_user),
):
    """Lightweight session verification endpoint used after bfcache / tab resume."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "authenticated": True,
        "role": current_user.get("role"),
        "username": current_user.get("Username"),
        "name": current_user.get("Name"),
    }

