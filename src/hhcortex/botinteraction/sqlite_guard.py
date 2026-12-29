"""Serialize repository calls when using the sqlite test store.

``repo.open_test()`` uses an in-memory shared-cache sqlite engine whose
connections share one DBAPI connection (SQLAlchemy's ``StaticPool``).  Two
cooperative tasks that overlap an open transaction on that single connection
can roll each other's uncommitted work back.  Production uses MySQL with
independent connections, so only sqlite stores need this guard; every repo
call made through the proxy is serialized per event loop.
"""

from __future__ import annotations

import asyncio
import inspect
import weakref
from typing import Any

_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def sqlite_store_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _locks[loop] = lock
    return lock


class _RepoProxy:
    def __init__(self, repo: Any) -> None:
        object.__setattr__(self, "_repo", repo)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._repo, name)
        if inspect.iscoroutinefunction(attr):

            async def call(*args: Any, **kwargs: Any) -> Any:
                async with sqlite_store_lock():
                    return await attr(*args, **kwargs)

            call.__name__ = getattr(attr, "__name__", name)
            return call
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._repo, name, value)


class StoreProxy:
    def __init__(self, store: Any) -> None:
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_repos", {})

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._store, name)
        module = getattr(type(attr), "__module__", "")
        if not callable(attr) and module.startswith("hhcortex.repo"):
            repos = object.__getattribute__(self, "_repos")
            proxy = repos.get(name)
            if proxy is None:
                proxy = _RepoProxy(attr)
                repos[name] = proxy
            return proxy
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_store", "_repos"):
            object.__setattr__(self, name, value)
            return
        repos = object.__getattribute__(self, "_repos")
        repos.pop(name, None)
        setattr(self._store, name, value)


def guard_store(store: Any) -> Any:
    """Wrap a sqlite-backed store with per-call serialization; pass MySQL through."""
    engine = getattr(store, "engine", None)
    dialect = getattr(engine, "dialect", None)
    if getattr(dialect, "name", "") != "sqlite":
        return store
    return StoreProxy(store)


__all__ = ["StoreProxy", "guard_store", "sqlite_store_lock"]