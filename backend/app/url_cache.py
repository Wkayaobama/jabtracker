"""Tiny Mongo-backed cache for discovered URL rewrites.

Used by the resilient httpx scrape path: when `url_discover` reverse-
engineers a careers page into a specific jobs endpoint, we persist
that mapping so next time the same source URL is scraped we skip the
Claude discovery call.

Keyed by the full source URL, not just hostname, because one hostname
can serve multiple distinct careers pages (e.g. `/uk/careers` vs
`/us/careers`) which may back onto different boards.

Every helper no-ops when `db is None`, so callers that don't have a
DB handle (the CLI) can still invoke them unconditionally.
"""
from __future__ import annotations

import logging
from typing import Optional


log = logging.getLogger(__name__)

_COLLECTION = "url_rewrite_cache"


async def lookup_rewrite(db, source_url: str) -> Optional[str]:
    """Return the cached target URL for `source_url`, or None."""
    if db is None:
        return None
    doc = await db[_COLLECTION].find_one({"source_url": source_url})
    return (doc or {}).get("target_url")


async def store_rewrite(db, source_url: str, target_url: str) -> None:
    """Upsert a source_url -> target_url mapping."""
    if db is None:
        return
    if source_url == target_url:
        return
    await db[_COLLECTION].update_one(
        {"source_url": source_url},
        {"$set": {"source_url": source_url, "target_url": target_url}},
        upsert=True,
    )
    log.info("url_cache: stored rewrite %s -> %s", source_url, target_url)


async def forget_rewrite(db, source_url: str) -> None:
    """Delete a cached mapping. Used when a cached rewrite stops working."""
    if db is None:
        return
    await db[_COLLECTION].delete_one({"source_url": source_url})
