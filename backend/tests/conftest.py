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
from motor.motor_asyncio import AsyncIOMotorClient

TEST_MONGO_URL = os.environ.get("TEST_MONGO_URL", "mongodb://127.0.0.1:27017")

API_TOKEN = "test-api-token-0123456789abcdef"
VAULT_SEED = "test-vault-seed-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {API_TOKEN}"}


@pytest.fixture(autouse=True)
def app_settings(monkeypatch):
    """Known configuration for every test, independent of the host's .env."""
    from app.config import settings

    monkeypatch.setattr(settings, "api_token", API_TOKEN)
    monkeypatch.setattr(settings, "vault_seed", VAULT_SEED)
    monkeypatch.setattr(settings, "cors_allowed_origins", "")
    monkeypatch.setattr(settings, "apify_token", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    return settings


@pytest_asyncio.fixture
async def db():
    client = AsyncIOMotorClient(TEST_MONGO_URL, serverSelectionTimeoutMS=3000)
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
        yield client[name]
    finally:
        await client.drop_database(name)
        client.close()


@pytest_asyncio.fixture
async def app(db, app_settings):
    """The real application wired to the per-test database.

    Built without running the lifespan: routes only need ``app.state.db``.
    """
    from app.main import create_app

    application = create_app()
    application.state.db = db
    return application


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

    api = FakeAnthropicAPI()
    client = api.client()
    app_settings.anthropic_api_key = "sk-ant-test"
    monkeypatch.setattr("app.scraping.extraction.get_client", lambda: client)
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
            "status": "running", "scrape_count": 0, "job_count": 0,
            "last_error": None, "last_scraped_at": None, "cron_next_run": None,
            **fields,
        }
        return str((await db.scrape_targets.insert_one(doc)).inserted_id)

    return create
