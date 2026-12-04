"""Item 7, end to end: a board that changes between scans is tracked
correctly — through the app's real page function in a browser, the real
Apify and Anthropic SDKs against local stand-ins, MongoDB, and the HTTP API
the UI reads.
"""
from dataclasses import replace

import pytest

from tests.conftest import AUTH
from tests.fakes.job_site import JOBS, Job

pytestmark = pytest.mark.browser

NEW_JOB = Job("1005", "Data Analyst", "Globex", "Lyon, France", "€50k–€60k", "2026-11-12",
              "Turn sales data into decisions.", ("SQL", "dbt"), "Other")
# Same title, company and location as an existing posting — a second opening.
TWIN = replace(JOBS[0], id="1006", salary="€85k–€105k", summary="A second seat on the payments team.")


@pytest.fixture
def changing_board(job_site):
    board = job_site.board
    original = board.jobs
    try:
        yield board
    finally:
        board.jobs = original
        board.broken_paths.clear()


async def jobs_by_url(client):
    listing = (await client.get("/api/jobs?limit=100", headers=AUTH)).json()
    return {job["url"].rsplit("/", 1)[-1]: job for job in listing["jobs"]}


async def last_session(client):
    return (await client.get("/api/sessions?limit=1", headers=AUTH)).json()["sessions"][0]


async def test_a_changing_board_is_tracked_end_to_end(
    db, client, scrape, make_target, apify_platform, anthropic_api, job_site, changing_board
):
    apify_platform.execute_runs_in_browser()
    backend, designer, sales, sre = JOBS
    target_id = await make_target(job_site.url("/careers"), name="Fixture Board")

    # --- scan 1: the board as it is ------------------------------------------------
    await scrape(target_id)
    first = await jobs_by_url(client)
    assert sorted(first) == ["1001", "1002", "1003", "1004"]
    assert all(job["active"] and job["changes"] == [] for job in first.values())

    # --- the board changes ------------------------------------------------------------
    # The sales posting closes, the backend one gets a new salary, an analyst
    # role opens, and a second opening with the backend role's exact title appears.
    changing_board.jobs = (replace(backend, salary="€90k–€110k"), designer, sre, NEW_JOB, TWIN)

    await scrape(target_id)
    second, session = await jobs_by_url(client), await last_session(client)
    assert session["status"] == "completed" and session["inactive_check"] == "done"
    assert (session["jobs_found"], session["new_jobs"], session["jobs_updated"]) == (5, 2, 1)
    assert (session["jobs_missed"], session["jobs_deactivated"]) == (1, 0)
    assert len(second) == 6                                   # nothing lost, nothing doubled

    # Changed details are updated, with the history.
    assert second["1001"]["salary_range"] == "€90k–€110k"
    assert [(c["field"], c["old"], c["new"]) for c in second["1001"]["changes"]] == [
        ("salary_range", "€80k–€100k", "€90k–€110k")
    ]
    assert second["1001"]["id"] == first["1001"]["id"]
    assert second["1001"]["first_seen_at"] == first["1001"]["first_seen_at"]
    assert second["1001"]["last_seen_at"] > first["1001"]["last_seen_at"]

    # Two same-title roles at one company are two records.
    assert second["1006"]["title"] == second["1001"]["title"] == backend.title
    assert second["1006"]["company"] == second["1001"]["company"]
    assert second["1006"]["id"] != second["1001"]["id"]
    assert second["1006"]["salary_range"] == "€85k–€105k"

    # The unchanged ones are untouched; the closed one is missed once, still active.
    assert second["1002"]["changes"] == [] and second["1004"]["changes"] == []
    assert second["1003"]["active"] is True
    assert second["1003"]["last_seen_at"] == first["1003"]["last_seen_at"]

    # --- scan 3: a posting's page... the whole board fails to load ----------------------
    changing_board.broken_paths.add("/careers")
    await scrape(target_id)
    changing_board.broken_paths.clear()
    failed, session = await jobs_by_url(client), await last_session(client)
    assert session["status"] == "error"
    assert all(job["active"] for job in failed.values())      # a failed scan proves nothing
    assert failed["1003"]["last_seen_at"] == first["1003"]["last_seen_at"]

    # --- scan 4: complete again, sales still gone → inactive -----------------------------
    await scrape(target_id)
    fourth, session = await jobs_by_url(client), await last_session(client)
    assert (session["new_jobs"], session["jobs_updated"], session["jobs_deactivated"]) == (0, 0, 1)
    assert len(fourth) == 6
    assert fourth["1003"]["active"] is False and fourth["1003"]["inactive_since"]
    assert all(fourth[key]["active"] for key in ("1001", "1002", "1004", "1005", "1006"))

    active = (await client.get("/api/jobs?status=active", headers=AUTH)).json()
    assert active["total"] == 5
    target = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert (target["job_count"], target["inactive_job_count"], target["scrape_count"]) == (5, 1, 3)

    # --- scan 5: it is posted again → the same record, active ----------------------------
    changing_board.jobs = (*changing_board.jobs, sales)
    await scrape(target_id)
    fifth, session = await jobs_by_url(client), await last_session(client)
    assert session["jobs_reactivated"] == 1 and session["new_jobs"] == 0
    assert fifth["1003"]["active"] is True and fifth["1003"]["id"] == first["1003"]["id"]
    assert [c["new"] for c in fifth["1003"]["changes"] if c["field"] == "active"] == [False, True]
    assert await db.job_postings.count_documents({}) == 6


async def test_partial_scans_of_a_real_board_deactivate_nothing_end_to_end(
    db, client, scrape, make_target, apify_platform, anthropic_api, job_site
):
    """A paginated board scanned with a page limit below its length: the
    postings on the pages that were not reached must stay active."""
    apify_platform.execute_runs_in_browser()
    target_id = await make_target(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10)
    await scrape(target_id)
    assert (await client.get("/api/jobs?status=active", headers=AUTH)).json()["total"] == 12

    from bson import ObjectId

    await db.scrape_targets.update_one({"_id": ObjectId(target_id)}, {"$set": {"max_pages": 1}})
    for _ in range(3):
        await scrape(target_id)
        session = await last_session(client)
        assert session["status"] == "partial" and session["inactive_check"] == "skipped_partial"
        assert session["jobs_found"] == 4

    listing = (await client.get("/api/jobs?limit=100", headers=AUTH)).json()
    assert listing["total"] == 12
    assert all(job["active"] for job in listing["jobs"])
    assert sorted(job["seen_count"] for job in listing["jobs"]) == [1] * 8 + [4] * 4
