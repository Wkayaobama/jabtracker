"""A small job board served over HTTP, used as the scraping fixture.

The postings are defined once (``JOBS``) and rendered into HTML, so a test
can compare what the pipeline stored against the same definitions.

Every page also carries text a correct scraper must *not* pick up: a hidden
element and an inline script that both mention a decoy posting.
"""
from __future__ import annotations

import html
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class Job:
    id: str
    title: str
    company: str
    location: str
    salary: str
    posted: str
    summary: str
    tags: tuple[str, ...]
    category: str


JOBS: tuple[Job, ...] = (
    Job("1001", "Senior Backend Engineer", "Acme Corp", "Berlin, Germany",
        "€80k–€100k", "2026-11-01", "Build and run payment APIs in Python.",
        ("Python", "PostgreSQL"), "Engineering"),
    Job("1002", "Product Designer", "Acme Corp", "Remote (EU)",
        "€60k–€75k", "2026-11-03", "Own the design of the merchant dashboard.",
        ("Figma", "Design Systems"), "Design"),
    Job("1003", "Account Executive", "Globex", "Paris, France",
        "€55k + commission", "2026-10-28", "Close mid-market deals across France.",
        ("SaaS Sales",), "Sales"),
    Job("1004", "Site Reliability Engineer", "Initech", "Austin, TX",
        "$140k–$165k", "2026-11-05", "Keep the fleet healthy and observable.",
        ("Kubernetes", "Terraform", "Go"), "Engineering"),
)

DECOY_HIDDEN = "Hidden Decoy Engineer"
DECOY_SCRIPT = "Script Decoy Engineer"


def _card(job: Job) -> str:
    e = html.escape
    return f"""
    <article class="job" data-job-id="{job.id}">
      <h3><a href="/jobs/{job.id}">{e(job.title)}</a></h3>
      <p class="meta">{e(job.company)} | {e(job.location)} | {e(job.salary)} | Posted {job.posted}</p>
      <p class="summary">{e(job.summary)}</p>
      <p class="tags">{e(", ".join(job.tags))}</p>
    </article>"""


def _page(title: str, body: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{html.escape(title)}</title>
  <style>.sr-only {{ display: none }}</style>
  <script>window.tracking = {{ campaign: "{DECOY_SCRIPT} | Decoy Inc | Nowhere | $1 | Posted 2026-01-01" }};</script>
</head>
<body>
  <nav><a href="/">Home</a> <a href="/about">About us</a></nav>
  <div class="sr-only">{DECOY_HIDDEN} | Decoy Inc | Nowhere | $1 | Posted 2026-01-01</div>
  <main>
{body}
  </main>
  <footer><a href="/privacy">Privacy</a></footer>
</body>
</html>"""


class JobBoard:
    """Renders the fixture pages. Subclass or set attributes to vary a test."""

    def __init__(self, jobs: tuple[Job, ...] = JOBS) -> None:
        self.jobs = jobs
        self.hits: list[str] = []

    def respond(self, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
        if path == "/careers":
            cards = "".join(_card(job) for job in self.jobs)
            return 200, _page("Careers", f"<h1>Open positions</h1>{cards}")
        if path == "/no-openings":
            return 200, _page("Careers", "<h1>Open positions</h1><p>No openings right now.</p>")
        if path == "/blank":
            return 200, "<!doctype html><html><head><title></title></head><body></body></html>"
        if path == "/forbidden":
            return 403, _page("Forbidden", "<h1>Access denied</h1>")
        if path == "/missing":
            return 404, _page("Not found", "<h1>Page not found</h1>")
        return 404, _page("Not found", "<h1>Page not found</h1>")


class JobSiteServer:
    """Serves a JobBoard on 127.0.0.1 from a background thread."""

    def __init__(self, board: JobBoard | None = None) -> None:
        self.board = board or JobBoard()
        board_ref = self.board

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 (http.server API)
                parts = urlsplit(self.path)
                board_ref.hits.append(self.path)
                status, body = board_ref.respond(parts.path, parse_qs(parts.query))
                payload = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):  # keep test output quiet
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def start(self) -> "JobSiteServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
