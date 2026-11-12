"""Item 3 — the gateway speaks correct Apify: valid Actor input, run status
checked, errors translated into something an operator can act on.

The real ``apify-client`` SDK runs here against a local Apify API
(tests/fakes/apify_platform.py), so the HTTP requests are the ones production
would send.
"""
import json
from pathlib import Path

import pytest

from app.scraping.apify_gateway import (
    ACTOR_ID,
    PAGE_FUNCTION,
    ApifyError,
    ApifyGateway,
    build_actor_input,
    parse_page_record,
)
from tests.fakes.apify_platform import VALID_TOKEN, FakeApifyPlatform, ScriptedRun
from tests.fakes.gateway import failed_page, ok_page
from tests.helpers import plan

SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures" / "web_scraper_input_fields.json").read_text()
)
PY_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}


@pytest.fixture
def platform():
    server = FakeApifyPlatform().start()
    try:
        yield server
    finally:
        server.stop()


def gateway_for(platform, token=VALID_TOKEN) -> ApifyGateway:
    return ApifyGateway(token, api_url=platform.api_url, max_retries=1, min_delay_between_retries_millis=1)


# ---------------------------------------------------------------------------
# Actor input
# ---------------------------------------------------------------------------

def test_actor_input_uses_only_real_input_fields_with_the_right_types():
    """`maxItems` and `maxRequestsPerCrawl` — what the code used to send — are
    not Web Scraper fields; the platform ignored them, so the page cap did
    nothing."""
    actor_input = build_actor_input(
        plan("https://jobs.example.com/careers", target_type="paginated", max_pages=7)
    )

    unknown = set(actor_input) - set(SCHEMA["fields"])
    assert not unknown, f"not in the Web Scraper input schema: {sorted(unknown)}"
    for key, value in actor_input.items():
        expected = PY_TYPES[SCHEMA["fields"][key]]
        assert isinstance(value, expected) and not (expected is int and isinstance(value, bool)), key
    for required in SCHEMA["required"]:
        assert required in actor_input

    assert "maxItems" not in actor_input and "maxRequestsPerCrawl" not in actor_input
    assert actor_input["maxPagesPerCrawl"] == 7
    assert actor_input["maxResultsPerCrawl"] == 7
    assert actor_input["startUrls"] == [
        {"url": "https://jobs.example.com/careers", "userData": {"kind": "listing", "pageNo": 1}}
    ]
    assert actor_input["pageFunction"] == PAGE_FUNCTION
    # The Actor follows no links by itself; the page function queues exactly
    # what the plan (in customData) allows.
    assert actor_input["linkSelector"] == ""
    assert actor_input["customData"] == {
        "followPagination": True, "maxListingPages": 7, "nextPageSelector": "",
        "detailUrlPattern": "", "maxDetailPages": 0,
    }


def test_the_schema_snapshot_itself_rejects_the_old_field_names():
    assert "maxItems" not in SCHEMA["fields"]
    assert "maxRequestsPerCrawl" not in SCHEMA["fields"]
    assert SCHEMA["fields"]["maxPagesPerCrawl"] == "integer"


# ---------------------------------------------------------------------------
# Talking to the API
# ---------------------------------------------------------------------------

async def test_start_sends_the_input_to_web_scraper_with_run_limits(platform):
    platform.script(ScriptedRun(items=[ok_page("https://x.example", "text")]))
    gateway = gateway_for(platform)
    actor_input = build_actor_input(plan("https://x.example"))

    run = await gateway.start_web_scraper(actor_input, timeout_secs=120, memory_mbytes=2048)

    assert ACTOR_ID == "apify/web-scraper"
    assert run.id == "run0001" and run.dataset_id == "dataset0001"
    assert run.console_url == "https://console.apify.com/actors/runs/run0001"
    assert platform.last_input == actor_input
    request = platform.start_requests[-1]
    assert request["query"] == {"timeout": "120", "memory": "2048"}
    assert request["content_type"].startswith("application/json")


async def test_wait_reports_the_terminal_status(platform):
    gateway = gateway_for(platform)
    for status, message in [
        ("SUCCEEDED", None),
        ("FAILED", "Actor process exited with a non-zero code"),
        ("TIMED-OUT", "Actor run timed out"),
        ("ABORTED", "Actor run was aborted"),
    ]:
        platform.script(ScriptedRun(status=status, status_message=message, duration=0.05))
        started = await gateway.start_web_scraper(build_actor_input(plan("https://x.example")), timeout_secs=60)
        finished = await gateway.wait_for_finish(started.id, wait_secs=10)
        assert finished.status == status and finished.finished
        assert finished.succeeded is (status == "SUCCEEDED")
        assert finished.status_message == message
        assert finished.usage_usd == 0.012


async def test_wait_gives_up_on_a_run_that_does_not_finish_and_it_can_be_aborted(platform):
    platform.script(ScriptedRun(hang=True))
    gateway = gateway_for(platform)
    started = await gateway.start_web_scraper(build_actor_input(plan("https://x.example")), timeout_secs=60)

    still_running = await gateway.wait_for_finish(started.id, wait_secs=1)
    assert still_running.status == "RUNNING" and not still_running.finished

    await gateway.abort(started.id)
    assert platform.aborted == [started.id]
    assert (await gateway.wait_for_finish(started.id, wait_secs=1)).status == "ABORTED"


async def test_page_records_distinguish_results_from_failed_pages(platform):
    platform.script(
        ScriptedRun(
            items=[
                ok_page("https://x.example/a", "Engineer wanted", title="Jobs"),
                failed_page("https://x.example/b", "TypeError: $ is not a function\n    at pageFunction"),
                {**ok_page("https://x.example/c", "Not found"),
                 "#debug": {"url": "https://x.example/c", "loadedUrl": "https://x.example/c", "statusCode": 404}},
            ]
        )
    )
    gateway = gateway_for(platform)
    run = await gateway.start_web_scraper(build_actor_input(plan("https://x.example/a")), timeout_secs=60)
    run = await gateway.wait_for_finish(run.id, wait_secs=5)

    records = await gateway.page_records(run.dataset_id, limit=10)
    ok, js_error, http_error = records

    assert (ok.url, ok.title, ok.text, ok.status_code, ok.failed) == (
        "https://x.example/a", "Jobs", "Engineer wanted", 200, False,
    )
    assert js_error.failed and js_error.url == "https://x.example/b" and js_error.text == ""
    assert js_error.error_messages[0].startswith("TypeError: $ is not a function")
    assert http_error.failed and http_error.error_messages == ("The page answered with HTTP 404.",)

    assert len(await gateway.page_records(run.dataset_id, limit=2)) == 2


async def test_log_tail_returns_the_end_of_the_log_and_never_raises(platform):
    platform.script(ScriptedRun(status="FAILED", log="line 1\n" + "x" * 3000 + "\nERROR out of memory"))
    gateway = gateway_for(platform)
    run = await gateway.start_web_scraper(build_actor_input(plan("https://x.example")), timeout_secs=60)
    await gateway.wait_for_finish(run.id, wait_secs=5)

    tail = await gateway.log_tail(run.id, max_chars=200)
    assert tail.endswith("ERROR out of memory") and len(tail) == 200
    assert await gateway.log_tail("no-such-run") == ""


# ---------------------------------------------------------------------------
# Errors are translated for the operator
# ---------------------------------------------------------------------------

async def test_invalid_token_says_which_setting_to_check(platform):
    gateway = gateway_for(platform, token="apify_api_WRONG")
    with pytest.raises(ApifyError) as excinfo:
        await gateway.start_web_scraper(build_actor_input(plan("https://x.example")), timeout_secs=60)
    message = str(excinfo.value)
    assert "401" in message and "APIFY_TOKEN" in message
    assert "apify_api_WRONG" not in message  # never echo the credential


@pytest.mark.parametrize(
    "failure, expected",
    [
        ((402, "not-enough-usage-to-run-paid-actor", "You have exceeded your monthly usage limit."),
         ["402", "monthly usage limit", "credit"]),
        ((403, "insufficient-permissions", "Token lacks the permission to run Actors."),
         ["403", "Token lacks the permission"]),
        ((429, "rate-limit-exceeded", "Too many requests"), ["rate limit"]),
        ((400, "invalid-input", "Field input.pageFunction is required"),
         ["400", "invalid-input", "pageFunction is required"]),
    ],
)
async def test_api_refusals_keep_apifys_reason(platform, failure, expected):
    platform.fail_start_with = failure
    with pytest.raises(ApifyError) as excinfo:
        await gateway_for(platform).start_web_scraper(
            build_actor_input(plan("https://x.example")), timeout_secs=60
        )
    for fragment in expected:
        assert fragment in str(excinfo.value)


async def test_input_with_unknown_fields_would_be_caught_by_the_test_platform(platform):
    """Demonstrates the strictness that keeps misspelt limits out."""
    actor_input = build_actor_input(plan("https://x.example"))
    actor_input["maxItems"] = 50
    with pytest.raises(ApifyError, match="input.maxItems is not allowed"):
        await gateway_for(platform).start_web_scraper(actor_input, timeout_secs=60)


async def test_unreachable_api_is_reported_as_a_network_problem():
    gateway = ApifyGateway(VALID_TOKEN, api_url="http://127.0.0.1:1", max_retries=1, min_delay_between_retries_millis=1)
    with pytest.raises(ApifyError, match="Could not reach the Apify API"):
        await gateway.start_web_scraper(build_actor_input(plan("https://x.example")), timeout_secs=60)


# ---------------------------------------------------------------------------
# Record parsing details
# ---------------------------------------------------------------------------

def test_parse_page_record_tolerates_sparse_records():
    record = parse_page_record({"#error": True, "#debug": {"url": "https://x.example", "errorMessages": None}})
    assert record.failed and record.url == "https://x.example" and record.error_messages == ()

    bare = parse_page_record({"url": "https://x.example", "text": "hello"})
    assert not bare.failed and bare.status_code is None and bare.loaded_url == "https://x.example"
