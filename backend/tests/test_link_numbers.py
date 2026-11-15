"""A link's number is written where a reader attributes it to the right posting.

The model is given the page as text, with every link's number written into
it (``[L12]``), and answers with numbers. Whether a posting ends up with its
own link therefore depends on *where* in the text its link's number stands.

The bug this guards against: the number was appended to the link element.
On boards where a whole row is one link — title on the first line, location
below — it then stood on a line of its own after the row, directly above the
next title. Claude Haiku, reading real Greenhouse and Ashby boards, took it
for the next posting's number: 12 of 50 and 15 of 33 postings kept their own
link, in two independent readings each (tests/live/test_session_readings.py).

The rule now: the number stands at the end of the first line of the link's
text. Every test here runs the real page function in Chromium.
"""
import re

import pytest

from app.scraping.apify_gateway import PAGE_FUNCTION, build_actor_input
from tests.fakes.anthropic_api import read_row_postings, row_reader
from tests.fakes.gateway import FakeGateway
from tests.fakes.job_site import BOARD_JOBS, LINK_LAYOUTS, link_layout_path
from tests.helpers import plan

pytestmark = pytest.mark.browser

# The placement this repository had: the number appended to the link element.
NUMBER_AFTER_THE_WHOLE_LINK = "anchor.appendChild(document.createTextNode(` [L${ref}]`));"


def page_function_with_the_number_after_the_whole_link() -> str:
    """The current page function with only the placement put back as it was."""
    current = "numbered.push({ anchor, ref });"
    assert PAGE_FUNCTION.count(current) == 1
    return PAGE_FUNCTION.replace(current, NUMBER_AFTER_THE_WHOLE_LINK).replace(
        "for (const entry of numbered) entry.place = endOfFirstLine(entry.anchor);", ""
    )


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


@pytest.mark.parametrize("layout", [name for name, (title, _) in LINK_LAYOUTS.items() if title])
async def test_the_number_stands_at_the_end_of_the_links_first_line(layout, web_scraper, job_site, layouts_url):
    title, _ = LINK_LAYOUTS[layout]
    record = await fetch(web_scraper, layouts_url)
    ref = next(link["ref"] for link in record["links"] if link["url"] == job_site.url(link_layout_path(layout)))

    lines = lines_of(record)
    assert f"{title} [L{ref}]" in lines, [line for line in lines if title in line or f"[L{ref}]" in line]
    # Never on a line of its own: that is where it gets read as the next row's number.
    assert f"[L{ref}]" not in lines


async def test_a_row_link_reads_title_and_number_then_the_rest(web_scraper, job_site, layouts_url):
    """The three row layouts as the model gets them, line by line."""
    record = await fetch(web_scraper, layouts_url)
    ref = {link["url"]: link["ref"] for link in record["links"]}
    lines = lines_of(record)

    def following(first: str, count: int) -> list[str]:
        at = lines.index(first)
        return lines[at : at + count]

    greenhouse = ref[job_site.url(link_layout_path("row-of-paragraphs"))]
    assert following(f"Director, Support [L{greenhouse}]", 2) == [
        f"Director, Support [L{greenhouse}]", "Bangalore, India",
    ]
    ashby = ref[job_site.url(link_layout_path("row-with-heading"))]
    assert following(f"Account Executive [L{ashby}]", 2) == [
        f"Account Executive [L{ashby}]", "GTM • Singapore • Full time",
    ]
    # A button and the row with the same address carry the same number.
    lever = ref[job_site.url(link_layout_path("row-with-apply-button"))]
    assert following(f"Apply [L{lever}]", 3) == [
        f"Apply [L{lever}]", f"Business Partner [L{lever}]", "ON-SITE — FULL-TIMELONDON",
    ]


async def test_text_that_is_not_rendered_is_not_the_first_line(web_scraper, job_site, layouts_url):
    record = await fetch(web_scraper, layouts_url)
    ref = next(
        link["ref"] for link in record["links"]
        if link["url"] == job_site.url(link_layout_path("unrendered-text-first"))
    )
    text = record["text"]
    # The number was not written into the hidden label, where it would be lost.
    assert text.count(f"[L{ref}]") == 1
    for unrendered in ("Hidden label", "Unseen label", "Icon label", "Canvas fallback"):
        assert unrendered not in text


async def test_a_link_without_text_still_carries_its_number(web_scraper, job_site, layouts_url):
    record = await fetch(web_scraper, layouts_url)
    ref = next(link["ref"] for link in record["links"] if link["url"] == job_site.url(link_layout_path("icon")))
    assert record["text"].count(f"[L{ref}]") == 1


async def test_every_numbered_link_has_its_number_in_the_text_exactly_as_often_as_it_occurs(
    web_scraper, job_site, layouts_url
):
    """Moving a number must not lose or duplicate one."""
    record = await fetch(web_scraper, layouts_url)
    markers = [int(number) for number in re.findall(r"\[L(\d+)\]", record["text"])]
    assert sorted(set(markers)) == [link["ref"] for link in record["links"]]
    lever = next(
        link["ref"] for link in record["links"]
        if link["url"] == job_site.url(link_layout_path("row-with-apply-button"))
    )
    assert {ref: markers.count(ref) for ref in set(markers)} == {
        link["ref"]: 2 if link["ref"] == lever else 1 for link in record["links"]
    }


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
