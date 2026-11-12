"""Item 6 — spending limits.

Besides the per-scrape limits (tests/test_collection.py), two rolling 24-hour
budgets stop new scrapes from starting once they are used up: pages loaded
through Apify, and requests made to Claude.
"""
import asyncio
from datetime import timedelta

import pytest
from bson import ObjectId

from app.scraping import budget
from app.scraping.service import BudgetExhausted
from app.timeutil import utcnow
from tests.conftest import AUTH
from tests.fakes.gateway import FakeGateway, HeldGateway, ok_page
from tests.helpers import eventually
from tests.test_scrape_pipeline import CAREERS_TEXT, URL


async def spent(db, *, hours_ago: float = 1, **fields):
    """A finished scrape session with this usage."""
    await db.agent_sessions.insert_one(
        {"target_id": "x", "status": "completed", "started_at": utcnow() - timedelta(hours=hours_ago), **fields}
    )


@pytest.fixture
def credentials(app_settings):
    app_settings.apify_token = "apify_api_test"
    app_settings.anthropic_api_key = "sk-ant-test"


# ---------------------------------------------------------------------------
# Adding it up
# ---------------------------------------------------------------------------

async def test_usage_adds_up_the_last_24_hours_only(db, app_settings):
    app_settings.daily_page_budget = 100
    app_settings.daily_extraction_call_budget = 50
    await spent(db, pages_loaded=10, pages_failed=2, extraction_calls=7, input_tokens=1000,
                output_tokens=200, apify_usage_usd=0.05)
    await spent(db, hours_ago=23.9, pages_loaded=5, extraction_calls=1, apify_usage_usd=0.011)
    await spent(db, hours_ago=24.1, pages_loaded=999, extraction_calls=999)  # outside the window
    await spent(db, status="error")  # a failed scrape with nothing recorded

    usage = await budget.usage_last_24h(db)

    assert usage == {
        "scrapes": 3, "pages": 17, "page_budget": 100,
        "extraction_calls": 8, "extraction_call_budget": 50,
        "input_tokens": 1000, "output_tokens": 200, "apify_usd": 0.061,
        "exhausted": False, "message": None,
    }


async def test_no_scrapes_yet_is_zero_usage(db):
    usage = await budget.usage_last_24h(db)
    assert usage["scrapes"] == usage["pages"] == usage["extraction_calls"] == 0
    assert not usage["exhausted"]


@pytest.mark.parametrize(
    "setting, used, fragment",
    [
        ("daily_page_budget", {"pages_loaded": 4, "pages_failed": 1}, "5 of 5 pages, DAILY_PAGE_BUDGET"),
        ("daily_extraction_call_budget", {"extraction_calls": 5}, "5 of 5 requests, DAILY_EXTRACTION_CALL_BUDGET"),
    ],
)
async def test_each_budget_is_exhausted_exactly_at_its_limit(db, app_settings, setting, used, fragment):
    setattr(app_settings, setting, 5)
    await spent(db, **{name: value - 1 if name != "pages_failed" else value for name, value in used.items()})
    assert not (await budget.usage_last_24h(db))["exhausted"]

    await spent(db, **{next(iter(used)): 1})
    usage = await budget.usage_last_24h(db)
    assert usage["exhausted"] and fragment in usage["message"]
    assert "24-hour window" in usage["message"]


async def test_zero_switches_a_budget_off(db, app_settings):
    app_settings.daily_page_budget = 0
    app_settings.daily_extraction_call_budget = 0
    await spent(db, pages_loaded=10**6, extraction_calls=10**6)
    assert not (await budget.usage_last_24h(db))["exhausted"]


# ---------------------------------------------------------------------------
# Enforcing it
# ---------------------------------------------------------------------------

async def test_manual_scrape_is_refused_when_the_budget_is_used_up(
    db, client, scrapes, make_target, use_gateway, anthropic_api, app_settings, credentials
):
    app_settings.daily_page_budget = 10
    gateway = use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)
    await spent(db, pages_loaded=10)

    with pytest.raises(BudgetExhausted, match="24-hour page budget is used up"):
        await scrapes.trigger(target_id)
    response = await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)
    assert response.status_code == 429
    assert "10 of 10 pages, DAILY_PAGE_BUDGET" in response.json()["detail"]
    everything = await client.post("/api/scraper/run-all", headers=AUTH)
    assert everything.status_code == 429

    # Nothing was started, claimed or spent.
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    assert target["status"] == "idle" and "run" not in target
    assert gateway.started == [] and anthropic_api.requests == []


async def test_scheduled_scrapes_wait_and_start_when_the_window_frees_budget(
    db, client, scrapes, make_target, use_gateway, anthropic_api, app_settings, credentials
):
    app_settings.daily_extraction_call_budget = 3
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    now = utcnow()
    due_at = now - timedelta(minutes=5)
    target_id = await make_target(URL, cron_enabled=True, cron_interval_minutes=60, cron_next_run=due_at)
    await db.agent_sessions.insert_one(
        {"target_id": "x", "status": "completed", "started_at": now - timedelta(hours=23), "extraction_calls": 3}
    )

    assert await scrapes.trigger_due(now) == []
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    # Still due — not pushed back by an interval, not marked as failed.
    assert target["status"] == "idle" and target["cron_next_run"] == due_at
    assert scrapes.budget_blocked

    # The operator can see why nothing is happening.
    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["usage"]["exhausted"] is True
    assert "DAILY_EXTRACTION_CALL_BUDGET" in system["usage"]["message"]
    assert system["usage"]["extraction_calls"] == 3 and system["usage"]["extraction_call_budget"] == 3

    # Time passes, and the old scrape leaves the window.
    await db.agent_sessions.update_one(
        {"target_id": "x"}, {"$set": {"started_at": utcnow() - timedelta(hours=24, minutes=1)}}
    )
    assert await scrapes.trigger_due() == [target_id]
    await scrapes.wait_idle()
    assert not scrapes.budget_blocked
    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["status"] == "completed" and session["triggered_by"] == "cron"


async def test_a_queued_scrape_rechecks_the_budget_when_its_turn_comes(
    db, scrapes, make_target, use_gateway, anthropic_api, app_settings, credentials
):
    """Run-all starts everything at once, but scrapes run a few at a time. One
    that reaches the front after the budget ran out must not spend anything."""
    app_settings.daily_page_budget = 1
    gateway = use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    first = await make_target("https://one.example.com/jobs", name="One")
    second = await make_target("https://two.example.com/jobs", name="Two")

    # Both are triggered while there is still budget...
    scrapes._slots = asyncio.Semaphore(1)  # one at a time, to make the order certain
    await scrapes.trigger(first)
    await scrapes.trigger(second)
    await scrapes.wait_idle()

    # ...the first uses it up, so the second never calls Apify.
    assert len(gateway.started) == 1
    sessions = {s["target_name"]: s async for s in db.agent_sessions.find({})}
    assert sessions["One"]["status"] == "completed" and sessions["One"]["pages_loaded"] == 1
    blocked = sessions["Two"]
    assert blocked["status"] == "error" and blocked["error_stage"] == "budget"
    assert blocked["error"].startswith("Not started: The 24-hour page budget is used up (1 of 1 pages")
    target = await db.scrape_targets.find_one({"_id": ObjectId(second)})
    assert target["status"] == "error" and "run" not in target
    assert target["last_error"] == blocked["error"]


async def test_a_failed_scrape_counts_towards_the_budget(
    db, scrapes, scrape, make_target, use_gateway, anthropic_api, app_settings, credentials
):
    from tests.fakes.anthropic_api import error_reply

    app_settings.daily_page_budget = 1
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    anthropic_api.script(error_reply(401, "authentication_error", "invalid x-api-key"))
    target_id = await make_target(URL)

    await scrape(target_id)

    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["status"] == "error" and session["pages_loaded"] == 1
    usage = await scrapes.usage_last_24h()
    assert usage["pages"] == 1 and usage["extraction_calls"] == 1 and usage["exhausted"]
    with pytest.raises(BudgetExhausted):
        await scrapes.trigger(target_id)


async def test_a_running_scrape_is_not_cut_off_by_the_budget(
    db, scrapes, make_target, use_gateway, anthropic_api, app_settings, credentials
):
    app_settings.daily_page_budget = 5
    gateway = use_gateway(HeldGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)
    await scrapes.trigger(target_id)
    await gateway.entered.wait()

    await spent(db, pages_loaded=50)  # the budget runs out while it is under way
    gateway.release()
    await scrapes.wait_idle()

    session = await eventually(lambda: db.agent_sessions.find_one({"target_id": target_id}))
    assert session["status"] == "completed" and session["jobs_found"] == 4
