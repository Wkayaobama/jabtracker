"""Behaviour of the existing CRUD/reporting routes.

These pin what the UI relies on, so dependency upgrades and refactors of the
scraping pipeline cannot silently change it.
"""
from datetime import timedelta

from app.timeutil import utcnow
from tests.conftest import AUTH

OID = "0123456789abcdef01234567"


def minimal_pdf(text: str) -> bytes:
    """A one-page PDF whose only content is ``text`` (no third-party writer)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1) + b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

async def test_targets_crud(client, db):
    created = await client.post(
        "/api/targets",
        headers=AUTH,
        json={"url": "https://jobs.example.com", "name": "Example", "goal": "backend"},
    )
    assert created.status_code == 201
    target = created.json()
    assert target["status"] == "idle" and target["job_count"] == 0
    assert target["cron_enabled"] is False and target["cron_next_run"] is None
    target_id = target["id"]

    duplicate = await client.post(
        "/api/targets", headers=AUTH, json={"url": "https://jobs.example.com", "name": "x"}
    )
    assert duplicate.status_code == 409

    listed = (await client.get("/api/targets", headers=AUTH)).json()
    assert [t["id"] for t in listed] == [target_id]

    updated = await client.put(
        f"/api/targets/{target_id}",
        headers=AUTH,
        json={"cron_enabled": True, "cron_interval_minutes": 60, "active": False},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["cron_enabled"] is True and body["active"] is False
    assert body["cron_next_run"] is not None

    assert (await client.put("/api/targets/nope", headers=AUTH, json={"name": "x"})).status_code == 400
    assert (await client.put(f"/api/targets/{OID}", headers=AUTH, json={"name": "x"})).status_code == 404
    assert (await client.put(f"/api/targets/{target_id}", headers=AUTH, json={})).status_code == 400

    intervals = (await client.get("/api/targets/cron-intervals", headers=AUTH)).json()
    assert {"minutes": 1440, "label": "Daily"} in intervals

    await db.job_postings.insert_one({"target_id": target_id, "title": "x"})
    assert (await client.delete(f"/api/targets/{target_id}", headers=AUTH)).status_code == 204
    assert await db.job_postings.count_documents({}) == 0
    assert (await client.delete(f"/api/targets/{target_id}", headers=AUTH)).status_code == 404


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

async def test_jobs_listing_filters_stats_and_delete(client, db):
    now = utcnow()
    await db.scrape_targets.insert_one({"url": "https://a.example", "active": True})
    await db.job_postings.insert_many(
        [
            {"title": "Backend Engineer", "company": "Acme", "location": "Berlin",
             "category": "Engineering", "target_id": "t1", "scraped_at": now},
            {"title": "Account Executive", "company": "Globex", "location": "Paris",
             "category": "Sales", "target_id": "t2",
             "scraped_at": now - timedelta(hours=1)},
            {"title": "Designer (C++ tooling)", "company": "Acme", "location": "Remote",
             "category": "Design", "target_id": "t1",
             "scraped_at": now - timedelta(hours=2)},
        ]
    )

    everything = (await client.get("/api/jobs", headers=AUTH)).json()
    assert everything["total"] == 3
    assert [j["title"] for j in everything["jobs"]][0] == "Backend Engineer"  # newest first
    assert all("id" in j and "_id" not in j for j in everything["jobs"])

    assert (await client.get("/api/jobs?category=Sales", headers=AUTH)).json()["total"] == 1
    assert (await client.get("/api/jobs?category=All", headers=AUTH)).json()["total"] == 3
    assert (await client.get("/api/jobs?target_id=t1", headers=AUTH)).json()["total"] == 2
    assert (await client.get("/api/jobs?search=acme", headers=AUTH)).json()["total"] == 2
    assert (await client.get("/api/jobs?search=paris", headers=AUTH)).json()["total"] == 1
    assert (await client.get("/api/jobs?limit=1&skip=1", headers=AUTH)).json()["jobs"][0][
        "title"
    ] == "Account Executive"
    assert (await client.get("/api/jobs?limit=0", headers=AUTH)).status_code == 422

    stats = (await client.get("/api/jobs/stats", headers=AUTH)).json()
    assert stats["total_jobs"] == 3 and stats["active_targets"] == 1
    assert {c["category"]: c["count"] for c in stats["categories"]} == {
        "Engineering": 1, "Sales": 1, "Design": 1,
    }

    job_id = everything["jobs"][0]["id"]
    assert (await client.delete(f"/api/jobs/{job_id}", headers=AUTH)).status_code == 204
    assert (await client.delete("/api/jobs/nope", headers=AUTH)).status_code == 400
    assert await db.job_postings.count_documents({}) == 2


# ---------------------------------------------------------------------------
# Sessions and agent configuration
# ---------------------------------------------------------------------------

async def test_sessions_listing_stats_and_delete(client, db):
    now = utcnow()
    ids = (
        await db.agent_sessions.insert_many(
            [
                {"target_id": "t1", "status": "completed", "triggered_by": "cron",
                 "new_jobs": 4, "started_at": now, "completed_at": now},
                {"target_id": "t1", "status": "error", "triggered_by": "manual",
                 "new_jobs": 0, "started_at": now - timedelta(minutes=5),
                 "error": "boom"},
                {"target_id": "t2", "status": "partial", "triggered_by": "manual",
                 "new_jobs": 3, "jobs_found": 3, "started_at": now - timedelta(minutes=9),
                 "completed_at": now - timedelta(minutes=8),
                 "partial_reasons": [{"code": "listing_page_limit", "message": "Stopped after 2 listing page(s)"}]},
            ]
        )
    ).inserted_ids

    listing = (await client.get("/api/sessions", headers=AUTH)).json()
    assert listing["total"] == 3 and listing["sessions"][0]["status"] == "completed"
    assert (await client.get("/api/sessions?status=error", headers=AUTH)).json()["total"] == 1
    assert (await client.get("/api/sessions?status=partial", headers=AUTH)).json()["total"] == 1
    assert (await client.get("/api/sessions?triggered_by=cron", headers=AUTH)).json()["total"] == 1

    # A partial run is counted as what it is: neither a complete run nor an error.
    stats = (await client.get("/api/sessions/stats", headers=AUTH)).json()
    assert stats == {
        "total": 3, "completed": 1, "partial": 1, "errors": 1, "cron_runs": 1, "manual_runs": 2,
        "total_new_jobs": 7, "success_rate": 33.3,
    }
    overview = (await client.get("/api/monitor/overview", headers=AUTH)).json()
    assert (overview["completed_sessions"], overview["partial_sessions"], overview["error_sessions"]) == (1, 1, 1)
    perf = {row["target_id"]: row for row in (await client.get("/api/monitor/target-perf", headers=AUTH)).json()}
    assert perf["t2"]["partial"] == 1 and perf["t2"]["completed"] == 0 and perf["t1"]["partial"] == 0
    audit = (await client.get("/api/monitor/audit", headers=AUTH)).json()
    events = audit["events"] if isinstance(audit, dict) else audit
    partial_event = next(event for event in events if event["type"] == "scrape_partial")
    assert partial_event["severity"] == "warning"
    assert "Scan incomplete — 3 jobs found, 3 new. Stopped after 2 listing page(s)" == partial_event["message"]

    assert (await client.delete(f"/api/sessions/{ids[0]}", headers=AUTH)).status_code == 204
    assert await db.agent_sessions.count_documents({}) == 2
    assert (await client.delete("/api/sessions", headers=AUTH)).status_code == 204
    assert await db.agent_sessions.count_documents({}) == 0


async def test_agent_config_roundtrip(client):
    default = (await client.get("/api/agent-config", headers=AUTH)).json()
    assert default["domain_focus"] == [] and default["goal"] == ""
    assert "HR recruitment" in default["system_prompt"]

    saved = await client.put(
        "/api/agent-config",
        headers=AUTH,
        json={"system_prompt": "  custom  ", "domain_focus": [" FinTech ", "", "FinTech", "Remote"],
              "goal": " senior roles "},
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["system_prompt"] == "custom"
    assert body["domain_focus"] == ["FinTech", "Remote"]
    assert body["goal"] == "senior roles"
    assert body["updated_at"]

    assert (await client.get("/api/agent-config", headers=AUTH)).json()["goal"] == "senior roles"
    reset = (await client.post("/api/agent-config/reset", headers=AUTH)).json()
    assert reset["system_prompt"] == default["system_prompt"] and reset["goal"] == ""


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

async def _job(db) -> str:
    result = await db.job_postings.insert_one(
        {"title": "Platform Engineer", "company": "Acme", "location": "Remote",
         "category": "Engineering", "description": "Run the platform",
         "tags": ["kubernetes"], "salary_range": "100k"}
    )
    return str(result.inserted_id)


async def test_documents_upload_list_download_delete(client, db):
    job_id = await _job(db)

    uploaded = await client.post(
        f"/api/documents/upload/{job_id}",
        headers=AUTH,
        files={"file": ("cv.txt", b"ten years of python", "text/plain")},
        data={"notes": "  latest  "},
    )
    assert uploaded.status_code == 201
    doc = uploaded.json()
    assert doc["filename"] == "cv.txt" and doc["size"] == 19 and doc["notes"] == "latest"
    assert doc["job_title"] == "Platform Engineer" and "file_data" not in doc

    assert (await client.get("/api/documents", headers=AUTH)).json()[0]["id"] == doc["id"]
    assert (await client.get(f"/api/documents?job_id={job_id}", headers=AUTH)).json()[0]["id"] == doc["id"]
    assert (await client.get("/api/documents?job_id=other", headers=AUTH)).json() == []
    assert (await client.get("/api/documents/counts", headers=AUTH)).json() == {job_id: 1}
    assert (await client.get("/api/documents/stats", headers=AUTH)).json() == {
        "total": 1, "total_size": 19,
    }

    download = await client.get(f"/api/documents/{doc['id']}/download", headers=AUTH)
    assert download.content == b"ten years of python"
    assert download.headers["content-type"].startswith("text/plain")

    empty = await client.post(
        f"/api/documents/upload/{job_id}", headers=AUTH, files={"file": ("e.txt", b"")}
    )
    assert empty.status_code == 400
    too_big = await client.post(
        f"/api/documents/upload/{job_id}",
        headers=AUTH,
        files={"file": ("big.bin", b"x" * (10 * 1024 * 1024 + 1))},
    )
    assert too_big.status_code == 413
    unknown_job = await client.post(
        f"/api/documents/upload/{OID}", headers=AUTH, files={"file": ("a.txt", b"a")}
    )
    assert unknown_job.status_code == 404
    assert await db.documents.count_documents({}) == 1

    assert (await client.delete(f"/api/documents/{doc['id']}", headers=AUTH)).status_code == 204
    assert (await client.delete(f"/api/documents/{doc['id']}", headers=AUTH)).status_code == 404
    assert (await client.get(f"/api/documents/{OID}/download", headers=AUTH)).status_code == 404


async def test_interview_chat_streams_with_document_and_job_context(client, db, monkeypatch, app_settings):
    app_settings.anthropic_api_key = "sk-ant-test"
    job_id = await _job(db)
    uploaded = await client.post(
        f"/api/documents/upload/{job_id}",
        headers=AUTH,
        files={"file": ("cv.pdf", minimal_pdf("Seven years of Kubernetes"), "application/pdf")},
    )
    doc_id = uploaded.json()["id"]

    seen = {}

    async def fake_stream_chat(**kwargs):
        seen.update(kwargs)
        for chunk in ("Hello", " there"):
            yield chunk

    monkeypatch.setattr("app.routes.documents.stream_chat", fake_stream_chat)

    response = await client.post(
        "/api/documents/chat",
        headers=AUTH,
        json={"doc_id": doc_id, "job_id": job_id, "message": "Top questions?",
              "history": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == (
        'data: {"text": "Hello"}\n\n'
        'data: {"text": " there"}\n\n'
        'data: {"done": true}\n\n'
    )
    assert seen["user_message"] == "Top questions?"
    assert seen["history"] == [{"role": "user", "content": "hi"}]
    # The PDF's text was extracted and placed in the prompt with the job.
    assert "Seven years of Kubernetes" in seen["system_prompt"]
    assert "TITLE: Platform Engineer" in seen["system_prompt"]

    assert (
        await client.post(
            "/api/documents/chat",
            headers=AUTH,
            json={"doc_id": OID, "job_id": job_id, "message": "x"},
        )
    ).status_code == 404


async def test_interview_chat_reports_upstream_errors_in_the_stream(client, db, monkeypatch, app_settings):
    app_settings.anthropic_api_key = "sk-ant-test"
    job_id = await _job(db)
    doc_id = (
        await client.post(
            f"/api/documents/upload/{job_id}", headers=AUTH,
            files={"file": ("cv.txt", b"text")},
        )
    ).json()["id"]

    async def failing_stream_chat(**kwargs):
        raise RuntimeError("the connection dropped")
        yield  # pragma: no cover

    monkeypatch.setattr("app.routes.documents.stream_chat", failing_stream_chat)
    response = await client.post(
        "/api/documents/chat", headers=AUTH,
        json={"doc_id": doc_id, "job_id": job_id, "message": "x"},
    )
    assert response.status_code == 200
    assert response.text == 'data: {"error": "the connection dropped"}\n\n'


# ---------------------------------------------------------------------------
# Monitoring
# ---------------------------------------------------------------------------

async def test_monitor_endpoints(client, db):
    now = utcnow()
    await db.scrape_targets.insert_one({"url": "https://a.example", "active": True})
    await db.job_postings.insert_many(
        [
            {"title": "Backend Engineer", "company": "Acme", "category": "Engineering",
             "description": "Build and run services", "target_name": "A",
             "scraped_at": now},
            {"title": "<b>??</b>", "company": "", "category": "Other",
             "description": "{{ placeholder }}", "target_name": "A", "scraped_at": now},
        ]
    )
    await db.agent_sessions.insert_many(
        [
            {"target_id": "t1", "target_name": "A", "status": "completed",
             "triggered_by": "manual", "jobs_found": 2, "new_jobs": 2,
             "started_at": now - timedelta(minutes=2), "completed_at": now},
            {"target_id": "t1", "target_name": "A", "status": "error",
             "triggered_by": "cron", "jobs_found": 0, "new_jobs": 0,
             "started_at": now - timedelta(minutes=9),
             "completed_at": now - timedelta(minutes=8), "error": "Apify failed"},
        ]
    )

    overview = (await client.get("/api/monitor/overview", headers=AUTH)).json()
    assert overview["total_jobs"] == 2 and overview["total_sessions"] == 2
    assert overview["success_rate"] == 50.0 and overview["total_new_jobs_discovered"] == 2
    assert overview["analysed_jobs"] == 0 and overview["last_scan"]

    timeline = (await client.get("/api/monitor/timeline", headers=AUTH)).json()
    assert len(timeline) == 7 and sum(day["count"] for day in timeline) == 2
    assert (await client.get("/api/monitor/timeline?days=31", headers=AUTH)).status_code == 422

    categories = (await client.get("/api/monitor/categories", headers=AUTH)).json()
    assert {c["category"] for c in categories} == {"Engineering", "Other"}

    perf = (await client.get("/api/monitor/target-perf", headers=AUTH)).json()
    assert perf[0]["total_sessions"] == 2 and perf[0]["errored"] == 1
    assert perf[0]["success_rate"] == 50.0

    analysis = (await client.post("/api/monitor/analyze", headers=AUTH)).json()
    assert analysis == {"analyzed": 2, "flagged": 1, "clean": 1, "flag_rate": 50.0}

    flagged = (await client.get("/api/monitor/hallucinations", headers=AUTH)).json()
    assert flagged["total"] == 1 and flagged["jobs"][0]["title"] == "<b>??</b>"
    assert "HTML artefacts in title" in flagged["jobs"][0]["quality_flags"]

    audit = (await client.get("/api/monitor/audit", headers=AUTH)).json()
    assert {e["type"] for e in audit} == {
        "scrape_start", "scrape_complete", "scrape_error", "hallucination",
    }
    errors = (await client.get("/api/monitor/audit?severity=error", headers=AUTH)).json()
    assert [e["message"] for e in errors] == ["Scan failed: Apify failed"]


# ---------------------------------------------------------------------------
# Builder-internal diagnostics keep working behind the token
# ---------------------------------------------------------------------------

async def test_error_log_and_analytics_summary(client):
    reported = await client.post(
        "/api/__app_errors", headers=AUTH, json={"message": "boom", "url": "/x"}
    )
    assert reported.status_code == 204
    errors = (await client.get("/api/__app_errors", headers=AUTH)).json()["errors"]
    assert any(e["message"] == "boom" for e in errors)
    assert (await client.delete("/api/__app_errors", headers=AUTH)).status_code == 204
    assert (await client.get("/api/__app_errors", headers=AUTH)).json()["errors"] == []

    summary = (await client.get("/api/__analytics/summary", headers=AUTH)).json()
    assert summary["total_pageviews"] == 0  # builder-internal paths are not counted
    await client.get("/api/jobs", headers=AUTH)
    summary = (await client.get("/api/__analytics/summary", headers=AUTH)).json()
    assert summary["total_pageviews"] == 1
    assert summary["top_paths"] == [{"count": 1, "value": "/api/jobs"}]


async def test_unhandled_errors_become_json_500s(client, db):
    """A crash inside a route is reported as JSON and lands in the error log."""
    await db.job_postings.insert_one({"title": "x", "scraped_at": "not-a-datetime"})

    response = await client.get("/api/jobs", headers=AUTH)
    assert response.status_code == 500
    assert "AttributeError" in response.json()["detail"]

    errors = (await client.get("/api/__app_errors", headers=AUTH)).json()["errors"]
    assert errors[0]["route"] == "/api/jobs" and errors[0]["status_code"] == 500
    await client.delete("/api/__app_errors", headers=AUTH)
