"""Ad-hoc scrape of a single URL without Apify - httpx + Claude only.

Thin CLI wrapper over `app.routes.httpx_scraper.scrape_url_via_httpx`
(the same pipeline the `POST /api/scraper/run/{id}` route uses). No
Mongo writes.

Usage (inside the backend container):
    docker compose exec backend python -m app.scripts.check_real_scrape <url>
    docker compose exec backend python -m app.scripts.check_real_scrape --csv <url>

Default output is pretty-printed JSON. `--csv` emits a CSV with one row
per recovered job (header included) to stdout; redirect to capture:

    docker compose exec backend python -m app.scripts.check_real_scrape --csv <url> > jobs.csv
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys

from app.routes.agent_config import DEFAULT_SYSTEM_PROMPT
from app.routes.httpx_scraper import scrape_url_via_httpx
from app.url_normalize import normalize_url


_CSV_COLUMNS = [
    "title", "company", "location", "url", "salary_range",
    "posted_at", "category", "tags", "description", "source_url",
]


def _write_csv(jobs: list[dict], source_url: str) -> None:
    writer = csv.DictWriter(sys.stdout, fieldnames=_CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for job in jobs:
        tags = job.get("tags") or []
        writer.writerow({
            "title":        job.get("title", ""),
            "company":      job.get("company", ""),
            "location":     job.get("location", ""),
            "url":          job.get("url", ""),
            "salary_range": job.get("salary_range", ""),
            "posted_at":    job.get("posted_at", ""),
            "category":     job.get("category", ""),
            "tags":         ";".join(tags) if isinstance(tags, list) else str(tags),
            "description":  job.get("description", ""),
            "source_url":   source_url,
        })


async def main(url: str, as_csv: bool = False) -> int:
    rewritten = normalize_url(url)
    if rewritten != url:
        print(
            f"[check_real_scrape] rewrote {url} -> {rewritten}",
            file=sys.stderr,
        )
    url = rewritten

    jobs = await scrape_url_via_httpx(url=url, system_prompt=DEFAULT_SYSTEM_PROMPT)

    if as_csv:
        _write_csv(jobs, url)
    else:
        print(json.dumps({"jobs": jobs}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.check_real_scrape",
        description="Ad-hoc httpx-only scrape of one URL via Claude.",
    )
    parser.add_argument("url")
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Emit CSV (one row per job) instead of JSON.",
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.url, as_csv=args.csv)))
