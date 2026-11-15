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

Each real board is read in three layouts of the same captured page:

* as the page function writes the page now — a link's number at the end of
  the first line of the link's text and, where the text has more lines,
  again behind the link, closing the row (``ashby-linear`` …);
* as the board was captured, with the number only behind the whole link
  (``ashby-linear-number-after-row`` …). On boards where a whole row is one
  link that put the number on a line of its own above the next title, and
  the model took it for the next posting's number;
* with the number only on the first line (``…-number-on-first-line-only``),
  the first version of the fix. Links came out right everywhere, but on the
  long Lever board nothing marked where a row ended any more, and locations
  slipped to the neighbouring row.

The readings of the two layouts the page function does not write are kept
as the record of what each did, and as the reason for the rule.

Record again after a prompt change:
    LIVE_READINGS_COLLECT=1 pytest tests/live/test_session_readings.py
then have the model answer each ``*.request.txt`` in the reading set.
"""
import json
import os
import re
from collections import Counter

import pytest
from bson import ObjectId

from app.scraping.apify_gateway import build_actor_input
from tests.fakes.gateway import FakeGateway
from tests.fakes.job_site import JOBS, PLACEHOLDER_JOBS
from tests.helpers import plan
from tests.live import models
from tests.live.conftest import NUMBERS_AFTER_LINK, load_capture
from tests.live.measure import answer_anatomy, links_of, norm, number_first_lines, score, title_check
from tests.live.readings import READINGS_DIR, Recorder, Replayer, has_reading, load_index

READING_SET = READINGS_DIR / "haiku-session-2026-11-15"
COLLECT = os.environ.get("LIVE_READINGS_COLLECT") == "1"

REAL_BOARDS = ["ashby-linear", "greenhouse-gitlab", "lever-palantir"]
FIXTURES = {"fixture-careers": "/careers", "fixture-placeholder": "/placeholder"}
# The same boards exactly as captured, when a link's number stood only behind the whole link.
AS_CAPTURED = "-number-after-row"
# ... and with the number only on the link's first line, nothing behind the link.
FIRST_LINE_ONLY = "-number-on-first-line-only"
OTHER_LAYOUTS = (AS_CAPTURED, FIRST_LINE_ONLY)
# Found by these readings: where a whole row is one link (Greenhouse, Ashby),
# a number behind the link stands on a line of its own after the row, and the
# model takes it for the number of the *next* posting. Nearly every posting
# then carries its neighbour's link. Fixed in the page function; these two
# cases stay as expected failures so the record of what the old layout did is kept.
NUMBER_READ_AS_THE_NEXT_POSTINGS = pytest.mark.xfail(
    strict=True,
    reason="link numbers written only after a whole-row link are read as belonging to the next posting: "
           "postings are stored with their neighbour's link (a layout the page function no longer writes)",
)
# Found by reading the first version of the fix: with the number only on the
# title's line, nothing closes a row. Where a piece of a long page starts in
# the middle of a row, the model pairs the leftover line with the next title
# and stays one row off for the rest of the piece.
NOTHING_CLOSES_THE_ROW = pytest.mark.xfail(
    strict=True,
    reason="with link numbers only on title lines nothing marks where a row ends: on a long board read in "
           "pieces, locations are taken from the neighbouring row (a layout the page function does not write)",
)
CASES = [
    *REAL_BOARDS,
    pytest.param(f"ashby-linear{AS_CAPTURED}", marks=NUMBER_READ_AS_THE_NEXT_POSTINGS),
    pytest.param(f"greenhouse-gitlab{AS_CAPTURED}", marks=NUMBER_READ_AS_THE_NEXT_POSTINGS),
    # On Lever an "Apply" button with the same number stands above each title,
    # so the row was bracketed by its number and read correctly even then.
    f"lever-palantir{AS_CAPTURED}",
    f"ashby-linear{FIRST_LINE_ONLY}",
    f"greenhouse-gitlab{FIRST_LINE_ONLY}",
    pytest.param(f"lever-palantir{FIRST_LINE_ONLY}", marks=NOTHING_CLOSES_THE_ROW),
    *FIXTURES,
]

# Found by reading the same page twice: the two readings agree on every
# posting, link and row, but word one location differently ("SINGAPORE,
# SINGAPORE" on the page; "Singapore, Singapore" in one reading, "Singapore"
# in the other). The store ignores differences of case and punctuation, not
# of words, so three postings get a change record though the page is the same.
SAME_PLACE_WORDED_DIFFERENTLY = pytest.mark.xfail(
    strict=True,
    reason="two readings of an unchanged page word one location differently ('Singapore, Singapore' / "
           "'Singapore'): 3 of 302 postings get a location change logged that never happened",
)
READ_TWICE = [
    "ashby-linear",
    "greenhouse-gitlab",
    pytest.param("lever-palantir", marks=SAME_PLACE_WORDED_DIFFERENTLY),
    f"ashby-linear{AS_CAPTURED}",
    f"greenhouse-gitlab{AS_CAPTURED}",
    f"lever-palantir{AS_CAPTURED}",
    f"ashby-linear{FIRST_LINE_ONLY}",
    f"greenhouse-gitlab{FIRST_LINE_ONLY}",
]

# Rough conversion for the cost estimate: the readings did not go through the
# API, so there are no token counts — only characters.
CHARS_PER_TOKEN = 3.5

pytestmark = pytest.mark.browser   # the fixture cases fetch their page with local Chromium


def board_of(case: str) -> str | None:
    name = case
    for suffix in OTHER_LAYOUTS:
        name = name.removesuffix(suffix)
    return name if name in REAL_BOARDS else None


async def page_records(case: str, web_scraper, job_site) -> tuple[str, dict, list[dict]]:
    """(target URL, target settings, the records the fetch stage produced)."""
    if case in FIXTURES:
        url = job_site.url(FIXTURES[case])
        result = await web_scraper.crawl(build_actor_input(plan(url)))
        return url, {}, result.items
    capture = load_capture(board_of(case))
    records = capture.records
    if case.endswith(OTHER_LAYOUTS):
        if capture.link_numbers != NUMBERS_AFTER_LINK:
            pytest.skip("this board was captured again since, with the numbers where the page function writes them now")
        records = capture.captured_records
        if case.endswith(FIRST_LINE_ONLY):
            records = number_first_lines(records, capture.truth, closing=False)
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
    notes.metric("identified_by_the_sources_posting_id", share(lambda job: job["identity_kind"] == "id"))
    notes.metric("with_company", share(lambda job: job["company"]))
    notes.metric("with_location", share(lambda job: job["location"]))
    notes.metric("with_description", share(lambda job: job["description"]))
    notes.metric("with_salary", share(lambda job: job["salary_range"]))
    notes.metric("categories", dict(Counter(job["category"] for job in stored).most_common()))
    notes.metric("marker_left_in_a_field", sum(
        1 for job in stored for name in ("title", "company", "location", "description")
        if re.search(r"\[L\d+\]", job[name] or "")
    ))
    # What the answer itself is made of — output is most of what a reading costs.
    for name, value in answer_anatomy(first.answers).items():
        notes.metric(f"answer_{name}", value)

    if board_of(case):
        capture = load_capture(board_of(case))
        result = score(stored, capture.truth)
        for name, value in result.as_metrics().items():
            notes.metric(name, value)
        # Location is on these pages next to each title: compare with the link's own text.
        truth_text = {entry["url"]: norm(entry["text"]).casefold() for entry in capture.truth}
        located = [job for job in stored if job["url"] in truth_text and job["location"]]
        notes.metric("location_found_in_the_link_text", f"{sum(1 for job in located if norm(job['location']).casefold() in truth_text[job['url']])}/{len(located)}")
        notes.metric("postings_on_the_right_link", f"{result.titles_agree}/{result.on_page}")
        # The strict reading of "right": the title of its own link (not of any other posting), and the
        # location from the same row — neighbouring postings often share a title.
        notes.metric("title_and_location_from_its_own_row", f"{result.own_row}/{result.on_page}")
        notes.attach("stored.json", json.dumps(
            [{"title": job["title"], "location": job["location"], "url": job["url"]} for job in stored],
            indent=1, ensure_ascii=False,
        ))
        # What a check without a model would have seen: is each title in the text of its own link?
        for name, value in title_check(stored, capture.truth).items():
            notes.metric(f"title_check_{name}", value)
        assert result.coverage >= 0.9 and result.precision >= 0.9, result.as_metrics()
        right_link = result.titles_agree == result.on_page
        own_row = result.own_row == result.on_page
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

    # ---- the verdict that matters most: is each posting on its own link? ------------
    if board_of(case):
        assert right_link, f"only {result.titles_agree} of {result.on_page} postings carry their own link"
        assert own_row, f"only {result.own_row} of {result.on_page} postings have title and location from their own row"


@pytest.mark.parametrize("case", READ_TWICE)
async def test_a_second_independent_reading_changes_nothing(
    case, db, scrape, make_target, use_gateway, anthropic_api, web_scraper, job_site, notes
):
    """The same page read a second time, independently, must leave the stored records as they are: nothing new, nothing changed."""
    url, fields, records = await page_records(case, web_scraper, job_site)
    index = load_index(READING_SET)
    if not (has_reading(READING_SET, index, case, 1) and has_reading(READING_SET, index, case, 2)):
        pytest.skip(f"{case} has not been read twice in {READING_SET.name}")
    use_gateway(FakeGateway(items=records))

    # The second reading on its own first, scored like the first one: is it as right (or as wrong)?
    if board_of(case):
        alone_id = await make_target(url, name=f"{case}, second reading alone", **fields)
        anthropic_api.reader = Replayer(READING_SET, index, reading=2)
        await scrape(alone_id)
        alone = score(await db.job_postings.find({"target_id": alone_id}).to_list(None), load_capture(board_of(case)).truth)
        notes.metric("second_reading_alone_on_its_own_link", f"{alone.titles_agree}/{alone.on_page}")
        notes.metric("second_reading_alone_title_and_location_from_its_own_row", f"{alone.own_row}/{alone.on_page}")
        # A board is one target: clear it away before the two readings are stored one after the other.
        await db.job_postings.delete_many({"target_id": alone_id})
        await db.agent_sessions.delete_many({"target_id": alone_id})
        await db.scrape_targets.delete_one({"_id": ObjectId(alone_id)})

    target_id = await make_target(url, name=case, **fields)

    sessions = []
    for reading in (1, 2):
        anthropic_api.reader = Replayer(READING_SET, index, reading=reading)
        await scrape(target_id)
        session = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
        assert session["status"] in ("completed", "partial"), session.get("error")
        sessions.append(session)
    first, again = sessions

    notes.metric("stored_by_the_first_reading", first["new_jobs"])
    notes.metric("second_reading_new", again["new_jobs"])
    notes.metric("second_reading_changed", again["jobs_updated"])
    notes.metric("second_reading_missed", again["jobs_missed"])
    notes.metric("second_reading_changes", [
        f"{change['title']}: {change['field']} {change['old']!r} → {change['new']!r}"
        for change in again.get("job_changes", [])[:12]
    ])
    assert (again["new_jobs"], again["jobs_updated"], again["jobs_missed"]) == (0, 0, 0)
