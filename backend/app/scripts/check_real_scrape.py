"""Ad-hoc scrape of a single URL without Apify - httpx + Claude only.

Thin CLI wrapper over `app.routes.httpx_scraper.scrape_url_resilient`
(the resilient path: normalize -> fetch -> if empty, ask Claude to
reverse-engineer the page and retry on the discovered URL). No Mongo
writes.

Usage (inside the backend container):
    docker compose exec backend python -m app.scripts.check_real_scrape <url>
    docker compose exec backend python -m app.scripts.check_real_scrape --csv <url>
    docker compose exec backend python -m app.scripts.check_real_scrape --no-discover <url>

Default output is pretty-printed JSON on stdout. `--csv` emits CSV
with one row per recovered job. `--no-discover` disables the Claude
reverse-engineer fallback (useful to test what the static rewrite
rules alone recover). The audit trail of each step goes to stderr.

    docker compose exec backend python -m app.scripts.check_real_scrape --csv <url> > jobs.csv
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys

from app.routes.agent_config import DEFAULT_SYSTEM_PROMPT
from app.routes.httpx_scraper import scrape_url_resilient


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


def _print_trail(steps: list[dict]) -> None:
    for s in steps:
        print(f"[check_real_scrape] {s}", file=sys.stderr)


async def main(url: str, as_csv: bool = False, allow_discovery: bool = True) -> int:
    result = await scrape_url_resilient(
        url=url,
        system_prompt=DEFAULT_SYSTEM_PROMPT,
        db=None,
        allow_discovery=allow_discovery,
    )
    _print_trail(result["steps"])

    jobs = result["jobs"]
    final_url = result["url_used"]

    if as_csv:
        _write_csv(jobs, final_url)
    else:
        print(json.dumps({"jobs": jobs, "url_used": final_url}, indent=2, ensure_ascii=False))
    return 0 if jobs else 2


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
    parser.add_argument(
        "--no-discover",
        action="store_true",
        help="Disable the Claude reverse-engineer fallback on empty results.",
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(
        main(args.url, as_csv=args.csv, allow_discovery=not args.no_discover)
    ))
