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
2. From the repo root:

```bash
docker compose up --build
```

The app starts on:

- **Frontend:** [http://localhost:5173](http://localhost:5173) (configurable via `FRONTEND_PORT`)
- **Backend:** [http://localhost:8000](http://localhost:8000) (configurable via `BACKEND_PORT`)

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
| `ANTHROPIC_API_KEY` | Direct Anthropic API key. Get one at [console.anthropic.com](https://console.anthropic.com/). | **Yes** |
| `AI_MODEL` | Default model for chat / extraction calls. | No (defaults to `claude-sonnet-4-6`) |
| `FRONTEND_PORT` | Host port the frontend binds to. | No (defaults to `5173`) |
| `BACKEND_PORT` | Host port the backend binds to. | No (defaults to `8000`) |

The app talks directly to `api.anthropic.com` — there is no LLM gateway, no proxy.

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
│   │   └── routes/             # jobs, targets, sessions, scraper, documents, monitor, agent_config
│   ├── Dockerfile
│   └── requirements.txt        # fastapi, uvicorn, motor, pydantic-settings, anthropic, httpx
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

Edit any file freely. The frontend hot-reloads; the backend auto-reloads on Python file changes. Backend dependency changes (new entries in `requirements.txt`) require:

```bash
docker compose up --build backend
```

Frontend dependency changes (new entries in `package.json`):

```bash
docker compose up --build frontend
```

For AI features, read `backend/app/claude_examples.py` — working snippets for chat, streaming, vision, tool use, and structured JSON extraction through the Anthropic SDK.

---

## License

This repo ships with a **placeholder `LICENSE` file**. Pick the license that fits how you want others to use your code, then replace `LICENSE` with the chosen license's full text.

Common choices:

- **[MIT](https://opensource.org/licenses/MIT)** — most permissive; anyone can use, modify, distribute (with attribution).
- **[Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0)** — permissive like MIT plus an explicit patent grant.
- **[GPL-3.0](https://www.gnu.org/licenses/gpl-3.0.en.html)** — copyleft; derivatives must also be open-source under GPL.
- **Proprietary** — write your own terms; the code stays yours.
