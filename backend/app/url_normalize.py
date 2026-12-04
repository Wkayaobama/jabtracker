"""Rewrite user-friendly careers URLs to server-rendered JSON APIs.

Some job boards (Lever, Greenhouse) render their public careers pages
as JS-hydrated SPAs. An httpx-only fetcher (no headless browser) gets
nothing useful from those URLs. But each board also publishes a
server-rendered JSON endpoint at a sibling host. We rewrite known
patterns to those endpoints so the non-Apify path can still recover
jobs.

Unknown patterns pass through unchanged, so a plain server-rendered
careers page keeps working.

Used from:
  - backend/app/scripts/check_real_scrape.py (CLI entry)
  - backend/app/routes/targets.py             (frontend / API entry)
"""
from __future__ import annotations

import re


_URL_REWRITES: list[tuple[re.Pattern[str], "callable"]] = [
    (
        re.compile(r"^https?://jobs\.lever\.co/([^/?#]+)/?$"),
        lambda m: f"https://api.lever.co/v0/postings/{m.group(1)}?mode=json",
    ),
    (
        re.compile(r"^https?://boards\.greenhouse\.io/([^/?#]+)/?$"),
        lambda m: f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs",
    ),
]


def normalize_url(url: str) -> str:
    """Return the JSON-endpoint equivalent of `url` if known, else `url`.

    Idempotent: a URL that was already in its normalized form (e.g.
    `https://api.lever.co/v0/postings/<co>?mode=json`) does not match
    any rewrite rule and passes through.
    """
    for pattern, builder in _URL_REWRITES:
        m = pattern.match(url)
        if m:
            return builder(m)
    return url
