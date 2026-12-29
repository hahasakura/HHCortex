"""Host repository cache root selection."""

from __future__ import annotations

import hashlib
import os
import stat
from typing import Any

from hhcortex.domain.constants import (
    SandboxDriverBwrap,
    SandboxDriverDocker,
    SandboxDriverNative,
    SandboxDriverSeatbelt,
)

_repository_cache_root = ""


def set_repository_cache_root(workspace_root: str) -> None:
    global _repository_cache_root
    _repository_cache_root = ""
    if workspace_root is None or not str(workspace_root).strip():
        return
    workspace = os.path.abspath(workspace_root)
    if os.name != "posix":
        # On Unix the cache relies on /tmp permissions and uid ownership;
        # on other platforms keep the cache unset rather than weakening it.
        return
    parent = f"/tmp/.hhcortex-repository-cache-{os.geteuid()}"
    try:
        os.mkdir(parent, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(parent)
    if (
        info.st_uid != os.geteuid()
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) & 0o077 != 0
    ):
        raise RuntimeError("repository cache directory must be private and owned by the running user")
    scope = hashlib.sha256(workspace.encode("utf-8")).digest()
    _repository_cache_root = os.path.join(parent, scope[:16].hex())
    return


def repository_cache_root() -> str:
    return _repository_cache_root


def native_sandbox_driver(driver: str) -> bool:
    return (driver or "").strip() in (
        SandboxDriverNative,
        SandboxDriverSeatbelt,
        SandboxDriverBwrap,
    )


def with_repository_cache_for(ctx: Any, driver: str) -> Any:
    def _apply() -> Any:
        from hhcortex import gitwork

        if getattr(gitwork, "has_workspace_executor", lambda _ctx: False)(ctx):
            return ctx
        trimmed = (driver or "").strip()
        if not native_sandbox_driver(trimmed) and trimmed != SandboxDriverDocker:
            return ctx
        return gitwork.with_repository_cache(ctx, repository_cache_root())

    return _apply()


def with_repository_cache_in(ctx: Any, sb: Any) -> Any:
    if sb is None:
        return ctx
    from .managed_files import maybe_await

    _ = maybe_await

    def _driver() -> str:
        try:
            from .core import sandbox_driver

            return sandbox_driver(sb)
        except ImportError:
            driver = getattr(sb, "driver", None)
            if callable(driver):
                return driver()
            return str(getattr(sb, "provider", "") or "")

    return with_repository_cache_for(ctx, _driver())


__all__ = [
    "native_sandbox_driver",
    "repository_cache_root",
    "set_repository_cache_root",
    "with_repository_cache_for",
    "with_repository_cache_in",
]