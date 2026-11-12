import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer
from motor.motor_asyncio import AsyncIOMotorClient

from app import analytics, error_tracker
from app.config import settings
from app.routes import (
    admin,
    agent_config,
    documents,
    jobs,
    monitor,
    scraper,
    secrets,
    sessions,
    targets,
)
from app.security import ApiTokenMiddleware

# Declares the bearer scheme in the OpenAPI document (lock icons and the
# "Authorize" button in /api/docs). Enforcement is ApiTokenMiddleware's job;
# this dependency never rejects a request on its own.
_bearer_docs = HTTPBearer(auto_error=False, description="The API_TOKEN from .env")


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = AsyncIOMotorClient(settings.mongo_url)
    app.state.mongo = client
    db = client[settings.mongo_db]
    app.state.db = db

    # Indexes
    await db.scrape_targets.create_index("url", unique=True)
    await db.scrape_targets.create_index("active")
    await db.scrape_targets.create_index("cron_enabled")
    await db.scrape_targets.create_index("cron_next_run")
    await db.job_postings.create_index("target_id")
    await db.job_postings.create_index("category")
    await db.job_postings.create_index("scraped_at")
    await db.job_postings.create_index([("title", "text"), ("company", "text")])
    await db.agent_sessions.create_index("target_id")
    await db.agent_sessions.create_index("started_at")
    await db.agent_sessions.create_index("status")
    await db.documents.create_index("job_id")
    await db.documents.create_index("uploaded_at")
    await db.secrets.create_index("variable_name", unique=True)

    # Start cron scheduler
    from app.scheduler import scheduler_loop
    scheduler_task = asyncio.create_task(scheduler_loop(db))
    app.state.scheduler_task = scheduler_task

    try:
        yield
    finally:
        scheduler_task.cancel()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass
        client.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.project_name,
        lifespan=lifespan,
        openapi_url="/api/openapi.json",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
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
    app.include_router(admin.router, dependencies=protected)
    app.include_router(secrets.router, dependencies=protected)

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "project": settings.project_name}

    @app.get("/api/auth/check", dependencies=protected)
    async def auth_check():
        """Lets a client verify its token without touching any data."""
        return {"authenticated": True}

    return app


app = create_app()
