"""Item 3 — a scrape either really succeeded or says clearly why it did not.

The original pipeline could not tell a broken page function from a blocked
page, never looked at the Actor's run status, and stored whatever the model
returned. These tests drive ``run_scrape`` through each outcome and check
the state it leaves on the session, the target and the job collection.
"""
import pytest
from bson import ObjectId

from app.scraping import pipeline
from app.scraping.apify_gateway import ApifyError
from tests.fakes.anthropic_api import error_reply, text_reply, tool_reply
from tests.fakes.gateway import FakeGateway, failed_page, ok_page
from tests.fakes.job_site import JOBS

URL = "https://jobs.example.com/careers"

# What the fixture board's /careers page renders to (see tests/fakes/job_site.py).
CAREERS_TEXT = "Open positions\n\n" + "\n\n".join(
    f"{job.title}\n\n{job.company} | {job.location} | {job.salary} | Posted {job.posted}\n\n"
    f"{job.summary}\n\n{', '.join(job.tags)}"
    for job in JOBS
)


async def outcome(db, target_id):
    """(session, target, stored jobs) after a run."""
    session = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("started_at", -1)])
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    jobs = await db.job_postings.find({"target_id": target_id}).sort("title", 1).to_list(None)
    return session, target, jobs


def assert_failed(session, target, *fragments, stage):
    """A failure is visible on both documents and is never mistaken for success."""
    assert session["status"] == "error" and target["status"] == "error"
    assert session["error_stage"] == stage
    assert session["completed_at"] is not None
    # The target shows the headline; the session keeps the full detail.
    assert target["last_error"] == session["error"].splitlines()[0]
    for fragment in fragments:
        assert fragment in session["error"], session["error"]


# ---------------------------------------------------------------------------
# Success
# ---------------------------------------------------------------------------

async def test_successful_scrape_stores_validated_jobs(db, scrape, make_target, use_gateway, anthropic_api):
    gateway = use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL, goal="backend roles")

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "completed" and session["error"] is None
    assert session["jobs_found"] == 4 and session["new_jobs"] == 4
    assert session["jobs_rejected"] == 0 and session["pages_loaded"] == 1
    assert session["apify_run_id"] == "run-1" and session["apify_run_status"] == "SUCCEEDED"
    assert session["apify_run_url"] == "https://console.apify.com/actors/runs/run-1"
    assert session["partial_reasons"] == [] and session["triggered_by"] == "manual"
    assert session["extraction_chunks"] == 1 and session["extraction_calls"] == 1
    assert session["input_tokens"] == 100 and session["output_tokens"] == 50

    assert target["status"] == "completed" and target["last_error"] is None
    assert target["job_count"] == 4 and target["scrape_count"] == 1

    assert [j["title"] for j in jobs] == sorted(job.title for job in JOBS)
    backend = next(j for j in jobs if j["title"] == "Senior Backend Engineer")
    assert backend["company"] == "Acme Corp" and backend["location"] == "Berlin, Germany"
    assert backend["salary_range"] == "€80k–€100k" and backend["posted_at"] == "2026-11-01"
    assert backend["description"] == "Build and run payment APIs in Python."
    assert backend["category"] == "Engineering" and backend["tags"] == ["Python", "PostgreSQL"]
    assert backend["target_name"] == "Example Careers" and backend["target_url"] == URL

    # The Actor was asked for the configured page cap, with a bounded run.
    assert gateway.closed
    started = gateway.started[0]
    assert started["input"]["maxPagesPerCrawl"] == 1  # a single-page target
    assert started["input"]["startUrls"][0]["url"] == URL
    assert started["timeout_secs"] == 600

    # Claude got the page text and the per-target goal.
    request = anthropic_api.last_request
    assert "Senior Backend Engineer" in request["messages"][0]["content"]
    assert "Goal for this source: backend roles" in request["system"]


async def test_scraping_again_adds_nothing_new(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)

    await scrape(target_id)
    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert len(jobs) == 4
    assert session["jobs_found"] == 4 and session["new_jobs"] == 0
    assert target["scrape_count"] == 2


async def test_a_page_with_no_postings_is_a_success_with_zero_jobs(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=[ok_page(URL, "Open positions\n\nNo openings right now.")]))
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "completed" and session["jobs_found"] == 0
    assert target["status"] == "completed" and jobs == []


# ---------------------------------------------------------------------------
# Failed Actor runs are failures, not empty successes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "status, message",
    [
        ("FAILED", "Actor process exited with a non-zero code"),
        ("ABORTED", "Actor run was aborted"),
    ],
)
async def test_unsuccessful_actor_run_is_reported(db, scrape, make_target, use_gateway, anthropic_api, status, message):
    # A failed run can still have left records behind; they must not be used.
    use_gateway(
        FakeGateway(status=status, status_message=message, items=[ok_page(URL, CAREERS_TEXT)],
                    log="INFO starting\nERROR browser crashed")
    )
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_failed(session, target, f"ended as {status}", "run-1",
                  "https://console.apify.com/actors/runs/run-1", "ERROR browser crashed",
                  message, stage="fetch")
    assert session["apify_run_status"] == status
    assert jobs == [] and anthropic_api.requests == []


async def test_run_that_timed_out_with_nothing_is_a_failure(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(status="TIMED-OUT", items=[]))
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_failed(session, target, "ended as TIMED-OUT", "run timeout is 600s", stage="fetch")
    assert jobs == []


async def test_run_that_timed_out_part_way_keeps_its_pages_as_a_partial_result(
    db, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(status="TIMED-OUT", items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert session["status"] == "partial" and target["status"] == "partial"
    assert [r["code"] for r in session["partial_reasons"]] == ["run_timed_out"]
    assert "600s time limit" in session["partial_reasons"][0]["message"]
    assert target["last_error"].startswith("Partial result: The Apify run reached its 600s")
    assert len(jobs) == 4  # what was collected before the cut-off is kept


async def test_a_run_that_never_finishes_is_aborted_and_reported(db, scrape, make_target, use_gateway, anthropic_api):
    gateway = use_gateway(FakeGateway(never_finishes=True))
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    assert_failed(session, target, "still RUNNING", "was aborted", stage="fetch")
    assert gateway.aborted == ["run-1"]
    assert gateway.waits == [660]  # the run timeout plus the grace period


async def test_broken_page_function_is_reported_not_swallowed(db, scrape, make_target, use_gateway, anthropic_api):
    """What the original bug produced on Apify: a SUCCEEDED run whose only
    record is an error. It used to surface as 'page may be blocked'."""
    use_gateway(
        FakeGateway(items=[failed_page(URL, "TypeError: $ is not a function\n    at pageFunction (<anonymous>:4:15)")])
    )
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_failed(session, target, "could not process any page", "$ is not a function", stage="fetch")
    assert jobs == [] and anthropic_api.requests == []


@pytest.mark.parametrize(
    "items, fragments",
    [
        ([failed_page(URL, "Request blocked - received 403 status code.", status=403)],
         ["could not process any page", "403"]),
        ([{**ok_page(URL, "Page not found"), "#debug": {"url": URL, "statusCode": 404}}],
         ["could not process any page", "HTTP 404"]),
        ([ok_page(URL, "   \n  ")], ["no readable text"]),
        ([], ["produced no results"]),
    ],
)
async def test_pages_that_did_not_load_are_failures(db, scrape, make_target, use_gateway, anthropic_api, items, fragments):
    use_gateway(FakeGateway(items=items))
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_failed(session, target, *fragments, stage="fetch")
    assert jobs == [] and anthropic_api.requests == []


async def test_apify_refusing_to_start_is_reported_with_its_reason(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(start_error=ApifyError("Apify rejected the API token (401). Check APIFY_TOKEN in .env.")))
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    assert_failed(session, target, "401", "APIFY_TOKEN", stage="fetch")
    assert "apify_run_id" not in session


# ---------------------------------------------------------------------------
# Configuration is checked before anything is spent
# ---------------------------------------------------------------------------

async def test_missing_apify_token_fails_before_any_call(db, scrape, make_target, monkeypatch, anthropic_api):
    def no_gateway(token):
        raise AssertionError("gateway must not be built without a token")

    monkeypatch.setattr(pipeline, "build_gateway", no_gateway)
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    assert_failed(session, target, "The Apify token is not configured", "APIFY_TOKEN",
                  "console.apify.com", "Secrets page", stage="config")
    assert anthropic_api.requests == []


async def test_missing_anthropic_key_fails_before_paying_for_an_apify_run(db, scrape, make_target, use_gateway, app_settings):
    gateway = use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    app_settings.anthropic_api_key = ""
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    assert_failed(session, target, "ANTHROPIC_API_KEY is not set", stage="config")
    assert gateway.started == []  # no Apify run was started


# ---------------------------------------------------------------------------
# Extraction failures
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "reply, fragments",
    [
        (error_reply(401, "authentication_error", "invalid x-api-key"), ["401", "ANTHROPIC_API_KEY"]),
        (error_reply(404, "not_found_error", "model: claude-nope"), ["404", "AI_MODEL"]),
        (error_reply(429, "rate_limit_error", "rate limited"), ["429", "retried later"]),
        (error_reply(529, "overloaded_error", "overloaded"), ["529", "retried later"]),
        (error_reply(400, "invalid_request_error", "prompt is too long"), ["400", "prompt is too long"]),
        (tool_reply([], stop_reason="max_tokens"), ["more postings than fit in one reply"]),
        (text_reply("I can't help with that.", stop_reason="refusal"), ["declined", "refusal"]),
    ],
)
async def test_extraction_failures_are_reported(db, scrape, make_target, use_gateway, anthropic_api, reply, fragments):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    anthropic_api.script(reply)
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_failed(session, target, *fragments, stage="extract")
    assert jobs == []


async def test_reply_without_a_tool_call_is_retried_once_then_reported(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)

    # First attempt answers in prose; the retry returns the tool call.
    anthropic_api.script(text_reply("Here are the jobs I found: ..."))
    await scrape(target_id)
    session, _, jobs = await outcome(db, target_id)
    assert session["status"] == "completed" and len(jobs) == 4
    retry = anthropic_api.last_request["messages"]
    assert [m["role"] for m in retry] == ["user", "assistant", "user"]
    assert "record_job_postings" in retry[-1]["content"]

    # Prose twice in a row is a failure.
    anthropic_api.script(text_reply("prose"), text_reply("more prose"))
    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)
    assert_failed(session, target, "did not return structured job data", stage="extract")


# ---------------------------------------------------------------------------
# Validation before persistence
# ---------------------------------------------------------------------------

async def test_only_validated_records_reach_the_database(db, scrape, make_target, use_gateway, anthropic_api):
    links = [{"ref": 1, "url": "https://jobs.example.com/jobs/1"},
             {"ref": 2, "url": "javascript:alert(1)"}]  # the second is not a real link
    use_gateway(FakeGateway(items=[ok_page(URL, "irrelevant: the reply is scripted", links=links)]))
    anthropic_api.script(
        tool_reply(
            [
                {"title": "  Data   Engineer \n", "company": " Acme ", "category": "engineering",
                 "tags": ["SQL", "sql", "Python", "dbt", "Airflow", "Spark", "Kafka"],
                 "link_ref": 1, "description": "x" * 5000,
                 "unexpected_field": {"$where": "sleep(1000)"}},
                {"title": "Sales Lead", "company": "Acme", "category": "Wizardry",
                 "link_ref": 2, "url": "https://model-made-this-up.example", "tags": "B2B, SaaS"},
                {"title": "", "company": "No Title Inc", "category": "Other"},
                {"company": "Missing Title Ltd", "category": "Other"},
                {"title": "???", "category": "Other"},
                {"title": {"nested": "object"}, "category": "Other"},
                "just a string",
                {"title": "Data Engineer", "company": "Acme", "category": "Engineering",
                 "link_ref": 1},
            ]
        )
    )
    target_id = await make_target(URL)

    await scrape(target_id)
    session, _, jobs = await outcome(db, target_id)

    assert session["status"] == "completed"
    assert session["jobs_extracted"] == 8 and session["jobs_found"] == 2
    assert session["jobs_rejected"] == 6
    reasons = [r["reason"] for r in session["rejections"]]
    assert reasons.count("missing title") == 3
    assert "title has no letters or digits" in reasons
    assert "not an object" in reasons and "duplicate within the page" in reasons

    data, sales = jobs
    assert data["title"] == "Data Engineer" and data["company"] == "Acme"
    assert data["category"] == "Engineering"
    assert data["tags"] == ["SQL", "Python", "dbt", "Airflow", "Spark"]
    assert data["url"] == "https://jobs.example.com/jobs/1"
    assert len(data["description"]) == 1000
    assert "unexpected_field" not in data  # only known fields are stored

    assert sales["category"] == "Other"   # unknown category normalised
    assert sales["url"] == ""             # neither a non-http link nor a model-supplied URL
    assert sales["tags"] == ["B2B", "SaaS"]
    assert session["links_unresolved"] == 1
    # Both keep the page they were read from.
    assert data["source_url"] == sales["source_url"] == URL


async def test_malformed_tool_input_is_an_extraction_failure(db, scrape, make_target, use_gateway, anthropic_api):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    anthropic_api.script(
        {**tool_reply([]), "content": [{"type": "tool_use", "id": "t", "name": "record_job_postings",
                                         "input": {"jobs": "not a list"}}]}
    )
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, jobs = await outcome(db, target_id)

    assert_failed(session, target, "without a list of jobs", stage="extract")
    assert jobs == []


# ---------------------------------------------------------------------------
# Never left hanging
# ---------------------------------------------------------------------------

async def test_unexpected_crash_is_recorded_as_an_error(db, scrape, make_target, use_gateway, anthropic_api, monkeypatch):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))

    async def explode(*args, **kwargs):
        raise KeyError("boom")

    monkeypatch.setattr(pipeline.store, "record_observations", explode)
    target_id = await make_target(URL)

    await scrape(target_id)
    session, target, _ = await outcome(db, target_id)

    assert_failed(session, target, "Unexpected error", "KeyError", stage="internal")


async def test_unknown_target_is_refused(db, scrapes):
    from app.scraping.service import TargetNotFound

    with pytest.raises(TargetNotFound):
        await scrapes.trigger("0123456789abcdef01234567")
    assert await db.agent_sessions.count_documents({}) == 0


async def test_token_comes_from_env_before_the_vault(db, app_settings):
    from app import vault

    assert await pipeline.resolve_apify_token(db) == (None, None)
    await db.secrets.insert_one({"variable_name": "APIFY_TOKEN", "encrypted_value": vault.encrypt("from-vault")})
    assert await pipeline.resolve_apify_token(db) == ("from-vault", "vault")
    app_settings.apify_token = "from-env"
    assert await pipeline.resolve_apify_token(db) == ("from-env", "env")

    # An unreadable vault means "not configured", not a crash.
    app_settings.apify_token = ""
    app_settings.vault_seed = "a-different-seed-0123456789"
    assert await pipeline.resolve_apify_token(db) == (None, None)
