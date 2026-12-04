# =============================================================================
# AttendTrax Enterprise – Database Connection & Session Lifecycle
# database.py  –  Async SQLAlchemy Engine & Session Factory (Supabase PostgreSQL)
# =============================================================================
import os
import ssl
import sys
from typing import AsyncGenerator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base

from config import get_settings

Base = declarative_base()

_engine = None
_session_factory = None


def _build_ssl_context(db_url: str = "") -> ssl.SSLContext:
    """Build TLS context for remote PostgreSQL; trust custom CA if provided or allow Supabase pooler chain."""
    ca_path = (os.getenv("DB_SSL_CA_PATH") or os.getenv("PGSSLROOTCERT") or "").strip()
    if ca_path and os.path.isfile(ca_path):
        return ssl.create_default_context(cafile=ca_path)

    ssl_verify = os.getenv("DB_SSL_VERIFY", "").strip().lower()
    is_supabase_host = (
        "pooler.supabase.com" in db_url
        or ".supabase.co" in db_url
        or ".supabase.com" in db_url
    )
    if ssl_verify in ("false", "0", "no") or (is_supabase_host and ssl_verify != "true"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def get_engine():
    global _engine
    if _engine is None:
        db_url = get_settings().get_database_url()
        connect_args = {
            "command_timeout": 15,
            "server_settings": {
                "application_name": "AttendTrax-FastAPI",
            }
        }
        # Enforce TLS/SSL for remote PostgreSQL / Supabase connections
        is_local_pg = any(h in db_url for h in ("@localhost", "@127.0.0.1", "@postgres:"))
        if "postgresql" in db_url and not is_local_pg:
            connect_args["ssl"] = _build_ssl_context(db_url)
        # PostgreSQL / Supabase pool settings
        if ":6543" in db_url or "pooler.supabase.com" in db_url:
            connect_args["statement_cache_size"] = 0
        _engine = create_async_engine(
            db_url,
            echo=False,
            pool_size=15,
            max_overflow=10,
            pool_recycle=600,
            pool_timeout=20,
            pool_pre_ping=True,
            connect_args=connect_args,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        engine = get_engine()
        _session_factory = async_sessionmaker(
            engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI Dependency for database session injection."""
    session_factory = get_session_factory()
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Create all database tables in Supabase if they do not exist."""
    engine = get_engine()
    import models  # noqa: F401
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Ensure student profile extensions & performance indexes exist
        try:
            await conn.execute(text("ALTER TABLE students ADD COLUMN IF NOT EXISTS gender VARCHAR(20);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_students_gender ON students (gender);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_students_residence_type ON students (residence_type);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_students_roll_no ON students (roll_no);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_students_placement_willingness ON students (placement_willingness);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_students_status ON students (status);"))
            await conn.execute(text("ALTER TABLE classes ADD COLUMN IF NOT EXISTS incharge_faculty_id INTEGER REFERENCES users(id);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_classes_incharge_faculty_id ON classes (incharge_faculty_id);"))
        except Exception:
            pass
