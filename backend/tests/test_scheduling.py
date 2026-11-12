"""Item 4 — scheduling, single execution path, atomic claims, recovery.

    A. a due target runs automatically
    B. concurrent triggers cannot start duplicate work
    C. a restart during a scrape does not leave the target blocked
    D. scheduler failure is visible in readiness and monitoring
"""
import asyncio
import os
import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from bson import ObjectId

from app.scheduler import Scheduler
from app.scraping.service import (
    AlreadyRunning,
    ScrapeService,
    ShuttingDown,
)
from app.timeutil import as_utc, utcnow
from tests.conftest import AUTH, TEST_MONGO_URL
from tests.fakes.gateway import FakeGateway, HeldGateway, ok_page
from tests.helpers import eventually
from tests.test_scrape_pipeline import CAREERS_TEXT, URL

BACKEND = Path(__file__).resolve().parents[1]


async def target_of(db, target_id):
    return await db.scrape_targets.find_one({"_id": ObjectId(target_id)})


async def sessions_of(db, target_id):
    return await db.agent_sessions.find({"target_id": target_id}).sort("started_at", 1).to_list(None)


def page():
    return [ok_page(URL, CAREERS_TEXT)]


# ===========================================================================
# A. A due target runs automatically
# ===========================================================================

async def test_scheduler_tick_scrapes_a_due_target(db, scrapes, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=page()))
    now = utcnow()
    target_id = await make_target(
        URL, cron_enabled=True, cron_interval_minutes=60, cron_next_run=now - timedelta(minutes=1)
    )

    result = await Scheduler(scrapes, tick_seconds=3600).tick(now)
    await scrapes.wait_idle()

    assert result["started"] == [target_id]
    target = await target_of(db, target_id)
    assert target["status"] == "completed" and target["job_count"] == 4
    assert "run" not in target
    # The next run is one interval after this one was claimed.
    assert as_utc(target["cron_next_run"]) - now == timedelta(minutes=60)

    (session,) = await sessions_of(db, target_id)
    assert session["triggered_by"] == "cron" and session["status"] == "completed"
    assert session["new_jobs"] == 4


async def test_only_due_enabled_active_targets_are_started(db, scrapes, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=page()))
    now = utcnow()
    past, future = now - timedelta(minutes=5), now + timedelta(minutes=5)
    due = await make_target("https://a.example", cron_enabled=True, cron_next_run=past)
    never_run = await make_target("https://b.example", cron_enabled=True, cron_next_run=None)
    legacy = await make_target("https://c.example", cron_enabled=True)
    await db.scrape_targets.update_one({"_id": ObjectId(legacy)}, {"$unset": {"cron_next_run": ""}})
    not_yet = await make_target("https://d.example", cron_enabled=True, cron_next_run=future)
    disabled = await make_target("https://e.example", cron_enabled=False, cron_next_run=past)
    inactive = await make_target("https://f.example", cron_enabled=True, cron_next_run=past, active=False)

    started = await scrapes.trigger_due(now)
    await scrapes.wait_idle()

    assert sorted(started) == sorted([due, never_run, legacy])
    for untouched in (not_yet, disabled, inactive):
        assert (await target_of(db, untouched))["status"] == "idle"
        assert await sessions_of(db, untouched) == []
    # A second look at the same moment starts nothing: the schedule moved on.
    assert await scrapes.trigger_due(now) == []


async def test_downtime_does_not_cause_a_burst_of_catch_up_runs(db, scrapes, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=page()))
    now = utcnow()
    target_id = await make_target(
        URL, cron_enabled=True, cron_interval_minutes=60, cron_next_run=now - timedelta(days=3)
    )

    for _ in range(3):
        await scrapes.trigger_due(now)
        await scrapes.wait_idle()

    assert len(await sessions_of(db, target_id)) == 1
    assert as_utc((await target_of(db, target_id))["cron_next_run"]) - now == timedelta(minutes=60)


async def test_manual_run_does_not_move_the_schedule(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=page()))
    next_run = utcnow().replace(microsecond=0) + timedelta(hours=3)
    target_id = await make_target(URL, cron_enabled=True, cron_next_run=next_run)

    await scrape(target_id)

    assert as_utc((await target_of(db, target_id))["cron_next_run"]) == next_run


async def test_scheduler_loop_picks_up_due_targets_by_itself(db, scrapes, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=page()))
    scheduler = Scheduler(scrapes, tick_seconds=0.05)
    scheduler.start()
    try:
        # Added after the scheduler is already running; nothing triggers it.
        target_id = await make_target(URL, cron_enabled=True, cron_next_run=utcnow())

        async def completed():
            sessions = await sessions_of(db, target_id)
            return sessions and sessions[0]["status"] == "completed"

        await eventually(completed, message="the scheduler never ran the due target")
    finally:
        await scheduler.stop()
    assert (await sessions_of(db, target_id))[0]["triggered_by"] == "cron"
    assert await db.job_postings.count_documents({"target_id": target_id}) == 4


async def test_application_startup_alone_gets_due_targets_scraped(
    db, app_settings, make_target, use_gateway, anthropic_api
):
    """The whole wiring: start the app, make no request, find the jobs."""
    from app.main import create_app

    use_gateway(FakeGateway(items=page()))
    app_settings.mongo_url, app_settings.mongo_db = TEST_MONGO_URL, db.name
    app_settings.scheduler_tick_seconds = 0.05
    target_id = await make_target(URL, cron_enabled=True, cron_next_run=utcnow() - timedelta(minutes=1))

    app = create_app()
    async with app.router.lifespan_context(app):
        await eventually(
            lambda: db.job_postings.count_documents({"target_id": target_id}),
            message="startup did not lead to a scheduled scrape",
        )
        assert app.state.scheduler.health()["status"] == "ok"
    assert (await sessions_of(db, target_id))[0]["triggered_by"] == "cron"


@pytest.mark.parametrize("minutes", [0, -5, 1, 14])
async def test_intervals_that_would_run_constantly_are_rejected(client, db, minutes):
    created = await client.post(
        "/api/targets", headers=AUTH,
        json={"url": "https://a.example", "name": "a", "cron_enabled": True,
              "cron_interval_minutes": minutes},
    )
    assert created.status_code == 422
    target_id = str((await db.scrape_targets.insert_one({"url": "https://b.example", "name": "b"})).inserted_id)
    updated = await client.put(
        f"/api/targets/{target_id}", headers=AUTH, json={"cron_interval_minutes": minutes}
    )
    assert updated.status_code == 422


async def test_malformed_stored_interval_falls_back_to_daily(db, scrapes, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=page()))
    now = utcnow()
    target_id = await make_target(URL, cron_enabled=True, cron_interval_minutes=0, cron_next_run=now)

    await scrapes.trigger_due(now)
    await scrapes.wait_idle()

    assert as_utc((await target_of(db, target_id))["cron_next_run"]) - now == timedelta(days=1)


# ===========================================================================
# B. Concurrent triggers cannot start duplicate work
# ===========================================================================

async def test_concurrent_manual_triggers_start_exactly_one_scrape(db, scrapes, make_target, use_gateway, anthropic_api):
    gateway = use_gateway(HeldGateway(items=page()))
    target_id = await make_target(URL)

    results = await asyncio.gather(
        *(scrapes.trigger(target_id) for _ in range(25)), return_exceptions=True
    )

    assert sum(1 for r in results if isinstance(r, dict)) == 1
    assert sum(1 for r in results if isinstance(r, AlreadyRunning)) == 24
    gateway.release()
    await scrapes.wait_idle()
    assert len(gateway.started) == 1
    assert len(await sessions_of(db, target_id)) == 1
    assert await db.job_postings.count_documents({"target_id": target_id}) == 4


async def test_concurrent_http_triggers_get_one_start_and_conflicts(
    app, client, db, make_target, use_gateway, anthropic_api
):
    gateway = use_gateway(HeldGateway(items=page()))
    target_id = await make_target(URL)

    responses = await asyncio.gather(
        *(client.post(f"/api/scraper/run/{target_id}", headers=AUTH) for _ in range(10))
    )

    assert sorted(r.status_code for r in responses) == [200] + [409] * 9
    assert (await client.post("/api/scraper/run-all", headers=AUTH)).json()["count"] == 0
    gateway.release()
    await app.state.scrapes.wait_idle()
    assert len(gateway.started) == 1


async def test_two_backends_looking_at_the_same_moment_start_a_due_target_once(
    db, make_target, use_gateway, anthropic_api
):
    """Two processes sharing one database, each with its own scheduler."""
    gateway = use_gateway(HeldGateway(items=page()))
    first, second = ScrapeService(db), ScrapeService(db)
    now = utcnow()
    targets = [
        await make_target(f"https://{i}.example", cron_enabled=True, cron_next_run=now - timedelta(minutes=1))
        for i in range(8)
    ]
    try:
        started = await asyncio.gather(
            first.trigger_due(now), second.trigger_due(now),
            first.trigger_due(now), second.trigger_due(now),
        )
        all_started = [target for batch in started for target in batch]
        assert sorted(all_started) == sorted(targets)  # each exactly once

        gateway.release()
        await asyncio.gather(first.wait_idle(), second.wait_idle())
        assert len(gateway.started) == len(targets)
        assert await db.agent_sessions.count_documents({}) == len(targets)
    finally:
        await asyncio.gather(first.shutdown(grace=5), second.shutdown(grace=5))


async def test_manual_and_scheduled_triggers_race_safely(db, scrapes, make_target, use_gateway, anthropic_api):
    gateway = use_gateway(HeldGateway(items=page()))
    now = utcnow()
    target_id = await make_target(URL, cron_enabled=True, cron_next_run=now - timedelta(minutes=1))

    manual, scheduled = await asyncio.gather(
        scrapes.trigger(target_id), scrapes.trigger_due(now), return_exceptions=True
    )

    manual_won = isinstance(manual, dict)
    assert manual_won != (scheduled == [target_id])  # exactly one of them
    gateway.release()
    await scrapes.wait_idle()
    assert len(gateway.started) == 1


async def test_claim_is_atomic_under_contention(db, make_target):
    services = [ScrapeService(db) for _ in range(5)]
    target_id = ObjectId(await make_target(URL))
    now = utcnow()

    claims = await asyncio.gather(
        *(service._claim(target_id, triggered_by="manual", now=now)
          for service in services for _ in range(20))
    )

    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    target = await db.scrape_targets.find_one({"_id": target_id})
    assert target["status"] == "running" and target["run"]["id"] == winners[0][1]


async def test_running_scrapes_never_exceed_the_configured_limit(
    db, scrapes, make_target, use_gateway, anthropic_api, app_settings
):
    assert app_settings.max_concurrent_scrapes == 2
    gateway = use_gateway(HeldGateway(items=page()))
    targets = [await make_target(f"https://{i}.example") for i in range(6)]

    result = await scrapes.trigger_all()
    assert sorted(result["started"]) == sorted(targets) and result["skipped"] == 0
    await gateway.entered.wait()
    await asyncio.sleep(0.2)  # give any over-eager run time to show itself

    # All six are claimed (nobody else can start them) but only two run.
    assert await db.scrape_targets.count_documents({"status": "running"}) == 6
    assert gateway.active == 2
    gateway.release()
    await scrapes.wait_idle()
    assert gateway.peak == 2 and len(gateway.started) == 6
    assert await db.scrape_targets.count_documents({"status": "completed"}) == 6


# ===========================================================================
# C. A restart during a scrape does not leave the target blocked
# ===========================================================================

async def test_graceful_shutdown_releases_the_target_and_stops_the_apify_run(
    db, make_target, use_gateway, anthropic_api
):
    gateway = use_gateway(HeldGateway(items=page()))
    service = ScrapeService(db)
    target_id = await make_target(URL)
    await service.trigger(target_id)
    await gateway.entered.wait()
    assert (await target_of(db, target_id))["status"] == "running"

    await service.shutdown(grace=5)

    target = await target_of(db, target_id)
    assert target["status"] == "error" and "run" not in target
    assert target["last_error"].startswith("Interrupted")
    (session,) = await sessions_of(db, target_id)
    assert session["status"] == "error" and session["error_stage"] == "interrupted"
    assert session["completed_at"] is not None
    assert gateway.aborted == ["run-1"]  # not left running (and billing) on Apify
    with pytest.raises(ShuttingDown):
        await service.trigger(target_id)

    # The "restarted" backend can scrape it straight away.
    restarted = ScrapeService(db)
    use_gateway(FakeGateway(items=page()))
    try:
        await restarted.trigger(target_id)
        await restarted.wait_idle()
    finally:
        await restarted.shutdown(grace=5)
    assert (await target_of(db, target_id))["status"] == "completed"


CHILD = """
import asyncio, os, sys
sys.path.insert(0, {backend!r})
from app.config import settings
settings.scrape_heartbeat_seconds = 0.1
settings.apify_token = "apify_api_test"
settings.anthropic_api_key = "sk-ant-test"
from app import database
from app.scraping import pipeline
from app.scraping.service import ScrapeService
from tests.fakes.gateway import HeldGateway

async def main():
    client = database.create_client({mongo_url!r})
    db = client[{db_name!r}]
    gateway = HeldGateway()          # an Apify run that never finishes
    pipeline.build_gateway = lambda token: gateway
    service = ScrapeService(db)
    await service.trigger({target_id!r})
    await gateway.entered.wait()
    print("SCRAPING", flush=True)
    await asyncio.sleep(600)

asyncio.run(main())
"""


async def test_killed_backend_does_not_leave_its_target_blocked(
    db, make_target, use_gateway, anthropic_api, app_settings
):
    """A real process is killed with SIGKILL in the middle of a scrape — no
    shutdown handler runs — and a second backend takes over."""
    target_id = await make_target(URL)
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD.format(
            backend=str(BACKEND), mongo_url=TEST_MONGO_URL, db_name=db.name, target_id=target_id
        )],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=BACKEND,
    )
    try:
        line = await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), timeout=60)
        assert line.strip() == "SCRAPING", child.stderr.read()

        app_settings.scrape_stale_after_seconds = 1.0
        survivor = ScrapeService(db)
        gateway = use_gateway(FakeGateway(items=page()))

        # While the first backend is alive its claim is respected.
        running = await target_of(db, target_id)
        assert running["status"] == "running"
        await asyncio.sleep(1.5)  # longer than the stale window: heartbeats keep it fresh
        assert await survivor.recover_stale() == []
        with pytest.raises(AlreadyRunning):
            await survivor.trigger(target_id)

        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=10)

        # Still marked running — nothing cleaned up — until the claim goes stale.
        assert (await target_of(db, target_id))["status"] == "running"
        recovered = await eventually(survivor.recover_stale, timeout=10, interval=0.1)
        assert recovered == [target_id]

        target = await target_of(db, target_id)
        assert target["status"] == "error" and "run" not in target
        assert target["last_error"].startswith("Interrupted")
        (orphan,) = await sessions_of(db, target_id)
        assert orphan["status"] == "error" and orphan["error_stage"] == "interrupted"
        assert gateway.aborted == ["run-1"]  # the abandoned Actor run was stopped

        # And the target works again.
        await survivor.trigger(target_id)
        await survivor.wait_idle()
        assert (await target_of(db, target_id))["status"] == "completed"
        assert await db.job_postings.count_documents({"target_id": target_id}) == 4
        await survivor.shutdown(grace=5)
    finally:
        if child.poll() is None:
            child.kill()
        child.stdout.close()
        child.stderr.close()


async def test_scheduler_tick_performs_the_recovery(db, scrapes, make_target, use_gateway, anthropic_api):
    """Nobody has to call recover_stale by hand: every tick does."""
    use_gateway(FakeGateway(items=page()))
    long_ago = utcnow() - timedelta(minutes=10)
    target_id = await make_target(
        URL, status="running", cron_enabled=True, cron_next_run=long_ago,
        run={"id": "dead-claim", "instance": "gone", "triggered_by": "cron",
             "claimed_at": long_ago, "heartbeat_at": long_ago},
    )
    await db.agent_sessions.insert_one(
        {"target_id": target_id, "claim_id": "dead-claim", "status": "running", "started_at": long_ago}
    )

    result = await Scheduler(scrapes, tick_seconds=3600).tick()
    await scrapes.wait_idle()

    # Recovered and, being due, started again in the same tick.
    assert result == {"recovered": [target_id], "started": [target_id]}
    first, second = await sessions_of(db, target_id)
    assert (first["status"], first["error_stage"]) == ("error", "interrupted")
    assert second["status"] == "completed"
    assert (await target_of(db, target_id))["status"] == "completed"


async def test_target_left_running_by_an_older_version_is_recovered(db, scrapes, make_target):
    """`status: running` with no claim at all — what the old code wrote."""
    target_id = await make_target(URL, status="running")
    await db.agent_sessions.insert_one({"target_id": target_id, "status": "running", "started_at": utcnow()})

    assert await scrapes.recover_stale() == [target_id]

    assert (await target_of(db, target_id))["status"] == "error"
    assert (await sessions_of(db, target_id))[0]["status"] == "error"


async def test_heartbeat_keeps_a_long_scrape_from_being_recovered(
    db, scrapes, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.scrape_heartbeat_seconds = 0.05
    app_settings.scrape_stale_after_seconds = 0.4
    gateway = use_gateway(HeldGateway(items=page()))
    other_backend = ScrapeService(db)
    target_id = await make_target(URL)
    await scrapes.trigger(target_id)

    for _ in range(12):  # 1.2s — three stale windows
        await asyncio.sleep(0.1)
        assert await other_backend.recover_stale() == []

    gateway.release()
    await scrapes.wait_idle()
    assert (await target_of(db, target_id))["status"] == "completed"


async def test_superseded_run_cannot_overwrite_its_successor(
    db, make_target, use_gateway, anthropic_api, app_settings
):
    """Run A is given up for dead and replaced by run B. When A finally
    comes back with results it must write nothing."""
    slow = use_gateway(HeldGateway(items=[ok_page(URL, "Stale Role\n\nOldCo | Nowhere | $1 | Posted 2020-01-01\n\nold\n\nx")]))
    a_service = ScrapeService(db)   # default 15s heartbeat: A will not notice in time
    target_id = await make_target(URL)
    await a_service.trigger(target_id)
    await slow.entered.wait()

    # A's claim is declared stale and released (as recovery would).
    await db.scrape_targets.update_one(
        {"_id": ObjectId(target_id)}, {"$set": {"run.heartbeat_at": utcnow() - timedelta(hours=1)}}
    )
    b_service = ScrapeService(db)
    use_gateway(FakeGateway(items=page()))
    assert await b_service.recover_stale() == [target_id]
    await b_service.trigger(target_id)
    await b_service.wait_idle()
    after_b = await target_of(db, target_id)
    assert after_b["status"] == "completed" and after_b["job_count"] == 4

    slow.release()                  # A wakes up with its stale page
    await a_service.wait_idle()

    assert await target_of(db, target_id) == after_b          # untouched by A
    titles = await db.job_postings.distinct("title", {"target_id": target_id})
    assert "Stale Role" not in titles and len(titles) == 4
    sessions = await sessions_of(db, target_id)
    assert [s["status"] for s in sessions] == ["error", "completed"]
    await asyncio.gather(a_service.shutdown(grace=5), b_service.shutdown(grace=5))


async def test_run_that_loses_its_claim_stops_itself(
    db, scrapes, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.scrape_heartbeat_seconds = 0.05
    gateway = use_gateway(HeldGateway(items=page()))
    target_id = await make_target(URL)
    await scrapes.trigger(target_id)
    await gateway.entered.wait()

    await db.scrape_targets.delete_one({"_id": ObjectId(target_id)})  # e.g. the operator deleted it

    await asyncio.wait_for(scrapes.wait_idle(), timeout=5)
    assert gateway.aborted == ["run-1"]
    assert await db.job_postings.count_documents({}) == 0


async def test_scrape_that_overruns_its_deadline_is_stopped(
    db, scrape, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.scrape_deadline_seconds = 0.2
    gateway = use_gateway(HeldGateway(items=page()))
    target_id = await make_target(URL)

    await scrape(target_id)

    target = await target_of(db, target_id)
    assert target["status"] == "error" and "run" not in target
    assert "did not finish within its 0.2s limit" in target["last_error"]
    (session,) = await sessions_of(db, target_id)
    assert session["error_stage"] == "timeout"
    assert gateway.aborted == ["run-1"]


async def test_a_crashing_pipeline_still_releases_the_target(db, scrape, make_target, monkeypatch):
    async def explode(*args, **kwargs):
        raise RuntimeError("bug in the pipeline")

    monkeypatch.setattr("app.scraping.pipeline.run_scrape", explode)
    target_id = await make_target(URL)

    await scrape(target_id)

    target = await target_of(db, target_id)
    assert target["status"] == "error" and "run" not in target


async def test_target_api_shows_run_state_without_exposing_the_claim(
    app, client, db, make_target, use_gateway, anthropic_api
):
    gateway = use_gateway(HeldGateway(items=page()))
    target_id = await make_target(URL)
    assert (await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)).status_code == 200

    listed = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert listed["status"] == "running" and "run" not in listed
    assert listed["running_trigger"] == "manual" and listed["running_since"].endswith("+00:00")

    gateway.release()
    await app.state.scrapes.wait_idle()
    listed = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert listed["status"] == "completed" and listed["running_since"] is None


async def test_manual_trigger_errors(app, client, db, make_target, app_settings, use_gateway):
    target_id = await make_target(URL)
    assert (await client.post("/api/scraper/run/not-an-id", headers=AUTH)).status_code == 400

    # Missing credentials are reported before anything is claimed.
    missing = await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)
    assert missing.status_code == 400 and "APIFY_TOKEN" in missing.json()["detail"]
    use_gateway(FakeGateway(items=page()))
    missing = await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)
    assert missing.status_code == 400 and "ANTHROPIC_API_KEY" in missing.json()["detail"]
    assert (await target_of(db, target_id))["status"] == "idle"

    app_settings.anthropic_api_key = "sk-ant-test"
    unknown = await client.post("/api/scraper/run/0123456789abcdef01234567", headers=AUTH)
    assert unknown.status_code == 404


# ===========================================================================
# D. Scheduler failure is visible in readiness and monitoring
# ===========================================================================

async def test_failing_scheduler_turns_readiness_red_and_explains_itself(app, client, monkeypatch):
    scheduler = app.state.scheduler
    assert (await client.get("/api/ready")).status_code == 200

    async def broken(now=None):
        raise RuntimeError("cannot reach the database")

    with monkeypatch.context() as broken_database:
        broken_database.setattr(app.state.scrapes, "trigger_due", broken)
        await scheduler._guarded_tick()
        await scheduler._guarded_tick()

        ready = await client.get("/api/ready")
        assert ready.status_code == 503
        assert ready.json() == {
            "status": "not_ready",
            "checks": {"mongo": "ok", "scheduler": "failing"},
        }
        # The public probe says *that* it is failing; the reason needs the token.
        assert "cannot reach" not in ready.text
        assert (await client.get("/api/monitor/system")).status_code == 401

        system = (await client.get("/api/monitor/system", headers=AUTH)).json()
        assert system["status"] == "degraded"
        assert system["scheduler"]["status"] == "failing"
        assert system["scheduler"]["consecutive_failures"] == 2
        assert system["scheduler"]["last_error"] == "RuntimeError: cannot reach the database"
        assert system["scheduler"]["last_error_at"]

    # It heals by itself once the cause is gone.
    await scheduler._guarded_tick()
    assert (await client.get("/api/ready")).status_code == 200
    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["status"] == "ok" and system["scheduler"]["consecutive_failures"] == 0


async def test_scheduler_loop_survives_failed_ticks(db, scrapes, make_target, use_gateway, anthropic_api, monkeypatch):
    use_gateway(FakeGateway(items=page()))
    real_trigger_due = scrapes.trigger_due
    attempts = 0

    async def flaky(now=None):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise ConnectionError("database unavailable")
        return await real_trigger_due(now)

    monkeypatch.setattr(scrapes, "trigger_due", flaky)
    target_id = await make_target(URL, cron_enabled=True, cron_next_run=utcnow())
    scheduler = Scheduler(scrapes, tick_seconds=0.02)
    scheduler.start()
    try:
        await eventually(lambda: scheduler.state.consecutive_failures >= 2)
        assert scheduler.health()["status"] == "failing"
        await eventually(lambda: db.job_postings.count_documents({"target_id": target_id}))
        assert scheduler.health()["status"] == "ok"
        assert attempts >= 4
    finally:
        await scheduler.stop()


async def test_stopped_scheduler_is_reported(app, client):
    await app.state.scheduler.stop()

    ready = await client.get("/api/ready")
    assert ready.status_code == 503 and ready.json()["checks"]["scheduler"] == "stopped"
    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["status"] == "degraded" and system["scheduler"]["status"] == "stopped"


async def test_scheduler_that_stops_ticking_is_reported_as_stalled(scrapes):
    scheduler = Scheduler(scrapes, tick_seconds=60)
    scheduler.start()
    try:
        await eventually(lambda: scheduler.state.last_success_at)
        assert scheduler.health()["status"] == "ok"
        scheduler.state.last_success_at = utcnow() - timedelta(minutes=10)
        assert scheduler.health()["status"] == "stalled"
    finally:
        await scheduler.stop()
    assert scheduler.health()["status"] == "stopped"


async def test_system_status_lists_what_is_running(app, client, make_target, use_gateway, anthropic_api):
    gateway = use_gateway(HeldGateway(items=page()))
    target_id = await make_target(URL, name="Acme Careers")
    await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)
    await gateway.entered.wait()

    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["mongo"] == "ok"
    assert system["scrapes"]["running"] == 1 and system["scrapes"]["max_concurrent"] == 2
    (running,) = system["scrapes"]["targets"]
    assert running["target_id"] == target_id and running["target_name"] == "Acme Careers"
    assert running["triggered_by"] == "manual" and running["since"] and running["heartbeat_at"]

    gateway.release()
    await app.state.scrapes.wait_idle()
    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["scrapes"]["running"] == 0 and system["scrapes"]["targets"] == []


async def test_startup_and_shutdown_of_the_real_app_manage_the_scheduler(db, app_settings):
    from app.main import create_app

    app_settings.mongo_url, app_settings.mongo_db = TEST_MONGO_URL, db.name
    app = create_app()
    async with app.router.lifespan_context(app):
        scheduler = app.state.scheduler
        await eventually(lambda: scheduler.state.last_success_at)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            assert (await c.get("/api/ready")).json()["checks"] == {"mongo": "ok", "scheduler": "ok"}
    assert scheduler.health()["status"] == "stopped"
