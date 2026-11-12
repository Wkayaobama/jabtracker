"""Everything this app knows about Apify lives here.

It is the only module that imports ``apify_client``. The rest of the app
works with the small dataclasses below, so the SDK can be upgraded (or
replaced) by changing this one file, and the pipeline can be tested without
it.

The Actor is ``apify/web-scraper``. Its input fields and the shape of its
dataset records are taken from the Actor's published input schema and README
(https://apify.com/apify/web-scraper).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from apify_client import ApifyClientAsync
from apify_client._errors import ApifyApiError, ApifyClientError

if TYPE_CHECKING:
    from app.scraping.crawl_plan import CrawlPlan

ACTOR_ID = "apify/web-scraper"

# Pages the Actor works on at once: enough to be quick, few enough to be a
# polite visitor and to keep the run's memory use predictable.
MAX_CONCURRENCY = 5

# https://docs.apify.com/platform/actors/running/runs-and-builds#lifecycle
TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"})

PAGE_FUNCTION = (Path(__file__).with_name("page_function.js")).read_text(encoding="utf-8")


class ApifyError(Exception):
    """An Apify failure, worded for the operator who has to fix it."""


@dataclass(frozen=True)
class ActorRun:
    id: str
    status: str
    status_message: str | None = None
    exit_code: int | None = None
    dataset_id: str | None = None
    usage_usd: float | None = None

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def succeeded(self) -> bool:
        return self.status == "SUCCEEDED"

    @property
    def console_url(self) -> str:
        return f"https://console.apify.com/actors/runs/{self.id}"


@dataclass(frozen=True)
class PageRecord:
    """One dataset record: what the page function returned for one page, or
    the error Web Scraper recorded when the page could not be processed."""

    url: str
    loaded_url: str
    title: str
    text: str
    status_code: int | None
    failed: bool
    error_messages: tuple[str, ...] = ()
    # "listing" or "detail" (the page of one posting).
    kind: str = "listing"
    page_no: int = 1
    # Link number -> URL, for the [L12] markers in ``text``.
    links: dict[int, str] = field(default_factory=dict)
    links_omitted: int = 0
    # The next listing page this page pointed at, and whether it was queued.
    next_url: str | None = None
    next_enqueued: bool = False
    # Posting links found here that were not queued because of the limit.
    detail_links_skipped: int = 0
    # Every URL this page queued for loading.
    enqueued: tuple[str, ...] = ()

    @property
    def source_url(self) -> str:
        """Where this page's content actually came from."""
        return self.loaded_url or self.url


def build_actor_input(plan: "CrawlPlan") -> dict[str, Any]:
    """Input for one run. Every key is a field of the Actor's input schema.

    The Actor itself follows no links (empty ``linkSelector``): the page
    function queues exactly the pages the plan allows, so ``customData`` is
    where the plan travels.
    """
    return {
        "runMode": "PRODUCTION",
        "startUrls": [{"url": plan.start_url, "userData": {"kind": "listing", "pageNo": 1}}],
        "pageFunction": PAGE_FUNCTION,
        "linkSelector": "",
        "injectJQuery": False,
        "customData": {
            "followPagination": plan.follows_pagination,
            "maxListingPages": plan.max_listing_pages,
            "nextPageSelector": plan.next_page_selector,
            "detailUrlPattern": plan.detail_url_pattern if plan.follows_details else "",
            "maxDetailPages": plan.max_detail_pages,
        },
        "proxyConfiguration": {"useApifyProxy": True},
        # The platform's own stop, in case the page function misbehaves.
        "maxPagesPerCrawl": plan.page_budget,
        "maxResultsPerCrawl": plan.page_budget,
        "maxConcurrency": MAX_CONCURRENCY,
        "maxRequestRetries": 2,
        "pageLoadTimeoutSecs": 60,
        "pageFunctionTimeoutSecs": 60,
        "waitUntil": ["networkidle2"],
    }


def parse_page_record(item: dict[str, Any]) -> PageRecord:
    """Web Scraper adds ``#error`` and ``#debug`` to every record; a page whose
    load or page function failed has ``#error: true`` and no result fields."""
    debug = item.get("#debug") or {}
    messages = debug.get("errorMessages") or []
    if isinstance(messages, str):
        messages = [messages]
    messages = [str(m) for m in messages]
    url = str(item.get("url") or debug.get("url") or "")
    status_code = debug.get("statusCode")
    failed = bool(item.get("#error"))
    # A 4xx/5xx page that still rendered (e.g. a styled 404) is not a result.
    if not failed and isinstance(status_code, int) and status_code >= 400:
        failed = True
        messages.append(f"The page answered with HTTP {status_code}.")
    return PageRecord(
        url=url,
        loaded_url=str(item.get("loadedUrl") or debug.get("loadedUrl") or url),
        title=str(item.get("title") or ""),
        text=str(item.get("text") or ""),
        status_code=status_code if isinstance(status_code, int) else None,
        failed=failed,
        error_messages=tuple(messages),
        kind="detail" if item.get("kind") == "detail" else "listing",
        page_no=_as_int(item.get("pageNo"), 1),
        links=_parse_links(item.get("links")),
        links_omitted=_as_int(item.get("linksOmitted"), 0),
        next_url=str(item["nextUrl"]) if item.get("nextUrl") else None,
        next_enqueued=bool(item.get("nextEnqueued")),
        detail_links_skipped=_as_int(item.get("detailLinksSkipped"), 0),
        enqueued=tuple(
            url for url in (item.get("enqueued") if isinstance(item.get("enqueued"), list) else [])
            if isinstance(url, str) and url
        ),
    )


def _as_int(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _parse_links(raw: Any) -> dict[int, str]:
    """``[{ref, url}, ...]`` -> ``{ref: url}``, keeping only http(s) URLs."""
    links: dict[int, str] = {}
    if not isinstance(raw, list):
        return links
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        ref, url = entry.get("ref"), entry.get("url")
        if (
            isinstance(ref, int) and not isinstance(ref, bool)
            and isinstance(url, str) and url.lower().startswith(("http://", "https://"))
        ):
            links[ref] = url
    return links


def _to_run(data: dict[str, Any] | None) -> ActorRun:
    if not data or not data.get("id"):
        raise ApifyError("Apify returned no run information.")
    return ActorRun(
        id=data["id"],
        status=str(data.get("status") or "UNKNOWN"),
        status_message=data.get("statusMessage"),
        exit_code=data.get("exitCode"),
        dataset_id=data.get("defaultDatasetId"),
        usage_usd=data.get("usageTotalUsd"),
    )


def _explain(exc: Exception, doing: str) -> ApifyError:
    """Turn an SDK/transport exception into an actionable message."""
    if isinstance(exc, ApifyApiError):
        status, kind = exc.status_code, exc.type or "error"
        detail = (exc.message or "").strip()
        if status == 401:
            return ApifyError(
                "Apify rejected the API token (401). Check APIFY_TOKEN in .env, "
                "or the value saved as APIFY_TOKEN on the Secrets page."
            )
        if status in (402, 403):
            return ApifyError(
                f"Apify refused to {doing} ({status} {kind}): {detail} Check the "
                "account's plan, remaining credit and proxy access in the Apify "
                "console."
            )
        if status == 404:
            return ApifyError(f"Apify could not {doing} (404 {kind}): {detail}")
        if status == 429:
            return ApifyError(
                f"Apify rate limit reached while trying to {doing}; try again shortly."
            )
        return ApifyError(f"Apify could not {doing} ({status} {kind}): {detail}")
    if isinstance(exc, (httpx.HTTPError, ApifyClientError, OSError)):
        return ApifyError(
            f"Could not reach the Apify API to {doing} ({type(exc).__name__}: {exc}). "
            "Check the backend's network access."
        )
    return ApifyError(f"Unexpected error while trying to {doing}: {exc}")


class ApifyGateway:
    def __init__(
        self,
        token: str,
        *,
        api_url: str | None = None,
        max_retries: int = 5,
        min_delay_between_retries_millis: int = 500,
    ) -> None:
        # The SDK retries network errors, 429 and 5xx with exponential
        # backoff; five retries rides out a blip (~15s) without leaving a
        # scrape stuck for minutes when Apify is really unreachable. (It
        # reads 0 as "use the default of 8", so 1 is the smallest setting.)
        self._client = ApifyClientAsync(
            token=token,
            api_url=api_url,
            max_retries=max_retries,
            min_delay_between_retries_millis=min_delay_between_retries_millis,
        )

    async def aclose(self) -> None:
        """Release the SDK's HTTP connections."""
        await self._client.http_client.httpx_async_client.aclose()

    async def start_web_scraper(
        self,
        actor_input: dict[str, Any],
        *,
        timeout_secs: int,
        memory_mbytes: int | None = None,
    ) -> ActorRun:
        """Start a run and return immediately with its id."""
        try:
            data = await self._client.actor(ACTOR_ID).start(
                run_input=actor_input,
                timeout_secs=timeout_secs,
                memory_mbytes=memory_mbytes,
            )
        except Exception as exc:
            raise _explain(exc, "start the Web Scraper run") from exc
        return _to_run(data)

    async def wait_for_finish(self, run_id: str, *, wait_secs: int) -> ActorRun:
        """Wait up to ``wait_secs`` for the run to reach a terminal status.

        Returns the run as last seen; check ``finished`` — it is False if the
        wait elapsed first.
        """
        try:
            data = await self._client.run(run_id).wait_for_finish(wait_secs=wait_secs)
        except Exception as exc:
            raise _explain(exc, f"check run {run_id}") from exc
        if data is None:
            raise ApifyError(f"Apify no longer knows run {run_id}.")
        return _to_run(data)

    async def abort(self, run_id: str) -> None:
        try:
            await self._client.run(run_id).abort()
        except Exception as exc:
            raise _explain(exc, f"abort run {run_id}") from exc

    async def page_records(self, dataset_id: str, *, limit: int) -> list[PageRecord]:
        try:
            return [
                parse_page_record(item)
                async for item in self._client.dataset(dataset_id).iterate_items(limit=limit)
            ]
        except Exception as exc:
            raise _explain(exc, f"read the results in dataset {dataset_id}") from exc

    async def log_tail(self, run_id: str, *, max_chars: int = 1500) -> str:
        """Last part of the run log, for error reports. Never raises."""
        try:
            log = await self._client.run(run_id).log().get()
        except Exception:
            return ""
        return (log or "").strip()[-max_chars:]
