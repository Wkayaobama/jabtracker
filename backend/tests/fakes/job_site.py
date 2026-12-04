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

# A larger board, listed four to a page at /jobs?page=N, each posting with its
# own page at /jobs/<id>.
_BOARD_ROLES = (
    ("Staff Platform Engineer", "Engineering", ("Kubernetes", "Go")),
    ("Senior Data Engineer", "Engineering", ("Spark", "Airflow")),
    ("Frontend Engineer", "Engineering", ("React", "TypeScript")),
    ("Brand Designer", "Design", ("Illustration",)),
    ("Enterprise Account Executive", "Sales", ("Negotiation",)),
    ("Sales Development Representative", "Sales", ("Outbound",)),
    ("Security Engineer", "Engineering", ("AppSec", "Python")),
    ("Machine Learning Engineer", "Engineering", ("PyTorch",)),
    ("UX Designer", "Design", ("Research", "Figma")),
    ("Mobile Engineer", "Engineering", ("Swift", "Kotlin")),
    ("QA Engineer", "Engineering", ("Playwright",)),
    ("Solutions Engineer", "Engineering", ("APIs", "SQL")),
)
BOARD_JOBS: tuple[Job, ...] = tuple(
    Job(
        id=str(2001 + index),
        title=title,
        company="Northwind",
        location=("Lisbon, Portugal", "Remote (EU)", "Dublin, Ireland")[index % 3],
        salary=f"€{60 + index * 3}k–€{75 + index * 3}k",
        posted=f"2026-11-{index + 1:02d}",
        summary=f"Join the {title.lower()} team at Northwind.",
        tags=tags,
        category=category,
    )
    for index, (title, category, tags) in enumerate(_BOARD_ROLES)
)
BOARD_PAGE_SIZE = 4

# One very long page: enough postings that its text is several times the old
# 12,000-character cut-off and needs more than one extraction request.
LONG_JOBS: tuple[Job, ...] = tuple(
    Job(
        id=str(5000 + index),
        title=f"Support Engineer {index:03d}",
        company="Longboard Ltd",
        location=f"Office {index:03d}, Remote",
        salary=f"€{40 + index % 30}k",
        posted="2026-11-10",
        summary=f"Help customer cohort {index:03d} succeed with the product every single day.",
        tags=("Support", f"Tier{index % 3 + 1}"),
        category="Engineering",
    )
    for index in range(1, 161)
)


def full_description(job: Job) -> str:
    """The long text only the posting's own page has."""
    return (
        f"{job.summary} As {job.title} at {job.company} you will own outcomes end to "
        f"end, work closely with a small senior team, and be based in {job.location}. "
        f"We offer {job.salary}, a learning budget, and real flexibility. "
        f"Reference {job.id}."
    )


# A board whose backend is broken: it renders template and placeholder text
# where the postings should be. Every structural check still passes.
PLACEHOLDER_JOBS: tuple[Job, ...] = (
    Job("9001", "undefined", "null", "{{location}}", "NaN", "1970-01-01", "Lorem ipsum dolor sit amet.", ("TODO",), "Other"),
    Job("9002", "Lorem ipsum dolor", "TODO", "test", "$0", "1970-01-01", "Lorem ipsum dolor sit amet.", ("test",), "Other"),
    Job("9003", "{{job.title}}", "{{company}}", "undefined", "undefined", "1970-01-01", "undefined", ("undefined",), "Other"),
)

# One entry per way a site can lay out the text of a link: name -> (HTML with
# {href} for the link's address, the lines of text the link must read as, with
# {n} for its number). The number stands at the end of the link's first line
# and, when there are more lines, once more behind the link.
LINK_LAYOUTS: dict[str, tuple[str, list[str]]] = {
    # A whole row is one link — the three most common applicant tracking systems:
    "row-of-paragraphs": (          # Greenhouse
        '<a href="{href}"><p>Director, Support</p><p>Bangalore, India</p></a>',
        ["Director, Support [L{n}]", "Bangalore, India", "[L{n}]"],
    ),
    "row-with-heading": (           # Ashby
        '<a href="{href}"><div><h3>Account Executive</h3><div><p>GTM • Singapore • Full time</p></div></div></a>',
        ["Account Executive [L{n}]", "GTM • Singapore • Full time", "[L{n}]"],
    ),
    "row-with-apply-button": (      # Lever: a button and the row share one address
        '<div><a href="{href}">Apply</a></div>'
        '<a href="{href}"><h5>Business Partner</h5><div><span>ON-SITE — FULL-TIME</span><span>LONDON</span></div></a>',
        ["Apply [L{n}]", "Business Partner [L{n}]", "ON-SITE — FULL-TIMELONDON", "[L{n}]"],
    ),
    # Other ways a link's text gets more than one line:
    "line-break": ('<a href="{href}">Data Analyst<br>Remote</a>', ["Data Analyst [L{n}]", "Remote [L{n}]"]),
    "text-then-block": (
        '<a href="{href}">Field Engineer<div>Paris</div></a>',
        ["Field Engineer [L{n}]", "Paris", "[L{n}]"],
    ),
    "flex-row": (
        '<a href="{href}" style="display: flex; gap: 1em"><span>Office Manager</span><span>Oslo</span></a>',
        ["Office Manager [L{n}]", "Oslo", "[L{n}]"],
    ),
    "preformatted": (
        '<a href="{href}" style="white-space: pre-line">Tax Accountant\nMadrid</a>',
        ["Tax Accountant [L{n}]", "Madrid [L{n}]"],
    ),
    "display-contents": (           # an element without a box of its own does not end the line
        '<a href="{href}"><span style="display: contents">Brand</span> <span>Writer</span><div>Wien</div></a>',
        ["Brand Writer [L{n}]", "Wien", "[L{n}]"],
    ),
    "inline-blocks": (              # inline-level boxes stay on the line
        '<a href="{href}"><span style="display: inline-block">Support Lead</span> '
        '<span style="display: inline-block">Remote</span><div>Kyiv</div></a>',
        ["Support Lead Remote [L{n}]", "Kyiv", "[L{n}]"],
    ),
    "hidden-block-in-the-line": (   # nor does an element that is not displayed end it
        '<a href="{href}">Night<div style="display: none">Hidden shift</div> Auditor<div>Riga</div></a>',
        ["Night Auditor [L{n}]", "Riga", "[L{n}]"],
    ),
    # Text in the link that is not rendered must not be taken for its first line:
    "unrendered-text-first": (
        '<a href="{href}"><span style="display: none">Hidden label</span>'
        '<span style="visibility: hidden">Unseen label</span>'
        '<svg width="8" height="8"><title>Icon label</title></svg>'
        '<canvas width="8" height="8">Canvas fallback</canvas>'
        "<div>Legal Counsel</div><div>Lyon</div></a>",
        ["Legal Counsel [L{n}]", "Lyon", "[L{n}]"],
    ),
    # One line of text, however it is marked up: the number once, at its end.
    "one-line": ('<a href="{href}">Sales Lead</a>', ["Sales Lead [L{n}]"]),
    "one-line-in-parts": ('<a href="{href}"><span>Staff</span> <b>Engineer</b></a>', ["Staff Engineer [L{n}]"]),
    "one-line-in-a-block": ('<a href="{href}"><div>Shift Manager</div></a>', ["Shift Manager [L{n}]"]),
    "one-line-then-hidden": (
        '<a href="{href}"><div>Yard Planner</div><div style="display: none">Hidden place</div></a>',
        ["Yard Planner [L{n}]"],
    ),
    # No text at all: the number is all there is.
    "icon": ('<a href="{href}"><svg width="8" height="8"></svg></a>', ["[L{n}]"]),
}


def link_layout_path(name: str) -> str:
    return f"/layout/{name}"


def _row(job: Job) -> str:
    """A posting as one link around the whole row, as Greenhouse and Ashby boards have it."""
    e = html.escape
    return f"""
    <a class="row" href="/jobs/{job.id}">
      <p class="title">{e(job.title)}</p>
      <p class="where">{e(job.company)} · {e(job.location)}</p>
    </a>"""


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


def _listing_page(number: int) -> tuple[int, str]:
    pages = -(-len(BOARD_JOBS) // BOARD_PAGE_SIZE)
    if not 1 <= number <= pages:
        return 404, _page("Not found", "<h1>Page not found</h1>")
    start = (number - 1) * BOARD_PAGE_SIZE
    cards = "".join(_card(job) for job in BOARD_JOBS[start : start + BOARD_PAGE_SIZE])
    numbers = " ".join(
        f'<a class="page-number" href="/jobs?page={n}">{n}</a>' for n in range(1, pages + 1)
    )
    previous = f'<a href="/jobs?page={number - 1}">Previous</a>' if number > 1 else ""
    # The two common ways a site marks its "next" link: rel="next", and a label.
    if number == 1:
        following = '<a rel="next" href="/jobs?page=2">Continue</a>'
    elif number < pages:
        following = f'<a href="/jobs?page={number + 1}">Next ›</a>'
    else:
        following = ""
    return 200, _page(
        f"Jobs — page {number}",
        f"<h1>Open positions (page {number} of {pages})</h1>{cards}"
        f'<nav class="pagination">{previous} {numbers} {following}</nav>',
    )


def _detail_page(job: Job) -> str:
    e = html.escape
    others = [other for other in BOARD_JOBS if other.id != job.id][:2]
    similar = "".join(_card(other) for other in others)
    return _page(
        f"{job.title} — {job.company}",
        f"""
    <article class="posting">
      <h1>{e(job.title)}</h1>
      <p class="meta">{e(job.company)} | {e(job.location)} | {e(job.salary)} | Posted {job.posted}</p>
      <p class="description">{e(full_description(job))}</p>
      <p class="tags">{e(", ".join(job.tags))}</p>
      <a href="/jobs/{job.id}/apply">Apply now</a>
    </article>
    <section class="similar"><h2>Similar jobs</h2>{similar}</section>""",
    )


# One page per way a site can mark (or not mark) its "next page" link.
PAGINATION_STYLES = {
    "rel-next": '<a rel="next" href="/pagination/target">Weiter</a>',
    "rel-next-link": '<link rel="next" href="/pagination/target">',
    "label": '<a href="/pagination/target">Next</a>',
    "label-arrow": '<a href="/pagination/target">Next page »</a>',
    "arrow-only": '<a href="/pagination/target">›</a>',
    "older": '<a href="/pagination/target">Older jobs</a>',
    "aria": '<a aria-label="Next page" href="/pagination/target"><svg width="8" height="8"></svg></a>',
    "label-two-lines": '<a href="/pagination/target"><div>Next</div><div>page</div></a>',
    "custom": '<a class="pager-forward" href="/pagination/target">Mehr anzeigen</a>',
    # Things that must not be followed:
    "disabled": '<a rel="next" aria-disabled="true" href="/pagination/target">Next</a>',
    "other-site": '<a rel="next" href="https://elsewhere.example/jobs?page=2">Next</a>',
    "self": '<a rel="next" href="#top">Next</a>',
    "unrelated": '<a href="/pagination/target">What comes next for our team</a>',
    "none": "",
}


class JobBoard:
    """Renders the fixture pages. Subclass or set attributes to vary a test."""

    def __init__(self, jobs: tuple[Job, ...] = JOBS) -> None:
        self.jobs = jobs
        self.hits: list[str] = []
        # Paths that answer 500, to simulate pages that fail to load.
        self.broken_paths: set[str] = set()

    def respond(self, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
        if path in self.broken_paths:
            return 500, _page("Error", "<h1>Internal server error</h1>")
        if path == "/careers":
            cards = "".join(_card(job) for job in self.jobs)
            return 200, _page("Careers", f"<h1>Open positions</h1>{cards}")
        if path == "/jobs":
            return _listing_page(int((query.get("page") or ["1"])[0]))
        if path.startswith("/jobs/"):
            job = next((j for j in BOARD_JOBS if f"/jobs/{j.id}" == path), None)
            if job:
                return 200, _detail_page(job)
        if path == "/long":
            cards = "".join(_card(job) for job in LONG_JOBS)
            return 200, _page("All openings", f"<h1>All openings</h1>{cards}")
        if path.startswith("/pagination/"):
            style = path.removeprefix("/pagination/")
            if style == "target":
                return 200, _page("Page two", "<h1>Page two</h1>")
            if style in PAGINATION_STYLES:
                return 200, _page(
                    "Pagination", f"<h1>Jobs</h1>{_card(JOBS[0])}<div>{PAGINATION_STYLES[style]}</div>"
                )
        if path == "/links":
            count = int((query.get("count") or ["10"])[0])
            anchors = "".join(f'<a href="/l/{n}">link {n}</a> ' for n in range(count))
            repeats = '<a href="/l/0">again</a> <a href="/links?count=%d#top">here</a>' % count
            return 200, _page("Links", f"<h1>Links</h1><p>{anchors}</p><p>{repeats}</p>")
        if path == "/rows":
            # The same postings as /jobs, each as one link around its whole row.
            rows = "".join(_row(job) for job in BOARD_JOBS)
            return 200, _page("Open roles", f"<h1>Open roles</h1><h2>All teams</h2>{rows}")
        if path == "/link-layouts":
            sections = "".join(
                f'<section id="{name}">{markup.format(href=link_layout_path(name))}</section>'
                for name, (markup, _) in LINK_LAYOUTS.items()
            )
            return 200, _page("Link layouts", f"<h1>Link layouts</h1>{sections}")
        if path == "/moved":
            # A posting whose address redirects to its final one.
            return 302, "/jobs/2001"
        if path == "/placeholder":
            cards = "".join(_card(job) for job in PLACEHOLDER_JOBS)
            return 200, _page("Careers", f"<h1>Open positions</h1>{cards}")
        if path == "/server-error":
            return 500, _page("Error", "<h1>Internal server error</h1>")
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
                if status in (301, 302):
                    self.send_response(status)
                    self.send_header("Location", body)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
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
