"""Item 5 — CI really checks what it claims to, on what the images run.

These are consistency checks between the workflow, the Dockerfiles and the
lock files: CI on a different interpreter, or installing unlocked
dependencies, would be testing something other than what ships.
"""
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"


def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def run_commands(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_ci_runs_on_every_push_and_pull_request():
    triggers = workflow().get("on") or workflow().get(True)  # YAML reads a bare `on` as True
    assert "push" in triggers and "pull_request" in triggers


def test_ci_uses_the_same_python_and_node_as_the_images():
    env = workflow()["env"]
    backend_image = re.search(r"^FROM python:(\d+\.\d+)", (REPO / "backend/Dockerfile").read_text(), re.M)
    frontend_image = re.search(r"^FROM node:(\d+)", (REPO / "frontend/Dockerfile").read_text(), re.M)
    assert env["PYTHON_VERSION"] == backend_image.group(1) == "3.12"
    assert env["NODE_VERSION"] == frontend_image.group(1)


def test_every_install_in_ci_and_in_the_images_is_locked():
    jobs = workflow()["jobs"]
    everything = "\n".join(run_commands(job) for job in jobs.values())
    everything += (REPO / "backend/Dockerfile").read_text() + (REPO / "frontend/Dockerfile").read_text()

    pip_installs = re.findall(r"pip install[^\n]*", everything)
    assert pip_installs and all("--require-hashes" in command for command in pip_installs), pip_installs
    assert "npm ci" in everything
    assert not re.search(r"npm (install|i)\b", everything), "use `npm ci`: it refuses to drift from the lockfile"
    assert (REPO / "frontend/package-lock.json").exists()


def test_ci_covers_build_import_tests_guards_and_containers():
    jobs = workflow()["jobs"]
    assert "npm run build" in run_commands(jobs["frontend"])

    backend = run_commands(jobs["backend"])
    assert "import app.main" in backend
    assert "python -m pytest" in backend
    assert "playwright install" in backend and "npm run build" in backend
    backend_env = next(step for step in jobs["backend"]["steps"] if "pytest" in step.get("run", ""))["env"]
    assert backend_env["REQUIRE_UI_TESTS"] == "1"  # skipped UI tests would be a false green
    assert "mongo" in jobs["backend"]["services"]

    assert "check_regression_guards.py" in run_commands(jobs["regression-guards"])

    containers = run_commands(jobs["containers"])
    assert "docker compose build --no-cache" in containers
    assert "docker compose up -d --wait" in containers
    assert "/api/ready" in containers


def test_one_required_check_depends_on_every_job():
    jobs = workflow()["jobs"]
    gate = jobs["ci-ok"]
    assert sorted(gate["needs"]) == sorted(name for name in jobs if name != "ci-ok")
    assert gate["if"] == "always()"  # must run (and fail) when a dependency failed


def test_regression_guard_script_names_the_bugs_from_the_remediation_plan():
    script = (REPO / "backend/scripts/check_regression_guards.py").read_text()
    for marker in ("_do_scrape", "const { $, request", "ApiTokenMiddleware", "/{name}/value"):
        assert marker in script
