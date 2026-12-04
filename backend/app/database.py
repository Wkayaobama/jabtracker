"""MongoDB connection, index setup and health check."""
from __future__ import annotations

import asyncio
import logging
import time

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.uri_parser import parse_uri

log = logging.getLogger(__name__)

PING_TIMEOUT_SECONDS = 2.0


class DatabaseUnavailable(RuntimeError):
    """MongoDB could not be reached within the startup window."""


def describe_hosts(mongo_url: str) -> str:
    """Host list for log and error messages — never the credentials."""
    try:
        nodes = parse_uri(mongo_url)["nodelist"]
        return ", ".join(f"{host}:{port}" for host, port in nodes)
    except Exception:
        return "<unparseable MONGO_URL>"


def create_client(mongo_url: str, **options) -> AsyncIOMotorClient:
    """The one way this app builds a MongoDB client.

    ``tz_aware`` makes stored instants come back as aware UTC datetimes, so
    arithmetic with ``timeutil.utcnow()`` works and serialised timestamps
    carry an offset.
    """
    options.setdefault("serverSelectionTimeoutMS", 2000)
    return AsyncIOMotorClient(mongo_url, tz_aware=True, **options)


async def connect(mongo_url: str, *, startup_timeout: float) -> AsyncIOMotorClient:
    """Return a client once MongoDB answers a ping.

    The database is often still starting when the backend comes up, so keep
    trying (with backoff) for ``startup_timeout`` seconds before giving up
    with an error that says what to check.
    """
    hosts = describe_hosts(mongo_url)
    client = create_client(mongo_url)
    deadline = time.monotonic() + startup_timeout
    delay = 0.5
    attempt = 0
    while True:
        attempt += 1
        try:
            await client.admin.command("ping")
            log.info("Connected to MongoDB at %s", hosts)
            return client
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                client.close()
                raise DatabaseUnavailable(
                    f"MongoDB at {hosts} did not answer within "
                    f"{startup_timeout:g}s ({type(exc).__name__}). Check that the "
                    "database is running and that MONGO_URL points at it."
                ) from exc
            log.warning(
                "MongoDB at %s not reachable yet (attempt %d, %s); retrying",
                hosts, attempt, type(exc).__name__,
            )
            await asyncio.sleep(min(delay, max(remaining, 0.05)))
            delay = min(delay * 2, 5.0)


async def ensure_indexes(db) -> None:
    await db.scrape_targets.create_index("url", unique=True)
    await db.scrape_targets.create_index("active")
    await db.scrape_targets.create_index("cron_enabled")
    await db.scrape_targets.create_index("cron_next_run")
    await db.job_postings.create_index("target_id")
    await db.job_postings.create_index("category")
    await db.job_postings.create_index("scraped_at")
    # One record per posting: identities for records that predate them, then
    # the unique index that keeps it that way.
    from app.scraping import store

    await store.prepare_collection(db)
    await db.job_postings.create_index([("title", "text"), ("company", "text")])
    await db.agent_sessions.create_index("target_id")
    await db.agent_sessions.create_index("started_at")
    await db.agent_sessions.create_index("status")
    await db.documents.create_index("job_id")
    await db.documents.create_index("uploaded_at")
    await db.secrets.create_index("variable_name", unique=True)


async def is_reachable(db) -> bool:
    """True if MongoDB answers a ping right now."""
    try:
        await asyncio.wait_for(db.command("ping"), timeout=PING_TIMEOUT_SECONDS)
        return True
    except Exception:
        return False
