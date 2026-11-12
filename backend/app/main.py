import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer

from app import analytics, database, error_tracker, preflight
from app.config import settings
from app.routes import (
    agent_config,
    documents,
    jobs,
    monitor,
    scraper,
    secrets,
    sessions,
    targets,
)
from app.scheduler import Scheduler
from app.scraping.service import ScrapeService
from app.security import ApiTokenMiddleware

# Declares the bearer scheme in the OpenAPI document (lock icons and the
# "Authorize" button in /api/docs). Enforcement is ApiTokenMiddleware's job;
# this dependency never rejects a request on its own.
_bearer_docs = HTTPBearer(auto_error=False, description="The API_TOKEN from .env")

log = logging.getLogger(__name__)


def configure_logging() -> None:
    """Send the app's own log records to stderr.

    Uvicorn configures only its own loggers, so without this every INFO
    record from ``app.*`` is dropped and warnings carry no timestamp.
    """
    app_logger = logging.getLogger("app")
    if not any(getattr(h, "_jabtracker", False) for h in app_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        handler._jabtracker = True
        app_logger.addHandler(handler)
    app_logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fails with an actionable error if MongoDB never answers; until then the
    # server is not accepting requests, so health checks report "starting".
    client = await database.connect(
        settings.mongo_url, startup_timeout=settings.mongo_startup_timeout_seconds
    )
    app.state.mongo = client
    db = client[settings.mongo_db]
    app.state.db = db

    await database.ensure_indexes(db)
    # Created up front: an insert into a missing collection would create an
    # ordinary, unbounded one instead of the intended capped collection.
    await analytics.ensure_capped(db)
    # Missing keys do not stop the backend — the UI is where an operator
    # finds out and fixes it — but the log says so straight away.
    await preflight.log_startup_report(db)

    # One service starts every scrape; the scheduler is one of its callers.
    # The scheduler's first tick runs straight away, which also releases any
    # claim a previous process left behind.
    service = ScrapeService(db)
    scheduler = Scheduler(service, tick_seconds=settings.scheduler_tick_seconds)
    app.state.scrapes = service
    app.state.scheduler = scheduler
    scheduler.start()

    try:
        yield
    finally:
        await scheduler.stop()
        await service.shutdown()
        client.close()


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(
        title=settings.project_name,
        lifespan=lifespan,
        openapi_url="/api/openapi.json",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        # Bearer auth only: no OAuth flow, so no redirect helper page.
        swagger_ui_oauth2_redirect_url=None,
    )

    # Middleware runs outermost-last-added. Resulting order for a request:
    #   CORS -> API token -> analytics -> error tracker -> routes
    # so unauthenticated traffic is turned away before it can reach the
    # database-backed middleware, and rejections still carry CORS headers.
    error_tracker.install(app)
    analytics.install(app)
    app.add_middleware(ApiTokenMiddleware, get_token=lambda: settings.api_token)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    # Feature routers
    protected = [Depends(_bearer_docs)]
    app.include_router(targets.router, dependencies=protected)
    app.include_router(scraper.router, dependencies=protected)
    app.include_router(jobs.router, dependencies=protected)
    app.include_router(agent_config.router, dependencies=protected)
    app.include_router(sessions.router, dependencies=protected)
    app.include_router(documents.router, dependencies=protected)
    app.include_router(monitor.router, dependencies=protected)
    app.include_router(secrets.router, dependencies=protected)

    @app.get("/api/health")
    async def health():
        """Liveness: the process is up and serving."""
        return {"status": "ok", "project": settings.project_name}

    @app.get("/api/ready")
    async def ready(response: Response):
        """Readiness: the backend can do its job right now.

        Public, so it reports only coarse per-dependency states — no
        configuration values or error text.
        """
        checks = {
            "mongo": "ok" if await database.is_reachable(app.state.db) else "unavailable",
            # ok | failing | stalled | stopped — without it, nothing is
            # collected automatically, so it counts towards readiness.
            "scheduler": app.state.scheduler.health()["status"],
        }
        is_ready = all(state == "ok" for state in checks.values())
        response.status_code = 200 if is_ready else 503
        response.headers["Cache-Control"] = "no-store"
        return {"status": "ready" if is_ready else "not_ready", "checks": checks}

    @app.get("/api/config/status", dependencies=protected)
    async def config_status():
        """What is configured and what is missing — with what to do about
        each. Never includes a secret's value."""
        return await preflight.status(app.state.db)

    @app.get("/api/auth/check", dependencies=protected)
    async def auth_check():
        """Lets a client verify its token without touching any data."""
        return {"authenticated": True}

    return app


app = create_app()
