"""Item 3 — the page function uses the documented Web Scraper context.

The original bug: the function destructured ``$`` from ``context``. That
property exists in apify/cheerio-scraper, not apify/web-scraper, so
``$('body')`` threw on every page and no text was ever captured.

Two layers of protection:

* a static check that the function only touches documented context
  properties (runs everywhere, instantly);
* the function executed in a real Chromium against a context that has
  exactly the documented properties (``@pytest.mark.browser``).
"""
import re

import pytest

from app.scraping.apify_gateway import PAGE_FUNCTION, build_actor_input
from tests.fakes.job_site import DECOY_HIDDEN, DECOY_SCRIPT, JOBS
from tests.helpers import plan

# https://apify.com/apify/web-scraper#page-function — "Properties of the
# context object". jQuery is present only when the injectJQuery input is on.
DOCUMENTED_CONTEXT = {
    "customData", "enqueueRequest", "env", "getValue", "globalStore", "input",
    "jQuery", "log", "request", "response", "saveSnapshot", "setValue",
    "skipLinks", "waitFor",
}

# The page function this repository shipped with, verbatim.
ORIGINAL_BROKEN_PAGE_FUNCTION = """\
async function pageFunction(context) {
    const { $, request } = context;
    return {
        url: request.url,
        text: $('body').text(),
    };
}
"""


def context_properties_used(source: str) -> set[str]:
    """Names read from ``context``: ``context.x`` and ``const { x, y } = context``."""
    code = re.sub(r"//[^\n]*", "", source)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    used = set(re.findall(r"\bcontext\.([A-Za-z_$][\w$]*)", code))
    for names in re.findall(r"\{([^{}]*)\}\s*=\s*context\b", code):
        for name in names.split(","):
            name = name.split(":")[0].split("=")[0].strip()
            if name:
                used.add(name)
    return used


# ---------------------------------------------------------------------------
# Static contract
# ---------------------------------------------------------------------------

def test_page_function_only_uses_documented_context_properties():
    used = context_properties_used(PAGE_FUNCTION)
    assert used, "the check found no context access at all — is the parser broken?"
    assert used <= DOCUMENTED_CONTEXT, (
        f"not part of the Web Scraper context: {sorted(used - DOCUMENTED_CONTEXT)}"
    )
    assert "$" not in used


def test_page_function_does_not_need_jquery_when_it_is_not_injected():
    actor_input = build_actor_input(plan("https://jobs.example.com"))
    if "jQuery" in context_properties_used(PAGE_FUNCTION):
        assert actor_input["injectJQuery"] is True
    else:
        assert actor_input["injectJQuery"] is False


def test_the_static_check_catches_the_original_bug():
    used = context_properties_used(ORIGINAL_BROKEN_PAGE_FUNCTION)
    assert used == {"$", "request"}
    assert not used <= DOCUMENTED_CONTEXT


def test_page_function_is_a_single_function_expression():
    """The Actor installs it as ``window[ns].pageFunction = <source>;`` so the
    source must be one function, optionally preceded by comments."""
    code = re.sub(r"//[^\n]*", "", PAGE_FUNCTION).strip()
    assert code.startswith("async function pageFunction(context)")
    assert code.endswith("}")
    assert len(re.findall(r"^(?:async\s+)?function\s", code, flags=re.M)) == 1


# ---------------------------------------------------------------------------
# Executed in a real browser
# ---------------------------------------------------------------------------

@pytest.mark.browser
async def test_page_function_captures_the_rendered_page(web_scraper, job_site):
    url = job_site.url("/careers")
    result = await web_scraper.crawl(build_actor_input(plan(url)))

    assert len(result.items) == 1
    record = result.items[0]
    assert record["#error"] is False, record["#debug"]["errorMessages"]
    assert record["url"] == url and record["loadedUrl"] == url
    assert record["title"] == "Careers"
    assert record["#debug"]["statusCode"] == 200

    text = record["text"]
    for job in JOBS:
        assert job.title in text and job.company in text and job.summary in text
    # Rendered text only: hidden elements and script source are not postings.
    assert DECOY_HIDDEN not in text
    assert DECOY_SCRIPT not in text
    # Block elements are separated, so each field sits on its own line, and a
    # linked title carries the number of its link.
    lines = text.splitlines()
    title_line = next(line for line in lines if line.startswith("Senior Backend Engineer"))
    marker = re.fullmatch(r"Senior Backend Engineer \[L(\d+)\]", title_line)
    assert marker, title_line
    links = {link["ref"]: link["url"] for link in record["links"]}
    assert links[int(marker.group(1))] == job_site.url("/jobs/1001")
    assert "Acme Corp | Berlin, Germany | €80k–€100k | Posted 2026-11-01" in lines
    assert record["kind"] == "listing" and record["pageNo"] == 1 and record["enqueued"] == []
    assert any("listing page" in line and "characters" in line for line in result.log)


@pytest.mark.browser
async def test_the_original_page_function_fails_in_this_harness(web_scraper, job_site):
    """The guard guards: the shipped bug reproduces here the way the Actor's
    source says it behaves — every page errors after its retries, the crawl
    still finishes, and no text comes back."""
    actor_input = build_actor_input(plan(job_site.url("/careers")))
    actor_input["pageFunction"] = ORIGINAL_BROKEN_PAGE_FUNCTION

    result = await web_scraper.crawl(actor_input)

    assert len(result.items) == 1
    record = result.items[0]
    assert record["#error"] is True
    assert "text" not in record
    assert record["#debug"]["retryCount"] == actor_input["maxRequestRetries"]
    assert all("$ is not a function" in m for m in record["#debug"]["errorMessages"])


@pytest.mark.browser
async def test_emulator_reports_blocked_and_missing_pages_like_the_actor(web_scraper, job_site):
    blocked = await web_scraper.crawl(build_actor_input(plan(job_site.url("/forbidden"))))
    assert blocked.items[0]["#error"] is True
    assert "403" in blocked.items[0]["#debug"]["errorMessages"][0]

    # A 404 page still renders, so the page function runs; the status is in #debug.
    missing = await web_scraper.crawl(build_actor_input(plan(job_site.url("/missing"))))
    assert missing.items[0]["#error"] is False
    assert missing.items[0]["#debug"]["statusCode"] == 404
