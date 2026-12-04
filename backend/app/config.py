from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Shorter tokens are treated as "not configured": the API then refuses every
# protected request instead of running with a guessable secret.
MIN_API_TOKEN_LENGTH = 16


def _parse_origins(raw: str) -> list[str]:
    """Parse a comma-separated origin list, rejecting anything that is not an
    explicit ``scheme://host[:port]`` origin."""
    origins: list[str] = []
    for item in (raw or "").split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        parts = urlsplit(origin)
        if (
            parts.scheme not in ("http", "https")
            or not parts.netloc
            or "*" in origin
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                f"CORS_ALLOWED_ORIGINS entry {item.strip()!r} is not an explicit "
                "origin. Use the form https://host[:port]; wildcards are not "
                "allowed."
            )
        if origin not in origins:
            origins.append(origin)
    return origins


class Settings(BaseSettings):
    project_name: str = "jabtracker"
    log_level: str = "INFO"

    mongo_url: str = "mongodb://mongo:27017"
    mongo_db: str = "jabtracker"
    # How long startup waits for MongoDB to answer before failing.
    mongo_startup_timeout_seconds: float = 60.0

    # Shared secret every API request must present as
    # ``Authorization: Bearer <token>``. Generate once with:
    #   python -c "import secrets; print(secrets.token_urlsafe(32))"
    # If unset (or shorter than MIN_API_TOKEN_LENGTH) the API fails closed.
    api_token: str = ""

    # Browser origins allowed to call the API cross-origin, comma-separated.
    # Empty (the default) allows none: the bundled UI reaches the API
    # same-origin through the Vite proxy and needs no CORS grant.
    cors_allowed_origins: str = ""

    anthropic_api_key: str = ""
    ai_model: str = "claude-sonnet-4-6"

    # Apify token — fallback when no secret is stored in the vault.
    # Accepts either APIFY_TOKEN or APIFY_API_KEY in the environment.
    apify_token: str = Field(
        default="",
        validation_alias=AliasChoices("APIFY_TOKEN", "APIFY_API_KEY"),
    )

    # Apify stops a run that is still going after this many seconds (the run
    # then ends TIMED-OUT). Bounds both the wait and the cost of one scrape.
    apify_run_timeout_secs: int = Field(default=600, ge=30, le=86_400)
    # Memory for the run in MB. Unset uses the Actor's own default (4096).
    apify_memory_mbytes: int | None = Field(default=None, ge=128, le=32_768)

    # --- Crawl and spending limits ---------------------------------------
    # Hitting any of these ends a scrape as "partial" with the reason shown;
    # nothing is cut off silently.
    #
    # Pages (listing + posting pages) one scrape may load, whatever its
    # target asks for.
    max_pages_per_scrape: int = Field(default=60, ge=1, le=2000)
    # Characters of page text sent to Claude per request. Longer pages are
    # read in several requests.
    extraction_chunk_chars: int = Field(default=20_000, ge=2_000, le=200_000)
    # Claude requests one scrape may make.
    max_extraction_calls_per_scrape: int = Field(default=40, ge=1, le=2000)
    # Rolling 24-hour budgets across all targets. New scrapes are refused
    # (and scheduled ones wait) once a budget is used up. 0 = no budget.
    daily_page_budget: int = Field(default=2000, ge=0)
    daily_extraction_call_budget: int = Field(default=1000, ge=0)

    # --- Tracking over time ----------------------------------------------
    # A posting is marked inactive after it was missing from this many
    # complete scrapes of its target in a row. Partial and failed scrapes
    # never count.
    inactive_after_missed_runs: int = Field(default=2, ge=1, le=100)

    # --- Scheduling and supervision -------------------------------------
    # How often the scheduler looks for due targets and stale runs.
    scheduler_tick_seconds: float = Field(default=60.0, gt=0)
    # A running scrape refreshes its claim this often...
    scrape_heartbeat_seconds: float = Field(default=15.0, gt=0)
    # ...and a claim not refreshed for this long is treated as abandoned (the
    # process that held it died) and released so the target can run again.
    scrape_stale_after_seconds: float = Field(default=90.0, gt=0)
    # Hard limit for one scrape, start to finish.
    scrape_deadline_seconds: float = Field(default=1800.0, gt=0)
    # Scrapes running at once; further ones wait their turn.
    max_concurrent_scrapes: int = Field(default=2, ge=1, le=20)
    # On shutdown, how long to wait for running scrapes to wind down.
    shutdown_grace_seconds: float = Field(default=10.0, ge=0)

    # Fernet-vault seed. Never derived from Anthropic / Apify keys so those
    # can rotate without destroying stored secrets. Generate once with:
    #   python -c "import secrets; print(secrets.token_urlsafe(32))"
    # If unset, the vault refuses to encrypt / decrypt — intentional.
    vault_seed: str = Field(
        default="",
        validation_alias=AliasChoices("VAULT_SEED"),
    )

    # An empty value (``MAX_PAGES_PER_SCRAPE=``) means "not set": the default
    # applies, rather than an empty string failing to parse as a number.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    @field_validator("cors_allowed_origins")
    @classmethod
    def _validate_origins(cls, value: str) -> str:
        _parse_origins(value)
        return value

    @property
    def cors_origins(self) -> list[str]:
        return _parse_origins(self.cors_allowed_origins)


class InvalidConfiguration(SystemExit):
    """Raised at startup when a setting has a value the app cannot use. A
    ``SystemExit`` so the operator sees the message, not a traceback."""


def describe_problems(error: ValidationError) -> str:
    """One line per bad setting, named as it is written in .env."""
    lines = []
    for problem in error.errors():
        name = str(problem["loc"][0]).upper() if problem.get("loc") else "?"
        message = problem["msg"].removeprefix("Value error, ")
        given = problem.get("input")
        shown = f" (got {given!r})" if isinstance(given, (str, int, float)) and "TOKEN" not in name and "KEY" not in name and "SEED" not in name else ""
        lines.append(f"  {name}: {message}{shown}")
    return (
        "Invalid configuration — fix these settings in .env (or the environment) "
        "and start again:\n" + "\n".join(lines)
    )


def load_settings(**overrides) -> Settings:
    try:
        return Settings(**overrides)
    except ValidationError as error:
        raise InvalidConfiguration(describe_problems(error)) from None


settings = load_settings()
