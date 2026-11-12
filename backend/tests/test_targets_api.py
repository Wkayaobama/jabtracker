"""Item 6 — targets declare what kind of board they are and how far to go.

The API validates those settings when a target is saved, so a mistake is an
error message at the form rather than a failed (or expensive) scrape later.
"""
import pytest

from app.scraping import crawl_plan
from tests.conftest import AUTH

BOARD = "https://jobs.example.com/careers"


async def create(client, **fields):
    return await client.post("/api/targets", headers=AUTH, json={"url": BOARD, "name": "Board", **fields})


async def test_supported_types_and_limits_are_published(client, app_settings):
    app_settings.max_pages_per_scrape = 42
    body = (await client.get("/api/targets/types", headers=AUTH)).json()

    assert [t["value"] for t in body["types"]] == ["single_page", "paginated"]
    assert all(t["label"] for t in body["types"])
    assert body["defaults"] == {
        "target_type": "single_page",
        "max_pages": crawl_plan.DEFAULT_MAX_PAGES,
        "max_detail_pages": crawl_plan.DEFAULT_MAX_DETAIL_PAGES,
    }
    assert body["limits"]["max_pages_per_scrape"] == 42
    assert set(body["limits"]) == {
        "max_pages_per_scrape", "max_extraction_calls_per_scrape",
        "daily_page_budget", "daily_extraction_call_budget",
    }


async def test_a_new_target_is_a_single_page_unless_told_otherwise(client):
    created = (await create(client)).json()
    assert created["target_type"] == "single_page"
    assert created["detail_url_pattern"] == "" and created["next_page_selector"] == ""

    listed = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert listed["target_type"] == "single_page" and listed["last_notices"] == []


async def test_crawl_settings_are_stored_and_can_be_changed(client, db):
    response = await create(
        client, target_type="paginated", max_pages=7,
        detail_url_pattern="https://jobs.example.com/jobs/*", max_detail_pages=40,
        next_page_selector="a.next",
    )
    assert response.status_code == 201
    target_id = response.json()["id"]

    stored = await db.scrape_targets.find_one({"url": BOARD})
    assert (stored["target_type"], stored["max_pages"], stored["max_detail_pages"]) == ("paginated", 7, 40)
    # What the scrape will actually do with it.
    plan = crawl_plan.plan_for(stored)
    assert plan.follows_pagination and plan.follows_details and plan.page_budget == 47

    updated = await client.put(
        f"/api/targets/{target_id}", headers=AUTH,
        json={"target_type": "single_page", "detail_url_pattern": ""},
    )
    assert updated.status_code == 200
    assert updated.json()["target_type"] == "single_page" and updated.json()["detail_url_pattern"] == ""
    assert crawl_plan.plan_for(await db.scrape_targets.find_one({"url": BOARD})).page_budget == 1


async def test_targets_from_before_crawl_settings_read_as_single_page(client, make_target):
    await make_target(BOARD)  # no target_type, no limits
    listed = (await client.get("/api/targets", headers=AUTH)).json()[0]
    assert listed["target_type"] == "single_page"
    assert listed["max_pages"] == crawl_plan.DEFAULT_MAX_PAGES
    assert listed["max_detail_pages"] == crawl_plan.DEFAULT_MAX_DETAIL_PAGES
    assert listed["detail_url_pattern"] == ""


@pytest.mark.parametrize(
    "fields, fragment",
    [
        ({"url": "jobs.example.com/careers"}, "http:// or https://"),
        ({"url": "file:///etc/passwd"}, "http:// or https://"),
        ({"target_type": "infinite_scroll"}, "single_page"),
        ({"target_type": "paginated", "max_pages": 0}, "greater than or equal to 1"),
        ({"target_type": "paginated", "max_pages": crawl_plan.MAX_PAGES_LIMIT + 1}, "less than or equal to"),
        ({"max_detail_pages": -1}, "greater than or equal to 0"),
        ({"detail_url_pattern": "/jobs/*"}, "full URL glob"),
        ({"next_page_selector": "a" * 301}, "at most 300"),
    ],
)
async def test_unusable_crawl_settings_are_rejected_when_saving(client, db, fields, fragment):
    response = await create(client, **fields)
    assert response.status_code == 422
    assert fragment in str(response.json()["detail"])
    assert await db.scrape_targets.count_documents({}) == 0

    # The same rules apply to an edit.
    target_id = (await create(client)).json()["id"]
    edited = await client.put(f"/api/targets/{target_id}", headers=AUTH, json=fields)
    assert edited.status_code == 422


async def test_a_scrape_takes_no_limits_from_the_request(client, make_target, app_settings):
    """The old API accepted ``max_items`` in the request body; what may be
    loaded now comes only from the target and the operator's limits."""
    app_settings.apify_token = ""
    target_id = await make_target(BOARD)
    response = await client.post(
        f"/api/scraper/run/{target_id}", headers=AUTH, json={"max_items": 100000, "max_pages": 100000}
    )
    # Refused for the missing token — the body is simply not part of the API.
    assert response.status_code == 400 and "The Apify token is not configured" in response.json()["detail"]
    schema = (await client.get("/api/openapi.json")).json()
    assert "requestBody" not in schema["paths"]["/api/scraper/run/{target_id}"]["post"]
