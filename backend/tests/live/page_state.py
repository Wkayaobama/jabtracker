"""What a person would see on a page, as data: the input to a review.

Kept small on purpose — the visible text, a few counts, and what went wrong
underneath (failed API calls, console errors) — so that a review costs a few
hundred tokens and so that the exact thing the model judged can be attached
to the report for a human to check.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

MAX_TEXT_CHARS = 4_000


@dataclass
class PageState:
    purpose: str                 # what the page is for, in one sentence
    url: str
    title: str
    visible_text: str
    text_truncated: bool
    headings: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    failed_api_calls: list[str] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


_READ = """
() => ({
    title: document.title,
    text: document.body ? document.body.innerText : '',
    headings: Array.from(document.querySelectorAll('h1, h2, h3')).map((h) => h.innerText.trim()).filter(Boolean).slice(0, 40),
    alerts: Array.from(document.querySelectorAll('[role=alert]')).map((a) => a.innerText.trim()).filter(Boolean),
    counts: {
        cards: document.querySelectorAll('div.rounded-xl').length,
        links: document.querySelectorAll('a[href]').length,
        buttons: document.querySelectorAll('button').length,
        inputs: document.querySelectorAll('input, select, textarea').length,
        spinners: document.querySelectorAll('.animate-spin').length,
    },
})
"""


async def snapshot(page, purpose: str) -> PageState:
    """Read the page as it is now. ``page`` is a Playwright page that the
    ``page`` fixture has been collecting failed API calls and console errors on."""
    seen = await page.evaluate(_READ)
    text = " ".join(seen["text"].split())
    return PageState(
        purpose=purpose,
        url=page.url,
        title=seen["title"],
        visible_text=text[:MAX_TEXT_CHARS],
        text_truncated=len(text) > MAX_TEXT_CHARS,
        headings=seen["headings"],
        alerts=seen["alerts"],
        counts=seen["counts"],
        failed_api_calls=list(getattr(page, "failed_api_calls", [])),
        console_errors=list(getattr(page, "console_errors", [])),
    )
