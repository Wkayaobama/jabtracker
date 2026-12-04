"""Centralised registry of URL/HTML rewrite rules.

A single dict is the source of truth for every known job-board pattern
in the project. Each entry maps a signature regex (with *named groups*)
to an output URL (a `str.format` template that references those names).

Scope selects where the rule fires:

- ``"url"``  — matched against a user-supplied URL (used by
               ``url_normalize.normalize_url``).
- ``"html"`` — matched against fetched page HTML (used by
               ``url_discover.discover_jobs_endpoint`` as a cheap
               static fast path before falling back to Claude).

Adding a new board is a one-entry change here, and both the input
normalizer and the content-level discovery automatically pick it up.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional, Tuple


Scope = Literal["url", "html"]


@dataclass(frozen=True)
class UrlPattern:
    name: str
    scope: Scope
    regex: re.Pattern[str]
    template: str
    notes: str


# ---------------------------------------------------------------------------
# Raw table — the ONE place to add a new board.
# ---------------------------------------------------------------------------
_RAW_PATTERNS: dict[str, dict] = {
    # Direct Lever board URL.
    "lever_board": {
        "scope": "url",
        "regex": r"^https?://jobs\.lever\.co/(?P<slug>[^/?#]+)/?$",
        "template": "https://api.lever.co/v0/postings/{slug}?mode=json",
        "notes": "User-pasted Lever board page -> JSON API.",
    },
    # Direct Greenhouse board URL.
    "greenhouse_board": {
        "scope": "url",
        "regex": r"^https?://boards\.greenhouse\.io/(?P<slug>[^/?#]+)/?$",
        "template": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
        "notes": "User-pasted Greenhouse board page -> JSON API.",
    },
    # HTML-level: any careers page embedding a Greenhouse job board via
    # <script src="boards.greenhouse.io/embed/job_board/js?for=<slug>">.
    "greenhouse_embed_script": {
        "scope": "html",
        "regex": (
            r"boards\.greenhouse\.io/embed/job_board/js"
            r"[^\"'\s<>]*\?[^\"'\s<>]*\bfor=(?P<slug>[\w-]+)"
        ),
        "template": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
        "notes": "Marketing/careers page embedding a Greenhouse board.",
    },
}


PATTERNS: dict[str, UrlPattern] = {
    name: UrlPattern(
        name=name,
        scope=entry["scope"],
        regex=re.compile(entry["regex"], re.IGNORECASE),
        template=entry["template"],
        notes=entry["notes"],
    )
    for name, entry in _RAW_PATTERNS.items()
}


# ---------------------------------------------------------------------------
# Lookup helpers.
# ---------------------------------------------------------------------------


def _apply(pattern: UrlPattern, text: str) -> Optional[str]:
    m = pattern.regex.search(text)
    if not m:
        return None
    return pattern.template.format(**m.groupdict())


def match_url(url: str) -> Optional[Tuple[str, str]]:
    """First scope='url' rule matching `url`, as (rule_name, rewritten).

    Idempotent: an already-rewritten URL doesn't match any rule, so
    this returns None for it (callers treat None as pass-through).
    """
    for p in PATTERNS.values():
        if p.scope != "url":
            continue
        rewritten = _apply(p, url)
        if rewritten and rewritten != url:
            return p.name, rewritten
    return None


def match_html(html: str) -> Optional[Tuple[str, str]]:
    """First scope='html' rule matching `html`, as (rule_name, api_url)."""
    if not html:
        return None
    for p in PATTERNS.values():
        if p.scope != "html":
            continue
        api_url = _apply(p, html)
        if api_url:
            return p.name, api_url
    return None
