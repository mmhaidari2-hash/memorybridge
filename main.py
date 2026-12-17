from pathlib import Path
from contextlib import asynccontextmanager
import logging
import threading

from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.concurrency import ConcurrencyLimitMiddleware
from app.database import POOL_TIMEOUT_SECONDS, get_db
from app.http_security import SecurityHeadersMiddleware
from app.metrics import metrics
from app.observability import RequestLoggingMiddleware
from app.request_limits import RequestSizeLimitMiddleware
from app.service_auth import verify_admin_api_key
from app.validation_errors import register_validation_error_handler
from routers import admin, auth, billing, founder, key_recovery, mcp, memory

# Configure logging at import. Without this, app INFO lines are
# suppressed until scripts.ensure_schema happens to call basicConfig
# from the repair thread — which silently swallowed the webhook
# sweeper's startup line on every boot (found 9 Dec 2026 by checking
# the live deploy logs). Root stays WARNING so third-party library
# INFO (httpx, sqlalchemy, ...) stays off; only the app's own
# "memorybridge" tree logs at INFO. ensure_schema's later basicConfig
# becomes a no-op (root handlers already exist), so lines stay single.
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
logging.getLogger("memorybridge").setLevel(logging.INFO)

logger = logging.getLogger("memorybridge.boot")

# Fail closed on boot if required security configuration is missing.
get_settings()

WEB_DIST = Path(__file__).resolve().parent / "web" / "dist"

# M5 polish (hard-test round 2, F-R2-5): public page URLs listed in
# /sitemap.xml — the SPA pages plus the API docs. Kept in one place so
# the sitemap and its test cannot drift apart.
# PR-G (frontend + SEO hardening): only real content pages are listed.
# /quickstart and /dashboard render the landing page scrolled to a
# section (duplicate content of /), and /signin + /login render the
# landing page with the sign-in sheet open — empty shells for a
# crawler, so they stay served by the SPA fallback below but leave
# the sitemap. /docs stays: it is the real API reference.
SITEMAP_PAGE_PATHS = (
    "/",
    "/terms",
    "/privacy",
    "/security",
    "/status",
    "/verify",
    "/docs",
)


def _background_schema_repair() -> None:
    try:
        from scripts.ensure_schema import repair

        repair()
        logger.info("background_schema_repair_ok")
    except Exception:
        logger.exception("background_schema_repair_failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Heal drifted DBs after the server is already accepting /health.
    threading.Thread(target=_background_schema_repair, name="schema-repair", daemon=True).start()
    # Recover Stripe webhook inbox rows stranded by restarts or failed
    # background processing. The sweeper loop is exception-safe (it logs
    # and retries), so starting it unconditionally is safe even while
    # the database is briefly unavailable.
    from app.stripe_billing import start_inbox_sweeper, stop_inbox_sweeper

    start_inbox_sweeper()
    # Recover Stripe webhook inbox rows stranded by restarts or failed
    # background processing. The sweeper loop is exception-safe (it logs
    # and retries), so starting it unconditionally is safe even while
    # the database is briefly unavailable.
    from app.stripe_billing import start_inbox_sweeper, stop_inbox_sweeper

    start_inbox_sweeper()
    yield
    # Stop claiming new inbox rows before draining the audit queue; a
    # sweep already in flight finishes its current row first.
    stop_inbox_sweeper()
    # Stop claiming new inbox rows before draining the audit queue; a
    # sweep already in flight finishes its current row first.
    stop_inbox_sweeper()
    # --- FIX PR-2 (audit piece, Q2b) ---
    # Graceful shutdown drain: SIGTERM with a non-empty audit queue used
    # to kill the daemon worker mid-write and lose ~180 rows uncounted.
    # shutdown_audit() joins the (non-daemon) worker within a bounded
    # timeout and counts + logs anything still queued past it.
    from app.audit import shutdown_audit

    shutdown_audit()
    # --- end FIX PR-2 (audit piece, Q2b) ---


app = FastAPI(
    title="MemoryBridge API",
    version="0.4.0-dev",
    description="Multi-tenant secure memory persistence layer for AI applications.",
    lifespan=lifespan,
)
_settings = get_settings()

# Polish LOW (d): strip user_token values from 422 validation-error
# bodies (app/validation_errors.py). Registered here, not inside the
# module, so the app object stays the single wiring point.
register_validation_error_handler(app)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(RequestSizeLimitMiddleware)
# Explicit frontend origins only — never allow_origins=["*"] with credentials.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(_settings.cors_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["*"],
)
# Q5: registered LAST so it is outermost — a rejected 503 is sent straight
# to uvicorn without passing through the three BaseHTTPMiddlewares (each
# hop is a task-group + rendezvous-stream round-trip; under a 500-way
# burst those hops dominate the rejection latency — see the A/B in the
# Q5 report). Tradeoffs of outermost: a guard 503 carries no security
# headers, is not request-logged (it IS counted in
# memorybridge_concurrency_rejected_total), and a CORS preflight can
# itself 503 under saturation. Health/readiness/metrics still bypass it.
app.add_middleware(ConcurrencyLimitMiddleware)

app.include_router(auth.router, prefix="/v1")
app.include_router(memory.router, prefix="/v1")
app.include_router(billing.router, prefix="/v1")
app.include_router(key_recovery.router, prefix="/v1")
app.include_router(admin.router, prefix="/v1")
# Founder key-delivery routes carry their own full paths
# (/founder-claim page + /v1/founder/claim), so no prefix here.
app.include_router(founder.router)
# Remote MCP endpoint for ChatGPT Plugins (POST /mcp).
app.include_router(mcp.router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.exception_handler(PoolTimeoutError)
def pool_timeout_handler(_request: Request, _exc: PoolTimeoutError):
    # Q3 (hard test 1 Dec 2026): fail fast instead of fail slow. A pool
    # checkout that times out used to burn the full pool_timeout (30s) and
    # surface as an unhandled 500 — under load, up to three such waits
    # stacked into a ~94s p99. With pool_timeout=3s (Q1) the wait is short,
    # and the client gets an explicit, retryable 503 with Retry-After
    # instead of a 500. Only pool-checkout timeouts are translated here;
    # other DB errors still surface as before.
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": str(POOL_TIMEOUT_SECONDS)},
        content={
            "detail": "Service temporarily overloaded; please retry shortly."
        },
    )


@app.get("/ready")
def readiness(response: Response, db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        response.status_code = 503
        return {"status": "not_ready"}

    return {"status": "ready"}


def _metrics_admin(
    request: Request,
    x_memorybridge_admin_key: Optional[str] = Header(default=None),
) -> str:
    """Gate for /metrics (auth hardening, PR-B).

    Metrics expose operational internals (pool state, audit backlog,
    request counters), so the endpoint requires the admin key like
    every /v1/admin route — external monitors must send
    ``X-MemoryBridge-Admin-Key``. ``METRICS_ENABLED=false`` keeps its
    historic behaviour exactly (404, checked first so a disabled
    endpoint stays indistinguishable from an absent one and never
    demands credentials). /health and /ready stay public.
    """
    if not get_settings().metrics_enabled:
        raise HTTPException(status_code=404)
    return verify_admin_api_key(request, x_memorybridge_admin_key)


@app.get("/metrics")
def prometheus_metrics(_admin: str = Depends(_metrics_admin)):
    return PlainTextResponse(metrics.render_prometheus(), media_type="text/plain; version=0.0.4")


@app.get("/api")
def api_root():
    return {
        "status": "ok",
        "service": "memorybridge",
        "version": "0.4.0-dev",
    }


def _spa_index():
    return FileResponse(WEB_DIST / "index.html")


if WEB_DIST.exists():
    assets_dir = WEB_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="web-assets")

    @app.get("/")
    def marketing_home():
        return _spa_index()

    @app.get("/billing/success")
    def billing_success_page():
        return _spa_index()

    @app.get("/billing/cancel")
    def billing_cancel_page():
        return _spa_index()

    # --- M5 polish (hard-test round 2, F-R2-5) ---
    # The SPA's legal/status pages existed only as hash-views (#/terms
    # etc.), so a direct GET on the pathname 404'd. These routes serve
    # the same SPA shell as / and /billing/*; the in-SPA router renders
    # the page. robots.txt / sitemap.xml get real files instead of the
    # SPA shell — serving HTML for them would be wrong for crawlers.
    # No existing route is shadowed: every path here is new, and unknown
    # paths still 404 with {"detail": "Not Found"}.

    @app.get("/terms")
    def terms_page():
        return _spa_index()

    @app.get("/privacy")
    def privacy_page():
        return _spa_index()

    @app.get("/security")
    def security_page():
        return _spa_index()

    @app.get("/status")
    def status_page():
        return _spa_index()

    @app.get("/quickstart")
    def quickstart_page():
        return _spa_index()

    @app.get("/dashboard")
    def dashboard_page():
        return _spa_index()

    @app.get("/signin")
    def signin_page():
        return _spa_index()

    @app.get("/login")
    def login_page():
        return _spa_index()

    @app.get("/verify")
    def verify_page():
        return _spa_index()

    @app.get("/robots.txt")
    def robots_txt():
        # The Sitemap directive must be an absolute URL (a relative
        # "/sitemap.xml" is ignored by crawlers). PUBLIC_BASE_URL is
        # already stripped of its trailing slash in app/config.py;
        # rstrip again here so the join stays correct either way.
        base = get_settings().public_base_url.rstrip("/")
        return PlainTextResponse(
            f"User-agent: *\nAllow: /\n\nSitemap: {base}/sitemap.xml\n",
            media_type="text/plain",
        )

    @app.get("/sitemap.xml")
    def sitemap_xml(request: Request):
        # Same base as robots.txt: request.base_url is http:// behind
        # Railway's TLS-terminating proxy, which would publish http
        # locs for an https site.
        base = get_settings().public_base_url.rstrip("/")
        urls = "".join(
            f"  <url><loc>{base}{path}</loc></url>\n" for path in SITEMAP_PAGE_PATHS
        )
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{urls}</urlset>\n"
        )
        return Response(content=body, media_type="application/xml")

    @app.get("/favicon.svg")
    def favicon():
        path = WEB_DIST / "favicon.svg"
        if path.exists():
            return FileResponse(path)
        return Response(status_code=404)
else:

    @app.get("/")
    def read_root():
        return {
            "status": "ok",
            "service": "memorybridge",
            "version": "0.4.0-dev",
            "marketing": "Build the site with: cd web && npm install && npm run build",
        }
