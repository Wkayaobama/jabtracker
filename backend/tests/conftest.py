"""Shared fixtures.

The suite runs against a real MongoDB (the behaviour under test — unique
indexes, atomic updates — is MongoDB's own). Point TEST_MONGO_URL at one, or
start a throwaway instance:

    docker run --rm -d -p 127.0.0.1:27017:27017 mongo:7

Every test gets its own database, dropped afterwards.
"""
import os
import uuid

import httpx
import pytest
import pytest_asyncio
from app.database import create_client

TEST_MONGO_URL = os.environ.get("TEST_MONGO_URL", "mongodb://127.0.0.1:27017")

API_TOKEN = "test-api-token-0123456789abcdef"
VAULT_SEED = "test-vault-seed-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {API_TOKEN}"}


@pytest.fixture(autouse=True)
def app_settings(monkeypatch):
    """Known configuration for every test, independent of the host's .env."""
    from app.config import settings

    # Every setting is put back after the test, so a test may simply assign
    # to one (``app_settings.max_pages_per_scrape = 3``).
    for name in type(settings).model_fields:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "api_token", API_TOKEN)
    monkeypatch.setattr(settings, "vault_seed", VAULT_SEED)
    monkeypatch.setattr(settings, "cors_allowed_origins", "")
    monkeypatch.setattr(settings, "apify_token", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    return settings


@pytest_asyncio.fixture
async def db():
    client = create_client(TEST_MONGO_URL, serverSelectionTimeoutMS=3000)
    try:
        await client.admin.command("ping")
    except Exception as exc:  # pragma: no cover - environment problem
        client.close()
        pytest.fail(
            f"MongoDB is not reachable at {TEST_MONGO_URL} ({exc}). The test "
            "suite needs a real MongoDB; see tests/conftest.py.",
            pytrace=False,
        )
    name = f"jabtracker_test_{uuid.uuid4().hex[:12]}"
    try:
        # The same indexes as a running backend, so the constraints the app
        # relies on (one record per posting, one target per URL) are in force.
        from app.database import ensure_indexes

        await ensure_indexes(client[name])
        yield client[name]
    finally:
        await client.drop_database(name)
        client.close()


@pytest_asyncio.fixture
async def scrapes(db, app_settings):
    """The scrape service on the per-test database."""
    from app.scraping.service import ScrapeService

    service = ScrapeService(db)
    try:
        yield service
    finally:
        await service.shutdown(grace=5)


@pytest_asyncio.fixture
async def scrape(scrapes):
    """Start a scrape the way the app does and wait for it to end:
    ``await scrape(target_id)``."""

    async def run(target_id: str, **options) -> None:
        await scrapes.trigger(target_id, **options)
        await scrapes.wait_idle()

    return run


@pytest_asyncio.fixture
async def app(db, scrapes, app_settings):
    """The real application wired to the per-test database.

    Built without running the lifespan (tests/test_startup.py covers that):
    the pieces the lifespan would create are attached here instead. The
    scheduler is running, but with an interval long enough that only its
    immediate first tick happens during a test.
    """
    from app.main import create_app
    from app.scheduler import Scheduler

    application = create_app()
    application.state.db = db
    application.state.scrapes = scrapes
    application.state.scheduler = Scheduler(scrapes, tick_seconds=3600)
    application.state.scheduler.start()
    await _first_tick(application.state.scheduler)
    try:
        yield application
    finally:
        await application.state.scheduler.stop()


async def _first_tick(scheduler) -> None:
    import asyncio

    for _ in range(500):
        if scheduler.state.last_success_at or scheduler.state.consecutive_failures:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the scheduler never completed a tick")


@pytest_asyncio.fixture
async def client(app):
    """HTTP client that sends no credentials unless a test adds them."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


# ---------------------------------------------------------------------------
# Scraping doubles
# ---------------------------------------------------------------------------

@pytest.fixture
def anthropic_api(monkeypatch, app_settings):
    """A real Anthropic SDK client wired to a local fake Messages API."""
    from tests.fakes.anthropic_api import FakeAnthropicAPI

    import asyncio

    api = FakeAnthropicAPI()
    clients = {}

    def get_client():
        # One SDK client per event loop: the UI tests run the app on a
        # server thread with its own loop.
        loop = asyncio.get_running_loop()
        if loop not in clients:
            clients[loop] = api.client()
        return clients[loop]

    app_settings.anthropic_api_key = "sk-ant-test"
    monkeypatch.setattr("app.scraping.extraction.get_client", get_client)
    return api


@pytest.fixture
def use_gateway(monkeypatch, app_settings):
    """Install an in-memory gateway for the pipeline: ``use_gateway(FakeGateway(...))``."""

    def install(gateway):
        app_settings.apify_token = "apify_api_test"
        monkeypatch.setattr("app.scraping.pipeline.build_gateway", lambda token: gateway)
        return gateway

    return install


@pytest.fixture
def apify_platform(monkeypatch, app_settings):
    """A local Apify API; the pipeline's real SDK-backed gateway talks to it."""
    from app.scraping.apify_gateway import ApifyGateway
    from tests.fakes.apify_platform import VALID_TOKEN, FakeApifyPlatform

    platform = FakeApifyPlatform().start()
    app_settings.apify_token = VALID_TOKEN
    monkeypatch.setattr(
        "app.scraping.pipeline.build_gateway",
        lambda token: ApifyGateway(token, api_url=platform.api_url, max_retries=1, min_delay_between_retries_millis=1),
    )
    try:
        yield platform
    finally:
        platform.stop()


@pytest_asyncio.fixture
async def web_scraper():
    """The Web Scraper emulator: runs the app's real page function in Chromium."""
    from tests.fakes.web_scraper import WebScraperEmulator

    emulator = await WebScraperEmulator().start()
    try:
        yield emulator
    finally:
        await emulator.stop()


@pytest.fixture(scope="session")
def job_site():
    """The fixture job board, served on a local port."""
    from tests.fakes.job_site import JobSiteServer

    server = JobSiteServer().start()
    try:
        yield server
    finally:
        server.stop()


@pytest_asyncio.fixture
async def make_target(db):
    """Insert a scrape target and return its id."""

    async def create(url: str = "https://jobs.example.com/careers", **fields) -> str:
        doc = {
            "url": url, "name": "Example Careers", "description": "", "active": True,
            "goal": "", "cron_enabled": False, "cron_interval_minutes": 1440,
            "status": "idle", "scrape_count": 0, "job_count": 0,
            "last_error": None, "last_scraped_at": None, "cron_next_run": None,
            **fields,
        }
        return str((await db.scrape_targets.insert_one(doc)).inserted_id)

    return create
