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
