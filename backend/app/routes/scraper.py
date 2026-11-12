"""Scraper routes — the HTTP way to start a scrape.

They do nothing but ask `ScrapeService` (app/scraping/service.py) to start
one, which is exactly what the scheduler does for due targets: manual and
scheduled runs share a single execution path.

  POST /api/scraper/run/{target_id}    — scrape one target now
  POST /api/scraper/run-all            — scrape every active target now
  GET  /api/scraper/apify-status       — is the Apify token configured?

What a scrape may load is decided by the target's own crawl settings and the
operator's limits (app/scraping/crawl_plan.py), not by the request.
"""
from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request

from app.config import settings
from app.scraping.pipeline import (
    ANTHROPIC_KEY_MISSING,
    APIFY_TOKEN_MISSING,
    resolve_apify_token,
)
from app.scraping.service import (
    AlreadyRunning,
    BudgetExhausted,
    ShuttingDown,
    TargetNotFound,
)

router = APIRouter(prefix="/api/scraper", tags=["scraper"])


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
async def trigger_scrape(target_id: str, request: Request):
    if not ObjectId.is_valid(target_id):
        raise HTTPException(400, detail="Invalid target ID.")
    await _require_credentials(request.app.state.db)

    try:
        await request.app.state.scrapes.trigger(target_id, triggered_by="manual")
    except TargetNotFound:
        raise HTTPException(404, detail="Target not found.")
    except AlreadyRunning:
        raise HTTPException(409, detail="Scrape already in progress for this target.")
    except BudgetExhausted as exc:
        raise HTTPException(429, detail=str(exc))
    except ShuttingDown:
        raise HTTPException(503, detail="The backend is shutting down; try again shortly.")
    return {"message": "Scrape started", "target_id": target_id}


@router.post("/run-all")
async def trigger_all_scrapes(request: Request):
    await _require_credentials(request.app.state.db)
    try:
        result = await request.app.state.scrapes.trigger_all()
    except BudgetExhausted as exc:
        raise HTTPException(429, detail=str(exc))
    except ShuttingDown:
        raise HTTPException(503, detail="The backend is shutting down; try again shortly.")
    count = len(result["started"])
    return {
        "message": f"Started scraping {count} active targets.",
        "count": count,
        "skipped": result["skipped"],
    }
