"""Fetch real job boards with a local browser — the step Apify does in
production — and save what the pipeline would receive.

    python -m tests.live.capture_boards <output directory>

For each board in ``BOARDS`` this runs the app's real page function
(``app/scraping/page_function.js``) in local Chromium, through the same
Web Scraper emulator the test suite uses, with the same Actor input the app
would send to Apify. The dataset records it produces are saved as
``<name>.records.json``.

Alongside, it saves ``<name>.truth.json``: the posting links the browser
itself finds in the page's DOM (links whose URL carries a posting ID), with
the text of each link. That is the yardstick the live tests measure Claude's
reading against — collected by the browser, with no model involved.

Nothing here needs an API key.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from playwright.async_api import async_playwright

from app.scraping import identity
from app.scraping.apify_gateway import build_actor_input
from app.scraping.crawl_plan import plan_for
from tests.fakes.web_scraper import WebScraperEmulator

# name -> the target as an operator would configure it.
BOARDS = {
    "greenhouse-gitlab": {
        "url": "https://job-boards.greenhouse.io/gitlab",
        "target_type": "paginated",
        "max_pages": 3,
    },
    "lever-palantir": {"url": "https://jobs.lever.co/palantir"},
    "ashby-linear": {"url": "https://jobs.ashbyhq.com/linear"},
}

_TRUTH_JS = """
() => Array.from(document.querySelectorAll('a[href]')).map((a) => ({
    url: a.href.split('#')[0],
    text: (a.innerText || '').trim(),
}))
"""


async def posting_links(urls: list[str]) -> list[dict]:
    """Posting links per the DOM of each loaded page: one entry per posting ID."""
    found: dict[str, dict] = {}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for url in urls:
            page = await browser.new_page()
            try:
                await page.goto(url, wait_until="networkidle", timeout=60_000)
                for anchor in await page.evaluate(_TRUTH_JS):
                    posting_id = identity.source_posting_id(anchor["url"])
                    if not posting_id:
                        continue
                    lines = [line.strip() for line in anchor["text"].splitlines() if line.strip()]
                    entry = found.setdefault(
                        posting_id, {"id": posting_id, "url": anchor["url"], "title": "", "text": "", "page": url}
                    )
                    # The link that carries the posting's name is the one with the most text.
                    if len(anchor["text"]) > len(entry["text"]):
                        entry.update(text=anchor["text"], title=lines[0] if lines else "", url=anchor["url"])
            finally:
                await page.close()
        await browser.close()
    return list(found.values())


async def capture(name: str, target: dict, out: Path) -> dict:
    plan = plan_for(target)
    emulator = await WebScraperEmulator().start()
    try:
        started = datetime.now(timezone.utc)
        result = await emulator.crawl(build_actor_input(plan))
    finally:
        await emulator.stop()
    loaded = [item for item in result.items if not item.get("#error")]
    truth = await posting_links([item["url"] for item in loaded])

    (out / f"{name}.records.json").write_text(json.dumps(result.items, indent=1, ensure_ascii=False))
    (out / f"{name}.truth.json").write_text(json.dumps(truth, indent=1, ensure_ascii=False))
    summary = {
        "name": name,
        "target": target,
        "fetched_at": started.isoformat(timespec="seconds"),
        # Where the page function writes a link's number (see conftest.load_capture).
        "link_numbers": "first_line",
        "pages": [
            {"url": item.get("url"), "chars": len(item.get("text") or ""), "links": len(item.get("links") or []),
             "next_url": item.get("nextUrl"), "next_enqueued": item.get("nextEnqueued")}
            for item in loaded
        ],
        "pages_failed": len(result.items) - len(loaded),
        "posting_links_in_dom": len(truth),
        "log_tail": result.log[-3:],
    }
    (out / f"{name}.summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    return summary


async def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for name, target in BOARDS.items():
        try:
            summary = await capture(name, target, out)
        except Exception as exc:  # one unreachable board must not lose the others
            print(f"{name}: FAILED {type(exc).__name__}: {str(exc).splitlines()[0][:200]}")
            continue
        pages = ", ".join(f"{p['chars']} chars/{p['links']} links" for p in summary["pages"])
        print(f"{name}: {len(summary['pages'])} page(s) [{pages}], "
              f"{summary['posting_links_in_dom']} posting links in the DOM, {summary['pages_failed']} failed")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
