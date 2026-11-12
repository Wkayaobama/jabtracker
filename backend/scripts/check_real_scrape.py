#!/usr/bin/env python3
"""Check a running installation with one real scan, end to end.

    python3 backend/scripts/check_real_scrape.py https://jobs.example.com/careers

It talks to the backend's HTTP API exactly as the web UI does: checks the
configuration, adds the URL as a target (or reuses it), starts a scan, waits
for it to finish and prints what happened — the jobs found, or the reason it
failed and what to check. Exit status 0 means jobs were collected.

This uses your real Apify and Anthropic accounts: one single-page scan costs
a few cents at most. Nothing is scanned unless you run this.

Options (all optional):
    --api URL        backend address        (default http://localhost:8000,
                                              or BACKEND_PORT from .env)
    --token TOKEN    API token              (default API_TOKEN from the
                                              environment or .env)
    --timeout SECS   how long to wait       (default 900)
    --keep           keep the target afterwards (default: remove a target
                     this script created, with the jobs it collected)

Standard library only, so it runs with any Python 3.9+ on the host.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def dotenv_value(name: str) -> str:
    value = os.environ.get(name, "")
    env_file = REPO_ROOT / ".env"
    if not value and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{name}="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
    return value


class Api:
    def __init__(self, base: str, token: str) -> None:
        self.base, self.token = base.rstrip("/"), token

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        request = urllib.request.Request(
            f"{self.base}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            raw = error.read()
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, {"detail": raw.decode(errors="replace")[:300]}


def fail(message: str) -> "int":
    print(f"\nFAILED: {message}", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("url", help="a job board page to scan")
    parser.add_argument("--api", default=f"http://localhost:{dotenv_value('BACKEND_PORT') or '8000'}")
    parser.add_argument("--token", default=dotenv_value("API_TOKEN"))
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    if not args.token:
        return fail("no API token. Set API_TOKEN in .env (see the README) or pass --token.")
    api = Api(args.api, args.token)

    # 1. Is the backend there, and is it configured?
    try:
        code, ready = api.call("GET", "/api/ready")
    except (urllib.error.URLError, OSError) as error:
        return fail(f"cannot reach the backend at {args.api} ({error}). Is `docker compose up` running?")
    print(f"Backend at {args.api}: {ready.get('status') if isinstance(ready, dict) else code}")
    if code != 200:
        return fail(f"the backend is not ready: {ready}")

    code, config = api.call("GET", "/api/config/status")
    if code == 401:
        return fail("the API token was not accepted. It must equal API_TOKEN in .env.")
    if code != 200:
        return fail(f"could not read the configuration status ({code}): {config}")
    for check in config["checks"]:
        state = f"ok ({check['source']})" if check["ok"] else "MISSING"
        print(f"  {check['name']:<18} {state}")
    if not config["ready_to_scan"]:
        return fail("configuration is incomplete:\n  - " + "\n  - ".join(config["problems"]))

    # 2. The target: reuse one with this URL, or add it.
    code, targets = api.call("GET", "/api/targets")
    target = next((t for t in targets if t["url"] == args.url), None)
    created = target is None
    if created:
        code, target = api.call("POST", "/api/targets", {"url": args.url, "name": "Setup check"})
        if code != 201:
            return fail(f"could not add the target ({code}): {target.get('detail')}")
    target_id = target["id"]
    print(f"Target {'added' if created else 'already present'}: {args.url}")

    try:
        # 3. Scan and wait.
        code, started = api.call("POST", f"/api/scraper/run/{target_id}")
        if code != 200:
            return fail(f"the scan was not started ({code}): {started.get('detail')}")
        print("Scan started", end="", flush=True)
        deadline = time.monotonic() + args.timeout
        while True:
            time.sleep(3)
            print(".", end="", flush=True)
            code, targets = api.call("GET", "/api/targets")
            current = next(t for t in targets if t["id"] == target_id)
            if current["status"] != "running":
                break
            if time.monotonic() > deadline:
                return fail(f"the scan was still running after {args.timeout:g}s.")
        print()

        # 4. What happened.
        code, sessions = api.call("GET", f"/api/sessions?target_id={target_id}&limit=1")
        session = sessions["sessions"][0]
        print(f"Result: {session['status']}")
        if session.get("apify_run_url"):
            print(f"  Apify run: {session.get('apify_run_status')}  {session['apify_run_url']}")
        if session["status"] == "error":
            return fail(session.get("error") or "the scan failed without a message")

        print(f"  pages loaded: {session.get('pages_loaded')}   Claude requests: {session.get('extraction_calls')}"
              f"   tokens: {(session.get('input_tokens') or 0) + (session.get('output_tokens') or 0)}")
        print(f"  jobs found: {session['jobs_found']} ({session['new_jobs']} new)")
        for reason in session.get("partial_reasons") or []:
            print(f"  partial: {reason['message']}")
        for notice in session.get("notices") or []:
            print(f"  note: {notice}")

        code, listing = api.call("GET", f"/api/jobs?target_id={target_id}&limit=5")
        for job in listing["jobs"]:
            print(f"    - {job['title']}  |  {job.get('company') or '?'}  |  {job.get('url') or 'no link'}")
        if listing["total"] > 5:
            print(f"    … and {listing['total'] - 5} more")

        if session["jobs_found"] == 0:
            return fail(
                "the scan ran, but no job postings were found on that page. Try the URL of a page "
                "that lists openings."
            )
        print("\nOK: Apify fetched the page, Claude read it, and the jobs are stored and visible in the UI.")
        return 0
    finally:
        if created and not args.keep:
            api.call("DELETE", f"/api/targets/{target_id}")
            print("(The target this check added was removed again; use --keep to keep it.)")


if __name__ == "__main__":
    sys.exit(main())
