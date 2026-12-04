"""Item 6 — what a scrape may load is defined, bounded and followed exactly.

Three layers:

* the plan (``crawl_plan.plan_for``): target types, limits, the operator cap;
* the Actor input built from it;
* the page function executed in a real Chromium against the fixture board
  (``@pytest.mark.browser``): which links it numbers, which pages it queues,
  and where it stops.
"""
import re

import pytest

from app.scraping import crawl_plan
from app.scraping.apify_gateway import build_actor_input, parse_page_record
from app.scraping.crawl_plan import InvalidTarget, plan_for
from tests.fakes.job_site import BOARD_JOBS, DECOY_HIDDEN, PAGINATION_STYLES
from tests.helpers import plan

URL = "https://jobs.example.com/careers"


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def test_supported_target_types_are_exactly_these():
    assert set(crawl_plan.TARGET_TYPES) == {"single_page", "paginated"}
    assert crawl_plan.DEFAULT_TARGET_TYPE == "single_page"


def test_a_target_without_crawl_settings_is_one_page_and_follows_nothing():
    # Targets created before these settings existed look like this.
    legacy = plan_for({"url": URL})
    assert legacy.target_type == "single_page"
    assert (legacy.max_listing_pages, legacy.max_detail_pages, legacy.page_budget) == (1, 0, 1)
    assert not legacy.follows_pagination and not legacy.follows_details
    assert not legacy.capped_by_settings


def test_single_page_ignores_a_page_count_and_paginated_uses_it():
    assert plan_for({"url": URL, "target_type": "single_page", "max_pages": 50}).page_budget == 1
    paginated = plan_for({"url": URL, "target_type": "paginated", "max_pages": 7})
    assert paginated.follows_pagination and paginated.max_listing_pages == 7
    assert paginated.page_budget == 7
    assert plan_for({"url": URL, "target_type": "paginated"}).max_listing_pages == crawl_plan.DEFAULT_MAX_PAGES


def test_posting_pages_need_a_pattern_and_count_towards_the_budget():
    without = plan_for({"url": URL, "max_detail_pages": 30})
    assert not without.follows_details and without.page_budget == 1

    with_pattern = plan_for(
        {"url": URL, "target_type": "paginated", "max_pages": 3,
         "detail_url_pattern": "https://jobs.example.com/jobs/*", "max_detail_pages": 12}
    )
    assert with_pattern.follows_details
    assert with_pattern.page_budget == 3 + 12

    switched_off = plan_for({"url": URL, "detail_url_pattern": "https://x.example/*", "max_detail_pages": 0})
    assert not switched_off.follows_details and switched_off.detail_url_pattern == ""


def test_the_operator_cap_wins_over_a_targets_own_numbers(app_settings):
    app_settings.max_pages_per_scrape = 8
    capped = plan_for(
        {"url": URL, "target_type": "paginated", "max_pages": 5,
         "detail_url_pattern": "https://jobs.example.com/jobs/*", "max_detail_pages": 100}
    )
    # Listing pages are kept first — they are what finds postings at all.
    assert (capped.max_listing_pages, capped.max_detail_pages, capped.page_budget) == (5, 3, 8)
    assert capped.capped_by_settings

    app_settings.max_pages_per_scrape = 2
    tight = plan_for(
        {"url": URL, "target_type": "paginated", "max_pages": 5,
         "detail_url_pattern": "https://jobs.example.com/jobs/*", "max_detail_pages": 100}
    )
    assert (tight.max_listing_pages, tight.max_detail_pages, tight.page_budget) == (2, 0, 2)
    assert tight.capped_by_settings and not tight.follows_details


@pytest.mark.parametrize("value, expected", [(0, 1), (-5, 1), (10**9, crawl_plan.MAX_PAGES_LIMIT), ("abc", 10), (None, 10)])
def test_out_of_range_page_counts_are_clamped_not_trusted(value, expected, app_settings):
    app_settings.max_pages_per_scrape = 10**6
    assert plan_for({"url": URL, "target_type": "paginated", "max_pages": value}).max_listing_pages == expected


@pytest.mark.parametrize(
    "target, fragment",
    [
        ({"url": "ftp://jobs.example.com"}, "http:// or https://"),
        ({"url": "javascript:alert(1)"}, "http:// or https://"),
        ({"url": "not a url"}, "http:// or https://"),
        ({"url": ""}, "http:// or https://"),
        ({"url": URL, "target_type": "infinite_scroll"}, "Unknown target type"),
        ({"url": URL, "detail_url_pattern": "/jobs/*"}, "full URL glob"),
        ({"url": URL, "detail_url_pattern": "https://x.example/" + "a" * 600}, "too long"),
    ],
)
def test_unusable_targets_are_refused_with_a_reason(target, fragment):
    with pytest.raises(InvalidTarget, match=re.escape(fragment)):
        plan_for(target)


# ---------------------------------------------------------------------------
# The Actor input
# ---------------------------------------------------------------------------

def test_actor_input_carries_the_plan_and_the_platform_stop():
    actor_input = build_actor_input(
        plan(URL, target_type="paginated", max_pages=4,
             detail_url_pattern="https://jobs.example.com/jobs/*", max_detail_pages=9,
             next_page_selector="a.more")
    )
    assert actor_input["startUrls"] == [{"url": URL, "userData": {"kind": "listing", "pageNo": 1}}]
    assert actor_input["customData"] == {
        "followPagination": True, "maxListingPages": 4, "nextPageSelector": "a.more",
        "detailUrlPattern": "https://jobs.example.com/jobs/*", "maxDetailPages": 9,
    }
    # The platform's own ceilings match the plan's budget exactly.
    assert actor_input["maxPagesPerCrawl"] == actor_input["maxResultsPerCrawl"] == 13
    # The Actor follows no links by itself; only the page function queues pages.
    assert actor_input["linkSelector"] == ""


def test_single_page_input_cannot_load_a_second_page():
    actor_input = build_actor_input(plan(URL))
    assert actor_input["maxPagesPerCrawl"] == 1
    assert actor_input["customData"]["followPagination"] is False
    assert actor_input["customData"]["detailUrlPattern"] == ""


# ---------------------------------------------------------------------------
# The page function, in a browser
# ---------------------------------------------------------------------------

def records(result):
    return [parse_page_record(item) for item in result.items]


@pytest.mark.browser
async def test_single_page_target_loads_one_page_but_notes_the_next_link(web_scraper, job_site):
    result = await web_scraper.crawl(build_actor_input(plan(job_site.url("/jobs?page=1"))))

    (page,) = records(result)
    assert result.pages_loaded == 1
    assert page.kind == "listing" and page.page_no == 1
    assert page.next_url == job_site.url("/jobs?page=2") and not page.next_enqueued
    assert page.enqueued == ()


@pytest.mark.browser
async def test_paginated_target_follows_next_links_to_the_end(web_scraper, job_site):
    result = await web_scraper.crawl(
        build_actor_input(plan(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10))
    )

    pages = records(result)
    assert [(p.url, p.page_no) for p in pages] == [
        (job_site.url("/jobs?page=1"), 1),  # rel="next", labelled "Continue"
        (job_site.url("/jobs?page=2"), 2),  # labelled "Next ›"
        (job_site.url("/jobs?page=3"), 3),  # no next link: the end
    ]
    assert [p.next_enqueued for p in pages] == [True, True, False]
    assert pages[-1].next_url is None
    # Numbered page links ("1 2 3") and "Previous" were not mistaken for "next".
    assert result.pages_loaded == 3
    titles = [job.title for job in BOARD_JOBS]
    text = "\n".join(p.text for p in pages)
    assert all(title in text for title in titles)


@pytest.mark.browser
async def test_pagination_stops_at_the_page_limit_and_says_where_it_continues(web_scraper, job_site):
    result = await web_scraper.crawl(
        build_actor_input(plan(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=2))
    )

    pages = records(result)
    assert [p.page_no for p in pages] == [1, 2]
    assert pages[1].next_url == job_site.url("/jobs?page=3") and not pages[1].next_enqueued
    assert pages[1].enqueued == ()


@pytest.mark.browser
@pytest.mark.parametrize("style", ["rel-next", "rel-next-link", "label", "label-arrow", "arrow-only", "older", "aria"])
async def test_common_next_page_links_are_recognised(web_scraper, job_site, style):
    result = await web_scraper.crawl(
        build_actor_input(plan(job_site.url(f"/pagination/{style}"), target_type="paginated", max_pages=5))
    )
    pages = records(result)
    assert [p.url for p in pages] == [job_site.url(f"/pagination/{style}"), job_site.url("/pagination/target")]
    assert pages[0].next_enqueued and pages[1].page_no == 2


@pytest.mark.browser
@pytest.mark.parametrize("style", ["disabled", "other-site", "self", "unrelated", "none", "custom"])
async def test_links_that_are_not_a_usable_next_page_are_not_followed(web_scraper, job_site, style):
    assert style in PAGINATION_STYLES
    result = await web_scraper.crawl(
        build_actor_input(plan(job_site.url(f"/pagination/{style}"), target_type="paginated", max_pages=5))
    )
    (page,) = records(result)
    assert page.next_url is None and not page.next_enqueued


@pytest.mark.browser
async def test_a_site_specific_next_link_can_be_named_with_a_selector(web_scraper, job_site):
    result = await web_scraper.crawl(
        build_actor_input(
            plan(job_site.url("/pagination/custom"), target_type="paginated", max_pages=5,
                 next_page_selector="a.pager-forward")
        )
    )
    pages = records(result)
    assert [p.url for p in pages] == [job_site.url("/pagination/custom"), job_site.url("/pagination/target")]


@pytest.mark.browser
async def test_posting_pages_matching_the_pattern_are_opened_once_each(web_scraper, job_site):
    result = await web_scraper.crawl(
        build_actor_input(
            plan(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10,
                 detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=50)
        )
    )

    pages = records(result)
    listing = [p for p in pages if p.kind == "listing"]
    detail = [p for p in pages if p.kind == "detail"]
    assert len(listing) == 3
    # Exactly the twelve postings: not /jobs?page=N, not /jobs/<id>/apply, and
    # not a second time through the "similar jobs" links on posting pages.
    assert sorted(p.url for p in detail) == sorted(job_site.url(f"/jobs/{job.id}") for job in BOARD_JOBS)
    assert sum(p.detail_links_skipped for p in listing) == 0
    # Posting pages queue nothing themselves.
    assert all(p.enqueued == () for p in detail)
    # Every queued page came back.
    queued = {url for p in pages for url in p.enqueued}
    assert queued <= {p.url for p in pages}
    assert result.pages_loaded == 15 == build_actor_input(
        plan(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=3,
             detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=12)
    )["maxPagesPerCrawl"]


@pytest.mark.browser
async def test_posting_page_limit_is_shared_by_all_listing_pages(web_scraper, job_site):
    result = await web_scraper.crawl(
        build_actor_input(
            plan(job_site.url("/jobs?page=1"), target_type="paginated", max_pages=10,
                 detail_url_pattern=job_site.url("/jobs/*"), max_detail_pages=5)
        )
    )

    pages = records(result)
    listing = sorted((p for p in pages if p.kind == "listing"), key=lambda p: p.page_no)
    detail = [p for p in pages if p.kind == "detail"]
    assert len(detail) == 5
    # Page 1 queued its 4, page 2 one more, and the rest were counted, not dropped.
    assert [len([u for u in p.enqueued if "/jobs/" in u]) for p in listing] == [4, 1, 0]
    assert [p.detail_links_skipped for p in listing] == [0, 3, 4]
    assert result.pages_loaded == 8


@pytest.mark.browser
async def test_double_star_matches_across_path_segments(web_scraper, job_site):
    one_segment = await web_scraper.crawl(
        build_actor_input(plan(job_site.url("/jobs/2001"), detail_url_pattern=job_site.url("/jobs/*"),
                               max_detail_pages=50))
    )
    any_depth = await web_scraper.crawl(
        build_actor_input(plan(job_site.url("/jobs/2001"), detail_url_pattern=job_site.url("/jobs/**"),
                               max_detail_pages=50))
    )
    opened = lambda result: sorted(p.url for p in records(result) if p.kind == "detail")  # noqa: E731
    apply_page = job_site.url("/jobs/2001/apply")
    assert apply_page not in opened(one_segment)
    assert apply_page in opened(any_depth)


@pytest.mark.browser
async def test_links_are_numbered_once_and_markers_match_the_table(web_scraper, job_site):
    result = await web_scraper.crawl(build_actor_input(plan(job_site.url("/links?count=5"))))

    (page,) = records(result)
    # /l/0 appears twice on the page and has one number; the link back to this
    # very page has none.
    urls = list(page.links.values())
    assert urls.count(job_site.url("/l/0")) == 1
    assert job_site.url("/links?count=5") not in urls
    # Navigation links are numbered too — which is fine: a number only means
    # something when the model attaches it to a posting.
    assert job_site.url("/about") in urls
    for ref, url in page.links.items():
        assert f"[L{ref}]" in page.text
    assert re.search(r"link 3 \[L(\d+)\]", page.text)
    ref = int(re.search(r"link 3 \[L(\d+)\]", page.text).group(1))
    assert page.links[ref] == job_site.url("/l/3")
    again = int(re.search(r"again \[L(\d+)\]", page.text).group(1))
    assert page.links[again] == job_site.url("/l/0")
    assert DECOY_HIDDEN not in page.text


@pytest.mark.browser
async def test_a_page_with_more_links_than_the_table_holds_says_so(web_scraper, job_site):
    result = await web_scraper.crawl(build_actor_input(plan(job_site.url("/links?count=1600"))))

    (page,) = records(result)
    assert len(page.links) == 1500
    assert page.links_omitted >= 100
    assert "[L1500]" in page.text and "[L1501]" not in page.text


@pytest.mark.browser
async def test_a_posting_that_redirects_keeps_the_address_it_was_linked_as(web_scraper, job_site):
    actor_input = build_actor_input(plan(job_site.url("/moved")))
    actor_input["startUrls"][0]["userData"] = {"kind": "detail"}

    (page,) = records(await web_scraper.crawl(actor_input))

    assert page.kind == "detail"
    assert page.url == job_site.url("/moved")           # what the board linked to
    assert page.loaded_url == job_site.url("/jobs/2001")  # where the content came from
    assert page.source_url == job_site.url("/jobs/2001")
