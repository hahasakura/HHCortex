from __future__ import annotations

import asyncio
import contextlib
from typing import Any


class ContextCancelled(Exception):
    """Cancellation and deadline-exceeded sentinel errors."""


class DeadlineExceeded(ContextCancelled):
    pass


class Context:
    """A small cancellable context usable by the bot interaction workers."""

    def __init__(self, parent: Any = None) -> None:
        self._event = asyncio.Event()
        self._parent = parent
        self._children: set[Context] = set()
        if isinstance(parent, Context):
            parent._children.add(self)
            if parent.cancelled():
                self._event.set()

    def cancel(self) -> None:
        if self._event.is_set():
            return
        self._event.set()
        for child in list(self._children):
            child.cancel()

    def cancelled(self) -> bool:
        return self._event.is_set() or ctx_cancelled(self._parent)

    def done(self) -> bool:
        return self.cancelled()

    async def wait(self) -> None:
        while not self.cancelled():
            try:
                await asyncio.wait_for(self._event.wait(), 0.05)
            except TimeoutError:
                continue

    def error(self) -> BaseException:
        parent_err = ctx_error(self._parent)
        if isinstance(parent_err, DeadlineExceeded):
            return parent_err
        return ContextCancelled("context canceled")


def ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, Context):
        return ctx.cancelled()
    if isinstance(ctx, asyncio.Event):
        return ctx.is_set()
    if isinstance(ctx, asyncio.Task):
        return ctx.cancelled() or ctx.done()
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except TypeError:
            return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except TypeError:
            return False
    return False


def ctx_error(ctx: Any) -> BaseException:
    if isinstance(ctx, Context):
        return ctx.error()
    return ContextCancelled("context canceled")


def with_timeout_ctx(ctx: Any, seconds: float) -> tuple[Context, asyncio.Task[None]]:
    """Derive a context that cancels itself after *seconds*."""
    scope = Context(ctx)

    async def runner() -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        scope.cancel()

    task = asyncio.ensure_future(runner())
    return scope, task


async def wait_ctx(ctx: Any, coro: Any) -> Any:
    """Await *coro* unless *ctx* gets cancelled first."""
    task = asyncio.ensure_future(coro)

    async def watcher() -> None:
        if ctx is None:
            return
        while not ctx_cancelled(ctx):
            await asyncio.sleep(0.05)
        if not task.done():
            task.cancel()

    watch = asyncio.ensure_future(watcher()) if ctx is not None else None
    try:
        return await task
    finally:
        if watch is not None:
            watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch