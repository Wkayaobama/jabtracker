"""Real job boards, fetched by the local browser — no model, no key.

Arbitration: everything in this file is decided by Playwright alone. The
pages were loaded in local Chromium by the app's real page function (the
step Apify performs in production; see capture_boards.py), and the browser
also listed the posting links it found in the DOM. From those two things it
can be checked, exactly, whether the page function hands the model what it
needs — and, with a reader that makes no mistakes in the model's place,
whether the rest of the pipeline then stores the board correctly.

What is left for Claude after this file is only the reading itself
(test_live_claude.py).
"""
import re

import pytest

from app.config import settings
from app.scraping import identity
from app.scraping.extraction import chunk_text
from tests.fakes.gateway import FakeGateway
from tests.live.conftest import load_capture
from tests.live.measure import (
    perfect_reader,
    posting_key,
    posting_refs,
    score,
    title_precedes_marker,
    where_numbers_stand,
)

SYSTEM_OF_HOST = {
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
}


def test_the_browser_loaded_the_board(board, notes):
    assert board.pages, "no page was loaded"
    assert len(board.pages) == len(board.records), "a page failed to load"
    for page in board.pages:
        assert page["title"].strip() and len(page["text"]) > 500
        assert page["kind"] == "listing" and page["links"]
    notes.metric("pages", len(board.pages))
    notes.metric("characters", sum(len(page["text"]) for page in board.pages))
    notes.metric("links_numbered", sum(len(page["links"]) for page in board.pages))
    notes.metric("posting_links_in_dom", len(board.truth))
    notes.note("fetched", f"{board.url} at {board.fetched_at} by local Chromium")
    assert len(board.truth) >= 10, "the browser found hardly any posting links: wrong page?"


def test_what_the_page_function_sends_per_posting(board, notes):
    """How economical is the text the model is given: characters per posting, and how much of it is link markers."""
    text = "".join(page["text"] for page in board.pages)
    markers = re.findall(r" ?\[L\d+\]", text)
    posting_links = sum(len(posting_refs(page, board.truth)) for page in board.pages)
    numbered = sum(len(page["links"]) for page in board.pages)
    pieces = [piece for page in board.pages for piece in chunk_text(page["text"].strip(), settings.extraction_chunk_chars)]
    notes.metric("characters_per_posting", round(len(text) / len(board.truth)))
    notes.metric("markers_in_text", len(markers))
    notes.metric("markers_per_posting", round(len(markers) / len(board.truth), 2))
    notes.metric("marker_share_of_text", f"{100 * sum(map(len, markers)) / len(text):.1f}%")
    notes.metric("numbered_links_that_are_not_postings", numbered - posting_links)
    notes.metric("characters_sent_vs_page", f"{100 * sum(map(len, pieces)) / len(text.strip()):.0f}%")
    # Sanity bounds, so a change that bloats the text is noticed. (A Lever row
    # carries its number three times — on the Apply button, on the title's
    # line and closing the row — which is the most seen: 19% of the text.)
    assert len(text) / len(board.truth) < 200
    assert sum(map(len, markers)) / len(text) < 0.25


def test_every_posting_link_in_the_dom_is_numbered_for_the_model(board, notes):
    """The model can only attach a link it can name: each posting link the
    browser found must be in the page's link table, with its marker in the text."""
    numbered = {}
    for page in board.pages:
        for ref, entry in posting_refs(page, board.truth).items():
            assert f"[L{ref}]" in page["text"], f"link {ref} ({entry['title']}) has no marker in the text"
            numbered[posting_key(entry["url"])] = ref
    missing = [entry["title"] for entry in board.truth if posting_key(entry["url"]) not in numbered]
    notes.metric("posting_links_numbered", f"{len(numbered)}/{len(board.truth)}")
    assert missing == []
    assert all(page.get("linksOmitted", 0) == 0 for page in board.pages)


def test_each_number_stands_on_the_line_of_its_postings_title_and_closes_the_row(board, notes):
    """A number is only useful if a reader attributes it to the right posting: it has to stand on the line of that posting's title, and close the row where the row has more lines.

    "Somewhere near the title" is not enough. That is what this test used to
    ask, and it passed on every board while two of the three were being read
    wrong: a number on a line of its own, after a row and above the next
    title, was taken by the model for the next posting's number.

    For a board captured before the page function wrote numbers this way,
    ``board.pages`` has them added (conftest.load_capture), so this passes by
    construction; it becomes a real check on the next capture.
    """
    now = where_numbers_stand(board.pages, board.truth)
    notes.metric("numbers_on_their_title_line", f"{now['on_title_line']}/{now['postings']}")
    notes.metric("rows_of_several_lines_closed_by_their_number", f"{now['closed']}/{now['several_lines']}")
    if board.repositioned:
        captured = where_numbers_stand(board.captured_pages, board.truth)
        notes.metric("as_captured_on_their_title_line", f"{captured['on_title_line']}/{captured['postings']}")
        notes.metric("as_captured_alone_on_a_line", f"{captured['alone_on_a_line']}/{captured['postings']}")
        notes.note("layout", "captured with each number only behind its whole link; shown here as the page function writes it now")
        # The capture really is of the old layout — this check would have failed on it.
        assert captured["on_title_line"] < captured["postings"]
    assert now["on_title_line"] == now["postings"]
    assert now["closed"] == now["several_lines"]


def test_posting_ids_are_recognised(board, notes):
    """Identity for these boards comes from the source's own posting ID."""
    host = board.url.split("/")[2]
    system = SYSTEM_OF_HOST[host]
    ids = [identity.source_posting_id(entry["url"]) for entry in board.truth]
    assert all(posting_id.startswith(f"{system}:") for posting_id in ids)
    assert len(set(ids)) == len(ids)
    assert all(identity.identity_of(url=entry["url"]).kind == "id" for entry in board.truth)
    notes.metric("posting_ids", f"{len(ids)} × {system}")


def test_chunks_keep_every_posting_whole(board, notes):
    """Long pages are read in overlapping pieces. Every posting — title and
    marker together — has to be whole in at least one piece."""
    pieces_total, cut = 0, []
    for page in board.pages:
        pieces = chunk_text(page["text"].strip(), settings.extraction_chunk_chars)
        pieces_total += len(pieces)
        assert all(len(piece) <= settings.extraction_chunk_chars for piece in pieces)
        for ref, entry in posting_refs(page, board.truth).items():
            if not any(title_precedes_marker(piece, ref, entry["title"]) for piece in pieces):
                cut.append(entry["title"])
    notes.metric("pieces", pieces_total)
    notes.metric("characters_per_piece_limit", settings.extraction_chunk_chars)
    assert cut == []


async def test_a_perfect_reader_stores_exactly_the_postings_on_the_page(
    board, db, scrape, make_target, use_gateway, anthropic_api, notes
):
    """With the model replaced by a reader that makes no mistakes, the stored
    records must be exactly the board's postings — once each, with their own
    links and IDs — and a second scan must change nothing."""
    anthropic_api.reader = perfect_reader(board.pages, board.truth)
    use_gateway(FakeGateway(items=board.records))
    fields = {key: value for key, value in board.target.items() if key != "url"}
    target_id = await make_target(board.url, **fields)

    await scrape(target_id)
    first = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
    assert first["status"] == "completed", (first.get("error"), first.get("partial_reasons"))

    stored = await db.job_postings.find({"target_id": target_id}).to_list(None)
    result = score(stored, board.truth)
    notes.metric("coverage", result.coverage)
    notes.metric("stored", result.stored)
    notes.metric("requests_to_the_reader", first["extraction_calls"])
    assert (result.coverage, result.precision, result.title_agreement) == (1.0, 1.0, 1.0), result.as_metrics()
    assert result.stored == len(board.truth)                      # nothing twice
    assert all(job["identity_kind"] == "id" for job in stored)    # the source's own posting IDs
    assert first["links_unresolved"] == 0

    await scrape(target_id)
    second = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
    assert (second["new_jobs"], second["jobs_updated"], second["jobs_missed"]) == (0, 0, 0)
    assert await db.job_postings.count_documents({"target_id": target_id}) == len(board.truth)


# ---------------------------------------------------------------------------
# Known gaps, found by fetching a real board. Each is an expected failure:
# when the gap is closed (and the capture refreshed) the test starts passing,
# which pytest reports as an error until the marker is removed.
# ---------------------------------------------------------------------------

GREENHOUSE = "greenhouse-gitlab"


@pytest.mark.xfail(
    strict=True,
    reason="Greenhouse pages with <button aria-label='Next page'>, not a link: only links are followed, "
           "so a 'paginated' target loads the first page only",
)
def test_button_pagination_is_followed():
    capture = load_capture(GREENHOUSE)
    assert capture.target["target_type"] == "paginated" and capture.target["max_pages"] >= 2
    assert len(capture.pages) >= 2


@pytest.mark.xfail(
    strict=True,
    reason="the page function reports no continuation for a board paged with buttons, so a scan of its "
           "first page counts as complete — and postings that move to page 2 would be marked inactive",
)
def test_a_board_that_announces_more_jobs_than_it_shows_is_not_called_complete():
    capture = load_capture(GREENHOUSE)
    page = capture.pages[0]
    announced = int(re.search(r"(\d+) jobs", page["text"]).group(1))
    shown = len(posting_refs(page, capture.truth))
    assert announced > shown, "this capture no longer shows the situation"
    # What the pipeline goes by when deciding whether the whole board was covered.
    assert page.get("nextUrl"), f"the page says {announced} jobs and shows {shown}, but reports no next page"
