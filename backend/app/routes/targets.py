"""CRUD routes for scrape targets (job board URLs to monitor)."""
from datetime import timedelta
from typing import Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.config import settings
from app.scraping import crawl_plan
from app.timeutil import iso, utcnow
from app.url_normalize import normalize_url

router = APIRouter(prefix="/api/targets", tags=["targets"])

CRON_INTERVALS = {
    30: "Every 30 minutes",
    60: "Every hour",
    360: "Every 6 hours",
    720: "Every 12 hours",
    1440: "Daily",
    2880: "Every 2 days",
    10080: "Weekly",
}


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

# Every scheduled run costs Apify and Anthropic credit, so the interval has a
# floor: a zero or negative value would otherwise start a scrape every tick.
MIN_CRON_INTERVAL_MINUTES = 15
MAX_CRON_INTERVAL_MINUTES = 60 * 24 * 90


TargetType = Literal["single_page", "paginated"]


def _check_url(value: str) -> str:
    # Rewrite known SPA careers URLs (Lever, Greenhouse) to their
    # server-rendered JSON siblings before validation. Pass-through for
    # anything we don't recognise; idempotent on already-normalized URLs.
    try:
        return crawl_plan.validate_start_url(normalize_url(value))
    except crawl_plan.InvalidTarget as exc:
        raise ValueError(str(exc)) from exc


def _check_pattern(value: str) -> str:
    try:
        return crawl_plan.validate_detail_pattern(value)
    except crawl_plan.InvalidTarget as exc:
        raise ValueError(str(exc)) from exc


class ScrapeTargetCreate(BaseModel):
    url: str
    name: str
    description: Optional[str] = ""
    active: bool = True
    goal: Optional[str] = ""
    cron_enabled: bool = False
    cron_interval_minutes: int = Field(
        default=1440, ge=MIN_CRON_INTERVAL_MINUTES, le=MAX_CRON_INTERVAL_MINUTES
    )
    # What a scrape of this target may load — see app/scraping/crawl_plan.py.
    target_type: TargetType = crawl_plan.DEFAULT_TARGET_TYPE
    max_pages: int = Field(default=crawl_plan.DEFAULT_MAX_PAGES, ge=1, le=crawl_plan.MAX_PAGES_LIMIT)
    detail_url_pattern: str = ""
    max_detail_pages: int = Field(
        default=crawl_plan.DEFAULT_MAX_DETAIL_PAGES, ge=0, le=crawl_plan.MAX_DETAIL_PAGES_LIMIT
    )
    next_page_selector: str = Field(default="", max_length=300)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return _check_url(value)

    @field_validator("detail_url_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return _check_pattern(value)


class ScrapeTargetUpdate(BaseModel):
    url: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    active: Optional[bool] = None
    goal: Optional[str] = None
    cron_enabled: Optional[bool] = None
    cron_interval_minutes: Optional[int] = Field(
        default=None, ge=MIN_CRON_INTERVAL_MINUTES, le=MAX_CRON_INTERVAL_MINUTES
    )
    target_type: Optional[TargetType] = None
    max_pages: Optional[int] = Field(default=None, ge=1, le=crawl_plan.MAX_PAGES_LIMIT)
    detail_url_pattern: Optional[str] = None
    max_detail_pages: Optional[int] = Field(
        default=None, ge=0, le=crawl_plan.MAX_DETAIL_PAGES_LIMIT
    )
    next_page_selector: Optional[str] = Field(default=None, max_length=300)

    @field_validator("url")
    @classmethod
    def _url(cls, value: Optional[str]) -> Optional[str]:
        return value if value is None else _check_url(value)

    @field_validator("detail_url_pattern")
    @classmethod
    def _pattern(cls, value: Optional[str]) -> Optional[str]:
        return value if value is None else _check_pattern(value)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _serialize(doc: dict) -> dict:
    doc["id"] = str(doc.pop("_id"))
    for field in ("created_at", "last_scraped_at", "cron_next_run"):
        if doc.get(field):
            doc[field] = doc[field].isoformat()
    # The claim is internal bookkeeping; expose only what the UI can use.
    run = doc.pop("run", None) or {}
    doc["running_since"] = iso(run.get("claimed_at"))
    doc["running_trigger"] = run.get("triggered_by")
    # Targets created before crawl settings existed behave as a single page.
    doc.setdefault("target_type", crawl_plan.DEFAULT_TARGET_TYPE)
    doc.setdefault("max_pages", crawl_plan.DEFAULT_MAX_PAGES)
    doc.setdefault("detail_url_pattern", "")
    doc.setdefault("max_detail_pages", crawl_plan.DEFAULT_MAX_DETAIL_PAGES)
    doc.setdefault("next_page_selector", "")
    doc.setdefault("last_notices", [])
    doc.setdefault("inactive_job_count", 0)
    return doc


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("")
async def list_targets(request: Request):
    db = request.app.state.db
    targets = []
    async for doc in db.scrape_targets.find().sort("created_at", -1):
        targets.append(_serialize(doc))
    return targets


@router.get("/cron-intervals")
async def get_cron_intervals():
    return [{"minutes": k, "label": v} for k, v in CRON_INTERVALS.items()]


@router.get("/types")
async def get_target_types():
    """The supported target types and the limits that apply to every scrape."""
    return {
        "types": [{"value": k, "label": v} for k, v in crawl_plan.TARGET_TYPES.items()],
        "defaults": {
            "target_type": crawl_plan.DEFAULT_TARGET_TYPE,
            "max_pages": crawl_plan.DEFAULT_MAX_PAGES,
            "max_detail_pages": crawl_plan.DEFAULT_MAX_DETAIL_PAGES,
        },
        "limits": {
            "max_pages_per_scrape": settings.max_pages_per_scrape,
            "max_extraction_calls_per_scrape": settings.max_extraction_calls_per_scrape,
            "daily_page_budget": settings.daily_page_budget,
            "daily_extraction_call_budget": settings.daily_extraction_call_budget,
        },
    }


@router.post("", status_code=201)
async def create_target(body: ScrapeTargetCreate, request: Request):
    db = request.app.state.db
    existing = await db.scrape_targets.find_one({"url": body.url})
    if existing:
        raise HTTPException(409, detail="A target with this URL already exists.")

    now = utcnow()
    cron_next_run = (
        now + timedelta(minutes=body.cron_interval_minutes)
        if body.cron_enabled
        else None
    )

    doc = {
        **body.model_dump(),
        "created_at": now,
        "last_scraped_at": None,
        "scrape_count": 0,
        "job_count": 0,
        "status": "idle",
        "last_error": None,
        "cron_next_run": cron_next_run,
    }
    result = await db.scrape_targets.insert_one(doc)
    doc["id"] = str(result.inserted_id)
    doc.pop("_id", None)
    doc["created_at"] = doc["created_at"].isoformat()
    if doc.get("cron_next_run"):
        doc["cron_next_run"] = doc["cron_next_run"].isoformat()
    return doc


@router.put("/{target_id}")
async def update_target(target_id: str, body: ScrapeTargetUpdate, request: Request):
    db = request.app.state.db
    # Use exclude_unset so False / 0 / "" are included when explicitly sent
    update_data = body.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(400, detail="No fields to update.")
    try:
        oid = ObjectId(target_id)
    except Exception:
        raise HTTPException(400, detail="Invalid target ID.")

    # Recalculate next cron run if schedule changed
    current = await db.scrape_targets.find_one({"_id": oid})
    if not current:
        raise HTTPException(404, detail="Target not found.")

    cron_enabled = update_data.get("cron_enabled", current.get("cron_enabled", False))
    interval = update_data.get(
        "cron_interval_minutes", current.get("cron_interval_minutes", 1440)
    )
    if "cron_enabled" in update_data or "cron_interval_minutes" in update_data:
        update_data["cron_next_run"] = (
            utcnow() + timedelta(minutes=interval) if cron_enabled else None
        )

    result = await db.scrape_targets.find_one_and_update(
        {"_id": oid},
        {"$set": update_data},
        return_document=True,
    )
    return _serialize(result)


@router.delete("/{target_id}", status_code=204)
async def delete_target(target_id: str, request: Request):
    db = request.app.state.db
    try:
        oid = ObjectId(target_id)
    except Exception:
        raise HTTPException(400, detail="Invalid target ID.")
    result = await db.scrape_targets.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(404, detail="Target not found.")
    await db.job_postings.delete_many({"target_id": target_id})
