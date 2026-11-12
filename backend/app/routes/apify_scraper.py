"""Apify-backed scraping pipeline.

Model: **Apify as fetcher, Claude as extractor.**
  1. Resolve APIFY_TOKEN (env → encrypted vault).
  2. Call `apify/web-scraper` with a trivial pageFunction that returns
     `document.body.innerText`. Apify handles JS rendering, proxies,
     and anti-bot headaches we don't want in our stack.
  3. Hand the returned text blob to `claude_examples.extract_structured`
     to parse job postings against `_JOB_EXTRACTION_SCHEMA`.
  4. Persist (dedupe by target + title + company) to `db.job_postings`.
  5. Log the run as an `agent_sessions` document — same shape as the
     legacy httpx path, so `/api/jobs` and `/api/sessions` keep working
     without changes.

Routes live in `scraper.py`; this module only exposes
`resolve_apify_token` and `run_apify_scrape`.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from apify_client import ApifyClientAsync
from bson import ObjectId

from app.claude_examples import extract_structured
from app.config import settings

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared extraction schema + category enum (kept in sync with scraper.py)
# ---------------------------------------------------------------------------
CATEGORIES = [
    "Engineering", "Marketing", "Sales", "HR", "Finance",
    "Design", "Operations", "Product", "Legal", "Other",
]

_JOB_EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "jobs": {
            "type": "array",
            "description": "List of job postings extracted from the page",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "company": {"type": "string"},
                    "location": {"type": "string"},
                    "description": {
                        "type": "string",
                        "description": "Brief job description (max 300 chars)",
                    },
                    "url": {"type": "string"},
                    "salary_range": {"type": "string"},
                    "posted_at": {"type": "string"},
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


# ---------------------------------------------------------------------------
# Token resolution — env first, encrypted vault fallback.
# ---------------------------------------------------------------------------

async def resolve_apify_token(db) -> tuple[Optional[str], Optional[str]]:
    """Return (token, source). source ∈ {"env", "vault", None}."""
    env_token = (settings.apify_token or "").strip()
    if env_token:
        return env_token, "env"

    doc = await db.secrets.find_one({"variable_name": "APIFY_TOKEN"})
    if doc and doc.get("encrypted_value"):
        # Local import so a missing / misconfigured vault seed doesn't
        # crash the status endpoint — only crashes when we actually
        # try to resolve from the vault.
        from app.routes.secrets import _decrypt
        try:
            return _decrypt(doc["encrypted_value"]), "vault"
        except Exception as exc:
            log.warning("Failed to decrypt APIFY_TOKEN from vault: %s", exc)
            return None, None

    return None, None


# ---------------------------------------------------------------------------
# Core pipeline.
# ---------------------------------------------------------------------------

_PAGE_FUNCTION = """\
async function pageFunction(context) {
    const { $, request } = context;
    return {
        url: request.url,
        text: $('body').text(),
    };
}
"""


async def run_apify_scrape(
    db,
    target_id: str,
    max_items: int = 50,
    triggered_by: str = "manual",
) -> None:
    """Fetch target URL via Apify, extract jobs with Claude, persist results."""
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    if not target:
        return
    url: str = target["url"]

    # Agent config → system prompt (same recipe as the legacy scraper).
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
        "fetcher": "apify",
        "max_items": max_items,
    }
    session_id = (await db.agent_sessions.insert_one(session_doc)).inserted_id

    try:
        token, source = await resolve_apify_token(db)
        if not token:
            raise RuntimeError(
                "Apify token not configured — set APIFY_TOKEN in .env or "
                "store it in the vault under the name APIFY_TOKEN."
            )

        # 1. Apify run — pageFunction returns one dataset item per page.
        client = ApifyClientAsync(token=token)
        actor_input: dict[str, Any] = {
            "startUrls": [{"url": url}],
            "pageFunction": _PAGE_FUNCTION,
            "maxItems": max_items,
            "maxRequestsPerCrawl": max_items,
            "linkSelector": "",
            "proxyConfiguration": {"useApifyProxy": True},
        }
        run = await client.actor("apify/web-scraper").call(run_input=actor_input)
        if not run or not run.get("defaultDatasetId"):
            raise RuntimeError("Apify run returned no dataset.")

        # 2. Pull the text blob(s) from the run's default dataset.
        pages_text: list[str] = []
        async for item in client.dataset(run["defaultDatasetId"]).iterate_items():
            text = (item.get("text") or "").strip()
            if text:
                pages_text.append(text)
        if not pages_text:
            raise RuntimeError("Apify returned no text — target page may be blocked.")

        # Flatten + cap to keep the Claude prompt bounded (~12k chars).
        combined = "\n\n---\n\n".join(pages_text)[:12_000]

        # 3. Claude extraction — unchanged from the legacy httpx path.
        result = await extract_structured(
            user_message=(
                f"Extract every distinct job posting from the text below "
                f"(scraped from: {url}).\n\n"
                f"For each posting: title, company, location, short description "
                f"(≤300 chars), URL if visible, salary range, posting date, "
                f"category from the enum, and up to 5 skill tags. "
                f"Empty string for missing fields.\n\n"
                f"PAGE TEXT:\n{combined}"
            ),
            schema=_JOB_EXTRACTION_SCHEMA,
            schema_name="job_listings",
            schema_description="Structured job postings from a job board",
            system_prompt=system_prompt,
            max_tokens=4096,
        )
        jobs = result.get("jobs", [])

        # 4. Persist (dedupe by target + case-insensitive title+company).
        new_count = 0
        for job in jobs:
            title = (job.get("title") or "").strip()
            company = (job.get("company") or "").strip()
            if not title:
                continue
            exists = await db.job_postings.find_one(
                {
                    "target_id": target_id,
                    "title": {"$regex": f"^{re.escape(title)}$", "$options": "i"},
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
                        "fetcher": "apify",
                    }
                )
                new_count += 1

        # 5. Close target + session.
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
                    "token_source": source,
                }
            },
        )

    except Exception as exc:
        now = datetime.utcnow()
        err_str = str(exc)
        log.warning("Apify scrape failed for target %s: %s", target_id, err_str)
        await db.scrape_targets.update_one(
            {"_id": ObjectId(target_id)},
            {"$set": {"status": "error", "last_error": err_str, "last_scraped_at": now}},
        )
        await db.agent_sessions.update_one(
            {"_id": session_id},
            {"$set": {"completed_at": now, "status": "error", "error": err_str}},
        )
