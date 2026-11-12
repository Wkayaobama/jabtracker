"""Item 2 — dependencies are fully locked and the environment matches the lock.

The original failure was an unpinned transitive dependency drifting to an
incompatible major version. These checks keep the lock complete and make
sure the suite is exercising exactly what Docker installs.
"""
import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.utils import canonicalize_name

BACKEND = Path(__file__).resolve().parents[1]

_PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)\s*(?:;\s*(.*?))?\s*\\?$")


def _parse_lock(filename: str) -> dict[str, dict]:
    """Return {name: {"version", "marker", "hashes"}} for a compiled lock."""
    packages: dict[str, dict] = {}
    current = None
    for raw in (BACKEND / filename).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN.match(line)
        if match:
            name, pinned, marker = match.groups()
            current = {"version": pinned, "marker": marker, "hashes": 0}
            packages[canonicalize_name(name)] = current
        elif line.startswith("--hash=sha256:") and current is not None:
            current["hashes"] += 1
        else:
            pytest.fail(f"{filename}: unexpected line (unpinned requirement?): {raw!r}")
    return packages


def _direct_requirements(filename: str) -> dict[str, str]:
    direct = {}
    for raw in (BACKEND / filename).read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name, _, pinned = line.partition("==")
        assert pinned, f"{filename}: direct dependency {line!r} is not pinned with =="
        direct[canonicalize_name(re.sub(r"\[.*\]", "", name))] = pinned
    return direct


@pytest.mark.parametrize("lock", ["requirements.txt", "requirements-dev.txt"])
def test_every_package_is_pinned_and_hashed(lock):
    packages = _parse_lock(lock)
    assert len(packages) >= 30
    unhashed = [name for name, info in packages.items() if info["hashes"] == 0]
    assert not unhashed, f"{lock}: no hashes for {unhashed}"


def test_lock_contains_every_direct_dependency_at_its_declared_version():
    lock = _parse_lock("requirements.txt")
    for name, pinned in _direct_requirements("requirements.in").items():
        assert name in lock, f"{name} is in requirements.in but not locked"
        assert lock[name]["version"] == pinned, name


def test_dev_lock_agrees_with_the_runtime_lock():
    runtime, dev = _parse_lock("requirements.txt"), _parse_lock("requirements-dev.txt")
    for name, info in runtime.items():
        assert dev[name]["version"] == info["version"], name


def test_the_incompatible_apify_combination_cannot_come_back():
    lock = _parse_lock("requirements.txt")
    assert lock["apify-client"]["version"].startswith("1.")
    # apify-client 1.x imports names that apify-shared 2.x removed.
    assert lock["apify-shared"]["version"].startswith("1.")


def test_installed_packages_match_the_lock():
    """What the tests (and therefore CI) run is what the image ships."""
    mismatches = []
    for name, info in _parse_lock("requirements-dev.txt").items():
        if info["marker"] and not Marker(info["marker"]).evaluate():
            continue  # not for this platform/interpreter
        try:
            installed = version(name)
        except PackageNotFoundError:
            mismatches.append(f"{name}: locked {info['version']}, not installed")
            continue
        if installed != info["version"]:
            mismatches.append(f"{name}: locked {info['version']}, installed {installed}")
    assert not mismatches, (
        "environment differs from requirements-dev.txt — reinstall with "
        "`pip install --require-hashes -r requirements-dev.txt`:\n" + "\n".join(mismatches)
    )


def test_image_installs_from_the_lock_on_python_312():
    dockerfile = (BACKEND / "Dockerfile").read_text()
    assert re.search(r"^FROM python:3\.12-slim", dockerfile, re.M)
    assert "--require-hashes" in dockerfile and "requirements.txt" in dockerfile
    assert "requirements.in" not in dockerfile
    # Auto-reload is a development convenience supplied by docker-compose,
    # not something the image does by default.
    assert "--reload" not in dockerfile
