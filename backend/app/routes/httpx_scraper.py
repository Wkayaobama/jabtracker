"""httpx-only scraping pipeline (no Apify).

Fetch the target URL with httpx, strip HTML to plain text, hand to
Claude's `extract_structured` with the same job schema the Apify path
uses, dedupe into `db.job_postings`. Same orchestration shape as
`apify_scraper.run_apify_scrape` so the HTTP route can swap one for
the other without changing its contract.

Works when the target URL is server-rendered (plain HTML, or a JSON
endpoint whose body Claude can parse as text). It does NOT handle
JS-hydrated SPAs on its own — those are expected to be rewritten
upstream by `app.url_normalize.normalize_url` to a server-rendered
sibling endpoint (Lever's `/v0/postings/...`, Greenhouse's boards API,
etc.) before they ever reach this module.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

import httpx
from bson import ObjectId

from app.claude_examples import extract_structured
from app.url_cache import lookup_rewrite, store_rewrite
from app.url_discover import discover_jobs_endpoint
from app.url_normalize import normalize_url


log = logging.getLogger(__name__)


CATEGORIES = [
    "Engineering", "Marketing", "Sales", "HR", "Finance",
    "Design", "Operations", "Product", "Legal", "Other",
]

JOB_EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "jobs": {
            "type": "array",
            "description": "List of job postings extracted from the page",
            "items": {
                "type": "object",
                "properties": {
                    "title":        {"type": "string"},
                    "company":      {"type": "string"},
                    "location":     {"type": "string"},
                    "description":  {
                        "type": "string",
                        "description": "Brief job description (max 300 chars)",
                    },
                    "url":          {"type": "string"},
                    "salary_range": {"type": "string"},
                    "posted_at":    {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": CATEGORIES,
                        "description": "Best-fit department category",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Key skills or technologies (max 5)",
                    },
                },
                "required": ["title", "category"],
            },
        }
    },
    "required": ["jobs"],
}


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def html_to_text(html: str) -> str:
    """Crude HTML -> text. Drops script/style blocks, strips tags."""
    html = re.sub(
        r"<(script|style)[^>]*>.*?</\1>",
        " ",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = _TAG_RE.sub(" ", html)
    return _WS_RE.sub(" ", text).strip()


_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0 Safari/537.36"
)


async def _fetch_html(url: str) -> str:
    """GET `url`, return the raw response body. Raises on non-2xx."""
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=30.0,
        headers={"User-Agent": _USER_AGENT},
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


async def _extract_jobs_from_html(
    html: str,
    source_url: str,
    system_prompt: str,
    max_text_chars: int = 12_000,
    max_tokens: int = 4096,
) -> list[dict]:
    """Strip `html` to text and Claude-extract jobs. No network for fetch."""
    text = html_to_text(html)[:max_text_chars]
    if not text:
        return []
    result = await extract_structured(
        user_message=(
            f"Extract every distinct job posting from the text below "
            f"(scraped from: {source_url}).\n\n"
            f"For each posting: title, company, location, short description "
            f"(<=300 chars), URL if visible, salary range, posting date, "
            f"category from the enum, and up to 5 skill tags. "
            f"Empty string for missing fields.\n\n"
            f"PAGE TEXT:\n{text}"
        ),
        schema=JOB_EXTRACTION_SCHEMA,
        schema_name="job_listings",
        schema_description="Structured job postings from a job board",
        system_prompt=system_prompt,
        max_tokens=max_tokens,
    )
    return result.get("jobs", []) or []


async def scrape_url_via_httpx(
    url: str,
    system_prompt: str,
    max_text_chars: int = 12_000,
    max_tokens: int = 4096,
) -> list[dict]:
    """Fetch `url`, strip to text, Claude-extract jobs. Returns list of jobs.

    No DB writes. No reverse-engineer fallback — use `scrape_url_resilient`
    for that. Kept as the simplest building block.
    """
    html = await _fetch_html(url)
    return await _extract_jobs_from_html(
        html, url, system_prompt, max_text_chars, max_tokens
    )


async def scrape_url_resilient(
    url: str,
    system_prompt: str,
    *,
    db=None,
    allow_discovery: bool = True,
    max_text_chars: int = 12_000,
    max_tokens: int = 4096,
) -> dict:
    """Fetch + extract with normalize -> cache -> discover fallback chain.

    Returns a dict:
        {
            "jobs": [...],
            "url_used": "...",  # final URL that actually produced the jobs
            "steps": [...],     # audit trail, one entry per attempt step
        }

    `db=None` skips the Mongo cache (lookup and store become no-ops).
    `allow_discovery=False` skips the Claude reverse-engineer call;
    behaves like `scrape_url_via_httpx` with an audit trail.
    """
    steps: list[dict] = []

    # 1. Static rewrite rules (Lever, Greenhouse boards.*).
    normalized = normalize_url(url)
    if normalized != url:
        steps.append({"step": "normalize", "from": url, "to": normalized})
    current_url = normalized

    # 2. Mongo cache lookup — a prior discovery may have mapped this URL.
    cached = await lookup_rewrite(db, current_url)
    if cached:
        steps.append({"step": "cache_lookup", "from": current_url, "to": cached})
        current_url = cached
    else:
        steps.append({"step": "cache_lookup", "from": current_url, "to": None})

    # 3. Primary fetch + extract.
    try:
        html = await _fetch_html(current_url)
        steps.append({"step": "fetch", "url": current_url, "status": "ok", "html_chars": len(html)})
    except Exception as exc:
        steps.append({"step": "fetch", "url": current_url, "status": "error", "error": str(exc)})
        return {"jobs": [], "url_used": current_url, "steps": steps}

    jobs = await _extract_jobs_from_html(
        html, current_url, system_prompt, max_text_chars, max_tokens
    )
    steps.append({"step": "extract", "url": current_url, "jobs_found": len(jobs)})

    if jobs or not allow_discovery:
        return {"jobs": jobs, "url_used": current_url, "steps": steps}

    # 4. Empty result — ask Claude to reverse-engineer the page.
    discovered = await discover_jobs_endpoint(html, current_url)
    steps.append({"step": "discover", "source": current_url, "found": discovered})
    if not discovered:
        return {"jobs": [], "url_used": current_url, "steps": steps}

    # 5. Retry on the discovered URL.
    try:
        html2 = await _fetch_html(discovered)
        steps.append({"step": "fetch", "url": discovered, "status": "ok", "html_chars": len(html2)})
    except Exception as exc:
        steps.append({"step": "fetch", "url": discovered, "status": "error", "error": str(exc)})
        return {"jobs": [], "url_used": discovered, "steps": steps}

    jobs2 = await _extract_jobs_from_html(
        html2, discovered, system_prompt, max_text_chars, max_tokens
    )
    steps.append({"step": "extract", "url": discovered, "jobs_found": len(jobs2)})

    # 6. Cache the rewrite for future scrapes of the same source URL.
    if jobs2:
        await store_rewrite(db, current_url, discovered)
        steps.append({"step": "cache_store", "from": current_url, "to": discovered})

    return {"jobs": jobs2, "url_used": discovered, "steps": steps}


async def run_httpx_scrape(
    db,
    target_id: str,
    max_items: int = 50,  # kept for signature parity with the Apify path
    triggered_by: str = "manual",
) -> None:
    """Full httpx orchestration: fetch + extract + dedupe + persist.

    Mirrors `apify_scraper.run_apify_scrape` so the HTTP route can swap
    which orchestrator it hands to BackgroundTasks without any other
    change. `max_items` is ignored (single-URL fetch; honored only for
    API-shape compatibility).
    """
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    if not target:
        return
    url: str = normalize_url(target["url"])

    # Agent config → system prompt (same recipe as the Apify path).
    agent_cfg = await db.agent_config.find_one({"_id": "default"}) or {}
    from app.routes.agent_config import DEFAULT_SYSTEM_PROMPT
    base_prompt: str = agent_cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
    domain_focus: list = agent_cfg.get("domain_focus") or []
    target_goal: str = target.get("goal") or ""
    system_prompt = base_prompt
    if domain_focus:
        system_prompt += (
            f"\n\nDomain focus areas: {', '.join(domain_focus)}. "
            "Prioritise and flag roles that match these domains."
        )
    if target_goal:
        system_prompt += f"\n\nTarget-specific goal: {target_goal}"

    session_doc = {
        "target_id": target_id,
        "target_name": target.get("name", ""),
        "target_url": url,
        "started_at": datetime.utcnow(),
        "completed_at": None,
        "status": "running",
        "prompt_used": system_prompt,
        "domain_focus": domain_focus,
        "target_goal": target_goal,
        "jobs_found": 0,
        "new_jobs": 0,
        "error": None,
        "triggered_by": triggered_by,
        "fetcher": "httpx",
        "max_items": max_items,
    }
    session_id = (await db.agent_sessions.insert_one(session_doc)).inserted_id

    try:
        jobs = await scrape_url_via_httpx(url=url, system_prompt=system_prompt)

        new_count = 0
        for job in jobs:
            title = (job.get("title") or "").strip()
            company = (job.get("company") or "").strip()
            if not title:
                continue
            exists = await db.job_postings.find_one(
                {
                    "target_id": target_id,
                    "title":   {"$regex": f"^{re.escape(title)}$",   "$options": "i"},
                    "company": {"$regex": f"^{re.escape(company)}$", "$options": "i"},
                }
            )
            if not exists:
                await db.job_postings.insert_one(
                    {
                        **job,
                        "target_id": target_id,
                        "target_name": target.get("name", ""),
                        "target_url": url,
                        "scraped_at": datetime.utcnow(),
                        "fetcher": "httpx",
                    }
                )
                new_count += 1

        now = datetime.utcnow()
        job_count = await db.job_postings.count_documents({"target_id": target_id})
        await db.scrape_targets.update_one(
            {"_id": ObjectId(target_id)},
            {
                "$set": {
                    "last_scraped_at": now,
                    "status": "completed",
                    "last_error": None,
                    "job_count": job_count,
                },
                "$inc": {"scrape_count": 1},
            },
        )
        await db.agent_sessions.update_one(
            {"_id": session_id},
            {
                "$set": {
                    "completed_at": now,
                    "status": "completed",
                    "jobs_found": len(jobs),
                    "new_jobs": new_count,
                }
            },
        )

    except Exception as exc:
        now = datetime.utcnow()
        err_str = str(exc)
        log.warning("httpx scrape failed for target %s: %s", target_id, err_str)
        await db.scrape_targets.update_one(
            {"_id": ObjectId(target_id)},
            {"$set": {"status": "error", "last_error": err_str, "last_scraped_at": now}},
        )
        await db.agent_sessions.update_one(
            {"_id": session_id},
            {"$set": {"completed_at": now, "status": "error", "error": err_str}},
        )
