"""One scrape of one target: Apify fetches, Claude extracts, MongoDB stores.

    1. Check that both credentials are present and the daily budgets are
       not used up (before anything is spent).
    2. Work out what may be loaded (``crawl_plan``) and run
       ``apify/web-scraper`` with that plan.
    3. Require the run to have finished properly and to have produced text.
    4. Read every page with Claude — in chunks when a page is long — and
       validate every record.
    5. Store what was seen (``store.py``: new postings inserted, known ones
       refreshed) and, if the scrape covered the whole board, count a miss
       for the postings it did not see. Then close the session.

A scrape ends in exactly one of three states, recorded on both its session
and its target:

    completed  everything the plan covers was loaded and read
    partial    results were stored, but something was left out: a limit was
               reached, a page failed, part of a page could not be read.
               ``partial_reasons`` lists exactly what.
    error      nothing usable; ``error`` says what failed and what to check

Nothing is dropped silently, and a scrape never reports ``completed`` unless
each step actually succeeded.

A scrape runs on behalf of a *claim* on its target (see ``service.py``). It
only writes to the target while it still holds that claim, so a run that was
given up for dead and replaced cannot overwrite its successor's state.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from bson import ObjectId

from app import preflight
from app.config import settings
from app.scraping import budget, crawl_plan, extraction, store
from app.scraping.apify_gateway import (
    ApifyError,
    ApifyGateway,
    PageRecord,
    build_actor_input,
)
from app.scraping.crawl_plan import CrawlPlan
from app.timeutil import utcnow

log = logging.getLogger(__name__)

# How long past the Actor's own timeout to keep waiting for Apify to report
# the run as finished before aborting it.
WAIT_GRACE_SECS = 60

MAX_STORED_REJECTIONS = 10
MAX_STORED_CHANGES = 50

_EXTRACTION_PROBLEMS = {"extraction_failed", "output_limit", "extraction_call_limit"}

# Re-exported: the messages a scrape fails with when a key is missing.
APIFY_TOKEN_MISSING = preflight.APIFY_TOKEN_MISSING
ANTHROPIC_KEY_MISSING = preflight.ANTHROPIC_KEY_MISSING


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
    token, source, _ = await preflight.apify_token_state(db)
    return token, source


def build_gateway(token: str) -> ApifyGateway:
    """Seam for tests: the pipeline gets its gateway from here."""
    return ApifyGateway(token)


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Prompt:
    """The system prompt of a scrape, and the settings it was built from —
    each of them a control on the Agent Config or URL Manager page."""

    text: str
    domain_focus: list
    overall_goal: str
    target_goal: str


async def build_system_prompt(db, target: dict) -> Prompt:
    """Agent Config (system prompt, overall goal, domain focus) plus the
    target's own goal."""
    from app.routes.agent_config import DEFAULT_SYSTEM_PROMPT

    agent_cfg = await db.agent_config.find_one({"_id": "default"}) or {}
    text: str = agent_cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
    overall_goal: str = (agent_cfg.get("goal") or "").strip()
    domain_focus: list = agent_cfg.get("domain_focus") or []
    target_goal: str = (target.get("goal") or "").strip()
    if overall_goal:
        text += f"\n\nOverall goal: {overall_goal}"
    if domain_focus:
        text += (
            f"\n\nDomain focus areas: {', '.join(domain_focus)}. "
            "Prioritise and flag roles that match these domains."
        )
    if target_goal:
        text += f"\n\nGoal for this source: {target_goal}"
    return Prompt(text, domain_focus, overall_goal, target_goal)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

@dataclass
class _Progress:
    """What a scrape has in flight, so it can be cleaned up if it is stopped."""

    gateway: ApifyGateway | None = None
    apify_run_id: str | None = None  # set while the Actor run may still be going
    usage: extraction.Usage | None = None  # Claude requests made so far


@dataclass
class _Fetched:
    loaded: list[PageRecord]
    failed: list[PageRecord]
    # {code, message}: why the result is not the whole board.
    reasons: list[dict[str, str]] = field(default_factory=list)
    # Things worth telling the operator that do not make the result partial.
    notices: list[str] = field(default_factory=list)
    # False when the board visibly continues beyond what the target covers
    # (a single-page target whose page has a "next" link). The result is
    # then no proof that an unseen posting is gone.
    covers_whole_board: bool = True


def _reason(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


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


async def _fetch_pages(db, session_id, progress: _Progress, plan: CrawlPlan) -> _Fetched:
    """Run the Actor for ``plan`` and sort out what came back."""
    gateway = progress.gateway
    assert gateway is not None
    timeout = settings.apify_run_timeout_secs
    run = await gateway.start_web_scraper(
        build_actor_input(plan),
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

    reasons: list[dict[str, str]] = []
    timed_out = run.status == "TIMED-OUT"
    if not run.succeeded and not timed_out:
        detail = f": {run.status_message}" if run.status_message else ""
        message = f"Apify run {run.id} ended as {run.status}{detail}. See {run.console_url}"
        tail = await gateway.log_tail(run.id)
        if tail:
            message += f"\nLast log lines:\n{tail}"
        raise ScrapeFailure(message, stage="fetch")

    timeout_message = (
        f"Apify run {run.id} ended as TIMED-OUT (run timeout is {timeout}s). "
        f"See {run.console_url}"
    )
    if not run.dataset_id:
        if timed_out:
            raise ScrapeFailure(timeout_message, stage="fetch")
        raise ScrapeFailure(
            f"Apify run {run.id} succeeded but reported no dataset. See {run.console_url}",
            stage="fetch",
        )

    # One more than the budget, to learn whether the Actor loaded extra pages
    # (its own limit is approximate) rather than silently ignoring them.
    records = await gateway.page_records(run.dataset_id, limit=plan.page_budget + 1)
    over_budget = len(records) > plan.page_budget
    if over_budget:
        records = records[: plan.page_budget]
        reasons.append(
            _reason(
                "page_budget",
                f"More than {plan.page_budget} pages were loaded; only the first "
                f"{plan.page_budget} were read.",
            )
        )
    loaded = [r for r in records if not r.failed]
    failed = [r for r in records if r.failed]
    # Recorded straight away: these pages were paid for whatever happens next,
    # and the 24-hour budget counts them.
    await db.agent_sessions.update_one(
        {"_id": session_id},
        {"$set": {"pages_loaded": len(loaded), "pages_failed": len(failed)}},
    )

    if timed_out:
        if not any(page.text.strip() for page in loaded):
            raise ScrapeFailure(timeout_message, stage="fetch")
        # A run that timed out part-way still collected real pages; use them
        # and say that the crawl was cut short.
        reasons.append(
            _reason(
                "run_timed_out",
                f"The Apify run reached its {timeout}s time limit after "
                f"{len(loaded)} page(s); the rest of the board was not loaded.",
            )
        )
    elif not over_budget:
        # Every page that was queued has to have come back, loaded or failed.
        # One that did not was cut off by the platform (its page limit, or a
        # restart that lost the queue) — nothing else would say so.
        missing = _queued_but_not_returned(records)
        if missing:
            sample = ", ".join(missing[:3]) + (" …" if len(missing) > 3 else "")
            reasons.append(
                _reason(
                    "pages_not_loaded",
                    f"{len(missing)} queued page(s) were never loaded before the Apify "
                    f"run ended ({sample}).",
                )
            )

    if not records:
        raise ScrapeFailure(
            f"Apify run {run.id} succeeded but produced no results for "
            f"{plan.start_url}. See {run.console_url}",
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

    continues = _continues_elsewhere(plan, loaded)
    return _Fetched(
        loaded=_in_reading_order(loaded),
        failed=failed,
        reasons=reasons + _crawl_limit_reasons(plan, loaded, failed),
        notices=_notices(plan, loaded, continues),
        covers_whole_board=continues is None,
    )


def _queue_key(url: str) -> str:
    """The form in which Apify's request queue treats two URLs as the same
    page: no fragment, no ``utm_*`` parameters, parameters sorted, host in
    lower case, no trailing slash."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    query = sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.startswith("utm_")
    )
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    search = f"?{urlencode(query)}" if query else ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}{search}"


def _queued_but_not_returned(records: list[PageRecord]) -> list[str]:
    returned = {_queue_key(r.url) for r in records} | {_queue_key(r.loaded_url) for r in records}
    missing: dict[str, str] = {}
    for record in records:
        for url in record.enqueued:
            key = _queue_key(url)
            if key not in returned:
                missing.setdefault(key, url)
    return list(missing.values())


def _in_reading_order(pages: list[PageRecord]) -> list[PageRecord]:
    """Listing pages in page order, then the postings' own pages."""
    return sorted(pages, key=lambda p: (p.kind == "detail", p.page_no))


def _crawl_limit_reasons(
    plan: CrawlPlan, loaded: list[PageRecord], failed: list[PageRecord]
) -> list[dict[str, str]]:
    reasons = []

    if failed:
        first = next((m for page in failed for m in page.error_messages), "no error message")
        urls = ", ".join(page.url for page in failed[:3]) + (" …" if len(failed) > 3 else "")
        reasons.append(
            _reason(
                "pages_failed",
                f"{len(failed)} page(s) could not be loaded ({urls}). "
                f"First error: {first.splitlines()[0][:300]}",
            )
        )

    if plan.follows_pagination:
        # A listing page that pointed at a further page nobody was allowed to
        # queue means the listing goes on beyond the limit.
        cut_off = [p for p in loaded if p.kind == "listing" and p.next_url and not p.next_enqueued]
        if cut_off:
            last = max(cut_off, key=lambda p: p.page_no)
            cap = " (lowered by MAX_PAGES_PER_SCRAPE)" if plan.capped_by_settings else ""
            reasons.append(
                _reason(
                    "listing_page_limit",
                    f"Stopped after {plan.max_listing_pages} listing page(s){cap}; the "
                    f"listing continues at {last.next_url}",
                )
            )

    skipped = sum(p.detail_links_skipped for p in loaded if p.kind == "listing")
    if skipped:
        cap = " (lowered by MAX_PAGES_PER_SCRAPE)" if plan.capped_by_settings else ""
        reasons.append(
            _reason(
                "detail_page_limit",
                f"Posting pages are limited to {plan.max_detail_pages}{cap}; "
                f"{skipped} more matching link(s) were not opened.",
            )
        )
    return reasons


def _continues_elsewhere(plan: CrawlPlan, loaded: list[PageRecord]) -> str | None:
    """For a single-page target: the next page its page links to, if any."""
    if plan.follows_pagination:
        return None
    return next((p.next_url for p in loaded if p.kind == "listing" and p.next_url), None)


def _notices(plan: CrawlPlan, loaded: list[PageRecord], continues: str | None) -> list[str]:
    notices = []
    if continues:
        notices.append(
            f"This page links to a next page ({continues}). If the listing continues "
            "there, set the target type to “Paginated listing”. Until then, postings "
            "that drop off this page are not marked inactive."
        )
    omitted = sum(p.links_omitted for p in loaded)
    if omitted:
        notices.append(
            f"{omitted} link(s) on very link-heavy pages were not numbered, so "
            "postings there may lack a URL."
        )
    return notices


# ---------------------------------------------------------------------------
# Outcome recording
# ---------------------------------------------------------------------------

def _owned(target_id: str, claim_id: str) -> dict:
    """Filter matching the target only while this run still holds its claim."""
    return {"_id": ObjectId(target_id), "run.id": claim_id}


def _usage_fields(usage: extraction.Usage | None) -> dict:
    if usage is None:
        return {}
    return {
        "extraction_calls": usage.calls,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
    }


async def _record_failure(
    db, target_id: str, claim_id: str, session_id, message: str, stage: str,
    progress: _Progress | None = None,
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
                # A failed scrape still spent what it spent.
                **_usage_fields(progress.usage if progress else None),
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
    triggered_by: str = "manual",
) -> None:
    """Scrape one claimed target and record the outcome on its session and
    target. Does nothing if ``claim_id`` no longer holds the target."""
    target = await db.scrape_targets.find_one(_owned(target_id, claim_id))
    if not target:
        log.warning("Target %s is not held by claim %s; nothing to do", target_id, claim_id)
        return
    url: str = target["url"]

    prompt = await build_system_prompt(db, target)
    system_prompt = prompt.text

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
                "domain_focus": prompt.domain_focus,
                "overall_goal": prompt.overall_goal,
                "target_goal": prompt.target_goal,
                "jobs_found": 0,
                "new_jobs": 0,
                "error": None,
                "triggered_by": triggered_by,
                "fetcher": "apify",
            }
        )
    ).inserted_id

    progress = _Progress()
    deadline = settings.scrape_deadline_seconds
    try:
        async with asyncio.timeout(deadline):
            await _scrape(
                db, target, target_id, claim_id, session_id, progress,
                system_prompt=system_prompt,
            )
    except TimeoutError:
        await asyncio.shield(_abort_quietly(progress))
        message = f"The scrape did not finish within its {deadline:g}s limit and was stopped."
        log.warning("Scrape of target %s: %s", target_id, message)
        await asyncio.shield(
            _record_failure(db, target_id, claim_id, session_id, message, "timeout", progress)
        )
    except asyncio.CancelledError:
        # The backend is shutting down (or this run lost its claim). Leave
        # nothing running and nothing marked as running, then let the
        # cancellation proceed.
        await asyncio.shield(_abort_quietly(progress))
        message = "Interrupted: the backend stopped while this scrape was running."
        log.warning("Scrape of target %s: %s", target_id, message)
        await asyncio.shield(
            _record_failure(db, target_id, claim_id, session_id, message, "interrupted", progress)
        )
        raise
    except ScrapeFailure as exc:
        log.warning("Scrape of target %s failed (%s): %s", target_id, exc.stage, exc)
        await _record_failure(db, target_id, claim_id, session_id, str(exc), exc.stage, progress)
    except Exception as exc:
        log.exception("Scrape of target %s crashed", target_id)
        message = f"Unexpected error: {type(exc).__name__}: {exc}"
        await _record_failure(db, target_id, claim_id, session_id, message, "internal", progress)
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
) -> None:
    # 1. Configuration — fail before anything is spent.
    token, token_source, token_problem = await preflight.apify_token_state(db)
    if not token:
        raise ScrapeFailure(token_problem or APIFY_TOKEN_MISSING, stage="config")
    if preflight.anthropic_key_problem():
        raise ScrapeFailure(ANTHROPIC_KEY_MISSING, stage="config")
    try:
        plan = crawl_plan.plan_for(target)
    except crawl_plan.InvalidTarget as exc:
        raise ScrapeFailure(f"This target cannot be scraped: {exc}", stage="config") from exc
    # Checked again here, at the moment of spending: this scrape may have
    # waited in the queue while others used up the budget.
    spent = await budget.usage_last_24h(db)
    if spent["exhausted"]:
        raise ScrapeFailure(f"Not started: {spent['message']}", stage="budget")
    await db.agent_sessions.update_one(
        {"_id": session_id},
        {
            "$set": {
                "target_type": plan.target_type,
                "max_listing_pages": plan.max_listing_pages,
                "max_detail_pages": plan.max_detail_pages,
                "page_budget": plan.page_budget,
            }
        },
    )

    # 2–3. Fetch.
    progress.gateway = build_gateway(token)
    try:
        fetched = await _fetch_pages(db, session_id, progress, plan)
    except ApifyError as exc:
        raise ScrapeFailure(str(exc), stage="fetch") from exc
    reasons = list(fetched.reasons)

    # 4. Extract and validate, page by page, within the request budget.
    usage = progress.usage = extraction.Usage(max_calls=settings.max_extraction_calls_per_scrape)
    observed: list[extraction.ExtractedJob] = []
    rejected: list[dict] = []
    raw_count = unresolved_links = chunks = chunks_read = 0
    for index, page in enumerate(fetched.loaded):
        try:
            result = await extraction.extract_page(page, system_prompt=system_prompt, usage=usage)
        except extraction.FatalExtractionError as exc:
            if not observed:
                raise ScrapeFailure(str(exc), stage="extract") from exc
            # Keep what was read before the failure, and say what was not.
            reasons.append(
                _reason("extraction_failed", f"Reading stopped at {page.source_url}: {exc}")
            )
            break
        observed.extend(result.jobs)
        rejected.extend(result.rejected)
        reasons.extend(result.problems)
        raw_count += result.raw_count
        unresolved_links += result.unresolved_links
        chunks += result.chunks
        chunks_read += result.chunks_read
        unread = len(fetched.loaded) - index - 1
        if usage.exhausted and unread:
            if not any(p["code"] == "extraction_call_limit" for p in result.problems):
                reasons.append(
                    _reason(
                        "extraction_call_limit",
                        f"The limit of {usage.max_calls} Claude requests per scrape "
                        "was reached.",
                    )
                )
            reasons.append(
                _reason(
                    "pages_unread",
                    f"{unread} further page(s) were loaded but not read because of "
                    "that limit.",
                )
            )
            break

    if chunks_read == 0:
        # Pages were loaded but not one piece of text could be read: that is
        # a failure, not a partial result with nothing in it.
        problem = next(
            (r["message"] for r in reasons if r["code"] in _EXTRACTION_PROBLEMS),
            "No page text could be read.",
        )
        raise ScrapeFailure(problem, stage="extract")

    jobs = extraction.merge_observations(observed)

    # 5. Persist and close — only if this run is still the target's run.
    if not await db.scrape_targets.find_one(_owned(target_id, claim_id), {"_id": 1}):
        raise ScrapeFailure(
            "This run was superseded (its claim on the target was released) "
            "before it could store results; nothing was written.",
            stage="superseded",
        )
    now = utcnow()
    stored = await store.record_observations(db, target, target_id, jobs, run_id=claim_id, now=now)

    status = "partial" if reasons else "completed"
    # Only a scrape that covered the whole board says anything about the
    # postings it did not see.
    if status != "completed":
        inactive_check, swept = "skipped_partial", store.SweepReport()
    elif not fetched.covers_whole_board:
        inactive_check, swept = "skipped_board_continues", store.SweepReport()
    else:
        inactive_check = "done"
        swept = await store.sweep_missing(db, target_id, run_id=claim_id, now=now)
        if swept.missed:
            fetched.notices.append(
                f"{swept.missed} posting(s) stored for this target were not on the board "
                f"this time; {swept.deactivated} of them are now marked inactive (a posting "
                f"is, after {settings.inactive_after_missed_runs} complete scans without it)."
            )
    summary = None
    if reasons:
        summary = "Partial result: " + reasons[0]["message"].splitlines()[0]
        if len(reasons) > 1:
            summary += f" (+{len(reasons) - 1} more — see the session)"
        log.warning("Scrape of target %s is partial: %s", target_id, [r["code"] for r in reasons])

    active_count, inactive_count = await store.counts(db, target_id)
    await db.scrape_targets.update_one(
        _owned(target_id, claim_id),
        {
            "$set": {
                "last_scraped_at": now,
                "status": status,
                "last_error": summary,
                "last_notices": fetched.notices,
                "job_count": active_count,
                "inactive_job_count": inactive_count,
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
                "status": status,
                "partial_reasons": reasons,
                "notices": fetched.notices,
                "jobs_found": len(jobs),
                "new_jobs": stored.new,
                "jobs_updated": stored.updated,
                "jobs_reactivated": stored.reactivated,
                "jobs_missed": swept.missed,
                "jobs_deactivated": swept.deactivated,
                "inactive_check": inactive_check,
                "job_changes": [
                    {**change, "old": str(change["old"])[:200], "new": str(change["new"])[:200]}
                    for change in stored.changes[:MAX_STORED_CHANGES]
                ],
                "jobs_extracted": raw_count,
                "jobs_rejected": len(rejected),
                "rejections": rejected[:MAX_STORED_REJECTIONS],
                "links_unresolved": unresolved_links,
                "pages_loaded": len(fetched.loaded),
                "pages_failed": len(fetched.failed),
                "pages": [
                    {"url": p.source_url, "kind": p.kind, "chars": len(p.text)}
                    for p in fetched.loaded
                ][:200],
                "extraction_chunks": chunks,
                "extraction_chunks_read": chunks_read,
                **_usage_fields(usage),
                "token_source": token_source,
            }
        },
    )
