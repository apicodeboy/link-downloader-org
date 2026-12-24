"""Download several links in the background, surviving restarts of the service."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable

from .client import BridgeError
from .store import Store
from .tools import ACTIVE, Batch, BatchItem, Caller, start_analysis, start_download, wait_for

log = logging.getLogger("linkdownloader.mcp.batch")

MAX_LINKS = 10
PARALLEL = 2  # of the backend's 3 jobs at once, so a single download still fits in
ITEM_TIMEOUT = 30 * 60
_BUSY = {"too_many_jobs", "server_busy", "rate_limited", "backend_unavailable", "backend_timeout"}


class BatchRunner:
    def __init__(self, store: Store, caller_for: Callable[[str], Caller], busy_wait: float = 10.0):
        self.store, self.caller_for, self.busy_wait = store, caller_for, busy_wait
        self._tasks: dict[str, asyncio.Task] = {}

    def start(self, account_id: str, urls: list[str]) -> str:
        links = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
        if not 1 <= len(links) <= MAX_LINKS:
            raise BridgeError(f"Give between 1 and {MAX_LINKS} links.", "invalid_request")
        if any(a == account_id for _b, a, _i in self.store.unfinished_batches()):
            raise BridgeError("A batch is already running. Wait for it to finish.", "batch_running")
        batch_id = secrets.token_hex(16)
        items = [BatchItem(url=u).model_dump() for u in links]
        self.store.save_batch(batch_id, account_id, items)
        self._launch(batch_id, account_id, items)
        return batch_id

    def resume(self) -> None:
        for batch_id, account_id, items in self.store.unfinished_batches():
            self._launch(batch_id, account_id, items)

    def _launch(self, batch_id: str, account_id: str, items: list[dict]) -> None:
        task = asyncio.create_task(self._run(batch_id, account_id, items))
        self._tasks[batch_id] = task
        task.add_done_callback(lambda _t: self._tasks.pop(batch_id, None))

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, batch_id: str, account_id: str, items: list[dict]) -> None:
        gate = asyncio.Semaphore(PARALLEL)
        caller = self.caller_for(account_id)

        async def one(item: dict) -> None:
            if item["status"] in ("completed", "failed"):
                return
            async with gate:
                try:
                    async with asyncio.timeout(ITEM_TIMEOUT):
                        await self._item(caller, item, lambda: self.store.save_batch(batch_id, account_id, items))
                except TimeoutError:
                    item.update(status="failed", error="timeout: This took too long.")
                except BridgeError as exc:
                    item.update(status="failed", error=f"{exc.code}: {exc.message}")
                except asyncio.CancelledError:
                    raise  # the service is stopping; saved progress is picked up again on start
                except Exception:
                    log.exception("batch item crashed")
                    item.update(status="failed", error="internal_error: Unexpected server error.")
                self.store.save_batch(batch_id, account_id, items)

        await asyncio.gather(*(one(i) for i in items))
        self.store.save_batch(batch_id, account_id, items, done=True)
        log.info("batch finished completed=%d total=%d", sum(i["status"] == "completed" for i in items), len(items))

    async def _patiently(self, call: Callable[[], Awaitable[dict]]) -> dict:
        """Retry while the downloader is merely busy; the item's own time limit ends this."""
        while True:
            try:
                return await call()
            except BridgeError as exc:
                if exc.code not in _BUSY:
                    raise
                await asyncio.sleep(min(exc.retry_after or self.busy_wait, 60))

    async def _finish(self, caller: Caller, job_id: str) -> dict:
        job = await self._patiently(lambda: caller.backend.request("GET", f"/api/jobs/{job_id}"))
        while job["status"] in ACTIVE:
            job = await self._patiently(lambda: wait_for(caller.backend, job, 45))
        if job["status"] != "completed":
            e = job.get("error") or {}
            raise BridgeError(e.get("message") or "The job failed.", e.get("code") or "failed")
        return job

    async def _item(self, caller: Caller, item: dict, save: Callable[[], None]) -> None:
        if not item["analysis_job_id"]:
            item["analysis_job_id"] = (await self._patiently(lambda: start_analysis(caller, item["url"])))["id"]
            item["status"] = "analyzing"
            save()
        if not item["job_id"]:
            await self._finish(caller, item["analysis_job_id"])
            item["job_id"] = (await self._patiently(
                lambda: start_download(caller, item["analysis_job_id"], "best")))["id"]
            item["status"] = "downloading"
            save()
        result = (await self._finish(caller, item["job_id"])).get("result") or {}
        item.update(status="completed", media_file_id=result.get("media_file_id"), has_audio=result.get("has_audio"))

    async def view(self, account_id: str, batch_id: str, wait_seconds: float) -> Batch:
        deadline = time.monotonic() + wait_seconds
        while True:
            found = self.store.batch(batch_id, account_id)
            if found is None:
                raise BridgeError("Batch not found.", "not_found")
            items, done = found
            if done or time.monotonic() >= deadline:
                break
            await asyncio.sleep(1)
        ok = sum(i["status"] == "completed" for i in items)
        return Batch(batch_id=batch_id, finished=done, completed=ok, failed=sum(i["status"] == "failed" for i in items),
                     total=len(items), items=[BatchItem(**i) for i in items],
                     next_step=None if done else f"Call batch_status('{batch_id}', wait_seconds=45).")
