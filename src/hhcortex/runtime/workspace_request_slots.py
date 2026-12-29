"""Per-workspace request concurrency slots."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from typing import Any

WORKSPACE_REQUEST_CONCURRENCY = 8
workspace_request_concurrency = WORKSPACE_REQUEST_CONCURRENCY


class _WorkspaceRequestQueue:
    __slots__ = ("active", "waiting")

    def __init__(self) -> None:
        self.active = 0
        self.waiting: deque[WorkspaceRequestSlot] = deque()


class WorkspaceRequestSlots:
    """Gives each workspace its own request queue. Zero value is ready to use."""

    def __init__(self) -> None:
        self.queues: dict[str, _WorkspaceRequestQueue] = {}
        self._lock = None

    def _mutex(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def acquire(self, ctx: Any, key: str) -> Callable[[], None]:
        return await self.enqueue(key).wait(ctx)

    def enqueue(self, key: str) -> WorkspaceRequestSlot:
        if self._lock is None:
            self._lock = asyncio.Lock()
        queue = self.queues.get(key)
        if queue is None:
            queue = _WorkspaceRequestQueue()
            self.queues[key] = queue
        slot = WorkspaceRequestSlot(self, key)
        if queue.active < WORKSPACE_REQUEST_CONCURRENCY:
            queue.active += 1
            slot._mark_ready()
        else:
            slot.entry = queue.waiting
            queue.waiting.append(slot)
        return slot


def _ctx_done(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            pass
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            pass
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            pass
    return False


class WorkspaceRequestSlot:
    def __init__(self, slots: WorkspaceRequestSlots, key: str) -> None:
        self.slots = slots
        self.key = key
        self.entry: deque[WorkspaceRequestSlot] | None = None
        self._ready = False
        self._event: asyncio.Event | None = None
        self._released = False

    def _mark_ready(self) -> None:
        self._ready = True
        if self._event is not None:
            self._event.set()

    def is_ready(self) -> bool:
        return self._ready

    async def wait(self, ctx: Any = None) -> Callable[[], None]:
        if _ctx_done(ctx):
            self.release()
            raise TimeoutError
        if not self._ready:
            if self._event is None:
                self._event = asyncio.Event()
                if self._ready:
                    self._event.set()
            try:
                if ctx is None:
                    await self._event.wait()
                else:
                    while not self._ready:
                        if _ctx_done(ctx):
                            self.release()
                            raise TimeoutError
                        try:
                            await asyncio.wait_for(self._event.wait(), 0.02)
                        except TimeoutError:
                            continue
            except asyncio.CancelledError:
                self.release()
                raise
        if not self._ready:
            ctx_done = getattr(ctx, "done", None)
            if callable(ctx_done) and ctx_done():
                self.release()
                raise TimeoutError
        if _ctx_done(ctx):
            self.release()
            raise TimeoutError
        return self.release

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        slots = self.slots
        queue = slots.queues.get(self.key)
        if queue is None:
            return
        if self.entry is not None:
            try:
                queue.waiting.remove(self)
            except ValueError:
                pass
            self.entry = None
            return
        if queue.waiting:
            waiting = queue.waiting.popleft()
            waiting.entry = None
            waiting._mark_ready()
            return
        queue.active -= 1
        if queue.active == 0:
            slots.queues.pop(self.key, None)


__all__ = [
    "WORKSPACE_REQUEST_CONCURRENCY",
    "WorkspaceRequestSlot",
    "WorkspaceRequestSlots",
    "workspace_request_concurrency",
]