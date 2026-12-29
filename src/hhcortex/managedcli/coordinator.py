"""Cross-process coordination locks for claims, maintenance and updates.

Linux and macOS use ``flock``. Because the test-suite also runs on Windows, a best-effort ``LockFileEx`` fallback is provided there; other platforms report an unsupported error.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import stat as stat_module
import sys
from collections.abc import Awaitable, Callable
from typing import Any, Self

from .errors import ManagedCLIError
from .manifest import prepare_directory

MAINTENANCE_INTENT_LOCK_NAME = "maintenance-intent.lock"
USAGE_LOCK_NAME = "usage.lock"
LOCK_POLL_INTERVAL = 0.025

UNSUPPORTED_COORDINATION_ERROR = "managed CLI coordination is supported only on Linux and macOS"
UNSUPPORTED_LOCK_ERROR = "managed CLI coordination is unsupported on this platform"

try:  # POSIX
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


def _is_windows() -> bool:
    return os.name == "nt"


def _is_posix_unix() -> bool:
    return fcntl is not None and sys.platform.startswith(("linux", "darwin"))


class LockHandle:
    """An open coordinator lock file."""

    def __init__(self, fd: int, path: str) -> None:
        self._fd = fd
        self.path = path
        self.name = path
        self._closed = False

    def fileno(self) -> int:
        return self._fd

    @property
    def closed(self) -> bool:
        return self._closed

    def stat(self) -> os.stat_result:
        return os.fstat(self._fd)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        os.close(self._fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _check_root_dir(root: str) -> os.stat_result:
    try:
        info = os.lstat(root)
    except OSError as exc:
        raise ManagedCLIError(f"open managed CLI root: {exc}") from exc
    if not stat_module.S_ISDIR(info.st_mode) or stat_module.S_ISLNK(info.st_mode):
        raise ManagedCLIError(f"open managed CLI root: not a real directory: {root}")
    return info


def open_coordinator_lock(root: str, name: str) -> LockHandle:
    """Open (creating if needed) a permanent regular lock file under root."""

    if _is_posix_unix():
        return _open_coordinator_lock_posix(root, name)
    if _is_windows():
        return _open_coordinator_lock_windows(root, name)
    raise ManagedCLIError(UNSUPPORTED_COORDINATION_ERROR)


def _open_coordinator_lock_posix(root: str, name: str) -> LockHandle:
    _check_root_dir(root)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    root_fd = -1
    lock_fd = -1
    try:
        root_fd = os.open(root, dir_flags | nofollow)
        flags = os.O_RDWR | nofollow | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            lock_fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=root_fd)
        except FileExistsError:
            lock_fd = os.open(name, flags, dir_fd=root_fd)
    except OSError as exc:
        if lock_fd >= 0:
            os.close(lock_fd)
        raise ManagedCLIError(f"open managed CLI lock {name}: {exc}") from exc
    finally:
        if root_fd >= 0:
            os.close(root_fd)
    try:
        info = os.fstat(lock_fd)
    except OSError:
        os.close(lock_fd)
        raise
    if not stat_module.S_ISREG(info.st_mode):
        os.close(lock_fd)
        raise ManagedCLIError("lock must be a regular file")
    return LockHandle(lock_fd, os.path.join(root, name))


def _open_coordinator_lock_windows(root: str, name: str) -> LockHandle:
    _check_root_dir(root)
    path = os.path.join(root, name)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    if existing is not None and (
        not stat_module.S_ISREG(existing.st_mode) or stat_module.S_ISLNK(existing.st_mode)
    ):
        raise ManagedCLIError("lock must be a regular file")
    binary = getattr(os, "O_BINARY", 0)
    flags = os.O_RDWR | binary
    try:
        if existing is None:
            try:
                fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                fd = os.open(path, flags)
        else:
            fd = os.open(path, flags)
    except OSError as exc:
        raise ManagedCLIError(f"open managed CLI lock {name}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode):
            os.close(fd)
            raise ManagedCLIError("lock must be a regular file")
    except OSError:
        os.close(fd)
        raise
    return LockHandle(fd, path)


def try_coordinator_lock(handle: LockHandle, exclusive: bool) -> bool:
    if _is_posix_unix():
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(handle.fileno(), operation | fcntl.LOCK_NB)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError as exc:
            import errno

            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                return False
            raise
        return True
    if _is_windows():
        return _try_lock_windows(handle.fileno(), exclusive)
    raise ManagedCLIError(UNSUPPORTED_LOCK_ERROR)


def _try_lock_windows(fd: int, exclusive: bool) -> bool:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    lockfile_exclusive_lock = 0x00000002
    lockfile_fail_immediately = 0x00000001

    handle = msvcrt.get_osfhandle(fd)
    overlapped = _OVERLAPPED()
    flags = lockfile_fail_immediately | (lockfile_exclusive_lock if exclusive else 0)
    kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    kernel32.LockFileEx.restype = wintypes.BOOL
    result = kernel32.LockFileEx(
        wintypes.HANDLE(handle),
        flags,
        0,
        1,
        0,
        ctypes.byref(overlapped),
    )
    if result:
        return True
    error = ctypes.get_last_error()
    if error in (32, 33, 997):  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION, IO_PENDING
        return False
    raise OSError(error, ctypes.FormatError(error))


openCoordinatorLock = open_coordinator_lock
tryCoordinatorLock = try_coordinator_lock


async def lock(root: str, name: str, exclusive: bool) -> LockHandle:
    """Wait until the lock is acquired or the current task is cancelled."""

    await asyncio.sleep(0)
    prepare_directory(root, "")
    handle = open_coordinator_lock(root, name)
    try:
        while True:
            await asyncio.sleep(0)
            try:
                locked = try_coordinator_lock(handle, exclusive)
            except Exception as exc:
                raise ManagedCLIError(f"lock managed CLI {os.path.basename(handle.path)}: {exc}") from exc
            if locked:
                await asyncio.sleep(0)
                return handle
            await asyncio.sleep(LOCK_POLL_INTERVAL)
    except BaseException:
        handle.close()
        raise


class ClaimLease:
    """Holds usage across the entire HTTP claim, inventory pin, task and report."""

    def __init__(self, intent: LockHandle | None = None, usage: LockHandle | None = None) -> None:
        self.intent = intent
        self.usage = usage

    def close(self) -> None:
        if self is None:  # pragma: no cover - defensive guard for a missing receiver
            return
        errors: list[Exception] = []
        usage, self.usage = self.usage, None
        intent, self.intent = self.intent, None
        if usage is not None:
            try:
                usage.close()
            except Exception as exc:
                errors.append(exc)
        if intent is not None:
            try:
                intent.close()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ManagedCLIError("\n".join(str(err) for err in errors))

    async def aclose(self) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


async def _acquire_lease(root: str, exclusive: bool) -> ClaimLease:
    intent = await lock(root, MAINTENANCE_INTENT_LOCK_NAME, exclusive)
    lease = ClaimLease(intent=intent)
    try:
        lease.usage = await lock(root, USAGE_LOCK_NAME, exclusive)
    except BaseException:
        lease.close()
        raise
    if not exclusive:
        # Never retain shared intent across HTTP long polls.
        try:
            intent, lease.intent = lease.intent, None
            if intent is not None:
                intent.close()
        except BaseException:
            lease.close()
            raise
    return lease


async def BeginClaim(root: str) -> ClaimLease:
    return await _acquire_lease(root, False)


async def begin_claim(root: str) -> ClaimLease:
    return await BeginClaim(root)


async def _run_callback(fn: Callable[[], Any] | Callable[[], Awaitable[Any]]) -> Any:
    result = fn()
    if inspect.isawaitable(result):
        return await result
    return result


async def WithMaintenance(
    root: str,
    fn: Callable[[], Any] | Callable[[], Awaitable[Any]],
) -> Any:
    lease = await _acquire_lease(root, True)
    try:
        return await _run_callback(fn)
    finally:
        lease.close()


async def with_maintenance(
    root: str,
    fn: Callable[[], Any] | Callable[[], Awaitable[Any]],
) -> Any:
    return await WithMaintenance(root, fn)


async def WithUpdateLock(
    root: str,
    fn: Callable[[], Any] | Callable[[], Awaitable[Any]],
) -> Any:
    handle = await lock(root, "updater.lock", True)
    try:
        return await _run_callback(fn)
    finally:
        handle.close()


async def with_update_lock(
    root: str,
    fn: Callable[[], Any] | Callable[[], Awaitable[Any]],
) -> Any:
    return await WithUpdateLock(root, fn)


__all__ = [
    "LOCK_POLL_INTERVAL",
    "MAINTENANCE_INTENT_LOCK_NAME",
    "UNSUPPORTED_COORDINATION_ERROR",
    "UNSUPPORTED_LOCK_ERROR",
    "USAGE_LOCK_NAME",
    "BeginClaim",
    "ClaimLease",
    "LockHandle",
    "WithMaintenance",
    "WithUpdateLock",
    "begin_claim",
    "lock",
    "openCoordinatorLock",
    "open_coordinator_lock",
    "tryCoordinatorLock",
    "try_coordinator_lock",
    "with_maintenance",
    "with_update_lock",
]