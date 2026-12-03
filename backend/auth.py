# =============================================================================
# auth.py  –  Password hashing + JWT token logic
# =============================================================================
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Union
import os
import threading
import time
import uuid

import bcrypt
import jwt
from jwt import PyJWTError
from sqlalchemy import select, delete

from config import get_settings

# Thread-safe in-memory JWT revocation store keyed by jti -> expiry epoch (bounded cache)
_REVOKED_JTIS: Dict[str, float] = {}
_REVOKED_LOCK = threading.Lock()
_MAX_REVOKED_CACHE = 10000


def _prune_revoked_locked(now_ts: float) -> None:
    expired = [jti for jti, exp in _REVOKED_JTIS.items() if exp <= now_ts]
    for jti in expired:
        _REVOKED_JTIS.pop(jti, None)
    if len(_REVOKED_JTIS) > _MAX_REVOKED_CACHE:
        # Evict earliest expiring tokens to keep memory bounded
        for jti, _ in sorted(_REVOKED_JTIS.items(), key=lambda x: x[1])[:len(_REVOKED_JTIS) - _MAX_REVOKED_CACHE]:
            _REVOKED_JTIS.pop(jti, None)


def hash_password(plain: str) -> str:
    pwd_bytes = plain.encode("utf-8")[:72]
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(pwd_bytes, salt).decode("utf-8")


def hash_passwords_bulk(passwords: list[str], rounds: int = 10) -> list[str]:
    """
    Multithreaded password hashing with a unique per-user random salt
    for high-speed secure bulk onboarding.
    """
    from concurrent.futures import ThreadPoolExecutor

    safe_rounds = max(10, int(rounds or 10))

    def _hash(p: str) -> str:
        salt = bcrypt.gensalt(rounds=safe_rounds)
        return bcrypt.hashpw(p.encode("utf-8")[:72], salt).decode("utf-8")

    max_w = min(32, max(4, (os.cpu_count() or 4) * 2))
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        return list(pool.map(_hash, passwords))


def verify_password(plain: str, hashed: str) -> bool:
    if not plain or not hashed:
        return False
    try:
        return bcrypt.checkpw(plain.encode("utf-8")[:72], hashed.encode("utf-8"))
    except Exception:
        return False


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    cfg = get_settings()
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=cfg.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "jti": str(uuid.uuid4())})
    return jwt.encode(to_encode, cfg.get_secret_key(), algorithm=cfg.ALGORITHM)


def decode_token(token: str) -> Optional[dict]:
    cfg = get_settings()
    try:
        return jwt.decode(
            token,
            cfg.get_secret_key(),
            algorithms=[cfg.ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
    except PyJWTError:
        return None


def revoke_token(token: str) -> bool:
    """Record a JWT's jti in memory as revoked until its expiration timestamp."""
    payload = decode_token(token)
    if not payload:
        return False
    jti = payload.get("jti")
    exp = float(payload.get("exp") or (time.time() + 86400))
    if not jti:
        return False
    now_ts = time.time()
    with _REVOKED_LOCK:
        _prune_revoked_locked(now_ts)
        _REVOKED_JTIS[str(jti)] = exp
    return True


async def revoke_token_persistent(token: str) -> bool:
    """Revoke a JWT both in memory and in the relational RevokedToken store."""
    payload = decode_token(token)
    if not payload:
        return False
    jti = payload.get("jti")
    if not jti:
        return False
    exp_ts = float(payload.get("exp") or (time.time() + 86400))
    now_ts = time.time()
    with _REVOKED_LOCK:
        _prune_revoked_locked(now_ts)
        _REVOKED_JTIS[str(jti)] = exp_ts

    try:
        from database import get_session_factory
        from models import RevokedToken
        exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc).replace(tzinfo=None)
        session_factory = get_session_factory()
        async with session_factory() as session:
            # Opportunistically clean expired tokens
            await session.execute(delete(RevokedToken).where(RevokedToken.expires_at < datetime.utcnow()))
            exists = (await session.execute(select(RevokedToken.id).where(RevokedToken.jti == str(jti)))).scalar_one_or_none()
            if not exists:
                session.add(RevokedToken(jti=str(jti), expires_at=exp_dt))
            await session.commit()
    except Exception:
        # In-memory cache already updated as fallback
        pass
    return True


def is_token_revoked(payload: dict) -> bool:
    """Return True if the decoded JWT has been invalidated via in-memory cache."""
    jti = payload.get("jti") if isinstance(payload, dict) else None
    if not jti:
        return False
    now_ts = time.time()
    with _REVOKED_LOCK:
        _prune_revoked_locked(now_ts)
        return str(jti) in _REVOKED_JTIS


async def is_token_revoked_db(session, payload: dict) -> bool:
    """Check both memory cache and persistent RevokedToken table for multi-worker logout safety."""
    if is_token_revoked(payload):
        return True
    jti = payload.get("jti") if isinstance(payload, dict) else None
    if not jti:
        return False
    try:
        from models import RevokedToken
        row = (await session.execute(select(RevokedToken).where(RevokedToken.jti == str(jti)))).scalar_one_or_none()
        if row:
            exp_ts = row.expires_at.replace(tzinfo=timezone.utc).timestamp() if row.expires_at else (time.time() + 3600)
            with _REVOKED_LOCK:
                _REVOKED_JTIS[str(jti)] = exp_ts
            return True
    except Exception:
        pass
    return False


def get_trusted_client_ip(request) -> str:
    """Resolve client IP behind Cloudflare / Render / Nginx reverse proxies without trusting spoofed leftmost XFF."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()[:64]
    x_real = request.headers.get("x-real-ip")
    if x_real:
        return x_real.strip()[:64]
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1][:64]
    return request.client.host if request and request.client else "127.0.0.1"


def sanitize_text(val: Optional[str], max_len: int = 500) -> str:
    """Strip null bytes and control chars (except newlines/tabs) and enforce max length."""
    if val is None:
        return ""
    cleaned = "".join(ch for ch in str(val) if ch >= " " or ch in ("\n", "\t")).replace("\x00", "")
    return cleaned.strip()[:max_len]


def csv_safe(val) -> Union[int, float, str]:
    """Neutralize CSV / Excel formula injection on string cells."""
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return val
    s = str(val).replace("\x00", "")
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s

