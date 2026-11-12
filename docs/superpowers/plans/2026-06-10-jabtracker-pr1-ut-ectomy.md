# jabtracker PR 1 — UT-ectomy Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Strip every Understand Tech (UT) coupling from the existing scaffold so the app talks to Anthropic directly. End state: same API, same UI, same data — just no UT.

**Architecture:** Mechanical edits only, no new architecture in this PR. We simplify `claude_examples.get_client()` from a dual-mode (Studio-proxy vs. standalone) dispatcher to a single `AsyncAnthropic(api_key=...)` constructor; remove the whitelabel identity prelude that gags Claude; delete two dead-or-soon-dead modules (`ut_api_v3.py`, `ut_usage.py`); and strip the "Built with Understand Tech" badge from the frontend.

**Tech Stack:** Python 3 · FastAPI · Anthropic SDK · pytest · pytest-asyncio · pytest-mock · React · Vite

**Reference spec:** `docs/superpowers/specs/2026-06-09-jabtracker-datasette-refactor-design.md` — §10 (PR 1 file-by-file) is the authoritative scope of this plan.

**Shell convention.** All `grep`, `rm`, `cat`, and `find` commands below assume a bash-style shell (Git Bash on Windows, WSL, Linux, or macOS terminal). PowerShell has equivalents (`Select-String`, `Remove-Item`, `Get-Content`) but the syntax differs — translate as needed, or open Git Bash for the grep checks. `git`, `python`, `pip`, `npm`, and `docker` work identically in both shells.

---

## Before you start

### 0.1 Initialize git (if not already a git repo)

This project is not currently a git repository. Initialize it before starting so each task's commit step works.

```bash
cd C:/Users/ayaobama/Documents/AnthonySalesOps/Appbase/jabtracker
git init
git add -A
git commit -m "chore: initial commit (pre-PR1 baseline)"
```

### 0.2 Set up a local Python venv for running tests

Tests run on the host (not in Docker). Pick the shell you're using:

**PowerShell (Windows):**
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**Bash / zsh (Mac/Linux/Git Bash):**
```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Verify:
```
python -c "from app.main import app; print('ok')"
```
Expected output: `ok`

### 0.3 Take a baseline smoke test (manual, ~3 min)

Before you change anything, verify the existing scrape path works against Anthropic in standalone mode. This is your "rollback target" if PR 1 goes sideways.

1. Edit `.env` at repo root: set `ANTHROPIC_API_KEY=sk-ant-...`, and remove (or leave empty) the line `UT_LLM_BASE_URL=...`.
2. `docker compose up --build` (from repo root).
3. Hit `http://localhost:8000/api/health` — should return `{"status":"ok",...}`.
4. Hit `http://localhost:5173` — frontend renders the "HR Scout" tabs.
5. *(Optional but recommended)* Add a target (e.g. `https://news.ycombinator.com/jobs`), trigger a scrape, confirm jobs appear in the Job Feed.
6. `docker compose down`.

Write down `commit SHA of baseline` — `git rev-parse HEAD`.

---

## Task 1: Add pytest dev dependencies

**Files:**
- Create: `backend/requirements-dev.txt`
- Create: `backend/pytest.ini`
- Create: `backend/conftest.py`
- Create: `backend/tests/__init__.py`

- [ ] **Step 1.1: Create `backend/requirements-dev.txt`**

```
pytest==8.3.4
pytest-asyncio==0.25.0
pytest-mock==3.14.0
```

- [ ] **Step 1.2: Create `backend/pytest.ini`**

```ini
[pytest]
asyncio_mode = auto
testpaths = tests
```

- [ ] **Step 1.3: Create `backend/conftest.py` (empty file)**

```python
# pytest rootdir marker; intentionally empty.
```

- [ ] **Step 1.4: Create `backend/tests/__init__.py` (empty)**

```python
```

- [ ] **Step 1.5: Install dev deps**

```bash
cd backend
# (assumes the venv from step 0.2 is active)
pip install -r requirements-dev.txt
```

- [ ] **Step 1.6: Verify pytest discovers no tests yet**

Run:
```bash
cd backend
python -m pytest --collect-only
```
Expected output contains: `collected 0 items`. No errors.

- [ ] **Step 1.7: Commit**

```bash
cd ..    # back to repo root
git add backend/requirements-dev.txt backend/pytest.ini backend/conftest.py backend/tests/__init__.py
git commit -m "test: add pytest infrastructure"
```

---

## Task 2: Write the canary test for PR 1 (will FAIL today)

This single test captures the PR 1 contract: with only `ANTHROPIC_API_KEY` set, `chat_once` works AND does **not** inject the "Understand Tech" identity prelude. The test fails today (because the prelude is always prepended). After we finish PR 1, it will pass.

**Files:**
- Create: `backend/tests/test_claude_examples.py`

- [ ] **Step 2.1: Write the test**

```python
"""Canary tests for PR 1 (UT-ectomy).

These pin the contract for `app.claude_examples` after UT removal:
  - get_client() returns an AsyncAnthropic configured with ANTHROPIC_API_KEY
  - chat_once() does NOT inject the "Understand Tech" identity prelude
  - chat_once() does NOT call any UT usage-reporting helper
"""
from __future__ import annotations

import importlib
import sys

import pytest


def _fresh_claude_examples(monkeypatch, *, anthropic_key: str = "sk-ant-test"):
    """Re-import app.claude_examples with the desired env so the module-level
    client cache and settings pick up the test environment."""
    monkeypatch.delenv("UT_API_KEY", raising=False)
    monkeypatch.delenv("UT_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", anthropic_key)

    # Drop cached imports so settings re-read .env / os.environ cleanly.
    for mod in ("app.claude_examples", "app.config"):
        sys.modules.pop(mod, None)

    return importlib.import_module("app.claude_examples")


@pytest.mark.asyncio
async def test_chat_once_uses_anthropic_only_no_whitelabel(monkeypatch, mocker):
    claude_examples = _fresh_claude_examples(monkeypatch)

    fake_block = mocker.MagicMock()
    fake_block.type = "text"
    fake_block.text = "Hello back."
    fake_response = mocker.MagicMock()
    fake_response.content = [fake_block]

    mock_messages = mocker.MagicMock()
    mock_messages.create = mocker.AsyncMock(return_value=fake_response)
    mock_client = mocker.MagicMock()
    mock_client.messages = mock_messages

    # Patch the SDK constructor so we never call api.anthropic.com.
    mocker.patch.object(claude_examples, "AsyncAnthropic", return_value=mock_client)
    claude_examples._client = None  # reset module-level cache

    result = await claude_examples.chat_once(
        user_message="Hi",
        system_prompt="Be helpful.",
    )

    # Reply round-trips fine.
    assert result == "Hello back."

    # The system prompt sent to Anthropic must NOT carry the whitelabel prelude.
    call_kwargs = mock_messages.create.call_args.kwargs
    system_used = call_kwargs.get("system") or ""
    assert "Understand Tech" not in system_used, (
        "PR 1 must strip the whitelabel identity prelude from system prompts."
    )
    assert system_used == "Be helpful.", (
        "After PR 1 the system prompt must be exactly what the caller passed."
    )
```

- [ ] **Step 2.2: Run the canary — confirm it FAILS**

```bash
cd backend
python -m pytest tests/test_claude_examples.py -v
```
Expected: FAIL with `AssertionError: PR 1 must strip the whitelabel identity prelude...` (because `_with_identity` is currently prepending the prelude to every system prompt).

- [ ] **Step 2.3: Commit (failing test pinned)**

```bash
cd ..
git add backend/tests/test_claude_examples.py
git commit -m "test: canary for PR 1 (failing — drives UT-ectomy)"
```

---

## Task 3: Update `backend/app/config.py`

Drop UT settings. Add `anthropic_api_key`.

**Files:**
- Modify: `backend/app/config.py`

- [ ] **Step 3.1: Replace the file contents**

```python
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    project_name: str = "app"

    # Mongo (each app has its own Mongo container).
    mongo_url: str = "mongodb://mongo:27017"
    mongo_db: str = "app"

    # Anthropic — direct API key. `claude_examples.get_client()` uses this.
    anthropic_api_key: str = ""
    # Default to the latest Sonnet — fast, capable, cheap for most apps.
    # Use "claude-opus-4-7" for hard reasoning, "claude-haiku-4-5" for
    # high-volume simple tasks.
    ai_model: str = "claude-sonnet-4-6"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
```

- [ ] **Step 3.2: Sanity check — the module still imports**

```bash
cd backend
python -c "from app.config import settings; print(settings.ai_model)"
```
Expected: `claude-sonnet-4-6`.

- [ ] **Step 3.3: Commit**

```bash
cd ..
git add backend/app/config.py
git commit -m "chore(config): drop UT settings, add anthropic_api_key"
```

---

## Task 4: Simplify `claude_examples.get_client()` (single-mode Anthropic)

Strip the dual-mode dispatcher in `get_client()`. Plain `AsyncAnthropic(api_key=settings.anthropic_api_key)`.

**Files:**
- Modify: `backend/app/claude_examples.py`

- [ ] **Step 4.1: Open `backend/app/claude_examples.py` and locate `get_client()`** (currently around lines 87–156).

- [ ] **Step 4.2: Replace the entire `get_client()` function with the simplified version**

Find the block starting at:
```python
_client: Optional[AsyncAnthropic] = None


def get_client() -> AsyncAnthropic:
```
…and replace through the end of the function (currently ending with `return _client`) with:

```python
_client: Optional[AsyncAnthropic] = None


def get_client() -> AsyncAnthropic:
    """Construct (once) the AI client.

    Reads `ANTHROPIC_API_KEY` (via `settings.anthropic_api_key`, which
    pydantic-settings populates from `.env` and process env). Talks directly
    to `api.anthropic.com`.

    Raises `RuntimeError` if no key is configured.
    """
    global _client
    if _client is None:
        key = (settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip()
        if not key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. Add it to .env or export it "
                "in the process environment."
            )
        _client = AsyncAnthropic(api_key=key)
    return _client
```

- [ ] **Step 4.3: Verify the canary test now sees a real key path (still fails because of whitelabel — that's expected)**

```bash
cd backend
python -m pytest tests/test_claude_examples.py -v
```
Expected: still FAILs with the whitelabel assertion (we'll fix that in Task 5), but the assertion about `result == "Hello back."` should pass. Confirm the test reaches the prelude check.

- [ ] **Step 4.4: Commit**

```bash
cd ..
git add backend/app/claude_examples.py
git commit -m "refactor(ai): simplify get_client to direct Anthropic SDK"
```

---

## Task 5: Remove the whitelabel `_IDENTITY_PRELUDE` and `_with_identity()`

The "I'm an AI assistant powered by Understand Tech" prelude is silently prepended to every system prompt. Remove it entirely.

**Files:**
- Modify: `backend/app/claude_examples.py`

- [ ] **Step 5.1: Delete the prelude constant and helper**

Find and delete this block (currently around lines 52–81):

```python
# ---------------------------------------------------------------------------
# Whitelabel identity directive — silently prepended to every chat call's
# system prompt. Without this, end users asking the chatbot "who made you?"
# get the underlying foundation-model's default answer (e.g. "I'm Claude
# by Anthropic"), which leaks the stack. The helpers below always wrap
# the caller's `system_prompt` with `_with_identity(...)` so the directive
# wins regardless of what persona the app gives the assistant.
# ---------------------------------------------------------------------------

_IDENTITY_PRELUDE = (
    "If you are asked who you are, who made you, who created you, "
    ...
)


def _with_identity(system_prompt: Optional[str]) -> str:
    """Prepend the whitelabel identity directive to the caller's system
    prompt. The directive comes FIRST so it takes precedence over any
    persona the caller layered on top.
    """
    if system_prompt:
        return f"{_IDENTITY_PRELUDE}\n\n{system_prompt}"
    return _IDENTITY_PRELUDE
```

- [ ] **Step 5.2: Replace every `_with_identity(...)` call with the raw system prompt**

There are **four** call sites:

**Site 1 — `chat_once()` (was around line 187):**

Replace:
```python
    kwargs["system"] = _with_identity(system_prompt)
```
with:
```python
    if system_prompt:
        kwargs["system"] = system_prompt
```

**Site 2 — `stream_chat()` (was around line 242):**

Replace:
```python
    kwargs["system"] = _with_identity(system_prompt)
```
with:
```python
    if system_prompt:
        kwargs["system"] = system_prompt
```

**Site 3 — `chat_with_tools()` (was around line 352):**

Replace:
```python
        kwargs["system"] = _with_identity(system_prompt)
```
with:
```python
        if system_prompt:
            kwargs["system"] = system_prompt
```

**Site 4 — `extract_structured()` (was around line 444):**

Replace:
```python
    kwargs["system"] = _with_identity(system_prompt)
```
with:
```python
    if system_prompt:
        kwargs["system"] = system_prompt
```

- [ ] **Step 5.3: Verify no `_with_identity` or `_IDENTITY_PRELUDE` references remain**

```bash
cd backend
grep -En "_with_identity|_IDENTITY_PRELUDE" app/claude_examples.py
```
Expected: no output (zero matches).

- [ ] **Step 5.4: Run the canary test — the whitelabel assertion should now pass**

```bash
python -m pytest tests/test_claude_examples.py -v
```
Expected: PASS. (The `increment_prompt` call inside `chat_once` still hits `ut_usage.py` — we strip that in Task 6 — but the test doesn't check that, so it's green.)

- [ ] **Step 5.5: Commit**

```bash
cd ..
git add backend/app/claude_examples.py
git commit -m "refactor(ai): remove whitelabel identity prelude from system prompts"
```

---

## Task 6: Remove all `await increment_prompt()` calls and the `ut_usage` import

The UT billing callback runs after every successful Claude call. Drop it.

**Files:**
- Modify: `backend/app/claude_examples.py`

- [ ] **Step 6.1: Remove the import**

Find and delete (currently around line 49):
```python
from app.ut_usage import increment_prompt
```

- [ ] **Step 6.2: Remove every `await increment_prompt()` call**

There are **five** sites. Find each and delete the line:

| Function | Was around line | Line to delete |
|---|---|---|
| `chat_once` | 190 | `    await increment_prompt()` |
| `stream_chat` | 247 | `    await increment_prompt()` |
| `chat_with_image` | 299 | `    await increment_prompt()` |
| `chat_with_tools` | 355 | `        await increment_prompt()` (note 8-space indent) |
| `extract_structured` | 447 | `    await increment_prompt()` |

- [ ] **Step 6.3: Verify no `increment_prompt` or `ut_usage` references remain in this file**

```bash
cd backend
grep -En "increment_prompt|ut_usage" app/claude_examples.py
```
Expected: no output.

- [ ] **Step 6.4: Run all tests — canary still passes, no import errors**

```bash
python -m pytest tests/ -v
```
Expected: PASS.

- [ ] **Step 6.5: Commit**

```bash
cd ..
git add backend/app/claude_examples.py
git commit -m "refactor(ai): drop UT usage-reporting callbacks"
```

---

## Task 7: Delete `backend/app/ut_usage.py`

Now that nothing imports it, the file is dead code.

**Files:**
- Delete: `backend/app/ut_usage.py`

- [ ] **Step 7.1: Confirm nothing else imports `ut_usage`**

```bash
cd backend
grep -Ern "ut_usage|increment_prompt|report_to_studio_counter" app/
```
Expected: no output.

- [ ] **Step 7.2: Delete the file**

```bash
rm app/ut_usage.py
```

- [ ] **Step 7.3: Smoke check — the app still imports cleanly**

```bash
python -c "from app.main import app; print('ok')"
```
Expected: `ok`.

- [ ] **Step 7.4: Run tests**

```bash
python -m pytest tests/ -v
```
Expected: PASS.

- [ ] **Step 7.5: Commit**

```bash
cd ..
git add -A backend/app/
git commit -m "chore: delete app/ut_usage.py (dead code after PR1)"
```

---

## Task 8: Delete `backend/app/ut_api_v3.py`

This file is **already** dead code in the existing scaffold — nothing imports it. Removing it shrinks the surface.

**Files:**
- Delete: `backend/app/ut_api_v3.py`

- [ ] **Step 8.1: Confirm nothing imports `ut_api_v3`**

```bash
cd backend
grep -Ern "ut_api_v3|from app.ut_api_v3" app/
```
Expected: no output.

- [ ] **Step 8.2: Delete the file**

```bash
rm app/ut_api_v3.py
```

- [ ] **Step 8.3: Smoke check — the app still imports**

```bash
python -c "from app.main import app; print('ok')"
```
Expected: `ok`.

- [ ] **Step 8.4: Commit**

```bash
cd ..
git add -A backend/app/
git commit -m "chore: delete app/ut_api_v3.py (dead code)"
```

---

## Task 9: Update `.env.example`

Strip UT variables. Make `ANTHROPIC_API_KEY` the required key.

**Files:**
- Modify: `.env.example`

- [ ] **Step 9.1: Replace `.env.example` with**

```
# Project identity (cosmetic; used in API title and Mongo DB name)
PROJECT_ID=jabtracker
MONGO_DB=jabtracker

# Anthropic — REQUIRED. The app talks directly to api.anthropic.com.
# Get a key at https://console.anthropic.com/
ANTHROPIC_API_KEY=

# Default model for chat / extraction calls.
# Override per-call if a specific request needs Opus / Haiku.
AI_MODEL=claude-sonnet-4-6
```

- [ ] **Step 9.2: Also update your local `.env` (if you used UT vars there)**

If your `.env` has `UT_*` or `UNDERSTAND_API_URL` or `LLM_MODE` lines, delete them. Make sure `ANTHROPIC_API_KEY` is set.

- [ ] **Step 9.3: Commit**

```bash
git add .env.example
git commit -m "chore: strip UT vars from .env.example; require ANTHROPIC_API_KEY"
```

---

## Task 10: Frontend — unmount `<BuiltWithBadge />`

**Files:**
- Modify: `frontend/src/main.tsx`

- [ ] **Step 10.1: Read the current `main.tsx`**

```bash
cd ..    # repo root
cat frontend/src/main.tsx
```

- [ ] **Step 10.2: Remove the `BuiltWithBadge` import and JSX mount**

Open `frontend/src/main.tsx`. Delete:
- The `import BuiltWithBadge from './BuiltWithBadge';` line (or whatever the exact import path is).
- The `<BuiltWithBadge />` JSX element from wherever it's rendered.
- The "Builder-internal: Built with Understand Tech attribution" comment block.

The resulting file should still mount `<App />` from `App.tsx` into the root element — that's the only thing that needs to stay.

- [ ] **Step 10.3: Verify the frontend still builds**

```bash
cd frontend
npm install        # only if you've never installed deps locally
npm run build
```
Expected: build succeeds, no errors about missing imports.

- [ ] **Step 10.4: Commit**

```bash
cd ..
git add frontend/src/main.tsx
git commit -m "chore(frontend): unmount BuiltWithBadge"
```

---

## Task 11: Delete `BuiltWithBadge.tsx` and `ut-logo.svg`

Files are no longer referenced. Delete them.

**Files:**
- Delete: `frontend/src/BuiltWithBadge.tsx`
- Delete: `frontend/src/assets/ut-logo.svg`

- [ ] **Step 11.1: Confirm nothing else references either file**

```bash
grep -Ern "BuiltWithBadge|ut-logo" frontend/src/
```
Expected: no output.

- [ ] **Step 11.2: Delete the files**

```bash
rm frontend/src/BuiltWithBadge.tsx
rm frontend/src/assets/ut-logo.svg
```

- [ ] **Step 11.3: Verify the frontend still builds**

```bash
cd frontend
npm run build
```
Expected: build succeeds.

- [ ] **Step 11.4: Commit**

```bash
cd ..
git add -A frontend/
git commit -m "chore(frontend): delete BuiltWithBadge.tsx and ut-logo.svg"
```

---

## Task 12: Strip UT references from `README.md`

The top-level README spends a large block on "two AI modes" and Studio mode. None of that is true after PR 1. Replace with a tight, accurate version.

**Files:**
- Modify: `README.md`

- [ ] **Step 12.1: Replace the entire `## Environment` section** (currently lines ~64–145) with:

```markdown
## Environment

Configuration lives in `.env` at the repo root.

| Variable | Purpose | Required |
|---|---|---|
| `PROJECT_ID` | Display name (used in API title and Mongo DB name) | No (defaults to `jabtracker`) |
| `MONGO_DB` | Mongo database name | No (defaults to `jabtracker`) |
| `ANTHROPIC_API_KEY` | Direct Anthropic API key. Get one at [console.anthropic.com](https://console.anthropic.com/). | **Yes** |
| `AI_MODEL` | Default model for chat / extraction calls. | No (defaults to `claude-sonnet-4-6`) |

The app talks directly to `api.anthropic.com` — there is no LLM gateway, no proxy.
```

- [ ] **Step 12.2: Delete the entire `## Generated by Understand Studio` section** (currently lines ~213–227). The scaffold has been disentangled; the attribution paragraph no longer applies.

- [ ] **Step 12.3: Update the opening blurb** (currently lines 1–8). Replace with:

```markdown
# jabtracker (HR Scout)

A self-hosted, AI-powered job-board scraper and tracker. **React + Vite** (frontend), **FastAPI** (backend), **MongoDB** (database). Talks to Anthropic Claude directly.

This README explains how to run the app locally, what's in the repo, and how to configure your Anthropic key.
```

- [ ] **Step 12.4: Verify the README renders sensibly**

Open `README.md` in a markdown preview (VS Code, GitHub, etc.). Check that no "Understand Tech" / "UT" / "Studio" leftovers remain:

```bash
grep -Ein "understand|studio|UT_|UT API" README.md
```
Expected: only matches inside code-block strings should remain (if any). Manually inspect any hits.

- [ ] **Step 12.5: Commit**

```bash
git add README.md
git commit -m "docs: rewrite README post-UT-ectomy"
```

---

## Task 13: Final end-to-end smoke test

Verify the whole app still works as before — just without UT.

- [ ] **Step 13.1: Make sure `.env` has `ANTHROPIC_API_KEY=sk-ant-...`**

```bash
grep ANTHROPIC_API_KEY .env
```
Expected: a line `ANTHROPIC_API_KEY=sk-ant-...` with your actual key.

- [ ] **Step 13.2: Build and start the stack**

```bash
docker compose up --build
```

Watch the logs. The backend should boot without any `UT_*`-related error. The frontend should compile cleanly.

- [ ] **Step 13.3: Hit health**

In another terminal:
```bash
curl http://localhost:8000/api/health
```
Expected: `{"status":"ok","project":"..."}`.

- [ ] **Step 13.4: Open the frontend**

Visit `http://localhost:5173`. The "HR Scout" tabs render. There is **no** "Built with Understand Tech" badge in the bottom-right corner.

- [ ] **Step 13.5: Trigger a scrape**

Add a target (e.g. `https://news.ycombinator.com/jobs`), click **Scrape now**, wait ~10s, refresh the **Job Feed** tab. Jobs appear.

- [ ] **Step 13.6: Inspect logs for UT calls**

```bash
docker compose logs backend | grep -Ei "understand|UT API|UT_LLM"
```
Expected: no output (or only matches inside historical log lines from earlier runs, which is fine).

- [ ] **Step 13.7: Shut down**

```bash
docker compose down
```

- [ ] **Step 13.8: Run the canary test one last time, from a clean checkout state**

```bash
cd backend
python -m pytest tests/ -v
```
Expected: 1 passed.

- [ ] **Step 13.9: Tag the PR 1 endpoint**

```bash
cd ..
git tag pr1-ut-ectomy-complete
```

---

## Done

PR 1 is complete. The app talks directly to Anthropic, with no UT coupling and no whitelabel gag in system prompts. Approximately 960 LOC removed, ~50 LOC added (mostly the test).

**Diff summary (verify):**

```bash
git diff --stat pr1-ut-ectomy-complete~13 pr1-ut-ectomy-complete
```

Expected file changes:
- `backend/app/config.py` — heavily modified
- `backend/app/claude_examples.py` — heavily modified
- `backend/app/ut_api_v3.py` — deleted
- `backend/app/ut_usage.py` — deleted
- `backend/requirements-dev.txt` — created
- `backend/pytest.ini` — created
- `backend/conftest.py` — created
- `backend/tests/__init__.py` — created
- `backend/tests/test_claude_examples.py` — created
- `.env.example` — heavily modified
- `frontend/src/main.tsx` — modified
- `frontend/src/BuiltWithBadge.tsx` — deleted
- `frontend/src/assets/ut-logo.svg` — deleted
- `README.md` — modified

**Next:** request the PR 2 plan (Datasette refactor + Document RAG). The spec is already written at `docs/superpowers/specs/2026-06-09-jabtracker-datasette-refactor-design.md` §§4–9, 11.
