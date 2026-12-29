"""In-process long-lived task accounting and private agent-tool wrapper."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

from . import gin_helpers as gh


class InflightTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._n = 0
        self._event: asyncio.Event | None = None
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def add(self) -> Callable[[], None]:
        with self._lock:
            self._n += 1
        done = False

        def complete() -> None:
            nonlocal done
            with self._lock:
                if done:
                    return
                done = True
                self._n -= 1
                waiters = self._waiters
                self._waiters = []
            for loop, event in waiters:
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass

        return complete

    def count(self) -> int:
        with self._lock:
            return self._n

    async def wait(self, timeout: float | None = None) -> None:
        while True:
            with self._lock:
                if self._n <= 0:
                    return
                loop = asyncio.get_running_loop()
                event = asyncio.Event()
                self._waiters.append((loop, event))
            if timeout is None:
                await event.wait()
            else:
                try:
                    await asyncio.wait_for(event.wait(), timeout=timeout)
                except TimeoutError:
                    return


inflight_tasks = InflightTracker()


def new_inflight_tracker() -> InflightTracker:
    return InflightTracker()


class Background:
    """Controls autonomous work during shutdown/handover (StopClaiming -> WaitInflight -> Stop)."""

    def __init__(self, scheduler: Any = None, runner_controls: Any = None, gate: Any = None) -> None:
        self.scheduler = scheduler
        self.runner_controls = runner_controls
        self.recovery_gate = gate
        self.handed_over = False
        self._claim_done = False
        self._stop_done = False

    def stop_claiming(self) -> None:
        if self._claim_done:
            return
        self._claim_done = True
        if self.scheduler is not None:
            stop = getattr(self.scheduler, "stop", None) or getattr(self.scheduler, "Stop", None)
            if callable(stop):
                stop()

    def handed_over_event(self) -> None:
        self.handed_over = True
        if self.runner_controls is not None:
            hand_over = getattr(self.runner_controls, "hand_over", None) or getattr(
                self.runner_controls, "handOver", None
            )
            if callable(hand_over):
                hand_over()

    def handed_over_to_successor(self) -> bool:
        return self.handed_over

    async def wait_inflight(self, timeout: float | None = None) -> None:
        await inflight_tasks.wait(timeout)

    def inflight(self) -> int:
        return inflight_tasks.count()

    def stop(self) -> None:
        if self._stop_done:
            return
        self._stop_done = True
        self.stop_claiming()


async def run_after_gate(gate: Any, fn: Callable[[], Any]) -> None:
    if gate is None:
        result = fn()
        if hasattr(result, "__await__"):
            await result
        return
    if hasattr(gate, "__await__"):
        await gate
    result = fn()
    if hasattr(result, "__await__"):
        await result


class AgentToolHandler:
    """ASGI wrapper exposing only /internal/agent-tools/."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if not scope.get("path", "").startswith("/internal/agent-tools/"):
            response = gh.not_found_text()
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


__all__ = [
    "AgentToolHandler",
    "Background",
    "InflightTracker",
    "inflight_tasks",
    "new_inflight_tracker",
    "run_after_gate",
]