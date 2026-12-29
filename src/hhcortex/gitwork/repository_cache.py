"""Bare repository cache used as a clone transport."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import shutil
import tempfile
import threading
import time
from typing import Any

from .. import procwatch
from .auth import Env, Redact, TokenFrom, redact, with_env_value
from .clone import CloneOptions
from .context import Context, as_context
from .git import Watch, _flatten_args, procwatch_deadline
from .http_credentials import redact_context_git_secrets
from .remote import validate_remote_url
from .util import GitCommandError, GitError, env_to_map, run_subprocess

_CACHE_ROOT_KEY = "repository_cache_root"
_CACHE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def with_repository_cache(ctx: Context | None, root: str) -> Context:
    if (root or "").strip() == "":
        return as_context(ctx)
    return as_context(ctx).with_value(_CACHE_ROOT_KEY, root)


WithRepositoryCache = with_repository_cache


def repository_cache_from(ctx: Context | None) -> str:
    value = as_context(ctx).get(_CACHE_ROOT_KEY)
    return value if isinstance(value, str) else ""


RepositoryCacheFrom = repository_cache_from


def repository_cache_path(root: str, repository_id: str) -> str:
    ident = (repository_id or "").strip()
    if (root or "").strip() == "" or not _CACHE_NAME.match(ident) or ".." in ident:
        return ""
    return os.path.join(root, ident + ".git")


RepositoryCachePath = repository_cache_path


async def clone_from_repository_cache(
    ctx: Any,
    root: str,
    repository_id: str,
    remote: str,
    branch: str,
    workspace: str,
    options: CloneOptions | None = None,
    watch: procwatch.Options | None = None,
) -> None:
    opts = options or CloneOptions()
    watch_opts = watch or procwatch.Options()
    directory = repository_cache_path(root, repository_id)
    if directory == "":
        from .util import go_quote

        raise GitError(f"仓库 {go_quote(repository_id)} 不能用作缓存目录名")
    branch = (branch or "").strip()
    if branch == "":
        raise GitError("repository cache checkout requires a ref")
    validate_remote_url(remote, True)
    require_empty_clone_directory(workspace)

    async def work(deadline: float | None) -> None:
        unlock = await lock_repository_cache(ctx, directory, deadline=deadline)
        try:
            with procwatch_deadline(deadline):
                await refresh_locked_cache(ctx, directory, remote, watch_opts)
                require_empty_clone_directory(workspace)
                try:
                    argv, env = local_git_command(
                        ctx, "-C", workspace, *opts.command(True, "--branch", branch, "--", directory, ".")
                    )
                    clone_watch = dataclasses.replace(
                        watch_opts,
                        redact=lambda line: redact_context_git_secrets(
                            ctx, redact(line, TokenFrom(ctx))
                        ),
                    )

                    async def build(control: Any) -> asyncio.subprocess.Process:
                        kwargs: dict[str, Any] = {}
                        if os.name != "nt":
                            kwargs["start_new_session"] = True
                        return await asyncio.create_subprocess_exec(
                            *argv,
                            stdin=asyncio.subprocess.DEVNULL,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.STDOUT,
                            cwd=workspace if os.path.isdir(workspace) else None,
                            env=env_to_map(env),
                            **kwargs,
                        )

                    try:
                        await procwatch.run(build, clone_watch, deadline=deadline)
                    except Exception as exc:
                        tail = getattr(exc, "tail", "") or ""
                        if procwatch.stopped(exc):
                            reason = getattr(exc, "reason", "")
                            if (
                                watch_opts.timeout > 0
                                and deadline is not None
                                and "在调用方时限内没有完成" in reason
                            ):
                                reclassified = procwatch.stop_error(
                                    procwatch.ERR_TIMEOUT,
                                    clone_watch,
                                    watch_opts.timeout,
                                    getattr(exc, "err", exc),
                                )
                                if isinstance(reclassified, procwatch.StoppedError):
                                    exc = reclassified
                                    reason = exc.reason
                            wrapped = procwatch.StoppedError(
                                f"git clone from repository cache: {reason}", exc
                            )
                            wrapped.tail = tail
                            raise wrapped from None
                        raise GitError(f"git clone from repository cache: {exc} ({tail})") from None
                    await local_git(ctx, "-C", workspace, "remote", "set-url", "origin", remote)
                except BaseException:
                    empty_directory(workspace)
                    raise
        finally:
            unlock()

    await procwatch.within_timeout(work, watch_opts)


CloneFromRepositoryCache = clone_from_repository_cache


async def refresh_locked_cache(
    ctx: Any, directory: str, remote: str, watch_opts: procwatch.Options
) -> None:
    configured = ""
    err: Exception | None = None
    try:
        configured = await local_git_output(
            ctx, "--git-dir", directory, "config", "--local", "--get", "remote.origin.url"
        )
    except Exception as exc:
        err = exc
    if err is not None or configured != remote:
        await replace_locked_cache(ctx, directory, remote, watch_opts)
        return
    updated_watch = dataclasses.replace(
        watch_opts, label=watch_opts.label.replace("克隆", "更新", 1)
    )
    try:
        await Watch(
            ctx,
            directory,
            updated_watch,
            "-C",
            directory,
            "fetch",
            "--progress",
            "--prune",
            "--force",
            "--",
            remote,
            "+refs/heads/*:refs/heads/*",
            "+refs/tags/*:refs/tags/*",
        )
    except Exception as exc:
        raise GitError(f"git fetch: {exc}") from exc
    try:
        advertised = await Watch(
            ctx, directory, updated_watch, "-C", directory, "ls-remote", "--symref", "--", remote, "HEAD"
        )
    except Exception as exc:
        raise GitError(f"git ls-remote HEAD: {exc}") from exc
    for line in advertised.split("\n"):
        if not line.endswith("\tHEAD"):
            continue
        head = line[: -len("\tHEAD")]
        if not head.startswith("ref: refs/heads/"):
            continue
        ref = head.removeprefix("ref: ")
        await local_git(ctx, "--git-dir", directory, "show-ref", "--verify", "--quiet", ref)
        await local_git(ctx, "--git-dir", directory, "symbolic-ref", "HEAD", ref)
        return
    raise GitError("remote does not advertise a symbolic HEAD")


RefreshLockedCache = refresh_locked_cache


async def replace_locked_cache(
    ctx: Any, directory: str, remote: str, watch_opts: procwatch.Options
) -> None:
    parent = os.path.dirname(directory)
    staging = tempfile.mkdtemp(prefix=os.path.basename(directory) + ".tmp-", dir=parent)
    try:
        try:
            await Watch(
                ctx,
                parent,
                watch_opts,
                "clone",
                "--bare",
                "--no-local",
                "--progress",
                "--",
                remote,
                staging,
            )
        except Exception as exc:
            raise GitError(f"git clone --bare: {exc}") from exc
        await local_git(ctx, "--git-dir", staging, "config", "gc.auto", "0")
        await local_git(ctx, "--git-dir", staging, "config", "maintenance.auto", "false")
        if os.path.exists(directory):
            shutil.rmtree(directory)
        os.rename(staging, directory)
        staging = ""
    finally:
        if staging and os.path.exists(staging):
            shutil.rmtree(staging, ignore_errors=True)


ReplaceLockedCache = replace_locked_cache


def require_empty_clone_directory(directory: str) -> None:
    entries = list(os.scandir(directory))
    if len(entries) != 0:
        raise GitError("repository checkout directory is not empty")


RequireEmptyCloneDirectory = require_empty_clone_directory


def empty_directory(directory: str) -> None:
    for entry in os.scandir(directory):
        path = os.path.join(directory, entry.name)
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(path)
        else:
            os.remove(path)


EmptyDirectory = empty_directory


def local_git_command(ctx: Any, dir_option: str, directory: str, *args: Any) -> tuple[list[str], list[str]]:
    extra = _flatten_args(args)
    argv = ["git", dir_option, directory, *extra]
    environment = with_env_value(Env(""), "GIT_CONFIG_NOSYSTEM", "1")
    environment = with_env_value(environment, "GIT_CONFIG_GLOBAL", os.devnull)
    environment = with_env_value(environment, "GIT_CONFIG_PARAMETERS", "")
    return argv, environment


LocalGitCommand = local_git_command


async def local_git(ctx: Any, dir_option: str, directory: str, *args: Any) -> str:
    return await local_git_output(ctx, dir_option, directory, *args)


LocalGit = local_git


async def local_git_output(ctx: Any, dir_option: str, directory: str, *args: Any) -> str:
    argv, environment = local_git_command(ctx, dir_option, directory, *args)
    try:
        out, code = await run_subprocess(argv, env=environment, combined=True)
    except OSError as exc:
        raise GitError(f"git {args[0]}: {exc}") from None
    text = out.decode("utf-8", errors="replace").strip()
    if code != 0:
        first = args[0] if args else ""
        raise GitError(f"git {first}: exit status {code} ({text})")
    return text


LocalGitOutput = local_git_output

_CACHE_FALLBACK_LOCKS: dict[str, threading.Lock] = {}
_CACHE_LOCKS_GUARD = threading.Lock()


async def lock_repository_cache(ctx: Any, directory: str, *, deadline: float | None = None) -> Any:
    os.makedirs(os.path.dirname(directory), mode=0o700, exist_ok=True)
    lock_path = directory + ".lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise
    # Try OS advisory locks; fall back to an in-process lock when unsupported.
    deadline_at = deadline
    locked = False
    try:
        if os.name == "posix":
            import fcntl

            while not locked:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except BlockingIOError:
                    if deadline_at is not None and time.monotonic() >= deadline_at:
                        raise TimeoutError("repository cache lock timed out") from None
                    await asyncio.sleep(0.1)
        else:
            try:
                import msvcrt

                while not locked:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                    except OSError:
                        if deadline_at is not None and time.monotonic() >= deadline_at:
                            raise TimeoutError("repository cache lock timed out") from None
                        await asyncio.sleep(0.1)
            except ImportError:
                pass
    except Exception:
        os.close(fd)
        raise
    if not locked:
        with _CACHE_LOCKS_GUARD:
            lock = _CACHE_FALLBACK_LOCKS.setdefault(lock_path, threading.Lock())
        lock.acquire()

        def release_fallback() -> None:
            lock.release()
            try:
                os.close(fd)
            except OSError:
                pass

        return release_fallback

    def release() -> None:
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                try:
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except (ImportError, OSError):
                    pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    return release


lockRepositoryCache = lock_repository_cache
LockRepositoryCache = lock_repository_cache

_ = (GitCommandError, Redact)
