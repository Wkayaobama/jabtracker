"""Reverse-engineer unknown careers pages into a fetchable JSON/HTML URL.

When `normalize_url` doesn't know a board (unknown host, custom careers
site, marketing shell), the primary httpx fetch returns a page whose
body text has no job content — Claude extracts `{"jobs": []}`.

This module uses Claude as a second-pass "where do jobs come from on
this page?" oracle. It sees the raw HTML plus the known script
sources, and must return either a single fetchable URL (string) or
`None` (via the schema's `found` flag). Output is machine-parseable
because we force it through a tool-use schema — no free-text parsing.

The discovered URL is intended to be cached per-hostname in Mongo
(`url_rewrite_cache` collection) so the extra Claude call is a
one-time cost per domain, not per scrape.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from app.claude_examples import get_client
from app.config import settings
from app.url_patterns import match_html


log = logging.getLogger(__name__)


_DISCOVERY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "found": {
            "type": "boolean",
            "description": (
                "True if you identified a specific URL this page uses to "
                "fetch job postings. False if you could not."
            ),
        },
        "jobs_url": {
            "type": "string",
            "description": (
                "The absolute URL this page (or its JS bundles) fetches "
                "job postings from. Prefer a JSON/API endpoint if visible "
                "in the HTML. Must be a full http(s) URL. Empty string "
                "if found is false."
            ),
        },
        "reasoning": {
            "type": "string",
            "description": (
                "One short sentence saying where you found the URL: "
                "a <script src>, a data-* attribute, a JSON config blob, "
                "a visible link, or an iframe."
            ),
        },
    },
    "required": ["found", "jobs_url", "reasoning"],
}


_SYSTEM_PROMPT = (
    "You are a careful web reverse-engineer. Given the HTML of a careers "
    "page that renders jobs via JavaScript, your job is to identify the "
    "exact URL the page uses to fetch job data — typically a JSON API "
    "on a sibling host (e.g. boards-api.greenhouse.io, api.lever.co, "
    "jobs-api.<company>.com), or occasionally an iframe/embed src.\n\n"
    "Look at: <script src> URLs, data-* attributes, JSON blobs embedded "
    "in <script type=\"application/json\">, iframe src, meta tags, link "
    "rel=alternate, obvious JS fetch() patterns.\n\n"
    "Return an absolute URL if you find one that looks job-related. "
    "If nothing in the HTML identifies a jobs endpoint, return found=false. "
    "Do not guess a URL that is not present in the HTML."
)


# Cap the HTML we hand to Claude. Enough to see <head>, early <body>,
# inline config JSON, and most script tags. More than ~40k just bloats
# token cost without adding signal for this task.
MAX_HTML_CHARS = 40_000


_ABS_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Cheap static fast paths — if a known embed signature in `url_patterns`
# resolves the jobs endpoint, we return that URL without calling Claude.
# Add new signatures in url_patterns._RAW_PATTERNS with scope="html".
# ---------------------------------------------------------------------------


def _static_discover(html: str) -> Optional[tuple[str, str]]:
    """Return (rule_name, api_url) from the url_patterns html rules, or None."""
    return match_html(html)


async def discover_jobs_endpoint(
    html: str,
    source_url: str,
    model: Optional[str] = None,
) -> Optional[str]:
    """Ask Claude which URL this careers page fetches jobs from.

    Fast path: if the HTML contains a known embed signature (Greenhouse
    embed script with `?for=<slug>`, etc.), return the derived API URL
    without calling Claude.

    Slow path: hand Claude the HTML with a forced tool-use schema and
    return the URL it names, or None if it couldn't find one.

    Safe to call with an empty or tiny HTML string — returns None.
    """
    html = (html or "").strip()
    if not html:
        return None

    static = _static_discover(html)
    if static and static[1] != source_url:
        rule_name, api_url = static
        log.info("url_discover: static match (%s) %s -> %s", rule_name, source_url, api_url)
        return api_url

    client = get_client()
    prompt = (
        f"Source page: {source_url}\n\n"
        f"HTML (truncated to {MAX_HTML_CHARS} chars):\n"
        f"```html\n{html[:MAX_HTML_CHARS]}\n```"
    )

    tool = {
        "name": "report_jobs_endpoint",
        "description": "Report the URL this careers page fetches jobs from, or that none was found.",
        "input_schema": _DISCOVERY_SCHEMA,
    }

    try:
        resp = await client.messages.create(
            model=model or settings.ai_model,
            max_tokens=512,
            system=_SYSTEM_PROMPT,
            tools=[tool],
            tool_choice={"type": "tool", "name": "report_jobs_endpoint"},
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:
        log.warning("url_discover: Claude call failed for %s: %s", source_url, exc)
        return None

    for block in resp.content:
        if block.type == "tool_use" and block.name == "report_jobs_endpoint":
            data = block.input or {}
            if not data.get("found"):
                log.info("url_discover: no endpoint found for %s", source_url)
                return None
            candidate = (data.get("jobs_url") or "").strip()
            if not candidate or not _ABS_URL_RE.match(candidate):
                log.info(
                    "url_discover: Claude returned non-absolute URL %r for %s",
                    candidate,
                    source_url,
                )
                return None
            if candidate == source_url:
                # Would be a pointless retry — Claude just named the input URL.
                log.info("url_discover: discovered URL equals source for %s", source_url)
                return None
            log.info(
                "url_discover: %s -> %s (%s)",
                source_url,
                candidate,
                data.get("reasoning", "")[:120],
            )
            return candidate

    return None
