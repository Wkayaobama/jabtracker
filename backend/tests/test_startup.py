"""Item 2 — the backend imports, connects to MongoDB and becomes ready."""
import uuid

import httpx
import pytest
from app import database
from app.database import create_client
from tests.conftest import TEST_MONGO_URL

UNREACHABLE = "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=200"


def test_backend_imports():
    """The failure this change fixes: importing the app raised ImportError."""
    import app.main

    assert app.main.app.title


def test_apify_client_imports_against_the_locked_shared_library():
    """apify-client 1.x needs apify-shared 1.x; 2.x removed what it imports."""
    from importlib.metadata import version

    import apify_client  # noqa: F401  (the import is the test)
    from apify_shared.utils import ignore_docs  # noqa: F401

    assert version("apify-client").split(".")[0] == "1"
    assert version("apify-shared").split(".")[0] == "1"


@pytest.fixture
def fresh_database(app_settings):
    """Point the app at a brand-new database on the test MongoDB."""
    name = f"jabtracker_test_{uuid.uuid4().hex[:12]}"
    app_settings.mongo_url = TEST_MONGO_URL
    app_settings.mongo_db = name
    app_settings.mongo_startup_timeout_seconds = 5
    yield name


async def _drop(name: str) -> None:
    client = create_client(TEST_MONGO_URL)
    await client.drop_database(name)
    client.close()


async def test_startup_connects_prepares_the_database_and_reports_ready(fresh_database):
    from app.main import create_app

    app = create_app()
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                ready = await client.get("/api/ready")  # public: no token sent
                assert ready.status_code == 200
                assert ready.json() == {
                    "status": "ready",
                    "checks": {"mongo": "ok", "scheduler": "ok"},
                }
                assert (await client.get("/api/health")).status_code == 200

            db = app.state.db
            assert db.name == fresh_database
            target_indexes = await db.scrape_targets.index_information()
            assert target_indexes["url_1"]["unique"] is True
            secret_indexes = await db.secrets.index_information()
            assert secret_indexes["variable_name_1"]["unique"] is True
            # The analytics log is bounded from the first request onwards.
            options = await db["__analytics"].options()
            assert options.get("capped") is True
    finally:
        await _drop(fresh_database)


async def test_startup_is_idempotent_across_restarts(fresh_database):
    """Booting twice against the same database must not fail on existing
    indexes or collections."""
    from app.main import create_app

    try:
        for _ in range(2):
            app = create_app()
            async with app.router.lifespan_context(app):
                assert await database.is_reachable(app.state.db)
    finally:
        await _drop(fresh_database)


async def test_startup_fails_with_an_actionable_error_when_mongo_is_down(app_settings):
    from app.main import create_app

    app_settings.mongo_url = "mongodb://dbuser:s3cr3t-pass@127.0.0.1:1/?serverSelectionTimeoutMS=200"
    app_settings.mongo_startup_timeout_seconds = 1

    app = create_app()
    with pytest.raises(database.DatabaseUnavailable) as excinfo:
        async with app.router.lifespan_context(app):
            pytest.fail("startup should not complete without MongoDB")

    message = str(excinfo.value)
    assert "127.0.0.1:1" in message and "MONGO_URL" in message
    assert "s3cr3t-pass" not in message and "dbuser" not in message


async def test_startup_waits_for_a_database_that_is_still_starting(monkeypatch):
    """`docker compose up` starts MongoDB and the backend together."""
    attempts = []

    class SlowStartingClient:
        def __init__(self, *args, **kwargs):
            self.admin = self

        async def command(self, name):
            attempts.append(name)
            if len(attempts) < 3:
                raise ConnectionError("connection refused")
            return {"ok": 1}

        def close(self):
            pass

    monkeypatch.setattr(database, "AsyncIOMotorClient", SlowStartingClient)
    client = await database.connect("mongodb://mongo:27017", startup_timeout=10)
    assert isinstance(client, SlowStartingClient)
    assert attempts == ["ping", "ping", "ping"]


async def test_readiness_turns_red_when_mongo_goes_away(app, client):
    unreachable = create_client(UNREACHABLE)
    app.state.db = unreachable["jabtracker"]
    try:
        response = await client.get("/api/ready")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "not_ready" and body["checks"]["mongo"] == "unavailable"
        # Liveness is independent: the process itself is fine.
        assert (await client.get("/api/health")).status_code == 200
    finally:
        unreachable.close()


def test_connection_errors_never_include_credentials():
    assert database.describe_hosts("mongodb://u:p@db1:27017,db2:27018/x") == "db1:27017, db2:27018"
    assert database.describe_hosts("not a url") == "<unparseable MONGO_URL>"
