# Scraping runbook — local setup

How to successfully scrape a job-board URL end-to-end with this stack.

> **Branch status (`feat/httpx-fallback-scraper`).** What's wired:
>
> - `backend/app/url_patterns.py` — **the single source of truth for every
>   board rule**. One dict (`_RAW_PATTERNS`) keyed by rule name, each entry
>   carrying `scope` (`"url"` for input-URL rewrites, `"html"` for content-
>   level discovery), a regex with named groups, and a `str.format` template
>   referencing those groups. Adding a new board is a one-entry change here
>   and every call site picks it up. Ships with three rules:
>     - `lever_board` (`jobs.lever.co/<slug>` → Lever JSON API)
>     - `greenhouse_board` (`boards.greenhouse.io/<slug>` → Greenhouse API)
>     - `greenhouse_embed_script` (any page with `<script src="boards.greenhouse.io/embed/job_board/js?for=<slug>">` → derived Greenhouse API URL)
> - `backend/app/url_normalize.py` — thin wrapper that consults the
>   registry's `scope="url"` rules. Same public signature `normalize_url(url) -> str`.
> - `backend/app/url_discover.py` — fetches a static fast path from the
>   registry's `scope="html"` rules before falling back to a Claude
>   reverse-engineer call with a forced tool-use schema
>   (`{found, jobs_url, reasoning}`). Output is machine-parseable, not
>   free-text.
> - `backend/app/url_cache.py` — tiny Mongo-backed cache (collection
>   `url_rewrite_cache`) so discovered rewrites survive across scrapes.
>   One-time Claude cost per unknown domain, not per scrape.
> - `backend/app/routes/httpx_scraper.py`:
>   - `scrape_url_via_httpx(url, system_prompt)` — pure fetch+extract.
>   - `scrape_url_resilient(url, system_prompt, *, db=None, allow_discovery=True)`
>     — orchestrates: normalize → cache lookup → fetch → extract → if
>     empty, discover (static → Claude) → retry → cache. Returns
>     `{jobs, url_used, steps}` with a full audit trail.
>   - `run_httpx_scrape(db, target_id, ...)` — full orchestration built
>     against the pre-service `db.*` shape; **reference-only**, not
>     plugged into the upstream `ScrapeService`.
> - `backend/app/routes/targets.py` — the Pydantic `_check_url` validator
>   shared by `POST /api/targets` and `PUT /api/targets/{id}` runs every
>   incoming URL through `normalize_url` before `validate_start_url`.
>   So pasting `https://jobs.lever.co/palantir` in the UI stores the row
>   as `https://api.lever.co/v0/postings/palantir?mode=json`.
> - `backend/app/scripts/check_real_scrape.py` — CLI over
>   `scrape_url_resilient`. JSON by default, `--csv`, `--no-discover`.
>   Audit trail goes to stderr.
>
> Not yet in: new routes under `/api/scraper/run-httpx/*`, frontend
> play-button swap, integration of `scrape_url_resilient` into the
> upstream `ScrapeService`. Those are separate follow-ups — the
> helpers are all here and usable from the CLI today.

## Adding a new board

### Step 1 — probe the URL to see what signals it carries

```powershell
docker compose exec backend python -m app.scripts.probe_url <url>
```

Prints status/length/content-type, known-board hostname hits, captured
embed URLs / slugs / tokens, Next.js `<script id>` blocks, and — most
usefully — whether an existing rule in `url_patterns` already matches
(on the URL or on the fetched HTML). If nothing matches and the HTML
shows an embed script, token, or sibling API URL, that's the signal
you want to turn into a rule.

### Step 2 — add one entry

Open `backend/app/url_patterns.py` and add one entry to `_RAW_PATTERNS`:

```python
"workday_careers": {
    "scope": "url",  # or "html" for content-level signatures
    "regex": r"^https?://(?P<tenant>[\w-]+)\.wd\d+\.myworkdayjobs\.com/.*$",
    "template": "https://{tenant}.wd1.myworkdayjobs.com/wday/cxs/{tenant}/jobs",
    "notes": "Workday tenant careers URL -> JSON API.",
},
```

Rules of thumb:
- Use **named groups** in the regex (`(?P<name>...)`), reference them in
  the template with `{name}`.
- `scope: "url"` fires on the raw URL the user pasted; the regex should
  typically be anchored (`^...$`).
- `scope: "html"` fires on the fetched page HTML as a static fast path
  before the Claude reverse-engineer call; use `re.search`-style patterns
  (no anchors) matching the signature within the HTML.
- The registry is iterated in insertion order; put more-specific rules
  first if two could match.
- Both `normalize_url` and `discover_jobs_endpoint` automatically pick
  up new entries — no call-site changes needed.

### Validated examples

- `https://jobs.lever.co/palantir` → `https://api.lever.co/v0/postings/palantir?mode=json` (rule `lever_board`)
- `https://www.greenhouse.com/uk/careers/opportunities` → `https://boards-api.greenhouse.io/v1/boards/greenhouse/jobs` (rule `greenhouse_embed_script`, 18 jobs recovered end-to-end)

## What exists on `main`

Two scrape pipelines coexist. They share the same schema, Claude
extractor, dedupe, and Mongo persistence — they differ only in **how
the page is fetched**:

| Pipeline | Module | Fetcher | Needs |
|---|---|---|---|
| httpx (default) | `backend/app/routes/httpx_scraper.py` | `httpx.AsyncClient` | `ANTHROPIC_API_KEY` only |
| Apify | `backend/app/routes/apify_scraper.py` | `apify/web-scraper` headless browser | `APIFY_TOKEN` + `ANTHROPIC_API_KEY` |

Both are exposed over HTTP by `backend/app/routes/scraper.py`:

- `GET  /api/scraper/apify-status`             — is the Apify token configured?
- `POST /api/scraper/run/{target_id}`          — Apify, one target
- `POST /api/scraper/run-all`                  — Apify, every active target
- `POST /api/scraper/run-httpx/{target_id}`    — httpx, one target
- `POST /api/scraper/run-all-httpx`            — httpx, batch

The frontend play button wires to `run-httpx/{id}`; "Scan All" wires
to `run-all-httpx`. Switch back to the Apify endpoints once that
dependency chain is restored.

A CLI version of the httpx path is shipped at
`backend/app/scripts/check_real_scrape.py`. It's a thin wrapper over
the same `scrape_url_via_httpx` function the route uses — handy for
ad-hoc runs without creating a stored target. It emits JSON by
default, CSV with `--csv`.

URL normalization: `backend/app/url_normalize.py` rewrites known
SPA careers URLs (Lever, Greenhouse) to their server-rendered JSON
siblings before storage, so the httpx path can recover jobs from
boards that would otherwise need a headless browser. Applied in both
`POST /api/targets` (create/update) and the CLI entry point.

---

## Prerequisites

- Docker Desktop running (WSL2 backend on Windows).
- An Anthropic API key (`sk-ant-...`) from <https://console.anthropic.com/>. **Required.**
- An Apify token (`apify_api_...`) from <https://console.apify.com/account/integrations>. **Optional** — only needed for the Apify route and for JS-heavy boards the normalizer can't rewrite.
- Ports `5173` and `8000` free on the host.

---

## 1. Configure `.env`

From the repo root:

```powershell
Copy-Item .env.example .env
```

Fill in `.env`:

```ini
ANTHROPIC_API_KEY=sk-ant-...
APIFY_TOKEN=apify_api_...
VAULT_SEED=<generate once, see below>
```

Generate `VAULT_SEED` (needed for the secrets vault path even if you use
env tokens — the module imports still touch it):

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Paste the output as `VAULT_SEED=...`. Leave `AI_MODEL` at the default
(`claude-sonnet-4-6`) unless you have a reason to change it.

---

## 2. Bring the stack up

From the repo root:

```powershell
docker compose up --build
```

Wait until you see uvicorn's "Application startup complete" line. The
backend binds `:8000`, frontend binds `:5173`, Mongo stays internal.

---

## 3. Verify Apify is wired

```powershell
Invoke-RestMethod http://localhost:8000/api/scraper/apify-status
```

Expected:

```json
{ "configured": true, "source": "env" }
```

If `source` is `null`, your `.env` didn't reach the backend container —
run `docker compose down`, double-check `.env` is at repo root, and `up`
again. Env wins over the vault; the vault is only consulted when the env
var is empty.

---

## 4. Create the scrape target

The HTTP flow requires the target URL to exist as a row in
`db.scrape_targets` first. Create it via the API:

```powershell
$body = '{"url":"https://jobs.example.com/careers","name":"Example Jobs","active":true}'
$t = Invoke-RestMethod -Method POST -Uri http://localhost:8000/api/targets -Body $body -ContentType "application/json"
$t.id   # <-- this is the target_id you need next
```

Or via the frontend: open <http://localhost:5173>, go to the Targets page,
"Add target", paste the URL, save. The ID shows up in the row.

---

## 5. Trigger the scrape

```powershell
# httpx path (default — what the frontend play button uses)
Invoke-RestMethod -Method POST -Uri "http://localhost:8000/api/scraper/run-httpx/$($t.id)" -ContentType "application/json" -Body '{"max_items":50}'

# Apify path (requires APIFY_TOKEN configured)
Invoke-RestMethod -Method POST -Uri "http://localhost:8000/api/scraper/run/$($t.id)" -ContentType "application/json" -Body '{"max_items":50}'
```

Response is immediate (`{"message":"Scrape started", "fetcher":"..."}`)
because the work runs in a FastAPI `BackgroundTasks`. The httpx fetch
usually completes in a few seconds; an Apify actor call typically
takes 30 – 120 seconds depending on the page.

---

## 6. Watch it land

Tail the backend logs — the `apify_scraper` module logs warnings on
failure and the session doc captures the error string:

```powershell
docker compose logs -f backend
```

Poll the session:

```powershell
Invoke-RestMethod http://localhost:8000/api/sessions | Select-Object -First 1
```

Status transitions: `running` → `completed` (or `error`, with `error`
field populated). Once `completed`, pull the jobs:

```powershell
Invoke-RestMethod "http://localhost:8000/api/jobs?target_id=$($t.id)"
```

---

## Common failures and what they mean

| Symptom | Cause | Fix |
|---|---|---|
| `apify-status` returns `configured: false` | `APIFY_TOKEN` empty in container env | Informational only — httpx path still works. Set `APIFY_TOKEN` if you need the Apify route. |
| HTTP 400 "Apify token not configured" on `/run/{id}` | Hitting the Apify endpoint without a token | Use `/run-httpx/{id}` instead, or set `APIFY_TOKEN` and `docker compose down && up` |
| Session `error: "Apify returned no text"` | Target page blocked the Apify proxy / rendered nothing | Try a different proxy group in `actor_input` or test the URL manually on <https://console.apify.com/> |
| Session `error: "Apify run returned no dataset"` | Apify quota exhausted or token revoked | Check <https://console.apify.com/billing> |
| Backend 500 with `Failed to decrypt APIFY_TOKEN from vault` | `VAULT_SEED` changed since the token was stored | Re-store `APIFY_TOKEN` through the Secrets page, or clear `VAULT_SEED` back to the original |
| `motor.errors.ServerSelectionTimeoutError` in logs | Mongo container not up yet | Give it ~10 s on first boot, or `docker compose up mongo -d` first |
| Session `error` from httpx path says the page had no extractable text | URL is a JS-hydrated SPA the normalizer doesn't recognise | Check `backend/app/url_normalize.py` and add a rewrite rule, or set up `APIFY_TOKEN` and use the Apify route instead |
| `ImportError: cannot import name 'ignore_docs' from 'apify_shared.utils'` when the Apify route runs | Transitive `apify-shared` is incompatible with pinned `apify-client==1.8.1`. The backend lazy-imports `apify_client` inside `run_apify_scrape` so this is **not** a boot-time blocker anymore — only the Apify route trips it at call time. | Pin `apify-shared` in `backend/requirements.txt` to a version compatible with `apify-client==1.8.1` and rebuild (`docker compose build backend`). Or ignore and keep using the httpx route. |

---

## The httpx path — what it can and can't do

The httpx pipeline (`backend/app/routes/httpx_scraper.py`) fetches with
`httpx.AsyncClient` — no headless browser. It requires only
`ANTHROPIC_API_KEY`.

### Works on

- Plain server-rendered career pages (static HTML, jobs embedded in the
  initial response).
- Simple JSON endpoints — including Lever (`api.lever.co/v0/postings/<co>`)
  and Greenhouse (`boards-api.greenhouse.io/v1/boards/<co>/jobs`).
  These are reached automatically: paste `https://jobs.lever.co/<co>`
  or `https://boards.greenhouse.io/<co>` and `url_normalize.normalize_url`
  rewrites the stored URL to the JSON sibling before any fetch happens.
  Add more rewrite rules in that file as new boards are needed.

### Doesn't work on

- JS-hydrated SPAs with no public JSON endpoint (Workday, many
  bespoke ATS pages). You get a near-empty `<body>` and Claude returns
  `{"jobs": []}`. For those: use the Apify route if a token is set, or
  find the board's own public JSON API and add a rewrite rule.
- Pages that gate on anti-bot headers / IP reputation (Cloudflare,
  PerimeterX, Akamai). Apify's proxy pool is what handles that.
- Multi-page pagination — one request per run.

### The CLI

`backend/app/scripts/check_real_scrape.py` is shipped. It's a thin
wrapper over `scrape_url_via_httpx` — same function the HTTP route
calls — and writes nothing to Mongo.

Runs **inside the backend container** (host Python has no `anthropic`,
no `app.*` on its path):

```powershell
docker compose up -d backend
docker compose exec backend python -m app.scripts.check_real_scrape https://jobs.lever.co/palantir
docker compose exec backend python -m app.scripts.check_real_scrape --csv https://jobs.lever.co/palantir > jobs.csv
```

Use `-m app.scripts.check_real_scrape`, not a file path. `WORKDIR` is
`/app`, the package is at `/app/app`; running by module puts the
package root on `sys.path` so `from app.routes.httpx_scraper ...`
resolves. Running by file path (`python app/scripts/.../...py`) fails
with `ModuleNotFoundError: app`.

Default output is `{"jobs": [...]}` on stdout. `--csv` emits CSV with
one row per job; `source_url` is the normalized (post-rewrite) URL.

### Persisting results

The HTTP route (`POST /api/scraper/run-httpx/{id}`) persists to Mongo
automatically — dedupe, session doc, target status, same as the Apify
path. Use the frontend play button, not the CLI, when you want the
results stored.
