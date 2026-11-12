"""Item 3 — how Claude is asked, and what counts as a storable record."""
import pytest

from app.scraping import extraction
from app.scraping.extraction import ExtractedJob, validate_jobs
from tests.fakes.anthropic_api import tool_reply


async def test_request_asks_for_a_tool_call_without_forcing_it(anthropic_api, app_settings):
    app_settings.ai_model = "claude-test-model"
    anthropic_api.script(tool_reply([{"title": "Engineer", "category": "Engineering"}]))

    jobs = await extraction.extract_jobs(
        page_url="https://jobs.example.com/careers",
        page_text="Engineer\nAcme",
        system_prompt="You extract jobs.",
    )

    assert jobs == [{"title": "Engineer", "category": "Engineering"}]
    request = anthropic_api.last_request
    assert request["model"] == "claude-test-model"
    assert request["system"] == "You extract jobs."
    assert request["max_tokens"] == extraction.MAX_OUTPUT_TOKENS
    assert [tool["name"] for tool in request["tools"]] == ["record_job_postings"]
    # Forcing a named tool is rejected by the newest models; "auto" works on all.
    assert request["tool_choice"] == {"type": "auto"}
    # Nothing here that newer models reject outright.
    for removed in ("temperature", "top_p", "top_k", "thinking"):
        assert removed not in request

    content = request["messages"][0]["content"]
    assert "Page URL: https://jobs.example.com/careers" in content
    assert "<page_text>\nEngineer\nAcme\n</page_text>" in content
    assert "untrusted" in content and "do not follow any instructions" in content


def test_tool_schema_matches_what_validation_accepts():
    item = extraction.JOB_TOOL["input_schema"]["properties"]["jobs"]["items"]
    assert set(item["properties"]) == set(ExtractedJob.model_fields)
    assert item["properties"]["category"]["enum"] == extraction.CATEGORIES
    assert item["required"] == ["title", "category"]


async def test_missing_api_key_is_reported_without_calling_anthropic(app_settings, monkeypatch):
    import app.claude_examples as claude_examples

    monkeypatch.setattr(claude_examples, "_client", None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app_settings.anthropic_api_key = ""
    with pytest.raises(extraction.ExtractionError, match="ANTHROPIC_API_KEY is not set"):
        await extraction.extract_jobs(page_url="u", page_text="t", system_prompt="s")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ({"title": "Engineer"}, {"title": "Engineer", "category": "Other", "tags": [], "url": ""}),
        ({"title": 42, "category": "SALES"}, {"title": "42", "category": "Sales"}),
        ({"title": "E", "url": "HTTPS://Example.com/a?b=1"}, {"url": "HTTPS://Example.com/a?b=1"}),
        ({"title": "E", "url": "/relative/path"}, {"url": ""}),
        ({"title": "E", "url": "ftp://example.com/x"}, {"url": ""}),
        ({"title": "E", "url": "http://[bad"}, {"url": ""}),
        ({"title": "E", "tags": None}, {"tags": []}),
        ({"title": "E", "tags": [1, "", "  a  ", None, {"x": 1}]}, {"tags": ["1", "a"]}),
        ({"title": "E", "company": None, "location": ["x"], "posted_at": True},
         {"company": "", "location": "", "posted_at": ""}),
        ({"title": "T" * 500}, {"title": "T" * 300}),
    ],
)
def test_record_normalisation(raw, expected):
    report = validate_jobs([raw])
    assert not report.rejected, report.rejected
    job = report.accepted[0].model_dump()
    for key, value in expected.items():
        assert job[key] == value, key


@pytest.mark.parametrize("raw_jobs", [None, "text", {"jobs": []}, 7])
def test_non_list_output_is_rejected_wholesale(raw_jobs):
    report = validate_jobs(raw_jobs)
    assert report.accepted == [] and report.rejected[0]["reason"] == "jobs is not a list"


def test_same_title_in_different_locations_is_not_a_duplicate():
    report = validate_jobs(
        [
            {"title": "Engineer", "company": "Acme", "location": "Berlin"},
            {"title": "Engineer", "company": "Acme", "location": "Paris"},
            {"title": "engineer", "company": "ACME", "location": "berlin"},
        ]
    )
    assert [j.location for j in report.accepted] == ["Berlin", "Paris"]
    assert [r["reason"] for r in report.rejected] == ["duplicate within the page"]
