"""Diagnostic: what signals does a given careers URL serve?

Fetches the URL with httpx (same UA as the scraper), strips tags from
the body, and prints a tabular rundown of the signals the scraper
looks for — known-board hostnames, script srcs, embed scripts with
slugs, JSON config blobs, Next.js hydration data, generic "board
token" patterns, and every job-boardish absolute URL found in the
response. Use it when a new careers site isn't recovering jobs through
`check_real_scrape` to decide which rewrite rule to add in
`app.url_patterns._RAW_PATTERNS`.

Also runs the current registry against the response so you can see
whether an existing scope='html' rule already matches (and which one).

Usage (inside the backend container):
    docker compose exec backend python -m app.scripts.probe_url <url>

Example:
    docker compose exec backend python -m app.scripts.probe_url https://www.greenhouse.com/uk/careers/opportunities
"""
from __future__ import annotations

import re
import sys

import httpx

from app.url_patterns import match_html, match_url


_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0 Safari/537.36"
)


# Known hostnames and tokens a careers site might leak. Extending this
# list helps the probe guide you toward a new rule — it doesn't change
# scraper behaviour.
_HAS_SIGNALS = (
    "boards.greenhouse.io",
    "boards-api.greenhouse.io",
    "job-boards.greenhouse.io",
    "api.greenhouse.io",
    "grnh.se",
    "jobs.lever.co",
    "api.lever.co",
    "myworkdayjobs.com",
    "wd1.myworkdayjobs.com",
    "wd5.myworkdayjobs.com",
    "ashbyhq.com",
    "jobs.ashbyhq.com",
    "smartrecruiters.com",
    "icims.com",
    "workable.com",
    "recruitee.com",
    "__NEXT_DATA__",
    "board_token",
    "boardToken",
    "data-board-token",
    "data-token",
    "api/v1/boards",
)


def _print_row(label: str, value) -> None:
    print(f"{label:<32}  {value}")


def probe(url: str) -> int:
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": _UA},
            follow_redirects=True,
            timeout=30,
        )
    except Exception as exc:
        print(f"fetch_failed: {exc}", file=sys.stderr)
        return 2

    html = resp.text
    _print_row("status_code", resp.status_code)
    _print_row("final_url", str(resp.url))
    _print_row("content_type", resp.headers.get("content-type", ""))
    _print_row("total_chars", len(html))

    print("\n--- known signal substrings ---")
    for needle in _HAS_SIGNALS:
        _print_row(f"has {needle}", needle in html)

    print("\n--- captured URLs / slugs / tokens ---")
    gh_full = re.findall(r"boards[-.a-z]*\.greenhouse\.io/[^\s\"'<>]+", html)
    _print_row("greenhouse_urls", gh_full[:8])

    lever_urls = re.findall(r"(?:jobs|api)\.lever\.co/[^\s\"'<>]+", html)
    _print_row("lever_urls", lever_urls[:8])

    workday_urls = re.findall(r"[\w-]+\.wd\d+\.myworkdayjobs\.com[^\s\"'<>]*", html)
    _print_row("workday_urls", workday_urls[:8])

    gh_embed = re.findall(
        r"boards\.greenhouse\.io/embed/job_board/js[^\"'\s<>]*\?[^\"'\s<>]*\bfor=([\w-]+)",
        html,
    )
    _print_row("greenhouse_embed_slugs", gh_embed[:5])

    tokens = re.findall(r"board[_-]?[Tt]oken[\"'\s:=]+([\w-]+)", html)
    _print_row("board_tokens", tokens[:5])

    json_scripts = re.findall(
        r'<script[^>]+type=["\']application/json["\'][^>]*id=["\']([^"\']+)["\']',
        html,
    )
    _print_row("json_script_ids", json_scripts[:10])

    print("\n--- current registry match ---")
    url_rule = match_url(url)
    _print_row("url_rule_match", url_rule)
    html_rule = match_html(html)
    _print_row("html_rule_match", html_rule)

    print("\n--- hints ---")
    if url_rule or html_rule:
        print("A rule in app/url_patterns.py already matches this URL/HTML.")
        print("If the scraper still returns empty, the derived endpoint itself")
        print("may need inspection — fetch it directly to see what it serves.")
    else:
        print("No rule matched. To add one, edit backend/app/url_patterns.py:")
        print("  - Use scope='url' if the match should be on the input URL.")
        print("  - Use scope='html' if the match should be on fetched HTML content.")
        print("  - Regex uses named groups; template is a str.format string.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python -m app.scripts.probe_url <url>", file=sys.stderr)
        sys.exit(64)
    sys.exit(probe(sys.argv[1]))
