"""Item 8 — the README's "check the whole chain" command works as described.

``backend/scripts/check_real_scrape.py`` is what an operator runs to verify
an installation with one real scan. Here it runs as a separate process
against the real backend (served by ``LiveSite``), with Apify and Anthropic
replaced by the local stand-ins — so every line it prints, and its exit
status, is checked for each way a scan can end.
"""
import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import API_TOKEN
from tests.fakes.job_site import JOBS
from tests.test_ui_e2e import live_site  # noqa: F401  (fixture)

pytestmark = [pytest.mark.browser, pytest.mark.ui]

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_real_scrape.py"


async def run_check(*args: str, token: str | None = API_TOKEN) -> subprocess.CompletedProcess:
    command = [sys.executable, str(SCRIPT), *args]
    if token is not None:
        command += ["--token", token]
    return await asyncio.to_thread(
        subprocess.run, command, capture_output=True, text=True, timeout=120,
        env={"PATH": "/usr/bin:/bin"},   # nothing inherited: no API_TOKEN from the environment
    )


async def test_a_working_installation_is_confirmed_stage_by_stage(
    live_site, db, job_site, apify_platform, anthropic_api  # noqa: F811
):
    apify_platform.execute_runs_in_browser()

    result = await run_check(job_site.url("/careers"), "--api", live_site.url)

    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    assert "Backend at" in out and "ready" in out
    assert "APIFY_TOKEN        ok (env)" in out and "ANTHROPIC_API_KEY  ok (env)" in out
    assert "Target added:" in out and "Result: completed" in out
    assert "Apify run: SUCCEEDED" in out
    assert f"jobs found: {len(JOBS)} ({len(JOBS)} new)" in out
    assert JOBS[0].title in out and job_site.url(f"/jobs/{JOBS[0].id}") in out
    assert "OK: Apify fetched the page, Claude read it" in out
    # It cleans up after itself: the target it added is gone, with its jobs.
    assert "was removed again" in out
    assert await db.scrape_targets.count_documents({}) == 0
    assert await db.job_postings.count_documents({}) == 0


async def test_keep_leaves_the_target_and_an_existing_target_is_reused(
    live_site, db, job_site, apify_platform, anthropic_api  # noqa: F811
):
    apify_platform.execute_runs_in_browser()
    url = job_site.url("/careers")

    first = await run_check(url, "--api", live_site.url, "--keep")
    assert first.returncode == 0 and "Target added" in first.stdout
    assert await db.scrape_targets.count_documents({"url": url}) == 1

    again = await run_check(url, "--api", live_site.url)
    assert again.returncode == 0 and "Target already present" in again.stdout
    assert f"jobs found: {len(JOBS)} (0 new)" in again.stdout
    # A target the check did not create is never removed by it.
    assert "was removed again" not in again.stdout
    assert await db.scrape_targets.count_documents({"url": url}) == 1


async def test_a_failed_scan_is_reported_with_its_reason(
    live_site, db, job_site, apify_platform, anthropic_api  # noqa: F811
):
    apify_platform.execute_runs_in_browser()

    result = await run_check(job_site.url("/forbidden"), "--api", live_site.url)

    assert result.returncode == 1
    assert "Result: error" in result.stdout
    assert "FAILED: Apify could not process any page" in result.stderr and "403" in result.stderr


async def test_a_page_without_postings_is_not_reported_as_success(
    live_site, job_site, apify_platform, anthropic_api  # noqa: F811
):
    apify_platform.execute_runs_in_browser()
    result = await run_check(job_site.url("/no-openings"), "--api", live_site.url)
    assert result.returncode == 1
    assert "jobs found: 0" in result.stdout and "no job postings were found" in result.stderr


async def test_incomplete_configuration_is_explained_before_anything_is_scanned(
    live_site, db, job_site, app_settings  # noqa: F811
):
    app_settings.apify_token = ""
    app_settings.anthropic_api_key = ""

    result = await run_check(job_site.url("/careers"), "--api", live_site.url)

    assert result.returncode == 1
    assert "APIFY_TOKEN        MISSING" in result.stdout
    assert "FAILED: configuration is incomplete" in result.stderr
    assert "console.apify.com" in result.stderr and "console.anthropic.com" in result.stderr
    assert await db.scrape_targets.count_documents({}) == 0


async def test_a_wrong_token_and_an_unreachable_backend_are_told_apart(live_site, job_site):  # noqa: F811
    wrong = await run_check(job_site.url("/careers"), "--api", live_site.url, token="not-the-token-0123456789")
    assert wrong.returncode == 1 and "the API token was not accepted" in wrong.stderr

    down = await run_check(job_site.url("/careers"), "--api", "http://127.0.0.1:9")
    assert down.returncode == 1 and "cannot reach the backend at http://127.0.0.1:9" in down.stderr
    assert "docker compose up" in down.stderr
