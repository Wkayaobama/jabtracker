"""Item 8 — a new operator can follow the README without undocumented steps.

CI's container job runs the Quick start for real. These tests keep the rest
of the README true as the code changes: every file it names exists, every
error message it quotes is one the app can produce, every UI label it tells
the reader to click exists, and its links to its own sections resolve.
"""
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
ENV_EXAMPLE = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")


def source_text(*roots: str, suffixes=(".py", ".tsx", ".ts", ".js")) -> str:
    parts = []
    for root in roots:
        for path in (REPO_ROOT / root).rglob("*"):
            if path.suffix in suffixes and "node_modules" not in path.parts and "tests" not in path.parts:
                parts.append(path.read_text(encoding="utf-8"))
    # Messages are often split over several string literals: compare without
    # the quoting and line structure of the source.
    return re.sub(r"\s+", " ", re.sub(r'["\']\s*\n\s*f?["\']', "", "\n".join(parts)))


BACKEND_SOURCE = source_text("backend/app")
FRONTEND_SOURCE = source_text("frontend/src")


def section(title: str) -> str:
    match = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", README, flags=re.S | re.M)
    assert match, f"README has no section {title!r}"
    return match.group(1)


# ---------------------------------------------------------------------------
# The Quick start is complete
# ---------------------------------------------------------------------------

def test_quick_start_covers_every_required_value_and_where_to_get_it():
    quick = section("Quick start")
    required = re.findall(r"^([A-Z_]+)=$", ENV_EXAMPLE.split("# Optional")[0], flags=re.M)
    assert required == ["API_TOKEN", "ANTHROPIC_API_KEY", "APIFY_TOKEN", "VAULT_SEED"]
    for variable in required:
        assert f"`{variable}`" in quick, f"the Quick start never mentions {variable}"
    # Where the two service keys come from, and how to make the two secrets.
    assert "console.anthropic.com/settings/keys" in quick
    assert "console.apify.com/settings/integrations" in quick
    assert "secrets.token_urlsafe(32)" in quick and "openssl rand -base64 32" in quick
    # The same sources are named in the template the operator edits.
    assert "console.anthropic.com/settings/keys" in ENV_EXAMPLE
    assert "console.apify.com/settings/integrations" in ENV_EXAMPLE


def test_quick_start_steps_are_in_a_workable_order():
    quick = section("Quick start")
    steps = ["cp .env.example .env", "docker compose up -d --build", "docker compose ps",
             "http://localhost:5173", "Add URL", "Scan now", "check_real_scrape.py"]
    positions = [quick.index(step) for step in steps]
    assert positions == sorted(positions)


def test_commands_in_the_readme_are_ones_this_repository_supports():
    blocks = re.findall(r"```bash\n(.*?)```", README, flags=re.S)
    commands = [line.strip() for block in blocks for line in block.splitlines() if line.strip()]
    assert len(commands) > 15
    known_prefixes = (
        "cp .env.example .env", "python3 -c ", "openssl rand", "docker compose ", "docker run ",
        "python3 backend/scripts/check_real_scrape.py ", "scripts/backup.sh", "scripts/restore.sh ",
        "curl ", "cd backend", "python3.12 -m venv", ".venv/bin/",
        "JABTRACKER_ANTHROPIC_API_KEY=<your key> .venv/bin/python -m pytest tests/live",
        "backend/scripts/start_test_mongo.sh",
    )
    unknown = [command for command in commands if not command.startswith(known_prefixes)]
    assert unknown == []


# ---------------------------------------------------------------------------
# What the README points at exists
# ---------------------------------------------------------------------------

def test_every_file_the_readme_names_exists():
    named = set(re.findall(r"`((?:backend|frontend|scripts|\.github)/[\w./-]+)`", README))
    named |= {"scripts/backup.sh", "scripts/restore.sh", "backend/scripts/check_real_scrape.py",
              ".env.example", "docker-compose.yml"}
    assert len(named) >= 8
    missing = sorted(path for path in named if not (REPO_ROOT / path.rstrip("/")).exists())
    assert missing == []


def test_the_project_structure_tree_matches_the_repository():
    tree = section("Project structure")
    for name in re.findall(r"[├└]── ([\w.-]+\.(?:py|js|tsx?|sh|yml|txt|in))\b", tree):
        matches = list(REPO_ROOT.rglob(name))
        assert any("node_modules" not in m.parts for m in matches), f"{name} is in the README tree but not in the repo"
    for module in ("preflight.py", "identity.py", "store.py", "budget.py", "crawl_plan.py", "service.py"):
        assert module in tree
    assert "admin" not in tree          # the removed route is not advertised


def test_links_to_sections_of_the_readme_resolve():
    def anchor(heading: str) -> str:
        text = re.sub(r"[^\w\s-]", "", heading.strip().lower())
        return re.sub(r"\s", "-", text)

    anchors = {anchor(h) for h in re.findall(r"^#{1,4} (.+)$", README, flags=re.M)}
    linked = set(re.findall(r"\]\(#([^)]+)\)", README))
    assert len(linked) >= 5
    assert sorted(linked - anchors) == []


def test_scripts_are_executable_and_parse():
    for script in ("scripts/backup.sh", "scripts/restore.sh"):
        path = REPO_ROOT / script
        assert path.stat().st_mode & 0o111, f"{script} is not executable"
        assert subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode == 0
    mongo = REPO_ROOT / "backend/scripts/start_test_mongo.sh"
    assert mongo.stat().st_mode & 0o111
    assert subprocess.run(["bash", "-n", str(mongo)], capture_output=True).returncode == 0
    check = REPO_ROOT / "backend/scripts/check_real_scrape.py"
    assert check.stat().st_mode & 0o111
    help_text = subprocess.run(["python3", str(check), "--help"], capture_output=True, text=True)
    assert help_text.returncode == 0 and "--keep" in help_text.stdout


def test_backups_are_never_committed():
    ignored = (REPO_ROOT / ".gitignore").read_text().split()
    assert "backups/" in ignored and ".env" in ignored


# ---------------------------------------------------------------------------
# What the README quotes is what the app says
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "message",
    [
        "API_TOKEN is not configured",
        "Apify rejected the API token (401)",
        "Anthropic rejected the API key (401)",
        "Anthropic rate limit or credit limit reached (429)",
        "Anthropic does not know model",
        "Apify could not process any page",
        "Request blocked",                                   # Web Scraper's own wording, relayed
        "The page loaded but contained no readable text",
        "budget is used up",
        "cannot be decrypted",
        "Invalid configuration",
        "did not answer",
        "Configuration: complete — scans can run.",
        "Stopped after",
        "the listing continues at",
    ],
)
def test_error_messages_quoted_in_the_readme_are_real(message):
    assert message in README, f"the README no longer quotes {message!r}; drop it from this list"
    haystack = BACKEND_SOURCE if message != "Request blocked" else (REPO_ROOT / "backend/tests/fakes/web_scraper.py").read_text()
    assert message in haystack, f"the README quotes a message the app no longer produces: {message!r}"


@pytest.mark.parametrize(
    "label",
    [
        "URL Manager", "Add URL", "Add Target", "Scan now", "Scan All", "Automated scanning",
        "What to collect", "Job Feed", "Sessions", "Monitor", "Secrets", "Agent Config",
        "No longer listed", "History", "Setup is not finished", "That token was not accepted",
        "Overall Goal", "Domain Focus", "System Prompt",
    ],
)
def test_ui_labels_the_readme_refers_to_exist(label):
    assert label.lower() in README.lower(), f"the README no longer mentions {label!r}; drop it from this list"
    assert label.lower() in FRONTEND_SOURCE.lower(), f"the README refers to a UI label that does not exist: {label!r}"


def test_target_types_in_the_readme_are_the_supported_ones():
    from app.scraping.crawl_plan import TARGET_TYPES

    collected = section("What gets collected")
    for label in TARGET_TYPES.values():
        assert label.split(" — ")[0] in collected


def test_defaults_quoted_in_the_readme_are_the_real_defaults():
    from app.config import Settings
    from app.scraping import crawl_plan

    defaults = Settings(_env_file=None)
    limits = section("What gets collected")
    for label, value in [
        ("| Listing pages per scan |", crawl_plan.DEFAULT_MAX_PAGES),
        ("| Posting pages per scan |", crawl_plan.DEFAULT_MAX_DETAIL_PAGES),
        ("| Pages per scan, all kinds |", defaults.max_pages_per_scrape),
        ("| Claude requests per scan |", defaults.max_extraction_calls_per_scrape),
        ("| Pages per rolling 24 hours, all targets |", defaults.daily_page_budget),
        ("| Claude requests per rolling 24 hours |", defaults.daily_extraction_call_budget),
    ]:
        row = next(line for line in limits.splitlines() if line.startswith(label))
        assert f"| {value} " in row, row
    assert f"`EXTRACTION_CHUNK_CHARS` (default {defaults.extraction_chunk_chars:,})" in limits
    tracking = section("How jobs are tracked over time")
    assert f"`INACTIVE_AFTER_MISSED_RUNS` (default {defaults.inactive_after_missed_runs})" in tracking
    scheduling = section("Scheduling and recovery")
    assert f"`MAX_CONCURRENT_SCRAPES` (default {defaults.max_concurrent_scrapes})" in scheduling
    assert f"`SCRAPE_STALE_AFTER_SECONDS` (default {defaults.scrape_stale_after_seconds:g})" in scheduling
    assert f"`SCRAPE_DEADLINE_SECONDS`, default {defaults.scrape_deadline_seconds:g}" in scheduling


def test_backup_section_says_what_is_and_is_not_in_a_backup():
    backup = section("Backup and restore")
    for phrase in ("scripts/backup.sh", "scripts/restore.sh", "VAULT_SEED", "another machine", "asks before"):
        assert phrase in backup
    script = (REPO_ROOT / "scripts/backup.sh").read_text()
    assert "mongodump" in script and "--archive --gzip" in script
    restore = (REPO_ROOT / "scripts/restore.sh").read_text()
    assert "mongorestore" in restore and "--drop" in restore and "RESTORE_YES" in restore
    assert "docker compose stop backend" in restore and "docker compose start backend" in restore
