"""Small utilities shared by tests."""
import asyncio
import inspect


async def eventually(condition, *, timeout: float = 10.0, interval: float = 0.02, message: str = ""):
    """Poll ``condition`` (sync or async) until it returns something truthy."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = condition()
        if inspect.isawaitable(value):
            value = await value
        if value:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(message or "condition was not met in time")
        await asyncio.sleep(interval)


def plan(url: str = "https://jobs.example.com/careers", **fields):
    """A crawl plan for a target with these fields (single page by default)."""
    from app.scraping.crawl_plan import plan_for

    return plan_for({"url": url, **fields})
