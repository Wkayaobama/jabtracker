# jabtracker — Datasette-pattern refactor + Document RAG

**Status:** approved design, ready for implementation plan
**Date:** 2026-06-09
**Author:** Anthony (driver), Claude Code (drafter)

---

## 1. Goal

Refactor the existing **HR Scout / jabtracker** scaffold (FastAPI + Mongo + React job-scraping app) into a vendor-independent, layered tool with a Datasette-style architecture and document-RAG support for interview packs.

Two PRs:

- **PR 1 — UT-ectomy.** Strip the Understand Tech (UT) coupling baked in by the Studio scaffold. End state: same API surface, same UI, talks directly to Anthropic.
- **PR 2 — Datasette-pattern refactor.** Introduce a framework-agnostic core (`JabTracker`), a six-hook plugin system (`pluggy`), a real CLI (Click) and a thin Web layer (FastAPI) that share that core, and document RAG via Pinecone Inference + Pinecone.

This document specifies both PRs.

---

## 2. Constraints & non-goals

### Constraints (hard)

- **Keep Docker** (`docker-compose.yml`) and **FastAPI** (the Web layer remains FastAPI).
- **Keep MongoDB** as the relational store. No swap to Postgres in this refactor.
- **Multi-user-ready data shape from day one.** Every Mongo doc and every Pinecone vector carries a `user_id`. No login screen yet; `user_id` defaults to `"default"` until middleware fills in a real value.
- **Cron cadence visible in the UI.** `cron_interval_minutes` and `cron_next_run` are first-class on `ScrapeTarget` and appear in the auto-rendered HTML table per target.
- **Ownership orientation.** Drop UT. Prefer self-hostable / swappable components where reasonable.

### Non-goals (deferred)

- **No custom React UI work in PR 2.** The existing `frontend/src/pages/*` stays parked but functional against the same `/api/*` prefixes. MVP ships with the Datasette-style auto-rendered HTML (server-side Jinja2 templates).
- **No richer "display list" / feed views.** Post-MVP.
- **No login / real multi-user auth.** Data shape is ready; middleware is a future change.
- **No site-specific job-board parsers** (Greenhouse / Lever / LinkedIn). Plugin hook is wired (`Parser.matches(url)`); only the catch-all `LLMParser` ships.
- **No replacement of the in-process asyncio cron loop.** Plugin hook (`register_scheduler`) is *not* introduced in this refactor.
- **No collection rename in Mongo.** Existing names (`scrape_targets`, `job_postings`, `agent_sessions`, `agent_config`, `documents`) stay. Python-side modules can carry cleaner names without migrating the store.

---

## 3. Locked decisions

| Decision | Choice | Rationale |
|---|---|---|
| Phasing | PR 1 (UT-out) then PR 2 (architecture) | Mechanical first, structural second; PR 1 gives a known-good baseline. |
| Scraping primitive | `shot-scraper` as CLI subprocess | Follows Simon Willison's pattern; handles JS-rendered job boards without us owning Playwright. |
| Generation provider (default) | Anthropic SDK direct | Drops the Studio proxy / UT key. |
| Embeddings (default) | Pinecone Inference (`multilingual-e5-large`, 1024d) | One vendor for the RAG stack. |
| Vector store (default) | Pinecone | User preference; familiarity. |
| Relational store | MongoDB (unchanged) | Working today; nothing forces a swap. |
| Plugin framework | `pluggy` | Same machinery Datasette uses. |
| Multi-user | data-shape ready, no login | `user_id` on every doc/vector. |
| Parser dispatch | `Parser.matches(url)` catch-all + future site-specific | Plugin-side decision, no central URL→parser map. |
| Pinecone user partition | **Namespace** = `user_id`; metadata = `{job_id, doc_id, ord}` | Cheap query scoping; trivial per-user deletion. |
| CLI framework | Click | Used by Datasette and shot-scraper. |
| Content negotiation | `Accept` header + `?_format=` query param | Same URL serves JSON, HTML, CSV. |
| Doc chunk text storage | **Mongo** (`db.doc_chunks`) is source of truth; Pinecone holds vectors keyed by `chunk_id` | Re-embedding to a different vector store is a Mongo scan, not a recovery problem. |
| Mongo collection names | **Unchanged** | Avoids a one-shot migration in PR 2; can revisit later. |

---

## 4. Architecture — the five layers

```
┌──────────────────────────────────────────────────────────────────┐
│ L4  Frontend                                                     │
│     React pages (parked) + Datasette-style HTML (auto-rendered)  │
└──────────────────────────────────────────────────────────────────┘
                             │  fetch /api/*
                             ▼
┌──────────────────────────────────────────────────────────────────┐
│ L3  Entry points  ── share one core ──                           │
│     CLI (Click)            │            Web (FastAPI / ASGI)     │
│     jabtracker scrape …    │            create_app(tracker)      │
└─────────────────┬──────────┴───────────┬─────────────────────────┘
                  │                      │
                  └────────────┬─────────┘
                               ▼
┌──────────────────────────────────────────────────────────────────┐
│ L2  Adapters (plugin hook surfaces — pluggy)                     │
│     Fetcher · Parser · AIProvider · EmbeddingProvider ·          │
│     VectorStore · Renderer                                       │
│     Defaults: ShotScraper · LLMParser · Anthropic ·              │
│               PineconeInference · Pinecone · {JSON,HTML,CSV}     │
└────────────────────────────┬─────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────┐
│ L1  Core domain  (framework-agnostic)                            │
│     class JabTracker — pure business logic, no HTTP/CLI          │
│     @dataclass JobPosting · ScrapeResult · DocChunk · UserScope  │
└────────────────────────────┬─────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────┐
│ L0  External services (we own no code here)                      │
│     MongoDB · Pinecone API · Anthropic API · shot-scraper bin    │
└──────────────────────────────────────────────────────────────────┘
```

### Two invariants (the whole point of the refactor)

1. **L1 imports nothing from L3 or L4.** `from jabtracker.core import JabTracker` works in a bare Python REPL with no FastAPI and no Click installed.
2. **Every L0 dependency hides behind an L2 plugin hook.** Swapping Anthropic for OpenAI is a config change, not a code change.

### Edge types between layers

| Edge | Example |
|---|---|
| `routes_to` | L4.DocumentsPage → L3.docs router |
| `delegates_to` | L3.web route → L1.JabTracker method |
| `uses_via_hook` | L1.JabTracker → L2.AIProvider (via pluggy) |
| `binds_to_impl` | L2.AIProvider hook → AnthropicProvider (default) |
| `talks_to` | L2.AnthropicProvider → L0.Anthropic API |

---

## 5. L1 — Core domain

**`jabtracker/core/types.py`** — dataclasses only, no behavior.

```python
Category = Literal["Engineering","Marketing","Sales","HR","Finance",
                   "Design","Operations","Product","Legal","Other"]

@dataclass(frozen=True)
class UserScope:
    user_id: str                              # "default" until login lands

@dataclass
class ScrapeTarget:
    id: str; user_id: str; url: str; name: str
    goal: str | None
    active: bool
    cron_enabled: bool
    cron_interval_minutes: int                # surfaced by auto-UI
    cron_next_run: datetime | None            # surfaced by auto-UI
    last_scraped_at: datetime | None
    status: Literal["idle","running","completed","error"]

@dataclass
class JobPosting:
    id: str; user_id: str; target_id: str
    title: str; company: str | None; location: str | None
    description: str | None; url: str | None
    salary_range: str | None; posted_at: str | None
    category: Category; tags: list[str]
    scraped_at: datetime

@dataclass
class ScrapeSession:
    id: str; user_id: str; target_id: str
    started_at: datetime; completed_at: datetime | None
    status: Literal["running","completed","error"]
    triggered_by: Literal["manual","cron"]
    prompt_used: str; jobs_found: int; new_jobs: int
    error: str | None

@dataclass
class ScrapeResult:
    session_id: str; target_id: str
    status: Literal["completed","error"]
    jobs: list[JobPosting]; new_count: int; error: str | None

@dataclass
class Document:
    id: str; user_id: str; job_id: str
    filename: str; media_type: str
    uploaded_at: datetime; n_chunks: int

@dataclass
class DocChunk:
    chunk_id: str; doc_id: str; job_id: str; user_id: str
    text: str; ord: int
    score: float | None = None                # populated by retrieval

@dataclass
class ChatMessage:
    role: Literal["user","assistant"]
    content: str

@dataclass
class JobFilter:
    target_id: str | None = None
    category: Category | None = None
    since: datetime | None = None
    text: str | None = None                   # lexical
    limit: int = 50
    skip: int = 0

@dataclass
class ParseHint:
    system_prompt: str
    domain_focus: list[str]
    target_goal: str
    max_tokens: int = 4096

@dataclass
class RawJob:                                  # parser output, pre-ID
    title: str
    company: str | None; location: str | None
    description: str | None; url: str | None
    salary_range: str | None; posted_at: str | None
    category: Category; tags: list[str]

@dataclass
class FetchResult:
    url: str; final_url: str
    status_code: int
    html: str; text: str
    fetched_at: datetime
```

**`jabtracker/core/tracker.py`** — single class, all business logic.

```python
class JabTracker:
    """All business logic. No HTTP, no CLI, no BSON leaks."""

    def __init__(self, config: Config, db: AsyncIOMotorDatabase,
                 plugins: PluginManager): ...

    @classmethod
    def from_config(cls, config: Config) -> "JabTracker":
        """Factory — the only place pluggy is wired."""

    # ── Targets ──
    async def list_targets(self, scope: UserScope) -> list[ScrapeTarget]: ...
    async def add_target(self, scope, *, url, name, goal=None,
                         cron_enabled=False, cron_interval_minutes=1440
                         ) -> ScrapeTarget: ...
    async def update_target(self, scope, target_id, patch: dict) -> ScrapeTarget: ...
    async def delete_target(self, scope, target_id) -> None: ...

    # ── Scrape ──
    async def scrape(self, scope, target_id,
                     *, triggered_by: Literal["manual","cron"]) -> ScrapeResult: ...
    async def list_sessions(self, scope, target_id=None, limit=50
                            ) -> list[ScrapeSession]: ...

    # ── Jobs ──
    async def list_jobs(self, scope, *, filters: JobFilter) -> list[JobPosting]: ...
    async def search_jobs(self, scope, query: str, limit=20) -> list[JobPosting]: ...

    # ── Docs (RAG) ──
    async def ingest_doc(self, scope, job_id, *, filename, content: bytes,
                         media_type: str) -> Document: ...
    async def list_docs(self, scope, job_id) -> list[Document]: ...
    async def search_docs(self, scope, job_id, query, k=5) -> list[DocChunk]: ...
    async def chat_with_docs(self, scope, job_id, *, history: list[ChatMessage],
                             message: str) -> ChatMessage: ...

    # ── Scheduler ──
    async def due_targets(self, now: datetime) -> AsyncIterator[ScrapeTarget]: ...

    # ── Introspection ──
    async def health(self) -> dict: ...
```

### L1 design notes

1. **Every method takes `UserScope`.** Today the entry layer (CLI default user, Web middleware) injects `UserScope(user_id="default")`. When auth arrives, middleware injects a real user. Core code never changes.
2. **No BSON / ObjectId leaks across the L1 boundary.** Inputs and outputs are dataclasses. A small `_to_dataclass(doc) / _to_doc(dc)` pair inside each method handles conversion. **No Repository abstraction yet** — Datasette puts SQL inline; we put Mongo inline. Add the abstraction the day we'd actually swap stores.
3. **`from_config()` is the only place `PluginManager` is wired.** Routes, CLI, scheduler all receive an already-built `JabTracker`.
4. **Async throughout.** Mongo (motor), Anthropic SDK, Pinecone SDK are all async. CLI commands wrap in `asyncio.run(...)`.

**`jabtracker/core/config.py`**:

```python
@dataclass
class Config:
    mongo_url: str = "mongodb://mongo:27017"
    mongo_db: str = "jabtracker"

    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-6"

    pinecone_api_key: str = ""
    pinecone_index: str = "jabtracker"
    pinecone_embed_model: str = "multilingual-e5-large"

    shot_scraper_bin: str = "shot-scraper"
    plugin_dirs: list[str] = field(default_factory=list)

    default_fetcher: str = "shot-scraper"
    default_ai_provider: str = "anthropic"
    default_embedding_provider: str = "pinecone-inference"
    default_vector_store: str = "pinecone"

    @classmethod
    def from_sources(cls, *, cli: dict | None = None,
                     config_file: Path | None = None) -> "Config":
        """Precedence (high → low):
          1. CLI flags
          2. Environment variables (MONGO_URL, PINECONE_API_KEY, ...)
          3. Config file (TOML / JSON / YAML)
          4. Built-in defaults
        """
```

`jabtracker config show` prints each field with its source — same trick Datasette uses for debuggability.

---

## 6. L2 — Plugin hooks (six surfaces)

**`jabtracker/plugins/spec.py`**:

```python
import pluggy
hookspec = pluggy.HookspecMarker("jabtracker")
hookimpl = pluggy.HookimplMarker("jabtracker")

class JabTrackerSpecs:
    @hookspec
    def register_fetcher(self, config) -> dict[str, Fetcher]: ...
    @hookspec
    def register_parser(self, config) -> dict[str, Parser]: ...
    @hookspec
    def register_ai_provider(self, config) -> dict[str, AIProvider]: ...
    @hookspec
    def register_embedding_provider(self, config) -> dict[str, EmbeddingProvider]: ...
    @hookspec
    def register_vector_store(self, config) -> dict[str, VectorStore]: ...
    @hookspec
    def register_renderer(self, config) -> dict[str, Renderer]: ...
```

Each hook returns `{name: instance}`. `PluginManager` merges contributions from all plugins; `Config.default_*` picks the active one (caller can override per call).

### The six ABCs (`jabtracker/plugins/abcs.py`)

```python
class Fetcher(ABC):
    async def fetch(self, url: str, *, timeout_s: int = 30) -> FetchResult: ...

class Parser(ABC):
    name: str
    def matches(self, url: str) -> bool: ...
    async def parse(self, fetch: FetchResult, *, hint: ParseHint) -> list[RawJob]: ...

class AIProvider(ABC):
    async def chat(self, *, system, history, message, model=None, max_tokens=1024) -> str: ...
    async def extract_structured(self, *, system, prompt, schema,
                                  model=None, max_tokens=4096) -> dict: ...

class EmbeddingProvider(ABC):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
    @property
    def dimension(self) -> int: ...

class VectorStore(ABC):
    async def upsert(self, chunks: list[DocChunk], vectors: list[list[float]]) -> None: ...
    async def search(self, *, vector, k, filter: dict) -> list[DocChunk]: ...
    async def delete_doc(self, doc_id: str) -> None: ...

class Renderer(ABC):
    media_type: str           # e.g. "application/json"
    extension: str            # e.g. "json"
    def render(self, data, *, context=None) -> bytes: ...
```

### The six default implementations

| Plugin | Class | Implementation notes |
|---|---|---|
| `ShotScraperFetcher` | `Fetcher` | `asyncio.create_subprocess_exec("shot-scraper","html",url,"--wait","1000")`. Pipes stdout. Strips `<script>/<style>` into `text`. Falls back to `httpx` if binary missing (dev/test). |
| `LLMParser` | `Parser` | `matches → True` (catch-all). Calls `ai_provider.extract_structured(...)` with the existing job schema. Reads `hint.system_prompt + hint.domain_focus + hint.target_goal` to compose the LLM system prompt — does **not** read `agent_config` directly; `JabTracker.scrape()` builds the `ParseHint` upstream. |
| `AnthropicProvider` | `AIProvider` | `AsyncAnthropic(api_key=config.anthropic_api_key)`. **No whitelabel prelude.** **No `increment_prompt()`.** |
| `PineconeInferenceEmbedding` | `EmbeddingProvider` | `pc.inference.embed(model=config.pinecone_embed_model, inputs=texts)`. `dimension` from model (multilingual-e5-large → 1024). |
| `PineconeStore` | `VectorStore` | One index `config.pinecone_index`. **Vector ID = `chunk_id`**. **Namespace = `user_id`**. **Metadata = `{job_id, doc_id, ord}`** for `filter` on `search`. Chunk text is *not* stored in metadata (40 KB Pinecone limit + duplication); it's fetched from `db.doc_chunks` by `chunk_id` after retrieval. `delete_doc` uses metadata filter delete. |
| `JSONRenderer` / `HTMLTableRenderer` / `CSVRenderer` | `Renderer` | HTML renderer = Jinja2 template per dataclass type; auto-introspects fields; humanizes `cron_interval_minutes` → `"every 6h"`, `cron_next_run` → `"in 12 min"`. |

### `PluginManager` (`jabtracker/plugins/manager.py`)

```python
class PluginManager:
    def __init__(self, config: Config):
        self.pm = pluggy.PluginManager("jabtracker")
        self.pm.add_hookspecs(JabTrackerSpecs)
        self._load_builtins()                          # always loaded
        self._load_external(config.plugin_dirs)        # entry_points("jabtracker") too
        self._materialize(config)

    def fetcher(self, name=None) -> Fetcher: ...
    def parser_for(self, url: str) -> Parser: ...      # first matches(url) wins
    def ai_provider(self, name=None) -> AIProvider: ...
    def embedding_provider(self, name=None) -> EmbeddingProvider: ...
    def vector_store(self, name=None) -> VectorStore: ...
    def renderer(self, *, media_type=None, extension=None) -> Renderer: ...
```

External plugins ship as installable packages with a `jabtracker` entry point in their `pyproject.toml`; the manager picks them up automatically.

---

## 7. L3 — Entry points (CLI + Web)

The win: every command runnable via CLI is also reachable via HTTP, and vice versa. Both rails go through `JabTracker`.

### CLI tree (`jabtracker/cli/`, Click)

```
jabtracker
├── serve                                  ── wraps uvicorn (host, port, --reload)
│
├── get  <path>  --format json|html|csv|table   ── Datasette-style in-process ASGI fetch
│
├── scrape  <target_id_or_url>  --format
├── targets
│   ├── list                                  --format
│   ├── add     --url --name --cron-interval-minutes --goal
│   ├── update  <id>  --field=value ...
│   └── delete  <id>
├── jobs
│   ├── list    --target-id --category --since  --format
│   └── search  <query>  --limit  --format
├── docs
│   ├── upload  <job_id>  <file>
│   ├── list    <job_id>                       --format
│   ├── search  <job_id>  <query>  --k         --format
│   └── chat    <job_id>                       ── interactive REPL over chat_with_docs
├── sessions    list  --target-id              --format
│
├── config
│   ├── show                                   ── prints resolved config with source per field
│   └── path                                   ── prints which file was loaded
└── plugins
    ├── list
    └── info  <name>
```

Every non-`serve` command builds a `JabTracker` from `Config`, calls one method, hands the result to a `Renderer`, prints. No live server.

### Web (`jabtracker/web/__init__.py`)

```python
def create_app(tracker: JabTracker, *, scheduler: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sched = (asyncio.create_task(scheduler_loop(tracker)) if scheduler else None)
        try:
            yield
        finally:
            if sched:
                sched.cancel()
                with suppress(asyncio.CancelledError):
                    await sched

    app = FastAPI(title="jabtracker", lifespan=lifespan,
                  openapi_url="/api/openapi.json", docs_url="/api/docs")
    app.state.tracker = tracker

    app.add_middleware(UserScopeMiddleware)            # request.state.scope = UserScope("default")
    app.add_middleware(ContentNegotiationMiddleware)   # request.state.renderer = <Renderer>
    app.add_middleware(ErrorTrackerMiddleware)         # preserved from current scaffold

    for r in (targets, scraper, jobs, sessions, docs, scraper_config, monitor):
        app.include_router(r.router)
    return app
```

Routes are **thin** delegates. Example:

```python
@router.get("")
async def list_targets(request: Request) -> list[ScrapeTarget]:
    return await request.app.state.tracker.list_targets(request.state.scope)
```

The `ContentNegotiationMiddleware` picks a renderer based on `?_format=` first, then `Accept` header, then config default. The route returns dataclasses; the middleware serializes.

### Route surface (MVP)

| Route | `JabTracker` method | Auto-HTML view |
|---|---|---|
| `GET /api/targets` | `list_targets` | Table w/ cron column |
| `POST /api/targets` | `add_target` | Form-success page |
| `PATCH /api/targets/{id}` | `update_target` | Form-success page |
| `DELETE /api/targets/{id}` | `delete_target` | Confirmation |
| `POST /api/targets/{id}/scrape` | `scrape(triggered_by="manual")` | Redirect to sessions |
| `GET /api/sessions` | `list_sessions` | Table |
| `GET /api/jobs` | `list_jobs` | Table |
| `GET /api/jobs/search?q=...` | `search_jobs` | Table |
| `POST /api/jobs/{id}/docs` | `ingest_doc` | Upload-success page |
| `GET /api/jobs/{id}/docs` | `list_docs` | Table |
| `GET /api/jobs/{id}/docs/search?q=...&k=5` | `search_docs` | Table of chunks |
| `POST /api/jobs/{id}/docs/chat` | `chat_with_docs` | Plain text reply |
| `GET /api/health` | `health` | JSON only |

### `jabtracker get` — synthetic HTTP via the same app

```python
@click.command("get")
@click.argument("path")
@click.option("--format", "fmt",
              type=click.Choice(["json","html","csv","table"]), default="table")
@click.pass_context
def cmd_get(ctx, path, fmt):
    tracker = JabTracker.from_config(ctx.obj.config)
    app = create_app(tracker, scheduler=False)         # skip cron in CLI invocations
    accept = {"json":"application/json","html":"text/html",
              "csv":"text/csv","table":"text/plain"}[fmt]

    async def _run():
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://app") as c:
            r = await c.get(path, headers={"Accept": accept})
            sys.stdout.buffer.write(r.content + b"\n")

    asyncio.run(_run())
```

`httpx.ASGITransport` pumps requests through the app in-process — same routing, same middleware, no network socket.

### Cron scheduler (`jabtracker/web/scheduler.py`)

```python
TICK_SECONDS = 60

async def scheduler_loop(tracker: JabTracker) -> None:
    while True:
        try:
            now = datetime.utcnow()
            async for target in tracker.due_targets(now):  # core reserves slot atomically
                asyncio.create_task(
                    tracker.scrape(UserScope(user_id=target.user_id),
                                   target.id, triggered_by="cron")
                )
        except asyncio.CancelledError:
            return
        except Exception as e:
            log.error("scheduler tick: %s", e)
        await asyncio.sleep(TICK_SECONDS)
```

Scheduler hits the *same* `tracker.scrape()` route handlers call. No `_do_scrape(db,...)` duplicate path.

---

## 8. File / directory layout (target state after PR 2)

```
backend/
├── jabtracker/                          ← NEW package, PR 2
│   ├── core/
│   │   ├── types.py                     ← all dataclasses
│   │   ├── tracker.py                   ← JabTracker
│   │   └── config.py                    ← Config + from_sources()
│   ├── plugins/
│   │   ├── spec.py                      ← pluggy hookspecs + hookimpl
│   │   ├── abcs.py                      ← the six ABCs
│   │   ├── manager.py                   ← PluginManager
│   │   └── builtins/
│   │       ├── fetcher_shotscraper.py
│   │       ├── parser_llm.py
│   │       ├── ai_anthropic.py
│   │       ├── embed_pinecone.py
│   │       ├── vector_pinecone.py
│   │       └── renderers.py
│   ├── web/
│   │   ├── __init__.py                  ← create_app(tracker); exports `app` for uvicorn
│   │   ├── middleware.py
│   │   ├── scheduler.py
│   │   ├── templates/                   ← Jinja2 (HTMLTableRenderer)
│   │   │   ├── base.html
│   │   │   ├── targets.html             ← columns: name, url, cron, next_run, status
│   │   │   ├── jobs.html
│   │   │   ├── sessions.html
│   │   │   └── docs.html
│   │   └── routes/
│   │       ├── targets.py  scraper.py  jobs.py  sessions.py
│   │       ├── docs.py  scraper_config.py  monitor.py
│   └── cli/
│       ├── __init__.py                  ← click group `jabtracker`
│       ├── context.py
│       └── commands/
│           ├── serve.py  get.py  scrape.py
│           ├── targets.py  jobs.py  docs.py  sessions.py
│           └── config.py  plugins.py
│
├── app/                                  ← DELETED at the end of PR 2
├── tests/                                ← NEW in PR 2
│   ├── core/
│   ├── plugins/
│   ├── web/
│   └── cli/
├── pyproject.toml                        ← NEW: [project.scripts] jabtracker = "jabtracker.cli:cli"
├── requirements.txt
└── Dockerfile
```

`uvicorn jabtracker.web:app` for prod. `jabtracker serve` for dev. The Dockerfile `CMD` flips to `jabtracker serve --host 0.0.0.0 --port 8000`.

---

## 9. End-to-end traces

### Trace A — "Ask a question about an uploaded interview doc" (RAG chat)

```
[L4] Browser → POST /api/jobs/abc/docs/chat
              Accept: application/json
              {"history":[...], "message":"What benefits are mentioned?"}
        ↓
[L3] web/routes/docs.py → docs_router.chat()
        scope = request.state.scope                 (UserScope("default"))
        tracker = request.app.state.tracker
        return await tracker.chat_with_docs(scope, "abc", history, message)
        ↓
[L1] core/tracker.py → JabTracker.chat_with_docs
        embedder = plugins.embedding_provider()
        [qv] = await embedder.embed([message])
        ↓
[L2] embed_pinecone.py → PineconeInferenceEmbedding.embed
        pc.inference.embed(model="multilingual-e5-large", inputs=[message])
        ↓
[L0] Pinecone Inference → vec(1024)
        ↑
[L1] continued:
        store = plugins.vector_store()
        hits = await store.search(vec=qv, k=5, filter={"job_id":"abc"})
        ↓
[L2] vector_pinecone.py → PineconeStore.search
        index.query(vector=qv, namespace=scope.user_id,
                    filter={"job_id":"abc"}, top_k=5)
        ↓
[L0] Pinecone Index → 5 matches  [{id=chunk_id, score, metadata:{job_id,doc_id,ord}}, ...]
        ↑
[L2] db.doc_chunks.find({chunk_id: {$in: ids}})  → fetches text per chunk
     reconstructs DocChunk(chunk_id, doc_id, job_id, user_id, text, ord, score)
        ↑
[L1] continued:
        context = "\n---\n".join(c.text for c in hits)
        system = ANSWER_SYSTEM_TEMPLATE.format(context=context)
        ai = plugins.ai_provider()
        reply = await ai.chat(system=system, history=history, message=message)
        ↓
[L2] ai_anthropic.py → AnthropicProvider.chat
        client.messages.create(model, system, messages=[*history, {user:msg}])
        ↓
[L0] Anthropic API → reply text
        ↑
[L1] returns ChatMessage("assistant", reply)
        ↑
[L3] ContentNegotiationMiddleware → JSONRenderer.render(msg)
        ↑
[L4] Browser receives {"role":"assistant","content":"..."}
```

### Trace B — "Scrape this URL now" (manual scrape)

```
Browser POST /api/targets/abc/scrape
   ↓ [L3] scraper_router.run_target
   ↓ [L1] tracker.scrape(scope, "abc", triggered_by="manual")
        load target; build ParseHint from agent_config
        open ScrapeSession in Mongo
        fetcher = plugins.fetcher()                  [ShotScraperFetcher]
        fetch = await fetcher.fetch(target.url)
             [L2] subprocess.exec(shot-scraper html ...)
             [L0] Chromium renders the page
        parser = plugins.parser_for(target.url)      [LLMParser]
        raw_jobs = await parser.parse(fetch, hint=...)
             [L2] ai_provider.extract_structured(prompt, schema)
             [L0] Anthropic API → structured JSON
        for raw in raw_jobs: dedupe + insert JobPosting in Mongo
        close ScrapeSession; update target.status
   ↑ ScrapeResult
   ↑ [L3] JSONRenderer
   ↑ Browser
```

### Trace C — "Ingest a PDF for this job"

```
Browser → POST /api/jobs/abc/docs   (multipart)
   ↓ [L3] docs_router.upload
   ↓ [L1] tracker.ingest_doc(scope, "abc", filename, content, media_type)
        extract text  (PyMuPDF for PDF, decode for txt/md)
        chunks = chunk_text(text, size=1000, overlap=200)
        embedder = plugins.embedding_provider()
        vectors = await embedder.embed([c.text for c in chunks])
        store = plugins.vector_store()
        await store.upsert(chunks, vectors)        # ns=user_id, md={job_id,doc_id,ord}
        write db.documents + db.doc_chunks         # chunk text source-of-truth in Mongo
   ↑ Document
   ↑ [L3] JSONRenderer / redirect
   ↑ Browser
```

---

## 10. PR 1 — UT-ectomy (mechanical, no architecture change)

| File | Action |
|---|---|
| `backend/app/config.py` | Drop `ut_api_key`, `ut_llm_base_url`. Keep `ai_model`, `mongo_*`. Add `anthropic_api_key` (required). |
| `backend/app/claude_examples.py` | Drop `_IDENTITY_PRELUDE`, `_with_identity()`, dual-mode `get_client()`. Becomes plain `AsyncAnthropic(api_key=settings.anthropic_api_key)`. Drop every `await increment_prompt()` call site. |
| `backend/app/ut_api_v3.py` | **Delete** (~725 LOC, dead code). |
| `backend/app/ut_usage.py` | **Delete** (~235 LOC). |
| `backend/requirements.txt` | No additions. |
| `.env.example` | Strip `UT_*`, `UNDERSTAND_API_URL`. Add `ANTHROPIC_API_KEY` as required. |
| `frontend/src/main.tsx` | Remove `<BuiltWithBadge />` mount. |
| `frontend/src/BuiltWithBadge.tsx` | **Delete**. |
| `frontend/src/assets/ut-logo.svg` | **Delete**. |
| `README.md` | Strip the UT mode sections; keep Docker + Anthropic setup only. |

**Net effect:** UI unchanged, API unchanged, behavior unchanged. ~960 LOC removed, zero added. Smoke test: an existing target scrape still works end-to-end.

---

## 11. PR 2 — Datasette-pattern refactor + Document RAG

### What gets created
- `backend/jabtracker/core/*` — dataclasses, `JabTracker`, `Config.from_sources`.
- `backend/jabtracker/plugins/*` — hookspec, ABCs, `PluginManager`, six builtin plugins.
- `backend/jabtracker/web/*` — `create_app(tracker)`, middleware, scheduler, Jinja2 templates, routes.
- `backend/jabtracker/cli/*` — Click group + all subcommands.
- `backend/tests/*` — pytest tree (`core/`, `plugins/`, `web/`, `cli/`).
- `backend/pyproject.toml` — installs the `jabtracker` script entry point.

### What gets changed
- `backend/requirements.txt`: add `pluggy`, `click`, `jinja2`, `pinecone`, `pymupdf`, `humanize`.
- `backend/Dockerfile`:
  - `CMD` → `jabtracker serve --host 0.0.0.0 --port 8000`
  - install `shot-scraper`; run `playwright install chromium` (one-time during image build)
- `docker-compose.yml`: add `PINECONE_API_KEY`, `PINECONE_INDEX` env vars; no new services (Pinecone is hosted).
- `frontend/`: **unchanged**. Existing pages keep working against the same `/api/*` prefixes (parked but functional).

### What gets deleted
- `backend/app/` — entire tree, once `uvicorn jabtracker.web:app` is verified end-to-end.

### Mongo collections (final state)

| Collection | Status | Notes |
|---|---|---|
| `scrape_targets` | Unchanged | Cron + status fields used as-is. |
| `job_postings` | Unchanged | Index by `target_id`, `category`, `scraped_at`, text(`title`,`company`). |
| `agent_sessions` | Unchanged | Renamed *in Python* to `ScrapeSession`; collection name kept. |
| `agent_config` | Unchanged | Python route module is `scraper_config`; collection name kept. |
| `documents` | Reshaped | New fields: `user_id`, `job_id`, `n_chunks`. Existing rows backfill `user_id="default"`. |
| `doc_chunks` | **New** | `{chunk_id, doc_id, job_id, user_id, text, ord}`. Indexed on `doc_id`, `job_id`. |

**Backfill script** (one-shot, idempotent): adds `user_id="default"` to existing `documents` rows.

### Pinecone setup (one-time, manual)

- Create index `jabtracker` (or whatever `Config.pinecone_index` resolves to).
- Dimension: 1024 (for `multilingual-e5-large`).
- Metric: cosine.
- Documented in `README.md` under "First-time setup."

---

## 12. Testing strategy

| Layer | Test type | Tooling |
|---|---|---|
| L1 core | Unit tests with mocked plugins | `pytest`, `pytest-asyncio`, in-memory mock implementations of the six ABCs. |
| L2 builtin plugins | Contract tests + integration tests | Contract: every concrete plugin runs the same ABC-conformance suite. Integration: Pinecone uses a test index; Anthropic gated by env. |
| L3 web | Route tests | `httpx.ASGITransport` + `AsyncClient` — same machinery `jabtracker get` uses. |
| L3 CLI | Command tests | `click.testing.CliRunner`. |

**Smoke test for PR 1:** existing target scrape end-to-end with `ANTHROPIC_API_KEY` set. Job rows appear in Mongo, session row written, no UT API calls observed in logs.

**Smoke test for PR 2:**
1. `jabtracker serve` → `curl http://localhost:8000/api/targets` returns JSON.
2. `jabtracker get /api/targets` returns the same data as a table.
3. `jabtracker scrape <existing target id>` produces a `ScrapeSession`.
4. `jabtracker docs upload <job_id> ./sample.pdf` → `db.doc_chunks` populated; Pinecone index populated.
5. `jabtracker docs chat <job_id>` answers a question with at least one document context cite.

---

## 13. Open items deferred to the implementation plan

The implementation plan (next step) will sequence:

1. **PR 1 ordering** — file-by-file edit order; smoke test gates.
2. **PR 2 ordering** — recommended slice order (core first, plugins, web, CLI; or vertical slices through one feature first); per-slice acceptance tests.
3. **Mongo backfill script** placement and execution gate.
4. **Pinecone index provisioning** — README documentation + a `jabtracker config pinecone-init` helper command (or not; decide in plan).
5. **Chunker parameters** — default 1000 chars / 200 overlap; surface as `Config` or hardcoded.
6. **Concrete `Renderer` template details** — column ordering and humanization per dataclass type.
7. **Test data fixtures** — minimal Mongo seed for tests.

These are sequencing / parameter decisions, not design decisions. The plan settles them.

---

## 14. Deferred work (future)

- Custom React UI replacement of the existing 6 pages.
- Richer "display list" / feed view of jobs.
- Real auth + multi-user (login screen, session store, per-user permissions).
- Site-specific job-board parsers (Greenhouse / Lever / LinkedIn).
- Richer scheduler (APScheduler / Celery) behind a `register_scheduler` hook.
- Mongo collection rename (`scrape_targets` → `targets`, etc.) with a migration script.
- Hybrid retrieval (lexical + vector + reranking) in `tracker.search_docs`.
- Plugin hooks beyond the initial six: quality-check (currently inline in `monitor.py`), telemetry sink, auth provider.

---

## 15. Glossary

| Term | Meaning |
|---|---|
| **L0–L4** | The five architectural layers (External / Core / Adapters / Entry / Frontend). |
| **JabTracker** | The L1 class holding all business logic. |
| **pluggy** | Plugin framework Datasette uses; same hook system here. |
| **shot-scraper** | Simon Willison's Playwright-backed CLI for fetching rendered HTML. |
| **Pinecone namespace** | Logical partition inside a Pinecone index; we use one namespace per `user_id`. |
| **Pinecone Inference** | Pinecone's embedding API; eliminates a separate embedding-provider relationship. |
| **`UserScope`** | The threaded auth identity (`user_id` for now). Filled by middleware (web) or CLI default (CLI). |
| **`?_format=`** | URL query param overriding `Accept` header for renderer selection (Datasette convention). |
| **Auto-rendered HTML** | Server-side Jinja2 templates per dataclass type, picked by the HTML renderer. |
