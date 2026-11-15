"""Fixtures and bookkeeping for the live run (tests/live/).

A *run* is one pytest session. Everything it produces goes into
``tests/live/runs/<run id>/``:

    run.json        what ran: model, prices, whether a key was available
    results.jsonl   one line per test: outcome, notes, measurements
    calls.jsonl     one line per Claude call: model, tokens, cost, time
    review.jsonl    the pages Claude did not clear — the human's reading list
    attachments/    what Claude was shown (page state) and screenshots
    report.md       all of the above as a report (written when the run ends)

Tests that need Claude ask for the ``claude`` fixture and are skipped when
there is no key, so the rest of the run still says what it can.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from anthropic import AsyncAnthropic

from tests.live import models
from tests.live.judge import Judgement, judge_page
from tests.live.measure import number_first_lines
from tests.live.meter import Call, Ledger
from tests.live.page_state import snapshot

LIVE_DIR = Path(__file__).parent
RUNS_DIR = LIVE_DIR / "runs"
CAPTURES_DIR = LIVE_DIR / "captures"

# For checking the harness itself without spending anything: the model is
# replaced by a stand-in. A dry run proves nothing about Claude, and its
# report says so on every page.
DRY_RUN = os.environ.get("LIVE_CLAUDE_DRY_RUN") == "1"

NO_KEY = (
    "no Claude API key: set JABTRACKER_ANTHROPIC_API_KEY (or ANTHROPIC_API_KEY) "
    "to run the tests that call Claude"
)


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

@dataclass
class Run:
    id: str
    dir: Path
    ledger: Ledger
    started_at: str
    results: list[dict] = field(default_factory=list)

    def append(self, name: str, entry: dict) -> None:
        with (self.dir / name).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def write_meta(self, **extra: Any) -> None:
        meta = {
            "id": self.id,
            "started_at": self.started_at,
            "mode": "dry run (stand-in model)" if DRY_RUN else "live" if models.available() else "no key",
            "key_available": models.available(),
            "dry_run": DRY_RUN,
            "model": models.model(),
            "app_default_model": models.APP_DEFAULT,
            "prices_usd_per_million_tokens": {models.model(): models.PRICES.get(models.model())},
            "prices_source": models.PRICES_SOURCE,
            "prices_read_on": models.PRICES_READ_ON,
            "commit": _git("rev-parse", "--short", "HEAD"),
            **extra,
        }
        (self.dir / "run.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=LIVE_DIR, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return ""


_RUN: Run | None = None


def current_run() -> Run:
    global _RUN
    if _RUN is None:
        run_id = os.environ.get("LIVE_RUN_ID") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        directory = RUNS_DIR / run_id
        directory.mkdir(parents=True, exist_ok=True)
        for stale in ("results.jsonl", "calls.jsonl", "review.jsonl"):
            (directory / stale).unlink(missing_ok=True)
        _RUN = Run(run_id, directory, Ledger(path=directory / "calls.jsonl"),
                   datetime.now(timezone.utc).isoformat(timespec="seconds"))
        _RUN.write_meta()
    return _RUN


def _in_live_package(item) -> bool:
    return LIVE_DIR in Path(str(item.fspath)).parents


def pytest_collection_modifyitems(items):
    for item in items:
        if _in_live_package(item):
            item.add_marker(pytest.mark.live)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if not _in_live_package(item):
        return
    # One line per test: the call phase, or the setup phase if it never got that far.
    if not (report.when == "call" or (report.when == "setup" and report.outcome != "passed")):
        return
    result = "passed" if report.passed else "failed" if report.failed else "skipped"
    message = ""
    if hasattr(report, "wasxfail"):
        result = "xfailed" if report.skipped else "xpassed"
        message = report.wasxfail
    elif report.skipped:
        message = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        message = message.removeprefix("Skipped: ")
    elif report.failed:
        message = _first_lines(str(report.longrepr))
    notes = getattr(item, "_live_notes", None)
    current_run().append(
        "results.jsonl",
        {
            "test": item.name,
            "module": Path(str(item.fspath)).stem,
            "title": _title(item),
            "param": getattr(getattr(item, "callspec", None), "id", ""),
            "needs_claude": "claude" in getattr(item, "fixturenames", ()),
            "outcome": result,
            "duration_s": round(report.duration, 2),
            "message": message,
            "notes": notes.notes if notes else [],
            "metrics": notes.metrics if notes else {},
        },
    )


def _title(item) -> str:
    """The test's first docstring sentence, or its name in words."""
    doc = (getattr(item, "function", None).__doc__ or "").strip() if getattr(item, "function", None) else ""
    if doc:
        paragraph = " ".join(doc.split("\n\n")[0].split())
        title = re.split(r"(?<=[.?!])\s", paragraph)[0].rstrip(".")
    else:
        name = getattr(item, "originalname", None) or item.name
        title = name.removeprefix("test_").replace("_", " ")
    callspec = getattr(item, "callspec", None)
    return f"{title} [{callspec.id}]" if callspec else title


def _first_lines(text: str) -> str:
    """The assertion's own message, without the traceback around it."""
    wanted = [line[1:].strip() for line in text.splitlines() if line.startswith("E ")]
    return " ".join(wanted[:4])[:600] if wanted else text.strip().splitlines()[-1][:300]


def pytest_sessionfinish(session, exitstatus):
    if _RUN is None:
        return
    _RUN.write_meta(finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    from tests.live import report

    path = report.write(_RUN.dir)
    print(f"\nlive run report: {path}")


# ---------------------------------------------------------------------------
# Notes, measurements and attachments of one test
# ---------------------------------------------------------------------------

@dataclass
class Notes:
    test: str
    directory: Path
    notes: list[dict] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def note(self, kind: str, text: str) -> None:
        self.notes.append({"type": kind, "description": text})

    def metric(self, name: str, value: Any) -> None:
        self.metrics[name] = value

    def attach(self, name: str, body: bytes | str) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / name
        path.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
        return path


@pytest.fixture
def run() -> Run:
    return current_run()


@pytest.fixture
def notes(request, run) -> Notes:
    safe = re.sub(r"[^\w.-]+", "_", request.node.name)
    item_notes = Notes(request.node.name, run.dir / "attachments" / safe)
    request.node._live_notes = item_notes
    run.ledger.current_test = request.node.name
    return item_notes


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------

@dataclass
class Claude:
    """The real model, metered — for the app under test and for reviews."""

    model: str
    ledger: Ledger
    run: Run
    notes: Notes
    dry_run: bool = False
    standin: Any = None   # the stand-in API in a dry run, else None

    def mark(self) -> int:
        return self.ledger.mark()

    def calls_since(self, mark: int, purpose: str | None = None) -> list[Call]:
        return [c for c in self.ledger.since(mark) if purpose is None or c.purpose == purpose]

    async def review(self, page, purpose: str, *, message: str | None = None) -> Judgement:
        """Ask Claude about the page, record the answer, and put anything it
        does not clear on the review list. Never fails the test."""
        state = await snapshot(page, purpose)
        if self.dry_run:
            judgement = _standin_judgement(state, message, self.ledger)
        else:
            judgement = await asyncio.to_thread(judge_page, state, self.ledger, message=message)

        note = self.notes.note
        note("⚠ needs review" if judgement.flagged else "claude review", judgement.verdict)
        score = "-" if judgement.looks_broken is None else f"{judgement.looks_broken:.2f}"
        note("looks broken (decides)", f"{score} ({judgement.band})")
        if judgement.message_clarity is not None:
            note("message clarity (0-2)", str(judgement.message_clarity))
        if judgement.reason:
            note("claude's reason", judgement.reason)
        note("review cost / time", f"{models.usd(judgement.cost_usd)} · {judgement.latency_ms} ms")

        # Exactly what Claude saw, and what the page looked like, for the human.
        index = sum(1 for n in self.notes.notes if n["type"] in ("⚠ needs review", "claude review"))
        self.notes.attach(f"page-state-{index}.json", json.dumps(state.as_dict(), indent=1, ensure_ascii=False))
        self.notes.attach(f"screenshot-{index}.png", await page.screenshot())

        if judgement.flagged:
            self.run.append(
                "review.jsonl",
                {"test": self.notes.test, "url": state.url, "purpose": purpose, "source": "claude",
                 **judgement.as_dict()},
            )
        return judgement

    def flag_for_review(self, what: str, reason: str) -> None:
        """A deterministic check found something a human should look at —
        the same list, no model involved."""
        self.notes.note("⚠ needs review", f"{what}: {reason}")
        self.run.append(
            "review.jsonl",
            {"test": self.notes.test, "url": what, "purpose": what, "source": "playwright",
             "verdict": "flag", "reason": reason},
        )


_PLACEHOLDER = re.compile(r"undefined|lorem ipsum|\{\{|\bNaN\b|\bnull\b|\bTODO\b", re.I)


def _standin_judgement(state, message, ledger: Ledger) -> Judgement:
    broken = bool(_PLACEHOLDER.search(state.visible_text)) or "No jobs" in state.visible_text
    ledger.add(Call(purpose="judge", model="stand-in", status=200, input_tokens=0, output_tokens=0, cost_usd=0.0))
    return Judgement("flag" if broken else "pass", 0.9 if broken else 0.05,
                     "stand-in review (dry run): not Claude's opinion", 2 if message else None, "stand-in", 0.0, 0)


@pytest.fixture
def claude(request, run, notes, monkeypatch, app_settings) -> Claude:
    """Wire the app to the real Claude API on the cheapest model, with every
    call written to the run's ledger. Skips the test when there is no key."""
    clients: dict = {}

    if DRY_RUN:
        from tests.fakes.anthropic_api import FakeAnthropicAPI

        standin = FakeAnthropicAPI()

        def get_client():
            loop = asyncio.get_running_loop()
            if loop not in clients:
                clients[loop] = AsyncAnthropic(
                    api_key="sk-ant-dry-run", max_retries=0,
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(standin._handle), event_hooks=run.ledger.hooks()
                    ),
                )
            return clients[loop]

        app_settings.anthropic_api_key = "sk-ant-dry-run"
        app_settings.ai_model = "stand-in"
        monkeypatch.setattr("app.scraping.extraction.get_client", get_client)
        monkeypatch.setattr("app.claude_examples.get_client", get_client)
        return Claude("stand-in", run.ledger, run, notes, dry_run=True, standin=standin)

    if not models.available():
        pytest.skip(NO_KEY)

    key, model = models.api_key(), models.model()

    def get_client():
        # One client per event loop: the UI tests run the app on a server
        # thread with its own loop.
        loop = asyncio.get_running_loop()
        if loop not in clients:
            clients[loop] = AsyncAnthropic(
                api_key=key, base_url=models.API_URL, max_retries=2,
                http_client=httpx.AsyncClient(event_hooks=run.ledger.hooks(), timeout=httpx.Timeout(300, connect=20)),
            )
        return clients[loop]

    app_settings.anthropic_api_key = key
    app_settings.ai_model = model
    monkeypatch.setattr("app.scraping.extraction.get_client", get_client)
    monkeypatch.setattr("app.claude_examples.get_client", get_client)
    return Claude(model, run.ledger, run, notes)


# ---------------------------------------------------------------------------
# Real boards, as the local browser fetched them
# ---------------------------------------------------------------------------

# Where the page function wrote a link's number when a board was captured.
NUMBERS_AFTER_LINK = "after_link"      # behind the whole link (until the 2026-11-15 fix)
NUMBERS_ON_FIRST_LINE = "first_line"   # at the end of the first line of the link's text


@dataclass
class Capture:
    name: str
    target: dict
    fetched_at: str
    records: list[dict]            # per page, as the page function writes them now
    truth: list[dict]              # posting links the browser found in the DOM
    captured_records: list[dict]   # per page, exactly as saved when the board was fetched
    link_numbers: str              # where the numbers stood in the captured text

    @property
    def url(self) -> str:
        return self.target["url"]

    @property
    def pages(self) -> list[dict]:
        return [record for record in self.records if not record.get("#error")]

    @property
    def captured_pages(self) -> list[dict]:
        return [record for record in self.captured_records if not record.get("#error")]

    @property
    def repositioned(self) -> bool:
        """Were the link numbers moved after the capture, to match the page function of today?"""
        return self.link_numbers == NUMBERS_AFTER_LINK


def load_capture(name: str) -> Capture:
    """A captured board, with its text as the page function writes it now.

    A capture holds each page's text, not its DOM, and the boards cannot be
    fetched again from everywhere this suite runs. Captures made while the
    page function still wrote a link's number behind the whole link therefore
    have the numbers of their posting links added to the links' first lines
    here (measure.number_first_lines) — the one thing that changed. The text
    exactly as captured stays available as ``captured_records``.
    """
    summary = json.loads((CAPTURES_DIR / f"{name}.summary.json").read_text(encoding="utf-8"))
    captured = json.loads((CAPTURES_DIR / f"{name}.records.json").read_text(encoding="utf-8"))
    truth = json.loads((CAPTURES_DIR / f"{name}.truth.json").read_text(encoding="utf-8"))
    link_numbers = summary.get("link_numbers", NUMBERS_AFTER_LINK)
    return Capture(
        name=name,
        target=summary["target"],
        fetched_at=summary["fetched_at"],
        records=number_first_lines(captured, truth) if link_numbers == NUMBERS_AFTER_LINK else captured,
        truth=truth,
        captured_records=captured,
        link_numbers=link_numbers,
    )


CAPTURED_BOARDS = sorted(path.name.removesuffix(".summary.json") for path in CAPTURES_DIR.glob("*.summary.json"))


@pytest.fixture(params=CAPTURED_BOARDS)
def board(request) -> Capture:
    return load_capture(request.param)
