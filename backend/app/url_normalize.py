"""Rewrite user-friendly careers URLs to server-rendered JSON APIs.

Thin wrapper over `app.url_patterns.match_url`. Keeps the public
signature `normalize_url(url) -> str` stable so callers
(`routes/targets.py`, the CLI, `scrape_url_resilient`) don't change
when a new board is added. All board rules live in
`url_patterns.PATTERNS` — add new ones there, not here.

Idempotent: a URL that is already a normalized form (e.g.
`https://api.lever.co/v0/postings/<co>?mode=json`) does not match any
rule and passes through unchanged.
"""
from __future__ import annotations

from app.url_patterns import match_url


def normalize_url(url: str) -> str:
    """Return the JSON-endpoint equivalent of `url` if a scope='url'
    rule matches, else `url` unchanged."""
    result = match_url(url)
    return result[1] if result else url
