"""Job records over time: one record per posting, kept current.

Each scrape hands this module the postings it read. For every one of them:

* **Identity** (``identity.py``) decides which stored record it is. A unique
  index on ``(target_id, identity_key)`` and an atomic upsert make it
  impossible to store the same posting twice, however scrapes are timed.
* **First and last seen.** ``first_seen_at`` is set once; ``last_seen_at``,
  ``seen_count`` and ``last_seen_run`` on every sighting.
* **Changes.** When a later reading differs in title, company, location,
  salary or link, the record is updated and the change is appended to
  ``changes`` (``{at, field, old, new}``, the most recent 50 kept) with
  ``last_changed_at``. Description, category, tags and posting date are kept
  current without being logged: they are the model's wording and vary from
  run to run. A reading that lacks a field never blanks a stored one, and a
  listing's short reading never replaces what the posting's own page said.

Missing postings
----------------

A posting is **inactive** when it has not been seen in
``INACTIVE_AFTER_MISSED_RUNS`` (default 2) *complete* scrapes of its target in
a row. Only a scrape that ended ``completed`` — every page the target covers
loaded and read — counts as evidence that a posting is gone. A partial or
failed scrape never counts, whatever it did or did not see, and neither does
a single-page target whose page visibly continues on a next page.

Inactive records are kept, marked ``active: false`` with ``inactive_since``.
A posting that shows up again becomes active again; both transitions are in
its ``changes``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.scraping import identity
from app.scraping.extraction import ExtractedJob, same_title

log = logging.getLogger(__name__)

# Logged in ``changes`` when they differ; the rest is kept current silently.
TRACKED_FIELDS = ("title", "company", "location", "salary_range", "url")
UNTRACKED_FIELDS = ("description", "category", "tags", "posted_at")
MAX_CHANGES_KEPT = 50

UNIQUE_INDEX = "target_identity_unique"


# ---------------------------------------------------------------------------
# Collection setup, including records from before identities existed
# ---------------------------------------------------------------------------

async def prepare_collection(db) -> int:
    """Give every stored job an identity, then enforce uniqueness.

    Records written before this module existed have no identity. They get the
    title/company/location fallback — their stored links were written by the
    model rather than read from a page, so they are not trusted as identity —
    and are upgraded in place the first time the posting is seen with a real
    link. Idempotent; returns how many records were given an identity.
    """
    upgraded = 0
    legacy = db.job_postings.find({"identity_key": {"$not": {"$type": "string"}}})
    async for doc in legacy:
        text = identity.text_key(doc.get("title") or "", doc.get("company") or "", doc.get("location") or "")
        key = f"text:{text}"
        clash = await db.job_postings.find_one(
            {"target_id": doc.get("target_id"), "identity_key": key, "_id": {"$ne": doc["_id"]}},
            {"_id": 1},
        )
        if clash:
            # Two old records that only differ in letter case or spacing. Both
            # are kept; this one can no longer be matched by wording, only
            # adopted through ``text_key``.
            key = f"{key}#{doc['_id']}"
        first_seen = doc.get("first_seen_at") or doc.get("scraped_at")
        url = doc.get("url") if identity.canonical_url(doc.get("url") or "") else ""
        await db.job_postings.update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    "identity_key": key,
                    "identity_kind": "text",
                    "text_key": text,
                    "url": url,  # anything that is not an http(s) link is dropped
                    "first_seen_at": first_seen,
                    "last_seen_at": doc.get("last_seen_at") or first_seen,
                    "seen_count": doc.get("seen_count") or 1,
                    "active": doc.get("active", True),
                    "missed_runs": doc.get("missed_runs") or 0,
                    "source_url": doc.get("source_url") or doc.get("target_url") or "",
                    "source_kind": doc.get("source_kind") or "listing",
                }
            },
        )
        upgraded += 1
    if upgraded:
        log.info("Gave %d existing job record(s) an identity", upgraded)

    await db.job_postings.create_index(
        [("target_id", ASCENDING), ("identity_key", ASCENDING)],
        name=UNIQUE_INDEX,
        unique=True,
        partialFilterExpression={"identity_key": {"$type": "string"}},
    )
    await db.job_postings.create_index([("target_id", ASCENDING), ("text_key", ASCENDING)])
    await db.job_postings.create_index([("target_id", ASCENDING), ("active", ASCENDING)])
    return upgraded


# ---------------------------------------------------------------------------
# Recording what a scrape saw
# ---------------------------------------------------------------------------

@dataclass
class StoreReport:
    seen: int = 0          # stored records this scrape's postings correspond to
    new: int = 0
    updated: int = 0       # records with at least one logged change
    reactivated: int = 0
    adopted: int = 0       # fallback-identified records upgraded to a link identity
    unlinked_matches: int = 0  # link-less readings matched to linked records
    changes: list[dict[str, Any]] = field(default_factory=list)


def _identity_of(job: ExtractedJob) -> identity.Identity:
    return identity.identity_of(
        url=job.url, title=job.title, company=job.company, location=job.location
    )


def _comparable(name: str, value: Any) -> Any:
    if name == "url":
        return identity.canonical_url(value or "")
    if isinstance(value, str):
        return identity.text_key(value)
    return value


def _same_meaning(name: str, old: str, new: str) -> bool:
    """Is ``new`` just a shorter or longer wording of ``old``?"""
    if name == "title":
        return same_title(old, new)
    a, b = identity.text_key(old), identity.text_key(new)
    return bool(a and b) and (a in b or b in a)


def plan_update(stored: dict, job: ExtractedJob, now: datetime) -> tuple[dict, list[dict]]:
    """What to write to ``stored`` given a new reading of the same posting:
    (fields to set, changes to log)."""
    new = job.model_dump()
    stored_from_own_page = stored.get("source_kind") == "detail"
    from_own_page = job.source_kind == "detail"
    shorter_reading = stored_from_own_page and not from_own_page

    updates: dict[str, Any] = {}
    changes: list[dict] = []

    for name in TRACKED_FIELDS:
        value, old = new[name], stored.get(name) or ""
        if not value or value == old:
            continue  # a reading without the field never blanks it
        if _comparable(name, value) == _comparable(name, old):
            if name == "url":
                updates[name] = value  # same page, current address
            continue
        if shorter_reading and old and name != "url" and _same_meaning(name, old, value):
            continue  # the posting's own page said it more fully
        updates[name] = value
        if old:  # filling in a field that was empty is not a change to it
            changes.append({"at": now, "field": name, "old": old, "new": value})

    for name in UNTRACKED_FIELDS:
        value, old = new[name], stored.get(name)
        if not value or value == old:
            continue
        if name == "category" and value == "Other" and old:
            continue  # "don't know" does not replace a known category
        if shorter_reading and old:
            continue
        updates[name] = value

    if not shorter_reading:
        for name in ("source_url", "source_kind"):
            if new[name] and new[name] != stored.get(name):
                updates[name] = new[name]

    if any(name in updates for name in ("title", "company", "location")):
        updates["text_key"] = identity.text_key(
            updates.get("title", stored.get("title") or ""),
            updates.get("company", stored.get("company") or ""),
            updates.get("location", stored.get("location") or ""),
        )
    return updates, changes


async def record_observations(
    db, target: dict, target_id: str, jobs: list[ExtractedJob], *, run_id: str, now: datetime
) -> StoreReport:
    """Store what a scrape saw: insert new postings, refresh known ones."""
    report = StoreReport()
    seen_ids: set = set()
    for job in jobs:
        await _record_one(db, target, target_id, job, run_id, now, report, seen_ids)
    report.seen = len(seen_ids)
    return report


async def _record_one(db, target, target_id, job, run_id, now, report, seen_ids) -> None:
    ident = _identity_of(job)
    text = identity.text_key(job.title, job.company, job.location)
    where = {"target_id": target_id, "identity_key": ident.key}
    sighting = {
        "$set": {
            "last_seen_at": now,
            "last_seen_run": run_id,
            "missed_runs": 0,
            "active": True,
            "target_name": target.get("name", ""),
            "target_url": target["url"],
        },
        "$unset": {"inactive_since": ""},
        "$inc": {"seen_count": 1},
    }

    before = await db.job_postings.find_one_and_update(
        where, sighting, return_document=ReturnDocument.BEFORE
    )

    if before is None and ident.is_link:
        # First time this link is seen. If the posting is already stored
        # under the title/company/location fallback, that record is this
        # posting: give it the link identity instead of storing it twice.
        if await _adopt(db, target_id, text, ident):
            report.adopted += 1
            before = await db.job_postings.find_one_and_update(
                where, sighting, return_document=ReturnDocument.BEFORE
            )

    if before is None and not ident.is_link:
        # A reading without a link. If linked records with exactly this
        # title, company and location exist, it is one of them seen without
        # its link — not another posting.
        linked = await db.job_postings.find(
            {"target_id": target_id, "text_key": text, "identity_kind": {"$in": list(identity.LINK_KINDS)}},
            {"_id": 1, "active": 1},
        ).to_list(None)
        if linked:
            ids = [doc["_id"] for doc in linked]
            for doc in linked:
                if doc.get("active") is False:
                    await _reactivate(db, doc["_id"], now, report)
            await db.job_postings.update_many({"_id": {"$in": ids}}, sighting)
            seen_ids.update(ids)
            report.unlinked_matches += 1
            return

    if before is None:
        document = {
            **job.model_dump(),
            "identity_kind": ident.kind,
            "text_key": text,
            "first_seen_at": now,
            "scraped_at": now,  # first seen; what lists and charts sort by
            "fetcher": "apify",
            "changes": [],
        }
        # One atomic statement: insert the posting, or — if another writer
        # got there first — count this as a sighting of theirs. The unique
        # index is what makes a second copy impossible.
        try:
            result = await db.job_postings.update_one(
                where, {**sighting, "$setOnInsert": document}, upsert=True
            )
        except DuplicateKeyError:
            result = await db.job_postings.update_one(where, sighting)
        if result.upserted_id is not None:
            seen_ids.add(result.upserted_id)
            report.new += 1
            return
        before = await db.job_postings.find_one(where)
        if before is None:
            return  # deleted in the meantime; nothing to refresh

    seen_ids.add(before["_id"])
    if before.get("active") is False:
        await _reactivate(db, before["_id"], now, report, already_active=True)

    updates, changes = plan_update(before, job, now)
    if not updates:
        return
    write: dict[str, Any] = {"$set": updates}
    if changes:
        write["$set"]["last_changed_at"] = now
        write["$push"] = {"changes": {"$each": changes, "$slice": -MAX_CHANGES_KEPT}}
        report.updated += 1
        report.changes.extend(
            {"title": updates.get("title") or before.get("title", ""), **change} for change in changes
        )
    await db.job_postings.update_one({"_id": before["_id"]}, write)


async def _adopt(db, target_id: str, text: str, ident: identity.Identity) -> bool:
    candidates = await db.job_postings.find(
        {"target_id": target_id, "identity_kind": "text", "text_key": text},
        {"_id": 1, "identity_key": 1},
    ).to_list(2)
    if len(candidates) != 1:
        return False  # none, or no way to tell which one it is
    candidate = candidates[0]
    try:
        result = await db.job_postings.update_one(
            {"_id": candidate["_id"], "identity_key": candidate["identity_key"]},
            {"$set": {"identity_key": ident.key, "identity_kind": ident.kind}},
        )
    except DuplicateKeyError:
        return False
    return result.modified_count == 1


async def _reactivate(db, job_id, now: datetime, report: StoreReport, *, already_active: bool = False) -> None:
    change = {"at": now, "field": "active", "old": False, "new": True}
    write: dict[str, Any] = {
        "$push": {"changes": {"$each": [change], "$slice": -MAX_CHANGES_KEPT}},
        "$set": {"last_changed_at": now},
    }
    if not already_active:
        write["$set"].update({"active": True, "missed_runs": 0})
        write["$unset"] = {"inactive_since": ""}
    await db.job_postings.update_one({"_id": job_id}, write)
    report.reactivated += 1


# ---------------------------------------------------------------------------
# What a complete scrape did not see
# ---------------------------------------------------------------------------

@dataclass
class SweepReport:
    missed: int = 0        # active postings this scrape did not see
    deactivated: int = 0   # of those, how many are now inactive


async def sweep_missing(db, target_id: str, *, run_id: str, now: datetime) -> SweepReport:
    """Count a miss for every active posting of the target that this scrape
    did not see, and mark as inactive those missed often enough.

    Call this only after a scrape that covered the whole board: see the
    module docstring for why nothing else is evidence that a posting is gone.
    """
    threshold = max(1, settings.inactive_after_missed_runs)
    unseen = {"target_id": target_id, "active": {"$ne": False}, "last_seen_run": {"$ne": run_id}}

    missed = await db.job_postings.update_many(unseen, {"$inc": {"missed_runs": 1}})
    change = {"at": now, "field": "active", "old": True, "new": False}
    gone = await db.job_postings.update_many(
        {**unseen, "missed_runs": {"$gte": threshold}},
        {
            "$set": {"active": False, "inactive_since": now, "last_changed_at": now},
            "$push": {"changes": {"$each": [change], "$slice": -MAX_CHANGES_KEPT}},
        },
    )
    return SweepReport(missed=missed.modified_count, deactivated=gone.modified_count)


async def counts(db, target_id: str) -> tuple[int, int]:
    """(active, inactive) records of a target."""
    total = await db.job_postings.count_documents({"target_id": target_id})
    inactive = await db.job_postings.count_documents({"target_id": target_id, "active": False})
    return total - inactive, inactive
