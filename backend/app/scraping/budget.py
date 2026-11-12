"""Spending limits over a rolling 24 hours.

Every scrape records what it used on its session (pages Apify loaded, Claude
requests made). Before a scrape may start, the last 24 hours of sessions are
added up and compared with two budgets:

    DAILY_PAGE_BUDGET              pages loaded through Apify
    DAILY_EXTRACTION_CALL_BUDGET   requests to Claude

``0`` switches a budget off. The check happens twice: when a scrape is
triggered, and again at the moment it actually starts (several can be queued
behind the concurrency limit). A scrape that is already running is not cut
off, so usage can pass a budget by at most the per-scrape limits of the
scrapes running at that moment.

Failed scrapes count too: what they loaded was paid for.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.config import settings
from app.timeutil import utcnow

WINDOW = timedelta(hours=24)


async def usage_last_24h(db, now: datetime | None = None) -> dict:
    """Totals for every scrape that started in the window, and whether a
    budget is used up (``exhausted`` / ``message``)."""
    now = now or utcnow()
    totals = await db.agent_sessions.aggregate(
        [
            {"$match": {"started_at": {"$gte": now - WINDOW}}},
            {
                "$group": {
                    "_id": None,
                    "scrapes": {"$sum": 1},
                    "pages": {
                        "$sum": {
                            "$add": [
                                {"$ifNull": ["$pages_loaded", 0]},
                                {"$ifNull": ["$pages_failed", 0]},
                            ]
                        }
                    },
                    "extraction_calls": {"$sum": {"$ifNull": ["$extraction_calls", 0]}},
                    "input_tokens": {"$sum": {"$ifNull": ["$input_tokens", 0]}},
                    "output_tokens": {"$sum": {"$ifNull": ["$output_tokens", 0]}},
                    "apify_usd": {"$sum": {"$ifNull": ["$apify_usage_usd", 0]}},
                }
            },
        ]
    ).to_list(1)
    used = totals[0] if totals else {}
    pages, calls = used.get("pages", 0), used.get("extraction_calls", 0)
    page_budget = max(0, settings.daily_page_budget)
    call_budget = max(0, settings.daily_extraction_call_budget)

    message = None
    if page_budget and pages >= page_budget:
        message = (
            f"The 24-hour page budget is used up ({pages} of {page_budget} pages, "
            "DAILY_PAGE_BUDGET). New scrapes can start once older ones leave "
            "the 24-hour window, or after raising the budget."
        )
    elif call_budget and calls >= call_budget:
        message = (
            f"The 24-hour Claude request budget is used up ({calls} of {call_budget} "
            "requests, DAILY_EXTRACTION_CALL_BUDGET). New scrapes can start once "
            "older ones leave the 24-hour window, or after raising the budget."
        )
    return {
        "scrapes": used.get("scrapes", 0),
        "pages": pages,
        "page_budget": page_budget,
        "extraction_calls": calls,
        "extraction_call_budget": call_budget,
        "input_tokens": used.get("input_tokens", 0),
        "output_tokens": used.get("output_tokens", 0),
        "apify_usd": round(used.get("apify_usd", 0) or 0, 4),
        "exhausted": message is not None,
        "message": message,
    }
