"""A ledger of every Claude call a live run makes, and a hard spending limit.

The app's own Anthropic client is given two httpx hooks: one stamps the
start of each request and refuses it when the run's budget is used up, the
other reads the response and writes down the model, the tokens and the time.
Usage therefore comes from the API's own answer, for every call the app
makes — reading pages and chatting alike — independent of the app's own
bookkeeping (which one of the live tests checks against this ledger).
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from tests.live import models

MAX_CALLS = 250
MAX_COST_USD = 2.00


class BudgetExceeded(RuntimeError):
    """The live run has used up its allowance; nothing more is sent."""


@dataclass
class Call:
    purpose: str            # "extract", "chat" or "judge"
    model: str
    status: int
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str | None = None
    latency_ms: int = 0
    streamed: bool = False
    cost_usd: float | None = None
    test: str = ""
    error: str | None = None


@dataclass
class Ledger:
    path: Path | None = None
    calls: list[Call] = field(default_factory=list)
    current_test: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # -- totals -------------------------------------------------------------

    @property
    def cost_usd(self) -> float:
        return sum(call.cost_usd or 0.0 for call in self.calls)

    def since(self, mark: int) -> list[Call]:
        return self.calls[mark:]

    def mark(self) -> int:
        return len(self.calls)

    # -- recording ----------------------------------------------------------

    def check_budget(self) -> None:
        if len(self.calls) >= MAX_CALLS:
            raise BudgetExceeded(f"live run stopped: {MAX_CALLS} Claude calls made")
        if self.cost_usd >= MAX_COST_USD:
            raise BudgetExceeded(f"live run stopped: ${MAX_COST_USD:.2f} spent")

    def add(self, call: Call) -> None:
        call.test = call.test or self.current_test
        if call.cost_usd is None:
            call.cost_usd = models.cost_usd(call.model, call.input_tokens, call.output_tokens)
        with self._lock:
            self.calls.append(call)
            if self.path:
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(asdict(call)) + "\n")

    # -- httpx hooks for the app's AsyncAnthropic client ----------------------

    def hooks(self) -> dict:
        async def on_request(request: httpx.Request) -> None:
            self.check_budget()
            request.extensions["live_started"] = time.monotonic()

        async def on_response(response: httpx.Response) -> None:
            request = response.request
            if request.url.path != "/v1/messages":
                return
            # Read the whole answer here. For a streamed reply this means the
            # app receives it in one piece — fine for a test, and it is what
            # lets the usage be read from the stream's own events.
            await response.aread()
            started = request.extensions.get("live_started", time.monotonic())
            self.add(_call_from(request, response, int((time.monotonic() - started) * 1000)))

        return {"request": [on_request], "response": [on_response]}


def _purpose(body: dict) -> str:
    if body.get("tools"):
        return "extract"
    return "chat"


def _call_from(request: httpx.Request, response: httpx.Response, latency_ms: int) -> Call:
    try:
        body = json.loads(request.content or b"{}")
    except ValueError:
        body = {}
    call = Call(
        purpose=_purpose(body), model=str(body.get("model", "")), status=response.status_code,
        latency_ms=latency_ms, streamed=bool(body.get("stream")),
    )
    text = response.text
    if response.status_code != 200:
        call.error = text[:300]
        return call
    if call.streamed:
        # Server-sent events: usage arrives in message_start and message_delta.
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            if event.get("type") == "message_start":
                usage = event.get("message", {}).get("usage", {})
                call.input_tokens = _input_tokens(usage)
                call.model = event.get("message", {}).get("model", call.model)
            elif event.get("type") == "message_delta":
                call.output_tokens = event.get("usage", {}).get("output_tokens", call.output_tokens)
                call.stop_reason = event.get("delta", {}).get("stop_reason", call.stop_reason)
        return call
    try:
        answer = json.loads(text)
    except ValueError:
        call.error = "the answer was not JSON"
        return call
    usage = answer.get("usage", {})
    call.input_tokens = _input_tokens(usage)
    call.output_tokens = usage.get("output_tokens", 0)
    call.stop_reason = answer.get("stop_reason")
    call.model = answer.get("model", call.model)
    return call


def _input_tokens(usage: dict) -> int:
    return (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
    )
