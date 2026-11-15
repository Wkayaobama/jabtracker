"""A local Anthropic Messages API, for driving the real ``anthropic`` SDK.

``FakeAnthropicAPI().client()`` returns a genuine ``AsyncAnthropic`` whose
HTTP transport is this object, so tests exercise the SDK's own request
serialisation and response parsing.

Each request is answered by the next scripted reply if there is one,
otherwise by ``reader`` — a deterministic stand-in for the model that
"reads" the fixture job board's text format. It is a perfect extractor for
that one format and nothing else; what is under test is everything around
the model, not the model.
"""
from __future__ import annotations

import json
import re
from collections import deque
from typing import Any, Callable

import httpx
from anthropic import AsyncAnthropic

TOOL_NAME = "record_job_postings"

_PAGE_TEXT = re.compile(r"<page_text>\n(.*)\n</page_text>", re.S)
# "Acme Corp | Berlin, Germany | €80k–€100k | Posted 2026-11-01"
_META = re.compile(r"^(?P<company>[^|]+)\|(?P<location>[^|]+)\|(?P<salary>[^|]+)\|\s*Posted (?P<posted>\S+)\s*$")

_CATEGORY_HINTS = [
    ("Engineering", ("engineer", "developer", "sre", "reliability")),
    ("Design", ("designer",)),
    ("Sales", ("account executive", "sales")),
    ("Marketing", ("marketing",)),
    ("Product", ("product manager",)),
]


def page_text_of(request_body: dict[str, Any]) -> str:
    """The scraped text inside the first user message."""
    content = request_body["messages"][0]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content)
    match = _PAGE_TEXT.search(content)
    return match.group(1) if match else ""


_LINK_MARKER = re.compile(r"\s*\[L(\d+)\]\s*$")


def is_posting_page_request(request_body: dict[str, Any]) -> bool:
    """Was the model told this is the page of a single posting?"""
    content = request_body["messages"][0]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content)
    return "the page of a single job posting" in content


def read_fixture_postings(text: str, *, first_only: bool = False) -> list[dict[str, Any]]:
    """Parse the fixture job-card format out of rendered page text.

    A link marker after a title (``Title [L7]``) becomes ``link_ref: 7``.
    Cards cut off by the edge of the text (no title line) are skipped, as the
    instructions ask a real model to do.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    jobs = []
    for index, line in enumerate(lines):
        meta = _META.match(line)
        if not meta or index == 0:
            continue
        title = lines[index - 1]
        link_ref = None
        marker = _LINK_MARKER.search(title)
        if marker:
            link_ref = int(marker.group(1))
            title = title[: marker.start()]
        summary = lines[index + 1] if index + 1 < len(lines) else ""
        tags = lines[index + 2] if index + 2 < len(lines) else ""
        tags = _LINK_MARKER.sub("", tags)
        lowered = title.lower()
        category = next(
            (name for name, hints in _CATEGORY_HINTS if any(h in lowered for h in hints)),
            "Other",
        )
        job = {
            "title": title,
            "company": meta["company"].strip(),
            "location": meta["location"].strip(),
            "salary_range": meta["salary"].strip(),
            "posted_at": meta["posted"],
            "description": summary,
            "category": category,
            "tags": [t.strip() for t in tags.split(",") if t.strip()],
        }
        if link_ref is not None:
            job["link_ref"] = link_ref
        jobs.append(job)
        if first_only:
            break
    return jobs


_LONE_MARKER = re.compile(r"^\[L(\d+)\]$")
# "Northwind · Lisbon, Portugal"
_ROW_META = re.compile(r"^(?P<company>[^·]+) · (?P<location>.+)$")


def read_row_postings(text: str) -> list[dict[str, Any]]:
    """Read a board of row links (``/rows``) the way a model reads: by lines.

    A posting is a title line followed by a ``Company · Location`` line. Its
    link number is the one on the title's line; failing that, a number
    standing alone on the line above the title.

    That second rule is not a guess. It is what Claude Haiku did, in four
    independent readings of two real boards, with link numbers written on a
    line of their own after each row: it took each number for the posting
    below it (tests/live/readings). A reader like this keeps the page
    function honest about *where* it writes a number.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    jobs = []
    for index, line in enumerate(lines):
        meta = _ROW_META.match(line)
        if not meta or index == 0:
            continue
        title, link_ref = lines[index - 1], None
        marker = _LINK_MARKER.search(title)
        if marker:
            link_ref, title = int(marker.group(1)), title[: marker.start()]
        elif index >= 2 and (above := _LONE_MARKER.match(lines[index - 2])):
            link_ref = int(above.group(1))
        job = {"title": title, "company": meta["company"].strip(), "location": meta["location"].strip(),
               "category": "Other"}
        if link_ref is not None:
            job["link_ref"] = link_ref
        jobs.append(job)
    return jobs


def row_reader(request_body: dict[str, Any]) -> dict[str, Any]:
    return tool_reply(read_row_postings(page_text_of(request_body)))


def tool_reply(jobs: list[Any], *, stop_reason: str = "tool_use") -> dict[str, Any]:
    return _message(
        [{"type": "tool_use", "id": "toolu_fake", "name": TOOL_NAME, "input": {"jobs": jobs}}],
        stop_reason,
    )


def text_reply(text: str, *, stop_reason: str = "end_turn") -> dict[str, Any]:
    return _message([{"type": "text", "text": text}], stop_reason)


def error_reply(status: int, kind: str, message: str) -> tuple[int, dict[str, Any]]:
    return status, {"type": "error", "error": {"type": kind, "message": message}}


def _message(content: list[dict[str, Any]], stop_reason: str) -> dict[str, Any]:
    return {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "model": "fake-model",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 50},
    }


Reader = Callable[[dict[str, Any]], dict[str, Any]]


def fixture_reader(request_body: dict[str, Any]) -> dict[str, Any]:
    return tool_reply(
        read_fixture_postings(
            page_text_of(request_body), first_only=is_posting_page_request(request_body)
        )
    )


class FakeAnthropicAPI:
    def __init__(self, reader: Reader = fixture_reader) -> None:
        self.reader = reader
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self._scripted: deque[Any] = deque()

    def script(self, *replies: Any) -> None:
        """Queue replies: a message dict, or ``error_reply(...)``."""
        self._scripted.extend(replies)

    @property
    def last_request(self) -> dict[str, Any]:
        return self.requests[-1]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/messages":
            return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": "no such route"}})
        body = json.loads(request.content)
        self.requests.append(body)
        self.headers.append(dict(request.headers))
        reply = self._scripted.popleft() if self._scripted else self.reader(body)
        if isinstance(reply, tuple):
            status, payload = reply
            return httpx.Response(status, json=payload)
        return httpx.Response(200, json=reply)

    def client(self, *, max_retries: int = 0) -> AsyncAnthropic:
        """A real SDK client talking to this fake. Retries are off by default
        so error-path tests do not sit through the SDK's backoff."""
        return AsyncAnthropic(
            api_key="sk-ant-test",
            max_retries=max_retries,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._handle)),
        )
