"""Starting, supervising and recovering scrapes.

Every scrape — whether a person clicked "Scan" or the scheduler found the
target due — starts here, through ``_claim`` and ``_launch``. There is no
second path.

Claims
    A target is scraped only by whoever holds its *claim*: one atomic
    ``find_one_and_update`` that moves the target to ``running`` if, and only
    if, it is not running already. Two requests (or two backend processes)
    racing for the same target cannot both win.

Supervision
    Each scrape runs in a task this service keeps a reference to. While it
    runs, a heartbeat refreshes the claim. On shutdown the tasks are
    cancelled and mark their own targets as interrupted.

Recovery
    If the process dies without cleaning up (crash, kill, power loss), its
    claims stop being refreshed. Any instance that notices a claim older
    than ``scrape_stale_after_seconds`` releases it — the target becomes
    runnable again and the orphaned session is closed — and tries to abort
    the Apify run that was left behind.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta

from bson import ObjectId
from pymongo import ReturnDocument

from app import preflight
from app.config import settings
from app.scraping import budget, pipeline
from app.timeutil import utcnow

log = logging.getLogger(__name__)

DEFAULT_CRON_INTERVAL_MINUTES = 1440

INTERRUPTED_MESSAGE = (
    "Interrupted: the backend stopped while this scrape was running. "
    "It can be started again."
)


class TargetNotFound(Exception):
    pass


class AlreadyRunning(Exception):
    pass


class ShuttingDown(Exception):
    """The backend is stopping and is not starting new scrapes."""


class BudgetExhausted(Exception):
    """A rolling 24-hour budget is used up; no new scrape may start yet."""


class ScrapeService:
    def __init__(self, db) -> None:
        self.db = db
        self.instance_id = uuid.uuid4().hex[:12]
        self._tasks: set[asyncio.Task] = set()
        self._slots = asyncio.Semaphore(settings.max_concurrent_scrapes)
        self._closing = False
        # True while scheduled scrapes are being held back by a daily budget.
        self.budget_blocked = False
        self._budget_block_logged = False
        # Why scheduled scrapes are not being started for lack of
        # configuration (a missing key); empty when they can run.
        self.config_blockers: list[str] = []

    # ------------------------------------------------------------------
    # Claiming
    # ------------------------------------------------------------------

    async def _claim(
        self,
        target_id: ObjectId,
        *,
        triggered_by: str,
        now: datetime,
        extra_filter: dict | None = None,
        extra_set: dict | None = None,
    ) -> tuple[dict, str] | None:
        """Atomically take the target if nobody else has it.

        Returns (target document, claim id), or None if the target is
        already running, does not exist, or fails ``extra_filter``.
        """
        claim_id = uuid.uuid4().hex
        target = await self.db.scrape_targets.find_one_and_update(
            {"_id": target_id, "status": {"$ne": "running"}, **(extra_filter or {})},
            {
                "$set": {
                    "status": "running",
                    "last_error": None,
                    "run": {
                        "id": claim_id,
                        "instance": self.instance_id,
                        "triggered_by": triggered_by,
                        "claimed_at": now,
                        "heartbeat_at": now,
                    },
                    **(extra_set or {}),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        return (target, claim_id) if target else None

    # ------------------------------------------------------------------
    # Triggers — the single entry path for manual and scheduled runs
    # ------------------------------------------------------------------

    async def trigger(self, target_id: str, *, triggered_by: str = "manual") -> dict:
        """Start a scrape of one target now. Raises TargetNotFound,
        AlreadyRunning, BudgetExhausted or ShuttingDown."""
        self._ensure_open()
        await self._ensure_budget()
        oid = ObjectId(target_id)
        claimed = await self._claim(oid, triggered_by=triggered_by, now=utcnow())
        if claimed is None:
            if await self.db.scrape_targets.find_one({"_id": oid}, {"_id": 1}):
                raise AlreadyRunning(target_id)
            raise TargetNotFound(target_id)
        target, claim_id = claimed
        self._launch(target, claim_id, triggered_by=triggered_by)
        return target

    async def trigger_all(self) -> dict:
        """Start a scrape of every active target that is not already running."""
        self._ensure_open()
        await self._ensure_budget()
        started, skipped = [], 0
        now = utcnow()
        async for candidate in self.db.scrape_targets.find({"active": True}, {"_id": 1}):
            claimed = await self._claim(
                candidate["_id"], triggered_by="manual", now=now,
                extra_filter={"active": True},
            )
            if claimed is None:
                skipped += 1
                continue
            target, claim_id = claimed
            self._launch(target, claim_id, triggered_by="manual")
            started.append(str(target["_id"]))
        return {"started": started, "skipped": skipped}

    async def trigger_due(self, now: datetime | None = None) -> list[str]:
        """Start a scrape of every target whose schedule has come due.

        Claiming and moving ``cron_next_run`` forward happen in the same
        atomic update, so a target that is due is started exactly once even
        if several schedulers look at the same moment.
        """
        self._ensure_open()
        now = now or utcnow()
        # Without the keys every run would fail before doing anything. Due
        # targets stay due and start once the configuration is complete.
        blockers = await preflight.scan_blockers(self.db)
        if blockers and blockers != self.config_blockers:
            log.warning("Scheduled scrapes are waiting: %s", " ".join(blockers))
        self.config_blockers = blockers
        if blockers:
            return []
        # With the budget spent, due targets simply stay due: they start as
        # soon as the rolling window frees some budget, not an interval later.
        usage = await self.usage_last_24h(now)
        self.budget_blocked = usage["exhausted"]
        if usage["exhausted"]:
            if not self._budget_block_logged:
                log.warning("Scheduled scrapes are waiting: %s", usage["message"])
                self._budget_block_logged = True
            return []
        self._budget_block_logged = False
        due = {
            "active": True,
            "cron_enabled": True,
            "$or": [
                {"cron_next_run": {"$lte": now}},
                {"cron_next_run": None},  # also matches a missing field
            ],
        }
        started = []
        candidates = self.db.scrape_targets.find(
            {**due, "status": {"$ne": "running"}}, {"cron_interval_minutes": 1}
        )
        async for candidate in candidates:
            interval = _interval_minutes(candidate.get("cron_interval_minutes"))
            claimed = await self._claim(
                candidate["_id"],
                triggered_by="cron",
                now=now,
                extra_filter=due,
                extra_set={"cron_next_run": now + timedelta(minutes=interval)},
            )
            if claimed is None:
                continue  # someone else took it between the query and the claim
            target, claim_id = claimed
            log.info("Schedule: starting scrape of target %s", target["_id"])
            self._launch(target, claim_id, triggered_by="cron")
            started.append(str(target["_id"]))
        return started

    # ------------------------------------------------------------------
    # Spending limits
    # ------------------------------------------------------------------

    async def usage_last_24h(self, now: datetime | None = None) -> dict:
        """What the last 24 hours of scrapes used, against the daily budgets
        (see ``budget.py``)."""
        return await budget.usage_last_24h(self.db, now)

    async def _ensure_budget(self) -> None:
        usage = await self.usage_last_24h()
        if usage["exhausted"]:
            raise BudgetExhausted(usage["message"])

    def _ensure_open(self) -> None:
        if self._closing:
            raise ShuttingDown("the backend is shutting down")

    # ------------------------------------------------------------------
    # Running
    # ------------------------------------------------------------------

    def _launch(self, target: dict, claim_id: str, *, triggered_by: str) -> asyncio.Task:
        task = asyncio.create_task(
            self._run(str(target["_id"]), claim_id, triggered_by),
            name=f"scrape-{target['_id']}",
        )
        # Hold a reference: the event loop keeps only weak ones, and an
        # unreferenced task can be garbage-collected mid-run.
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("Scrape task %s failed", task.get_name(), exc_info=task.exception())

    async def _run(self, target_id: str, claim_id: str, triggered_by: str) -> None:
        owned = {"_id": ObjectId(target_id), "run.id": claim_id}
        scrape = asyncio.current_task()
        heartbeat = asyncio.create_task(self._heartbeat(owned, scrape), name=f"heartbeat-{target_id}")
        try:
            # Waiting for a slot counts as running: the claim is held and
            # kept fresh, so nobody else starts the same target meanwhile.
            async with self._slots:
                await pipeline.run_scrape(
                    self.db, target_id, claim_id=claim_id, triggered_by=triggered_by
                )
        finally:
            heartbeat.cancel()
            # Whatever happened above, this run must not leave the target
            # marked as running. A no-op when the pipeline recorded its
            # outcome, which is the normal case.
            await asyncio.shield(self._release(owned, claim_id))

    async def _heartbeat(self, owned: dict, scrape: asyncio.Task | None) -> None:
        while True:
            await asyncio.sleep(settings.scrape_heartbeat_seconds)
            try:
                result = await self.db.scrape_targets.update_one(
                    owned, {"$set": {"run.heartbeat_at": utcnow()}}
                )
            except Exception as exc:  # a database blip must not kill the run
                log.warning("Heartbeat for %s failed: %s", owned["_id"], exc)
                continue
            if result.matched_count == 0:
                # The claim is gone: recovered as stale, or the target was
                # deleted. Stop working on its behalf.
                log.warning("Scrape of %s lost its claim; stopping it", owned["_id"])
                if scrape is not None:
                    scrape.cancel()
                return

    async def _release(self, owned: dict, claim_id: str) -> None:
        now = utcnow()
        result = await self.db.scrape_targets.update_one(
            owned,
            {
                "$set": {"status": "error", "last_error": INTERRUPTED_MESSAGE, "last_scraped_at": now},
                "$unset": {"run": ""},
            },
        )
        if result.modified_count:
            await self._close_sessions({"claim_id": claim_id}, INTERRUPTED_MESSAGE, now)

    async def _close_sessions(self, match: dict, message: str, now: datetime) -> None:
        await self.db.agent_sessions.update_many(
            {**match, "status": "running"},
            {
                "$set": {
                    "status": "error",
                    "error": message,
                    "error_stage": "interrupted",
                    "completed_at": now,
                }
            },
        )

    # ------------------------------------------------------------------
    # Recovery
    # ------------------------------------------------------------------

    async def recover_stale(self, now: datetime | None = None) -> list[str]:
        """Release claims whose holder has stopped refreshing them.

        Safe to run from any instance at any time: a claim that is being
        refreshed is never touched, and each release is itself atomic.
        """
        now = now or utcnow()
        cutoff = now - timedelta(seconds=settings.scrape_stale_after_seconds)
        stale = {
            "status": "running",
            "$or": [
                {"run.heartbeat_at": {"$lt": cutoff}},
                # "running" with no claim at all: written by an older version.
                {"run.heartbeat_at": None},
            ],
        }
        recovered = []
        async for candidate in self.db.scrape_targets.find(stale, {"run": 1}):
            claim_id = (candidate.get("run") or {}).get("id")
            released = await self.db.scrape_targets.find_one_and_update(
                {"_id": candidate["_id"], **stale},
                {
                    "$set": {
                        "status": "error",
                        "last_error": INTERRUPTED_MESSAGE,
                        "last_scraped_at": now,
                    },
                    "$unset": {"run": ""},
                },
            )
            if released is None:
                continue  # refreshed or finished in the meantime
            target_id = str(candidate["_id"])
            log.warning("Recovered target %s from a scrape that stopped responding", target_id)
            recovered.append(target_id)

            sessions = {"target_id": target_id, "status": "running"}
            if claim_id:
                sessions["claim_id"] = claim_id
            orphans = await self.db.agent_sessions.find(sessions).to_list(None)
            await self._close_sessions(sessions, INTERRUPTED_MESSAGE, now)
            for session in orphans:
                await self._abort_orphaned_run(session)
        return recovered

    async def _abort_orphaned_run(self, session: dict) -> None:
        """Best effort: stop an Actor run nobody is waiting for any more."""
        run_id = session.get("apify_run_id")
        if not run_id or session.get("apify_run_status"):
            return  # never started, or already seen in a terminal state
        try:
            token, _ = await pipeline.resolve_apify_token(self.db)
            if not token:
                return
            gateway = pipeline.build_gateway(token)
            try:
                await gateway.abort(run_id)
                log.info("Aborted orphaned Apify run %s", run_id)
            finally:
                await gateway.aclose()
        except Exception as exc:
            log.warning("Could not abort orphaned Apify run %s: %s", run_id, exc)

    # ------------------------------------------------------------------
    # Lifecycle and introspection
    # ------------------------------------------------------------------

    @property
    def running(self) -> int:
        return len(self._tasks)

    def status(self) -> dict:
        return {
            "instance_id": self.instance_id,
            "running": self.running,
            "max_concurrent": settings.max_concurrent_scrapes,
            # Why scheduled scans are not being started, if they are not.
            "scheduled_scans_waiting_for": self.config_blockers
            + (["The 24-hour budget is used up."] if self.budget_blocked else []),
        }

    async def wait_idle(self) -> None:
        """Wait until every scrape started so far has finished (for tests)."""
        while self._tasks:
            await asyncio.wait(list(self._tasks))

    async def shutdown(self, grace: float | None = None) -> None:
        """Cancel running scrapes and give them a moment to record that they
        were interrupted. Anything still running after ``grace`` is left to
        stale-claim recovery on the next start."""
        self._closing = True
        tasks = list(self._tasks)
        if not tasks:
            return
        log.info("Stopping %d running scrape(s)", len(tasks))
        for task in tasks:
            task.cancel()
        grace = settings.shutdown_grace_seconds if grace is None else grace
        _, pending = await asyncio.wait(tasks, timeout=grace)
        if pending:
            log.warning("%d scrape(s) did not stop within %gs", len(pending), grace)


def _interval_minutes(value) -> int:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_CRON_INTERVAL_MINUTES
    return minutes if minutes > 0 else DEFAULT_CRON_INTERVAL_MINUTES
