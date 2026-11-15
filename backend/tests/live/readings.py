"""Recorded readings: a model's answers to the app's real prompts, kept on disk.

Used when the model cannot be called from the code under test (no API key),
but can be asked some other way. It works in three steps:

1. *Collect.* The pipeline runs with a reader that writes down, word for
   word, every request the app would send to Claude — system prompt, tool
   definition, user message with the page text — and answers "no postings".
2. *Answer.* Each request file is given to the model; its answer (the tool
   input, ``{"jobs": [...]}``) is saved next to it. Twice, independently, for
   the cases where stability matters.
3. *Replay.* The pipeline runs again with a reader that serves those saved
   answers. From there on it is the app's own code: SDK parsing, validation,
   link numbers, merging, identity, storage — scored like any other run.

What this does and does not show: the model's *reading* is real, and so is
everything the app then does with it. The Messages API mechanics around it
(a real tool call, stop reasons, the output limit) are not exercised.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from app.scraping.extraction import JOB_TOOL
from tests.fakes.anthropic_api import tool_reply

READINGS_DIR = Path(__file__).parent / "readings"
_LOCAL_PORT = re.compile(r"http://127\.0\.0\.1:\d+")


def request_text(body: dict) -> str:
    """The request exactly as the model receives it, as readable text."""
    content = body["messages"][0]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content)
    # The fixture board is served on a different local port every run; that
    # must not make the request a different request.
    content = _LOCAL_PORT.sub("http://127.0.0.1:PORT", content)
    tool = body["tools"][0]
    return "\n".join(
        [
            "=== SYSTEM PROMPT ===",
            body.get("system", ""),
            "",
            "=== TOOL (the only tool) ===",
            f"name: {tool['name']}",
            f"description: {tool['description']}",
            "input schema (JSON Schema):",
            json.dumps(tool["input_schema"], indent=1),
            "",
            "=== USER MESSAGE ===",
            content,
            "",
        ]
    )


def request_key(body: dict) -> str:
    return hashlib.sha256(request_text(body).encode("utf-8")).hexdigest()[:16]


class Recorder:
    """Step 1: write every request down and answer with an empty list."""

    def __init__(self, directory: Path, case: str) -> None:
        self.directory, self.case = directory, case
        self.entries: list[dict] = []

    def __call__(self, body: dict) -> dict:
        assert body["tools"][0]["name"] == JOB_TOOL["name"]
        text, key = request_text(body), request_key(body)
        if key not in {entry["key"] for entry in self.entries}:
            number = len(self.entries) + 1
            name = f"{self.case}.{number}"
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / f"{name}.request.txt").write_text(text, encoding="utf-8")
            self.entries.append({"case": self.case, "name": name, "key": key, "request_chars": len(text),
                                 "model_asked_for": body.get("model"), "max_tokens": body.get("max_tokens")})
        return tool_reply([])


class Replayer:
    """Step 3: serve the saved answer for each request."""

    def __init__(self, directory: Path, index: list[dict], reading: int) -> None:
        self.directory, self.reading = directory, reading
        self.by_key = {entry["key"]: entry for entry in index}
        self.served: list[dict] = []
        self.answers: list[dict] = []   # every posting the model wrote, as it wrote it

    def answer_path(self, entry: dict) -> Path:
        return self.directory / f"{entry['name']}.reading{self.reading}.json"

    def __call__(self, body: dict) -> dict:
        entry = self.by_key.get(request_key(body))
        if entry is None:
            raise AssertionError(
                "the app's prompt has changed since these readings were recorded "
                "(no saved answer for this request): record them again"
            )
        raw = json.loads(self.answer_path(entry).read_text(encoding="utf-8"))
        jobs = raw["jobs"] if isinstance(raw, dict) else raw
        self.answers.extend(jobs)
        self.served.append({"name": entry["name"], "postings_returned": len(jobs),
                            "answer_chars": len(self.answer_path(entry).read_text(encoding="utf-8")),
                            "request_chars": entry["request_chars"]})
        return tool_reply(jobs)


def load_index(directory: Path) -> list[dict]:
    path = directory / "index.json"
    return json.loads(path.read_text(encoding="utf-8"))["requests"] if path.exists() else []


def has_reading(directory: Path, index: list[dict], case: str, reading: int) -> bool:
    entries = [entry for entry in index if entry["case"] == case]
    return bool(entries) and all(
        (directory / f"{entry['name']}.reading{reading}.json").exists() for entry in entries
    )
