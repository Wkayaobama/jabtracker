"""Routes for browsing and managing scraped job postings.

A posting is one record for as long as it is tracked (app/scraping/store.py):
``first_seen_at`` / ``last_seen_at`` say when it was on the board, ``active``
whether it still is, and ``changes`` what changed in between.
"""
import re
from typing import Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query, Request

from app.timeutil import iso

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

CATEGORIES = [
    "Engineering",
    "Marketing",
    "Sales",
    "HR",
    "Finance",
    "Design",
    "Operations",
    "Product",
    "Legal",
    "Other",
]


_INTERNAL_FIELDS = ("identity_key", "identity_kind", "text_key", "last_seen_run")


def _serialize(doc: dict) -> dict:
    doc["id"] = str(doc.pop("_id"))
    for name in _INTERNAL_FIELDS:
        doc.pop(name, None)
    for name in ("scraped_at", "first_seen_at", "last_seen_at", "last_changed_at", "inactive_since"):
        if doc.get(name):
            doc[name] = iso(doc[name])
    # Records are active unless a complete scrape found them gone.
    doc["active"] = doc.get("active") is not False
    doc["first_seen_at"] = doc.get("first_seen_at") or doc.get("scraped_at")
    doc["last_seen_at"] = doc.get("last_seen_at") or doc.get("first_seen_at")
    doc["changes"] = [
        {**change, "at": iso(change.get("at"))} for change in (doc.get("changes") or [])
    ]
    return doc


def _status_filter(status: str) -> dict:
    if status == "active":
        return {"active": {"$ne": False}}
    if status == "inactive":
        return {"active": False}
    return {}


@router.get("")
async def list_jobs(
    request: Request,
    category: Optional[str] = Query(None),
    target_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None, max_length=200),
    status: Literal["active", "inactive", "all"] = Query("all"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    db = request.app.state.db
    query: dict = _status_filter(status)
    if category and category != "All":
        query["category"] = category
    if target_id:
        query["target_id"] = target_id
    if search:
        # The search box takes text, not a pattern: "c++" or "(m/f/d)" must
        # find what they say, and nobody should be able to hand the database
        # an expensive expression.
        literal = re.escape(search)
        query["$or"] = [
            {"title": {"$regex": literal, "$options": "i"}},
            {"company": {"$regex": literal, "$options": "i"}},
            {"location": {"$regex": literal, "$options": "i"}},
        ]

    total = await db.job_postings.count_documents(query)
    jobs = []
    async for doc in (
        db.job_postings.find(query).sort([("scraped_at", -1), ("_id", -1)]).skip(skip).limit(limit)
    ):
        jobs.append(_serialize(doc))

    return {"jobs": jobs, "total": total, "skip": skip, "limit": limit}


@router.get("/stats")
async def get_stats(request: Request):
    db = request.app.state.db
    total_jobs = await db.job_postings.count_documents({})
    inactive_jobs = await db.job_postings.count_documents({"active": False})
    total_targets = await db.scrape_targets.count_documents({})
    active_targets = await db.scrape_targets.count_documents({"active": True})

    # Category breakdown
    pipeline = [
        {"$group": {"_id": "$category", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    categories = []
    async for doc in db.job_postings.aggregate(pipeline):
        if doc["_id"]:
            categories.append({"category": doc["_id"], "count": doc["count"]})

    return {
        "total_jobs": total_jobs,
        "active_jobs": total_jobs - inactive_jobs,
        "inactive_jobs": inactive_jobs,
        "total_targets": total_targets,
        "active_targets": active_targets,
        "categories": categories,
        "available_categories": CATEGORIES,
    }


@router.delete("/{job_id}", status_code=204)
async def delete_job(job_id: str, request: Request):
    db = request.app.state.db
    try:
        oid = ObjectId(job_id)
    except Exception:
        raise HTTPException(400, detail="Invalid job ID.")
    await db.job_postings.delete_one({"_id": oid})
