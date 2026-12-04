"""Item 6 — a scrape collects the whole board, or says exactly what it left out.

Acceptance criteria covered here:

* a multi-page fixture yields the expected postings, including the ones
  beyond the old 12,000-character cut-off;
* every result retains its source;
* reaching any limit is reported as a partial completion — never as a
  success, and never as silence.

The first half drives the pipeline with hand-built page records, one per
limit. The second half (``@pytest.mark.browser``) runs the real thing: the
app's page function in Chromium against the fixture board, the real Apify
SDK against a local Apify API, the real Anthropic SDK against a local
Messages API.
"""
import pytest
from bson import ObjectId

from app.scraping import extraction
from tests.conftest import AUTH
from tests.fakes.anthropic_api import error_reply, page_text_of
from tests.fakes.gateway import FakeGateway, failed_page, ok_page
from tests.fakes.job_site import BOARD_JOBS, BOARD_PAGE_SIZE, LONG_JOBS, full_description

BASE = "https://board.example.com"
OLD_CUTOFF_CHARS = 12_000  # what the original pipeline silently cut every page to


# ---------------------------------------------------------------------------
# Hand-built page records (what the page function returns)
# ---------------------------------------------------------------------------

def card(job, ref=None) -> str:
    marker = f" [L{ref}]" if ref else ""
    return (
        f"{job.title}{marker}\n\n{job.company} | {job.location} | {job.salary} | Posted {job.posted}\n\n"
        f"{job.summary}\n\n{', '.join(job.tags)}"
    )


def listing(number: int, *, next_enqueued: bool = False, enqueued=(), skipped: int = 0, last: int = 3):
    """Listing page ``number`` of the fixture board, four postings each."""
    jobs = BOARD_JOBS[(number - 1) * BOARD_PAGE_SIZE : number * BOARD_PAGE_SIZE]
    next_url = f"{BASE}/jobs?page={number + 1}" if number < last else None
    queued = list(enqueued) + ([next_url] if next_enqueued and next_url else [])
    return ok_page(
        f"{BASE}/jobs?page={number}",
        "Open positions\n\n" + "\n\n".join(card(job, ref) for ref, job in enumerate(jobs, start=1)),
        kind="listing", pageNo=number,
        links=[{"ref": ref, "url": f"{BASE}/jobs/{job.id}"} for ref, job in enumerate(jobs, start=1)],
        nextUrl=next_url, nextEnqueued=bool(next_enqueued and next_url),
        detailLinksSkipped=skipped, enqueued=queued,
    )


def posting(job, *, text: str | None = None):
    """The posting's own page."""
    body = text or (
        f"{job.title}\n\n{job.company} | {job.location} | {job.salary} | Posted {job.posted}\n\n"
        f"{full_description(job)}\n\n{', '.join(job.tags)}"
    )
    return ok_page(f"{BASE}/jobs/{job.id}", body, kind="detail", title=job.title)


def detail_urls(jobs) -> list[str]:
    return [f"{BASE}/jobs/{job.id}" for job in jobs]


async def outcome(db, target_id):
    session = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("started_at", -1)])
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    jobs = await db.job_postings.find({"target_id": target_id}).to_list(None)
    return session, target, {job["title"]: job for job in jobs}


def codes(session) -> list[str]:
    return [reason["code"] for reason in session["partial_reasons"]]


def assert_partial(session, target, *expected_codes):
    """Partial is its own visible state on both documents, with the reasons."""
    assert session["status"] == "partial" and target["status"] == "partial"
    assert session["error"] is None and session["completed_at"] is not None
    assert codes(session) == list(expected_codes)
    assert all(reason["message"] for reason in session["partial_reasons"])
    assert target["last_error"].startswith("Partial result: ")
    assert session["partial_reasons"][0]["message"].splitlines()[0] in target["last_error"]
    if len(expected_codes) > 1:
        assert f"(+{len(expected_codes) - 1} more" in target["last_error"]


PAGINATED = {"target_type": "paginated", "max_pages": 10}
WITH_POSTING_PAGES = {**PAGINATED, "detail_url_pattern": f"{BASE}/jobs/*", "max_detail_pages": 25}


# ---------------------------------------------------------------------------
# The whole board
# ---------------------------------------------------------------------------

async def test_all_pages_of_a_listing_are_read_and_every_job_keeps_its_source(
    db, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(items=[listing(1, next_enqueued=True), listing(2, next_enqueued=True), listing(3)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **PAGINATED)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "completed" and session["partial_reasons"] == []
    assert target["status"] == "completed" and target["last_error"] is None
    assert session["pages_loaded"] == 3 and session["jobs_found"] == 12 == len(jobs)
    assert [(p["url"], p["kind"]) for p in session["pages"]] == [
        (f"{BASE}/jobs?page={n}", "listing") for n in (1, 2, 3)
    ]
    for index, job in enumerate(BOARD_JOBS):
        stored = jobs[job.title]
        # The posting's own address, looked up from the page's link table...
        assert stored["url"] == f"{BASE}/jobs/{job.id}"
        # ...and the page it was actually read from.
        assert stored["source_url"] == f"{BASE}/jobs?page={index // BOARD_PAGE_SIZE + 1}"
        assert stored["source_kind"] == "listing"
        assert stored["target_url"] == f"{BASE}/jobs?page=1"
    assert session["links_unresolved"] == 0


async def test_posting_pages_supply_the_full_text_and_become_the_source(
    db, scrape, make_target, use_gateway, anthropic_api
):
    opened, listed_only = BOARD_JOBS[:3], BOARD_JOBS[3]
    use_gateway(
        FakeGateway(items=[listing(1, enqueued=detail_urls(opened), last=1), *[posting(job) for job in opened]])
    )
    target_id = await make_target(f"{BASE}/jobs?page=1", **{**WITH_POSTING_PAGES, "max_detail_pages": 3})

    await scrape(target_id)
    session, _, jobs = await outcome(db, target_id)

    assert session["jobs_found"] == 4 == len(jobs)  # seen twice, stored once
    for job in opened:
        stored = jobs[job.title]
        assert stored["description"] == full_description(job)
        assert stored["url"] == stored["source_url"] == f"{BASE}/jobs/{job.id}"
        assert stored["source_kind"] == "detail"
    stored = jobs[listed_only.title]
    assert stored["description"] == listed_only.summary
    assert stored["url"] == f"{BASE}/jobs/{listed_only.id}"
    assert stored["source_url"] == f"{BASE}/jobs?page=1" and stored["source_kind"] == "listing"
    # The model was told which pages are single postings.
    kinds = ["single job posting" in r["messages"][0]["content"] for r in anthropic_api.requests]
    assert kinds == [False, True, True, True]


async def test_text_beyond_the_old_cutoff_is_read_in_chunks(
    db, scrape, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.extraction_chunk_chars = 6_000
    text = "All openings\n\n" + "\n\n".join(card(job, ref) for ref, job in enumerate(LONG_JOBS, start=1))
    links = [{"ref": ref, "url": f"{BASE}/jobs/{job.id}"} for ref, job in enumerate(LONG_JOBS, start=1)]
    assert len(text) > 2 * OLD_CUTOFF_CHARS
    beyond_cutoff = [job for job in LONG_JOBS if text.index(job.title) > OLD_CUTOFF_CHARS]
    assert len(beyond_cutoff) > len(LONG_JOBS) // 2
    use_gateway(FakeGateway(items=[ok_page(f"{BASE}/long", text, links=links)]))
    target_id = await make_target(f"{BASE}/long")

    await scrape(target_id)
    session, _, jobs = await outcome(db, target_id)

    assert session["status"] == "completed" and session["partial_reasons"] == []
    assert session["extraction_chunks"] == session["extraction_chunks_read"] == len(anthropic_api.requests) > 4
    assert all(len(page_text_of(r)) <= 6_000 for r in anthropic_api.requests)
    # Chunks overlap, so more postings were read than exist; each is stored once.
    assert session["jobs_extracted"] > len(LONG_JOBS)
    assert session["jobs_found"] == len(LONG_JOBS) == len(jobs)
    for job in beyond_cutoff:
        assert jobs[job.title]["url"] == f"{BASE}/jobs/{job.id}"
        assert jobs[job.title]["source_url"] == f"{BASE}/long"
    assert session["input_tokens"] == 100 * len(anthropic_api.requests)


# ---------------------------------------------------------------------------
# Every limit is a partial result with its reason
# ---------------------------------------------------------------------------

async def test_listing_that_continues_past_the_page_limit(db, scrape, make_target, use_gateway, anthropic_api):
    gateway = use_gateway(FakeGateway(items=[listing(1, next_enqueued=True), listing(2)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **{**PAGINATED, "max_pages": 2})

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert gateway.started[0]["input"]["customData"]["maxListingPages"] == 2
    assert_partial(session, target, "listing_page_limit")
    message = session["partial_reasons"][0]["message"]
    assert "Stopped after 2 listing page(s)" in message and f"{BASE}/jobs?page=3" in message
    assert "MAX_PAGES_PER_SCRAPE" not in message  # the target's own limit, not the operator's
    assert len(jobs) == 8 and session["jobs_found"] == 8  # what was reachable is kept


async def test_posting_pages_beyond_their_limit(db, scrape, make_target, use_gateway, anthropic_api):
    opened = BOARD_JOBS[:2]
    use_gateway(
        FakeGateway(items=[listing(1, enqueued=detail_urls(opened), skipped=2, last=1),
                           *[posting(job) for job in opened]])
    )
    target_id = await make_target(f"{BASE}/jobs?page=1", **{**WITH_POSTING_PAGES, "max_detail_pages": 2})

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "detail_page_limit")
    message = session["partial_reasons"][0]["message"]
    assert "limited to 2" in message and "2 more matching link(s) were not opened" in message
    assert len(jobs) == 4  # the postings themselves are still collected from the listing


async def test_operator_cap_lowers_the_targets_limits_and_is_named(
    db, scrape, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.max_pages_per_scrape = 2
    gateway = use_gateway(FakeGateway(items=[listing(1, next_enqueued=True), listing(2)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **WITH_POSTING_PAGES)

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    sent = gateway.started[0]["input"]
    assert sent["maxPagesPerCrawl"] == 2
    assert sent["customData"]["maxListingPages"] == 2 and sent["customData"]["detailUrlPattern"] == ""
    assert session["page_budget"] == 2 and session["max_listing_pages"] == 2
    assert_partial(session, target, "listing_page_limit")
    assert "(lowered by MAX_PAGES_PER_SCRAPE)" in session["partial_reasons"][0]["message"]


async def test_pages_that_failed_to_load(db, scrape, make_target, use_gateway, anthropic_api):
    broken = BOARD_JOBS[1]
    use_gateway(
        FakeGateway(
            items=[
                listing(1, enqueued=detail_urls(BOARD_JOBS[:2]), last=1),
                posting(BOARD_JOBS[0]),
                failed_page(f"{BASE}/jobs/{broken.id}", "Navigation timed out after 60 seconds.\n  at stack"),
            ]
        )
    )
    target_id = await make_target(f"{BASE}/jobs?page=1", **WITH_POSTING_PAGES)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "pages_failed")
    message = session["partial_reasons"][0]["message"]
    assert "1 page(s) could not be loaded" in message and f"{BASE}/jobs/{broken.id}" in message
    assert "Navigation timed out after 60 seconds." in message and "at stack" not in message
    assert session["pages_loaded"] == 2 and session["pages_failed"] == 1
    # The posting whose page failed is still there, from the listing.
    assert jobs[broken.title]["source_kind"] == "listing"
    assert jobs[BOARD_JOBS[0].title]["source_kind"] == "detail"


async def test_more_pages_than_the_budget_are_not_ignored_quietly(
    db, scrape, make_target, use_gateway, anthropic_api
):
    # The platform's page limit is approximate: it may hand back one too many.
    gateway = use_gateway(FakeGateway(items=[listing(1, last=1), listing(2, last=2)]))
    target_id = await make_target(f"{BASE}/jobs?page=1")  # single page: budget 1

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert gateway.started[0]["input"]["maxPagesPerCrawl"] == 1
    assert_partial(session, target, "page_budget")
    assert "More than 1 pages were loaded; only the first 1 were read" in session["partial_reasons"][0]["message"]
    assert len(jobs) == 4 and len(anthropic_api.requests) == 1


async def test_a_queued_page_that_never_came_back(db, scrape, make_target, use_gateway, anthropic_api):
    # Page 1 queued page 2, but the run ended without loading it.
    use_gateway(FakeGateway(items=[listing(1, next_enqueued=True)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **PAGINATED)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "pages_not_loaded")
    message = session["partial_reasons"][0]["message"]
    assert "1 queued page(s) were never loaded" in message and f"{BASE}/jobs?page=2" in message
    assert len(jobs) == 4


async def test_the_same_page_under_an_equivalent_address_is_not_reported_missing(
    db, scrape, make_target, use_gateway, anthropic_api
):
    job = BOARD_JOBS[0]
    # Queued with a tracking parameter, a trailing slash and a fragment; the
    # request queue treats that as the page that was loaded.
    queued_as = f"{BASE}/jobs/{job.id}/?utm_source=board#apply"
    use_gateway(FakeGateway(items=[listing(1, enqueued=[queued_as], last=1), posting(job)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **WITH_POSTING_PAGES)

    await scrape(target_id)
    session, _, _ = await outcome(db, target_id)

    assert session["status"] == "completed" and session["partial_reasons"] == []


async def test_claude_request_limit_stops_reading_and_counts_what_is_unread(
    db, scrape, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.max_extraction_calls_per_scrape = 2
    use_gateway(FakeGateway(items=[listing(1, next_enqueued=True), listing(2, next_enqueued=True), listing(3)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **PAGINATED)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "extraction_call_limit", "pages_unread")
    assert "limit of 2 Claude requests per scrape" in session["partial_reasons"][0]["message"]
    assert "1 further page(s) were loaded but not read" in session["partial_reasons"][1]["message"]
    assert len(anthropic_api.requests) == 2 == session["extraction_calls"]
    assert len(jobs) == 8  # pages 1 and 2


async def test_request_limit_reached_in_the_middle_of_a_long_page(
    db, scrape, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.extraction_chunk_chars = 3_000
    app_settings.max_extraction_calls_per_scrape = 3
    text = "\n\n".join(card(job) for job in LONG_JOBS)
    use_gateway(FakeGateway(items=[ok_page(f"{BASE}/long", text)]))
    target_id = await make_target(f"{BASE}/long")

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "extraction_call_limit")
    assert "part(s) of the page unread" in session["partial_reasons"][0]["message"]
    assert session["extraction_chunks_read"] == 3 < session["extraction_chunks"]
    assert 0 < len(jobs) < len(LONG_JOBS)


async def test_one_unreadable_part_does_not_lose_the_rest(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=[listing(1, next_enqueued=True), listing(2, next_enqueued=True), listing(3)]))
    anthropic_api.script(error_reply(529, "overloaded_error", "Overloaded"))  # page 1 only
    target_id = await make_target(f"{BASE}/jobs?page=1", **PAGINATED)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "extraction_failed")
    message = session["partial_reasons"][0]["message"]
    assert f"Part 1 of {BASE}/jobs?page=1 could not be read" in message and "529" in message
    assert sorted(jobs) == sorted(job.title for job in BOARD_JOBS[4:])


async def test_a_failure_that_cannot_recover_keeps_what_was_already_read(
    db, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(items=[listing(1, next_enqueued=True), listing(2, next_enqueued=True), listing(3)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **PAGINATED)
    # Page 1 is read; then the key stops working.
    calls = {"n": 0}
    original = anthropic_api.reader

    def reader(body):
        calls["n"] += 1
        if calls["n"] == 1:
            return original(body)
        return error_reply(401, "authentication_error", "invalid x-api-key")

    anthropic_api.reader = reader

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "extraction_failed")
    message = session["partial_reasons"][0]["message"]
    assert f"Reading stopped at {BASE}/jobs?page=2" in message and "API key (401)" in message
    assert len(anthropic_api.requests) == 2  # page 3 was not attempted with a dead key
    assert sorted(jobs) == sorted(job.title for job in BOARD_JOBS[:4])


async def test_nothing_readable_is_an_error_not_an_empty_partial(
    db, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(items=[listing(1, last=1)]))
    anthropic_api.script(error_reply(529, "overloaded_error", "Overloaded"))
    target_id = await make_target(f"{BASE}/jobs?page=1")

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "error" and target["status"] == "error"
    assert session["error_stage"] == "extract" and "could not be read" in session["error"]
    assert jobs == {}
    # What the failed scrape spent is still on record (the daily budget counts it).
    assert session["pages_loaded"] == 1 and session["extraction_calls"] == 1


async def test_a_posting_page_too_long_to_read_whole_says_so(
    db, scrape, make_target, use_gateway, anthropic_api, monkeypatch
):
    monkeypatch.setattr(extraction, "MAX_POSTING_PAGE_CHARS", 2_000)
    job = BOARD_JOBS[0]
    long_text = posting(job)["text"] + "\n\n" + "Lorem ipsum dolor sit amet. " * 200
    use_gateway(FakeGateway(items=[listing(1, enqueued=detail_urls([job]), last=1), posting(job, text=long_text)]))
    target_id = await make_target(f"{BASE}/jobs?page=1", **WITH_POSTING_PAGES)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "posting_page_truncated")
    assert "only the first 2,000 were read" in session["partial_reasons"][0]["message"]
    assert len(page_text_of(anthropic_api.requests[1])) == 2_000
    assert jobs[job.title]["source_kind"] == "detail"


async def test_several_reasons_are_all_recorded(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(
        FakeGateway(
            items=[
                listing(1, next_enqueued=True, enqueued=detail_urls(BOARD_JOBS[:1]), skipped=3),
                listing(2),
                failed_page(f"{BASE}/jobs/{BOARD_JOBS[0].id}", "net::ERR_CONNECTION_RESET"),
            ]
        )
    )
    target_id = await make_target(
        f"{BASE}/jobs?page=1", **{**WITH_POSTING_PAGES, "max_pages": 2, "max_detail_pages": 1}
    )

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    assert_partial(session, target, "pages_failed", "listing_page_limit", "detail_page_limit")


# ---------------------------------------------------------------------------
# Notices: worth knowing, but not a partial result
# ---------------------------------------------------------------------------

async def test_single_page_target_with_a_next_link_completes_with_a_notice(
    db, client, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(items=[listing(1)]))  # links to page 2; nobody asked to follow it
    target_id = await make_target(f"{BASE}/jobs?page=1")

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "completed" and session["partial_reasons"] == []
    (notice,) = session["notices"]
    assert f"{BASE}/jobs?page=2" in notice and "Paginated listing" in notice
    assert target["last_notices"] == [notice]
    listed = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert listed["last_notices"] == [notice] and listed["status"] == "completed"
    assert len(jobs) == 4


# ---------------------------------------------------------------------------
# The real thing, end to end
# ---------------------------------------------------------------------------

@pytest.mark.browser
async def test_multi_page_board_with_posting_pages_is_collected_end_to_end(
    db, client, scrape, make_target, apify_platform, anthropic_api, job_site
):
    apify_platform.execute_runs_in_browser()
    start = job_site.url("/jobs?page=1")
    target_id = await make_target(
        start, name="Northwind", target_type="paginated", max_pages=10,
        detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=25,
    )

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "completed", (session.get("error"), session.get("partial_reasons"))
    assert session["partial_reasons"] == [] and session["notices"] == []
    assert session["pages_loaded"] == 3 + len(BOARD_JOBS) and session["pages_failed"] == 0
    assert apify_platform.last_input["maxPagesPerCrawl"] == 35
    assert session["jobs_found"] == len(BOARD_JOBS) == len(jobs)
    assert session["jobs_rejected"] == 0 and session["links_unresolved"] == 0

    for job in BOARD_JOBS:
        stored = jobs[job.title]
        posting_url = job_site.url(f"/jobs/{job.id}")
        assert stored["url"] == posting_url
        assert stored["source_url"] == posting_url and stored["source_kind"] == "detail"
        assert stored["description"] == full_description(job)  # only the posting's page has this
        assert stored["company"] == job.company and stored["location"] == job.location
        assert stored["salary_range"] == job.salary and stored["posted_at"] == job.posted
        assert stored["tags"] == list(job.tags) and stored["category"] == job.category

    # Through the API the UI uses.
    listed = (await client.get("/api/jobs?limit=50", headers=AUTH)).json()
    assert listed["total"] == len(BOARD_JOBS)
    assert {job["url"] for job in listed["jobs"]} == {job_site.url(f"/jobs/{job.id}") for job in BOARD_JOBS}
    assert all(job["source_url"] for job in listed["jobs"])


@pytest.mark.browser
async def test_paginated_board_without_posting_pages_end_to_end(
    db, scrape, make_target, apify_platform, anthropic_api, job_site
):
    apify_platform.execute_runs_in_browser()
    target_id = await make_target(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10)

    await scrape(target_id)
    session, _, jobs = await outcome(db, target_id)

    assert session["status"] == "completed" and session["pages_loaded"] == 3
    assert len(jobs) == len(BOARD_JOBS)
    for index, job in enumerate(BOARD_JOBS):
        stored = jobs[job.title]
        assert stored["url"] == job_site.url(f"/jobs/{job.id}")  # from the link on its title
        assert stored["source_url"] == job_site.url(f"/jobs?page={index // BOARD_PAGE_SIZE + 1}")
        assert stored["description"] == job.summary


@pytest.mark.browser
async def test_long_page_beyond_the_old_cutoff_end_to_end(
    db, scrape, make_target, apify_platform, anthropic_api, job_site, app_settings
):
    app_settings.extraction_chunk_chars = 8_000
    apify_platform.execute_runs_in_browser()
    target_id = await make_target(job_site.url("/long"))

    await scrape(target_id)
    session, _, jobs = await outcome(db, target_id)

    assert session["status"] == "completed", (session.get("error"), session.get("partial_reasons"))
    (page,) = session["pages"]
    assert page["chars"] > 2 * OLD_CUTOFF_CHARS
    assert session["extraction_chunks_read"] == session["extraction_chunks"] >= 4
    assert len(jobs) == len(LONG_JOBS) == 160
    # The original pipeline cut the text at 12,000 characters, which is about
    # here; everything after it used to be lost without a word.
    last_before_fix = max(
        index for index, job in enumerate(LONG_JOBS)
        if job.title in page_text_of(anthropic_api.requests[0])[:OLD_CUTOFF_CHARS]
    )
    assert last_before_fix < 100
    for job in LONG_JOBS[last_before_fix + 1 :]:
        stored = jobs[job.title]
        assert stored["url"] == job_site.url(f"/jobs/{job.id}")
        assert stored["source_url"] == job_site.url("/long")
        assert stored["location"] == job.location and stored["salary_range"] == job.salary


@pytest.mark.browser
async def test_limits_reached_in_a_real_crawl_are_reported_end_to_end(
    db, scrape, make_target, apify_platform, anthropic_api, job_site
):
    apify_platform.execute_runs_in_browser()
    target_id = await make_target(
        job_site.url("/jobs?page=1"), target_type="paginated", max_pages=2,
        detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=5,
    )

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "listing_page_limit", "detail_page_limit")
    assert job_site.url("/jobs?page=3") in session["partial_reasons"][0]["message"]
    assert "3 more matching link(s) were not opened" in session["partial_reasons"][1]["message"]
    assert session["pages_loaded"] == 2 + 5
    assert len(jobs) == 8
    assert sum(1 for job in jobs.values() if job["source_kind"] == "detail") == 5
    assert apify_platform.last_input["maxPagesPerCrawl"] == 7


@pytest.mark.browser
async def test_a_broken_posting_page_in_a_real_crawl_end_to_end(
    db, scrape, make_target, apify_platform, anthropic_api, job_site
):
    apify_platform.execute_runs_in_browser()
    broken = BOARD_JOBS[5]
    job_site.board.broken_paths.add(f"/jobs/{broken.id}")
    try:
        target_id = await make_target(
            job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10,
            detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=25,
        )
        await scrape(target_id)
    finally:
        job_site.board.broken_paths.clear()
    session, target, jobs = await outcome(db, target_id)

    assert_partial(session, target, "pages_failed")
    assert job_site.url(f"/jobs/{broken.id}") in session["partial_reasons"][0]["message"]
    assert session["pages_failed"] == 1 and len(jobs) == len(BOARD_JOBS)
    assert jobs[broken.title]["source_kind"] == "listing"
    assert jobs[broken.title]["description"] == broken.summary
