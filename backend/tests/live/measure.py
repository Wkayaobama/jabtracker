"""Deterministic yardsticks for the live run.

Everything here is computed without a model: from the DOM the browser saw
(``Capture.truth``) and from what ended up in the database. Where one of
these numbers answers the question, no Claude call is spent on it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.scraping import identity
from app.scraping.extraction import same_title
from tests.fakes.anthropic_api import page_text_of, tool_reply

_MARKER = re.compile(r"\[L(\d+)\]")
_DASHES = str.maketrans({"–": "-", "—": "-", "‑": "-", " ": " "})


def norm(value: str) -> str:
    """Text compared as text: dash variants, non-breaking spaces and runs of
    whitespace are not differences."""
    return " ".join((value or "").translate(_DASHES).split())


def posting_key(url: str) -> str:
    """The identity the app itself would give a posting with this link."""
    return identity.identity_of(url=url).key


def links_of(page: dict) -> dict[int, str]:
    return {link["ref"]: link["url"] for link in page.get("links") or []}


def posting_refs(page: dict, truth: list[dict]) -> dict[int, dict]:
    """Link number -> posting, for the links of this page that are postings."""
    by_key = {posting_key(entry["url"]): entry for entry in truth}
    return {ref: by_key[posting_key(url)] for ref, url in links_of(page).items() if posting_key(url) in by_key}


def title_precedes_marker(text: str, ref: int, title: str, *, within: int = 400) -> bool:
    """Is the posting's title in the text shortly before (one of) its markers?"""
    wanted = norm(title).casefold()
    for match in re.finditer(rf"\[L{ref}\](?!\d)", text):
        before = norm(text[max(0, match.start() - within): match.start()]).casefold()
        if wanted and wanted in before:
            return True
    return False


# ---------------------------------------------------------------------------
# A reader that makes no mistakes
# ---------------------------------------------------------------------------

def perfect_reader(pages: list[dict], truth: list[dict]):
    """Stands in for the model with the answer the DOM dictates: one posting
    per posting link whose marker is in the text it is shown.

    With it, a scrape exercises everything *except* reading — chunking, link
    numbers, merging, identity, storage. Whatever a Claude run then lacks
    compared with this is down to the reading.
    """
    refs: dict[int, dict] = {}
    for page in pages:
        refs.update(posting_refs(page, truth))

    def reader(request_body: dict) -> dict:
        text = page_text_of(request_body)
        seen, jobs = set(), []
        for match in _MARKER.finditer(text):
            ref = int(match.group(1))
            entry = refs.get(ref)
            if entry and ref not in seen and title_precedes_marker(text, ref, entry["title"]):
                seen.add(ref)
                jobs.append({"title": entry["title"], "link_ref": ref, "category": "Other"})
        return tool_reply(jobs)

    return reader


# ---------------------------------------------------------------------------
# What was stored, against what the page holds
# ---------------------------------------------------------------------------

@dataclass
class Score:
    on_page: int                 # posting links in the DOM
    stored: int                  # records stored for the target
    stored_with_link: int
    found: int                   # postings on the page that were stored
    not_postings: int            # stored links that are not posting links
    titles_agree: int            # of the found ones, title matches the link's own text
    missing: list[str] = field(default_factory=list)       # titles of postings not stored
    extra: list[str] = field(default_factory=list)         # stored titles whose link is not a posting
    title_differences: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        return self.found / self.on_page if self.on_page else 0.0

    @property
    def precision(self) -> float:
        return (self.stored_with_link - self.not_postings) / self.stored_with_link if self.stored_with_link else 0.0

    @property
    def title_agreement(self) -> float:
        return self.titles_agree / self.found if self.found else 0.0

    def as_metrics(self) -> dict[str, Any]:
        return {
            "postings_on_page": self.on_page,
            "stored": self.stored,
            "coverage": round(self.coverage, 3),
            "precision": round(self.precision, 3),
            "title_agreement": round(self.title_agreement, 3),
            "missing": self.missing[:8],
            "not_postings": self.extra[:8],
            "title_differences": self.title_differences[:8],
        }


def score(stored_jobs: list[dict], truth: list[dict]) -> Score:
    by_key = {posting_key(entry["url"]): entry for entry in truth}
    stored_by_key = {posting_key(job["url"]): job for job in stored_jobs if job.get("url")}
    found = [key for key in by_key if key in stored_by_key]
    extra = [job for key, job in stored_by_key.items() if key not in by_key]
    agree, differences = 0, []
    for key in found:
        stored_title, link_title = stored_by_key[key]["title"], by_key[key]["title"]
        if norm(stored_title).casefold() == norm(link_title).casefold() or same_title(stored_title, link_title):
            agree += 1
        else:
            differences.append(f"{link_title!r} stored as {stored_title!r}")
    return Score(
        on_page=len(by_key),
        stored=len(stored_jobs),
        stored_with_link=len(stored_by_key),
        found=len(found),
        not_postings=len(extra),
        titles_agree=agree,
        missing=[by_key[key]["title"] for key in by_key if key not in stored_by_key],
        extra=[job["title"] for job in extra],
        title_differences=differences,
    )


# ---------------------------------------------------------------------------
# Trying out a different marker position on a captured page
# ---------------------------------------------------------------------------

def markers_on_title_lines(pages: list[dict], truth: list[dict]) -> list[dict]:
    """The captured pages as they would read if each posting link's number
    stood on the line of its title instead of after the whole link.

    A capture holds the page's text, not its DOM, so a change to where the
    page function writes a marker cannot be re-run on it. For posting links
    the effect can be reproduced exactly, though: the link's own text is
    known (``truth``), so its marker is moved from behind that text to the
    end of its first line. Other links keep their markers where they were.
    """
    moved = []
    for page in pages:
        text = page["text"]
        for ref, entry in posting_refs(page, truth).items():
            title = entry["title"]
            marker = re.search(rf"\s*\[L{ref}\](?!\d)", text)
            if not marker or not title:
                continue
            at = text.rfind(title, 0, marker.start() + 1)
            if at == -1 or marker.start() - at > 600:
                continue
            end_of_title = at + len(title)
            if text[end_of_title:marker.start()].strip() == "":
                # Already directly behind the title: just keep it on that line.
                text = text[:end_of_title] + f" [L{ref}]" + text[marker.end():]
            else:
                text = text[:end_of_title] + f" [L{ref}]" + text[end_of_title:marker.start()] + text[marker.end():]
        moved.append({**page, "text": text})
    return moved
