"""Item 7 — records stay accurate over time.

Acceptance criteria covered here:

* two same-title roles at one company remain distinct;
* repeated scrapes create no duplicates;
* changed details update correctly;
* failed or partial scrapes do not incorrectly mark jobs inactive.

Each test runs the real pipeline several times against a board that changes
between runs (hand-built page records; tests/test_tracking_e2e.py does the
same against the fixture site in a browser).
"""
import asyncio
from dataclasses import dataclass, replace

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.scraping import store
from app.scraping.extraction import ExtractedJob
from app.timeutil import utcnow
from tests.conftest import AUTH
from tests.fakes.anthropic_api import error_reply, tool_reply
from tests.fakes.gateway import FakeGateway, failed_page, ok_page

BASE = "https://board.example.com"
BOARD = f"{BASE}/careers"


@dataclass(frozen=True)
class Card:
    """One posting as the board shows it."""

    title: str
    company: str = "Acme"
    location: str = "Berlin"
    salary: str = "€80k"
    summary: str = "Summary."
    link: str | None = ""   # "" → /jobs/<slug of title>; None → no link at all
    posted: str = "2026-11-01"
    tags: str = "Python"

    @property
    def url(self) -> str | None:
        if self.link is None:
            return None
        if self.link:
            return self.link if self.link.startswith("http") else f"{BASE}{self.link}"
        return f"{BASE}/jobs/{self.title.lower().replace(' ', '-')}"


BACKEND = Card("Backend Engineer", salary="€80k–€100k", summary="Build payment APIs.")
DESIGNER = Card("Product Designer", location="Remote", salary="€60k", summary="Own the dashboard design.")
SALES = Card("Account Executive", company="Globex", location="Paris", salary="€55k", summary="Close deals.")
SRE = Card("Site Reliability Engineer", company="Initech", location="Austin", salary="$140k", summary="Keep it up.")
BOARD_V1 = [BACKEND, DESIGNER, SALES, SRE]


def page(cards, *, url=BOARD, **fields):
    """The board's page as the page function returns it."""
    links, parts = [], []
    for card in cards:
        marker = ""
        if card.url:
            links.append({"ref": len(links) + 1, "url": card.url})
            marker = f" [L{len(links)}]"
        parts.append(
            f"{card.title}{marker}\n\n{card.company} | {card.location} | {card.salary} | Posted {card.posted}\n\n"
            f"{card.summary}\n\n{card.tags}"
        )
    return ok_page(url, "Open positions\n\n" + "\n\n".join(parts), links=links, **fields)


@pytest.fixture
def board(use_gateway, anthropic_api, scrape, make_target, db):
    """``await board.scan(cards)`` scrapes the target with the board showing
    ``cards`` and returns the session of that run."""

    class Board:
        target_id: str = ""
        gateway: FakeGateway | None = None

        async def create(self, **fields):
            self.target_id = await make_target(BOARD, **fields)
            return self.target_id

        async def scan(self, cards=None, *, items=None, **gateway_options):
            if not self.target_id:
                await self.create()
            self.gateway = use_gateway(
                FakeGateway(items=items if items is not None else [page(cards)], **gateway_options)
            )
            await scrape(self.target_id)
            return await db.agent_sessions.find_one({"target_id": self.target_id}, sort=[("_id", -1)])

        async def jobs(self) -> dict:
            docs = await db.job_postings.find({"target_id": self.target_id}).to_list(None)
            assert len({doc["title"] for doc in docs}) == len(docs), "use job_list() for same-title records"
            return {doc["title"]: doc for doc in docs}

        async def job_list(self) -> list:
            return await db.job_postings.find({"target_id": self.target_id}).sort("url", 1).to_list(None)

        async def target(self) -> dict:
            return await db.scrape_targets.find_one({"_id": ObjectId(self.target_id)})

    return Board()


# ---------------------------------------------------------------------------
# No duplicates, however often and however the links are written
# ---------------------------------------------------------------------------

async def test_repeated_scrapes_create_no_duplicates(board):
    sessions = [await board.scan(BOARD_V1) for _ in range(4)]

    assert [s["new_jobs"] for s in sessions] == [4, 0, 0, 0]
    assert [s["jobs_found"] for s in sessions] == [4, 4, 4, 4]
    assert all(s["status"] == "completed" and s["jobs_updated"] == 0 for s in sessions)
    jobs = await board.jobs()
    assert sorted(jobs) == sorted(card.title for card in BOARD_V1)
    for job in jobs.values():
        assert job["seen_count"] == 4 and job["active"] is True and job["missed_runs"] == 0
        assert job["first_seen_at"] == job["scraped_at"] < job["last_seen_at"]
        assert job["changes"] == [] and "last_changed_at" not in job
    assert (await board.target())["job_count"] == 4


async def test_first_and_last_seen_follow_the_scrapes(board):
    first = await board.scan(BOARD_V1)
    before = (await board.jobs())["Backend Engineer"]
    second = await board.scan(BOARD_V1)
    after = (await board.jobs())["Backend Engineer"]

    assert before["first_seen_at"] == before["last_seen_at"] == first["completed_at"]
    assert after["_id"] == before["_id"]
    assert after["first_seen_at"] == first["completed_at"]       # never moves
    assert after["last_seen_at"] == second["completed_at"]       # always moves
    assert after["last_seen_run"] == second["claim_id"] != before["last_seen_run"]


async def test_two_same_title_roles_at_one_company_remain_distinct(board):
    # Same title, same company, same location — two openings with their own pages.
    one = Card("Software Engineer", salary="€70k", link="/jobs/5001")
    two = Card("Software Engineer", salary="€90k", link="/jobs/5002")

    for _ in range(3):
        session = await board.scan([one, two])
    assert session["jobs_found"] == 2

    jobs = await board.job_list()
    assert [(job["title"], job["url"], job["salary_range"]) for job in jobs] == [
        ("Software Engineer", f"{BASE}/jobs/5001", "€70k"),
        ("Software Engineer", f"{BASE}/jobs/5002", "€90k"),
    ]
    assert all(job["seen_count"] == 3 for job in jobs)

    # They also change — and disappear — independently.
    await board.scan([one, replace(two, salary="€95k")])
    jobs = await board.job_list()
    assert [job["salary_range"] for job in jobs] == ["€70k", "€95k"]
    assert [len(job["changes"]) for job in jobs] == [0, 1]
    await board.scan([one])
    await board.scan([one])
    jobs = await board.job_list()
    assert [job["active"] for job in jobs] == [True, False]


@pytest.mark.parametrize(
    "variant",
    [
        "/jobs/backend-engineer/",
        "/jobs/backend-engineer?utm_source=newsletter&utm_medium=email",
        "/jobs/backend-engineer?fbclid=IwAR0",
        "https://BOARD.example.com/jobs/backend-engineer",
        "/jobs/backend-engineer;jsessionid=0A1B2C",
    ],
)
async def test_the_same_posting_under_another_spelling_of_its_link_is_not_new(board, variant):
    await board.scan(BOARD_V1)
    session = await board.scan([replace(BACKEND, link=variant), DESIGNER, SALES, SRE])

    assert session["new_jobs"] == 0 and session["jobs_updated"] == 0
    jobs = await board.jobs()
    assert len(jobs) == 4 and jobs["Backend Engineer"]["seen_count"] == 2
    assert jobs["Backend Engineer"]["changes"] == []


async def test_a_posting_id_identifies_the_posting_whatever_the_rest_of_the_url_says(board):
    listed = Card("Platform Engineer", link="https://boards.greenhouse.io/acme/jobs/4012345")
    embedded = Card("Platform Engineer", link="https://careers.acme.com/roles/platform-engineer?gh_jid=4012345")
    other = Card("Platform Engineer", link="https://boards.greenhouse.io/acme/jobs/4012346")

    await board.scan([listed, other])
    session = await board.scan([embedded, other])

    assert session["new_jobs"] == 0
    jobs = await board.job_list()
    assert len(jobs) == 2
    moved = next(job for job in jobs if "gh_jid" in job["url"])
    # The record follows the posting to its current address, and says so.
    assert [(c["field"], c["old"], c["new"]) for c in moved["changes"]] == [
        ("url", "https://boards.greenhouse.io/acme/jobs/4012345",
         "https://careers.acme.com/roles/platform-engineer?gh_jid=4012345")
    ]


# ---------------------------------------------------------------------------
# The fallback identity, and moving off it
# ---------------------------------------------------------------------------

async def test_postings_without_links_are_tracked_by_title_company_and_location(board):
    berlin = Card("Support Agent", location="Berlin", link=None)
    paris = Card("Support Agent", location="Paris", link=None)

    for _ in range(3):
        session = await board.scan([berlin, paris])
    assert session["new_jobs"] == 0 and session["links_unresolved"] == 0

    jobs = await board.job_list()
    assert sorted(job["location"] for job in jobs) == ["Berlin", "Paris"]
    assert all(job["url"] == "" and job["seen_count"] == 3 for job in jobs)
    assert all(job["identity_kind"] == "text" for job in jobs)


async def test_a_record_first_seen_without_a_link_is_upgraded_not_duplicated(board, db):
    await board.scan([replace(BACKEND, link=None), DESIGNER])
    original = (await board.jobs())["Backend Engineer"]
    assert original["identity_kind"] == "text" and original["url"] == ""

    session = await board.scan([BACKEND, DESIGNER])  # now with its link

    assert session["new_jobs"] == 0
    upgraded = (await board.jobs())["Backend Engineer"]
    assert upgraded["_id"] == original["_id"]               # the same record...
    assert upgraded["first_seen_at"] == original["first_seen_at"]
    assert upgraded["identity_kind"] == "url"                # ...now identified by its link
    assert upgraded["url"] == BACKEND.url and upgraded["seen_count"] == 2
    assert upgraded["changes"] == []                         # learning a link is not a change
    assert await db.job_postings.count_documents({}) == 2


async def test_a_reading_that_lost_its_link_is_the_linked_record(board, db):
    await board.scan(BOARD_V1)
    session = await board.scan([replace(BACKEND, link=None), DESIGNER, SALES, SRE])

    assert session["new_jobs"] == 0 and session["jobs_missed"] == 0
    assert await db.job_postings.count_documents({}) == 4
    backend = (await board.jobs())["Backend Engineer"]
    assert backend["url"] == BACKEND.url and backend["seen_count"] == 2 and backend["missed_runs"] == 0


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------

async def test_changed_details_update_the_record_and_are_logged(board):
    first = await board.scan(BOARD_V1)
    changed = replace(BACKEND, salary="€90k–€110k", location="Berlin or Remote")
    session = await board.scan([changed, DESIGNER, SALES, SRE])

    jobs = await board.jobs()
    backend = jobs["Backend Engineer"]
    assert backend["salary_range"] == "€90k–€110k" and backend["location"] == "Berlin or Remote"
    assert [(c["field"], c["old"], c["new"]) for c in backend["changes"]] == [
        ("location", "Berlin", "Berlin or Remote"),
        ("salary_range", "€80k–€100k", "€90k–€110k"),
    ]
    assert all(c["at"] == session["completed_at"] for c in backend["changes"])
    assert backend["last_changed_at"] == session["completed_at"]
    assert backend["first_seen_at"] == first["completed_at"]
    assert backend["text_key"] == "backend engineer|acme|berlin or remote"

    # The others are untouched.
    for title in ("Product Designer", "Account Executive", "Site Reliability Engineer"):
        assert jobs[title]["changes"] == [] and "last_changed_at" not in jobs[title]

    # The session says what changed.
    assert session["jobs_updated"] == 1 and session["new_jobs"] == 0
    assert [(c["title"], c["field"], c["old"], c["new"]) for c in session["job_changes"]] == [
        ("Backend Engineer", "location", "Berlin", "Berlin or Remote"),
        ("Backend Engineer", "salary_range", "€80k–€100k", "€90k–€110k"),
    ]


async def test_a_retitled_posting_keeps_its_record_when_it_keeps_its_link(board, db):
    await board.scan(BOARD_V1)
    retitled = replace(BACKEND, title="Senior Backend Engineer", link="/jobs/backend-engineer")
    session = await board.scan([retitled, DESIGNER, SALES, SRE])

    assert session["new_jobs"] == 0 and session["jobs_updated"] == 1
    assert await db.job_postings.count_documents({}) == 4
    job = (await board.jobs())["Senior Backend Engineer"]
    assert [(c["field"], c["old"], c["new"]) for c in job["changes"]] == [
        ("title", "Backend Engineer", "Senior Backend Engineer")
    ]
    assert job["seen_count"] == 2


async def test_a_change_history_keeps_its_order_and_a_bounded_length(board, monkeypatch):
    monkeypatch.setattr(store, "MAX_CHANGES_KEPT", 3)
    await board.scan([BACKEND])
    for amount in range(81, 87):
        await board.scan([replace(BACKEND, salary=f"€{amount}k")])

    job = (await board.jobs())["Backend Engineer"]
    assert job["salary_range"] == "€86k"
    assert [c["new"] for c in job["changes"]] == ["€84k", "€85k", "€86k"]


async def test_rewording_is_not_a_change(board):
    await board.scan(BOARD_V1)
    reworded = replace(
        BACKEND, title="backend  ENGINEER", link="/jobs/backend-engineer",
        summary="Building APIs for payments.", tags="Python, FastAPI", posted="yesterday",
    )
    session = await board.scan([reworded, DESIGNER, SALES, SRE])

    assert session["jobs_found"] == 4 and session["jobs_missed"] == 0
    job = (await board.jobs())["Backend Engineer"]            # stored spelling kept
    assert job["seen_count"] == 2
    assert session["jobs_updated"] == 0 and job["changes"] == [] and "last_changed_at" not in job
    # The descriptive fields are simply kept current.
    assert job["description"] == "Building APIs for payments."
    assert job["tags"] == ["Python", "FastAPI"] and job["posted_at"] == "yesterday"


async def test_a_reading_without_a_field_never_blanks_it(board, anthropic_api):
    await board.scan(BOARD_V1)
    stored = (await board.jobs())["Backend Engineer"]

    # This time the model returns the posting with almost nothing filled in.
    anthropic_api.reader = lambda body: tool_reply(
        [{"title": "Backend Engineer", "company": "Acme", "location": "Berlin", "category": "Other", "link_ref": 1}]
    )
    session = await board.scan([BACKEND])
    assert session["jobs_found"] == 1

    job = (await board.jobs())["Backend Engineer"]
    for name in ("salary_range", "description", "tags", "posted_at", "category", "url"):
        assert job[name] == stored[name], name
    assert job["category"] == "Engineering"                   # "Other" did not replace it
    assert session["jobs_updated"] == 0 and job["changes"] == []


async def test_a_listing_reading_does_not_replace_what_the_postings_own_page_said(board, db):
    await board.create(detail_url_pattern=f"{BASE}/jobs/*", max_detail_pages=5)
    full_text = (
        "Backend Engineer (m/f/d)\n\nAcme | Berlin | €80k–€100k | Posted 2026-11-01\n\n"
        "The complete description that only the posting's own page has.\n\nPython, PostgreSQL"
    )
    own_page = ok_page(BACKEND.url, full_text, kind="detail")
    await board.scan(items=[page([BACKEND], enqueued=[BACKEND.url]), own_page])
    first = (await board.jobs())["Backend Engineer (m/f/d)"]
    assert first["source_kind"] == "detail"

    # Next time the posting's page is not opened (say, the limit was lower):
    # only the listing's short reading is available — with a new salary.
    session = await board.scan([replace(BACKEND, salary="€85k–€105k")])

    job = (await board.jobs())["Backend Engineer (m/f/d)"]
    assert job["_id"] == first["_id"]
    assert job["title"] == "Backend Engineer (m/f/d)"                       # fuller wording kept
    assert job["description"].startswith("The complete description")       # not the listing's summary
    assert job["source_kind"] == "detail" and job["source_url"] == BACKEND.url
    assert job["salary_range"] == "€85k–€105k"                              # a real change still lands
    assert [(c["field"], c["new"]) for c in job["changes"]] == [("salary_range", "€85k–€105k")]
    assert session["jobs_updated"] == 1


# ---------------------------------------------------------------------------
# Missing postings
# ---------------------------------------------------------------------------

async def test_a_posting_missing_from_complete_scrapes_becomes_inactive(board, app_settings):
    assert app_settings.inactive_after_missed_runs == 2
    without_sre = [BACKEND, DESIGNER, SALES]
    await board.scan(BOARD_V1)

    # Missing once: noted, still active.
    first_miss = await board.scan(without_sre)
    sre = (await board.jobs())["Site Reliability Engineer"]
    assert first_miss["status"] == "completed" and first_miss["inactive_check"] == "done"
    assert (first_miss["jobs_missed"], first_miss["jobs_deactivated"]) == (1, 0)
    assert sre["active"] is True and sre["missed_runs"] == 1 and "inactive_since" not in sre
    assert "1 posting(s) stored for this target were not on the board" in first_miss["notices"][0]
    assert (await board.target())["job_count"] == 4

    # Missing twice in a row: inactive, with the time and a history entry.
    second_miss = await board.scan(without_sre)
    sre = (await board.jobs())["Site Reliability Engineer"]
    assert (second_miss["jobs_missed"], second_miss["jobs_deactivated"]) == (1, 1)
    assert sre["active"] is False and sre["missed_runs"] == 2
    assert sre["inactive_since"] == second_miss["completed_at"] == sre["last_changed_at"]
    assert [(c["field"], c["old"], c["new"]) for c in sre["changes"]] == [("active", True, False)]
    assert sre["last_seen_at"] < second_miss["started_at"]      # last seen stays where it was
    target = await board.target()
    assert (target["job_count"], target["inactive_job_count"]) == (3, 1)

    # Further scrapes leave it alone (it is not "missed" again and again).
    third = await board.scan(without_sre)
    assert (third["jobs_missed"], third["jobs_deactivated"]) == (0, 0)
    assert (await board.jobs())["Site Reliability Engineer"]["missed_runs"] == 2

    # The others were never affected.
    others = await board.jobs()
    assert all(others[c.title]["active"] and others[c.title]["missed_runs"] == 0 for c in without_sre)


async def test_a_posting_that_comes_back_is_active_again(board):
    without_sre = [BACKEND, DESIGNER, SALES]
    await board.scan(BOARD_V1)
    await board.scan(without_sre)
    await board.scan(without_sre)
    gone = (await board.jobs())["Site Reliability Engineer"]
    assert gone["active"] is False

    back = await board.scan(BOARD_V1)

    sre = (await board.jobs())["Site Reliability Engineer"]
    assert sre["_id"] == gone["_id"] and sre["first_seen_at"] == gone["first_seen_at"]
    assert sre["active"] is True and sre["missed_runs"] == 0 and "inactive_since" not in sre
    assert [(c["field"], c["new"]) for c in sre["changes"]] == [("active", False), ("active", True)]
    assert back["jobs_reactivated"] == 1 and back["new_jobs"] == 0
    assert (await board.target())["inactive_job_count"] == 0


async def test_one_miss_is_forgotten_when_the_posting_is_seen_again(board):
    await board.scan(BOARD_V1)
    await board.scan([BACKEND, DESIGNER, SALES])
    await board.scan(BOARD_V1)
    await board.scan([BACKEND, DESIGNER, SALES])    # a miss again — but not two in a row

    sre = (await board.jobs())["Site Reliability Engineer"]
    assert sre["active"] is True and sre["missed_runs"] == 1 and sre["changes"] == []


async def test_the_threshold_is_configurable(board, app_settings):
    app_settings.inactive_after_missed_runs = 1
    await board.scan(BOARD_V1)
    session = await board.scan([BACKEND])

    assert (session["jobs_missed"], session["jobs_deactivated"]) == (3, 3)
    assert sum(1 for job in (await board.jobs()).values() if job["active"]) == 1


async def test_an_empty_board_counts_like_any_other_complete_scrape_and_says_so(board):
    await board.scan(BOARD_V1)
    empty = ok_page(BOARD, "Open positions\n\nNo openings right now.")

    first = await board.scan(items=[empty])
    assert first["status"] == "completed" and first["jobs_found"] == 0
    assert (first["jobs_missed"], first["jobs_deactivated"]) == (4, 0)
    assert "4 posting(s) stored for this target were not on the board this time; 0 of them" in first["notices"][0]
    assert all(job["active"] for job in (await board.jobs()).values())

    second = await board.scan(items=[empty])
    assert second["jobs_deactivated"] == 4
    assert (await board.target())["job_count"] == 0


async def test_only_the_scraped_target_is_affected(board, db, make_target):
    other_target = await make_target("https://other.example.com/jobs", name="Other")
    await db.job_postings.insert_one(
        {"target_id": other_target, "title": "Untouched", "identity_key": "text:untouched||",
         "identity_kind": "text", "text_key": "untouched||", "active": True, "missed_runs": 0}
    )
    await board.scan(BOARD_V1)
    await board.scan([BACKEND])
    await board.scan([BACKEND])

    untouched = await db.job_postings.find_one({"target_id": other_target})
    assert untouched["active"] is True and untouched["missed_runs"] == 0


# ---------------------------------------------------------------------------
# Partial and failed scrapes are not evidence
# ---------------------------------------------------------------------------

def _one_page_of_two(cards):
    """A paginated board cut off after its first page."""
    return [page(cards, url=f"{BASE}/careers", nextUrl=f"{BASE}/careers?page=2", nextEnqueued=False)]


PARTIAL_RUNS = {
    "listing_page_limit": dict(
        target={"target_type": "paginated", "max_pages": 1},
        items=lambda cards: _one_page_of_two(cards),
    ),
    "pages_failed": dict(
        target={"target_type": "paginated", "max_pages": 5},
        items=lambda cards: [
            page(cards, nextUrl=f"{BASE}/careers?page=2", nextEnqueued=True, enqueued=[f"{BASE}/careers?page=2"]),
            failed_page(f"{BASE}/careers?page=2", "net::ERR_CONNECTION_RESET"),
        ],
    ),
    "pages_not_loaded": dict(
        target={"target_type": "paginated", "max_pages": 5},
        items=lambda cards: [
            page(cards, nextUrl=f"{BASE}/careers?page=2", nextEnqueued=True, enqueued=[f"{BASE}/careers?page=2"]),
        ],
    ),
    "run_timed_out": dict(target={}, items=lambda cards: [page(cards)], gateway={"status": "TIMED-OUT"}),
    "page_budget": dict(target={}, items=lambda cards: [page(cards), page([], url=f"{BASE}/extra")]),
    "detail_page_limit": dict(
        target={"detail_url_pattern": f"{BASE}/jobs/*", "max_detail_pages": 1},
        items=lambda cards: [page(cards, detailLinksSkipped=2)],
    ),
}


@pytest.mark.parametrize("reason", sorted(PARTIAL_RUNS))
async def test_partial_scrapes_never_mark_jobs_inactive(board, reason):
    scenario = PARTIAL_RUNS[reason]
    await board.create(**scenario["target"])
    full = await board.scan(BOARD_V1)
    assert full["status"] == "completed", full["partial_reasons"]

    # Many partial runs in which three of the four postings are not seen.
    for _ in range(5):
        session = await board.scan(items=scenario["items"]([BACKEND]), **scenario.get("gateway", {}))
        assert session["status"] == "partial"
        assert reason in [r["code"] for r in session["partial_reasons"]]
        assert session["inactive_check"] == "skipped_partial"
        assert (session["jobs_missed"], session["jobs_deactivated"]) == (0, 0)

    jobs = await board.jobs()
    assert len(jobs) == 4
    assert all(job["active"] is True and job["missed_runs"] == 0 for job in jobs.values())
    assert all(job["changes"] == [] for job in jobs.values())
    # What a partial run did see is still refreshed.
    assert jobs["Backend Engineer"]["seen_count"] == 6 and jobs["Product Designer"]["seen_count"] == 1
    target = await board.target()
    assert (target["job_count"], target["inactive_job_count"]) == (4, 0)


async def test_a_partial_read_of_the_page_never_marks_jobs_inactive(board, anthropic_api, app_settings):
    """The page loaded, but part of its text could not be read."""
    app_settings.extraction_chunk_chars = 2_000
    many = [Card(f"Role {i:02d}", summary="x" * 150) for i in range(30)]
    await board.scan(many)
    assert len(await board.jobs()) == 30

    for _ in range(3):
        anthropic_api.script(error_reply(529, "overloaded_error", "Overloaded"))  # first part fails
        session = await board.scan(many)
        assert session["status"] == "partial" and session["inactive_check"] == "skipped_partial"
        assert [r["code"] for r in session["partial_reasons"]] == ["extraction_failed"]

    jobs = await board.jobs()
    assert all(job["active"] and job["missed_runs"] == 0 for job in jobs.values())
    assert min(job["seen_count"] for job in jobs.values()) == 1   # some really were not read


@pytest.mark.parametrize(
    "failure",
    ["apify_failed", "apify_blocked", "claude_key_rejected", "nothing_readable"],
)
async def test_failed_scrapes_never_mark_jobs_inactive(board, anthropic_api, failure):
    await board.scan(BOARD_V1)
    before = await board.jobs()

    for _ in range(4):
        if failure == "apify_failed":
            session = await board.scan([BACKEND], status="FAILED", status_message="Actor crashed")
        elif failure == "apify_blocked":
            session = await board.scan(items=[failed_page(BOARD, "Request blocked - received 403 status code.")])
        elif failure == "claude_key_rejected":
            anthropic_api.script(error_reply(401, "authentication_error", "invalid x-api-key"))
            session = await board.scan([BACKEND])
        else:
            session = await board.scan(items=[ok_page(BOARD, "   ")])
        assert session["status"] == "error"
        assert "inactive_check" not in session and "jobs_missed" not in session

    after = await board.jobs()
    for title, job in after.items():
        assert job["active"] is True and job["missed_runs"] == 0
        assert job["seen_count"] == 1 and job["last_seen_at"] == before[title]["last_seen_at"]
    assert (await board.target())["job_count"] == 4


async def test_a_partial_scrape_that_sees_a_posting_clears_its_miss(board):
    await board.create(target_type="paginated", max_pages=1)
    await board.scan(BOARD_V1)
    await board.scan([BACKEND, DESIGNER, SALES])
    assert (await board.jobs())["Site Reliability Engineer"]["missed_runs"] == 1

    session = await board.scan(items=_one_page_of_two([SRE]))   # partial, but it is there

    assert session["status"] == "partial"
    sre = (await board.jobs())["Site Reliability Engineer"]
    assert sre["missed_runs"] == 0 and sre["seen_count"] == 2


async def test_a_single_page_board_that_visibly_continues_deactivates_nothing(board):
    # A paginated board registered as a single page: older postings roll off
    # page one without having closed.
    def first_page(cards):
        return [page(cards, nextUrl=f"{BASE}/careers?page=2")]

    await board.scan(items=first_page(BOARD_V1))
    for _ in range(4):
        session = await board.scan(items=first_page([BACKEND]))
        assert session["status"] == "completed"
        assert session["inactive_check"] == "skipped_board_continues"
        assert "are not marked inactive" in session["notices"][0]

    assert all(job["active"] and job["missed_runs"] == 0 for job in (await board.jobs()).values())


# ---------------------------------------------------------------------------
# Uniqueness is enforced by the database, not by good timing
# ---------------------------------------------------------------------------

def reading(card: Card) -> ExtractedJob:
    return ExtractedJob(
        title=card.title, company=card.company, location=card.location, url=card.url or "",
        salary_range=card.salary, description=card.summary, source_url=BOARD,
    )


async def test_the_database_refuses_a_second_copy_of_a_posting(db):
    indexes = await db.job_postings.index_information()
    unique = indexes[store.UNIQUE_INDEX]
    assert unique["unique"] is True and unique["key"] == [("target_id", 1), ("identity_key", 1)]

    record = {"target_id": "t1", "identity_key": "url:https://x.example/jobs/1", "title": "Engineer"}
    await db.job_postings.insert_one(dict(record))
    with pytest.raises(DuplicateKeyError):
        await db.job_postings.insert_one(dict(record))
    # The same posting under another target is a different record.
    await db.job_postings.insert_one({**record, "target_id": "t2"})


async def test_concurrent_writers_store_each_posting_once(db):
    target = {"name": "Board", "url": BOARD}
    jobs = [reading(card) for card in BOARD_V1]
    now = utcnow()

    reports = await asyncio.gather(
        *[
            store.record_observations(db, target, "t1", jobs, run_id=f"run-{n}", now=now)
            for n in range(12)
        ]
    )

    assert await db.job_postings.count_documents({}) == len(jobs)
    assert sum(report.new for report in reports) == len(jobs)          # each inserted exactly once
    async for doc in db.job_postings.find({}):
        assert doc["seen_count"] == 12                                 # and every sighting counted


async def test_concurrent_upgrades_of_one_record_do_not_duplicate_it(db):
    target = {"name": "Board", "url": BOARD}
    now = utcnow()
    await store.record_observations(db, target, "t1", [reading(replace(BACKEND, link=None))], run_id="r0", now=now)

    await asyncio.gather(
        *[store.record_observations(db, target, "t1", [reading(BACKEND)], run_id=f"r{n}", now=now) for n in range(1, 9)]
    )

    docs = await db.job_postings.find({}).to_list(None)
    assert len(docs) == 1 and docs[0]["identity_kind"] == "url" and docs[0]["seen_count"] == 9


# ---------------------------------------------------------------------------
# Records from before identities existed
# ---------------------------------------------------------------------------

async def legacy(db, target_id, **fields):
    doc = {
        "target_id": target_id, "target_name": "Board", "target_url": BOARD,
        "title": "Backend Engineer", "company": "Acme", "location": "Berlin", "description": "old",
        "url": "", "salary_range": "", "posted_at": "", "category": "Engineering", "tags": [],
        "scraped_at": utcnow().replace(year=2025), "fetcher": "apify", **fields,
    }
    return (await db.job_postings.insert_one(doc)).inserted_id


async def test_existing_records_are_given_identities_at_startup(db):
    first = await legacy(db, "t1", url="javascript:alert(document.cookie)")
    twin = await legacy(db, "t1", title="backend  engineer")            # same but for case and spacing
    elsewhere = await legacy(db, "t2", url="https://made-up.example/by-the-model")

    assert await store.prepare_collection(db) == 3
    assert await store.prepare_collection(db) == 0                      # idempotent

    docs = {doc["_id"]: doc async for doc in db.job_postings.find({})}
    for doc in docs.values():
        assert doc["identity_kind"] == "text" and doc["text_key"] == "backend engineer|acme|berlin"
        assert doc["active"] is True and doc["missed_runs"] == 0 and doc["seen_count"] == 1
        assert doc["first_seen_at"] == doc["last_seen_at"] == doc["scraped_at"]
        assert doc["source_url"] == BOARD
    assert docs[first]["identity_key"] == "text:backend engineer|acme|berlin"
    assert docs[twin]["identity_key"] == f"text:backend engineer|acme|berlin#{twin}"   # kept, told apart
    assert docs[elsewhere]["identity_key"] == docs[first]["identity_key"]             # other target
    assert docs[first]["url"] == ""                                                    # not a link: dropped
    assert docs[elsewhere]["url"] == "https://made-up.example/by-the-model"


async def test_an_existing_record_is_continued_not_duplicated_by_the_next_scrape(board, db):
    target_id = await board.create()
    old_id = await legacy(db, target_id, url="https://made-up.example/by-the-model")
    await db.documents.insert_one({"job_id": str(old_id), "filename": "interview-notes.pdf"})
    await store.prepare_collection(db)

    session = await board.scan(BOARD_V1)

    assert session["new_jobs"] == 3                                     # the other three
    assert await db.job_postings.count_documents({"target_id": target_id}) == 4
    job = (await board.jobs())["Backend Engineer"]
    assert job["_id"] == old_id                                         # documents stay attached
    assert job["first_seen_at"].year == 2025 and job["seen_count"] == 2
    assert job["identity_kind"] == "url" and job["url"] == BACKEND.url
    # The link the old pipeline let the model write is corrected, on record.
    assert [(c["field"], c["old"], c["new"]) for c in job["changes"]] == [
        ("url", "https://made-up.example/by-the-model", BACKEND.url)
    ]


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------

async def test_jobs_api_shows_lifecycle_and_filters_by_it(board, client):
    await board.scan(BOARD_V1)
    await board.scan([replace(BACKEND, salary="€85k"), DESIGNER, SALES])
    await board.scan([replace(BACKEND, salary="€85k"), DESIGNER, SALES])

    everything = (await client.get("/api/jobs", headers=AUTH)).json()
    active = (await client.get("/api/jobs?status=active", headers=AUTH)).json()
    inactive = (await client.get("/api/jobs?status=inactive", headers=AUTH)).json()
    assert (everything["total"], active["total"], inactive["total"]) == (4, 3, 1)
    assert (await client.get("/api/jobs?status=archived", headers=AUTH)).status_code == 422

    gone = inactive["jobs"][0]
    assert gone["title"] == "Site Reliability Engineer" and gone["active"] is False
    assert gone["inactive_since"].endswith("+00:00") and gone["first_seen_at"] < gone["inactive_since"]
    assert gone["changes"][-1] == {"at": gone["inactive_since"], "field": "active", "old": True, "new": False}

    backend = next(job for job in active["jobs"] if job["title"] == "Backend Engineer")
    assert backend["active"] is True and backend["seen_count"] == 3
    assert backend["first_seen_at"] < backend["last_changed_at"] < backend["last_seen_at"]
    assert [(c["field"], c["old"], c["new"]) for c in backend["changes"]] == [("salary_range", "€80k–€100k", "€85k")]
    assert not {"identity_key", "identity_kind", "text_key", "last_seen_run"} & set(backend)

    stats = (await client.get("/api/jobs/stats", headers=AUTH)).json()
    assert (stats["total_jobs"], stats["active_jobs"], stats["inactive_jobs"]) == (4, 3, 1)
    target = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert (target["job_count"], target["inactive_job_count"]) == (3, 1)


async def test_search_takes_text_not_patterns(db, client):
    for title in ("C++ Engineer", "C Engineer", "Engineer (m/f/d)", "Anything"):
        await db.job_postings.insert_one({"target_id": "t", "title": title, "company": "Acme", "location": ""})

    async def titles(query):
        response = await client.get("/api/jobs", headers=AUTH, params={"search": query})
        assert response.status_code == 200
        return sorted(job["title"] for job in response.json()["jobs"])

    assert await titles("c++") == ["C++ Engineer"]
    assert await titles("(m/f/d)") == ["Engineer (m/f/d)"]
    assert await titles(".*") == []                 # a pattern matches nothing unless it is there literally
    assert await titles("(((((") == []              # and a broken one is not an error
    assert await titles("engineer") == ["C Engineer", "C++ Engineer", "Engineer (m/f/d)"]
    assert (await client.get("/api/jobs", headers=AUTH, params={"search": "x" * 201})).status_code == 422
