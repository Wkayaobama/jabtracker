"""Admin utilities — safe to call from the UI before deployment.

POST /api/admin/revoke-keys
  Clears session-stored API keys / tokens from the database and returns
  a summary of what was removed. Git remote credentials are host-level
  and intentionally not reachable from inside this container.

The Apify token is resolved server-side (env / encrypted vault) and is
intentionally NOT touched here so scraping stays functional.
"""
from datetime import datetime

from fastapi import APIRouter, Request

router = APIRouter(prefix="/api/admin", tags=["admin"])

_KEY_COLLECTIONS = [
    "deployment_keys",
    "temp_tokens",
    "session_tokens",
    "oauth_sessions",
]


@router.post("/revoke-keys")
async def revoke_keys(request: Request):
    """Clear session-stored API keys / tokens from the database."""
    db = request.app.state.db
    revoked: list[str] = []
    skipped: list[str] = []

    for collection_name in _KEY_COLLECTIONS:
        result = await db[collection_name].delete_many({})
        if result.deleted_count > 0:
            revoked.append(
                f"{collection_name} ({result.deleted_count} doc"
                f"{'s' if result.deleted_count != 1 else ''})"
            )
        else:
            skipped.append(collection_name)

    gh_result = await db.app_settings.delete_many(
        {"key": {"$regex": "github", "$options": "i"}}
    )
    if gh_result.deleted_count > 0:
        revoked.append(f"app_settings/github ({gh_result.deleted_count} entries)")

    return {
        "ok": True,
        "revoked": revoked,
        "skipped": skipped,
        "message": (
            f"Revoked {len(revoked)} key set(s)."
            if revoked
            else "No session keys found — nothing to revoke."
        ),
        "note": (
            "Git remote credentials are managed at the host level. "
            "The Apify token was intentionally preserved."
        ),
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }
