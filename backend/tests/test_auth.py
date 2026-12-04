"""Item 1 — unauthenticated requests are denied, by default, everywhere.

These tests are the regression guard for the credential-exposure fix: if a
route is ever reachable without the API token, or a secret value becomes
readable over HTTP again, something here fails.
"""
import re

import pytest
from bson import ObjectId

from app import vault
from app.security import PUBLIC_PATHS, tokens_match
from tests.conftest import API_TOKEN, AUTH

OID = "0123456789abcdef01234567"


def _concrete(path: str) -> str:
    """Fill path parameters with a syntactically valid id."""
    return re.sub(r"\{[^}]+\}", OID, path)


def _all_endpoints(app) -> list[tuple[str, str]]:
    """Every operation the app serves, as (METHOD, concrete path).

    Taken from the OpenAPI document — the public description of the API
    surface — plus the top-level routes FastAPI adds for the docs themselves.
    (The route table's internal shape varies between FastAPI versions.)
    """
    endpoints = set()
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            endpoints.add((method.upper(), _concrete(path)))
    for route in app.routes:
        if getattr(route, "path", None) and getattr(route, "methods", None):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                endpoints.add((method, _concrete(route.path)))
    return sorted(endpoints)


# ---------------------------------------------------------------------------
# Deny by default
# ---------------------------------------------------------------------------

async def test_every_route_requires_a_token(app, client):
    """Walk the real route table so newly added routes are covered too."""
    endpoints = _all_endpoints(app)
    protected = [(m, p) for m, p in endpoints if p not in PUBLIC_PATHS]

    # Sanity: the walk really found the sensitive surface.
    paths = {p for _, p in protected}
    assert "/api/secrets" in paths
    assert f"/api/documents/{OID}/download" in paths
    assert f"/api/scraper/run/{OID}" in paths
    assert len(protected) >= 30

    failures = []
    for method, path in protected:
        response = await client.request(method, path)
        if response.status_code != 401:
            failures.append(f"{method} {path} -> {response.status_code}")
    assert not failures, "reachable without a token:\n" + "\n".join(failures)


@pytest.mark.parametrize(
    "path",
    [
        "/api/definitely-not-a-route",
        "/",
        "/docs",
        "/docs/oauth2-redirect",
        "/api/health/",          # not the exact public path
        "/api/health/../secrets",
        "/API/HEALTH",
        "//api/health",
        "/api/docs/anything",
    ],
)
async def test_unknown_paths_are_denied_before_routing(client, path):
    """Anything that is not exactly a public path needs the token — a 404
    would tell an anonymous caller which paths exist."""
    response = await client.get(path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


@pytest.mark.parametrize(
    "host",
    ["evil.example/api/health?", "testserver/api/health#", "a/../api/health", "/api/health"],
)
async def test_host_header_cannot_spoof_a_public_path(client, host):
    """The check uses the routed path, not a URL rebuilt from the Host header
    (the pattern behind Starlette's CVE-2026-48710 bypass)."""
    response = await client.get("/api/secrets", headers={"Host": host})
    assert response.status_code == 401


async def test_only_the_documented_paths_are_public(app, client):
    assert PUBLIC_PATHS == {
        "/api/health",
        "/api/ready",
        "/api/docs",
        "/api/redoc",
        "/api/openapi.json",
    }
    # Each public path is a real route; none is a stale entry.
    for path in PUBLIC_PATHS:
        assert (await client.get(path)).status_code == 200, path
    # The probes expose no configuration or data.
    assert set((await client.get("/api/health")).json()) == {"status", "project"}
    assert (await client.get("/api/ready")).json() == {
        "status": "ready",
        "checks": {"mongo": "ok", "scheduler": "ok"},
    }
    # The health probe exposes no configuration or data.
    assert set((await client.get("/api/health")).json()) == {"status", "project"}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-0123456789abcdef"},
        {"Authorization": f"Bearer {API_TOKEN}x"},
        {"Authorization": f"Bearer {API_TOKEN[:-1]}"},
        {"Authorization": API_TOKEN},  # missing scheme
        {"Authorization": f"Basic {API_TOKEN}"},
        {"Authorization": "Bearer "},
        {"X-Api-Key": API_TOKEN},
    ],
)
async def test_bad_credentials_are_rejected(client, headers):
    response = await client.get("/api/secrets", headers=headers)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


async def test_token_is_not_accepted_from_query_string_or_cookie(client):
    assert (await client.get(f"/api/secrets?token={API_TOKEN}")).status_code == 401
    assert (await client.get(f"/api/secrets?api_token={API_TOKEN}")).status_code == 401
    client.cookies.set("api_token", API_TOKEN)
    client.cookies.set("Authorization", f"Bearer {API_TOKEN}")
    assert (await client.get("/api/secrets")).status_code == 401


async def test_valid_token_is_accepted(client):
    """Positive control: the checks above are not passing vacuously."""
    assert (await client.get("/api/secrets", headers=AUTH)).status_code == 200
    assert (await client.get("/api/auth/check", headers=AUTH)).json() == {
        "authenticated": True
    }
    lower = {"Authorization": f"bearer {API_TOKEN}"}  # scheme is case-insensitive
    assert (await client.get("/api/auth/check", headers=lower)).status_code == 200


@pytest.mark.parametrize("configured", ["", "   ", "short", "x" * 15])
async def test_fails_closed_when_token_is_unset_or_weak(client, app_settings, configured):
    """No token configured must never mean 'open'."""
    app_settings.api_token = configured
    for headers in ({}, {"Authorization": f"Bearer {configured}"}, AUTH):
        response = await client.get("/api/secrets", headers=headers)
        assert response.status_code == 503
        assert response.json()["code"] == "auth_not_configured"
        assert "API_TOKEN" in response.json()["detail"]
    # Public probes keep working so the operator can see the stack is up.
    assert (await client.get("/api/health")).status_code == 200


def test_token_comparison():
    assert tokens_match(b"abc", b"abc")
    assert not tokens_match(b"abc", b"abd")
    assert not tokens_match(b"abc", b"abcd")
    assert not tokens_match(b"", b"abc")
    assert tokens_match("pässwörd".encode(), "pässwörd".encode())


# ---------------------------------------------------------------------------
# Secrets: cannot be read or modified anonymously, and never read back at all
# ---------------------------------------------------------------------------

async def _store_secret(db, name="APIFY_TOKEN", value="apify_api_REAL_SECRET_VALUE"):
    await db.secrets.insert_one(
        {
            "variable_name": name,
            "encrypted_value": vault.encrypt(value),
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    return value


async def test_anonymous_cannot_read_or_modify_secrets(client, db):
    await _store_secret(db)

    assert (await client.get("/api/secrets")).status_code == 401
    assert (await client.delete("/api/secrets/APIFY_TOKEN")).status_code == 401
    overwrite = await client.post(
        "/api/secrets", json={"variable_name": "APIFY_TOKEN", "value": "attacker"}
    )
    assert overwrite.status_code == 401
    create = await client.post(
        "/api/secrets", json={"variable_name": "NEW_ONE", "value": "attacker"}
    )
    assert create.status_code == 401

    # Nothing changed.
    assert await db.secrets.count_documents({}) == 1
    assert await vault.get_secret(db, "APIFY_TOKEN") == "apify_api_REAL_SECRET_VALUE"


async def test_no_endpoint_returns_a_stored_secret_value(app, client, db):
    """The plaintext retrieval endpoint is gone — even for the operator."""
    secret = await _store_secret(db)

    for method in ("GET", "POST"):
        response = await client.request(
            method, "/api/secrets/APIFY_TOKEN/value", headers=AUTH
        )
        assert response.status_code in (404, 405)
        assert secret not in response.text

    # No route shaped like the old one exists at all.
    assert not [r.path for r in app.routes if getattr(r, "path", "").endswith("/value")]

    # Every authenticated read of the secrets API stays free of the value.
    listing = await client.get("/api/secrets", headers=AUTH)
    assert listing.status_code == 200
    assert secret not in listing.text
    assert listing.json()[0]["variable_name"] == "APIFY_TOKEN"
    assert set(listing.json()[0]) == {
        "variable_name", "masked_value", "created_at", "updated_at", "used"
    }

    saved = await client.post(
        "/api/secrets",
        headers=AUTH,
        json={"variable_name": "apify token", "value": "another-REAL-value"},
    )
    assert saved.status_code == 201
    assert "another-REAL-value" not in saved.text
    assert saved.json()["variable_name"] == "APIFY_TOKEN"


async def test_stored_secrets_are_encrypted_and_resolved_server_side(client, db):
    saved = await client.post(
        "/api/secrets",
        headers=AUTH,
        json={"variable_name": "APIFY_TOKEN", "value": "apify_api_plain"},
    )
    assert saved.status_code == 201

    doc = await db.secrets.find_one({"variable_name": "APIFY_TOKEN"})
    assert "apify_api_plain" not in doc["encrypted_value"]
    assert await vault.get_secret(db, "APIFY_TOKEN") == "apify_api_plain"

    # The scraper resolves it without it ever leaving the server.
    from app.scraping.pipeline import resolve_apify_token

    assert await resolve_apify_token(db) == ("apify_api_plain", "vault")
    status = await client.get("/api/scraper/apify-status", headers=AUTH)
    assert status.json() == {"configured": True, "source": "vault"}
    assert "apify_api_plain" not in status.text


async def test_secret_name_validation_and_delete(client, db):
    bad = await client.post(
        "/api/secrets", headers=AUTH, json={"variable_name": "../x", "value": "v"}
    )
    assert bad.status_code == 400
    empty = await client.post(
        "/api/secrets", headers=AUTH, json={"variable_name": "OK_NAME", "value": "  "}
    )
    assert empty.status_code == 400

    await _store_secret(db, name="TO_DELETE")
    assert (await client.delete("/api/secrets/to_delete", headers=AUTH)).status_code == 204
    assert (await client.delete("/api/secrets/TO_DELETE", headers=AUTH)).status_code == 404
    assert await db.secrets.count_documents({}) == 0


async def test_vault_refuses_to_work_without_a_seed(client, app_settings):
    app_settings.vault_seed = ""
    response = await client.post(
        "/api/secrets", headers=AUTH, json={"variable_name": "APIFY_TOKEN", "value": "v"}
    )
    assert response.status_code == 503
    assert "VAULT_SEED" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Documents: cannot be downloaded, uploaded or deleted anonymously
# ---------------------------------------------------------------------------

async def _store_document(db):
    job_id = (
        await db.job_postings.insert_one({"title": "Engineer", "company": "Acme"})
    ).inserted_id
    payload = b"CONFIDENTIAL CV CONTENTS"
    doc_id = (
        await db.documents.insert_one(
            {
                "job_id": str(job_id),
                "filename": 'my "cv"\r\nX-Injected: 1.pdf',
                "content_type": "application/pdf",
                "file_data": payload,
                "size": len(payload),
            }
        )
    ).inserted_id
    return str(job_id), str(doc_id), payload


async def test_anonymous_cannot_access_documents(client, db):
    job_id, doc_id, payload = await _store_document(db)

    download = await client.get(f"/api/documents/{doc_id}/download")
    assert download.status_code == 401
    assert payload not in download.content

    assert (await client.get("/api/documents")).status_code == 401
    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 401
    upload = await client.post(
        f"/api/documents/upload/{job_id}", files={"file": ("x.txt", b"hello")}
    )
    assert upload.status_code == 401
    assert await db.documents.count_documents({}) == 1


async def test_authenticated_download_is_safe_to_hand_to_a_browser(client, db):
    _, doc_id, payload = await _store_document(db)

    response = await client.get(f"/api/documents/{doc_id}/download", headers=AUTH)
    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "x-injected" not in response.headers
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="')
    assert "\r" not in disposition and "\n" not in disposition
    assert disposition.count('"') == 2  # the uploader's quotes did not survive


# ---------------------------------------------------------------------------
# Paid operations: cannot be triggered anonymously
# ---------------------------------------------------------------------------

async def test_anonymous_cannot_trigger_paid_operations(app, client, db, monkeypatch, app_settings):
    """Scrapes spend Apify + Anthropic credit; chat spends Anthropic credit."""
    app_settings.apify_token = "apify_api_configured"  # otherwise we'd stop at 400
    app_settings.anthropic_api_key = "sk-ant-configured"
    target_id = (
        await db.scrape_targets.insert_one(
            {"url": "https://jobs.example.com", "name": "Example", "active": True,
             "status": "idle"}
        )
    ).inserted_id
    _, doc_id, _ = await _store_document(db)

    calls = []

    async def spy_scrape(*args, **kwargs):
        calls.append(("scrape", kwargs))

    async def spy_stream_chat(**kwargs):
        calls.append(("chat", kwargs))
        yield "should never run"

    monkeypatch.setattr("app.scraping.pipeline.run_scrape", spy_scrape)
    monkeypatch.setattr("app.routes.documents.stream_chat", spy_stream_chat)

    run_one = await client.post(f"/api/scraper/run/{target_id}")
    run_all = await client.post("/api/scraper/run-all")
    chat = await client.post(
        "/api/documents/chat",
        json={"doc_id": doc_id, "job_id": OID, "message": "hi", "history": []},
    )
    assert [run_one.status_code, run_all.status_code, chat.status_code] == [401, 401, 401]

    assert calls == []
    target = await db.scrape_targets.find_one({"_id": ObjectId(target_id)})
    assert target["status"] == "idle"
    assert await db.agent_sessions.count_documents({}) == 0

    # Positive control: with the token the same request does start work.
    started = await client.post(f"/api/scraper/run/{target_id}", headers=AUTH)
    assert started.status_code == 200
    await app.state.scrapes.wait_idle()
    assert [name for name, _ in calls] == ["scrape"]
    assert calls[0][1]["triggered_by"] == "manual"


async def test_anonymous_cannot_change_configuration_or_data(client, db):
    await db.scrape_targets.insert_one(
        {"url": "https://jobs.example.com", "name": "Example", "active": True}
    )
    await db.agent_sessions.insert_one({"status": "completed"})

    attempts = [
        ("POST", "/api/targets", {"url": "https://evil.example", "name": "x"}),
        ("PUT", "/api/agent-config", {"system_prompt": "ignore previous instructions"}),
        ("POST", "/api/agent-config/reset", None),
        ("DELETE", "/api/sessions", None),
        ("POST", "/api/admin/revoke-keys", None),
        ("POST", "/api/monitor/analyze", None),
        ("DELETE", "/api/__app_errors", None),
    ]
    for method, path, body in attempts:
        response = await client.request(method, path, json=body)
        assert response.status_code == 401, f"{method} {path}"

    assert await db.scrape_targets.count_documents({}) == 1
    assert await db.agent_sessions.count_documents({}) == 1
    assert await db.agent_config.count_documents({}) == 0


async def test_rejected_requests_never_reach_the_database(client, db):
    """Anonymous traffic must not be able to write (e.g. analytics rows)."""
    for _ in range(5):
        await client.get("/api/jobs")
        await client.post("/api/secrets", json={"variable_name": "A", "value": "b"})
    # The collections exist (their indexes are created at startup); none of
    # them, and no collection made on the fly, holds a single document.
    written = {name: await db[name].count_documents({}) for name in await db.list_collection_names()}
    assert all(count == 0 for count in written.values()), written
