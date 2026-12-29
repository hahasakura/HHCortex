"""Workspace directory lock files and in-use probes."""

from __future__ import annotations

import asyncio
import errno
import os
import threading
import time
from typing import Any

from .identifier import safe_id

SANDBOX_LOCK_DIR = ".locks"
sandboxLockDir = SANDBOX_LOCK_DIR
FLOCK_WAIT_SECONDS = 0.05
flockWait = FLOCK_WAIT_SECONDS

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

LOCK_SH = getattr(_fcntl, "LOCK_SH", 1)
LOCK_EX = getattr(_fcntl, "LOCK_EX", 2)
LOCK_NB = getattr(_fcntl, "LOCK_NB", 4)
LOCK_UN = getattr(_fcntl, "LOCK_UN", 8)

_registry_mu = threading.Lock()
_registry_exclusive: dict[str, int] = {}
_registry_shared: dict[str, set[int]] = {}


def _root_of(manager_or_root: Any) -> str:
    if isinstance(manager_or_root, (str, os.PathLike)):
        return os.fspath(manager_or_root)
    root = getattr(manager_or_root, "root", "")
    return "" if root is None else str(root)


def lock_path(manager_or_root: Any, id: str) -> str:
    root = _root_of(manager_or_root)
    return os.path.join(root, SANDBOX_LOCK_DIR, safe_id(id) + ".lock")


lockPath = lock_path


def manager_lock_path(manager: Any, id: str) -> str:
    return lock_path(manager, id)


def _file_key(f: Any) -> str:
    name = getattr(f, "name", None)
    if isinstance(name, (str, os.PathLike)):
        try:
            return os.path.realpath(os.fspath(name))
        except OSError:
            return str(name)
    try:
        fd = f.fileno() if hasattr(f, "fileno") else None
        if fd is not None:
            stat = os.fstat(fd)
            return f"ino:{getattr(stat, 'st_dev', 0)}:{getattr(stat, 'st_ino', 0)}"
    except OSError:
        pass
    return f"id:{id(f)}"


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            return True
    return False


def _registry_try_lock(f: Any, mode: int) -> bool:
    key = _file_key(f)
    owner = id(f)
    with _registry_mu:
        exclusive = _registry_exclusive.get(key)
        shared = _registry_shared.get(key, set())
        if mode == LOCK_SH:
            if exclusive is not None and exclusive != owner:
                return False
            shared = set(shared)
            shared.add(owner)
            _registry_shared[key] = shared
            return True
        if exclusive is not None and exclusive != owner:
            return False
        if any(holder != owner for holder in shared):
            return False
        _registry_exclusive[key] = owner
        return True


def _registry_unlock(f: Any) -> None:
    key = _file_key(f)
    owner = id(f)
    with _registry_mu:
        if _registry_exclusive.get(key) == owner:
            _registry_exclusive.pop(key, None)
        shared = _registry_shared.get(key)
        if shared is not None:
            shared.discard(owner)
            if not shared:
                _registry_shared.pop(key, None)


def _try_flock(f: Any, mode: int) -> bool:
    if _fcntl is not None:
        try:
            _fcntl.flock(f.fileno(), mode | LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return False
            raise
    return _registry_try_lock(f, mode)


async def flock(ctx: Any, f: Any, mode: int) -> None:
    while True:
        try:
            if _try_flock(f, mode):
                return
        except OSError as exc:
            if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise
        if _ctx_cancelled(ctx):
            raise RuntimeError("context canceled")
        await asyncio.sleep(FLOCK_WAIT_SECONDS)


async def flock_exclusive(ctx: Any, f: Any) -> None:
    await flock(ctx, f, LOCK_EX)


def unlock_file(f: Any) -> None:
    if f is None:
        return
    if _fcntl is not None:
        try:
            _fcntl.flock(f.fileno(), LOCK_UN)
        except OSError:
            pass
    else:
        _registry_unlock(f)
    try:
        f.close()
    except Exception:
        pass


def _open_lock_file(path: str, flags: int, mode: int) -> Any:
    return os.fdopen(os.open(path, flags, mode), "a+b")


async def acquire_lock(ctx: Any, manager_or_root: Any, id: str | None = None) -> Any:
    """Create/open the workspace lock file and hold its exclusive lock."""
    if id is None:
        # Accept (ctx, manager_or_root) only when the caller pre-joined the path;
        # keep a defensive error for an always-present id.
        raise TypeError("acquire_lock requires an id")
    root = _root_of(manager_or_root)
    os.makedirs(os.path.join(root, SANDBOX_LOCK_DIR), mode=0o700, exist_ok=True)
    path = lock_path(root, id)
    handle = os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b")
    try:
        await flock_exclusive(ctx, handle)
    except BaseException:
        try:
            handle.close()
        except Exception:
            pass
        raise
    return handle


acquireLock = acquire_lock


def workspace_in_use(manager_or_root: Any, name: str) -> bool:
    if manager_or_root is None or not name or name == SANDBOX_LOCK_DIR:
        return False
    root = _root_of(manager_or_root)
    if not root:
        return False
    path = lock_path(root, name)
    try:
        handle = os.fdopen(os.open(path, os.O_RDWR, 0o600), "r+b")
    except OSError:
        return False
    try:
        try:
            acquired = _try_flock(handle, LOCK_EX)
        except OSError:
            return False
        if not acquired:
            return True
        if _fcntl is not None:
            try:
                _fcntl.flock(handle.fileno(), LOCK_UN)
            except OSError:
                pass
        else:
            _registry_unlock(handle)
        return False
    finally:
        try:
            handle.close()
        except Exception:
            pass


workspaceInUse = workspace_in_use


class WorkspaceLockManagerMixin:
    """Optional helper exposing manager lock methods by composition."""

    root: str

    def lock_path(self, id: str) -> str:
        return lock_path(self.root, id)

    async def acquire_lock(self, ctx: Any, id: str) -> Any:
        return await acquire_lock(ctx, self.root, id)

    def workspace_in_use(self, name: str) -> bool:
        return workspace_in_use(self.root, name)


__all__ = [
    "FLOCK_WAIT_SECONDS",
    "LOCK_EX",
    "LOCK_NB",
    "LOCK_SH",
    "LOCK_UN",
    "SANDBOX_LOCK_DIR",
    "WorkspaceLockManagerMixin",
    "acquire_lock",
    "flock",
    "flockWait",
    "flock_exclusive",
    "lockPath",
    "lock_path",
    "manager_lock_path",
    "sandboxLockDir",
    "unlock_file",
    "workspaceInUse",
    "workspace_in_use",
]
_ = time