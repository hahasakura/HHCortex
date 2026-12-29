"""Run state updates, publishing and subscriptions."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import Any

from hhcortex.domain.run import run_is_workspace
from hhcortex.repo.errors import RunDecisionStaleError

_log = logging.getLogger(__name__)

CLAIM_LOOP_INTERVAL = 2.0
SUBSCRIPTION_POLL_INTERVAL = 0.5


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def is_live_status(status: str) -> bool:
    return (status or "").strip() in ("running", "waiting")


def run_write_lock_error_code(err: BaseException) -> int:
    try:
        from hhcortex.repo.errors import _mysql_error_number

        number = _mysql_error_number(err)
    except Exception:
        number = 0
    if number in (1205, 1213):
        return number
    return 0


def _offer_latest(queue: asyncio.Queue, item: Any) -> None:
    while True:
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return


class RunStateMixin:
    """Engine methods for run state."""

    async def update_run(self, run_id: str, mutate: Callable[[Any], Any] | None) -> bool:
        updated, _err = await self.update_run_at_err(run_id, False, mutate)
        return updated

    async def update_run_err(
        self, run_id: str, mutate: Callable[[Any], Any] | None
    ) -> BaseException | None:
        _updated, err = await self.update_run_at_err(run_id, False, mutate)
        return err

    async def update_run_settling(self, run_id: str, mutate: Callable[[Any], Any]) -> bool:
        for _ in range(3):
            updated, err = await self.update_run_at_err(run_id, True, mutate)
            if not isinstance(err, RunDecisionStaleError):
                return updated
        return False

    async def update_run_at(
        self, run_id: str, settling: bool, mutate: Callable[[Any], Any] | None
    ) -> bool:
        updated, _err = await self.update_run_at_err(run_id, settling, mutate)
        return updated

    async def update_run_at_err(
        self, run_id: str, settling: bool, mutate: Callable[[Any], Any] | None
    ) -> tuple[bool, BaseException | None]:
        return await self.update_run_after_check(run_id, settling, None, mutate)

    async def update_run_after_check(
        self,
        run_id: str,
        settling: bool,
        check: Callable[[Any], Any] | None,
        mutate: Callable[[Any], Any] | None,
    ) -> tuple[bool, BaseException | None]:
        async with self.state_mu:
            r = await self.repo.runs.run_progress(run_id)
            if r is None:
                self.take_pending_observations(run_id)
                return False, None
            if (
                is_live_status(r.status)
                and (r.owner_instance_id or "") != ""
                and not self.owns_run(r)
                and not settling
            ):
                self.take_pending_observations(run_id)
                return False, None
            if check is not None:
                handled, updated, err = await _maybe_await(check(r))
                if handled:
                    if updated:
                        await self.publish(run_id)
                    return updated, err
            pending = self.take_pending_observations(run_id)
            if mutate is None and not pending:
                return True, None
            for item in pending:
                await self.apply_observation(r, item.node_id, item.event)
            was_succeeded = r.status == "succeeded"
            if mutate is not None:
                await _maybe_await(mutate(r))
            try:
                if settling:
                    await self.repo.runs.put_run_settlement(r)
                else:
                    await self.repo.runs.put_run(r)
            except Exception as err:
                stale = isinstance(err, RunDecisionStaleError)
                code = run_write_lock_error_code(err)
                if pending and (stale or code in (1205, 1213)):
                    lock = self._obs_lock()
                    with lock:
                        self.obs_pending = list(pending) + list(self.obs_pending or [])
                if not stale:
                    _log.warning("put run %s: %s", run_id, err)
                return False, err
            current = await self.repo.runs.run_stream_view(run_id)
            if current is not None:
                self.publish_run(current)
            if (
                not was_succeeded
                and r.status == "succeeded"
                and (r.execution_context.parent_run_id or "") == ""
                and not run_is_workspace(r)
            ):
                self.wake_run_claim_loop()
            return True, None

    async def subscribe(self, run_id: str) -> tuple[asyncio.Queue, Callable[[], None]]:
        current = await self.repo.runs.run_stream_view(run_id)
        if current is None:
            raise ValueError("run not found")
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        with self.sub_mu:
            if self.subs is None:
                self.subs = {}
            self.subs.setdefault(run_id, set()).add(queue)
        queue.put_nowait(current)
        stop = asyncio.Event()
        task = asyncio.create_task(self.poll_run(run_id, stop, current.revision or 0))
        cancelled = False

        def cancel() -> None:
            nonlocal cancelled
            if cancelled:
                return
            cancelled = True
            stop.set()
            try:
                task.cancel()
            except Exception:
                pass
            with self.sub_mu:
                bucket = self.subs.get(run_id)
                if bucket is not None and queue in bucket:
                    bucket.discard(queue)
                if bucket is not None and not bucket:
                    self.subs.pop(run_id, None)

        return queue, cancel

    async def poll_run(self, run_id: str, stop: Any, revision: int) -> None:
        while True:
            try:
                if stop is not None and getattr(stop, "is_set", lambda: False)():
                    return
                await asyncio.sleep(SUBSCRIPTION_POLL_INTERVAL)
                if stop is not None and getattr(stop, "is_set", lambda: False)():
                    return
                latest_revision, ok = await self.repo.runs.run_revision(run_id)
                if not ok:
                    return
                if latest_revision == revision:
                    continue
                current = await self.repo.runs.run_stream_view(run_id)
                if current is None:
                    return
                if (current.revision or 0) == revision:
                    continue
                revision = current.revision or 0
                self.publish_run(current)
            except asyncio.CancelledError:
                return

    def start_claim_loop(self, ctx: Any = None) -> asyncio.Task | None:
        if not hasattr(self, "_claim_task") or self._claim_task is None or self._claim_task.done():
            self._claim_task = asyncio.create_task(self._claim_loop(ctx))
            return self._claim_task
        return self._claim_task

    async def _claim_loop(self, ctx: Any = None) -> None:
        try:
            resumed = await self.resume_interrupted_runs()
            if resumed:
                _log.info("claimed %d run(s): %s", len(resumed), resumed)
            while True:
                if ctx is not None and getattr(ctx, "is_set", lambda: False)():
                    return
                try:
                    await asyncio.wait_for(self.claim_kick.get(), timeout=CLAIM_LOOP_INTERVAL)
                except TimeoutError:
                    pass
                if ctx is not None and getattr(ctx, "is_set", lambda: False)():
                    return
                if not self.executes():
                    return
                resumed = await self.resume_interrupted_runs()
                if resumed:
                    _log.info("claimed %d run(s): %s", len(resumed), resumed)
        except asyncio.CancelledError:
            return

    def wake_run_claim_loop(self) -> None:
        try:
            self.claim_kick.put_nowait(True)
        except Exception:
            pass

    async def publish(self, run_id: str) -> None:
        current = await self.repo.runs.run_state(run_id)
        if current is None:
            return
        self.publish_run(current)

    def publish_run(self, current: Any) -> None:
        with self.sub_mu:
            queues = list((self.subs or {}).get(current.id, ()))
        for queue in queues:
            _offer_latest(queue, current)


__all__ = [
    "CLAIM_LOOP_INTERVAL",
    "SUBSCRIPTION_POLL_INTERVAL",
    "RunStateMixin",
    "is_live_status",
    "run_write_lock_error_code",
]