# jabtracker (HR Scout)

A self-hosted, AI-powered job-board scraper and tracker. **React + Vite** (frontend), **FastAPI** (backend), **MongoDB** (database). Talks to Anthropic Claude directly via the Anthropic SDK.

This README explains how to run the app locally, what's in the repo, and how to configure your Anthropic key.

---

## Quick start

### Prerequisites

You need **Docker** with the Compose plugin.

| OS | What to install |
|---|---|
| **macOS** | [Docker Desktop for Mac](https://docs.docker.com/desktop/install/mac-install/) |
| **Windows** | [Docker Desktop for Windows](https://docs.docker.com/desktop/install/windows-install/) (WSL2 backend recommended) |
| **Linux** | [Docker Engine](https://docs.docker.com/engine/install/) + the [Compose plugin](https://docs.docker.com/compose/install/linux/) |

Verify with `docker --version` and `docker compose version`.

### Run the app

1. Copy `.env.example` to `.env` and set `ANTHROPIC_API_KEY=sk-ant-...`.
2. Generate an API access token and put it in `.env` as `API_TOKEN=...`:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

3. From the repo root:

```bash
docker compose up --build
```

The app starts on:

- **Frontend:** [http://localhost:5173](http://localhost:5173) (configurable via `FRONTEND_PORT`)
- **Backend:** [http://localhost:8000](http://localhost:8000) (configurable via `BACKEND_PORT`)

Open the frontend and paste the `API_TOKEN` when asked.

`docker compose ps` shows when the stack is ready: `mongo` and `backend`
report `healthy` (the backend's check is `GET /api/ready`, which answers `200`
only while it can reach MongoDB), and the frontend starts once the backend is
healthy.

The frontend hot-reloads on file changes. The backend reloads on Python file changes.

### Stopping the app

```bash
docker compose down
```

To also delete the MongoDB volume (loses all stored data — **be careful**):

```bash
docker compose down -v
```

---

## Environment

Configuration lives in `.env` at the repo root.

| Variable | Purpose | Required |
|---|---|---|
| `PROJECT_ID` | Display name (used in API title and Mongo DB name) | No (defaults to `jabtracker`) |
| `MONGO_DB` | Mongo database name | No (defaults to `jabtracker`) |
| `API_TOKEN` | Shared secret required on every API request (`Authorization: Bearer ...`). 16+ characters. | **Yes** |
| `ANTHROPIC_API_KEY` | Direct Anthropic API key. Get one at [console.anthropic.com](https://console.anthropic.com/). | **Yes** |
| `AI_MODEL` | Default model for chat / extraction calls. | No (defaults to `claude-sonnet-4-6`) |
| `FRONTEND_PORT` | Host port the frontend binds to. | No (defaults to `5173`) |
| `BACKEND_PORT` | Host port the backend binds to. | No (defaults to `8000`) |
| `BIND_ADDRESS` | Host address the two ports are published on. | No (defaults to `127.0.0.1`) |
| `CORS_ALLOWED_ORIGINS` | Extra browser origins allowed to call the API, comma-separated. Wildcards are rejected. | No (defaults to none) |
| `INACTIVE_AFTER_MISSED_RUNS` | Complete scans in a row a posting must be missing from before it is marked inactive — see [How jobs are tracked over time](#how-jobs-are-tracked-over-time). | No (defaults to `2`) |
| `MAX_PAGES_PER_SCRAPE`, `MAX_EXTRACTION_CALLS_PER_SCRAPE`, `DAILY_PAGE_BUDGET`, `DAILY_EXTRACTION_CALL_BUDGET`, `EXTRACTION_CHUNK_CHARS`, `APIFY_RUN_TIMEOUT_SECS` | Crawl and spending limits — see [What gets collected](#what-gets-collected). | No |

The app talks directly to `api.anthropic.com` — there is no LLM gateway, no proxy.

---

## What gets collected

Each target declares what kind of board it is (**URL Manager → Add URL →
What to collect**):

| Target type | What a scan loads |
|---|---|
| **Single page** (default) | Only the target's URL. Right for boards that show every opening on one page. |
| **Paginated listing** | The URL, then the page its "next" link points to, and so on — up to *Listing pages, at most* (default 10). The link is found by `rel="next"` or a label such as "Next", "Older", "›"; if a site marks it differently, give its CSS selector. Pagination never leaves the site it started on. |

Either type can also **open each posting's own page** for the full text: set a
URL pattern such as `https://jobs.example.com/jobs/*` (`*` matches within one
path segment, `**` across several) and a maximum number of posting pages
(default 25). Postings are still collected from the listing if their page is
not opened.

Not supported: boards behind a login or CAPTCHA, "load more" buttons that have
to be clicked, and listings inside a cross-origin iframe.

**Every stored job keeps its source.** `url` is the posting's own address —
taken from the link on the page, never from the model's wording — and
`source_url` is the page the record was actually read from.

**Long pages are read whole.** Page text longer than
`EXTRACTION_CHUNK_CHARS` (default 20,000) is read in several overlapping
requests instead of being cut off.

### Limits, and what happens when one is reached

| Limit | Default | Setting |
|---|---|---|
| Listing pages per scan | 10 | per target |
| Posting pages per scan | 25 | per target |
| Pages per scan, all kinds | 60 | `MAX_PAGES_PER_SCRAPE` (caps the two above) |
| Claude requests per scan | 40 | `MAX_EXTRACTION_CALLS_PER_SCRAPE` |
| Apify run time per scan | 600 s | `APIFY_RUN_TIMEOUT_SECS` |
| Pages per rolling 24 hours, all targets | 2000 | `DAILY_PAGE_BUDGET` (0 = no budget) |
| Claude requests per rolling 24 hours | 1000 | `DAILY_EXTRACTION_CALL_BUDGET` (0 = no budget) |

A scan ends in one of three states:

- **Done** — everything the target covers was loaded and read.
- **Partial** — jobs were stored, but something was left out: a limit above was
  reached, a page failed to load, or part of a page could not be read. The
  target shows the first reason and the session lists all of them (for
  example *"Stopped after 10 listing page(s); the listing continues at …"*).
- **Error** — nothing usable; the session says what failed and what to check.

Once a 24-hour budget is used up, **Scan** answers `429` with the numbers,
scheduled scans wait (they stay due and start when the window frees budget),
and the **Monitor** tab shows the usage. A scan that is already running is
allowed to finish.

---

## How jobs are tracked over time

A posting is **one record for as long as it is followed** — scans refresh it
rather than adding copies.

**What makes two readings the same posting** (within one target), in order:

1. **The source's own posting ID**, when the posting's link belongs to a
   system whose links carry one: Greenhouse, Lever, Ashby, Workable,
   SmartRecruiters, Workday, Teamtailor, BambooHR, Personio, LinkedIn, Indeed.
   The ID survives a renamed title or a restructured URL.
2. **The posting's link**, in canonical form: tracking parameters (`utm_*`,
   `gclid`, `fbclid`, …), session IDs, fragments and trailing slashes do not
   make a different posting.
3. **Fallback — title, company and location**, for postings that have no link
   of their own. Its limits: two link-less postings with the same title,
   company and location are tracked as one, and editing the title or location
   of such a posting looks like a new posting (the old record goes inactive).
   A record that starts on the fallback is upgraded in place the first time
   its posting is seen with a link.

So two openings with the same title at the same company stay two records as
long as each has its own link. Uniqueness is enforced by a unique index and
atomic upserts, not by timing.

**What each record keeps:**

| Field | Meaning |
|---|---|
| `first_seen_at`, `last_seen_at`, `seen_count` | When the posting was first and most recently on its board, and in how many scans. |
| `changes`, `last_changed_at` | Every change to title, company, location, salary or link: `{at, field, old, new}` (latest 50). The job card shows them under **History**. |
| `active`, `inactive_since` | Whether the posting is still listed. |
| `url`, `source_url` | The posting's own address, and the page the record was read from. |

Description, category, tags and posting date are kept current without being
logged — they are the model's wording and differ slightly from run to run. A
reading that lacks a field never blanks a stored one.

**When a posting is marked inactive.** After it was missing from
`INACTIVE_AFTER_MISSED_RUNS` (default 2) **complete** scans of its target in a
row. Only a scan that ended **Done** counts as evidence. A **Partial** or
failed scan never counts, however often it happens, and neither does a
single-page target whose page visibly continues on a next page (the scan says
so). Inactive postings are kept — the feed shows them under **No longer
listed** — and a posting that reappears becomes active again as the same
record.

Records from before this tracking existed are given identities when the
backend starts and are continued, not duplicated, by the next scan.

---

## Scheduling and recovery

Turn on **Automated scanning** for a target and pick a frequency (15 minutes
at the least). The backend's scheduler wakes up every minute and starts every
target whose time has come — through the same code path the **Scan** button
uses.

- **No duplicate runs.** Starting a scan atomically claims its target. A second
  request for a target that is already running gets `409`, however the two
  requests are timed and whichever of them the scheduler is.
- **At most `MAX_CONCURRENT_SCRAPES` (default 2) run at once**; others wait.
- **Missed runs are not replayed.** After downtime each overdue target runs
  once, and its next run is one interval after that.
- **Restarts are safe.** Stopping the backend cancels running scans, aborts
  their Apify runs and marks them `Interrupted`. If the process is killed
  outright, the claim it held stops being refreshed and is released after
  `SCRAPE_STALE_AFTER_SECONDS` (default 90) by the next scheduler check, so the
  target can run again — within a couple of minutes, without intervention.
  Docker restarts the backend automatically (`restart: unless-stopped`).
- **A scan has a hard time limit** (`SCRAPE_DEADLINE_SECONDS`, default 1800);
  the Apify run inside it is limited by `APIFY_RUN_TIMEOUT_SECS` (default 600).

**Is it working?** `GET /api/ready` answers `503` when the database is
unreachable or the scheduler is not doing its job (`"scheduler"` is `failing`,
`stalled` or `stopped`), which also turns the container `unhealthy` in
`docker compose ps`. The **Monitor** tab shows the same status with the
scheduler's last error and what is being scanned right now
(`GET /api/monitor/system`).

---

## Security

- **Every API route requires the token.** Requests without a valid
  `Authorization: Bearer <API_TOKEN>` header get `401`; only `/api/health`
  and the API reference under `/api/docs` are public. If
  `API_TOKEN` is unset or shorter than 16 characters the backend answers `503`
  to everything else rather than running open.
- **Stored secrets are write-only.** The Secrets page encrypts values with
  `VAULT_SEED`; the backend decrypts them for its own use and no route returns
  them. To change one, save it again under the same name.
- **Local by default.** Docker publishes the frontend and backend on
  `127.0.0.1` only, and MongoDB is not published at all. Setting
  `BIND_ADDRESS=0.0.0.0` exposes the app to your network — only do that behind
  a TLS-terminating reverse proxy, because the token travels in a header.
- **No cross-origin access by default.** Add origins to `CORS_ALLOWED_ORIGINS`
  only if you serve the UI from somewhere other than the bundled frontend.

Calling the API directly:

```bash
curl -H "Authorization: Bearer $API_TOKEN" http://localhost:8000/api/targets
```

---

## Project structure

```
.
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py             # FastAPI entrypoint — routes + lifespan-managed Mongo
│   │   ├── config.py           # Settings (pydantic-settings reads .env)
│   │   ├── claude_examples.py  # AI cookbook: chat, stream, vision, tools (Anthropic SDK)
│   │   ├── error_tracker.py    # In-memory error ring buffer + middleware
│   │   ├── analytics.py        # Telemetry
│   │   ├── scheduler.py        # Cron loop for scheduled scrapes
│   │   ├── scraping/           # Apify gateway, page function, extraction + validation, pipeline
│   │   └── routes/             # jobs, targets, sessions, scraper, documents, monitor, agent_config
│   ├── tests/                  # pytest suite (needs a MongoDB, see below)
│   ├── scripts/                # check_regression_guards.py
│   ├── Dockerfile
│   ├── requirements.in         # direct dependencies — edit this one
│   ├── requirements.txt        # generated lock: every package pinned with hashes
│   └── requirements-dev.txt    # generated lock: runtime + test tooling
├── frontend/
│   ├── src/
│   │   ├── main.tsx            # React entrypoint
│   │   ├── App.tsx             # Root component
│   │   ├── index.css           # Tailwind directives + HSL design tokens (light + dark)
│   │   ├── components/ui/      # shadcn primitives (button, card, input, ...)
│   │   ├── pages/              # Per-feature pages
│   │   └── lib/utils.ts        # cn() helper (clsx + tailwind-merge)
│   ├── package.json
│   ├── tailwind.config.ts
│   ├── vite.config.ts          # Proxies /api/* → http://backend:8000
│   └── Dockerfile
├── .github/workflows/ci.yml    # CI: build, tests, regression guards, container startup
├── docker-compose.yml          # backend + frontend + mongo
├── .env                        # Configuration (see Environment)
├── LICENSE
└── README.md
```

---

## Tech stack

- **Frontend** — React 18, TypeScript, Vite, Tailwind CSS, shadcn-style UI primitives, Lucide icons, Inter Variable font
- **Backend** — FastAPI, Pydantic v2, Motor (async MongoDB driver), httpx, Anthropic SDK
- **Database** — MongoDB 7
- **AI** — Anthropic Claude via the official Anthropic Python SDK

---

## Customizing

Edit any file freely. The frontend hot-reloads; the backend auto-reloads on Python file changes (`docker-compose.yml` starts it with `--reload`; the image on its own does not).

Backend dependencies are locked. `backend/requirements.in` lists the direct dependencies; `requirements.txt` and `requirements-dev.txt` are generated from it with every transitive package pinned and hashed, and the image installs with `pip install --require-hashes`, so a build can never pick up a version nobody tested. To add or change a dependency, edit `requirements.in`, regenerate both locks (the exact [uv](https://docs.astral.sh/uv/) commands are at the top of that file), then:

```bash
docker compose up --build backend
```

### Running the backend tests

The suite runs against a real MongoDB and Python 3.12 (what the image uses):

```bash
docker run --rm -d -p 127.0.0.1:27017:27017 mongo:7
cd backend
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements-dev.txt
.venv/bin/python -m playwright install chromium
.venv/bin/pytest
```

Set `TEST_MONGO_URL` to use a different MongoDB. Each test creates and drops its own database.

The tests marked `ui` drive the production build of the frontend in a browser against the real backend (unlock, add a board, press Scan, see the postings). They need `npm ci && npm run build` in `frontend/` first and are skipped, visibly, when there is no build.

No test calls Apify or Anthropic. The scraping tests run the real Apify and Anthropic SDKs against local stand-ins (`backend/tests/fakes/`), and the tests marked `browser` execute the Web Scraper page function (`backend/app/scraping/page_function.js`) in a real Chromium against a fixture job board. `pytest -m "not browser"` skips those if you have no browser installed.

Frontend dependencies are locked too: the image installs with `npm ci` from `package-lock.json`. After changing `package.json`, run `npm install` in `frontend/` to update the lockfile, commit both, then:

```bash
docker compose up --build frontend
```

(`node_modules` lives in a Docker volume; the container reinstalls it on start whenever the lockfile has changed, so a rebuild is all it takes.)

For AI features, read `backend/app/claude_examples.py` — working snippets for chat, streaming, vision, tool use, and structured JSON extraction through the Anthropic SDK.

### Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request:

| Job | What it proves |
|---|---|
| **Frontend build** | `npm ci` + `npm run build` (type-check and production bundle). |
| **Backend tests** | Locked install on Python 3.12, `import app.main`, then the whole pytest suite against MongoDB 7 — including the browser tests and the UI end-to-end tests on a fresh frontend build. |
| **Known bugs stay caught** | `backend/scripts/check_regression_guards.py` reintroduces each bug this project has had — the scheduler importing a missing function, the Apify page function using a context property that does not exist, the API open without a token, secrets readable in plaintext — and requires the tests to fail each time. |
| **Container build and startup** | Follows the Quick start literally: `.env` from the template, `docker compose build --no-cache`, start, wait for healthy, then checks `/api/ready`, that the API demands the token, and that ports are published on loopback only. |
| **CI passed** | Succeeds only if all of the above did. |

To make it mandatory, add **CI passed** as a required status check in the repository's branch protection rules for `main` (Settings → Branches). That is a repository setting and cannot be turned on from a file in the repo.

---

## License

This repo ships with a **placeholder `LICENSE` file**. Pick the license that fits how you want others to use your code, then replace `LICENSE` with the chosen license's full text.

Common choices:

- **[MIT](https://opensource.org/licenses/MIT)** — most permissive; anyone can use, modify, distribute (with attribution).
- **[Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0)** — permissive like MIT plus an explicit patent grant.
- **[GPL-3.0](https://www.gnu.org/licenses/gpl-3.0.en.html)** — copyleft; derivatives must also be open-source under GPL.
- **Proprietary** — write your own terms; the code stays yours.
