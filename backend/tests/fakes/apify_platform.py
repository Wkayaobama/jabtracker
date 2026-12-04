"""A local Apify API, for driving the real ``apify-client`` SDK in tests.

It implements the handful of v2 endpoints the gateway uses, with the
response envelopes the SDK parses:

    POST /v2/acts/{actor}/runs               start a run
    GET  /v2/actor-runs/{run}                get / wait for a run
    POST /v2/actor-runs/{run}/abort          abort a run
    GET  /v2/actor-runs/{run}/log            run log (text)
    GET  /v2/datasets/{dataset}/items        dataset records

A run's outcome is either *scripted* by the test (status, records, log) or
*executed*: the posted input is handed to ``WebScraperEmulator``, which loads
the pages in a real browser and runs the posted page function.

Deliberately stricter than the real platform in one way: input keys that are
not in the Web Scraper input schema are rejected. The real API ignores them,
which is how a misspelt limit can silently have no effect.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from tests.fakes.web_scraper import UnsupportedInput, WebScraperEmulator

SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "web_scraper_input_fields.json").read_text()
)
INPUT_FIELDS: dict[str, str] = SCHEMA["fields"]
REQUIRED_INPUT: list[str] = SCHEMA["required"]

VALID_TOKEN = "apify_api_TEST_TOKEN"

_JSON_TYPES = {
    "string": str, "integer": int, "boolean": bool, "array": list, "object": dict,
}


@dataclass
class ScriptedRun:
    """What the next started run should do."""

    status: str = "SUCCEEDED"
    status_message: str | None = None
    exit_code: int | None = 0
    items: list[dict[str, Any]] = field(default_factory=list)
    log: str = ""
    usage_usd: float | None = 0.012
    # Seconds the run stays RUNNING before reaching ``status``.
    duration: float = 0.0
    # Never finishes on its own (until aborted).
    hang: bool = False


@dataclass
class _Run:
    id: str
    dataset_id: str
    status: str = "RUNNING"
    status_message: str | None = None
    exit_code: int | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    log: str = ""
    usage_usd: float | None = None
    input: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    task: asyncio.Task | None = None

    def to_api(self) -> dict[str, Any]:
        finished = self.status in ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED")
        return {
            "id": self.id,
            "actId": "moJRLRc85AitArpNN",
            "userId": "testuser",
            "startedAt": "2026-11-12T10:00:00.000Z",
            "finishedAt": "2026-11-12T10:00:05.000Z" if finished else None,
            "status": self.status,
            "statusMessage": self.status_message,
            "exitCode": self.exit_code,
            "defaultDatasetId": self.dataset_id,
            "defaultKeyValueStoreId": f"kvs-{self.id}",
            "defaultRequestQueueId": f"rq-{self.id}",
            "usageTotalUsd": self.usage_usd,
            "options": self.options,
        }


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": kind, "message": message}}, status_code=status)


class FakeApifyPlatform:
    """Run with ``start()`` / ``stop()``; point the SDK at ``api_url``."""

    def __init__(self) -> None:
        self.runs: dict[str, _Run] = {}
        self.started_inputs: list[dict[str, Any]] = []
        self.start_requests: list[dict[str, Any]] = []
        self.aborted: list[str] = []
        self._scripts: list[ScriptedRun] = []
        self._execute = False
        self._emulator: WebScraperEmulator | None = None
        # Fail the next N "start run" calls with this (status, type, message).
        self.fail_start_with: tuple[int, str, str] | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop = None  # type: ignore[assignment]
        self.port = 0
        self.app = self._build_app()

    # -- configuration -----------------------------------------------------

    def script(self, *runs: ScriptedRun) -> None:
        """Queue outcomes for the next runs (FIFO)."""
        self._scripts.extend(runs)

    def execute_runs_in_browser(self) -> None:
        """Unscripted runs execute the posted page function in Chromium."""
        self._execute = True

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def last_input(self) -> dict[str, Any]:
        return self.started_inputs[-1]

    # -- HTTP --------------------------------------------------------------

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        def authorized(request: Request) -> bool:
            return request.headers.get("authorization") == f"Bearer {VALID_TOKEN}"

        unauthorized = _error(
            401, "user-or-token-not-found",
            "User was not found or authentication token is not valid",
        )

        @app.post("/v2/acts/{actor_id}/runs")
        async def start_run(actor_id: str, request: Request):
            if not authorized(request):
                return unauthorized
            if actor_id != "apify~web-scraper":
                return _error(404, "record-not-found", f"Actor {actor_id} was not found")
            if self.fail_start_with:
                return _error(*self.fail_start_with)

            body = await request.body()
            if request.headers.get("content-encoding") == "gzip":  # the SDK compresses bodies
                body = gzip.decompress(body)
            actor_input = json.loads(body or b"{}")
            problem = self._validate_input(actor_input)
            if problem:
                return _error(400, "invalid-input", problem)

            self.started_inputs.append(actor_input)
            self.start_requests.append(
                {"query": dict(request.query_params), "content_type": request.headers.get("content-type")}
            )
            number = len(self.runs) + 1
            run = _Run(
                id=f"run{number:04d}",
                dataset_id=f"dataset{number:04d}",
                input=actor_input,
                options={
                    "timeoutSecs": int(request.query_params.get("timeout", 3600)),
                    "memoryMbytes": int(request.query_params.get("memory", 4096)),
                },
            )
            self.runs[run.id] = run
            run.task = asyncio.create_task(self._drive(run))
            return JSONResponse({"data": run.to_api()}, status_code=201)

        @app.get("/v2/actor-runs/{run_id}")
        async def get_run(run_id: str, request: Request):
            if not authorized(request):
                return unauthorized
            run = self.runs.get(run_id)
            if not run:
                return _error(404, "record-not-found", "Actor run was not found")
            wait = min(float(request.query_params.get("waitForFinish", 0) or 0), 2.0)
            deadline = time.monotonic() + wait
            while run.status == "RUNNING" and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            return {"data": run.to_api()}

        @app.post("/v2/actor-runs/{run_id}/abort")
        async def abort_run(run_id: str, request: Request):
            if not authorized(request):
                return unauthorized
            run = self.runs.get(run_id)
            if not run:
                return _error(404, "record-not-found", "Actor run was not found")
            if run.status == "RUNNING":
                if run.task:
                    run.task.cancel()
                run.status, run.status_message = "ABORTED", "Actor run was aborted"
            self.aborted.append(run_id)
            return {"data": run.to_api()}

        @app.get("/v2/actor-runs/{run_id}/log")
        async def run_log(run_id: str, request: Request):
            if not authorized(request):
                return unauthorized
            run = self.runs.get(run_id)
            if not run:
                return _error(404, "record-not-found", "Log was not found")
            return PlainTextResponse(run.log)

        @app.get("/v2/datasets/{dataset_id}/items")
        async def dataset_items(dataset_id: str, request: Request):
            if not authorized(request):
                return unauthorized
            run = next((r for r in self.runs.values() if r.dataset_id == dataset_id), None)
            if not run:
                return _error(404, "record-not-found", "Dataset was not found")
            offset = int(request.query_params.get("offset", 0) or 0)
            limit = int(request.query_params.get("limit", 0) or 0) or len(run.items)
            page = run.items[offset : offset + limit]
            return JSONResponse(
                page,
                headers={
                    "x-apify-pagination-total": str(len(run.items)),
                    "x-apify-pagination-offset": str(offset),
                    "x-apify-pagination-count": str(len(page)),
                    "x-apify-pagination-limit": str(limit),
                    "x-apify-pagination-desc": "false",
                },
            )

        return app

    @staticmethod
    def _validate_input(actor_input: Any) -> str | None:
        if not isinstance(actor_input, dict):
            return "Input must be a JSON object"
        for key in REQUIRED_INPUT:
            if key not in actor_input:
                return f"Field input.{key} is required"
        for key, value in actor_input.items():
            if key not in INPUT_FIELDS:
                return f"Property input.{key} is not allowed."
            expected = _JSON_TYPES[INPUT_FIELDS[key]]
            if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
                return f"Field input.{key} must be {INPUT_FIELDS[key]}"
        return None

    async def _drive(self, run: _Run) -> None:
        """Take a run from RUNNING to its terminal state."""
        try:
            if self._scripts:
                script = self._scripts.pop(0)
                if script.hang:
                    await asyncio.sleep(3600)
                if script.duration:
                    await asyncio.sleep(script.duration)
                run.items, run.log = list(script.items), script.log
                run.usage_usd = script.usage_usd
                run.status_message, run.exit_code = script.status_message, script.exit_code
                run.status = script.status
                return
            if not self._execute:
                run.status_message = "test did not script this run"
                run.status, run.exit_code = "FAILED", 1
                return

            if self._emulator is None:
                self._emulator = await WebScraperEmulator().start()
            timeout = run.options["timeoutSecs"]
            try:
                result = await asyncio.wait_for(self._emulator.crawl(run.input), timeout=timeout)
            except asyncio.TimeoutError:
                run.status_message = f"Actor run timed out after {timeout} seconds"
                run.status = "TIMED-OUT"
                return
            except UnsupportedInput as exc:
                run.status_message, run.log = str(exc), f"ERROR {exc}"
                run.status, run.exit_code = "FAILED", 1
                return
            run.items, run.log = result.items, "\n".join(result.log)
            run.usage_usd = round(0.004 * result.pages_loaded, 4)
            run.status, run.exit_code = "SUCCEEDED", 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the emulator itself broke
            run.status_message, run.log = f"emulator error: {exc}", repr(exc)
            run.status, run.exit_code = "FAILED", 1

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> "FakeApifyPlatform":
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._loop = asyncio.new_event_loop()

        def serve() -> None:
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._server.serve())

        self._thread = threading.Thread(target=serve, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("fake Apify platform did not start")
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        if self._emulator is not None and self._loop.is_running():
            # The browser belongs to the server's event loop; close it there.
            asyncio.run_coroutine_threadsafe(self._emulator.stop(), self._loop).result(timeout=20)
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=10)
