"""Content-addressed Docker image cache namespacing and reclamation."""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from typing import Any

LEGACY_DOCKER_IMAGE_PREFIX = "agentflow-img-"
DOCKER_IMAGE_CACHE_PREFIX = "agentflow-cache-"
RUNNER_DOCKER_IMAGE_PREFIX = DOCKER_IMAGE_CACHE_PREFIX + "runner-"
SANDBOX_LOCK_DIR = ".locks"

legacyDockerImagePrefix = LEGACY_DOCKER_IMAGE_PREFIX
dockerImageCachePrefix = DOCKER_IMAGE_CACHE_PREFIX
runnerDockerImagePrefix = RUNNER_DOCKER_IMAGE_PREFIX

try:
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None

# Windows has no flock; use process-local byte-keyed reader/writer locks so the
# in-process semantics of retain/removeUnused still hold.
_independent_lock_guard = threading.Lock()
_independent_locks: dict[str, dict[str, Any]] = {}


def _lock_state(path: str) -> dict[str, Any]:
    key = os.path.abspath(path)
    with _independent_lock_guard:
        state = _independent_locks.get(key)
        if state is None:
            state = {
                "cond": threading.Condition(),
                "readers": 0,
                "writer": False,
                "holders": {},
            }
            _independent_locks[key] = state
        return state


def flock(ctx: Any, handle: Any, lock_type: int) -> BaseException | None:
    """Goroutine-friendly shared/exclusive flock.

    lock_type mirrors syscall.LOCK_SH (1) / LOCK_EX (2). Returns None on success.
    """
    exclusive = bool(lock_type & 2) if isinstance(lock_type, int) else bool(lock_type)
    if _fcntl is None:
        return _flock_local(ctx, handle, exclusive, blocking=True)
    while True:
        if _ctx_cancelled(ctx):
            return _ctx_reason(ctx)
        try:
            flags = _fcntl.LOCK_EX if exclusive else _fcntl.LOCK_SH
            _fcntl.flock(handle.fileno(), flags | _fcntl.LOCK_NB)
            return None
        except BlockingIOError:
            time.sleep(0.05)
        except OSError as exc:
            if getattr(exc, "errno", None) in (11, 35):
                time.sleep(0.05)
                continue
            return exc


def flock_exclusive(ctx: Any, handle: Any) -> BaseException | None:
    return flock(ctx, handle, 2)


def try_flock_exclusive(handle: Any) -> tuple[bool, BaseException | None]:
    if _fcntl is None:
        path = getattr(handle, "name", str(id(handle)))
        state = _lock_state(path)
        with state["cond"]:
            if state["writer"] or state["readers"] > 0:
                return False, None
            state["writer"] = True
            state["holders"][id(handle)] = "w"
            return True, None
    try:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return True, None
    except BlockingIOError:
        return False, None
    except OSError as exc:
        if getattr(exc, "errno", None) in (11, 35):
            return False, None
        return False, exc


def unlock_file(handle: Any) -> None:
    if handle is None:
        return
    if _fcntl is None:
        path = getattr(handle, "name", str(id(handle)))
        state = _lock_state(path)
        with state["cond"]:
            holder = state["holders"].pop(id(handle), None)
            if holder == "w":
                state["writer"] = False
            elif holder == "r":
                state["readers"] = max(0, state["readers"] - 1)
            else:
                return
            state["cond"].notify_all()
        return
    try:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
    except OSError:
        return


def _flock_local(ctx: Any, handle: Any, exclusive: bool, blocking: bool) -> BaseException | None:
    path = getattr(handle, "name", str(id(handle)))
    state = _lock_state(path)
    with state["cond"]:
        while True:
            if _ctx_cancelled(ctx):
                return _ctx_reason(ctx)
            busy = state["writer"] if exclusive else (state["writer"] or state["readers"] > 0)
            if not busy:
                if exclusive:
                    state["writer"] = True
                    state["holders"][id(handle)] = "w"
                else:
                    state["readers"] += 1
                    state["holders"][id(handle)] = "r"
                return None
            if not blocking:
                return BlockingIOError(11, "resource temporarily unavailable")
            state["cond"].wait(timeout=0.05)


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


def _ctx_reason(ctx: Any) -> BaseException:
    if ctx is not None:
        check = getattr(ctx, "check", None)
        if callable(check):
            try:
                result = check()
                if isinstance(result, BaseException):
                    return result
            except Exception:
                pass
    return RuntimeError("context canceled")


def _dockerfile_fields(dockerfile: Any) -> tuple[str, dict[str, str]]:
    if isinstance(dockerfile, dict):
        content = str(dockerfile.get("content") or dockerfile.get("Content") or "")
        files = dockerfile.get("files") or dockerfile.get("Files") or {}
    else:
        content = str(getattr(dockerfile, "content", "") or "")
        files = getattr(dockerfile, "files", None) or {}
    return content, {str(k): str(v) for k, v in files.items()}


def docker_image_cache_key(dockerfile: Any) -> bytes:
    content, files = _dockerfile_fields(dockerfile)
    parts: list[bytes] = [content.encode("utf-8"), b"\x00"]
    for name in sorted(files.keys()):
        parts.extend([name.encode("utf-8"), b"\x00", files[name].encode("utf-8"), b"\x00"])
    return b"".join(parts)


dockerImageCacheKey = docker_image_cache_key


def docker_image_digest(dockerfile: Any) -> str:
    return hashlib.sha256(docker_image_cache_key(dockerfile)).digest()[:8].hex()


dockerImageDigest = docker_image_digest


class DockerImageCache:
    def __init__(self, prefix: str = "", lock_dir: str = "") -> None:
        self.prefix = prefix
        self.lock_dir = lock_dir

    @classmethod
    def create(cls, root: str, database: str = "") -> DockerImageCache:
        if (root or "").strip() == "":
            return cls()
        try:
            abs_root = os.path.abspath(root)
        except OSError:
            return cls()
        namespace = hashlib.sha256((abs_root + "\x00" + (database or "")).encode("utf-8")).digest()
        return cls(
            prefix=DOCKER_IMAGE_CACHE_PREFIX + namespace[:8].hex() + "-",
            lock_dir=os.path.join(abs_root, SANDBOX_LOCK_DIR, "images"),
        )

    def image_prefix(self) -> str:
        if self.prefix != "":
            return self.prefix
        return RUNNER_DOCKER_IMAGE_PREFIX

    imagePrefix = image_prefix

    async def acquire(
        self,
        ctx: Any,
        workspace: str,
        dockerfile: Any,
    ) -> tuple[str, Any, BaseException | None]:
        from . import sandbox_docker as docker_mod

        image = docker_mod.isolated_runtime_image(dockerfile)
        if image != "":
            if not await docker_mod.docker_image_exists(ctx, image):
                return "", None, docker_mod.runtime_image_missing_error(image)
            return image, (lambda: None), None
        dockerfile = docker_mod.effective_isolated_dockerfile(dockerfile)
        digest = docker_image_digest(dockerfile)
        image = self.image_prefix() + digest
        release, err = self.retain(ctx, image)
        if err is not None:
            return "", None, err
        build_err = await docker_mod.ensure_docker_image(
            ctx,
            workspace,
            dockerfile,
            image,
            LEGACY_DOCKER_IMAGE_PREFIX + digest,
        )
        if build_err is not None:
            if callable(release):
                release()
            return "", None, build_err
        return image, release, None

    async def is_cached(self, ctx: Any, dockerfile: Any) -> bool:
        from . import sandbox_docker as docker_mod

        content, _files = _dockerfile_fields(dockerfile)
        if content.strip() == "":
            return False
        image = docker_mod.isolated_runtime_image(dockerfile)
        if image != "":
            return await docker_mod.docker_image_exists(ctx, image)
        digest = docker_image_digest(docker_mod.effective_isolated_dockerfile(dockerfile))
        return await docker_mod.docker_image_exists(
            ctx, self.image_prefix() + digest
        ) or await docker_mod.docker_image_exists(ctx, LEGACY_DOCKER_IMAGE_PREFIX + digest)

    isCached = is_cached

    def open_lock(self, image: str) -> tuple[Any, BaseException | None]:
        try:
            os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        except OSError as exc:
            return None, RuntimeError(f"create image lock directory: {exc}")
        path = os.path.join(self.lock_dir, image + ".lock")
        try:
            handle = open(path, "a+b")
        except OSError as exc:
            return None, RuntimeError(f"open lock for Docker image {image}: {exc}")
        return handle, None

    openLock = open_lock

    def retain(self, ctx: Any, image: str) -> tuple[Any, BaseException | None]:
        if not self.owns(image):
            return (lambda: None), None
        handle, err = self.open_lock(image)
        if err is not None:
            return None, err
        lock_err = flock(ctx, handle, 1)
        if lock_err is not None:
            try:
                handle.close()
            except OSError:
                pass
            return None, lock_err

        def release() -> None:
            unlock_file(handle)
            try:
                handle.close()
            except OSError:
                pass

        return release, None

    def owns(self, image: str) -> bool:
        if self.prefix == "":
            return False
        if not image.startswith(self.prefix):
            return False
        digest = image[len(self.prefix) :]
        return re.fullmatch(r"[0-9a-fA-F]{16}", digest) is not None

    async def reclaim(self, ctx: Any, keep: set[str] | dict[str, Any] | None) -> tuple[int, BaseException | None]:
        from . import sandbox_docker as docker_mod

        keep_set = set(keep or ())
        out, err = await docker_mod._run_docker_stdout(
            ctx,
            [
                "docker",
                "images",
                "--format",
                "{{.Repository}}",
                "--filter",
                "reference=" + self.prefix + "*:latest",
            ],
        )
        if err is not None:
            return 0, RuntimeError(f"docker images for {self.prefix}: {err}")
        seen: set[str] = set()
        removed = 0
        failures: list[BaseException] = []
        for image in out.decode("utf-8", errors="replace").split():
            if not self.owns(image):
                continue
            if image in keep_set:
                continue
            if image in seen:
                continue
            seen.add(image)
            deleted, remove_err = await self.remove_unused(ctx, image)
            if remove_err is not None:
                failures.append(remove_err)
                if _ctx_cancelled(ctx):
                    break
            if deleted:
                removed += 1
        if failures:
            if len(failures) == 1:
                return removed, failures[0]
            return removed, RuntimeError("\n".join(str(item) for item in failures))
        return removed, None

    async def remove_unused(self, ctx: Any, image: str) -> tuple[bool, BaseException | None]:
        from . import sandbox_docker as docker_mod

        handle, err = self.open_lock(image)
        if err is not None:
            return False, err
        locked = False
        try:
            owned, lock_err = try_flock_exclusive(handle)
            if lock_err is not None:
                return False, lock_err
            if not owned:
                return False, None
            locked = True
            out, ps_err = await docker_mod._run_docker_stdout(
                ctx, ["docker", "ps", "-aq", "--filter", "ancestor=" + image]
            )
            if ps_err is not None:
                return False, RuntimeError(f"docker ps for {image}: {ps_err}")
            if out.decode("utf-8", errors="replace").strip() != "":
                return False, None
            rmi_out, rmi_err = await docker_mod._run_docker_output(
                ctx, ["docker", "rmi", image]
            )
            if rmi_err is not None:
                text = rmi_out.decode("utf-8", errors="replace")
                if "no such image" in text.lower():
                    return False, None
                return False, RuntimeError(f"docker rmi {image}: {rmi_err}: {text.strip()}")
            return True, None
        finally:
            if locked:
                unlock_file(handle)
            try:
                handle.close()
            except OSError:
                pass

    removeUnused = remove_unused

    Retain = retain
    Owns = owns
    Reclaim = reclaim
    OpenLock = open_lock
    Acquire = acquire
    IsCached = is_cached


def new_docker_image_cache(root: str, database: str = "") -> DockerImageCache:
    return DockerImageCache.create(root, database)


newDockerImageCache = new_docker_image_cache
dockerImageCache = DockerImageCache


__all__ = [
    "DOCKER_IMAGE_CACHE_PREFIX",
    "LEGACY_DOCKER_IMAGE_PREFIX",
    "RUNNER_DOCKER_IMAGE_PREFIX",
    "SANDBOX_LOCK_DIR",
    "DockerImageCache",
    "dockerImageCache",
    "dockerImageCacheKey",
    "dockerImageCachePrefix",
    "dockerImageDigest",
    "docker_image_cache_key",
    "docker_image_digest",
    "flock",
    "flock_exclusive",
    "legacyDockerImagePrefix",
    "newDockerImageCache",
    "new_docker_image_cache",
    "runnerDockerImagePrefix",
    "try_flock_exclusive",
    "unlock_file",
]
