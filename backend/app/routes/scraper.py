"""Scraper routes — thin layer over `apify_scraper.run_apify_scrape`.

The heavy lifting (Apify call → Claude extraction → Mongo persist) lives
in `apify_scraper.py`. This module only exposes the HTTP surface:

  POST /api/scraper/run/{target_id}    — fire a single-target scrape
  POST /api/scraper/run-all            — fire scrapes for every active target
  GET  /api/scraper/apify-status       — is the Apify token configured?

All three accept `ApifyRunRequest(max_items=50)` as the body so the
frontend can cap how many pages Apify crawls.
"""
from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from app.routes.apify_scraper import resolve_apify_token, run_apify_scrape

router = APIRouter(prefix="/api/scraper", tags=["scraper"])


class ApifyRunRequest(BaseModel):
    max_items: int = 50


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
    background_tasks: BackgroundTasks,
    body: ApifyRunRequest = ApifyRunRequest(),
):
    db = request.app.state.db
    try:
        oid = ObjectId(target_id)
    except Exception:
        raise HTTPException(400, detail="Invalid target ID.")
    target = await db.scrape_targets.find_one({"_id": oid})
    if not target:
        raise HTTPException(404, detail="Target not found.")
    if target.get("status") == "running":
        raise HTTPException(409, detail="Scrape already in progress for this target.")

    token, _ = await resolve_apify_token(db)
    if not token:
        raise HTTPException(
            400,
            detail=(
                "Apify token not configured. Set APIFY_TOKEN in .env "
                "or store it in the secrets vault under name APIFY_TOKEN."
            ),
        )

    await db.scrape_targets.update_one(
        {"_id": oid}, {"$set": {"status": "running", "last_error": None}}
    )
    background_tasks.add_task(run_apify_scrape, db, target_id, body.max_items, "manual")
    return {"message": "Scrape started", "target_id": target_id, "max_items": body.max_items}


@router.post("/run-all")
async def trigger_all_scrapes(
    request: Request,
    background_tasks: BackgroundTasks,
    body: ApifyRunRequest = ApifyRunRequest(),
):
    db = request.app.state.db

    token, _ = await resolve_apify_token(db)
    if not token:
        raise HTTPException(
            400,
            detail=(
                "Apify token not configured. Set APIFY_TOKEN in .env "
                "or store it in the secrets vault under name APIFY_TOKEN."
            ),
        )

    count = 0
    async for target in db.scrape_targets.find(
        {"active": True, "status": {"$ne": "running"}}
    ):
        tid = str(target["_id"])
        await db.scrape_targets.update_one(
            {"_id": target["_id"]}, {"$set": {"status": "running", "last_error": None}}
        )
        background_tasks.add_task(run_apify_scrape, db, tid, body.max_items, "manual")
        count += 1
    return {
        "message": f"Started scraping {count} active targets.",
        "count": count,
        "max_items": body.max_items,
    }
