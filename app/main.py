"""
FastAPI application factory — lifespan, middleware stack, router registration,
and exception handler wiring. Exact from LLD.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from app.config import get_settings
from app.exceptions import register_exception_handlers
from app.logging_config import configure_logging
from app.middleware.admin_ip_allowlist import AdminIPAllowlistMiddleware
from app.middleware.auth import JWTAttachMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_id import RequestIDMiddleware
from app.routers import (
    admin,
    admin_analytics,
    admin_audit,
    admin_auth,
    admin_catalog,
    admin_coupons,
    admin_disputes,
    admin_pricing,
    admin_service_requests,
    admin_support,
    admin_team,
    analytics,
    auth,
    bookings,
    catalog,
    coupons,
    downloads,
    health,
    payments,
    pros,
    providers,
    reviews,
    services,
    tracking,
    users,
)
from app.utils.gcp_wif import bootstrap_gcp_credentials

settings = get_settings()

# SVC-46: structured JSON logs with request-ID correlation. Must run before
# any module-level `logging.getLogger(...)` handlers get attached.
configure_logging(level=settings.LOG_LEVEL, json_logs=settings.LOG_JSON)

# SVC-46: Sentry. No-op when DSN is unset (dev-safe). FastAPI + starlette
# integrations are auto-registered by sentry-sdk[fastapi]; no explicit
# middleware wiring needed.
if settings.SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.ENVIRONMENT,
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        # Don't leak JWTs / request bodies into Sentry by default.
        send_default_pii=False,
    )

# SVC-307: Vertex AI credentials for the KYC verifier. Reads the WIF client
# config from SSM (plain String — URIs + audience refs only, not sensitive)
# and points ADC at it. No-op when GOOGLE_APPLICATION_CREDENTIALS is already
# set (dev) or when the SSM param isn't configured. Failure is logged and
# non-fatal: the verifier itself falls back to a needs_review verdict.
bootstrap_gcp_credentials(
    ssm_param=settings.GCP_WIF_CONFIG_SSM_PARAM,
    dest_path=settings.GCP_WIF_CONFIG_PATH,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: create Redis connection pool and attach to app state
    app.state.redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    yield
    # Shutdown: close connections gracefully
    await app.state.redis.aclose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.APP_NAME,
        version="1.0.0",
        description="On-demand home services marketplace API",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # -----------------------------------------------------------------------
    # Middleware (applied outermost-first by FastAPI/Starlette)
    # -----------------------------------------------------------------------
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(JWTAttachMiddleware)
    # B4: origins list is env-driven so staging + prod can add their own
    # domains without a code change. See `Settings.CORS_ALLOWED_ORIGINS`
    # for the dev default and the reasoning against wildcard.
    cors_origins = [
        origin.strip() for origin in settings.CORS_ALLOWED_ORIGINS.split(",") if origin.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # SVC-159: browser JS can only READ response headers that the server
        # explicitly whitelists via Access-Control-Expose-Headers, and CORS
        # exempts only a fixed set of simple headers. The rate-limit triplet
        # + Retry-After are exactly the ones a client would want to read to
        # back off before hitting 429 — without this list, they're on the
        # response but the browser hides them from fetch()/XHR.
        # Content-Disposition carries the filename of a CSV download
        # (GET /admin/payouts/export.csv); the admin app reads it cross-origin.
        expose_headers=[
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "Retry-After",
            # SVC-422: the sliding admin session token. See ``require_roles``.
            "X-Admin-Token",
            "Content-Disposition",
        ],
    )

    # Rate limiter needs Redis — deferred wiring via dependency, but middleware
    # instance is created with a fresh Redis connection from settings.
    # NOTE: for a production setup, share the app.state.redis pool here.
    rate_redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    app.add_middleware(RateLimitMiddleware, redis=rate_redis, requests_per_minute=600)

    # SVC-75: gate /admin/* on an IP allowlist as a second layer over the role
    # check. No-op when ADMIN_ALLOWED_IPS is empty (dev). Wired here so it runs
    # BEFORE the router — a stolen admin JWT from an unlisted network never
    # reaches route code.
    app.add_middleware(
        AdminIPAllowlistMiddleware,
        allowed_ips=settings.ADMIN_ALLOWED_IPS,
        trust_forwarded_for=settings.ADMIN_TRUST_FORWARDED_FOR,
        api_prefix=settings.API_V1_PREFIX,
        # Threaded through so the middleware can escalate the log level when
        # the allowlist is empty in staging/prod (SVC-audit sharp-edge fix).
        environment=settings.ENVIRONMENT,
    )

    # -----------------------------------------------------------------------
    # Routers
    # -----------------------------------------------------------------------
    prefix = settings.API_V1_PREFIX
    app.include_router(auth.router, prefix=prefix)
    app.include_router(users.router, prefix=prefix)
    app.include_router(providers.router, prefix=prefix)
    app.include_router(services.router, prefix=prefix)
    app.include_router(catalog.router, prefix=prefix)
    app.include_router(bookings.router, prefix=prefix)
    app.include_router(pros.router, prefix=prefix)
    app.include_router(payments.router, prefix=prefix)
    app.include_router(reviews.router, prefix=prefix)
    app.include_router(coupons.router, prefix=prefix)
    app.include_router(analytics.router, prefix=prefix)
    app.include_router(tracking.router, prefix=prefix)
    app.include_router(admin_auth.router, prefix=prefix)
    app.include_router(admin.router, prefix=prefix)
    app.include_router(admin_team.router, prefix=prefix)
    app.include_router(admin_audit.router, prefix=prefix)
    app.include_router(admin_pricing.router, prefix=prefix)
    app.include_router(admin_coupons.router, prefix=prefix)
    app.include_router(admin_catalog.router, prefix=prefix)
    app.include_router(admin_service_requests.router, prefix=prefix)
    app.include_router(admin_disputes.router, prefix=prefix)
    app.include_router(admin_analytics.router, prefix=prefix)
    app.include_router(admin_support.router, prefix=prefix)
    app.include_router(downloads.router, prefix=prefix)

    # -----------------------------------------------------------------------
    # Health probes (SVC-48) — /health = liveness, /healthz = readiness.
    # Deliberately unprefixed so orchestrator + LB config doesn't have to
    # know the API version.
    # -----------------------------------------------------------------------
    app.include_router(health.router)

    # -----------------------------------------------------------------------
    # Exception handlers
    # -----------------------------------------------------------------------
    register_exception_handlers(app)

    return app


app = create_app()
