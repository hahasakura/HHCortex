"""Per-run local package dependency cache mounts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import time
from typing import Any

from hhcortex.domain.models import SandboxProfile

from .identifier import safe_id
from .workspace_remove import remove_workspace_tree

DEPENDENCY_CACHE_DIRECTORY = ".hhcortex-dependency-cache"
DEPENDENCY_CACHE_MOUNT = "/hhcortex-dependency-cache"
DEPENDENCY_CACHE_MAX_AGE = 7 * 24 * 3600.0

dependencyCacheDirectory = DEPENDENCY_CACHE_DIRECTORY
dependencyCacheMount = DEPENDENCY_CACHE_MOUNT
dependencyCacheMaxAge = DEPENDENCY_CACHE_MAX_AGE

PACKAGE_CACHE_ENVIRONMENT: dict[str, str] = {
    "NPM_CONFIG_CACHE": DEPENDENCY_CACHE_MOUNT + "/npm",
    "npm_config_store_dir": DEPENDENCY_CACHE_MOUNT + "/pnpm",
    # Preserve the project's cacheFolder and enableGlobalCache settings.
    "YARN_GLOBAL_FOLDER": DEPENDENCY_CACHE_MOUNT + "/yarn",
    "PIP_CACHE_DIR": DEPENDENCY_CACHE_MOUNT + "/pip",
    "GOMODCACHE": DEPENDENCY_CACHE_MOUNT + "/go-modules",
}
packageCacheEnvironment = PACKAGE_CACHE_ENVIRONMENT


def _geteuid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if callable(getter) else 0


def _profile_dependency_cache_enabled(profile: Any) -> bool:
    return bool(getattr(profile, "dependency_cache", False)) and sandbox_supports_dependency_cache(profile)


def _profile_supports_dependency_cache(profile: Any) -> bool:
    if hasattr(profile, "supports_dependency_cache") and callable(profile.supports_dependency_cache):
        try:
            return bool(profile.supports_dependency_cache())
        except Exception:
            pass
    from hhcortex.domain.assets import sandbox_supports_dependency_cache

    return bool(sandbox_supports_dependency_cache(profile))


def sandbox_supports_dependency_cache(profile: Any) -> bool:
    return _profile_supports_dependency_cache(profile)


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
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            return check() is not None
        except Exception:
            return True
    return False


def dependency_cache_image_user(configured: str, uid: int) -> bool:
    user = (configured or "").strip().split(":", 1)[0]
    # Default/root images are run as the service UID on a non-root host.
    return user in ("", "root", "0", str(uid))


dependencyCacheImageUser = dependency_cache_image_user


def _profile_wire(profile: Any) -> dict[str, Any]:
    if isinstance(profile, dict):
        return profile
    to_wire = getattr(profile, "to_wire", None)
    if callable(to_wire):
        return dict(to_wire())
    return {
        "id": getattr(profile, "id", ""),
        "name": getattr(profile, "name", ""),
        "description": getattr(profile, "description", ""),
        "toolchain": getattr(profile, "toolchain", ""),
        "projectId": getattr(profile, "project_id", ""),
        "shared": getattr(profile, "shared", False),
        "driver": getattr(profile, "driver", ""),
        "readOnlyRootFS": getattr(profile, "read_only_root_fs", False),
        "dependencyCache": getattr(profile, "dependency_cache", False),
        "privileged": getattr(profile, "privileged", False),
        "networkDisabled": getattr(profile, "network_disabled", False),
        "cpuMillicores": getattr(profile, "cpu_millicores", 0),
        "memoryMiB": getattr(profile, "memory_mib", 0),
        "storageMiB": getattr(profile, "storage_mib", 0),
        "environment": getattr(profile, "environment", {}) or {},
        "dockerfile": getattr(profile, "dockerfile", None),
        "dockerfileId": getattr(profile, "dockerfile_id", ""),
    }


def dependency_cache_path(root: str, image: str, profile: Any) -> str:
    raw = json.dumps(_profile_wire(profile), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(image.encode("utf-8") + b"\x00" + raw).digest()[:16].hex()
    path = os.path.join(root, digest)
    if not os.path.isabs(path) or any(ch in path for ch in ",\r\n"):
        raise RuntimeError("unsupported dependency cache mount path")
    return path


dependencyCachePath = dependency_cache_path


def private_dependency_cache_directory(info: Any) -> bool:
    """Return whether a stat entry is a private (0700) service-owned directory."""
    if info is None:
        return False
    try:
        is_dir = bool(getattr(info, "is_dir", lambda: False)()) if not isinstance(info, os.stat_result) else stat.S_ISDIR(info.st_mode)
    except Exception:
        is_dir = False
    if not is_dir:
        return False
    if os.name == "nt":
        # Windows lacks POSIX ownership/mode bits; keep the directory check.
        return True
    try:
        uid = getattr(info, "st_uid", None)
        if uid is not None and int(uid) != _geteuid():
            return False
        mode = stat.S_IMODE(int(getattr(info, "st_mode", 0)))
        return mode == 0o700
    except Exception:
        return False


privateDependencyCacheDirectory = private_dependency_cache_directory


def make_private_dependency_cache_directory(path: str) -> BaseException | None:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        return exc
    try:
        info = os.lstat(path)
    except OSError as exc:
        return exc
    if not private_dependency_cache_directory(info):
        return RuntimeError("dependency cache must be a private, service-owned directory")
    try:
        if os.name != "nt":
            os.chmod(path, 0o700)
    except OSError:
        pass
    return None


makePrivateDependencyCacheDirectory = make_private_dependency_cache_directory


def touch_dependency_cache_root(root: str) -> BaseException | None:
    try:
        parent = os.lstat(os.path.dirname(root))
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    if not private_dependency_cache_directory(parent):
        return RuntimeError("dependency cache root must be private and service-owned")
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    if not private_dependency_cache_directory(info):
        return RuntimeError("dependency cache must be a private, service-owned directory")
    now = time.time()
    try:
        os.utime(root, (now, now))
    except OSError as exc:
        return exc
    return None


touchDependencyCacheRoot = touch_dependency_cache_root


def prepare_dependency_cache(root: str, image: str, profile: Any) -> str:
    path = dependency_cache_path(root, image, profile)
    for directory in (os.path.dirname(root), root, path):
        if directory:
            err = make_private_dependency_cache_directory(directory)
            if err is not None:
                raise err
    err = touch_dependency_cache_root(root)
    if err is not None:
        raise err
    return path


prepareDependencyCache = prepare_dependency_cache


def _resolve_docker_argv(args: list[str]) -> list[str]:
    resolved = list(args)
    if resolved and resolved[0] == "docker":
        import shutil

        found = shutil.which("docker")
        if found:
            resolved[0] = found
    return resolved


async def _run_output(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    if _ctx_cancelled(ctx):
        return b"", RuntimeError("context canceled")
    resolved = _resolve_docker_argv(args)
    try:
        proc = await asyncio.create_subprocess_exec(
            *resolved,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return b"", exc
    out, _err = await proc.communicate()
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


async def uses_local_dependency_cache_daemon(ctx: Any) -> bool:
    host = (os.environ.get("DOCKER_HOST") or "").strip()
    if host != "" and (os.environ.get("DOCKER_CONTEXT") or "").strip() == "":
        return host.startswith("unix://")
    out, err = await _run_output(
        ctx,
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
    )
    return err is None and out.decode("utf-8", errors="replace").strip().startswith("unix://")


usesLocalDependencyCacheDaemon = uses_local_dependency_cache_daemon


async def docker_sandbox_dependency_cache_directory(sandbox: Any, ctx: Any, image: str) -> str:
    profile = getattr(sandbox, "profile", None)
    requirements = getattr(sandbox, "requirements", None)
    root = getattr(requirements, "dependency_cache_root", "") if requirements is not None else ""
    limits = getattr(sandbox, "limits", None)
    storage_bytes = int(getattr(limits, "storage_bytes", 0) or 0) if limits is not None else 0
    if root == "" or not _profile_dependency_cache_enabled(profile) or storage_bytes > 0:
        return ""
    if not await uses_local_dependency_cache_daemon(ctx):
        return ""
    # The cache mount is writable by the existing sandbox user. Never chmod
    # it to grant an explicitly different image user access.
    out, err = await _run_output(
        ctx,
        ["docker", "image", "inspect", "--format", "{{.Id}}|{{.Config.User}}", image],
    )
    if err is not None:
        return ""
    line = out.decode("utf-8", errors="replace").strip()
    if "|" not in line:
        return ""
    image_id, user = line.split("|", 1)
    if image_id.strip() == "" or not dependency_cache_image_user(user, _geteuid()):
        return ""
    try:
        return prepare_dependency_cache(root, image_id, profile)
    except Exception:
        return ""


async def docker_sandbox_matches_dependency_cache_mount(sandbox: Any, source: str, image: str) -> bool:
    from .sandbox_docker import docker_bind_matches_workspace

    profile = getattr(sandbox, "profile", None)
    requirements = getattr(sandbox, "requirements", None)
    root = getattr(requirements, "dependency_cache_root", "") if requirements is not None else ""
    limits = getattr(sandbox, "limits", None)
    storage_bytes = int(getattr(limits, "storage_bytes", 0) or 0) if limits is not None else 0
    if source == "" or image == "" or root == "" or not _profile_dependency_cache_enabled(profile) or storage_bytes > 0:
        return False
    try:
        path = dependency_cache_path(root, image, profile)
    except Exception:
        return False
    return docker_bind_matches_workspace(source, path)


async def docker_sandbox_probe_dependency_cache(sandbox: Any, ctx: Any) -> bool:
    name = getattr(sandbox, "name", "")
    argv = _resolve_docker_argv(
        [
            "docker",
            "exec",
            name,
            "sh",
            "-c",
            'test -d "$1" && test -w "$1" && test -x "$1"',
            "cache",
            DEPENDENCY_CACHE_MOUNT,
        ]
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except TimeoutError:
            try:
                proc.kill()
            except OSError:
                pass
            await proc.wait()
            return False
        return proc.returncode == 0
    except OSError:
        return False


async def discard_run_dependency_cache(manager: Any, run_id: str) -> BaseException | None:
    raw_root = getattr(manager, "root", "") if manager is not None else ""
    id_value = safe_id(run_id)
    if manager is None or (raw_root or "").strip() == "" or id_value == "":
        return None
    path = manager.dependency_cache_root(id_value)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    ctx, _cancel = _canceled_context()
    lock, err = await manager.acquire_lock(ctx, id_value)
    if err is not None:
        if _ctx_cancelled(ctx):
            return None
        return err
    try:
        return await remove_dependency_cache_root(path)
    finally:
        if lock is not None:
            _unlock_handle(lock)


async def remove_dependency_cache_root(path: str) -> BaseException | None:
    try:
        info = os.lstat(os.path.dirname(path))
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    if not private_dependency_cache_directory(info):
        return RuntimeError("invalid dependency cache directory")
    try:
        remove_workspace_tree(path)
    except Exception as exc:
        return exc
    return None


removeDependencyCacheRoot = remove_dependency_cache_root


def _canceled_context() -> tuple[Any, Any]:
    class _Canceled:
        cancelled = True

        def check(self) -> BaseException:
            return RuntimeError("context canceled")

    return _Canceled(), None


def _unlock_handle(handle: Any) -> None:
    from .sandbox_image_cache import unlock_file

    unlock_file(handle)
    try:
        handle.close()
    except OSError:
        pass


async def reclaim_dependency_caches(
    manager: Any,
    live_run_ids: list[str],
    now: float | None = None,
) -> BaseException | None:
    raw_root = getattr(manager, "root", "") if manager is not None else ""
    if manager is None or (raw_root or "").strip() == "":
        return None
    cache_root = os.path.join(raw_root, DEPENDENCY_CACHE_DIRECTORY)
    try:
        root_info = os.lstat(cache_root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    if not private_dependency_cache_directory(root_info):
        return RuntimeError("invalid dependency cache directory")
    try:
        entries = list(os.scandir(cache_root))
    except OSError as exc:
        return exc
    keep = {safe_id(item) for item in live_run_ids}
    current = time.time() if now is None else float(now)
    failures: list[BaseException] = []
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode) or entry.name in keep:
            continue
        if current - info.st_mtime < DEPENDENCY_CACHE_MAX_AGE:
            continue
        ctx, _cancel = _canceled_context()
        lock, err = await manager.acquire_lock(ctx, entry.name)
        if err is not None:
            continue
        try:
            path = os.path.join(cache_root, entry.name)
            try:
                current_info = os.lstat(path)
            except OSError:
                current_info = None
            if (
                current_info is not None
                and stat.S_ISDIR(current_info.st_mode)
                and current - current_info.st_mtime >= DEPENDENCY_CACHE_MAX_AGE
            ):
                remove_err = await remove_dependency_cache_root(path)
                if remove_err is not None:
                    failures.append(remove_err)
        finally:
            if lock is not None:
                _unlock_handle(lock)
    if failures:
        if len(failures) == 1:
            return failures[0]
        return RuntimeError("\n".join(str(item) for item in failures))
    return None


ReclaimDependencyCaches = reclaim_dependency_caches
DiscardRunDependencyCache = discard_run_dependency_cache


# Populate the default profile marshal for convenience of tests.
_DEFAULT_PROFILE = SandboxProfile()


__all__ = [
    "DEPENDENCY_CACHE_DIRECTORY",
    "DEPENDENCY_CACHE_MAX_AGE",
    "DEPENDENCY_CACHE_MOUNT",
    "PACKAGE_CACHE_ENVIRONMENT",
    "DiscardRunDependencyCache",
    "ReclaimDependencyCaches",
    "dependencyCacheDirectory",
    "dependencyCacheImageUser",
    "dependencyCacheMaxAge",
    "dependencyCacheMount",
    "dependencyCachePath",
    "dependency_cache_image_user",
    "dependency_cache_path",
    "discard_run_dependency_cache",
    "docker_sandbox_dependency_cache_directory",
    "docker_sandbox_matches_dependency_cache_mount",
    "docker_sandbox_probe_dependency_cache",
    "makeDependencyCacheDirectory",
    "make_private_dependency_cache_directory",
    "packageCacheEnvironment",
    "prepareDependencyCache",
    "prepare_dependency_cache",
    "privateDependencyCacheDirectory",
    "private_dependency_cache_directory",
    "reclaim_dependency_caches",
    "removeDependencyCacheRoot",
    "remove_dependency_cache_root",
    "touchDependencyCacheRoot",
    "touch_dependency_cache_root",
    "usesLocalDependencyCacheDaemon",
    "uses_local_dependency_cache_daemon",
]

# Spelling alias used by some callers.
makeDependencyCacheDirectory = make_private_dependency_cache_directory
