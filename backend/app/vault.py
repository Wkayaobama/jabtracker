"""Encrypted secret storage and server-side credential resolution.

Secrets are Fernet-encrypted at rest in the ``secrets`` collection. The key
is derived from VAULT_SEED, a dedicated value the operator generates once;
it is deliberately not derived from the Anthropic or Apify keys so those can
rotate without destroying the vault.

Decryption happens only here, for the server's own use. There is no HTTP
route that returns a stored value: once saved, a secret can be replaced or
deleted but never read back by a client.
"""
from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

log = logging.getLogger(__name__)


class VaultError(Exception):
    """Base class for vault failures."""


class VaultNotConfigured(VaultError):
    """VAULT_SEED is missing, so nothing can be encrypted or decrypted."""


class VaultDecryptError(VaultError):
    """A stored value could not be decrypted with the current VAULT_SEED."""


VAULT_NOT_CONFIGURED_DETAIL = (
    "VAULT_SEED is not set. Generate one with "
    '`python -c "import secrets; print(secrets.token_urlsafe(32))"` '
    "and add it to .env before using the secrets vault."
)


def _fernet() -> Fernet:
    """Derive a stable Fernet key from VAULT_SEED.

    Refuses to operate on an empty seed — otherwise the derived key would be
    identical across every deployment.
    """
    seed = (settings.vault_seed or "").strip()
    if not seed:
        raise VaultNotConfigured(VAULT_NOT_CONFIGURED_DETAIL)
    raw = hashlib.sha256(f"jabtracker_vault_v1:{seed}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(raw))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise VaultDecryptError(
            "Stored secret cannot be decrypted — VAULT_SEED differs from the "
            "one used when it was saved."
        ) from exc


async def get_secret(db, name: str) -> str | None:
    """Return the decrypted value of a stored secret, or None if absent.

    Server-side use only. Raises VaultError if the vault is unusable.
    """
    doc = await db.secrets.find_one({"variable_name": name})
    if not doc or not doc.get("encrypted_value"):
        return None
    return decrypt(doc["encrypted_value"])
