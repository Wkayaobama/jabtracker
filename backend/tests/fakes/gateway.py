"""In-memory stand-in for ApifyGateway, for testing the pipeline's decisions
without HTTP. (tests/test_apify_gateway.py covers the real gateway.)"""
from __future__ import annotations

from typing import Any

from app.scraping.apify_gateway import ActorRun, PageRecord, parse_page_record


def ok_page(url: str, text: str, *, title: str = "Careers", **fields: Any) -> dict[str, Any]:
    """A dataset record as Web Scraper stores it for a processed page.

    ``fields`` are the extra values the page function returns: kind, pageNo,
    links (``[{ref, url}]``), nextUrl, nextEnqueued, detailLinksSkipped.
    """
    return {
        "url": url, "loadedUrl": url, "title": title, "text": text,
        "kind": "listing", "pageNo": 1, "links": [], "linksOmitted": 0,
        "nextUrl": None, "nextEnqueued": False,
        "detailLinksFound": 0, "detailLinksSkipped": 0,
        **fields,
        "#error": False,
        "#debug": {"requestId": "r1", "url": url, "loadedUrl": url, "method": "GET",
                   "retryCount": 0, "errorMessages": None, "statusCode": 200},
    }


def failed_page(url: str, *messages: str, status: int | None = None) -> dict[str, Any]:
    """A dataset record for a request that failed after its retries."""
    return {
        "#error": True,
        "#debug": {"requestId": "r1", "url": url, "loadedUrl": url, "method": "GET",
                   "retryCount": 2, "errorMessages": list(messages), "statusCode": status},
    }


class FakeGateway:
    def __init__(
        self,
        *,
        items: list[dict[str, Any]] | None = None,
        status: str = "SUCCEEDED",
        status_message: str | None = None,
        dataset_id: str | None = "dataset-1",
        log: str = "",
        start_error: Exception | None = None,
        never_finishes: bool = False,
    ) -> None:
        self.items = items or []
        self.status = status
        self.status_message = status_message
        self.dataset_id = dataset_id
        self.log = log
        self.start_error = start_error
        self.never_finishes = never_finishes
        self.started: list[dict[str, Any]] = []
        self.aborted: list[str] = []
        self.waits: list[int] = []
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True

    async def start_web_scraper(self, actor_input, *, timeout_secs, memory_mbytes=None) -> ActorRun:
        if self.start_error:
            raise self.start_error
        self.started.append(
            {"input": actor_input, "timeout_secs": timeout_secs, "memory_mbytes": memory_mbytes}
        )
        return ActorRun(id="run-1", status="RUNNING", dataset_id=self.dataset_id)

    async def wait_for_finish(self, run_id: str, *, wait_secs: int) -> ActorRun:
        self.waits.append(wait_secs)
        if self.never_finishes:
            return ActorRun(id=run_id, status="RUNNING", dataset_id=self.dataset_id)
        return ActorRun(
            id=run_id, status=self.status, status_message=self.status_message,
            exit_code=0 if self.status == "SUCCEEDED" else 1,
            dataset_id=self.dataset_id, usage_usd=0.02,
        )

    async def abort(self, run_id: str) -> None:
        self.aborted.append(run_id)

    async def page_records(self, dataset_id: str, *, limit: int) -> list[PageRecord]:
        return [parse_page_record(item) for item in self.items[:limit]]

    async def log_tail(self, run_id: str, *, max_chars: int = 1500) -> str:
        return self.log[-max_chars:]


class HeldGateway(FakeGateway):
    """A gateway whose runs stay RUNNING until the test calls ``release()``.

    One instance is shared by every scrape in a test, so ``peak`` shows how
    many Actor runs were ever in flight at the same time.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        import asyncio

        self._gate = asyncio.Event()
        self.entered = asyncio.Event()
        self.active = 0
        self.peak = 0

    async def wait_for_finish(self, run_id: str, *, wait_secs: int) -> ActorRun:
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.entered.set()
        try:
            await self._gate.wait()
        finally:
            self.active -= 1
        return await super().wait_for_finish(run_id, wait_secs=wait_secs)

    def release(self) -> None:
        self._gate.set()
