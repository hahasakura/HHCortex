"""Isolated offline git inspection inside a workspace."""

from __future__ import annotations

import asyncio
import os
import stat as statmod
import tempfile
from typing import Any

from .context import Context, as_context
from .util import GitCommandError
from .worktree_metadata import (
    BASELINE_NAME,
    CheckoutMetadata,
    WorkspaceRoot,
    open_checkout_workspace,
    read_metadata_file,
    real_workspace_directory,
    workspace_checkout_metadata,
)

_GIT_TIMEOUT = 30.0


class WorkspaceInspection:
    def __init__(self, ctx: Context, root: WorkspaceRoot, checkout: str, metadata: CheckoutMetadata) -> None:
        self.ctx = ctx
        self.root = root
        self.checkout = checkout
        self.metadata = metadata

    def baseline(self) -> str:
        raw = read_metadata_file(self.root, os.path.join(self.metadata.dir, BASELINE_NAME), 80)
        return raw.strip()

    async def git(self, input_data: Any = None, *args: str) -> bytes:
        return await self._git_timeout(input_data, list(args))

    def _resolve_paths(self) -> tuple[str, str, str]:
        worktree = os.path.join(self.root.name, self.checkout)
        git_dir = os.path.join(self.root.name, self.metadata.dir)
        common_dir = os.path.join(self.root.name, self.metadata.common) if self.metadata.common else git_dir
        return worktree, git_dir, common_dir

    async def _git_timeout(self, input_data: Any, args: list[str]) -> bytes:
        if not args:
            raise ValueError("missing Git command")
        if args[0] == "diff":
            args = ["diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=dirty", *args[1:]]
        elif args[0] == "status":
            args = ["status", "--ignore-submodules=dirty", *args[1:]]
        worktree, git_dir, common_dir = self._resolve_paths()
        opts = ["-c", "safe.directory=", "-c", "maintenance.auto=false", "-c", "gc.auto=0"]
        from .workspace_inspection import checkout_argv, checkout_env

        argv = checkout_argv(worktree, git_dir, [*opts, *args])
        env = checkout_env(common_dir, isolated=True)
        stdin = _read_input(input_data)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=worktree,
                env=_env_map(env),
                stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=_GIT_TIMEOUT)
        except TimeoutError as exc:
            raise GitCommandError("git command timed out") from exc
        code = proc.returncode or 0
        if code != 0:
            stderr = (err or b"").decode("utf-8", errors="replace").strip()
            raise GitCommandError(f"git {args[0]}: exit status {code}: {stderr}", returncode=code)
        return out or b""

    async def stage_untracked(self) -> None:
        out = await self._git_timeout(None, ["ls-files", "-z", "--others", "--exclude-standard"])
        files: list[str] = []
        from .exclude import excluded, unquote_ls_files_path

        for raw in out.decode("utf-8", errors="surrogateescape").split("\x00"):
            rel = unquote_ls_files_path(raw).replace("\\", "/")
            if rel == "" or excluded(rel):
                continue
            files.append(rel)
        if not files:
            return
        payload = ("\x00".join(files) + "\x00").encode("utf-8", errors="surrogateescape")
        await self._git_timeout(payload, ["add", "-N", "--pathspec-from-file=-", "--pathspec-file-nul"])


def _read_input(value: Any) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    read = getattr(value, "read", None)
    if callable(read):
        data = read()
        return data if isinstance(data, bytes) else str(data).encode()
    return bytes(value)


def _env_map(env: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for entry in env:
        key, sep, value = entry.partition("=")
        if sep:
            result[key] = value
    return result


def checkout_argv(worktree: str, git_dir: str, args: list[str]) -> list[str]:
    base = [
        f"--git-dir={git_dir}",
        f"--work-tree={worktree}",
        "-c",
        "safe.directory=*",
        "-c",
        "core.fsmonitor=",
        "-c",
        "core.hooksPath=" + os.devnull,
        "-c",
        "core.pager=cat",
        "-c",
        "core.editor=true",
        "-c",
        "core.askPass=",
        "-c",
        "credential.helper=",
    ]
    return ["git", *base, *args]


def checkout_env(common_dir: str, *, isolated: bool = False, dir_value: str | None = None) -> list[str]:
    if isolated:
        return [
            "PATH=" + os.environ.get("PATH", ""),
            "LC_ALL=C",
            "GIT_CONFIG_NOSYSTEM=1",
            "GIT_CONFIG_GLOBAL=" + os.devnull,
            "GIT_ATTR_NOSYSTEM=1",
            "GIT_OPTIONAL_LOCKS=0",
            "GIT_TERMINAL_PROMPT=0",
            "GIT_ALLOW_PROTOCOL=",
            "GIT_NO_LAZY_FETCH=1",
            "GIT_COMMON_DIR=" + common_dir,
        ]
    env = [f"{key}={value}" for key, value in os.environ.items()]
    env.extend(
        [
            "GIT_CONFIG_NOSYSTEM=1",
            "GIT_CONFIG_GLOBAL=" + os.devnull,
            "GIT_TERMINAL_PROMPT=0",
            "GIT_OPTIONAL_LOCKS=0",
            "GIT_PAGER=cat",
            "GIT_ASKPASS=",
            "SSH_ASKPASS=",
        ]
    )
    if common_dir:
        env.append("GIT_COMMON_DIR=" + common_dir)
    if dir_value is not None:
        pass
    return env


async def checkout_git(ctx: Context | None, dir: str, *args: str) -> str:
    """Run checkoutGit: read a checkout without executing repository config."""
    from .checkouts import _checkout_git

    return await _checkout_git(ctx, dir, *args)


async def open_workspace_inspection(ctx: Context | None, dir: str) -> WorkspaceInspection:
    context = as_context(ctx)
    root, checkout = open_checkout_workspace(context, dir)
    metadata = workspace_checkout_metadata(root, checkout)
    real_workspace_directory(root, checkout)
    try:
        info = root.lstat(os.path.join(metadata.dir, "index"))
    except FileNotFoundError:
        pass
    except OSError:
        raise
    else:
        if not statmod.S_ISREG(info.st_mode):
            raise ValueError("checkout index is not a regular file")
    return WorkspaceInspection(context, root, checkout, metadata)


async def run_offline_workspace_git_raw(ctx: Context | None, dir: str, args: tuple[str, ...]) -> tuple[bytes, int]:
    try:
        inspection = await open_workspace_inspection(ctx, dir)
    except FileNotFoundError:
        raise
    try:
        out = await inspection.git(None, *args)
        return out, 0
    except GitCommandError as exc:
        return (exc.output or str(exc)).encode(), exc.returncode or 1


async def run_offline_workspace_git(ctx: Context | None, dir: str, *args: str) -> bytes:
    inspection = await open_workspace_inspection(ctx, dir)
    return await inspection.git(None, *args)


RunOfflineWorkspaceGit = run_offline_workspace_git


async def workspace_has_repo_work(ctx: Context | None, dir: str) -> bool:
    try:
        inspection = await open_workspace_inspection(ctx, dir)
    except Exception:
        return False
    try:
        baseline = inspection.baseline()
    except Exception:
        return False
    try:
        head = await inspection.git(None, "rev-parse", "HEAD")
        if head.decode("utf-8", errors="replace").strip() != baseline:
            return True
    except Exception:
        pass
    try:
        status = await inspection.git(None, "status", "--porcelain")
        return len(status.strip()) > 0
    except Exception:
        return False


WorkspaceHasRepoWork = workspace_has_repo_work


def temporary_directory() -> str:
    return tempfile.gettempdir()
