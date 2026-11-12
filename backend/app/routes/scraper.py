"""Scraper routes — the HTTP way to start a scrape.

They do nothing but ask `ScrapeService` (app/scraping/service.py) to start
one, which is exactly what the scheduler does for due targets: manual and
scheduled runs share a single execution path.

  POST /api/scraper/run/{target_id}    — scrape one target now
  POST /api/scraper/run-all            — scrape every active target now
  GET  /api/scraper/apify-status       — is the Apify token configured?

The two POST routes accept `ApifyRunRequest(max_items=50)` as the body; it
caps how many pages Apify may load (the Actor's `maxPagesPerCrawl`).
"""
from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.scraping.pipeline import (
    ANTHROPIC_KEY_MISSING,
    APIFY_TOKEN_MISSING,
    resolve_apify_token,
)
from app.scraping.service import AlreadyRunning, ShuttingDown, TargetNotFound

router = APIRouter(prefix="/api/scraper", tags=["scraper"])


class ApifyRunRequest(BaseModel):
    max_items: int = Field(default=50, ge=1, le=1000)


async def _require_credentials(db) -> None:
    """Refuse to start work that is certain to fail for lack of a key."""
    token, _ = await resolve_apify_token(db)
    if not token:
        raise HTTPException(400, detail=APIFY_TOKEN_MISSING)
    if not (settings.anthropic_api_key or "").strip():
        raise HTTPException(400, detail=ANTHROPIC_KEY_MISSING)


@router.get("/apify-status")
async def apify_status(request: Request):
    """Return whether an Apify token is configured and from where."""
    db = request.app.state.db
    token, source = await resolve_apify_token(db)
    return {
        "configured": bool(token),
        "source": source,  # "env" | "vault" | None
    }


@router.post("/run/{target_id}")
async def trigger_scrape(
    target_id: str,
    request: Request,
    body: ApifyRunRequest = ApifyRunRequest(),
):
    if not ObjectId.is_valid(target_id):
        raise HTTPException(400, detail="Invalid target ID.")
    await _require_credentials(request.app.state.db)

    try:
        await request.app.state.scrapes.trigger(
            target_id, triggered_by="manual", max_pages=body.max_items
        )
    except TargetNotFound:
        raise HTTPException(404, detail="Target not found.")
    except AlreadyRunning:
        raise HTTPException(409, detail="Scrape already in progress for this target.")
    except ShuttingDown:
        raise HTTPException(503, detail="The backend is shutting down; try again shortly.")
    return {"message": "Scrape started", "target_id": target_id, "max_items": body.max_items}


@router.post("/run-all")
async def trigger_all_scrapes(
    request: Request,
    body: ApifyRunRequest = ApifyRunRequest(),
):
    await _require_credentials(request.app.state.db)
    try:
        result = await request.app.state.scrapes.trigger_all(max_pages=body.max_items)
    except ShuttingDown:
        raise HTTPException(503, detail="The backend is shutting down; try again shortly.")
    count = len(result["started"])
    return {
        "message": f"Started scraping {count} active targets.",
        "count": count,
        "skipped": result["skipped"],
        "max_items": body.max_items,
    }
