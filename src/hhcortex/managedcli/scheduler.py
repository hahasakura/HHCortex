"""Daily Beijing-window scheduler for managed CLI checks."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .jsonutil import BEIJING

if TYPE_CHECKING:
    from .updater import Manager

LOGGER = logging.getLogger("hhcortex.managedcli.scheduler")
beijing = BEIJING

schedule_state_name = "schedule-state.json"  # retained for parity; never read


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def scheduled_at(root: str, now: datetime) -> datetime:
    local = _aware(now).astimezone(BEIJING)
    date_text = f"{local.year:04d}-{local.month:02d}-{local.day:02d}"
    digest = hashlib.sha256((root + "\x00" + date_text).encode("utf-8")).digest()
    jitter = int.from_bytes(digest[:8], "big") % 601
    base = datetime(local.year, local.month, local.day, 4, 0, 0, tzinfo=BEIJING)
    return base + timedelta(seconds=jitter)


scheduledAt = scheduled_at


def next_scheduled_at(root: str, now: datetime) -> datetime:
    aware_now = _aware(now)
    at = scheduled_at(root, aware_now)
    if not at > aware_now:
        at = scheduled_at(root, aware_now.astimezone(BEIJING) + timedelta(days=1))
    return at


nextScheduledAt = next_scheduled_at


def start(factory: Callable[[], Manager | Awaitable[Manager]]) -> Callable[[], Awaitable[None]]:
    """Start the background loop and return an async stop function.

    The loop computes the next target before waiting, never polls while idle,
    and each iteration computes the following target from completion time.
    """

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    async def runner() -> None:
        try:
            if stop_event.is_set():
                return
            try:
                manager = factory()
                if inspect.isawaitable(manager):
                    manager = await manager
            except Exception as exc:
                LOGGER.info("managed CLI startup: %s", exc)
                return
            assert manager is not None
            next_at = scheduled_at(manager.Root, manager.Now())
            while not stop_event.is_set():
                delay = (next_at - _aware(manager.Now())).total_seconds()
                if delay > 0:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        return
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0)
                if stop_event.is_set():
                    return
                report: Any = None
                error: BaseException | None = None
                try:
                    report = await manager.Check()
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    error = exc
                    report = getattr(exc, "report", None)
                if report is not None and getattr(report, "action", "") != "":
                    LOGGER.info("managed CLI daily check: %s", report.results)
                if error is not None and not stop_event.is_set():
                    LOGGER.info("managed CLI check: %s; waiting for next daily window", error)
                if stop_event.is_set():
                    return
                next_at = next_scheduled_at(manager.Root, manager.Now())
        except asyncio.CancelledError:
            return

    task = loop.create_task(runner())

    async def stop() -> None:
        stop_event.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    return stop


def Start(root: str) -> Callable[[], Awaitable[None]]:
    """Start the daily updater loop for ``root`` and return async stop."""

    def factory() -> Manager:
        from .updater import NewManager as _new_manager

        return _new_manager(root)

    return start(factory)


__all__ = [
    "Start",
    "beijing",
    "nextScheduledAt",
    "next_scheduled_at",
    "scheduledAt",
    "scheduled_at",
    "start",
]