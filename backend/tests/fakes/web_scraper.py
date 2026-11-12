"""A local stand-in for the ``apify/web-scraper`` Actor.

It loads pages in a real Chromium and runs the *real* page function against
them, so tests exercise the JavaScript this app sends to Apify.

Only behaviour the app relies on is reproduced, and each piece follows the
Actor's published README / source (github.com/apify/actor-scraper):

* The page function runs inside the page and receives a ``context`` whose
  properties are exactly those of the Actor's browser-side Context class:
  input, env, customData, request, response, globalStore, log, getValue,
  setValue, saveSnapshot, skipLinks, enqueueRequest, waitFor — plus jQuery
  only when ``injectJQuery`` is on (not supported here: the emulator refuses
  such input rather than guess).
* Each result is stored with ``#error`` / ``#debug`` metadata. If the page
  load or the page function throws, the request is retried
  ``maxRequestRetries`` times and then stored as ``#error: true`` with the
  messages in ``#debug.errorMessages`` — and the run still ends SUCCEEDED.
* ``maxPagesPerCrawl`` bounds the pages loaded and ``maxResultsPerCrawl`` the
  records stored. Requests added with ``context.enqueueRequest`` are
  de-duplicated by URL and carry their ``userData`` to the page function.
* ``context.globalStore`` is one store for the whole run, shared by every
  page function invocation.
* Responses with status 401/403/429 are treated as blocked and >=500 as
  errors (Crawlee's defaults); other statuses reach the page function.

Link-selector crawling (``linkSelector`` / globs / pseudo-URLs) is not
implemented; input that asks for it is rejected.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urldefrag

from playwright.async_api import Browser, Error as PlaywrightError, async_playwright

BLOCKED_STATUS_CODES = {401, 403, 429}

_WAIT_UNTIL = {
    "domcontentloaded": "domcontentloaded",
    "load": "load",
    "networkidle2": "networkidle",
    "networkidle0": "networkidle",
}

# Evaluated in the page. Builds the context and calls the page function the
# way the Actor does: errors are captured and reported, not thrown across.
_RUNNER = """
async ({ source, request, response, customData, input, env }) => {
    // The store lives outside the page (in the Actor's Node process), which
    // is what lets page function invocations share state across pages.
    const stored = async (key) => {
        const raw = await window.__ws_store_get(String(key));
        return raw === null ? undefined : JSON.parse(raw);
    };
    const context = {
        input,
        env,
        customData,
        request,
        response,
        globalStore: {
            get: stored,
            set: async (k, v) => { await window.__ws_store_set(String(k), JSON.stringify(v)); },
            has: async (k) => (await stored(k)) !== undefined,
            delete: async (k) => { await window.__ws_store_set(String(k), null); },
        },
        log: {
            debug: (...a) => window.__ws_log('debug', a.map(String).join(' ')),
            info: (...a) => window.__ws_log('info', a.map(String).join(' ')),
            warning: (...a) => window.__ws_log('warning', a.map(String).join(' ')),
            error: (...a) => window.__ws_log('error', a.map(String).join(' ')),
            exception: (e, ...a) => window.__ws_log('error', [String(e), ...a.map(String)].join(' ')),
        },
        getValue: async (key) => JSON.parse(await window.__ws_get_value(key)),
        setValue: async (key, value) => { await window.__ws_set_value(key, JSON.stringify(value ?? null)); },
        saveSnapshot: async () => {},
        skipLinks: async () => {},
        enqueueRequest: async (requestOptions = {}, options = {}) => {
            await window.__ws_enqueue(JSON.stringify(requestOptions), JSON.stringify(options));
        },
        waitFor: async (task, options = {}) => {
            const timeout = options.timeoutMillis ?? 20000;
            const interval = options.pollingIntervalMillis ?? 50;
            if (typeof task === 'number') return new Promise((r) => setTimeout(r, task));
            const check = typeof task === 'string' ? () => !!document.querySelector(task) : task;
            const started = Date.now();
            while (!(await check())) {
                if (Date.now() - started > timeout) throw new Error(`waitFor timed out after ${timeout}ms`);
                await new Promise((r) => setTimeout(r, interval));
            }
        },
    };
    const output = {};
    try {
        // Same form the Actor uses to install the function in the page:
        //   window[namespace].pageFunction = <source>;
        (0, eval)(`window.__ws_page_function = ${source};`);
        output.result = await window.__ws_page_function(context);
        output.resultType = Array.isArray(output.result) ? 'array' : typeof output.result;
    } catch (err) {
        output.error = (err && err.stack) || String(err);
    }
    output.request = context.request;
    return output;
}
"""


@dataclass
class _Request:
    url: str
    user_data: dict[str, Any] = field(default_factory=dict)
    label: str | None = None
    retry_count: int = 0
    error_messages: list[str] = field(default_factory=list)
    id: str = ""

    @property
    def unique_key(self) -> str:
        return urldefrag(self.url)[0]


@dataclass
class CrawlResult:
    items: list[dict[str, Any]]
    log: list[str]
    pages_loaded: int


class UnsupportedInput(Exception):
    """The input asks for something this emulator does not implement."""


class WebScraperEmulator:
    def __init__(self) -> None:
        self._playwright = None
        self._browser: Browser | None = None

    async def start(self) -> "WebScraperEmulator":
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch()
        return self

    async def stop(self) -> None:
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    async def crawl(self, actor_input: dict[str, Any]) -> CrawlResult:
        if actor_input.get("linkSelector"):
            raise UnsupportedInput("link-selector crawling is not emulated")
        if actor_input.get("injectJQuery", True):
            raise UnsupportedInput("injectJQuery is not emulated; set it to false")

        max_pages = int(actor_input.get("maxPagesPerCrawl") or 0)
        max_results = int(actor_input.get("maxResultsPerCrawl") or 0)
        max_retries = int(actor_input.get("maxRequestRetries", 3))
        wait_until = _WAIT_UNTIL[(actor_input.get("waitUntil") or ["networkidle2"])[0]]
        load_timeout_ms = int(actor_input.get("pageLoadTimeoutSecs", 60)) * 1000

        queue: list[_Request] = []
        seen: set[str] = set()
        log: list[str] = []
        key_values: dict[str, str] = {}
        global_store: dict[str, str] = {}  # shared by every page of the crawl

        def store_set(key: str, value: str | None) -> None:
            if value is None:
                global_store.pop(key, None)
            else:
                global_store[key] = value

        def add(request: _Request) -> None:
            if request.unique_key not in seen:
                seen.add(request.unique_key)
                request.id = f"req{len(seen):04d}"
                queue.append(request)

        for start in actor_input["startUrls"]:
            add(_Request(url=start["url"], user_data=dict(start.get("userData") or {})))

        items: list[dict[str, Any]] = []
        pages_loaded = 0
        assert self._browser is not None, "call start() first"
        context = await self._browser.new_context()
        try:
            while queue:
                if max_pages and pages_loaded >= max_pages:
                    log.append(f"Crawler reached the maxRequestsPerCrawl limit of {max_pages} requests")
                    break
                if max_results and len(items) >= max_results:
                    log.append(f"User set limit of {max_results} results was reached. Finishing the crawl.")
                    break
                request = queue.pop(0)
                pages_loaded += 1

                while True:
                    page = await context.new_page()
                    status_code: int | None = None
                    loaded_url = request.url
                    try:
                        await page.expose_function("__ws_log", lambda level, msg: log.append(f"{level.upper()} {msg}"))
                        await page.expose_function("__ws_get_value", lambda key: key_values.get(key, "null"))
                        await page.expose_function("__ws_set_value", lambda key, value: key_values.__setitem__(key, value))
                        await page.expose_function("__ws_store_get", lambda key: global_store.get(key))
                        await page.expose_function("__ws_store_set", store_set)

                        def enqueue(request_json: str, _options_json: str, parent=request) -> None:
                            options = json.loads(request_json)
                            add(
                                _Request(
                                    url=options["url"],
                                    user_data=dict(options.get("userData") or {}),
                                    label=options.get("label"),
                                )
                            )

                        await page.expose_function("__ws_enqueue", enqueue)

                        response = await page.goto(request.url, wait_until=wait_until, timeout=load_timeout_ms)
                        status_code = response.status if response else None
                        loaded_url = page.url
                        if status_code in BLOCKED_STATUS_CODES:
                            raise RuntimeError(f"Request blocked - received {status_code} status code.")
                        if status_code is not None and status_code >= 500:
                            raise RuntimeError(f"{status_code} - Internal Server Error")

                        output = await page.evaluate(
                            _RUNNER,
                            {
                                "source": actor_input["pageFunction"],
                                "request": {
                                    "id": request.id,
                                    "url": request.url,
                                    "loadedUrl": loaded_url,
                                    "uniqueKey": request.unique_key,
                                    "method": "GET",
                                    "label": request.label,
                                    "userData": request.user_data,
                                    "retryCount": request.retry_count,
                                    "errorMessages": list(request.error_messages),
                                },
                                "response": {"status": status_code, "headers": dict(response.headers) if response else {}},
                                "customData": actor_input.get("customData") or {},
                                "input": actor_input,
                                "env": {"actorRunId": "emulated-run"},
                            },
                        )
                        if output.get("error"):
                            raise RuntimeError(output["error"])
                        result_type = output.get("resultType")
                        result = output.get("result")
                        if result is not None and result_type not in ("object", "array"):
                            raise RuntimeError(
                                f"Page function must return Object | Object[], but it returned {result_type}."
                            )
                    except (PlaywrightError, RuntimeError) as exc:
                        message = str(exc)
                        request.error_messages.append(message)
                        log.append(f"WARN Reclaiming failed request back to the list or queue. {message.splitlines()[0]}")
                        await page.close()
                        if request.retry_count < max_retries:
                            request.retry_count += 1
                            continue
                        log.append(
                            f"ERROR Request {request.url} failed and will not be retried anymore. "
                            f"Marking as failed.\nLast Error Message: {message.splitlines()[0]}"
                        )
                        items.append(
                            {"#error": True, "#debug": self._debug(request, loaded_url, status_code)}
                        )
                        break
                    else:
                        await page.close()
                        rows = result if isinstance(result, list) else [result or {}]
                        debug = self._debug(request, loaded_url, status_code)
                        items.extend({**row, "#error": False, "#debug": debug} for row in rows)
                        break
        finally:
            await context.close()
        return CrawlResult(items=items, log=log, pages_loaded=pages_loaded)

    @staticmethod
    def _debug(request: _Request, loaded_url: str, status_code: int | None) -> dict[str, Any]:
        return {
            "requestId": request.id,
            "url": request.url,
            "loadedUrl": loaded_url,
            "method": "GET",
            "retryCount": request.retry_count,
            "errorMessages": list(request.error_messages) or None,
            "statusCode": status_code,
        }
