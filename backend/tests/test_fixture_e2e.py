"""Item 3 — a controlled fixture produces the expected job records.

Nothing here is stubbed below the network: the app's real pipeline uses the
real Apify SDK against a local Apify API, which loads the fixture job board
in a real Chromium and runs the page function the app sent. The only
stand-in for intelligence is the fake model, which parses the fixture's own
card format. The result is then read back through the HTTP API the UI uses.
"""
import pytest
from bson import ObjectId

from app.scraping import pipeline
from tests.conftest import AUTH
from tests.fakes.job_site import DECOY_HIDDEN, DECOY_SCRIPT, JOBS

pytestmark = pytest.mark.browser


async def test_fixture_board_is_collected_end_to_end(
    db, client, make_target, apify_platform, anthropic_api, job_site
):
    apify_platform.execute_runs_in_browser()
    url = job_site.url("/careers")
    target_id = await make_target(url, name="Fixture Board")

    await pipeline.run_scrape(db, target_id, max_pages=3, triggered_by="manual")

    # --- the run itself -----------------------------------------------------
    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["status"] == "completed", session.get("error")
    assert session["apify_run_status"] == "SUCCEEDED"
    assert session["pages_loaded"] == 1 and session["pages_failed"] == 0
    assert session["jobs_found"] == len(JOBS) and session["new_jobs"] == len(JOBS)
    assert session["jobs_rejected"] == 0

    # The Actor received the app's page function and real limits.
    sent = apify_platform.last_input
    assert sent["maxPagesPerCrawl"] == 3 and sent["startUrls"] == [{"url": url}]
    assert "async function pageFunction(context)" in sent["pageFunction"]

    # The model saw rendered text only — no hidden or script content.
    page_text = anthropic_api.last_request["messages"][0]["content"]
    assert DECOY_HIDDEN not in page_text and DECOY_SCRIPT not in page_text

    # --- what the UI will show ------------------------------------------------
    listing = (await client.get("/api/jobs?limit=50", headers=AUTH)).json()
    assert listing["total"] == len(JOBS)
    by_title = {job["title"]: job for job in listing["jobs"]}
    assert set(by_title) == {job.title for job in JOBS}
    for expected in JOBS:
        stored = by_title[expected.title]
        assert stored["company"] == expected.company
        assert stored["location"] == expected.location
        assert stored["salary_range"] == expected.salary
        assert stored["posted_at"] == expected.posted
        assert stored["description"] == expected.summary
        assert stored["tags"] == list(expected.tags)
        assert stored["category"] == expected.category
        assert stored["target_name"] == "Fixture Board" and stored["target_url"] == url

    targets = (await client.get("/api/targets", headers=AUTH)).json()
    assert targets[0]["status"] == "completed" and targets[0]["job_count"] == len(JOBS)
    sessions = (await client.get("/api/sessions", headers=AUTH)).json()["sessions"]
    assert sessions[0]["status"] == "completed" and sessions[0]["new_jobs"] == len(JOBS)


@pytest.mark.parametrize(
    "path, fragments",
    [
        ("/forbidden", ["could not process any page", "403"]),
        ("/missing", ["could not process any page", "HTTP 404"]),
        ("/blank", ["no readable text"]),
    ],
)
async def test_pages_that_cannot_be_read_fail_clearly_end_to_end(
    db, make_target, apify_platform, anthropic_api, job_site, path, fragments
):
    apify_platform.execute_runs_in_browser()
    target_id = await make_target(job_site.url(path))

    await pipeline.run_scrape(db, target_id)

    session = await db.agent_sessions.find_one({"target_id": target_id})
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    assert session["status"] == "error" and target["status"] == "error"
    # The Actor run itself "succeeded" — the failure is in what it returned.
    assert session["apify_run_status"] == "SUCCEEDED"
    for fragment in fragments:
        assert fragment in session["error"]
    assert await db.job_postings.count_documents({}) == 0
    assert anthropic_api.requests == []


async def test_reintroducing_the_original_page_function_fails_end_to_end(
    db, make_target, apify_platform, anthropic_api, job_site, monkeypatch
):
    """With the shipped bug put back, the scrape must end in an error that
    names the cause — not in an empty success."""
    from app.scraping import apify_gateway
    from tests.test_page_function import ORIGINAL_BROKEN_PAGE_FUNCTION

    monkeypatch.setattr(apify_gateway, "PAGE_FUNCTION", ORIGINAL_BROKEN_PAGE_FUNCTION)
    apify_platform.execute_runs_in_browser()
    target_id = await make_target(job_site.url("/careers"))

    await pipeline.run_scrape(db, target_id)

    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["status"] == "error"
    assert "$ is not a function" in session["error"]
    assert await db.job_postings.count_documents({}) == 0
