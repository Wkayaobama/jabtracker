"""Deterministic yardsticks for the live run.

Everything here is computed without a model: from the DOM the browser saw
(``Capture.truth``) and from what ended up in the database. Where one of
these numbers answers the question, no Claude call is spent on it.
"""
from __future__ import annotations

import json
import re
from collections import Counter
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

def fold(value: str) -> str:
    return norm(value).casefold()


def title_on_link(stored_title: str, link_title: str, titles_on_page: set[str]) -> str:
    """How a stored title relates to the title in the text of the link it was stored with.

    ``exact``     the same title;
    ``other``     not the same, and exactly the title of a different posting on
                  the page: this posting has someone else's link;
    ``reworded``  not the title of any posting on the page, but close to its
                  link's (the model shortened or rephrased it);
    ``unrelated`` none of these.

    The app's own ``same_title`` is deliberately lenient (it merges "Data
    Engineer" with "Data Engineer (m/f/d) – Berlin") and so cannot be the
    yardstick here: neighbouring postings often have near-identical titles, and
    a posting stored with its neighbour's link would count as agreeing.
    """
    if fold(stored_title) == fold(link_title):
        return "exact"
    if fold(stored_title) in titles_on_page:
        return "other"
    return "reworded" if same_title(stored_title, link_title) else "unrelated"


@dataclass
class Score:
    on_page: int                 # posting links in the DOM
    stored: int                  # records stored for the target
    stored_with_link: int
    found: int                   # postings on the page that were stored
    not_postings: int            # stored links that are not posting links
    titles_agree: int            # of the found ones, the title is the link's own (exactly, or reworded)
    titles_exact: int = 0
    titles_of_other_postings: int = 0   # stored with a link that carries another posting's title
    own_row: int = 0             # the link's own title, and the stored location is in the link's text too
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
            "titles_exact": self.titles_exact,
            "titles_of_other_postings": self.titles_of_other_postings,
            "missing": self.missing[:8],
            "not_postings": self.extra[:8],
            "title_differences": self.title_differences[:8],
        }


def score(stored_jobs: list[dict], truth: list[dict]) -> Score:
    by_key = {posting_key(entry["url"]): entry for entry in truth}
    titles_on_page = {fold(entry["title"]) for entry in truth}
    stored_by_key = {posting_key(job["url"]): job for job in stored_jobs if job.get("url")}
    found = [key for key in by_key if key in stored_by_key]
    extra = [job for key, job in stored_by_key.items() if key not in by_key]
    kinds: Counter[str] = Counter()
    own_row, differences = 0, []
    for key in found:
        job, entry = stored_by_key[key], by_key[key]
        kind = title_on_link(job["title"], entry["title"], titles_on_page)
        kinds[kind] += 1
        if kind in ("other", "unrelated"):
            differences.append(f"{entry['title']!r} stored as {job['title']!r}")
        # Neighbours can share a title; the location tells them apart.
        own_row += kind in ("exact", "reworded") and (
            not job.get("location") or fold(job["location"]) in fold(entry["text"])
        )
    return Score(
        on_page=len(by_key),
        stored=len(stored_jobs),
        stored_with_link=len(stored_by_key),
        found=len(found),
        not_postings=len(extra),
        titles_agree=kinds["exact"] + kinds["reworded"],
        titles_exact=kinds["exact"],
        titles_of_other_postings=kinds["other"],
        own_row=own_row,
        missing=[by_key[key]["title"] for key in by_key if key not in stored_by_key],
        extra=[job["title"] for job in extra],
        title_differences=differences,
    )


# ---------------------------------------------------------------------------
# Where a link's number stands in the text
# ---------------------------------------------------------------------------

def _own_marker(text: str, ref: int, entry: dict) -> tuple[int, re.Match] | None:
    """The marker of a posting's link that stands behind that link's own text:
    (where the title starts, the marker together with the white space before it).

    A posting's number can be in the text more than once — on Lever boards an
    "Apply" button and the row share one address — so the marker is recognised
    by what precedes it: exactly the text of the link, as the browser read it.
    """
    title, link_text = entry["title"], norm(entry["text"])
    for marker in re.finditer(rf"\s*\[L{ref}\](?!\d)", text):
        floor = max(0, marker.start() - len(entry["text"]) - 200)
        at = text.rfind(title, floor, marker.start())
        while at != -1:
            if norm(text[at:marker.start()]) == link_text:
                return at, marker
            at = text.rfind(title, floor, at + len(title) - 1)   # the same title, further back
    return None


def number_first_lines(records: list[dict], truth: list[dict], *, closing: bool = True) -> list[dict]:
    """Captured pages with each posting link's number written at the end of
    the link's first line — where the page function writes it now.

    A capture holds a page's text, not its DOM, so a change to where the page
    function writes a number cannot be re-run on it. For posting links the
    effect can be reproduced exactly, though: the link's own text is known
    (``truth``), and its first line is the title. These captures were made
    when the number stood only behind the whole link:

    * ``closing=True`` — the number is added to the title's line and stays
      behind the link as well, closing the row (what the page function does);
    * ``closing=False`` — the number is moved to the title's line and nothing
      closes the row (the first version of the fix, kept for comparison).

    Links that are not postings keep their numbers where they were captured.
    Records without text (pages that failed to load) pass through.
    """
    numbered = []
    for page in records:
        text = page.get("text")
        if not text:
            numbered.append(page)
            continue
        for ref, entry in posting_refs(page, truth).items():
            found = _own_marker(text, ref, entry) if entry["title"] else None
            if not found:
                continue
            at, marker = found
            end_of_title = at + len(entry["title"])
            if not text[end_of_title:marker.start()].strip():
                continue    # one line of text: the number already stands at its end
            rest = text[end_of_title:marker.end()] if closing else text[end_of_title:marker.start()]
            text = text[:end_of_title] + f" [L{ref}]" + rest + text[marker.end():]
        numbered.append({**page, "text": text})
    return numbered


def where_numbers_stand(pages: list[dict], truth: list[dict]) -> dict[str, int]:
    """For the posting links of these pages, where their numbers stand:

    ``on_title_line``    the number is at the end of the line of the title;
    ``alone_on_a_line``  the number stands (also) on a line of its own;
    ``several_lines``    links whose text has more than the title's line;
    ``closed``           of those, the number stands once more after the title's line.
    """
    postings = on_title_line = alone = several = closed = 0
    for page in pages:
        lines = [norm(line) for line in page["text"].splitlines()]
        for ref, entry in posting_refs(page, truth).items():
            postings += 1
            title_line = norm(f"{entry['title']} [L{ref}]")
            alone += f"[L{ref}]" in lines
            more = [line for line in entry["text"].splitlines() if line.strip()][1:]
            several += bool(more)
            if title_line in lines:
                on_title_line += 1
                after = lines[lines.index(title_line) + 1:]
                rest = [line for line in after if line][: len(more) + 1]
                closed += bool(more) and any(f"[L{ref}]" in line for line in rest)
    return {"postings": postings, "on_title_line": on_title_line, "alone_on_a_line": alone,
            "several_lines": several, "closed": closed}


# ---------------------------------------------------------------------------
# What a model's answer is made of
# ---------------------------------------------------------------------------

def answer_anatomy(jobs: list[dict]) -> dict[str, Any]:
    """Where the characters of an answer go, field by field.

    Output is what a reading costs (five times the price of input, and most of
    the tokens), so it matters which fields the characters are spent on — and
    how many are spent on fields the page did not state.
    """
    if not jobs:
        return {"postings": 0}
    by_field: Counter[str] = Counter()
    empty = 0
    for job in jobs:
        for name, value in job.items():
            size = len(json.dumps({name: value}, ensure_ascii=False))   # '{"name": value}' ~ the field and its comma
            by_field[name] += size
            if value in ("", [], None):
                empty += size
    total = sum(by_field.values())
    share = lambda size: f"{100 * size / total:.0f}%"   # noqa: E731
    return {
        "postings": len(jobs),
        "characters_per_posting": round(total / len(jobs)),
        "share_by_field": {name: share(size) for name, size in by_field.most_common()},
        "share_of_empty_fields": share(empty),
        "descriptions": Counter(job.get("description", "") for job in jobs).most_common(3),
    }


# ---------------------------------------------------------------------------
# A check that needs no model: does a posting's title appear in its link's text?
# ---------------------------------------------------------------------------

def title_check(stored_jobs: list[dict], truth: list[dict]) -> dict[str, int]:
    """What comparing each stored title with the text of its own link would find.

    The browser knows the text of every link. A posting whose title does not
    appear in the text of the link it was given has, as far as the page can
    tell, the wrong link — no model is needed to see that. This measures how
    much of a wrong reading such a check would catch, and how often the right
    link could be named instead: the one link whose text starts with the title
    (and, where several do, carries the stored location as well).

    What it cannot see: a posting stored with the link of a neighbour that
    has the very same title (``wrong_links_not_flagged``).
    """
    by_key = {posting_key(entry["url"]): entry for entry in truth}
    titles_on_page = {fold(entry["title"]) for entry in truth}
    text_of = {key: fold(entry["text"]) for key, entry in by_key.items()}
    wrong = flagged = caught = false_alarms = repairable = 0
    for job in stored_jobs:
        key = posting_key(job["url"]) if job.get("url") else None
        if key not in by_key:
            continue
        title, location = fold(job["title"]), fold(job.get("location") or "")
        kind = title_on_link(job["title"], by_key[key]["title"], titles_on_page)
        is_wrong = kind in ("other", "unrelated") or (kind == "exact" and bool(location) and location not in text_of[key])
        is_flagged = title not in text_of[key]
        wrong += is_wrong
        flagged += is_flagged
        caught += is_wrong and is_flagged
        false_alarms += is_flagged and not is_wrong
        if is_wrong and is_flagged:
            candidates = [k for k, text in text_of.items() if text.startswith(title)]
            if len(candidates) > 1 and location:
                candidates = [k for k in candidates if location in text_of[k]]
            repairable += len(candidates) == 1
    return {"wrong_links": wrong, "flagged": flagged, "wrong_links_flagged": caught,
            "wrong_links_not_flagged": wrong - caught, "false_alarms": false_alarms,
            "right_link_could_be_named": repairable}
