"""Item 8 — configuration is validated, explained, and every control works.

Acceptance criteria covered here:

* missing configuration produces useful errors — wherever work is refused:
  the Scan buttons, the scheduler, the chat, the Secrets page, startup;
* every exposed configuration control has a verified effect — the settings on
  the Agent Config page, the names the Secrets page accepts, and every
  variable documented in .env.example and the README.

(The third criterion — a new operator can follow the README — is checked by
tests/test_docs.py and by CI's container job, which runs the Quick start.)
"""
import logging
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from bson import ObjectId

from app import preflight, vault
from app.config import InvalidConfiguration, Settings, load_settings
from app.timeutil import utcnow
from tests.conftest import AUTH
from tests.fakes.anthropic_api import error_reply
from tests.fakes.gateway import FakeGateway, ok_page
from tests.test_scrape_pipeline import CAREERS_TEXT, URL

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"

SECRET_VALUES = ("apify_api_SECRETVALUE", "sk-ant-SECRETVALUE")


async def status(client) -> dict:
    response = await client.get("/api/config/status", headers=AUTH)
    assert response.status_code == 200
    return response.json()


def check(report: dict, name: str) -> dict:
    return next(item for item in report["checks"] if item["name"] == name)


# ---------------------------------------------------------------------------
# What is missing, and what to do about it
# ---------------------------------------------------------------------------

async def test_status_names_everything_that_is_missing_and_how_to_fix_it(client, app_settings):
    app_settings.vault_seed = ""
    report = await status(client)

    assert report["ready_to_scan"] is False
    anthropic, apify, seed = (check(report, n) for n in ("ANTHROPIC_API_KEY", "APIFY_TOKEN", "VAULT_SEED"))
    assert not anthropic["ok"] and not apify["ok"] and not seed["ok"]
    # Each problem says where to get the value and where to put it.
    assert "console.anthropic.com" in anthropic["problem"] and "ANTHROPIC_API_KEY=" in anthropic["problem"]
    assert "console.apify.com" in apify["problem"] and "APIFY_TOKEN" in apify["problem"]
    assert "Secrets page" in apify["problem"] and ".env" in apify["problem"]
    assert "secrets.token_urlsafe" in seed["problem"] and "Keep it" in seed["problem"]
    assert all("restart" in item["problem"] for item in (anthropic, seed))
    # The seed is only one way to supply the Apify token, so it does not block scans.
    assert seed["required"] is False
    assert report["problems"] == [anthropic["problem"], apify["problem"]]
    assert check(report, "API_TOKEN")["ok"] is True


async def test_status_reports_where_each_value_comes_from_but_never_the_value(client, app_settings, db):
    app_settings.anthropic_api_key = SECRET_VALUES[1]
    app_settings.apify_token = SECRET_VALUES[0]
    response = await client.get("/api/config/status", headers=AUTH)
    report = response.json()

    assert report["ready_to_scan"] is True and report["problems"] == []
    assert check(report, "APIFY_TOKEN")["source"] == "env"
    assert check(report, "ANTHROPIC_API_KEY")["source"] == "env"
    assert report["ai_model"] == app_settings.ai_model
    assert not any(value in response.text for value in SECRET_VALUES)

    # From the Secrets page instead of .env.
    app_settings.apify_token = ""
    saved = await client.post(
        "/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": SECRET_VALUES[0]}
    )
    assert saved.status_code == 201
    response = await client.get("/api/config/status", headers=AUTH)
    assert check(response.json(), "APIFY_TOKEN") == {
        "name": "APIFY_TOKEN", "ok": True, "needed_for": "fetching job boards",
        "required": True, "source": "vault", "problem": None,
    }
    assert SECRET_VALUES[0] not in response.text


async def test_status_requires_the_api_token_like_everything_else(client):
    assert (await client.get("/api/config/status")).status_code == 401


@pytest.mark.parametrize(
    "new_seed, fragment",
    [
        ("", "VAULT_SEED is not set, so it cannot be decrypted"),
        ("a-completely-different-seed-0123456789", "saved under a different seed"),
    ],
)
async def test_a_stored_token_that_can_no_longer_be_read_is_explained(client, app_settings, new_seed, fragment):
    await client.post("/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": "apify_api_x"})
    assert (await status(client))["ready_to_scan"] is False  # (the Anthropic key is still missing)
    assert check(await status(client), "APIFY_TOKEN")["ok"] is True

    app_settings.vault_seed = new_seed          # the operator lost, or changed, the seed
    apify = check(await status(client), "APIFY_TOKEN")

    assert apify["ok"] is False and fragment in apify["problem"]
    assert "console.apify.com" not in apify["problem"]      # not "you never set it"


# ---------------------------------------------------------------------------
# Work is refused before it starts — with the same explanation
# ---------------------------------------------------------------------------

async def test_scan_is_refused_with_every_missing_key_explained(client, make_target, db):
    target_id = await make_target(URL)

    for path in (f"/api/scraper/run/{target_id}", "/api/scraper/run-all"):
        response = await client.post(path, headers=AUTH)
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert preflight.APIFY_TOKEN_MISSING in detail and preflight.ANTHROPIC_KEY_MISSING in detail

    # Nothing was started or recorded.
    assert (await db.scrape_targets.find_one({"_id": ObjectId(target_id)}))["status"] == "idle"
    assert await db.agent_sessions.count_documents({}) == 0


async def test_scan_names_only_what_is_actually_missing(client, make_target, app_settings):
    app_settings.apify_token = "apify_api_test"
    target_id = await make_target(URL)

    detail = (await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)).json()["detail"]

    assert detail == preflight.ANTHROPIC_KEY_MISSING


async def test_scheduled_scans_wait_for_configuration_instead_of_failing_every_interval(
    client, db, scrapes, make_target, use_gateway, anthropic_api, app_settings, caplog
):
    app_settings.anthropic_api_key = ""          # neither key is configured yet
    due_at = utcnow() - timedelta(minutes=1)
    target_id = await make_target(URL, cron_enabled=True, cron_interval_minutes=60, cron_next_run=due_at)

    with caplog.at_level(logging.WARNING, logger="app.scraping.service"):
        for _ in range(3):
            assert await scrapes.trigger_due() == []

    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    assert target["status"] == "idle" and target["cron_next_run"] == due_at    # still due
    assert await db.agent_sessions.count_documents({}) == 0                    # no pile of failed runs
    # Said once in the log — when the scheduler first found it out, which was
    # its start-up tick — not again on every tick after that.
    records = caplog.get_records("setup") + caplog.records
    waiting = [r for r in records if "Scheduled scrapes are waiting" in r.getMessage()]
    assert len(waiting) == 1 and "APIFY_TOKEN" in waiting[0].getMessage()

    # The operator can see why nothing is happening.
    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["scrapes"]["scheduled_scans_waiting_for"] == [
        preflight.APIFY_TOKEN_MISSING, preflight.ANTHROPIC_KEY_MISSING
    ]

    # Once the keys are there, the waiting target runs.
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))     # also sets the Apify token
    app_settings.anthropic_api_key = "sk-ant-test"
    assert await scrapes.trigger_due() == [target_id]
    await scrapes.wait_idle()
    assert (await db.agent_sessions.find_one({"target_id": target_id}))["status"] == "completed"
    system = (await client.get("/api/monitor/system", headers=AUTH)).json()
    assert system["scrapes"]["scheduled_scans_waiting_for"] == []


async def test_a_scan_that_loses_its_key_mid_queue_fails_with_the_explanation(
    db, scrape, make_target, use_gateway, app_settings
):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)          # Apify token set, Anthropic key missing

    await scrape(target_id)

    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["status"] == "error" and session["error_stage"] == "config"
    assert session["error"] == preflight.ANTHROPIC_KEY_MISSING


async def test_chat_is_refused_before_streaming_when_the_key_is_missing(client, db):
    job_id = (await db.job_postings.insert_one({"title": "Engineer"})).inserted_id
    upload = await client.post(
        f"/api/documents/upload/{job_id}", headers=AUTH, files={"file": ("cv.txt", b"text")}
    )

    response = await client.post(
        "/api/documents/chat", headers=AUTH,
        json={"doc_id": upload.json()["id"], "job_id": str(job_id), "message": "hello"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == preflight.ANTHROPIC_KEY_MISSING


async def test_chat_explains_a_rejected_key_instead_of_dumping_the_api_error(
    client, db, anthropic_api, monkeypatch
):
    from app import claude_examples

    monkeypatch.setattr(claude_examples, "get_client", lambda: anthropic_api.client())
    anthropic_api.script(error_reply(401, "authentication_error", "invalid x-api-key"))
    job_id = (await db.job_postings.insert_one({"title": "Engineer"})).inserted_id
    upload = await client.post(
        f"/api/documents/upload/{job_id}", headers=AUTH, files={"file": ("cv.txt", b"text")}
    )

    response = await client.post(
        "/api/documents/chat", headers=AUTH,
        json={"doc_id": upload.json()["id"], "job_id": str(job_id), "message": "hello"},
    )

    assert response.status_code == 200
    assert "Anthropic rejected the API key (401). Check ANTHROPIC_API_KEY in .env." in response.text
    assert "request_id" not in response.text and "{'type'" not in response.text


async def test_secrets_page_explains_a_missing_seed(client, app_settings, db):
    app_settings.vault_seed = ""
    response = await client.post(
        "/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": "apify_api_x"}
    )
    assert response.status_code == 503
    assert "VAULT_SEED" in response.json()["detail"] and ".env" in response.json()["detail"]
    assert await db.secrets.count_documents({}) == 0


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

async def test_startup_log_says_what_is_missing(db, app_settings, caplog):
    app_settings.vault_seed = ""
    with caplog.at_level(logging.INFO, logger="app.preflight"):
        await preflight.log_startup_report(db)

    by_level = {(record.levelname, record.getMessage()) for record in caplog.records}
    assert ("WARNING", f"Configuration: {preflight.ANTHROPIC_KEY_MISSING}") in by_level
    assert ("WARNING", f"Configuration: {preflight.APIFY_TOKEN_MISSING}") in by_level
    assert ("INFO", f"Configuration: {preflight.VAULT_SEED_MISSING}") in by_level   # optional: not a warning
    assert not any("complete" in message for _, message in by_level)


async def test_startup_log_confirms_a_complete_configuration_without_printing_it(db, app_settings, caplog):
    app_settings.anthropic_api_key, app_settings.apify_token = SECRET_VALUES[1], SECRET_VALUES[0]
    with caplog.at_level(logging.INFO, logger="app.preflight"):
        await preflight.log_startup_report(db)

    assert [record.getMessage() for record in caplog.records] == ["Configuration: complete — scans can run."]
    assert not any(value in caplog.text for value in SECRET_VALUES)


@pytest.mark.parametrize(
    "variable, value, fragments",
    [
        ("MAX_PAGES_PER_SCRAPE", "0", ["MAX_PAGES_PER_SCRAPE", "greater than or equal to 1", "got '0'"]),
        ("APIFY_RUN_TIMEOUT_SECS", "ten minutes", ["APIFY_RUN_TIMEOUT_SECS", "valid integer", "got 'ten minutes'"]),
        ("INACTIVE_AFTER_MISSED_RUNS", "-1", ["INACTIVE_AFTER_MISSED_RUNS", "greater than or equal to 1"]),
        ("MAX_CONCURRENT_SCRAPES", "100", ["MAX_CONCURRENT_SCRAPES", "less than or equal to 20"]),
        ("CORS_ALLOWED_ORIGINS", "*", ["CORS_ALLOWED_ORIGINS", "wildcards are not allowed"]),
    ],
)
def test_an_unusable_setting_stops_startup_with_its_name_and_the_reason(monkeypatch, variable, value, fragments):
    monkeypatch.setenv(variable, value)
    with pytest.raises(InvalidConfiguration) as raised:
        load_settings(_env_file=None)
    message = str(raised.value)
    assert message.startswith("Invalid configuration — fix these settings in .env")
    for fragment in fragments:
        assert fragment in message, message


def test_a_bad_setting_ends_the_process_with_a_message_not_a_traceback():
    env = {**os.environ, "MAX_PAGES_PER_SCRAPE": "lots", "DAILY_PAGE_BUDGET": "-5"}
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode != 0
    assert "Invalid configuration" in result.stderr
    assert "MAX_PAGES_PER_SCRAPE" in result.stderr and "DAILY_PAGE_BUDGET" in result.stderr
    assert "Traceback" not in result.stderr


def test_secret_values_are_never_echoed_in_configuration_errors(monkeypatch):
    # A setting whose value is itself a secret must not be printed back.
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "*")
    monkeypatch.setenv("APIFY_RUN_TIMEOUT_SECS", "x")
    monkeypatch.setenv("API_TOKEN", "this-is-my-real-api-token-0123456789")
    with pytest.raises(InvalidConfiguration) as raised:
        load_settings(_env_file=None)
    assert "this-is-my-real-api-token" not in str(raised.value)


def test_an_empty_value_means_use_the_default(monkeypatch):
    defaults = Settings(_env_file=None)
    for name in ("MAX_PAGES_PER_SCRAPE", "AI_MODEL", "APIFY_MEMORY_MBYTES", "LOG_LEVEL", "SCHEDULER_TICK_SECONDS"):
        monkeypatch.setenv(name, "")
    loaded = load_settings(_env_file=None)
    assert loaded.max_pages_per_scrape == defaults.max_pages_per_scrape == 60
    assert loaded.ai_model == defaults.ai_model and loaded.apify_memory_mbytes is None
    assert loaded.log_level == "INFO" and loaded.scheduler_tick_seconds == 60


# ---------------------------------------------------------------------------
# Every control on the Agent Config page reaches the model
# ---------------------------------------------------------------------------

async def test_overall_goal_domain_focus_prompt_and_target_goal_all_reach_the_model(
    client, db, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    saved = await client.put(
        "/api/agent-config", headers=AUTH,
        json={"system_prompt": "You read job boards for a staffing agency.",
              "goal": "Find senior roles that allow remote work",
              "domain_focus": ["FinTech", "Climate"]},
    )
    assert saved.status_code == 200 and saved.json()["goal"] == "Find senior roles that allow remote work"
    target_id = await make_target(URL, goal="Only the engineering department")

    await scrape(target_id)

    system = anthropic_api.last_request["system"]
    assert system.startswith("You read job boards for a staffing agency.")
    assert "Overall goal: Find senior roles that allow remote work" in system
    assert "Domain focus areas: FinTech, Climate." in system
    assert "Goal for this source: Only the engineering department" in system
    # In that order: general first, the source's own goal last.
    assert system.index("Overall goal") < system.index("Domain focus") < system.index("Goal for this source")

    # The session keeps exactly what was sent.
    session = await db.agent_sessions.find_one({"target_id": target_id})
    assert session["prompt_used"] == system
    assert session["overall_goal"] == "Find senior roles that allow remote work"
    assert session["target_goal"] == "Only the engineering department"
    assert session["domain_focus"] == ["FinTech", "Climate"]


async def test_clearing_the_overall_goal_takes_it_out_of_the_next_scan(
    client, scrape, make_target, use_gateway, anthropic_api
):
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)
    await client.put("/api/agent-config", headers=AUTH, json={"goal": "Find data roles"})
    await scrape(target_id)
    assert "Overall goal: Find data roles" in anthropic_api.last_request["system"]

    await client.put("/api/agent-config", headers=AUTH, json={"goal": "   "})
    await scrape(target_id)
    assert "Overall goal" not in anthropic_api.last_request["system"]

    await client.put("/api/agent-config", headers=AUTH, json={"goal": "Find sales roles"})
    await client.post("/api/agent-config/reset", headers=AUTH)
    await scrape(target_id)
    system = anthropic_api.last_request["system"]
    assert "Overall goal" not in system and system.startswith("You are an expert HR recruitment")


async def test_the_model_setting_is_the_model_requested(scrape, make_target, use_gateway, anthropic_api, app_settings):
    app_settings.ai_model = "claude-some-other-model"
    use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))
    await scrape(await make_target(URL))
    assert anthropic_api.last_request["model"] == "claude-some-other-model"


async def test_apify_run_settings_are_what_the_actor_run_is_started_with(
    scrape, make_target, use_gateway, anthropic_api, app_settings
):
    app_settings.apify_run_timeout_secs = 120
    app_settings.apify_memory_mbytes = 1024
    gateway = use_gateway(FakeGateway(items=[ok_page(URL, CAREERS_TEXT)]))

    await scrape(await make_target(URL))

    assert gateway.started[0]["timeout_secs"] == 120 and gateway.started[0]["memory_mbytes"] == 1024
    assert gateway.waits == [120 + 60]          # and how long the backend waits for it


def test_log_level_is_the_level_the_app_logs_at(app_settings):
    from app.main import configure_logging

    app_logger = logging.getLogger("app")
    before = app_logger.level
    try:
        app_settings.log_level = "debug"
        configure_logging()
        assert app_logger.level == logging.DEBUG
        app_settings.log_level = "WARNING"
        configure_logging()
        assert app_logger.level == logging.WARNING and not app_logger.isEnabledFor(logging.INFO)
    finally:
        app_logger.setLevel(before)


async def test_project_name_is_the_api_title(app_settings):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app_settings.project_name = "my-tracker"
    application = create_app()
    assert application.title == "my-tracker"
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as http:
        assert (await http.get("/api/health")).json() == {"status": "ok", "project": "my-tracker"}
        assert (await http.get("/api/openapi.json")).json()["info"]["title"] == "my-tracker"


# ---------------------------------------------------------------------------
# Controls that did nothing are gone
# ---------------------------------------------------------------------------

async def test_the_revoke_keys_endpoint_that_deleted_nothing_real_is_gone(app, client):
    assert (await client.post("/api/admin/revoke-keys", headers=AUTH)).status_code == 404
    assert not [path for path in app.openapi()["paths"] if path.startswith("/api/admin")]


async def test_only_secrets_the_app_reads_can_be_stored(client, db):
    names = (await client.get("/api/secrets/names", headers=AUTH)).json()
    assert [entry["variable_name"] for entry in names] == ["APIFY_TOKEN"]
    assert "fetch job boards" in names[0]["purpose"]

    for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "MY_NOTE"):
        response = await client.post("/api/secrets", headers=AUTH, json={"variable_name": name, "value": "x"})
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "would have no effect" in detail and "APIFY_TOKEN" in detail and ".env" in detail
    assert await db.secrets.count_documents({}) == 0


async def test_a_stored_apify_token_is_the_token_apify_receives(
    client, db, scrape, make_target, apify_platform, anthropic_api, app_settings
):
    """The one name the Secrets page accepts has an effect: the value stored
    there is what authenticates the scrape."""
    from tests.fakes.apify_platform import VALID_TOKEN, ScriptedRun

    app_settings.apify_token = ""                                   # not in .env
    apify_platform.script(ScriptedRun(items=[ok_page(URL, CAREERS_TEXT)]))
    target_id = await make_target(URL)
    assert (await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)).status_code == 400

    # A wrong token stored there is the one sent — and Apify's refusal is explained.
    await client.post("/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": "apify_api_wrong"})
    await scrape(target_id)
    refused = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
    assert refused["status"] == "error" and "401" in refused["error"] and "APIFY_TOKEN" in refused["error"]

    # Replacing it with the right one makes the same scan work. (The local
    # Apify API accepts exactly this token and nothing else.)
    await client.post("/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": VALID_TOKEN})
    await scrape(target_id)
    session = await db.agent_sessions.find_one({"target_id": target_id}, sort=[("_id", -1)])
    assert session["status"] == "completed", session.get("error")
    assert session["token_source"] == "vault" and session["jobs_found"] == 4


async def test_secrets_saved_under_other_names_by_older_versions_are_shown_as_unused(client, db):
    now = utcnow().isoformat()
    await db.secrets.insert_one(
        {"variable_name": "OLD_THING", "encrypted_value": vault.encrypt("x"), "created_at": now, "updated_at": now}
    )
    listing = (await client.get("/api/secrets", headers=AUTH)).json()
    assert [(row["variable_name"], row["used"]) for row in listing] == [("OLD_THING", False)]
    assert (await client.delete("/api/secrets/OLD_THING", headers=AUTH)).status_code == 204


# ---------------------------------------------------------------------------
# Every documented variable is a real setting, and reaches the backend
# ---------------------------------------------------------------------------

# Read by Docker Compose itself (ports, names), not by the backend.
COMPOSE_LEVEL = {"PROJECT_ID", "FRONTEND_PORT", "BACKEND_PORT", "BIND_ADDRESS"}
# Set by Compose to fixed values rather than taken from .env.
FIXED_IN_COMPOSE = {"MONGO_URL"}


def setting_names() -> dict[str, str]:
    """ENV NAME -> settings field, including aliases."""
    names = {}
    for field, info in Settings.model_fields.items():
        alias = info.validation_alias
        choices = getattr(alias, "choices", None) or ([alias] if isinstance(alias, str) else [field])
        for choice in choices:
            names[str(choice).upper()] = field
    return names


def compose_backend_environment() -> dict[str, str]:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    return dict(entry.split("=", 1) for entry in compose["services"]["backend"]["environment"])


def env_example_variables() -> set[str]:
    text = (REPO_ROOT / ".env.example").read_text()
    return set(re.findall(r"^#?\s?([A-Z][A-Z0-9_]+)=", text, flags=re.M))


def readme_variables() -> set[str]:
    """Names written as `LIKE_THIS` in the README that look like settings."""
    text = (REPO_ROOT / "README.md").read_text()
    return {name for name in re.findall(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)(?:=[^`]*)?`", text)}


def test_every_variable_compose_passes_to_the_backend_is_a_real_setting():
    names = setting_names()
    passed = compose_backend_environment()
    unknown = sorted(set(passed) - set(names))
    assert unknown == [], f"compose passes variables the backend does not read: {unknown}"


def test_every_documented_variable_exists_and_reaches_the_backend():
    names = setting_names()
    passed = compose_backend_environment()
    documented = env_example_variables()
    assert {"API_TOKEN", "ANTHROPIC_API_KEY", "APIFY_TOKEN", "VAULT_SEED", "MAX_PAGES_PER_SCRAPE"} <= documented

    for variable in sorted(documented - COMPOSE_LEVEL):
        assert variable in names, f"{variable} is in .env.example but is not a setting"
        assert variable in passed, f"{variable} is documented but docker-compose.yml does not pass it on"
        if variable not in FIXED_IN_COMPOSE:
            assert f"${{{variable}:-" in passed[variable], f"{variable} is not taken from .env"

    # Compose-level variables are really used by compose.
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text()
    for variable in COMPOSE_LEVEL:
        assert f"${{{variable}:-" in compose_text, variable


def test_every_setting_named_in_the_readme_is_documented_in_env_example():
    documented = env_example_variables() | FIXED_IN_COMPOSE
    mentioned = {name for name in readme_variables() if name in setting_names() or name in COMPOSE_LEVEL}
    assert len(mentioned) > 15
    assert sorted(mentioned - documented) == []


def test_defaults_written_in_env_example_are_the_real_defaults():
    defaults = Settings(_env_file=None)
    names = setting_names()
    text = (REPO_ROOT / ".env.example").read_text()
    checked = 0
    for variable, value in re.findall(r"^# ([A-Z][A-Z0-9_]+)=(\S+)$", text, flags=re.M):
        actual = getattr(defaults, names[variable])
        assert str(actual) in (value, f"{value}.0"), f"{variable}: .env.example says {value}, the default is {actual}"
        checked += 1
    assert checked >= 12


def test_values_from_env_reach_the_settings_through_compose(monkeypatch):
    """Resolve the compose file the way Docker does for a given .env, then
    load the backend's settings from the result."""
    dotenv = {
        "MAX_PAGES_PER_SCRAPE": "7", "DAILY_PAGE_BUDGET": "0", "INACTIVE_AFTER_MISSED_RUNS": "5",
        "MAX_CONCURRENT_SCRAPES": "4", "SCRAPE_DEADLINE_SECONDS": "120", "AI_MODEL": "claude-x",
        "APIFY_MEMORY_MBYTES": "2048", "LOG_LEVEL": "DEBUG", "PROJECT_ID": "my-tracker",
    }

    def resolve(expression: str) -> str:
        return re.sub(
            r"\$\{(\w+):-([^}]*)\}", lambda m: dotenv.get(m.group(1)) or m.group(2), expression
        )

    for name in list(os.environ):
        if name in setting_names():
            monkeypatch.delenv(name)
    for name, expression in compose_backend_environment().items():
        monkeypatch.setenv(name, resolve(expression))

    loaded = load_settings(_env_file=None)

    assert loaded.max_pages_per_scrape == 7 and loaded.daily_page_budget == 0
    assert loaded.inactive_after_missed_runs == 5 and loaded.max_concurrent_scrapes == 4
    assert loaded.scrape_deadline_seconds == 120 and loaded.ai_model == "claude-x"
    assert loaded.apify_memory_mbytes == 2048 and loaded.log_level == "DEBUG"
    assert loaded.project_name == "my-tracker"
    # Everything not in .env keeps its default.
    assert loaded.max_extraction_calls_per_scrape == 40 and loaded.scheduler_tick_seconds == 60
    assert loaded.mongo_url == "mongodb://mongo:27017"
