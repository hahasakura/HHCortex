"""Discovery and safe offline inspection of git checkouts."""

from __future__ import annotations

import asyncio
import os
import stat as statmod
from dataclasses import dataclass, field
from typing import Any

from ..domain.models import RepositoryContext
from ..domain.run_eval import with_run_recovery
from .context import as_context
from .util import GitCommandError, env_to_map
from .workspace_exec import WorkspaceCommand, workspace_executor
from .worktree_metadata import (
    linked_worktree_git_args,
    open_checkout_workspace,
    workspace_checkout_metadata,
)

CHECKOUT_SCAN_DEPTH = 2
CHECKOUT_SCAN_LIMIT = 50
checkoutScanDepth = CHECKOUT_SCAN_DEPTH
checkoutScanLimit = CHECKOUT_SCAN_LIMIT


@dataclass
class Checkout:
    dir: str
    origin: str = ""
    remotes: list[str] = field(default_factory=list)
    heads: list[str] = field(default_factory=list)

    @property
    def Dir(self) -> str:
        return self.dir

    @property
    def Origin(self) -> str:
        return self.origin

    @property
    def Remotes(self) -> list[str]:
        return self.remotes

    @property
    def Heads(self) -> list[str]:
        return self.heads

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"dir": self.dir, "remotes": self.remotes, "heads": self.heads}
        if self.origin:
            data["origin"] = self.origin
        return data


async def checkouts(ctx: Any, root: str) -> list[Checkout]:
    return await _checkouts(ctx, root, False)


Checkouts = checkouts


async def checkouts_including_nested(ctx: Any, root: str) -> list[Checkout]:
    return await _checkouts(ctx, root, True)


CheckoutsIncludingNested = checkouts_including_nested


async def _checkouts(ctx: Any, root: str, include_nested: bool) -> list[Checkout]:
    dirs = checkout_directories(root, include_nested)
    out: list[Checkout] = []
    for directory in dirs:
        try:
            remotes_text = await checkout_git(
                ctx,
                directory,
                "config",
                "--local",
                "--no-includes",
                "--get-regexp",
                r"^remote\..*\.url$",
            )
        except Exception:
            remotes_text = ""
        try:
            heads_text = await checkout_git(
                ctx, directory, "for-each-ref", "--format=%(objectname)", "refs/heads"
            )
        except Exception:
            continue
        rel = os.path.relpath(directory, root).replace("\\", "/")
        checkout = Checkout(dir=rel, heads=unique_lines(heads_text))
        for line in remotes_text.split("\n"):
            entry = line.strip()
            key, sep, url = entry.partition(" ")
            if sep and url.strip() != "":
                value = url.strip()
                checkout.remotes.append(value)
                if key == "remote.origin.url":
                    checkout.origin = value
        out.append(checkout)
    return out


def unbound_workspace_repositories(root: str) -> list[RepositoryContext] | None:
    try:
        os.lstat(os.path.join(root, ".git"))
    except FileNotFoundError:
        pass
    except OSError:
        return None
    else:
        return None
    dirs = checkout_directories(root, False)
    repositories: list[RepositoryContext] = []
    for directory in dirs:
        rel = os.path.relpath(directory, root).replace("\\", "/")
        repositories.append(RepositoryContext(workspace_dir=rel))
    return repositories


UnboundWorkspaceRepositories = unbound_workspace_repositories


def checkout_directories(root: str, include_nested: bool) -> list[str]:
    dirs: list[str] = []

    def walk(directory: str, depth: int) -> None:
        if len(dirs) >= CHECKOUT_SCAN_LIMIT:
            return
        git_path = os.path.join(directory, ".git")
        try:
            info = os.lstat(git_path)
        except OSError:
            info = None
        if info is not None and statmod.S_ISDIR(info.st_mode):
            dirs.append(directory)
            if not include_nested:
                return
        if depth == CHECKOUT_SCAN_DEPTH:
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if (
                name.startswith(".")
                or name == "node_modules"
                or name == "vendor"
                or not entry.is_dir(follow_symlinks=False)
            ):
                continue
            walk(os.path.join(directory, name), depth + 1)

    walk(root, 0)
    return dirs


def same_checkout_origin(origin: str, remote: str) -> bool:
    origin, remote = (origin or "").strip(), (remote or "").strip()
    if os.path.isabs(origin) or os.path.isabs(remote):
        return os.path.normpath(origin) == os.path.normpath(remote)
    def normalize(raw: str) -> str:
        value = raw.rstrip("/")
        value = value.removesuffix(".git")
        return value

    origin, remote = normalize(origin), normalize(remote)
    return origin != "" and origin == remote


SameCheckoutOrigin = same_checkout_origin


async def existing_sop_checkout(ctx: Any, directory: str, remote: str) -> bool:
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        return False
    if not statmod.S_ISDIR(info.st_mode):
        base = os.path.basename(directory.rstrip("/\\"))
        from .util import go_quote

        raise ValueError(f"检出路径 {go_quote(base)} 不是普通目录")
    git_path = os.path.join(directory, ".git")
    try:
        git_dir = os.lstat(git_path)
    except OSError:
        git_dir = None
    if git_dir is not None and (statmod.S_ISDIR(git_dir.st_mode) or statmod.S_ISREG(git_dir.st_mode)):
        try:
            origin = await checkout_git(
                ctx, directory, "config", "--local", "--no-includes", "--get", "remote.origin.url"
            )
        except Exception:
            origin = ""
            matched = False
        else:
            matched = same_checkout_origin(origin, remote)
        if not matched:
            from .util import go_quote

            base = os.path.basename(directory.rstrip("/\\"))
            raise with_run_recovery(
                ValueError(f"检出目录 {go_quote(base)} 已有其他来源的仓库"),
                "repository_snapshot_mismatch",
            )
        return True
    try:
        entries = list(os.scandir(directory))
    except OSError:
        entries = []
    if entries:
        from .util import go_quote

        base = os.path.basename(directory.rstrip("/\\"))
        raise ValueError(f"检出目录 {go_quote(base)} 已有文件，请整理工作区后重试")
    return False


ExistingSOPCheckout = existing_sop_checkout


async def continue_sop_checkout(ctx: Any, directory: str, branch: str) -> None:
    if branch == "":
        return
    try:
        current = await checkout_git(ctx, directory, "symbolic-ref", "--quiet", "HEAD")
    except Exception:
        current = ""
    if current == "refs/heads/" + branch:
        return
    args = ["checkout", "--quiet", "-b", branch]
    try:
        await checkout_git(ctx, directory, "show-ref", "--verify", "refs/heads/" + branch)
    except Exception:
        pass
    else:
        args = ["checkout", "--quiet", branch]
    try:
        await checkout_git(ctx, directory, *args)
    except Exception as exc:
        raise ValueError(f"保留对话改动时无法切换到工作分支 {branch}：{exc}") from exc


ContinueSOPCheckout = continue_sop_checkout


async def cleanup_local_sop_branch(
    ctx: Any, directory: str, branch: str, fallback_branch: str
) -> bool:
    branch = (branch or "").strip()
    if directory == "" or branch == "":
        return False
    try:
        await checkout_git(ctx, directory, "show-ref", "--verify", "refs/heads/" + branch)
    except Exception:
        return False
    try:
        current = await checkout_git(ctx, directory, "symbolic-ref", "--quiet", "HEAD")
    except Exception:
        current = ""
    if current == "refs/heads/" + branch:
        candidates: list[str] = []
        fb = (fallback_branch or "").strip()
        if fb != "" and fb != branch:
            candidates.append(fb)
        for name in ("main", "master"):
            if name != branch:
                candidates.append(name)
        switched = False
        for candidate in candidates:
            try:
                await checkout_git(ctx, directory, "show-ref", "--verify", "refs/heads/" + candidate)
            except Exception:
                continue
            try:
                await checkout_git(ctx, directory, "checkout", "--quiet", candidate)
            except Exception as exc:
                raise exc
            switched = True
            break
        if not switched:
            await checkout_git(ctx, directory, "checkout", "--quiet", "--detach", "HEAD")
    await checkout_git(ctx, directory, "branch", "-D", branch)
    return True


CleanupLocalSOPBranch = cleanup_local_sop_branch


def checkout_argv(directory: str, git_dir: str, args: list[str]) -> list[str]:
    base = [
        "--git-dir=" + git_dir,
        "--work-tree=" + directory,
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


def checkout_env(extra: dict[str, str] | None = None) -> list[str]:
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
    if extra:
        for key, value in extra.items():
            env = [entry for entry in env if not entry.startswith(key + "=")]
            env.append(f"{key}={value}")
    return env


async def _checkout_git(ctx: Any, directory: str, *args: str) -> str:
    git_dir_path = os.path.join(directory, ".git")
    common_dir = ""
    git_args = ["--git-dir=.git", "--work-tree=."]
    try:
        info = os.lstat(git_dir_path)
    except OSError:
        info = None
    if info is not None and statmod.S_ISREG(info.st_mode):
        root, checkout = open_checkout_workspace(ctx, directory)
        metadata = workspace_checkout_metadata(root, checkout)
        git_args = linked_worktree_git_args(checkout, metadata)
        git_dir_path = os.path.join(root.name, metadata.dir)
        common_dir = os.path.join(root.name, metadata.common)
    executor = workspace_executor(ctx)
    if executor is not None:
        result = executor(as_context(ctx), directory, WorkspaceCommand(args=[*git_args, *args], stdout_only=True))
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, tuple) and len(result) == 2:
            out, err = result
            if isinstance(err, BaseException):
                raise err
            if err:
                raise GitCommandError(str(err))
            return str(out or "").strip()
        return str(result or "").strip()
    env = checkout_env()
    if common_dir:
        env.append("GIT_COMMON_DIR=" + common_dir)
    argv = checkout_argv(directory, git_dir_path, list(args))
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=directory,
        env=env_to_map(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _err = await proc.communicate()
    if proc.returncode:
        raise GitCommandError(f"exit status {proc.returncode}", returncode=proc.returncode)
    return (out or b"").decode("utf-8", errors="replace").strip()


checkout_git = _checkout_git


def unique_lines(text: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for line in (text or "").split("\n"):
        value = line.strip()
        if value != "" and value not in seen:
            seen.add(value)
            out.append(value)
    out.sort()
    return out


UniqueLines = unique_lines
