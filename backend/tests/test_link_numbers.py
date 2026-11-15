"""A link's number is written where a reader attributes it to the right posting.

The model is given the page as text, with every link's number written into
it (``[L12]``), and answers with numbers. Whether a posting ends up with its
own link — and its own location — therefore depends on *where* in the text
the numbers stand. Two rules, each found by having Claude Haiku read real
boards (tests/live/test_session_readings.py):

* **The number stands at the end of the first line of the link's text.**
  It used to be appended to the link element. On boards where a whole row is
  one link — title on the first line, location below — it then stood on a
  line of its own after the row, directly above the next title, and was read
  as the next posting's number: on a Greenhouse and an Ashby board nearly
  every posting was stored with its neighbour's link, in two independent
  readings each.
* **A link with more than one line of text gets its number once more behind
  it.** With the number only on the first line nothing marks where a row
  ends; on a long Lever board read in pieces, a piece that started in the
  middle of a row had every location taken from the row above.

Every test here runs the real page function in Chromium.
"""
import re

import pytest

from app.scraping.apify_gateway import PAGE_FUNCTION, build_actor_input
from tests.fakes.anthropic_api import read_row_postings, row_reader
from tests.fakes.gateway import FakeGateway
from tests.fakes.job_site import BOARD_JOBS, LINK_LAYOUTS, link_layout_path
from tests.helpers import plan

pytestmark = pytest.mark.browser

# The placement this repository had: the number appended to the link element, nothing else.
NUMBER_AFTER_THE_WHOLE_LINK = "anchor.appendChild(document.createTextNode(` [L${ref}]`));"


def page_function_with_the_number_after_the_whole_link() -> str:
    """The current page function with only the placement put back as it was."""
    current = "numbered.push({ anchor, ref });"
    assert PAGE_FUNCTION.count(current) == 1
    return PAGE_FUNCTION.replace(current, NUMBER_AFTER_THE_WHOLE_LINK)


async def fetch(web_scraper, url: str, *, page_function: str | None = None) -> dict:
    actor_input = build_actor_input(plan(url))
    if page_function is not None:
        actor_input["pageFunction"] = page_function
    result = await web_scraper.crawl(actor_input)
    assert len(result.items) == 1
    record = result.items[0]
    assert record["#error"] is False, record["#debug"]["errorMessages"]
    return record


def lines_of(record: dict) -> list[str]:
    return [line.strip() for line in record["text"].splitlines() if line.strip()]


@pytest.fixture(scope="module")
def layouts_url(job_site) -> str:
    return job_site.url("/link-layouts")


def number_of(record: dict, url: str) -> int:
    return next(link["ref"] for link in record["links"] if link["url"] == url)


@pytest.mark.parametrize("layout", list(LINK_LAYOUTS))
async def test_a_link_reads_with_its_number_on_the_first_line_and_closing_it(layout, web_scraper, job_site, layouts_url):
    """Each layout reads exactly as written down next to it in LINK_LAYOUTS."""
    _, expected = LINK_LAYOUTS[layout]
    record = await fetch(web_scraper, layouts_url)
    ref = number_of(record, job_site.url(link_layout_path(layout)))
    expected = [line.format(n=ref) for line in expected]

    lines = lines_of(record)
    at = lines.index(expected[0])
    assert lines[at : at + len(expected)] == expected
    # Nowhere else, and not once more than written down.
    assert record["text"].count(f"[L{ref}]") == sum(line.count(f"[L{ref}]") for line in expected)


async def test_a_number_alone_on_a_line_always_closes_the_row_above_it(web_scraper, job_site, layouts_url):
    """A number on a line of its own is harmless only as the second of a pair:
    the same number must stand on a line of text above it, with no other
    link's number in between. Alone, it is read as the next row's number."""
    record = await fetch(web_scraper, layouts_url)
    icon = number_of(record, job_site.url(link_layout_path("icon")))
    open_number = None
    for line in lines_of(record):
        numbers = [int(number) for number in re.findall(r"\[L(\d+)\]", line)]
        if re.fullmatch(r"\[L\d+\]", line):
            if numbers[0] != icon:
                assert numbers[0] == open_number, f"[L{numbers[0]}] stands alone after text numbered {open_number}"
        elif numbers:
            open_number = numbers[-1]


async def test_text_that_is_not_rendered_is_not_read(web_scraper, layouts_url):
    record = await fetch(web_scraper, layouts_url)
    for unrendered in ("Hidden label", "Unseen label", "Icon label", "Canvas fallback", "Hidden shift", "Hidden place"):
        assert unrendered not in record["text"]


async def test_every_numbered_link_has_its_number_in_the_text(web_scraper, layouts_url):
    """Moving numbers about must not lose one."""
    record = await fetch(web_scraper, layouts_url)
    in_text = {int(number) for number in re.findall(r"\[L(\d+)\]", record["text"])}
    assert in_text == {link["ref"] for link in record["links"]}


async def test_a_two_line_next_link_is_still_recognised(web_scraper, job_site):
    """The label of a pagination link is read without its number, wherever the number stands."""
    record = await fetch(web_scraper, job_site.url("/pagination/label-two-lines"))
    assert record["nextUrl"] == job_site.url("/pagination/target")


# ---------------------------------------------------------------------------
# End to end: a board of row links, read by lines
# ---------------------------------------------------------------------------

async def test_every_posting_of_a_row_link_board_is_stored_with_its_own_link(
    db, scrape, make_target, use_gateway, anthropic_api, web_scraper, job_site
):
    url = job_site.url("/rows")
    record = await fetch(web_scraper, url)
    use_gateway(FakeGateway(items=[record]))
    anthropic_api.reader = row_reader
    target_id = await make_target(url)

    await scrape(target_id)

    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["status"] == "completed", (session.get("error"), session.get("partial_reasons"))
    stored = {job["title"]: job["url"] async for job in db.job_postings.find({"target_id": target_id})}
    assert stored == {job.title: job_site.url(f"/jobs/{job.id}") for job in BOARD_JOBS}


async def test_the_reader_reproduces_the_bug_with_the_number_after_the_whole_link(web_scraper, job_site):
    """The guard guards: with the old placement the same reader gives most
    postings their neighbour's link, as the model did on the real boards."""
    url = job_site.url("/rows")
    record = await fetch(web_scraper, url, page_function=page_function_with_the_number_after_the_whole_link())
    links = {link["ref"]: link["url"] for link in record["links"]}

    read = {job["title"]: links.get(job.get("link_ref")) for job in read_row_postings(record["text"])}

    own = {job.title: job_site.url(f"/jobs/{job.id}") for job in BOARD_JOBS}
    assert set(read) == set(own)
    right = [title for title in own if read[title] == own[title]]
    neighbours = [
        title for index, job in enumerate(BOARD_JOBS)
        if index and read[(title := job.title)] == own[BOARD_JOBS[index - 1].title]
    ]
    assert right == []
    assert len(neighbours) == len(BOARD_JOBS) - 1 and read[BOARD_JOBS[0].title] is None
