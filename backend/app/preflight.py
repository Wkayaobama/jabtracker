"""Is the app configured to do its work — and if not, what exactly to do.

One place answers that question, so the same useful message appears wherever
work is refused: the Scan buttons, the scheduler, the interview-prep chat,
the Secrets page, the startup log and the banner in the UI.

Nothing here returns a secret's value: only whether it is set and where it
was found.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass

from app import vault
from app.config import MIN_API_TOKEN_LENGTH, settings

log = logging.getLogger(__name__)

GENERATE_SECRET = 'python -c "import secrets; print(secrets.token_urlsafe(32))"'

API_TOKEN_MISSING = (
    f"API_TOKEN is not set (or is shorter than {MIN_API_TOKEN_LENGTH} characters), so "
    f"the API refuses every request. Generate one with `{GENERATE_SECRET}`, put it in "
    ".env as API_TOKEN=… and restart the backend."
)
ANTHROPIC_KEY_MISSING = (
    "ANTHROPIC_API_KEY is not set, so scraped pages cannot be read and the "
    "interview-prep chat cannot answer. Create a key at "
    "https://console.anthropic.com/settings/keys, put it in .env as "
    "ANTHROPIC_API_KEY=sk-ant-… and restart the backend."
)
APIFY_TOKEN_MISSING = (
    "The Apify token is not configured, so pages cannot be fetched. Copy your "
    "token from https://console.apify.com/settings/integrations and either put it "
    "in .env as APIFY_TOKEN=… (then restart the backend) or store it on the "
    "Secrets page under the name APIFY_TOKEN."
)
VAULT_SEED_MISSING = (
    "VAULT_SEED is not set, so the Secrets page cannot store anything. Generate "
    f"one with `{GENERATE_SECRET}`, put it in .env as VAULT_SEED=… and restart the "
    "backend. Keep it: secrets stored with one seed cannot be read with another."
)
VAULT_SEED_LOST = (
    "An APIFY_TOKEN is stored on the Secrets page, but VAULT_SEED is not set, so it "
    "cannot be decrypted. Put the VAULT_SEED it was saved with back in .env and "
    "restart the backend — or set APIFY_TOKEN in .env instead."
)
VAULT_UNREADABLE = (
    "An APIFY_TOKEN is stored on the Secrets page but cannot be decrypted with the "
    "current VAULT_SEED (it was saved under a different seed). Restore the "
    "original VAULT_SEED in .env, or delete the stored secret and save it again."
)


@dataclass(frozen=True)
class Check:
    name: str            # the setting's name, as written in .env
    ok: bool
    needed_for: str      # what does not work without it
    required: bool       # False: only one way of several to supply something
    source: str | None   # where the value was found ("env", "vault"), never the value
    problem: str | None  # what to do, when not ok


async def apify_token_state(db) -> tuple[str | None, str | None, str | None]:
    """(token, source, problem). Env wins over the vault."""
    env_token = (settings.apify_token or "").strip()
    if env_token:
        return env_token, "env", None
    try:
        stored = await vault.get_secret(db, "APIFY_TOKEN")
    except vault.VaultNotConfigured:
        return None, None, VAULT_SEED_LOST
    except vault.VaultError:
        return None, None, VAULT_UNREADABLE
    if stored:
        return stored, "vault", None
    return None, None, APIFY_TOKEN_MISSING


def anthropic_key_problem() -> str | None:
    return None if (settings.anthropic_api_key or "").strip() else ANTHROPIC_KEY_MISSING


def api_token_ok() -> bool:
    return len((settings.api_token or "").strip()) >= MIN_API_TOKEN_LENGTH


async def scan_blockers(db) -> list[str]:
    """Why a scan cannot run right now. Empty when it can."""
    _, _, apify_problem = await apify_token_state(db)
    return [problem for problem in (apify_problem, anthropic_key_problem()) if problem]


async def status(db) -> dict:
    """Every piece of required configuration, for the UI and the operator."""
    _, apify_source, apify_problem = await apify_token_state(db)
    vault_ok = bool((settings.vault_seed or "").strip())
    checks = [
        Check("API_TOKEN", api_token_ok(), "every API request and the web UI", True,
              "env" if api_token_ok() else None, None if api_token_ok() else API_TOKEN_MISSING),
        Check("ANTHROPIC_API_KEY", anthropic_key_problem() is None,
              "reading scraped pages; interview-prep chat", True,
              "env" if anthropic_key_problem() is None else None, anthropic_key_problem()),
        Check("APIFY_TOKEN", apify_problem is None, "fetching job boards", True,
              apify_source, apify_problem),
        Check("VAULT_SEED", vault_ok, "storing the Apify token on the Secrets page", False,
              "env" if vault_ok else None, None if vault_ok else VAULT_SEED_MISSING),
    ]
    blockers = [check.problem for check in checks if check.required and not check.ok]
    return {
        "ready_to_scan": not blockers,
        "problems": blockers,
        "checks": [asdict(check) for check in checks],
        "ai_model": settings.ai_model,
    }


async def log_startup_report(db) -> None:
    """Say at startup what is missing, so `docker compose logs backend` answers
    "why is nothing happening?" without opening the UI."""
    report = await status(db)
    for check in report["checks"]:
        if check["ok"]:
            continue
        level = logging.WARNING if check["required"] else logging.INFO
        log.log(level, "Configuration: %s", check["problem"])
    if report["ready_to_scan"]:
        log.info("Configuration: complete — scans can run.")
