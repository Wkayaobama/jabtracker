"""One scrape of one target: Apify fetches, Claude extracts, MongoDB stores.

    1. Check that both credentials are present (before anything is spent).
    2. Run ``apify/web-scraper`` on the target URL and wait for it to finish.
    3. Require the run to have SUCCEEDED and the page to have produced text.
    4. Ask Claude for the postings and validate every record.
    5. Store new postings and close the session.

Every way this can go wrong ends in the same place: the session and the
target are marked ``error`` with a message that says what failed and what to
check. A scrape never reports success unless each step actually succeeded.

A scrape runs on behalf of a *claim* on its target (see ``service.py``). It
only writes to the target while it still holds that claim, so a run that was
given up for dead and replaced cannot overwrite its successor's state.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional

from bson import ObjectId

from app import vault
from app.config import settings
from app.scraping import extraction
from app.scraping.apify_gateway import (
    ApifyError,
    ApifyGateway,
    PageRecord,
    build_actor_input,
)
from app.timeutil import utcnow

log = logging.getLogger(__name__)

# Text beyond this is not sent for extraction. The session records when
# that happens (``text_truncated``).
MAX_EXTRACTION_CHARS = 12_000

# How long past the Actor's own timeout to keep waiting for Apify to report
# the run as finished before aborting it.
WAIT_GRACE_SECS = 60

MAX_STORED_REJECTIONS = 10

APIFY_TOKEN_MISSING = (
    "Apify token not configured. Set APIFY_TOKEN in .env or store it on the "
    "Secrets page under the name APIFY_TOKEN."
)
ANTHROPIC_KEY_MISSING = (
    "ANTHROPIC_API_KEY is not set, so scraped pages could not be read. Add it "
    "to .env and restart the backend."
)


class ScrapeFailure(Exception):
    """A scrape step failed. ``stage`` says which: config, fetch or extract."""

    def __init__(self, message: str, *, stage: str) -> None:
        super().__init__(message)
        self.stage = stage


# ---------------------------------------------------------------------------
# Credentials — resolved server-side, never sent to a client
# ---------------------------------------------------------------------------

async def resolve_apify_token(db) -> tuple[Optional[str], Optional[str]]:
    """Return (token, source). source ∈ {"env", "vault", None}. Env wins."""
    env_token = (settings.apify_token or "").strip()
    if env_token:
        return env_token, "env"

    try:
        stored = await vault.get_secret(db, "APIFY_TOKEN")
    except vault.VaultError as exc:
        log.warning("Cannot read APIFY_TOKEN from the vault: %s", exc)
        return None, None
    if stored:
        return stored, "vault"
    return None, None


def build_gateway(token: str) -> ApifyGateway:
    """Seam for tests: the pipeline gets its gateway from here."""
    return ApifyGateway(token)


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

async def build_system_prompt(db, target: dict) -> tuple[str, list, str]:
    """Agent config + per-target goal → (system prompt, domain focus, goal)."""
    from app.routes.agent_config import DEFAULT_SYSTEM_PROMPT

    agent_cfg = await db.agent_config.find_one({"_id": "default"}) or {}
    prompt: str = agent_cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
    domain_focus: list = agent_cfg.get("domain_focus") or []
    target_goal: str = target.get("goal") or ""
    if domain_focus:
        prompt += (
            f"\n\nDomain focus areas: {', '.join(domain_focus)}. "
            "Prioritise and flag roles that match these domains."
        )
    if target_goal:
        prompt += f"\n\nTarget-specific goal: {target_goal}"
    return prompt, domain_focus, target_goal


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

@dataclass
class _Progress:
    """What a scrape has in flight, so it can be cleaned up if it is stopped."""

    gateway: ApifyGateway | None = None
    apify_run_id: str | None = None  # set while the Actor run may still be going


async def _abort_quietly(progress: _Progress) -> None:
    """Stop the Actor run we are abandoning, so it does not keep billing."""
    if progress.gateway is None or progress.apify_run_id is None:
        return
    run_id, progress.apify_run_id = progress.apify_run_id, None
    try:
        await progress.gateway.abort(run_id)
        log.info("Aborted Apify run %s", run_id)
    except Exception as exc:
        log.warning("Could not abort Apify run %s: %s", run_id, exc)


async def _fetch_pages(
    db, session_id, progress: _Progress, url: str, max_pages: int
) -> tuple[list[PageRecord], list[PageRecord]]:
    """Run the Actor and return (pages with a result, pages that failed)."""
    gateway = progress.gateway
    assert gateway is not None
    timeout = settings.apify_run_timeout_secs
    run = await gateway.start_web_scraper(
        build_actor_input(url, max_pages=max_pages),
        timeout_secs=timeout,
        memory_mbytes=settings.apify_memory_mbytes,
    )
    progress.apify_run_id = run.id
    await db.agent_sessions.update_one(
        {"_id": session_id},
        {"$set": {"apify_run_id": run.id, "apify_run_url": run.console_url}},
    )

    run = await gateway.wait_for_finish(run.id, wait_secs=timeout + WAIT_GRACE_SECS)
    await db.agent_sessions.update_one(
        {"_id": session_id},
        {"$set": {"apify_run_status": run.status, "apify_usage_usd": run.usage_usd}},
    )

    if not run.finished:
        await _abort_quietly(progress)
        raise ScrapeFailure(
            f"Apify run {run.id} was still {run.status} after "
            f"{timeout + WAIT_GRACE_SECS}s and was aborted. See {run.console_url}",
            stage="fetch",
        )

    progress.apify_run_id = None  # finished: nothing left to abort

    if not run.succeeded:
        detail = f": {run.status_message}" if run.status_message else ""
        if run.status == "TIMED-OUT":
            detail += f" (run timeout is {timeout}s)"
        message = f"Apify run {run.id} ended as {run.status}{detail}. See {run.console_url}"
        tail = await gateway.log_tail(run.id)
        if tail:
            message += f"\nLast log lines:\n{tail}"
        raise ScrapeFailure(message, stage="fetch")

    if not run.dataset_id:
        raise ScrapeFailure(
            f"Apify run {run.id} succeeded but reported no dataset. See {run.console_url}",
            stage="fetch",
        )

    records = await gateway.page_records(run.dataset_id, limit=max_pages)
    loaded = [r for r in records if not r.failed]
    failed = [r for r in records if r.failed]

    if not records:
        raise ScrapeFailure(
            f"Apify run {run.id} succeeded but produced no results for {url}. "
            f"See {run.console_url}",
            stage="fetch",
        )
    if not loaded:
        first = next((m for r in failed for m in r.error_messages), "no error message")
        raise ScrapeFailure(
            f"Apify could not process any page ({len(failed)} failed). "
            f"First error: {first[:500].rstrip('.')}. See {run.console_url}",
            stage="fetch",
        )
    if not any(page.text.strip() for page in loaded):
        raise ScrapeFailure(
            "The page loaded but contained no readable text — it may require a "
            f"login, be blocked, or render nothing. See {run.console_url}",
            stage="fetch",
        )
    return loaded, failed


async def _store_new_jobs(db, target: dict, target_id: str, jobs) -> int:
    """Insert postings not already stored for this target (same title and
    company, case-insensitively). Returns the number inserted."""
    new_count = 0
    for job in jobs:
        exists = await db.job_postings.find_one(
            {
                "target_id": target_id,
                "title": {"$regex": f"^{re.escape(job.title)}$", "$options": "i"},
                "company": {"$regex": f"^{re.escape(job.company)}$", "$options": "i"},
            }
        )
        if exists:
            continue
        await db.job_postings.insert_one(
            {
                **job.model_dump(),
                "target_id": target_id,
                "target_name": target.get("name", ""),
                "target_url": target["url"],
                "scraped_at": utcnow(),
                "fetcher": "apify",
            }
        )
        new_count += 1
    return new_count


# ---------------------------------------------------------------------------
# Outcome recording
# ---------------------------------------------------------------------------

def _owned(target_id: str, claim_id: str) -> dict:
    """Filter matching the target only while this run still holds its claim."""
    return {"_id": ObjectId(target_id), "run.id": claim_id}


async def _record_failure(
    db, target_id: str, claim_id: str, session_id, message: str, stage: str
) -> None:
    now = utcnow()
    await db.agent_sessions.update_one(
        {"_id": session_id},
        {
            "$set": {
                "completed_at": now,
                "status": "error",
                "error": message,
                "error_stage": stage,
            }
        },
    )
    await db.scrape_targets.update_one(
        _owned(target_id, claim_id),
        {
            "$set": {
                "status": "error",
                # One line for the target list; the session keeps the detail.
                "last_error": message.splitlines()[0],
                "last_scraped_at": now,
            },
            "$unset": {"run": ""},
        },
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def run_scrape(
    db,
    target_id: str,
    *,
    claim_id: str,
    max_pages: int = 50,
    triggered_by: str = "manual",
) -> None:
    """Scrape one claimed target and record the outcome on its session and
    target. Does nothing if ``claim_id`` no longer holds the target."""
    target = await db.scrape_targets.find_one(_owned(target_id, claim_id))
    if not target:
        log.warning("Target %s is not held by claim %s; nothing to do", target_id, claim_id)
        return
    url: str = target["url"]

    system_prompt, domain_focus, target_goal = await build_system_prompt(db, target)

    session_id = (
        await db.agent_sessions.insert_one(
            {
                "target_id": target_id,
                "target_name": target.get("name", ""),
                "target_url": url,
                "claim_id": claim_id,
                "started_at": utcnow(),
                "completed_at": None,
                "status": "running",
                "prompt_used": system_prompt,
                "domain_focus": domain_focus,
                "target_goal": target_goal,
                "jobs_found": 0,
                "new_jobs": 0,
                "error": None,
                "triggered_by": triggered_by,
                "fetcher": "apify",
                "max_items": max_pages,
            }
        )
    ).inserted_id

    progress = _Progress()
    deadline = settings.scrape_deadline_seconds
    try:
        async with asyncio.timeout(deadline):
            await _scrape(
                db, target, target_id, claim_id, session_id, progress,
                system_prompt=system_prompt, max_pages=max_pages,
            )
    except TimeoutError:
        await asyncio.shield(_abort_quietly(progress))
        message = f"The scrape did not finish within its {deadline:g}s limit and was stopped."
        log.warning("Scrape of target %s: %s", target_id, message)
        await asyncio.shield(_record_failure(db, target_id, claim_id, session_id, message, "timeout"))
    except asyncio.CancelledError:
        # The backend is shutting down (or this run lost its claim). Leave
        # nothing running and nothing marked as running, then let the
        # cancellation proceed.
        await asyncio.shield(_abort_quietly(progress))
        message = "Interrupted: the backend stopped while this scrape was running."
        log.warning("Scrape of target %s: %s", target_id, message)
        await asyncio.shield(
            _record_failure(db, target_id, claim_id, session_id, message, "interrupted")
        )
        raise
    except ScrapeFailure as exc:
        log.warning("Scrape of target %s failed (%s): %s", target_id, exc.stage, exc)
        await _record_failure(db, target_id, claim_id, session_id, str(exc), exc.stage)
    except Exception as exc:
        log.exception("Scrape of target %s crashed", target_id)
        message = f"Unexpected error: {type(exc).__name__}: {exc}"
        await _record_failure(db, target_id, claim_id, session_id, message, "internal")
    finally:
        if progress.gateway is not None:
            try:
                await asyncio.shield(progress.gateway.aclose())
            except Exception:
                log.debug("Closing the Apify client failed", exc_info=True)


async def _scrape(
    db,
    target: dict,
    target_id: str,
    claim_id: str,
    session_id,
    progress: _Progress,
    *,
    system_prompt: str,
    max_pages: int,
) -> None:
    url: str = target["url"]

    # 1. Configuration — fail before anything is spent.
    token, token_source = await resolve_apify_token(db)
    if not token:
        raise ScrapeFailure(APIFY_TOKEN_MISSING, stage="config")
    if not (settings.anthropic_api_key or "").strip():
        raise ScrapeFailure(ANTHROPIC_KEY_MISSING, stage="config")

    # 2–3. Fetch.
    progress.gateway = build_gateway(token)
    try:
        loaded, failed = await _fetch_pages(db, session_id, progress, url, max_pages)
    except ApifyError as exc:
        raise ScrapeFailure(str(exc), stage="fetch") from exc

    # 4. Extract and validate, page by page.
    accepted = []
    rejected: list[dict] = []
    raw_count = 0
    truncated = False
    for page in loaded:
        text = page.text.strip()
        if not text:
            continue
        if len(text) > MAX_EXTRACTION_CHARS:
            truncated = True
            log.warning(
                "Page %s has %d characters; only the first %d are extracted",
                page.url, len(text), MAX_EXTRACTION_CHARS,
            )
            text = text[:MAX_EXTRACTION_CHARS]
        try:
            raw_jobs = await extraction.extract_jobs(
                page_url=page.loaded_url or page.url or url,
                page_text=text,
                system_prompt=system_prompt,
            )
        except extraction.ExtractionError as exc:
            raise ScrapeFailure(str(exc), stage="extract") from exc
        raw_count += len(raw_jobs)
        report = extraction.validate_jobs(raw_jobs)
        accepted.extend(report.accepted)
        rejected.extend(report.rejected)

    # 5. Persist and close — only if this run is still the target's run.
    if not await db.scrape_targets.find_one(_owned(target_id, claim_id), {"_id": 1}):
        raise ScrapeFailure(
            "This run was superseded (its claim on the target was released) "
            "before it could store results; nothing was written.",
            stage="superseded",
        )
    new_count = await _store_new_jobs(db, target, target_id, accepted)

    now = utcnow()
    job_count = await db.job_postings.count_documents({"target_id": target_id})
    await db.scrape_targets.update_one(
        _owned(target_id, claim_id),
        {
            "$set": {
                "last_scraped_at": now,
                "status": "completed",
                "last_error": None,
                "job_count": job_count,
            },
            "$inc": {"scrape_count": 1},
            "$unset": {"run": ""},
        },
    )
    await db.agent_sessions.update_one(
        {"_id": session_id},
        {
            "$set": {
                "completed_at": now,
                "status": "completed",
                "jobs_found": len(accepted),
                "new_jobs": new_count,
                "jobs_extracted": raw_count,
                "jobs_rejected": len(rejected),
                "rejections": rejected[:MAX_STORED_REJECTIONS],
                "pages_loaded": len(loaded),
                "pages_failed": len(failed),
                "text_truncated": truncated,
                "token_source": token_source,
            }
        },
    )
