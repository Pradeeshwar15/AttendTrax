# =============================================================================
# main.py  –  FastAPI application entry point
# =============================================================================
import os
import time
import logging
import threading
import urllib.request
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from collections import defaultdict
from fastapi.responses import JSONResponse

from config import get_settings
from database import init_db
from auth import get_trusted_client_ip
from routers import auth_router, faculty_router, student_router, admin_router, leave_router, executive_router

logger = logging.getLogger("attendtrax.main")
cfg = get_settings()

# Enforce strict production debug isolation: Swagger / OpenAPI only enabled when DEBUG=True and not production
is_prod = cfg.ENVIRONMENT.strip().lower() == "production"
expose_docs = bool(cfg.DEBUG and not is_prod)
docs_url = "/docs" if expose_docs else None
redoc_url = "/redoc" if expose_docs else None
openapi_url = "/openapi.json" if expose_docs else None

app = FastAPI(
    title="AttendTrax API",
    description="Student Attendance Management System – FastAPI backend",
    version="1.0.0",
    docs_url=docs_url,
    redoc_url=redoc_url,
    openapi_url=openapi_url,
)

def _render_keep_alive():
    """
    Background daemon that pings the Render service every 6 minutes (360s)
    to prevent free-tier cloud containers from entering idle hibernation.
    Sends public HTTPS requests through Render's external proxy so traffic is counted.
    """
    time.sleep(30)  # Initial grace period after startup
    while True:
        try:
            render_url = os.getenv("RENDER_EXTERNAL_URL") or "https://attendtrax-api.onrender.com"
            target_url = f"{render_url.rstrip('/')}/health"
            req = urllib.request.Request(
                target_url,
                headers={"User-Agent": "AttendTrax-KeepAlive/1.0"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                logger.info(f"[KeepAlive] Health ping successful ({target_url}): {resp.status}")
        except Exception as e:
            logger.debug(f"[KeepAlive] Ping exception: {e}")
        time.sleep(360)  # Ping every 6 minutes (Render idle threshold is 15 minutes)

@app.on_event("startup")
async def startup_event():
    # Validate critical secrets cleanly on startup
    cfg.get_secret_key()
    # Initialize SQLite/PostgreSQL schema if not already present
    await init_db()
    # Auto-hydrate database if fresh or missing core roles (e.g. on Render container spin-up)
    try:
        from hydrate_db import ensure_hydrated
        await ensure_hydrated()
    except Exception as e:
        print(f"[Hydration Hook Warning] {type(e).__name__}")
    # Start zero-sleep keep-alive daemon
    threading.Thread(target=_render_keep_alive, daemon=True, name="attendtrax-keepalive").start()

# ── GZip Compression Middleware (Ultra-fast payload delivery) ────────────────
app.add_middleware(GZipMiddleware, minimum_size=500)

# ── Global & Route-Specific API Rate Limiter Middleware ──────────────────────
class GlobalRateLimiterMiddleware(BaseHTTPMiddleware):
    """Bounded sliding-window IP rate limiter preventing DDoS, credential stuffing, and brute-force sweeps."""
    def __init__(self, app, max_requests: int = 300, window_seconds: int = 60, max_tracked_ips: int = 10000):
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_tracked_ips = max_tracked_ips
        self.ip_hits = defaultdict(list)
        self.route_hits = defaultdict(list)
        self.lock = threading.Lock()

    def _route_limit(self, path: str) -> tuple[str, int]:
        if path == "/auth/login":
            return ("login", 15)
        if path == "/auth/change-password":
            return ("pwd", 10)
        if path == "/leaves/gatepass/verify":
            return ("gatepass", 60)
        if path.startswith("/admin/import/") or path.startswith("/admin/executive/export"):
            return ("heavy", 25)
        return ("global", self.max_requests)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        # Never rate-limit preflight CORS checks, health, or keep-alive pings
        if request.method == "OPTIONS" or path in ("/health", "/", "/favicon.ico"):
            return await call_next(request)

        client_ip = get_trusted_client_ip(request)
        bucket_name, bucket_limit = self._route_limit(path)
        now = time.time()

        with self.lock:
            cutoff = now - self.window_seconds
            # Evict stale buckets periodically to keep memory bounded
            if len(self.ip_hits) >= self.max_tracked_ips:
                stale_ips = [ip for ip, ts in self.ip_hits.items() if not ts or ts[-1] <= cutoff]
                for ip in stale_ips:
                    self.ip_hits.pop(ip, None)
                if len(self.ip_hits) >= self.max_tracked_ips:
                    for ip in list(self.ip_hits.keys())[:len(self.ip_hits) // 4]:
                        self.ip_hits.pop(ip, None)
            if len(self.route_hits) >= self.max_tracked_ips:
                stale_rk = [rk for rk, ts in self.route_hits.items() if not ts or ts[-1] <= cutoff]
                for rk in stale_rk:
                    self.route_hits.pop(rk, None)

            recent_global = [t for t in self.ip_hits.get(client_ip, []) if t > cutoff]
            self.ip_hits[client_ip] = recent_global
            if len(recent_global) >= self.max_requests:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests. Rate limit exceeded."},
                    headers={"Retry-After": str(self.window_seconds)}
                )

            if bucket_name != "global":
                rk = f"{bucket_name}:{client_ip}"
                recent_route = [t for t in self.route_hits.get(rk, []) if t > cutoff]
                self.route_hits[rk] = recent_route
                if len(recent_route) >= bucket_limit:
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "Too many requests for this endpoint. Please slow down."},
                        headers={"Retry-After": str(self.window_seconds)}
                    )
                self.route_hits[rk].append(now)

            self.ip_hits[client_ip].append(now)

        return await call_next(request)

app.add_middleware(GlobalRateLimiterMiddleware, max_requests=300, window_seconds=60)

# ── Security Headers Middleware ───────────────────────────────────────────────
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # Prevent MIME-sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Prevent clickjacking / frame embedding
        response.headers["X-Frame-Options"] = "DENY"
        # Enable browser XSS filter
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # Control referrer information leak
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # Restrict dangerous browser features
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        # Prevent search engine indexing of API & administrative routes
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        # Enforce HTTPS with HSTS
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
        # Strict Content-Security-Policy (CSP)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://www.googletagmanager.com https://*.googletagmanager.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: https://www.googletagmanager.com https://*.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com blob:; "
            "connect-src 'self' https://*.supabase.co https://*.supabase.com https://attendtrax-api.onrender.com https://attendtrax.vercel.app https://attendtrax-frontend.vercel.app https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://www.googletagmanager.com https://*.googletagmanager.com; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self';"
        )
        return response

app.add_middleware(SecurityHeadersMiddleware)

# ── CORS (Explicit Exact Origins — No Wildcards or Open Subdomain Regex) ─────
origins = [
    o.strip() for o in cfg.ALLOWED_ORIGINS.split(",")
    if o.strip() and o.strip() != "*"
]
for trusted_origin in [
    "https://attendtrax-frontend.vercel.app",
    "https://attendtrax.vercel.app",
]:
    if trusted_origin not in origins:
        origins.append(trusted_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Cache-Control", "Pragma", "X-Requested-With"],
    expose_headers=["Retry-After", "Content-Disposition"],
    max_age=86400,
)

# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(auth_router.router)
app.include_router(faculty_router.router)
app.include_router(student_router.router)
app.include_router(admin_router.router)
app.include_router(executive_router.router)
app.include_router(leave_router.router)


@app.get("/")
async def root():
    return {"service": "AttendTrax API", "status": "running"}


@app.get("/health")
async def health():
    return {"status": "ok"}


# ── Global Production Exception Handler ───────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"[Unhandled Error] {request.method} {request.url.path}: {exc}", exc_info=True)
    if expose_docs:
        return JSONResponse(status_code=500, content={"detail": str(exc)})
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred. The incident has been recorded."}
    )
