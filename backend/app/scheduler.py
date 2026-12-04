"""The scheduler: starts scrapes that have come due and recovers stale ones.

It runs inside the FastAPI lifespan. Each tick does two things, both through
``ScrapeService`` — the same code path a manual "Scan" uses:

    1. release claims left behind by a run that stopped responding;
    2. claim and start every target whose schedule is due.

A failing tick is logged and counted, never fatal: the loop keeps going and
recovers on its own once the cause (typically the database) is back. Its
health is exposed through ``health()`` and reported by ``/api/ready`` and
``/api/monitor/system``, so a scheduler that is not doing its job is visible
rather than silent.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from app.scraping.service import ScrapeService
from app.timeutil import iso, utcnow

log = logging.getLogger(__name__)


@dataclass
class SchedulerState:
    started_at: datetime | None = None
    ticks: int = 0
    last_tick_at: datetime | None = None      # last attempt, successful or not
    last_success_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    consecutive_failures: int = 0
    last_started: list[str] = field(default_factory=list)
    last_recovered: list[str] = field(default_factory=list)


class Scheduler:
    def __init__(self, service: ScrapeService, *, tick_seconds: float) -> None:
        self.service = service
        self.tick_seconds = tick_seconds
        self.state = SchedulerState()
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------

    async def tick(self, now: datetime | None = None) -> dict:
        """One pass. Raises if it could not complete."""
        recovered = await self.service.recover_stale(now)
        started = await self.service.trigger_due(now)
        return {"recovered": recovered, "started": started}

    async def _guarded_tick(self) -> None:
        state = self.state
        state.ticks += 1
        state.last_tick_at = utcnow()
        try:
            result = await self.tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state.consecutive_failures += 1
            state.last_error = f"{type(exc).__name__}: {exc}"
            state.last_error_at = utcnow()
            log.exception(
                "Scheduler tick failed (%d in a row)", state.consecutive_failures
            )
            return
        state.consecutive_failures = 0
        state.last_success_at = utcnow()
        state.last_started = result["started"]
        state.last_recovered = result["recovered"]

    async def _loop(self) -> None:
        log.info("Scheduler started (tick every %gs)", self.tick_seconds)
        while True:
            await self._guarded_tick()
            await asyncio.sleep(self.tick_seconds)

    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self.state.started_at = utcnow()
        self._task = asyncio.create_task(self._loop(), name="scheduler")
        self._task.add_done_callback(self._on_exit)

    def _on_exit(self, task: asyncio.Task) -> None:
        if task.cancelled():
            log.info("Scheduler stopped")
        elif task.exception() is not None:
            # _loop only exits by cancellation; reaching here is a bug, and
            # health() will now report "stopped".
            log.critical("Scheduler loop died", exc_info=task.exception())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Scheduler loop had failed")

    # ------------------------------------------------------------------

    def health(self) -> dict:
        """Status for readiness and monitoring.

        ok       the most recent tick succeeded (or the first has not run yet)
        failing  the most recent tick failed
        stalled  no tick has completed for several intervals — the loop is
                 stuck on something
        stopped  the loop is not running
        """
        state = self.state
        now = utcnow()
        if self._task is None or self._task.done():
            status = "stopped"
        elif state.consecutive_failures > 0:
            status = "failing"
        else:
            reference = state.last_success_at or state.started_at or now
            allowance = self.tick_seconds * 3 + 30
            status = "stalled" if (now - reference).total_seconds() > allowance else "ok"
        return {
            "status": status,
            "tick_seconds": self.tick_seconds,
            "started_at": iso(state.started_at),
            "ticks": state.ticks,
            "last_tick_at": iso(state.last_tick_at),
            "last_success_at": iso(state.last_success_at),
            "consecutive_failures": state.consecutive_failures,
            "last_error": state.last_error,
            "last_error_at": iso(state.last_error_at),
            "last_started": state.last_started,
            "last_recovered": state.last_recovered,
        }
