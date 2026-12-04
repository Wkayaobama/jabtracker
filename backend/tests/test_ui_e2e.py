"""The operator's path through the real UI, end to end.

A browser drives the production build of the frontend against the real
backend: unlock with the API token, add a job board, press Scan, and watch
the postings arrive. Behind the backend, Apify and Anthropic are the local
stand-ins used elsewhere in the suite (the Actor run still loads the fixture
board in a real Chromium and runs the app's page function).

Needs the frontend build:  (cd frontend && npm ci && npm run build)
Without it these tests are skipped — unless REQUIRE_UI_TESTS=1, as in CI,
where a missing build is an error.
"""
import os

import pytest
from playwright.async_api import async_playwright, expect

from tests.conftest import API_TOKEN, TEST_MONGO_URL
from tests.fakes.job_site import BOARD_JOBS, JOBS, full_description
from tests.fakes.live_site import FRONTEND_DIST, LiveSite

pytestmark = [pytest.mark.browser, pytest.mark.ui]


@pytest.fixture
def live_site(db, app_settings):
    if not (FRONTEND_DIST / "index.html").exists():
        message = f"frontend is not built ({FRONTEND_DIST} missing): run `npm ci && npm run build` in frontend/"
        if os.environ.get("REQUIRE_UI_TESTS") == "1":
            pytest.fail(message, pytrace=False)
        pytest.skip(message)
    app_settings.mongo_url, app_settings.mongo_db = TEST_MONGO_URL, db.name
    app_settings.scheduler_tick_seconds = 0.5
    site = LiveSite().start()
    try:
        yield site
    finally:
        site.stop()


@pytest.fixture
async def page(live_site):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()
        page.set_default_timeout(15_000)
        page.failed_api_calls = []
        page.on(
            "response",
            lambda r: page.failed_api_calls.append(f"{r.status} {r.request.method} {r.url}")
            if "/api/" in r.url and r.status >= 400 else None,
        )
        try:
            yield page
        finally:
            await browser.close()


async def unlock(page, live_site):
    await page.goto(live_site.url)
    await expect(page.get_by_text("API token required")).to_be_visible()
    await page.fill("#api-token", API_TOKEN)
    await page.get_by_role("button", name="Unlock").click()
    await expect(page.get_by_text("Job Intelligence Feed")).to_be_visible()


def tab(page, name):
    return page.locator("nav").get_by_role("button", name=name)


async def test_nothing_is_shown_or_requested_without_the_token(page, live_site):
    requests = []
    page.on("request", lambda r: requests.append(r.url) if "/api/" in r.url else None)

    await page.goto(live_site.url)
    await expect(page.get_by_text("API token required")).to_be_visible()
    assert requests == []

    await page.fill("#api-token", "not-the-token-0123456789")
    await page.get_by_role("button", name="Unlock").click()
    await expect(page.get_by_text("That token was not accepted.")).to_be_visible()
    await expect(page.get_by_text("Job Intelligence Feed")).to_have_count(0)


async def test_operator_collects_jobs_from_a_board_through_the_ui(
    page, live_site, db, job_site, apify_platform, anthropic_api
):
    apify_platform.execute_runs_in_browser()
    board_url = job_site.url("/careers")
    await unlock(page, live_site)

    # --- add the job board ---------------------------------------------------
    await tab(page, "URL Manager").click()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Fixture Board")
    await page.fill("#f-url", board_url)
    await page.get_by_role("button", name="Add Target").click()
    card = page.locator("div.rounded-xl", has_text="Fixture Board").last
    await expect(card.get_by_text("Idle")).to_be_visible()

    # --- scan it ---------------------------------------------------------------
    await card.get_by_title("Scan now").click()
    await expect(card.get_by_text("Done")).to_be_visible(timeout=60_000)
    await expect(card.get_by_text(f"{len(JOBS)} jobs")).to_be_visible()

    # --- the postings are in the feed --------------------------------------------
    await tab(page, "Job Feed").click()
    for job in JOBS:
        posting = page.locator("div.rounded-xl", has=page.get_by_role("heading", name=job.title))
        await expect(posting).to_be_visible()
        await expect(posting.get_by_text(job.company, exact=True)).to_be_visible()
        await expect(posting.get_by_text(job.location, exact=True)).to_be_visible()
        await expect(posting.get_by_text(job.summary)).to_be_visible()
    await expect(page.get_by_text(f"Showing {len(JOBS)} of {len(JOBS)} jobs")).to_be_visible()

    # --- the run is in the session log ---------------------------------------------
    await tab(page, "Sessions").click()
    session = page.locator("div.rounded-xl", has_text="Fixture Board").first
    await expect(session.get_by_text("Completed")).to_be_visible()
    await expect(session.get_by_text(f"+{len(JOBS)} new")).to_be_visible()
    await expect(session.get_by_text("Manual")).to_be_visible()

    # --- and the system reports itself healthy ----------------------------------------
    await tab(page, "Monitor").click()
    await expect(page.get_by_text("Scheduler: ok")).to_be_visible()
    await expect(page.get_by_text("Database: ok")).to_be_visible()

    assert page.failed_api_calls == []
    assert await db.job_postings.count_documents({}) == len(JOBS)


async def test_failed_scan_is_shown_to_the_operator_with_its_reason(
    page, live_site, job_site, apify_platform, anthropic_api
):
    apify_platform.execute_runs_in_browser()
    await unlock(page, live_site)

    await tab(page, "URL Manager").click()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Blocked Board")
    await page.fill("#f-url", job_site.url("/forbidden"))
    await page.get_by_role("button", name="Add Target").click()
    card = page.locator("div.rounded-xl", has_text="Blocked Board").last

    await card.get_by_title("Scan now").click()
    await expect(card.get_by_text("Error", exact=True)).to_be_visible(timeout=60_000)
    await expect(card.get_by_text("could not process any page")).to_be_visible()

    await tab(page, "Sessions").click()
    session = page.locator("div.rounded-xl", has_text="Blocked Board").first
    await session.click()  # expand the row for the full error
    await expect(session.locator("p.whitespace-pre-wrap")).to_contain_text("403")
    await expect(session.get_by_role("link", name="Open in Apify console")).to_be_visible()


async def test_paginated_board_with_limits_through_the_ui(
    page, live_site, db, job_site, apify_platform, anthropic_api
):
    """The operator declares the board paginated, with posting pages, and sets
    limits low enough to be reached: the UI must say the result is partial,
    and why, rather than "Done"."""
    apify_platform.execute_runs_in_browser()
    await unlock(page, live_site)

    await tab(page, "URL Manager").click()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Northwind")
    await page.fill("#f-url", job_site.url("/jobs?page=1"))
    await page.get_by_role("radio", name="Paginated listing").click()
    await page.fill("#f-max-pages", "2")
    await page.fill("#f-pattern", job_site.url("/jobs/*"))
    await page.fill("#f-max-detail", "3")
    await page.get_by_role("button", name="Add Target").click()

    card = page.locator("div.rounded-xl", has_text="Northwind").last
    await expect(card.get_by_text("Paginated listing, up to 2 pages · opens up to 3 posting pages")).to_be_visible()
    stored = await db.scrape_targets.find_one({"name": "Northwind"})
    assert (stored["target_type"], stored["max_pages"], stored["max_detail_pages"]) == ("paginated", 2, 3)

    await card.get_by_title("Scan now").click()
    await expect(card.get_by_text("Partial", exact=True)).to_be_visible(timeout=90_000)
    await expect(card.get_by_text("Partial result: Stopped after 2 listing page(s)")).to_be_visible()
    await expect(card.get_by_text("8 jobs")).to_be_visible()

    # The session explains everything that was left out.
    await tab(page, "Sessions").click()
    session = page.locator("div.rounded-xl", has_text="Northwind").first
    await expect(session.get_by_text("Partial", exact=True)).to_be_visible()
    await expect(session.get_by_text("+8 new")).to_be_visible()
    await session.click()
    await expect(session.get_by_text("Incomplete — what was left out")).to_be_visible()
    reasons = session.locator("li")
    await expect(
        reasons.filter(has_text=f"the listing continues at {job_site.url('/jobs?page=3')}")
    ).to_be_visible()
    await expect(reasons.filter(has_text="5 more matching link(s) were not opened")).to_be_visible()
    await expect(session.get_by_text("Pages read (5)")).to_be_visible()

    # Postings link to their own pages, and say where they were read from.
    await tab(page, "Job Feed").click()
    first = BOARD_JOBS[0]
    posting = page.locator("div.rounded-xl", has=page.get_by_role("heading", name=first.title))
    await expect(posting.get_by_text(full_description(first)[:60])).to_be_visible()
    open_link = posting.locator(f'a[href="{job_site.url(f"/jobs/{first.id}")}"]')
    await expect(open_link.first).to_be_visible()
    await expect(posting.get_by_role("link", name="Northwind")).to_have_attribute(
        "href", job_site.url(f"/jobs/{first.id}")
    )

    # The monitor shows what the scan used.
    await tab(page, "Monitor").click()
    await expect(page.get_by_text("Last 24 hours: 5 of 2000 pages loaded")).to_be_visible()

    assert page.failed_api_calls == []


async def test_changes_and_closed_postings_are_visible_in_the_ui(
    page, live_site, db, job_site, apify_platform, anthropic_api
):
    """Scan, let the board change, scan twice more: the feed must show the
    new salary with its history, and the closed posting as no longer listed
    — not as a duplicate, and not silently dropped."""
    from dataclasses import replace

    apify_platform.execute_runs_in_browser()
    backend, designer, sales, sre = JOBS
    board, original = job_site.board, job_site.board.jobs
    await unlock(page, live_site)
    await tab(page, "URL Manager").click()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Fixture Board")
    await page.fill("#f-url", job_site.url("/careers"))
    await page.get_by_role("button", name="Add Target").click()
    card = page.locator("div.rounded-xl", has_text="Fixture Board").last

    async def scan(expected_scans: int):
        await card.get_by_title("Scan now").click()
        await expect(card.get_by_text(f"{expected_scans} scans total")).to_be_visible(timeout=60_000)

    try:
        await scan(1)
        board.jobs = (replace(backend, salary="€90k–€110k"), designer, sre)   # sales closes
        await scan(2)
        await scan(3)
    finally:
        board.jobs = original

    await expect(card.get_by_text("3 jobs (+1 no longer listed)")).to_be_visible()

    # --- the feed: open postings by default -------------------------------------
    await tab(page, "Job Feed").click()
    await expect(page.get_by_role("tab", name="Open 3")).to_have_attribute("aria-selected", "true")
    await expect(page.get_by_text("Showing 3 of 3 jobs")).to_be_visible()
    await expect(page.get_by_role("heading", name=sales.title)).to_have_count(0)

    updated = page.locator("div.rounded-xl", has=page.get_by_role("heading", name=backend.title))
    await expect(updated.get_by_text("€90k–€110k", exact=True)).to_be_visible()
    await expect(updated.get_by_text("Updated", exact=False).first).to_be_visible()
    await updated.get_by_text("History (1)").click()
    await expect(updated.get_by_text("Salary: €80k–€100k → €90k–€110k")).to_be_visible()

    # --- the closed posting is kept, and labelled ----------------------------------
    await page.get_by_role("tab", name="No longer listed 1").click()
    closed = page.locator("div.rounded-xl", has=page.get_by_role("heading", name=sales.title))
    await expect(closed).to_be_visible()
    await expect(closed.get_by_text("No longer listed", exact=True)).to_be_visible()
    await expect(page.get_by_text("Showing 1 of 1 job")).to_be_visible()
    await page.get_by_role("tab", name="All 4").click()
    await expect(page.get_by_text("Showing 4 of 4 jobs")).to_be_visible()

    # --- the session log says what each run did to the records -----------------------
    await tab(page, "Sessions").click()
    latest = page.locator("div.rounded-xl", has_text="Fixture Board").first
    await expect(latest.get_by_text("1 no longer listed")).to_be_visible()
    await latest.click()
    await expect(latest.get_by_text("1 not on the board this time, 1 now marked inactive")).to_be_visible()

    assert page.failed_api_calls == []
    assert await db.job_postings.count_documents({}) == 4


async def test_a_bad_posting_pattern_is_refused_in_the_form(page, live_site, db, job_site):
    await unlock(page, live_site)
    await tab(page, "URL Manager").click()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Typo Board")
    await page.fill("#f-url", job_site.url("/careers"))
    await page.fill("#f-pattern", "/jobs/*")
    await page.get_by_role("button", name="Add Target").click()

    await expect(page.get_by_text("The posting URL pattern must be a full URL glob")).to_be_visible()
    assert await db.scrape_targets.count_documents({}) == 0


async def test_scheduled_target_is_scanned_without_any_click(
    page, live_site, db, job_site, apify_platform, anthropic_api
):
    from datetime import timedelta

    from app.timeutil import utcnow

    apify_platform.execute_runs_in_browser()
    await db.scrape_targets.insert_one(
        {"url": job_site.url("/careers"), "name": "Scheduled Board", "active": True,
         "description": "", "goal": "", "status": "idle", "scrape_count": 0, "job_count": 0,
         "cron_enabled": True, "cron_interval_minutes": 60,
         "cron_next_run": utcnow() - timedelta(minutes=1), "created_at": utcnow()}
    )
    await unlock(page, live_site)

    await tab(page, "Sessions").click()
    session = page.locator("div.rounded-xl", has_text="Scheduled Board").first
    await expect(session.get_by_text("Completed")).to_be_visible(timeout=60_000)
    await expect(session.get_by_text("Scheduled", exact=True)).to_be_visible()

    await tab(page, "Job Feed").click()
    await expect(page.get_by_role("heading", name=JOBS[0].title)).to_be_visible()


async def test_missing_keys_are_explained_in_the_ui_and_scans_wait_for_them(
    page, live_site, db, job_site, app_settings
):
    """A fresh installation without its keys: every page says what is missing
    and what to do, the Scan button cannot be pressed, and saving the Apify
    token on the Secrets page is enough to clear that part."""
    app_settings.apify_token = ""
    app_settings.anthropic_api_key = ""
    await unlock(page, live_site)

    banner = page.get_by_role("alert")
    await expect(banner.get_by_text("Setup is not finished — scans cannot run yet")).to_be_visible()
    await expect(banner.get_by_text("ANTHROPIC_API_KEY", exact=True)).to_be_visible()
    await expect(banner.get_by_text("APIFY_TOKEN", exact=True)).to_be_visible()
    await expect(banner.get_by_text("console.apify.com", exact=False)).to_be_visible()

    # The banner is on every page, and Scan is not available.
    await tab(page, "URL Manager").click()
    await expect(banner).to_be_visible()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Board")
    await page.fill("#f-url", job_site.url("/careers"))
    await page.get_by_role("button", name="Add Target").click()
    card = page.locator("div.rounded-xl", has_text="Board").last
    await expect(card.get_by_title("Scan now")).to_be_disabled()
    # The control that did nothing is gone.
    await expect(page.get_by_text("Revoke All Keys")).to_have_count(0)

    # Supplying the Apify token on the Secrets page removes it from the list...
    await tab(page, "Secrets").click()
    await page.fill("#s-value", "apify_api_from_the_secrets_page")
    await page.get_by_role("button", name="Save").click()
    await expect(banner.get_by_text("APIFY_TOKEN", exact=True)).to_have_count(0, timeout=30_000)
    # ...and the Anthropic key, which lives in .env, is still asked for.
    await expect(banner.get_by_text("ANTHROPIC_API_KEY", exact=True)).to_be_visible()

    app_settings.anthropic_api_key = "sk-ant-test"      # the operator edits .env and restarts
    await expect(banner).to_have_count(0, timeout=30_000)
    await tab(page, "URL Manager").click()
    await expect(card.get_by_title("Scan now")).to_be_enabled()


async def test_the_overall_goal_set_in_the_ui_is_in_the_prompt_of_the_next_scan(
    page, live_site, db, job_site, apify_platform, anthropic_api
):
    apify_platform.execute_runs_in_browser()
    await unlock(page, live_site)

    await tab(page, "Agent Config").click()
    await page.fill("#agent-goal", "Find roles that allow remote work")
    await page.get_by_role("button", name="Save").first.click()
    await expect(page.get_by_text("Added to the prompt of every scan")).to_be_visible()

    await tab(page, "URL Manager").click()
    await page.get_by_role("button", name="Add URL").click()
    await page.fill("#f-name", "Fixture Board")
    await page.fill("#f-url", job_site.url("/careers"))
    await page.get_by_role("button", name="Add Target").click()
    card = page.locator("div.rounded-xl", has_text="Fixture Board").last
    await card.get_by_title("Scan now").click()
    await expect(card.get_by_text("Done")).to_be_visible(timeout=60_000)

    # What the model was sent, and what the session shows the operator.
    assert "Overall goal: Find roles that allow remote work" in anthropic_api.last_request["system"]
    await tab(page, "Sessions").click()
    session = page.locator("div.rounded-xl", has_text="Fixture Board").first
    await session.click()
    await expect(session.locator("pre")).to_contain_text("Overall goal: Find roles that allow remote work")


async def test_secrets_are_write_only_in_the_ui(page, live_site, db):
    await unlock(page, live_site)
    await tab(page, "Secrets").click()
    # Only names the app reads are offered.
    await expect(page.locator("#s-name option")).to_have_text(["APIFY_TOKEN"])
    await page.select_option("#s-name", "APIFY_TOKEN")
    await page.fill("#s-value", "apify_api_VALUE_THAT_MUST_NOT_REAPPEAR")
    await page.get_by_role("button", name="Save").click()

    row = page.locator("div.rounded-xl", has_text="APIFY_TOKEN").last
    await expect(row.get_by_text("••••••••")).to_be_visible()
    assert "VALUE_THAT_MUST_NOT_REAPPEAR" not in await page.content()
    await expect(page.get_by_title("Reveal value")).to_have_count(0)

    await page.locator('button[aria-label="Lock"]').click()
    await expect(page.get_by_text("API token required")).to_be_visible()
    assert await page.evaluate("sessionStorage.length + localStorage.length") == 0
