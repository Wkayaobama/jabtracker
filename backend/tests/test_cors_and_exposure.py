"""Item 1 — CORS is limited to configured origins and the default
deployment publishes its ports on loopback only."""
import re
from pathlib import Path

import httpx
import pytest
import yaml

from app.config import Settings, _parse_origins
from tests.conftest import AUTH

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWED = "https://jobs.example.com"


async def _client_with_origins(db, app_settings, origins: str) -> httpx.AsyncClient:
    from app.main import create_app

    app_settings.cors_allowed_origins = origins
    application = create_app()
    application.state.db = db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://testserver"
    )


def _preflight(origin: str) -> dict:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    }


async def test_no_cross_origin_access_by_default(db, app_settings):
    async with await _client_with_origins(db, app_settings, "") as client:
        preflight = await client.options(
            "/api/secrets", headers=_preflight("https://evil.example")
        )
        assert preflight.status_code == 400
        assert "access-control-allow-origin" not in preflight.headers

        actual = await client.get(
            "/api/secrets", headers={**AUTH, "Origin": "https://evil.example"}
        )
        assert actual.status_code == 200
        assert "access-control-allow-origin" not in actual.headers


async def test_only_configured_origins_are_allowed(db, app_settings):
    async with await _client_with_origins(db, app_settings, f"{ALLOWED}/, ") as client:
        ok = await client.options("/api/secrets", headers=_preflight(ALLOWED))
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == ALLOWED
        assert "access-control-allow-credentials" not in ok.headers
        allowed_methods = {m.strip() for m in ok.headers["access-control-allow-methods"].split(",")}
        assert allowed_methods == {"GET", "POST", "PUT", "DELETE"}

        other = await client.options(
            "/api/secrets", headers=_preflight("https://evil.example")
        )
        assert other.status_code == 400
        assert "access-control-allow-origin" not in other.headers

        # A rejected (unauthenticated) request from an allowed origin still
        # carries CORS headers, so the browser can show the 401 to the page.
        denied = await client.get("/api/secrets", headers={"Origin": ALLOWED})
        assert denied.status_code == 401
        assert denied.headers["access-control-allow-origin"] == ALLOWED


@pytest.mark.parametrize(
    "value",
    ["*", "https://*.example.com", "null", "jobs.example.com", "https://a.example/path",
     "ftp://a.example", "https://ok.example, *"],
)
def test_wildcard_and_malformed_origins_are_refused_at_startup(value):
    with pytest.raises(ValueError):
        _parse_origins(value)
    with pytest.raises(ValueError):
        Settings(cors_allowed_origins=value)


def test_origin_parsing():
    assert _parse_origins("") == []
    assert _parse_origins("https://a.example, http://localhost:5173/ ,https://a.example") == [
        "https://a.example",
        "http://localhost:5173",
    ]


# ---------------------------------------------------------------------------
# Default deployment is local-only
# ---------------------------------------------------------------------------

_VAR = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def _interpolate(value: str, env: dict[str, str]) -> str:
    """Resolve ${VAR:-default} the way docker compose does."""
    return _VAR.sub(lambda m: env.get(m.group(1)) or (m.group(2) or ""), value)


def _compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())


def _env_example() -> dict[str, str]:
    env = {}
    for line in (REPO_ROOT / ".env.example").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


@pytest.mark.parametrize("env_source", ["no .env file", ".env.example"])
def test_published_ports_bind_to_loopback_by_default(env_source):
    env = {} if env_source == "no .env file" else _env_example()
    published = []
    for name, service in _compose()["services"].items():
        for mapping in service.get("ports", []):
            assert isinstance(mapping, str), "use the short string syntax for ports"
            resolved = _interpolate(mapping, env)
            parts = resolved.split(":")
            assert len(parts) == 3, (
                f"{name}: port mapping {mapping!r} has no host address, so Docker "
                "would publish it on every interface"
            )
            assert parts[0] == "127.0.0.1", f"{name} publishes on {parts[0]}"
            published.append(name)
    assert sorted(published) == ["backend", "frontend"]


def test_database_is_not_published():
    mongo = _compose()["services"]["mongo"]
    assert "ports" not in mongo
    assert "network_mode" not in mongo


def test_bind_address_can_be_overridden_deliberately():
    """The override exists (it is the documented way to expose the app) and is
    the only thing that changes the bind address."""
    mapping = _compose()["services"]["backend"]["ports"][0]
    assert _interpolate(mapping, {"BIND_ADDRESS": "0.0.0.0"}).startswith("0.0.0.0:")
