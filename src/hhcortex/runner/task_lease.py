"""Task lease keep-alive."""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import logging
from typing import Any

from hhcortex.domain.constants import RunnerTaskDesiredCancel

from .client import CancelContext, TaskLeaseLost, Unauthorized, ctx_cancelled

log = logging.getLogger(__name__)

_task_lease_managed_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "runner_task_lease_managed", default=False
)


def task_lease_managed(ctx: Any) -> bool:
    if ctx is None:
        return False
    value = getattr(ctx, "task_lease_managed", None)
    if isinstance(value, bool):
        return value
    return bool(_task_lease_managed_var.get())


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


class _LeaseStop:
    def __init__(self, ctx: CancelContext, task: asyncio.Task) -> None:
        self._ctx = ctx
        self._task = task
        self._stopped = False

    def cancel(self) -> None:
        self._ctx.cancel()
        if not self._task.done():
            self._task.cancel()

    async def wait(self) -> None:
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass

    def __call__(self) -> _LeaseStop:
        if not self._stopped:
            self._stopped = True
            self.cancel()
        return self

    def __await__(self):
        return self.wait().__await__()


def keep_task_lease(daemon, parent: Any, task, interval: float) -> tuple[Any, _LeaseStop]:
    ctx = CancelContext(parent)
    try:
        ctx.task_lease_managed = True
    except Exception:
        pass
    interval = float(interval) if interval else 0.0
    if interval <= 0:
        interval = 1.0

    async def loop() -> None:
        token = _task_lease_managed_var.set(True)
        until = _as_utc(getattr(task, "lease_until", None))
        try:
            while True:
                if ctx_cancelled(ctx):
                    return
                now = _utcnow()
                deadline = now + dt.timedelta(seconds=20)
                if until is not None and until < deadline:
                    deadline = until
                timeout = max(0.0, (deadline - _utcnow()).total_seconds())
                response = None
                err: BaseException | None = None
                try:
                    response = await asyncio.wait_for(daemon.client.renew_lease(ctx, task.id), timeout=timeout)
                except TimeoutError:
                    err = RuntimeError("context deadline exceeded")
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    err = exc
                if err is None and response is not None:
                    desired = getattr(response, "desired_state", "")
                    if isinstance(desired, str) and desired.casefold() == RunnerTaskDesiredCancel.casefold():
                        ctx.cancel()
                        return
                    lease_until = _as_utc(getattr(response, "lease_until", None))
                    if lease_until is not None:
                        until = lease_until
                elif err is not None and not ctx_cancelled(ctx):
                    message = str(err)
                    if isinstance(err, (TimeoutError,)) or message == "context deadline exceeded":
                        log.warning("task %s renew lease: %s", task.id, message)
                    else:
                        log.warning("task %s renew lease: %s", task.id, err)
                    if isinstance(err, (Unauthorized, TaskLeaseLost)):
                        ctx.cancel()
                        return
                    if until is not None and _utcnow() >= until:
                        ctx.cancel()
                        return
                wait_for = interval
                if until is not None:
                    remaining = (until - _utcnow()).total_seconds()
                    if remaining <= 0:
                        ctx.cancel()
                        return
                    wait_for = min(wait_for, remaining)
                try:
                    await asyncio.wait_for(ctx.wait(), timeout=wait_for)
                    return
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    return
        finally:
            _task_lease_managed_var.reset(token)

    lease_task = asyncio.ensure_future(loop())
    stop = _LeaseStop(ctx, lease_task)
    return ctx, stop


async def _noop() -> None:
    return None


__all__ = ["keep_task_lease", "task_lease_managed"]