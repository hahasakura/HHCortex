from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.models import NodeRun


class _KeyedLock:
    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.refs = 0


class KeyedLocks:
    """Reference-counted keyed locks (synchronous lock acquisition)."""

    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.locks: dict[str, _KeyedLock] = {}

    def lock(self, key: str) -> Callable[[], None]:
        with self.mu:
            entry = self.locks.get(key)
            if entry is None:
                entry = _KeyedLock()
                self.locks[key] = entry
            entry.refs += 1
        entry.mu.acquire()
        released = False
        release_lock = threading.Lock()

        def release() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            entry.mu.release()
            with self.mu:
                entry.refs -= 1
                if entry.refs == 0:
                    self.locks.pop(key, None)

        return release

    async def async_lock(self, key: str) -> Callable[[], None]:
        """Acquire the keyed lock without blocking the event loop."""
        release = await asyncio.get_running_loop().run_in_executor(None, self.lock, key)
        return release


class AsyncKeyedLocks:
    """Async keyed locks backed by asyncio.Lock per key."""

    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.locks: dict[str, tuple[asyncio.Lock, list[int]]] = {}

    async def lock(self, key: str) -> Callable[[], None]:
        with self.mu:
            entry = self.locks.get(key)
            if entry is None:
                entry = (asyncio.Lock(), [0])
                self.locks[key] = entry
            entry[1][0] += 1
            lock = entry[0]
        await lock.acquire()
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            lock.release()
            with self.mu:
                entry[1][0] -= 1
                if entry[1][0] == 0:
                    self.locks.pop(key, None)

        return release


@dataclass
class NodeExecution:
    attempt: int
    cancel: Callable[[], Any] | None = None

    @property
    def Attempt(self) -> int:
        return self.attempt

    @property
    def Cancel(self):
        return self.cancel


def node_execution_live(nr: NodeRun | None, attempt: int) -> bool:
    """Report whether the persisted node still belongs to the started execution."""
    return nr is not None and nr.attempt == attempt and nr.status in ("running", "pending_input")


def _maybe_lock(lock: Any) -> Any:
    """Acquire an asyncio or threading lock from either sync or async context."""
    if lock is None:
        return None
    if isinstance(lock, asyncio.Lock):
        return lock
    if hasattr(lock, "acquire"):
        entered = lock.acquire()
        return entered
    return None


class ParallelExecMixin:
    """Engine methods for parallel execution."""

    def _exec_lock(self, key: str) -> Callable[[], None]:
        locks = getattr(self, "exec_locks", None)
        if locks is None:
            locks = KeyedLocks()
            self.exec_locks = locks
        return locks.lock(key)

    def lock_node_exec(self, run_id: str, node_id: str) -> Callable[[], None]:
        return self._exec_lock("node\x00" + run_id + "\x00" + node_id)

    def lock_agent_invocation(self, workspace_owner: str, agent_id: str) -> Callable[[], None]:
        return self._exec_lock("agent\x00" + workspace_owner + "\x00" + agent_id)

    def lock_pool_binding(self, run_id: str) -> Callable[[], None]:
        return self._exec_lock("pool\x00" + run_id)

    def register_node_execution(
        self, run_id: str, node_id: str, attempt: int, cancel: Callable[[], Any] | None
    ) -> Callable[[], None]:
        mu = self.node_exec_mu
        if hasattr(mu, "__enter__"):
            mu.acquire()
        try:
            if self.node_execs is None:
                self.node_execs = {}
            if run_id not in self.node_execs:
                self.node_execs[run_id] = {}
            self.node_execs[run_id][node_id] = NodeExecution(attempt=attempt, cancel=cancel)
        finally:
            if hasattr(mu, "__exit__"):
                mu.release()
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            mu.acquire()
            try:
                current = self.node_execs.get(run_id, {}).get(node_id)
                if current is not None and current.attempt == attempt:
                    self.node_execs[run_id].pop(node_id, None)
                    if not self.node_execs.get(run_id):
                        self.node_execs.pop(run_id, None)
            finally:
                mu.release()

        return release

    async def reconcile_node_executions(self, run_id: str) -> None:
        mu = self.node_exec_mu
        with mu:
            registered = dict(self.node_execs.get(run_id) or {})
        if not registered:
            return
        r = await self.repo.runs.run_state(run_id)
        if r is None:
            return
        for node_id, execution in registered.items():
            if not node_execution_live((r.nodes or {}).get(node_id), execution.attempt):
                if execution.cancel is not None:
                    execution.cancel()

    def cancel_node_executions(self, run_id: str, node_ids: set[str] | dict[str, bool]) -> None:
        with self.node_exec_mu:
            stale = [
                execution.cancel
                for node_id, execution in (self.node_execs.get(run_id) or {}).items()
                if node_id in node_ids
            ]
            stale = [cancel for cancel in stale if cancel is not None]
        for cancel in stale:
            cancel()


__all__ = [
    "AsyncKeyedLocks",
    "KeyedLocks",
    "NodeExecution",
    "ParallelExecMixin",
    "node_execution_live",
]