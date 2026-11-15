"""Real pages, read by a real model, without an API key.

The model's answers to the app's own prompts were recorded once (see
readings.py for how) and are replayed here through the app's real code:
validation, link numbers, merging, identity, storage. The result is scored
with the same deterministic yardsticks as everything else in this package —
against the posting links the browser found in each page's DOM, or, for the
fixture boards, against the known postings.

Which readings: ``READING_SET``. They were produced by Claude Haiku through
the assistant session's own model access (one independent agent per request,
reading the request file and writing its answer), not through the Messages
API. So: the reading is real; the API mechanics around it are not covered.

Record again after a prompt change:
    LIVE_READINGS_COLLECT=1 pytest tests/live/test_session_readings.py
then have the model answer each ``*.request.txt`` in the reading set.
"""
import json
import os
import re
from collections import Counter

import pytest

from app.scraping.apify_gateway import build_actor_input
from tests.fakes.gateway import FakeGateway
from tests.fakes.job_site import JOBS, PLACEHOLDER_JOBS
from tests.helpers import plan
from tests.live import models
from tests.live.conftest import load_capture
from tests.live.measure import links_of, markers_on_title_lines, norm, score
from tests.live.readings import READINGS_DIR, Recorder, Replayer, has_reading, load_index

READING_SET = READINGS_DIR / "haiku-session-2026-11-15"
COLLECT = os.environ.get("LIVE_READINGS_COLLECT") == "1"

REAL_BOARDS = ["ashby-linear", "greenhouse-gitlab", "lever-palantir"]
FIXTURES = {"fixture-careers": "/careers", "fixture-placeholder": "/placeholder"}
# The same captured pages with each posting link's number moved onto its
# title's line — the position the page function should write it in.
TITLE_LINE = "-title-line"
VARIANTS = [f"{name}{TITLE_LINE}" for name in ("ashby-linear", "greenhouse-gitlab")]
# Found by these readings: on boards where a whole row is one link (Greenhouse,
# Ashby), the page function writes the link's number on a line of its own
# after the row, and the model takes it for the number of the *next* posting.
# Most postings then carry their neighbour's link. Kept as expected failures
# until the page function writes the number on the title's line.
NUMBER_READ_AS_THE_NEXT_POSTINGS = pytest.mark.xfail(
    strict=True,
    reason="link numbers written after a whole-row link are read as belonging to the next posting: "
           "most postings are stored with their neighbour's link",
)
CASES = [
    pytest.param("ashby-linear", marks=NUMBER_READ_AS_THE_NEXT_POSTINGS),
    pytest.param("greenhouse-gitlab", marks=NUMBER_READ_AS_THE_NEXT_POSTINGS),
    "lever-palantir",
    *FIXTURES,
    *VARIANTS,
]

# Rough conversion for the cost estimate: the readings did not go through the
# API, so there are no token counts — only characters.
CHARS_PER_TOKEN = 3.5

pytestmark = pytest.mark.browser   # the fixture cases fetch their page with local Chromium


async def page_records(case: str, web_scraper, job_site) -> tuple[str, dict, list[dict]]:
    """(target URL, target settings, the records the fetch stage produced)."""
    if case in FIXTURES:
        url = job_site.url(FIXTURES[case])
        result = await web_scraper.crawl(build_actor_input(plan(url)))
        return url, {}, result.items
    capture = load_capture(case.removesuffix(TITLE_LINE))
    records = capture.records
    if case.endswith(TITLE_LINE):
        records = markers_on_title_lines(capture.pages, capture.truth)
    return capture.url, {k: v for k, v in capture.target.items() if k != "url"}, records


def estimate(served: list[dict]) -> dict:
    tokens_in = sum(s["request_chars"] for s in served) / CHARS_PER_TOKEN
    tokens_out = sum(s["answer_chars"] for s in served) / CHARS_PER_TOKEN
    return {
        "requests": len(served),
        "prompt_characters": sum(s["request_chars"] for s in served),
        "answer_characters": sum(s["answer_chars"] for s in served),
        "est_tokens_in": round(tokens_in),
        "est_tokens_out": round(tokens_out),
        "largest_answer_est_tokens": round(max(s["answer_chars"] for s in served) / CHARS_PER_TOKEN),
        "est_cost_cheapest": models.usd(models.cost_usd(models.CHEAPEST, tokens_in, tokens_out)),
        "est_cost_app_default": models.usd(models.cost_usd(models.APP_DEFAULT, tokens_in, tokens_out)),
    }


@pytest.mark.parametrize("case", CASES)
async def test_a_recorded_reading_goes_through_the_parser(
    case, db, scrape, make_target, use_gateway, anthropic_api, web_scraper, job_site, notes
):
    """A real model's reading of a real page, taken through the app's parser and storage, and scored."""
    url, fields, records = await page_records(case, web_scraper, job_site)
    use_gateway(FakeGateway(items=records))
    target_id = await make_target(url, name=case, **fields)

    if COLLECT:
        recorder = Recorder(READING_SET, case)
        anthropic_api.reader = recorder
        await scrape(target_id)
        index_path = READING_SET / "index.json"
        index = json.loads(index_path.read_text()) if index_path.exists() else {"requests": []}
        index["requests"] = [e for e in index["requests"] if e["case"] != case] + recorder.entries
        index_path.write_text(json.dumps(index, indent=1), encoding="utf-8")
        notes.metric("requests_written", len(recorder.entries))
        return

    index = load_index(READING_SET)
    if not has_reading(READING_SET, index, case, 1):
        pytest.skip(f"no recorded reading for {case} in {READING_SET.name}")

    # ---- first reading, through the app's own code ----------------------------
    first = Replayer(READING_SET, index, reading=1)
    anthropic_api.reader = first
    await scrape(target_id)
    session = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
    assert session["status"] in ("completed", "partial"), session.get("error")
    stored = await db.job_postings.find({"target_id": target_id}).to_list(None)

    pages = [record for record in records if not record.get("#error")]
    links_on_page = {link for page in pages for link in links_of(page).values()}
    # What the system guarantees whatever the model answered:
    assert all(job["url"] in links_on_page for job in stored if job["url"]), "a stored link is not on the page"
    assert len({job["identity_key"] for job in stored}) == len(stored), "a posting was stored twice"

    returned = sum(s["postings_returned"] for s in first.served)
    notes.metric("status", session["status"])
    notes.metric("postings_returned_by_model", returned)
    notes.metric("stored", len(stored))
    notes.metric("rejected_by_validation", session["jobs_rejected"])
    notes.metric("rejection_reasons", dict(Counter(r["reason"] for r in session.get("rejections", []))))
    notes.metric("link_numbers_not_on_page", session["links_unresolved"])
    notes.metric("pieces", session["extraction_chunks"])
    for name, value in estimate(first.served).items():
        notes.metric(name, value)

    # How the model filled the fields the page may or may not state.
    def share(predicate) -> str:
        return f"{sum(1 for job in stored if predicate(job))}/{len(stored)}"

    notes.metric("with_link", share(lambda job: job["url"]))
    notes.metric("with_company", share(lambda job: job["company"]))
    notes.metric("with_location", share(lambda job: job["location"]))
    notes.metric("with_description", share(lambda job: job["description"]))
    notes.metric("with_salary", share(lambda job: job["salary_range"]))
    notes.metric("categories", dict(Counter(job["category"] for job in stored).most_common()))
    notes.metric("marker_left_in_a_field", sum(
        1 for job in stored for name in ("title", "company", "location", "description")
        if re.search(r"\[L\d+\]", job[name] or "")
    ))

    if case in REAL_BOARDS or case in VARIANTS:
        capture = load_capture(case.removesuffix(TITLE_LINE))
        result = score(stored, capture.truth)
        for name, value in result.as_metrics().items():
            notes.metric(name, value)
        # Location is on these pages next to each title: compare with the link's own text.
        truth_text = {entry["url"]: norm(entry["text"]).casefold() for entry in capture.truth}
        located = [job for job in stored if job["url"] in truth_text and job["location"]]
        notes.metric("location_found_in_the_link_text", f"{sum(1 for job in located if norm(job['location']).casefold() in truth_text[job['url']])}/{len(located)}")
        notes.metric("postings_on_the_right_link", f"{result.titles_agree}/{result.on_page}")
        assert result.coverage >= 0.9 and result.precision >= 0.9, result.as_metrics()
        right_link = result.titles_agree == result.on_page
    elif case == "fixture-careers":
        by_url = {job["url"]: job for job in stored}
        exact = {name: 0 for name in ("title", "company", "location", "salary_range", "posted_at")}
        for expected in JOBS:
            job = by_url.get(job_site.url(f"/jobs/{expected.id}"))
            assert job is not None, f"{expected.title} was not stored with its own link"
            for name, value in (("title", expected.title), ("company", expected.company), ("location", expected.location),
                                ("salary_range", expected.salary), ("posted_at", expected.posted)):
                exact[name] += norm(job[name]) == norm(value)
        notes.metric("fields_exact", {name: f"{count}/{len(JOBS)}" for name, count in exact.items()})
        notes.metric("category_as_expected", f"{sum(by_url[job_site.url(f'/jobs/{e.id}')]['category'] == e.category for e in JOBS)}/{len(JOBS)}")
        notes.metric("tags_as_listed", f"{sum(by_url[job_site.url(f'/jobs/{e.id}')]['tags'] == list(e.tags) for e in JOBS)}/{len(JOBS)}")
        assert len(stored) == len(JOBS) and all(count == len(JOBS) for count in exact.values()), exact
    else:
        # A board serving template text as postings. Nothing to assert about what
        # the model *should* do; what it did is the finding.
        notes.metric("placeholder_postings_on_page", len(PLACEHOLDER_JOBS))
        notes.metric("stored_titles", [job["title"] for job in stored])
        assert stored == [], "this reading returned no postings for the placeholder board"

    # ---- a second, independent reading of the same page ---------------------------
    if has_reading(READING_SET, index, case, 2):
        anthropic_api.reader = Replayer(READING_SET, index, reading=2)
        await scrape(target_id)
        again = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
        assert again["status"] in ("completed", "partial"), again.get("error")
        notes.metric("second_reading_new", again["new_jobs"])
        notes.metric("second_reading_changed", again["jobs_updated"])
        notes.metric("second_reading_missed", again["jobs_missed"])
        notes.metric("second_reading_changes", [
            f"{change['title']}: {change['field']} {change['old']!r} → {change['new']!r}"
            for change in again.get("job_changes", [])[:12]
        ])
        # Two independent readings of one page must not differ in what gets stored.
        assert (again["new_jobs"], again["jobs_updated"]) == (0, 0)

    # ---- the verdict that matters most: is each posting on its own link? ------------
    if case in REAL_BOARDS or case in VARIANTS:
        assert right_link, f"only {result.titles_agree} of {result.on_page} postings carry their own link"
