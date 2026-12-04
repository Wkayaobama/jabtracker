"""What a scrape of a target is allowed to load.

Supported target types
----------------------

``single_page``
    One URL that shows all its postings (after JavaScript has run and the
    page has been scrolled). Only that URL is loaded.

``paginated``
    A listing split over several URLs, each linking to the next ("Next",
    ``rel="next"``, "›" …, or a CSS selector you supply). Listing pages are
    followed up to ``max_pages``.

Either type can also visit the pages of individual postings when given a
``detail_url_pattern`` — a URL glob such as
``https://jobs.example.com/jobs/*`` (``*`` matches within one path segment,
``**`` across segments). Up to ``max_detail_pages`` of them are loaded.

Not supported: boards that need a login, a CAPTCHA, or a "load more" button
to be clicked; listings rendered only inside a cross-origin iframe.

Limits
------

Every number here is a ceiling, and hitting one is reported on the session
as a *partial* result — never silently. Per-target values are clamped by the
operator-wide settings (``MAX_PAGES_PER_SCRAPE``) so a mistyped target cannot
run up a bill.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.config import settings

TARGET_TYPES = {
    "single_page": "Single page — every posting is on this URL",
    "paginated": "Paginated listing — follow the “next page” link",
}
DEFAULT_TARGET_TYPE = "single_page"

DEFAULT_MAX_PAGES = 10          # listing pages, for paginated targets
DEFAULT_MAX_DETAIL_PAGES = 25
MAX_PAGES_LIMIT = 200           # what a target may ask for; settings cap the result
MAX_DETAIL_PAGES_LIMIT = 500


class InvalidTarget(ValueError):
    """The target's crawl settings are not usable."""


def validate_start_url(url: str) -> str:
    """A target must be an absolute http(s) URL."""
    candidate = (url or "").strip()
    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise InvalidTarget(f"Not a valid URL: {candidate!r}") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidTarget("The URL must start with http:// or https:// and name a host.")
    return candidate


def validate_detail_pattern(pattern: str) -> str:
    candidate = (pattern or "").strip()
    if not candidate:
        return ""
    if not candidate.lower().startswith(("http://", "https://")):
        raise InvalidTarget(
            "The posting URL pattern must be a full URL glob, e.g. "
            "https://jobs.example.com/jobs/*"
        )
    if len(candidate) > 500:
        raise InvalidTarget("The posting URL pattern is too long (max 500 characters).")
    return candidate


@dataclass(frozen=True)
class CrawlPlan:
    start_url: str
    target_type: str
    max_listing_pages: int
    detail_url_pattern: str
    max_detail_pages: int
    next_page_selector: str
    # Ceiling on every page the Actor may load, listing and detail together.
    page_budget: int
    # True if the operator-wide cap, not the target's own numbers, set it.
    capped_by_settings: bool

    @property
    def follows_pagination(self) -> bool:
        return self.target_type == "paginated"

    @property
    def follows_details(self) -> bool:
        return bool(self.detail_url_pattern) and self.max_detail_pages > 0


def plan_for(target: dict[str, Any]) -> CrawlPlan:
    """Read a stored target into a bounded plan. Unknown or missing fields
    fall back to the safest behaviour (one page, no link following)."""
    target_type = target.get("target_type") or DEFAULT_TARGET_TYPE
    if target_type not in TARGET_TYPES:
        raise InvalidTarget(
            f"Unknown target type {target_type!r}. Supported: {', '.join(TARGET_TYPES)}."
        )
    start_url = validate_start_url(target.get("url", ""))
    pattern = validate_detail_pattern(target.get("detail_url_pattern") or "")

    hard_cap = settings.max_pages_per_scrape
    listing = 1
    if target_type == "paginated":
        listing = _clamp(target.get("max_pages"), DEFAULT_MAX_PAGES, 1, MAX_PAGES_LIMIT)
    details = 0
    if pattern:
        details = _clamp(
            target.get("max_detail_pages"), DEFAULT_MAX_DETAIL_PAGES, 0, MAX_DETAIL_PAGES_LIMIT
        )

    wanted = listing + details
    capped = wanted > hard_cap
    if capped:
        # Listing pages first: they are what finds postings at all.
        listing = min(listing, hard_cap)
        details = max(0, hard_cap - listing)

    return CrawlPlan(
        start_url=start_url,
        target_type=target_type,
        max_listing_pages=listing,
        detail_url_pattern=pattern if details else "",
        max_detail_pages=details,
        next_page_selector=(target.get("next_page_selector") or "").strip(),
        page_budget=listing + details,
        capped_by_settings=capped,
    )


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))
