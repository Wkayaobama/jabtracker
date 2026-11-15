# jabtracker (HR Scout)

A self-hosted job-board tracker. You give it the URLs of careers pages; it
fetches them through [Apify](https://apify.com), has
[Claude](https://www.anthropic.com/claude) read the postings, and keeps one
record per posting in MongoDB — new ones added, changed ones updated, closed
ones marked as no longer listed. Scans run on a schedule or on demand.

**React + Vite** frontend · **FastAPI** backend · **MongoDB**.

---

## Quick start

Everything needed to go from a fresh clone to collected jobs is on this page.

### What you need

- **Docker** with the Compose plugin — [Docker Desktop](https://docs.docker.com/desktop/)
  on macOS and Windows, or [Docker Engine](https://docs.docker.com/engine/install/)
  plus the [Compose plugin](https://docs.docker.com/compose/install/linux/) on
  Linux. Check with `docker --version` and `docker compose version`.
- **An Anthropic API key** — create one at
  [console.anthropic.com/settings/keys](https://console.anthropic.com/settings/keys).
  The account needs credit (Console → Billing).
- **An Apify API token** — sign up at [apify.com](https://apify.com) and copy the
  token from
  [console.apify.com/settings/integrations](https://console.apify.com/settings/integrations).
  Scans run the public [`apify/web-scraper`](https://apify.com/apify/web-scraper)
  Actor in your account; the free plan's monthly credit is enough to try it.

Both services charge for use. The app has spending limits switched on by
default (see [Limits](#limits-and-what-happens-when-one-is-reached)) and shows
the last 24 hours of usage on the **Monitor** tab.

### 1. Configure

```bash
cp .env.example .env
```

Open `.env` and fill in the four values at the top:

| Variable | What to put there |
|---|---|
| `API_TOKEN` | A random secret you generate (below). The web UI asks for it; every API request must carry it. |
| `ANTHROPIC_API_KEY` | Your Anthropic key (`sk-ant-…`). |
| `APIFY_TOKEN` | Your Apify token (`apify_api_…`). |
| `VAULT_SEED` | Another random secret you generate. It encrypts what you store on the **Secrets** page. **Keep a copy** — see [Backup and restore](#backup-and-restore). |

Generate the two random secrets (run it twice):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

No Python on the machine? This works too:

```bash
openssl rand -base64 32
```

(Instead of putting `APIFY_TOKEN` in `.env`, you can leave it empty and store
it later on the **Secrets** page under the name `APIFY_TOKEN`.)

### 2. Start

```bash
docker compose up -d --build
```

Wait until everything is up:

```bash
docker compose ps
```

`mongo`, `backend` and `frontend` should show `healthy`. The backend also says
whether the configuration is complete:

```bash
docker compose logs backend
```

Look for `Configuration: complete — scans can run.` If something is missing,
that line is replaced by one that names the setting and what to do.

### 3. Your first scan

1. Open [http://localhost:5173](http://localhost:5173) and paste the
   `API_TOKEN` from your `.env`. (A red banner at the top means a key is still
   missing; it says which.)
2. **URL Manager → Add URL.** Give it a label and the address of a page that
   lists job openings, then **Add Target**. Leave *What to collect* on
   **Single page** for now ([what the options mean](#what-gets-collected)).
3. Press **▶ Scan now** on the target. It shows *Scanning…* — typically for
   one to two minutes — and then one of:
   - **Done** — open **Job Feed** to see the postings;
   - **Partial** — postings were stored, and the target says what was left out;
   - **Error** — the target shows the reason; **Sessions** has the full detail.
4. To repeat it automatically, edit the target (pencil icon), switch on
   **Automated scanning** and pick a frequency.

### 4. Check the whole chain from the command line (optional)

```bash
python3 backend/scripts/check_real_scrape.py https://jobs.example.com/careers
```

It does what step 3 does — through the same API the UI uses — and prints each
stage: configuration, the Apify run, how many postings Claude found, and the
first few of them, or the reason for a failure and what to check. It runs one
real scan on your Apify and Anthropic accounts (a single page).

### Stopping and updating

```bash
docker compose down
```

stops the app and keeps your data. After pulling a new version:

```bash
docker compose up -d --build
```

Existing data is brought up to date automatically when the backend starts.

`docker compose down -v` also deletes the database volume — **all stored
data**. Make a [backup](#backup-and-restore) first if you might want it back.

---

## Configuration

All configuration is in `.env`; `.env.example` lists every setting with its
default. After changing `.env`, run `docker compose up -d` again. An empty
value means "use the default". A value the app cannot use (a word where a
number belongs, for instance) stops the backend at startup with a message
naming the setting — see it with `docker compose logs backend`.

| Variable | Purpose | Default |
|---|---|---|
| `API_TOKEN` | Shared secret required on every API request (`Authorization: Bearer …`). 16+ characters. | **required** |
| `ANTHROPIC_API_KEY` | Reads scraped pages; powers the interview-prep chat. | **required** |
| `APIFY_TOKEN` | Fetches job boards. May instead be stored on the Secrets page; `.env` wins if both are set. | **required** |
| `VAULT_SEED` | Encrypts secrets stored on the Secrets page. | required for that page |
| `AI_MODEL` | Claude model used for reading pages and for chat. | `claude-sonnet-4-6` |
| `PROJECT_ID` | Display name (the API title). | `jabtracker` |
| `MONGO_DB` | MongoDB database name. | `jabtracker` |
| `FRONTEND_PORT`, `BACKEND_PORT` | Ports on this machine. | `5173`, `8000` |
| `BIND_ADDRESS` | Address those ports are published on. | `127.0.0.1` (this machine only) |
| `CORS_ALLOWED_ORIGINS` | Extra browser origins allowed to call the API, comma-separated. Wildcards are rejected. | none |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. | `INFO` |
| `MAX_PAGES_PER_SCRAPE`, `MAX_EXTRACTION_CALLS_PER_SCRAPE`, `DAILY_PAGE_BUDGET`, `DAILY_EXTRACTION_CALL_BUDGET`, `EXTRACTION_CHUNK_CHARS`, `APIFY_RUN_TIMEOUT_SECS`, `APIFY_MEMORY_MBYTES` | Crawl and spending limits — see [What gets collected](#what-gets-collected). | see there |
| `INACTIVE_AFTER_MISSED_RUNS` | Complete scans in a row a posting must be missing from before it is marked inactive — see [How jobs are tracked over time](#how-jobs-are-tracked-over-time). | `2` |
| `SCHEDULER_TICK_SECONDS`, `MAX_CONCURRENT_SCRAPES`, `SCRAPE_DEADLINE_SECONDS`, `SCRAPE_HEARTBEAT_SECONDS`, `SCRAPE_STALE_AFTER_SECONDS`, `SHUTDOWN_GRACE_SECONDS` | Scheduling — see [Scheduling and recovery](#scheduling-and-recovery). | see `.env.example` |

The app talks directly to `api.anthropic.com` and `api.apify.com` — there is no
gateway or proxy in between.

### Settings in the web UI

| Where | Control | What it does |
|---|---|---|
| **Agent Config** | System prompt | The instructions Claude gets on every scan. |
| | Overall goal | Added to the prompt of every scan, for every source. |
| | Domain focus | Added to the prompt as areas to prioritise. |
| | Per-source goal | Added to the prompt for that source only (also editable on the target). |
| **URL Manager** | Target type, page limits, posting-page pattern | What a scan of that target loads — [What gets collected](#what-gets-collected). |
| | Automated scanning, frequency | The schedule — [Scheduling and recovery](#scheduling-and-recovery). |
| | Active | Whether **Scan All** and the schedule include the target. |
| **Secrets** | `APIFY_TOKEN` | The Apify token, as an alternative to `.env`. It is the only name the app reads from there; others are refused. |

Each scan's **Sessions** entry shows the exact prompt that was sent, so the
effect of a change can be checked after the next scan.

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

## Backup and restore

Everything the app stores is in its MongoDB database: targets, jobs and their
history, scan sessions, uploaded documents, agent settings and the encrypted
secrets. Two scripts copy it out and back (run them from the repository root
while the stack is up):

```bash
scripts/backup.sh
```

writes `backups/<database>-<UTC time>.archive.gz` (or the path you give it).
The app can keep running.

```bash
scripts/restore.sh backups/jabtracker-20261112T220000Z.archive.gz
```

replaces the database's contents with the backup. It asks before doing so,
stops the backend while it works and starts it again afterwards.

**Also keep a copy of `.env` — `VAULT_SEED` above all.** It is not in the
backup, deliberately: the secrets in a backup can only be decrypted with the
`VAULT_SEED` they were saved with. If the seed is lost, nothing else is: the
app says the stored token cannot be read, and you save it again on the Secrets
page (or put it in `.env`).

To move to another machine: copy the repository, your `.env` and a backup
file there, run `docker compose up -d --build`, then `scripts/restore.sh`.

To run backups on a schedule, call `scripts/backup.sh` from cron (it exits
non-zero if it could not write a backup) and copy the `backups/` folder
somewhere else.

---

## Troubleshooting

Start with `docker compose ps` (is everything `healthy`?),
`docker compose logs backend`, and the **Monitor** and **Sessions** tabs. A scan
that fails always says why; the common messages:

| What you see | What it means | What to do |
|---|---|---|
| UI: *That token was not accepted* · API: `401` | The token sent is not the `API_TOKEN` in `.env`. | Paste the exact value; restart the stack after changing `.env`. |
| API: `503` *API_TOKEN is not configured…* | `API_TOKEN` is empty or shorter than 16 characters. | Generate one (Quick start, step 1) and `docker compose up -d`. |
| Red banner *Setup is not finished* · scans refused with `400` | A required key is missing. The message names it. | Set it in `.env` and `docker compose up -d` (or, for Apify, store it on the Secrets page). |
| *Apify rejected the API token (401)* | The Apify token is wrong or revoked. | Copy it again from the Apify console. |
| *Anthropic rejected the API key (401)* | The Anthropic key is wrong or revoked. | Create a new key; update `.env`. |
| *Anthropic rate limit or credit limit reached (429)* | The Anthropic account is out of credit or rate-limited. | Add credit (Console → Billing) or wait; the scan can be started again. |
| *Anthropic does not know model …(404)* | `AI_MODEL` names a model your key cannot use. | Fix `AI_MODEL` in `.env`. |
| *Apify could not process any page … 403* / *Request blocked* | The site refuses automated visitors. | Not every site can be scanned; try the company's page on its applicant-tracking system (Greenhouse, Lever, …) instead. |
| *The page loaded but contained no readable text* | The page needs a login, or shows nothing without interaction. | Use a page that lists the openings directly. |
| **Done**, but 0 jobs | The page loaded and Claude found no postings on it. | Check the URL in a browser; if the openings are on a following page or behind links, see [What gets collected](#what-gets-collected). |
| **Partial** | A limit was reached or a page failed; the target and the session list each reason. | Raise the limit named in the reason, or leave it — what was collected is kept. |
| `429` *The 24-hour … budget is used up* | A daily spending limit was reached. | Wait, or raise `DAILY_PAGE_BUDGET` / `DAILY_EXTRACTION_CALL_BUDGET`. |
| Scheduled scans do not start | Monitor shows why: scheduler not `ok`, a missing key, or a budget used up. | Follow the message shown there. |
| *An APIFY_TOKEN is stored … but cannot be decrypted* | `VAULT_SEED` changed since the token was saved. | Restore the old `VAULT_SEED`, or delete the secret and save it again. |
| Backend not `healthy`; log says *Invalid configuration* | A setting in `.env` has a value the app cannot use. | The log line names the setting and the problem. |
| Backend not `healthy`; log says *MongoDB … did not answer* | The database container is not running. | `docker compose up -d`; check `docker compose logs mongo`. |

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
│   │   ├── main.py             # FastAPI app: routes, startup, readiness
│   │   ├── config.py           # Every setting, with its default (reads .env)
│   │   ├── preflight.py        # "Is everything configured?" — and what to do if not
│   │   ├── security.py         # API token check on every route
│   │   ├── vault.py            # Encryption for the Secrets page
│   │   ├── scheduler.py        # Starts due scans; reports its own health
│   │   ├── database.py         # MongoDB connection and indexes
│   │   ├── scraping/
│   │   │   ├── service.py      # Starts, supervises and recovers scans (one path for all)
│   │   │   ├── pipeline.py     # One scan: fetch → read → validate → store
│   │   │   ├── crawl_plan.py   # Target types and page limits
│   │   │   ├── page_function.js# Runs inside the page on Apify
│   │   │   ├── apify_gateway.py# The only code that talks to Apify
│   │   │   ├── extraction.py   # Asking Claude; validating what comes back
│   │   │   ├── identity.py     # What makes two readings the same posting
│   │   │   ├── store.py        # One record per posting: upserts, history, inactive rule
│   │   │   └── budget.py       # 24-hour spending limits
│   │   ├── routes/             # targets, scraper, jobs, sessions, documents, monitor, agent_config, secrets
│   │   ├── claude_examples.py  # Anthropic SDK helpers (chat, streaming)
│   │   ├── analytics.py, error_tracker.py   # Request telemetry for the Monitor tab
│   ├── tests/                  # pytest suite (needs a MongoDB, see below)
│   ├── scripts/
│   │   ├── check_real_scrape.py        # One real scan, end to end (Quick start, step 4)
│   │   ├── check_regression_guards.py  # CI: known bugs must stay caught
│   │   └── start_test_mongo.sh         # The MongoDB the tests need
│   ├── Dockerfile
│   ├── requirements.in         # direct dependencies — edit this one
│   ├── requirements.txt        # generated lock: every package pinned with hashes
│   └── requirements-dev.txt    # generated lock: runtime + test tooling
├── frontend/
│   ├── src/
│   │   ├── App.tsx             # Shell: token gate, tabs, setup banner
│   │   ├── pages/              # Job Feed, URL Manager, Agent Config, Sessions, Documents, Monitor, Secrets
│   │   ├── components/         # TokenGate, ConfigBanner, ui/ primitives
│   │   └── lib/                # api.ts (authenticated fetch), utils.ts
│   ├── package.json, package-lock.json
│   ├── vite.config.ts          # Proxies /api/* → the backend
│   └── Dockerfile
├── scripts/
│   ├── backup.sh               # Database → one compressed file
│   └── restore.sh              # …and back
├── docs/                       # Decision records
├── .github/workflows/ci.yml    # CI: build, tests, regression guards, container startup
├── docker-compose.yml          # backend + frontend + mongo
├── .env.example                # Every setting, documented — copy to .env
└── README.md
```

---

## Tech stack

- **Frontend** — React 18, TypeScript, Vite, Tailwind CSS, shadcn-style UI primitives, Lucide icons, Inter Variable font
- **Backend** — FastAPI, Pydantic v2, Motor (async MongoDB driver), httpx, Anthropic SDK
- **Database** — MongoDB 7
- **AI** — Anthropic Claude via the official Anthropic Python SDK

---

## Development

Edit any file freely. The frontend hot-reloads; the backend auto-reloads on Python file changes (`docker-compose.yml` starts it with `--reload`; the image on its own does not).

Backend dependencies are locked. `backend/requirements.in` lists the direct dependencies; `requirements.txt` and `requirements-dev.txt` are generated from it with every transitive package pinned and hashed, and the image installs with `pip install --require-hashes`, so a build can never pick up a version nobody tested. To add or change a dependency, edit `requirements.in`, regenerate both locks (the exact [uv](https://docs.astral.sh/uv/) commands are at the top of that file), then:

```bash
docker compose up --build backend
```

### Running the backend tests

The suite runs against a real MongoDB and Python 3.12 (what the image uses):

```bash
backend/scripts/start_test_mongo.sh
cd backend
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements-dev.txt
.venv/bin/python -m playwright install chromium
.venv/bin/pytest
```

The first line starts MongoDB 7 in Docker on `127.0.0.1:27017` (and reuses it next time). Where
Docker Hub is unreachable or rate-limited it takes the same image from Amazon's public mirror.
Set `TEST_MONGO_URL` to use a different MongoDB. Each test creates and drops its own database.

The tests marked `ui` drive the production build of the frontend in a browser against the real backend (unlock, add a board, press Scan, see the postings). They need `npm ci && npm run build` in `frontend/` first and are skipped, visibly, when there is no build.

No test calls Apify or Anthropic. The scraping tests run the real Apify and Anthropic SDKs against local stand-ins (`backend/tests/fakes/`), and the tests marked `browser` execute the Web Scraper page function (`backend/app/scraping/page_function.js`) in a real Chromium against a fixture job board. `pytest -m "not browser"` skips those if you have no browser installed.

### Live run with real Claude (optional)

The tests in `backend/tests/live/` run the app against the **real Claude API** — on the
cheapest model, with local Chromium doing the fetching, so no Apify token is involved. One
rule runs through them: assertions decide pass or fail; Claude never fails a test. Where it
reviews a page, anything it does not clear goes on a list for a person to look at.

```bash
cd backend
JABTRACKER_ANTHROPIC_API_KEY=<your key> .venv/bin/python -m pytest tests/live
```

- Without a key, the tests that need Claude are skipped and say so; the rest — real job
  boards checked by the browser alone — still run. (`ANTHROPIC_API_KEY` is read too.)
- A run costs a few cents at the cheapest model's list price and stops itself after 250
  calls or $2. `LIVE_CLAUDE_MODEL` selects another model.
- Each run writes `backend/tests/live/runs/<time>/report.md`: results, every Claude call
  with its tokens and cost, the review list, and for each review exactly what Claude was
  shown plus a screenshot.
- Real boards are replayed from `backend/tests/live/captures/` (fetched earlier by the same
  browser and page function). Refresh them, on a machine that can reach the boards, with
  `python -m tests.live.capture_boards tests/live/captures`.
- `backend/tests/live/readings/` holds answers Claude Haiku gave to the app's own requests
  for those boards, recorded once and replayed through the parser and storage on every run —
  so the reading itself is covered even without a key (the API mechanics around it are not).
  What those readings showed, and what was changed because of them, is in
  [docs/test-reports/2026-11-15-haiku-assessment.md](docs/test-reports/2026-11-15-haiku-assessment.md).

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
