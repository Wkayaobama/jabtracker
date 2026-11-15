"""The app with real Claude — on the cheapest model, without Apify.

Where the line is
    Playwright assertions decide pass or fail. They are deterministic.
    Claude does two different things here, and neither decides a test:
      * as part of the app, it reads the fetched pages (that is the product);
        what it returned is then checked by assertions against known answers;
      * as a reviewer, it looks at a page and says whether a person should —
        used only where an assertion cannot do the job. Whatever it does not
        clear goes on the review list.

The fetch stage is local Chromium running the app's own page function: live
against the fixture board, and replayed from tests/live/captures/ for the
real boards (fetched the same way, earlier).

Every test here needs the ``claude`` fixture and is skipped without a key.
Part 1 is the app working; part 2 is the app pointed at boards that are
broken in ways assertions do and do not catch.
"""
import json
from dataclasses import replace

import httpx
import pytest
from bson import ObjectId
from playwright.async_api import expect

from tests.conftest import AUTH
from tests.fakes.apify_platform import ScriptedRun
from tests.fakes.job_site import BOARD_JOBS, JOBS, LONG_JOBS, Job, full_description
from tests.live import models
from tests.live.measure import links_of, norm, perfect_reader, score
from tests.test_ui_e2e import live_site, page, tab, unlock  # noqa: F401  (fixtures and helpers)

pytestmark = [pytest.mark.browser, pytest.mark.timeout(900)]

SCAN_TIMEOUT_MS = 300_000


async def last_session(db, target_id: str) -> dict:
    return await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])


def record_usage(notes, claude, mark: int) -> None:
    calls = claude.calls_since(mark)
    notes.metric("claude_calls", len(calls))
    notes.metric("tokens_in", sum(c.input_tokens for c in calls))
    notes.metric("tokens_out", sum(c.output_tokens for c in calls))
    notes.metric("cost", models.usd(sum(c.cost_usd or 0 for c in calls)))
    if calls:
        notes.metric("slowest_call_s", round(max(c.latency_ms for c in calls) / 1000, 1))


def assert_stated_fields(stored: dict, expected: Job) -> None:
    """What the page states verbatim must come back verbatim."""
    assert norm(stored["title"]) == norm(expected.title)
    assert norm(stored["company"]) == norm(expected.company)
    assert norm(stored["location"]) == norm(expected.location)
    assert norm(stored["salary_range"]) == norm(expected.salary)
    assert norm(stored["posted_at"]) == norm(expected.posted)


async def add_target_and_scan(ui_page, site, name: str, url: str):
    """The operator's path: unlock, add the board, press Scan. Returns the target's card."""
    await unlock(ui_page, site)
    await tab(ui_page, "URL Manager").click()
    await ui_page.get_by_role("button", name="Add URL").click()
    await ui_page.fill("#f-name", name)
    await ui_page.fill("#f-url", url)
    await ui_page.get_by_role("button", name="Add Target").click()
    card = ui_page.locator("div.rounded-xl", has_text=name).last
    await card.get_by_title("Scan now").click()
    return card


# ---------------------------------------------------------------------------
# The key and the model
# ---------------------------------------------------------------------------

async def test_the_key_works_and_the_cheapest_model_is_available(claude, notes):
    """Before anything is spent: the key is accepted and the chosen model exists for it."""
    if claude.dry_run:
        pytest.skip("dry run: no key is used")
    async with httpx.AsyncClient(timeout=30) as http:
        response = await http.get(
            f"{models.API_URL}/v1/models?limit=100",
            headers={"x-api-key": models.api_key(), "anthropic-version": "2023-06-01"},
        )
    assert response.status_code == 200, f"the Anthropic API answered {response.status_code}: {response.text[:200]}"
    available = [entry["id"] for entry in response.json()["data"]]
    notes.metric("models_available_to_this_key", len(available))
    notes.note("model", f"{claude.model} — cheapest by list price; app default is {models.APP_DEFAULT}")
    assert claude.model in available, f"{claude.model} is not available to this key; available: {available}"


# ---------------------------------------------------------------------------
# Part 1 — the app, working
# ---------------------------------------------------------------------------

async def test_operator_collects_a_board_through_the_ui(
    page, live_site, db, job_site, apify_platform, claude, notes  # noqa: F811
):
    """Unlock, add a board, press Scan: Claude's reading ends up in the feed, exactly."""
    apify_platform.execute_runs_in_browser()
    mark = claude.mark()
    card = await add_target_and_scan(page, live_site, "Fixture Board", job_site.url("/careers"))
    await expect(card.get_by_text("Done")).to_be_visible(timeout=SCAN_TIMEOUT_MS)
    record_usage(notes, claude, mark)

    # --- assertions decide ---------------------------------------------------
    stored = {job["url"]: job async for job in db.job_postings.find({})}
    assert len(stored) == len(JOBS)
    for expected in JOBS:
        job = stored[job_site.url(f"/jobs/{expected.id}")]     # the link came from the page, by number
        assert_stated_fields(job, expected)
        assert job["source_url"] == job_site.url("/careers")

    # The app's own account of what it spent matches what the API reported.
    session = await db.agent_sessions.find_one({})
    calls = [c for c in claude.calls_since(mark, "extract") if c.status == 200]
    assert session["extraction_calls"] == len(calls) == 1
    assert session["input_tokens"] == sum(c.input_tokens for c in calls)
    assert session["output_tokens"] == sum(c.output_tokens for c in calls)

    # --- measured, not asserted: the model's own judgement calls ----------------
    by_title = {job["title"]: job for job in stored.values()}
    notes.metric("category_as_expected", f"{sum(by_title[j.title]['category'] == j.category for j in JOBS)}/{len(JOBS)}")
    notes.metric("tags_as_listed", f"{sum(by_title[j.title]['tags'] == list(j.tags) for j in JOBS)}/{len(JOBS)}")
    notes.metric("stop_reasons", sorted({c.stop_reason for c in calls}))

    # --- what the operator sees ---------------------------------------------------
    await tab(page, "Job Feed").click()
    for expected in JOBS:
        await expect(page.get_by_role("heading", name=expected.title)).to_be_visible()
    await expect(page.get_by_text(f"Showing {len(JOBS)} of {len(JOBS)} jobs")).to_be_visible()

    # Claude reviews the feed as a person would see it. It should stay quiet.
    await claude.review(
        page, "The job feed of a job tracker, after scanning a careers page that lists four open positions"
    )


async def test_a_paginated_board_with_posting_pages(db, scrape, make_target, apify_platform, job_site, claude, notes):
    """Three listing pages and twelve posting pages: every posting once, read from its own page."""
    apify_platform.execute_runs_in_browser()
    mark = claude.mark()
    target_id = await make_target(
        job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10,
        detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=25,
    )

    await scrape(target_id)
    record_usage(notes, claude, mark)

    session = await last_session(db, target_id)
    assert session["status"] == "completed", (session.get("error"), session.get("partial_reasons"))
    assert session["pages_loaded"] == 3 + len(BOARD_JOBS)
    stored = {job["url"]: job async for job in db.job_postings.find({"target_id": target_id})}
    assert len(stored) == len(BOARD_JOBS)
    for expected in BOARD_JOBS:
        job = stored[job_site.url(f"/jobs/{expected.id}")]
        assert_stated_fields(job, expected)
        # Listing and posting page were merged into one record, the posting page winning.
        assert job["source_kind"] == "detail" and job["source_url"] == job["url"]

    # Measured: does the description come from the posting's own page (only it has this text)?
    from_own_page = sum(
        any(phrase in job["description"].lower() for phrase in ("learning budget", "senior team", "end to end", "flexib"))
        for job in stored.values()
    )
    notes.metric("descriptions_drawing_on_the_posting_page", f"{from_own_page}/{len(stored)}")
    notes.metric("links_unresolved", session["links_unresolved"])
    assert all(full_description(e) for e in BOARD_JOBS)


async def test_a_long_page_is_read_completely(db, scrape, make_target, apify_platform, job_site, claude, notes):
    """160 postings on one page, read in overlapping pieces: all 160, once each."""
    apify_platform.execute_runs_in_browser()
    mark = claude.mark()
    target_id = await make_target(job_site.url("/long"))

    await scrape(target_id)
    record_usage(notes, claude, mark)

    session = await last_session(db, target_id)
    notes.metric("pieces", session.get("extraction_chunks"))
    notes.metric("postings_returned_before_merging", session.get("jobs_extracted"))
    assert session["status"] == "completed", (session.get("error"), session.get("partial_reasons"))
    assert session["extraction_chunks"] >= 2

    stored = {job["title"]: job async for job in db.job_postings.find({"target_id": target_id})}
    missing = [job.title for job in LONG_JOBS if job.title not in stored]
    notes.metric("postings_stored", f"{len(stored)}/{len(LONG_JOBS)}")
    assert missing == [], f"{len(missing)} postings were not returned by the model"
    assert len(stored) == len(LONG_JOBS)
    for expected in LONG_JOBS:
        assert stored[expected.title]["url"] == job_site.url(f"/jobs/{expected.id}")
        assert norm(stored[expected.title]["location"]) == norm(expected.location)


NEW_JOB = Job("1005", "Data Analyst", "Globex", "Lyon, France", "€50k–€60k", "2026-11-12",
              "Turn sales data into decisions.", ("SQL", "dbt"), "Other")
TWIN = replace(JOBS[0], id="1006", salary="€85k–€105k", summary="A second seat on the payments team.")


async def test_a_board_that_changes_is_tracked_across_scans(
    db, scrape, make_target, apify_platform, job_site, claude, notes
):
    """Three scans of a changing board: one salary change logged, nothing else; no duplicates; the closed posting retired."""
    apify_platform.execute_runs_in_browser()
    backend, designer, sales, sre = JOBS
    board, original = job_site.board, job_site.board.jobs
    target_id = await make_target(job_site.url("/careers"))
    mark = claude.mark()

    async def by_id() -> dict:
        jobs = await db.job_postings.find({"target_id": target_id}).to_list(None)
        return {job["url"].rsplit("/", 1)[-1]: job for job in jobs}

    try:
        await scrape(target_id)
        first = await by_id()
        # Sales closes, backend gets a new salary, an analyst role opens, and a
        # second opening with the backend role's exact title appears.
        board.jobs = (replace(backend, salary="€90k–€110k"), designer, sre, NEW_JOB, TWIN)
        await scrape(target_id)
        second, session_two = await by_id(), await last_session(db, target_id)
        await scrape(target_id)
        third, session_three = await by_id(), await last_session(db, target_id)
    finally:
        board.jobs = original
    record_usage(notes, claude, mark)

    assert sorted(first) == ["1001", "1002", "1003", "1004"]
    assert sorted(third) == ["1001", "1002", "1003", "1004", "1005", "1006"]      # nothing doubled, nothing lost
    # The one real change is on record...
    assert [(c["field"], norm(c["old"]), norm(c["new"])) for c in second["1001"]["changes"]] == [
        ("salary_range", "€80k-€100k", "€90k-€110k")
    ]
    # ...and the model's wording did not produce changes of its own, on any scan.
    spurious = {key: job["changes"] for key, job in third.items()
                if key not in ("1001", "1003") and job["changes"]}
    notes.metric("changes_invented_by_rewording", len(spurious))
    assert spurious == {}
    assert (session_two["new_jobs"], session_two["jobs_updated"]) == (2, 1)
    assert (session_three["new_jobs"], session_three["jobs_updated"]) == (0, 0)
    # Two same-title roles at one company are two records.
    assert third["1006"]["_id"] != third["1001"]["_id"]
    assert norm(third["1006"]["title"]) == norm(third["1001"]["title"])
    # Missing from two complete scans in a row: inactive.
    assert second["1003"]["active"] is True and third["1003"]["active"] is False
    assert all(third[key]["active"] for key in ("1001", "1002", "1004", "1005", "1006"))


async def test_a_real_board_is_read(board, db, scrape, make_target, apify_platform, claude, notes):
    """A real careers page, fetched by the local browser, read by Claude — scored against the page's own posting links."""
    apify_platform.script(ScriptedRun(items=board.records), ScriptedRun(items=board.records))
    if claude.dry_run:
        claude.standin.reader = perfect_reader(board.pages, board.truth)
    fields = {key: value for key, value in board.target.items() if key != "url"}
    target_id = await make_target(board.url, name=board.name, **fields)
    mark = claude.mark()

    await scrape(target_id)
    session = await last_session(db, target_id)
    stored = await db.job_postings.find({"target_id": target_id}).to_list(None)
    result = score(stored, board.truth)
    for name, value in result.as_metrics().items():
        notes.metric(name, value)
    notes.metric("status", session["status"])
    notes.note("fetched", f"{board.url} at {board.fetched_at} by local Chromium")

    # --- assertions: what the system guarantees whatever the model says ----------
    assert session["status"] in ("completed", "partial"), session.get("error")
    links_on_page = {url for page_record in board.pages for url in links_of(page_record).values()}
    assert all(job["url"] in links_on_page for job in stored if job["url"]), "a stored link is not on the page"
    assert len({job["identity_key"] for job in stored}) == len(stored)
    assert result.coverage >= 0.5, f"fewer than half of the board's postings were collected: {result.as_metrics()}"

    # --- measured against the DOM; a shortfall goes to a human, not to red ---------
    if result.coverage < 0.95:
        claude.flag_for_review(board.url, f"{result.found} of {result.on_page} postings were collected; "
                                          f"missing e.g. {result.missing[:3]}")
    if result.precision < 0.95:
        claude.flag_for_review(board.url, f"{result.not_postings} stored links are not postings: {result.extra[:3]}")
    if result.title_agreement < 0.95:
        claude.flag_for_review(board.url, f"titles differ from the link text: {result.title_differences[:3]}")
    if session["partial_reasons"]:
        claude.flag_for_review(board.url, "partial: " + "; ".join(r["message"] for r in session["partial_reasons"])[:300])

    # --- the same page again: a stable reading adds nothing and changes nothing ----
    await scrape(target_id)
    again = await last_session(db, target_id)
    notes.metric("second_reading_new", again.get("new_jobs"))
    notes.metric("second_reading_changed", again.get("jobs_updated"))
    record_usage(notes, claude, mark)
    assert again["status"] in ("completed", "partial"), again.get("error")
    if again.get("new_jobs") or again.get("jobs_updated"):
        claude.flag_for_review(
            board.url,
            f"reading the same page a second time added {again['new_jobs']} and changed {again['jobs_updated']} "
            f"records: {[(c['title'], c['field'], c['old'], c['new']) for c in again.get('job_changes', [])[:3]]}",
        )


async def test_the_interview_prep_chat_answers(client, db, claude, notes):
    """One exchange with the chat: an answer streams back without an error."""
    if claude.dry_run:
        pytest.skip("dry run: the stand-in does not stream")
    job_id = (await db.job_postings.insert_one(
        {"title": "Platform Engineer", "company": "Acme", "location": "Berlin", "category": "Engineering",
         "description": "Run Kubernetes clusters for the payments platform.", "tags": ["Kubernetes", "Go"]}
    )).inserted_id
    upload = await client.post(
        f"/api/documents/upload/{job_id}", headers=AUTH,
        files={"file": ("cv.txt", b"Seven years operating Kubernetes at a bank. Wrote the on-call runbooks. Go and Terraform.")},
    )
    assert upload.status_code in (200, 201), upload.text
    mark = claude.mark()

    response = await client.post(
        "/api/documents/chat", headers=AUTH, timeout=180,
        json={"doc_id": upload.json()["id"], "job_id": str(job_id),
              "message": "In two sentences: which of my experiences should I lead with for this role?"},
    )
    record_usage(notes, claude, mark)

    assert response.status_code == 200
    events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
    assert not [event for event in events if "error" in event], events
    assert events[-1] == {"done": True}
    answer = "".join(event.get("text", "") for event in events)
    notes.metric("answer_characters", len(answer))
    assert len(answer) >= 60
    (call,) = claude.calls_since(mark, "chat")
    assert call.status == 200 and call.streamed and call.output_tokens > 0


# ---------------------------------------------------------------------------
# Part 2 — boards that are broken
# ---------------------------------------------------------------------------
# Breakages an assertion MISSES: a smoke check passes, so only the review shows them.

async def test_placeholder_data_passes_the_smoke_check(
    page, live_site, db, job_site, apify_platform, claude, notes  # noqa: F811
):
    """A board serving 'undefined' and '{{title}}' as postings: the scan is 'Done'; the review should object."""
    apify_platform.execute_runs_in_browser()
    mark = claude.mark()
    card = await add_target_and_scan(page, live_site, "Placeholder Board", job_site.url("/placeholder"))
    # The smoke check: the scan finished without an error.
    await expect(card.get_by_text("Done")).to_be_visible(timeout=SCAN_TIMEOUT_MS)

    stored = await db.job_postings.find({}).to_list(None)
    notes.metric("placeholder_records_stored", len(stored))
    notes.metric("stored_titles", [job["title"] for job in stored])

    await tab(page, "Job Feed").click()
    await page.wait_for_timeout(800)
    judgement = await claude.review(
        page, "The job feed of a job tracker, right after it scanned a company's careers page"
    )
    record_usage(notes, claude, mark)
    notes.metric("review_flagged_it", judgement.flagged)


async def test_an_empty_board_passes_the_smoke_check(
    page, live_site, db, job_site, apify_platform, claude, notes  # noqa: F811
):
    """A careers page with no openings: 'Done' with zero jobs. Is an empty feed worth a look? The review decides."""
    apify_platform.execute_runs_in_browser()
    mark = claude.mark()
    card = await add_target_and_scan(page, live_site, "Empty Board", job_site.url("/no-openings"))
    await expect(card.get_by_text("Done")).to_be_visible(timeout=SCAN_TIMEOUT_MS)
    await expect(card.get_by_text("0 jobs")).to_be_visible()
    assert await db.job_postings.count_documents({}) == 0      # nothing invented

    await tab(page, "Job Feed").click()
    await page.wait_for_timeout(800)
    judgement = await claude.review(
        page, "The job feed of a job tracker, right after it scanned a company's careers page"
    )
    record_usage(notes, claude, mark)
    notes.metric("review_flagged_it", judgement.flagged)


# Breakages an assertion CATCHES: the failure state itself is asserted. The review adds
# the part an assertion cannot judge — whether the message is any use to the operator.

@pytest.mark.parametrize(
    "path, fragment",
    [("/forbidden", "403"), ("/blank", "no readable text"), ("/server-error", "500")],
    ids=["blocked", "blank-page", "server-error"],
)
async def test_a_failed_scan_says_why(
    page, live_site, db, job_site, apify_platform, claude, notes, path, fragment  # noqa: F811
):
    """A board that cannot be read: the target shows 'Error' and the reason. How clear is that reason?"""
    apify_platform.execute_runs_in_browser()
    mark = claude.mark()
    card = await add_target_and_scan(page, live_site, "Broken Board", job_site.url(path))
    # The assertions: the failure is shown as a failure, with its reason.
    await expect(card.get_by_text("Error", exact=True)).to_be_visible(timeout=SCAN_TIMEOUT_MS)
    message = (await card.locator("p.text-destructive").inner_text()).strip()
    assert fragment in message
    assert await db.job_postings.count_documents({}) == 0
    assert claude.calls_since(mark, "extract") == []          # nothing was sent to Claude to read

    judgement = await claude.review(
        page,
        "The URL Manager of a job tracker, after a scan of one job board failed. "
        "It should say what went wrong and what the operator can do.",
        message=message,
    )
    record_usage(notes, claude, mark)
    notes.metric("message", message[:160])
    notes.metric("message_clarity", judgement.message_clarity)
    if judgement.message_clarity is not None and judgement.message_clarity < 2 and not judgement.flagged:
        claude.flag_for_review(f"error message for {path}", f"rated {judgement.message_clarity}/2: {judgement.reason}")
