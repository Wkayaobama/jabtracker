"""Timestamps are timezone-aware UTC end to end.

A naive ISO string ("2026-11-12T19:00:00") is parsed by browsers as local
time, so every relative label in the UI was off by the viewer's UTC offset.
"""
from datetime import datetime, timedelta, timezone

from app.timeutil import as_utc, iso, utcnow
from tests.conftest import AUTH


def _is_aware_utc(value: str) -> bool:
    parsed = datetime.fromisoformat(value)
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def test_helpers():
    now = utcnow()
    assert now.tzinfo is timezone.utc
    naive = datetime(2026, 11, 12, 19, 0, 0)
    assert as_utc(naive) == datetime(2026, 11, 12, 19, 0, 0, tzinfo=timezone.utc)
    paris = datetime(2026, 11, 12, 20, 0, 0, tzinfo=timezone(timedelta(hours=1)))
    assert as_utc(paris) == as_utc(naive)
    assert iso(naive) == "2026-11-12T19:00:00+00:00"
    assert iso(None) is None


async def test_database_returns_aware_datetimes(db):
    await db.things.insert_one({"at": datetime(2026, 11, 12, 19, 0, 0)})  # stored as UTC
    stored = (await db.things.find_one())["at"]
    assert stored.tzinfo is not None and stored - utcnow() < timedelta(0)


async def test_api_timestamps_carry_a_utc_offset(client, db):
    created = (
        await client.post(
            "/api/targets", headers=AUTH,
            json={"url": "https://jobs.example.com", "name": "x", "cron_enabled": True},
        )
    ).json()
    assert _is_aware_utc(created["created_at"]) and _is_aware_utc(created["cron_next_run"])

    listed = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert _is_aware_utc(listed["created_at"]) and _is_aware_utc(listed["cron_next_run"])
    # ...and it is the right instant: about one interval (a day) from now.
    next_run = datetime.fromisoformat(listed["cron_next_run"])
    assert timedelta(hours=23, minutes=59) < next_run - utcnow() <= timedelta(days=1)

    job_id = str((await db.job_postings.insert_one({"title": "E", "scraped_at": utcnow()})).inserted_id)
    await db.agent_sessions.insert_one({"status": "completed", "started_at": utcnow(), "completed_at": utcnow()})
    job = (await client.get("/api/jobs", headers=AUTH)).json()["jobs"][0]
    session = (await client.get("/api/sessions", headers=AUTH)).json()["sessions"][0]
    assert _is_aware_utc(job["scraped_at"])
    assert _is_aware_utc(session["started_at"]) and _is_aware_utc(session["completed_at"])

    doc = (
        await client.post(f"/api/documents/upload/{job_id}", headers=AUTH, files={"file": ("a.txt", b"a")})
    ).json()
    assert _is_aware_utc(doc["uploaded_at"])
    assert _is_aware_utc((await client.get("/api/documents", headers=AUTH)).json()[0]["uploaded_at"])

    config = (await client.put("/api/agent-config", headers=AUTH, json={"goal": "g"})).json()
    assert _is_aware_utc(config["updated_at"])

    secret = (
        await client.post("/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": "v"})
    ).json()
    assert _is_aware_utc(secret["updated_at"])
