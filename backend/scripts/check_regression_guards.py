#!/usr/bin/env python3
"""Prove that the test suite catches the bugs this project has already had.

A green test run only means something if the tests would have gone red for
the failures we care about. This script reintroduces each known bug into a
throwaway copy of the backend and checks that the relevant tests fail:

    * the scheduler importing a function that does not exist
    * the Apify page function reading a property the context does not have
    * the API reachable without a token
    * a route that hands stored secrets back in plaintext

Usage (from the repository root, with the dev requirements installed and a
MongoDB reachable at TEST_MONGO_URL, default mongodb://127.0.0.1:27017):

    python backend/scripts/check_regression_guards.py

Exit status is 0 only if the unmodified code passes and every reintroduced
bug is caught. CI runs this on every change.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
IGNORED = shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache", "*.pyc")


@dataclass(frozen=True)
class Regression:
    name: str
    file: str                  # relative to backend/
    find: str | None           # text to replace; None appends ``replace`` to the file
    replace: str
    tests: tuple[str, ...]     # what should notice


REGRESSIONS = (
    Regression(
        name="scheduler imports a scrape function that no longer exists",
        file="app/scheduler.py",
        find="        recovered = await self.service.recover_stale(now)\n",
        replace=(
            "        from app.routes.scraper import _do_scrape  # noqa: F401\n"
            "        recovered = await self.service.recover_stale(now)\n"
        ),
        tests=("tests/test_scheduling.py", "tests/test_startup.py"),
    ),
    Regression(
        name="Apify page function uses context.$ (not part of the Web Scraper context)",
        file="app/scraping/page_function.js",
        find="    const { request, customData, log, enqueueRequest, globalStore } = context;\n",
        replace=(
            "    const { $, request, customData, log, enqueueRequest, globalStore } = context;\n"
            "    const jq = $('body');\n"
        ),
        tests=("tests/test_page_function.py",),
    ),
    Regression(
        name="API token check removed: every route open to anonymous callers",
        file="app/main.py",
        find="    app.add_middleware(ApiTokenMiddleware, get_token=lambda: settings.api_token)\n",
        replace="",
        tests=("tests/test_auth.py",),
    ),
    Regression(
        name="plaintext secret retrieval endpoint restored",
        file="app/routes/secrets.py",
        find=None,
        replace=(
            "\n\n@router.get(\"/{name}/value\")\n"
            "async def get_secret_value(name: str, request: Request):\n"
            "    db = request.app.state.db\n"
            "    doc = await db.secrets.find_one({\"variable_name\": name.upper()})\n"
            "    return {\"variable_name\": doc[\"variable_name\"],\n"
            "            \"value\": vault.decrypt(doc[\"encrypted_value\"])}\n"
        ),
        tests=("tests/test_auth.py",),
    ),
)


def run_tests(backend: Path, tests: tuple[str, ...]) -> subprocess.CompletedProcess:
    # "not browser": these guards must work without a browser installed.
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
         "-m", "not browser", *tests],
        cwd=backend, capture_output=True, text=True,
    )


def tail(result: subprocess.CompletedProcess, lines: int = 6) -> str:
    output = (result.stdout + result.stderr).strip().splitlines()
    return "\n".join(f"      {line}" for line in output[-lines:])


def main() -> int:
    all_tests = tuple(sorted({test for regression in REGRESSIONS for test in regression.tests}))
    problems = 0

    with tempfile.TemporaryDirectory(prefix="jabtracker-guards-") as tmp:
        workspace = Path(tmp)
        backend = workspace / "backend"
        shutil.copytree(REPO / "backend", backend, ignore=IGNORED)
        for name in ("docker-compose.yml", ".env.example"):
            shutil.copy2(REPO / name, workspace / name)

        print("Unmodified code")
        baseline = run_tests(backend, all_tests)
        if baseline.returncode != 0:
            print("  FAIL: the tests do not pass before any bug is reintroduced\n" + tail(baseline, 15))
            return 1
        print("  ok: tests pass\n")

        for regression in REGRESSIONS:
            print(f"Reintroducing: {regression.name}")
            path = backend / regression.file
            original = path.read_text(encoding="utf-8")
            if regression.find is None:
                mutated = original + regression.replace
            elif regression.find in original:
                mutated = original.replace(regression.find, regression.replace, 1)
            else:
                print(f"  FAIL: could not apply — {regression.file} no longer contains the "
                      "expected text. Update this script to match the code.")
                problems += 1
                continue

            path.write_text(mutated, encoding="utf-8")
            try:
                result = run_tests(backend, regression.tests)
            finally:
                path.write_text(original, encoding="utf-8")

            if result.returncode == 0:
                print(f"  FAIL: not caught — {' '.join(regression.tests)} still pass with the bug in place")
                problems += 1
            else:
                failed = [l for l in result.stdout.splitlines() if l.startswith(("FAILED", "ERROR"))]
                print(f"  ok: caught by {failed[0].split(' - ')[0] if failed else 'the test run'}")
            print()

    if problems:
        print(f"{problems} regression(s) would go unnoticed.")
        return 1
    print(f"All {len(REGRESSIONS)} reintroduced bugs were caught.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
