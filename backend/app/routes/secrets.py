"""Secrets vault — write-only encrypted key-value store.

Values are encrypted by `app.vault` and resolved server-side when the
backend needs them. A client can store, replace, list (names only) and
delete secrets, but no route ever returns a stored value.

Routes
------
POST   /api/secrets            Store or replace a secret
GET    /api/secrets            List stored secrets (names and timestamps)
DELETE /api/secrets/{name}     Remove a secret
"""
import re
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app import vault

router = APIRouter(prefix="/api/secrets", tags=["secrets"])

MASK = "••••••••"  # fixed length so the response leaks nothing about the value
_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def normalize_name(raw: str) -> str:
    name = (raw or "").strip().upper().replace(" ", "_")
    if not _NAME_RE.match(name):
        raise HTTPException(
            400,
            detail=(
                "variable_name must start with a letter and contain only "
                "letters, digits and underscores (max 64 characters)."
            ),
        )
    return name


class SecretUpsert(BaseModel):
    variable_name: str
    value: str


class SecretOut(BaseModel):
    variable_name: str
    masked_value: str
    created_at: str
    updated_at: str


@router.post("", status_code=201)
async def upsert_secret(body: SecretUpsert, request: Request):
    """Store or overwrite a secret by variable name."""
    name = normalize_name(body.variable_name)
    value = body.value.strip()
    if not value:
        raise HTTPException(400, detail="value must not be empty.")

    try:
        encrypted = vault.encrypt(value)
    except vault.VaultNotConfigured as exc:
        raise HTTPException(503, detail=str(exc)) from exc

    db = request.app.state.db
    now = datetime.utcnow().isoformat() + "Z"
    await db.secrets.update_one(
        {"variable_name": name},
        {
            "$set": {"encrypted_value": encrypted, "updated_at": now},
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    return {"variable_name": name, "masked_value": MASK, "updated_at": now}


@router.get("")
async def list_secrets(request: Request):
    """Return stored secret names with a fixed mask — never the values."""
    db = request.app.state.db
    results = []
    async for doc in db.secrets.find({}, {"encrypted_value": 0}).sort("variable_name", 1):
        results.append(
            SecretOut(
                variable_name=doc["variable_name"],
                masked_value=MASK,
                created_at=doc.get("created_at", ""),
                updated_at=doc.get("updated_at", ""),
            )
        )
    return results


@router.delete("/{name}", status_code=204)
async def delete_secret(name: str, request: Request):
    """Permanently delete a secret."""
    db = request.app.state.db
    # Match the stored name as-is (not re-validated) so that any secret the
    # list shows can always be removed, including ones saved by older versions.
    result = await db.secrets.delete_one({"variable_name": name.strip().upper()})
    if result.deleted_count == 0:
        raise HTTPException(404, detail=f"Secret '{name}' not found.")
