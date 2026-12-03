# =============================================================================
# AttendTrax – FastAPI Backend
# config.py  –  Settings loaded from environment variables / .env file
# =============================================================================
import hashlib
import os
import re
import secrets
from pydantic_settings import BaseSettings
from functools import lru_cache

_LEAKED_SECRET_SHA256S = {
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",  # ""
    "1e67c9b6447eb818c3386f275d243b49710366c1a2887b690289f97e48f6e861",  # CHANGE_ME_IN_PRODUCTION
    "79fbcc7fb289bc7fb68366155b339150e00b26157dbef8c38bb067dc2e89d11e",  # legacy default 1
    "d6d6a64c26758096443043bc1097d7f9f26e95b71f668652651f3330aa901d63",  # legacy default 2
}
_EPHEMERAL_DEV_SECRET = secrets.token_hex(32)


class Settings(BaseSettings):
    # ── Environment & Security ────────────────────────────────────────────
    DEBUG: bool = False
    ENVIRONMENT: str = "production"

    # ── Institutional Master Admin Identifier (never hardcode hashes) ─────
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD_HASH: str = ""
    ADMIN_NAME: str = "System Administrator"

    # ── Database (PostgreSQL / Supabase) ──────────────────────────────────
    DATABASE_URL: str = ""
    REDIS_URL: str = ""

    # ── Auth ──────────────────────────────────────────────────────────────
    SECRET_KEY: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480   # 8 hours (one school day)

    # ── CORS ──────────────────────────────────────────────────────────────
    ALLOWED_ORIGINS: str = "https://attendtrax.vercel.app,https://attendtrax-frontend.vercel.app"

    def get_secret_key(self) -> str:
        """Return validated JWT signing key; reject leaked or missing secrets in production."""
        key = (self.SECRET_KEY or os.getenv("SECRET_KEY", "")).strip()
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest() if key else ""
        is_known_leaked = (
            key in ("", "CHANGE_ME_IN_PRODUCTION")
            or key_hash in _LEAKED_SECRET_SHA256S
        )
        if not key or is_known_leaked or len(key) < 32:
            if self.ENVIRONMENT.strip().lower() in ("test", "testing", "dev", "development", "local"):
                return _EPHEMERAL_DEV_SECRET
            raise RuntimeError(
                "SECRET_KEY is missing, too short (<32 chars), or matches a revoked/leaked key. "
                "Set a strong random SECRET_KEY environment variable."
            )
        return key

    def get_database_url(self) -> str:
        """Return standardized async connection string for PostgreSQL / Supabase."""
        url = self.DATABASE_URL.strip()
        if not url:
            raise RuntimeError("DATABASE_URL is not configured. Live Supabase PostgreSQL connection is required.")

        # Transparently convert IPv6-only direct Supabase host to IPv4 pooler for cloud platforms like Render.
        # Direct db.<ref>.supabase.co:5432 resolves strictly to IPv6, causing 'Errno 101 Network is unreachable' on IPv4 clouds.
        m = re.search(r"@db\.([a-z0-9]+)\.supabase\.co(?::\d+)?", url)
        if m:
            ref = m.group(1)
            if "://postgres:" in url:
                url = url.replace("://postgres:", f"://postgres.{ref}:", 1)
            url = re.sub(r"@db\.[a-z0-9]+\.supabase\.co(?::\d+)?", "@aws-1-ap-southeast-1.pooler.supabase.com:5432", url)

        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
