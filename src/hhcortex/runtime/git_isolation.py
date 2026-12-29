"""Git ignore isolation for AgentFlow runtime files and legacy config masking."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any

from .managed_files import (
    clean_native,
    go_quote,
    is_local_path,
    maybe_await,
    open_workspace_path,
    reject_workspace_symlinks,
    to_slash,
    write_managed_file,
)

LEGACY_PROJECT_AGENT_GIT_EXCLUDE_BLOCK = (
    "# AgentFlow managed sandbox: repository Agent configuration\n"
    "AGENTS.md\n"
    "AGENTS.override.md\n"
    "CLAUDE.md\n"
    "CLAUDE.local.md\n"
    "CODEBUDDY.md\n"
    ".mcp.json\n"
    ".agents/\n"
    ".codex/\n"
    ".claude/\n"
    ".codebuddy/\n"
)
AGENT_FLOW_GIT_EXCLUDE_COMMENT = "# AgentFlow managed runtime (hooks, bindings, invocation state)\n"
AGENT_FLOW_GIT_EXCLUDE_BLOCK = AGENT_FLOW_GIT_EXCLUDE_COMMENT + ".agentflow/\n"
AGENT_FLOW_GITFILE_EXCLUDE_BLOCK = AGENT_FLOW_GIT_EXCLUDE_COMMENT + "/*\n"

legacyProjectAgentGitExcludeBlock = LEGACY_PROJECT_AGENT_GIT_EXCLUDE_BLOCK
agentFlowGitExcludeComment = AGENT_FLOW_GIT_EXCLUDE_COMMENT
agentFlowGitExcludeBlock = AGENT_FLOW_GIT_EXCLUDE_BLOCK
agentFlowGitfileExcludeBlock = AGENT_FLOW_GITFILE_EXCLUDE_BLOCK

GIT_INDEX_LOCK_WAIT = 15.0
GIT_INDEX_LOCK_POLL = 0.2
GIT_INDEX_LOCK_FOREIGN_STALE_AFTER = 30 * 60.0

gitIndexLockWait = GIT_INDEX_LOCK_WAIT
gitIndexLockPoll = GIT_INDEX_LOCK_POLL
gitIndexLockForeignStaleAfter = GIT_INDEX_LOCK_FOREIGN_STALE_AFTER

_LEGACY_PROJECT_AGENT_DIR_NAMES = {".agents", ".codex", ".claude", ".codebuddy"}
_LEGACY_PROJECT_AGENT_FILE_NAMES = {
    "AGENTS.md",
    "AGENTS.override.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "CODEBUDDY.md",
    ".mcp.json",
}

git_exclude_mu = threading.Lock()


def is_legacy_project_agent_config_path(path: str) -> bool:
    clean = to_slash(clean_native(path))
    if clean in (".", "..") or clean.startswith(("../", "/")):
        return False
    parts = clean.split("/")
    if not parts:
        return False
    for part in parts[:-1]:
        if part in _LEGACY_PROJECT_AGENT_DIR_NAMES:
            return True
    last = parts[-1]
    return last in _LEGACY_PROJECT_AGENT_DIR_NAMES or last in _LEGACY_PROJECT_AGENT_FILE_NAMES


async def restore_legacy_workspace_agent_config(
    ctx: Any, workspace: str, repositories: list[Any]
) -> None:
    await restore_legacy_project_agent_config(ctx, workspace)
    for repo in repositories or []:
        directory = str(getattr(repo, "workspace_dir", "") or "").strip()
        if directory in ("", "."):
            continue
        if not is_local_path(directory) or os.path.basename(directory) != directory or directory in ("..",):
            continue
        target = os.path.join(workspace, directory)
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode):
            await restore_legacy_project_agent_config(ctx, target)


async def restore_legacy_project_agent_config(ctx: Any, workspace: str) -> None:
    try:
        git_info = os.lstat(os.path.join(workspace, ".git"))
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(git_info.st_mode):
        return
    with git_exclude_mu:
        target = os.path.join(workspace, ".git", "info", "exclude")
        base, rel = open_workspace_path(workspace, target)
        full = os.path.join(base, rel)
        try:
            info = os.lstat(full)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            return
        with open(full, "rb") as handle:
            content = handle.read()
        block = LEGACY_PROJECT_AGENT_GIT_EXCLUDE_BLOCK.encode("utf-8")
        if block not in content:
            return
        await clear_legacy_project_agent_git_index(ctx, workspace)
        write_managed_file(
            workspace, target, content.replace(block, b""), stat.S_IMODE(info.st_mode)
        )


def ensure_agent_flow_git_excludes(workspace: str) -> None:
    with git_exclude_mu:
        base, git_rel = open_workspace_path(workspace, os.path.join(workspace, ".git"))
        git_abs = os.path.join(base, git_rel)
        try:
            git_info = os.lstat(git_abs)
        except FileNotFoundError:
            return
        gitfile = stat.S_ISREG(git_info.st_mode)
        if gitfile:
            exclude_rel = os.path.join(".agentflow", ".gitignore")
            block_text = AGENT_FLOW_GITFILE_EXCLUDE_BLOCK
        elif stat.S_ISDIR(git_info.st_mode):
            exclude_rel = os.path.join(git_rel, "info", "exclude")
            block_text = AGENT_FLOW_GIT_EXCLUDE_BLOCK
        else:
            raise RuntimeError("workspace .git is neither a directory nor a regular file")
        reject_workspace_symlinks(base, exclude_rel)
        exclude_abs = os.path.join(base, exclude_rel)
        mode = 0o600
        existing = b""
        try:
            info = os.lstat(exclude_abs)
        except FileNotFoundError:
            info = None
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError(f"Git ignore path is not a regular file: {exclude_rel}")
            mode = stat.S_IMODE(info.st_mode)
            with open(exclude_abs, "rb") as handle:
                existing = handle.read()
        block = block_text.encode("utf-8")
        if block in existing:
            return
        parent = os.path.dirname(exclude_abs)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if existing and not existing.endswith(b"\n"):
            block = b"\n" + block
        if gitfile:
            write_managed_file(workspace, exclude_abs, existing + block, mode)
            return
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(exclude_abs, flags, mode)
        try:
            os.write(fd, block)
        except OSError as exc:
            raise RuntimeError(f"write AgentFlow runtime excludes: {exc}") from exc
        finally:
            os.close(fd)


async def _run_workspace_command(
    ctx: Any, workspace: str, args: list[str], stdin: bytes | None = None, stdout_only: bool = False
) -> tuple[str, BaseException | None]:
    try:
        from hhcortex import gitwork
    except ImportError:
        gitwork = None
    if gitwork is not None:
        try:
            workspace_command = getattr(gitwork, "WorkspaceCommand", None)
            run_cmd = getattr(gitwork, "run_workspace_command", None)
            if run_cmd is not None:
                cmd: Any
                if workspace_command is not None:
                    try:
                        cmd = workspace_command(args=args, stdin=stdin, stdout_only=stdout_only)
                    except TypeError:
                        cmd = workspace_command(
                            Args=args, Stdin=stdin, StdoutOnly=stdout_only
                        )
                else:
                    cmd = {"args": args, "stdin": stdin, "stdout_only": stdout_only}
                result = run_cmd(ctx, workspace, cmd)
                result = await maybe_await(result)
                if isinstance(result, tuple):
                    out = result[0] if result else ""
                    err = result[1] if len(result) > 1 else None
                    if isinstance(out, bytes):
                        out = out.decode("utf-8", "replace")
                    return str(out or ""), err
                if isinstance(result, bytes):
                    return result.decode("utf-8", "replace"), None
                return str(result or ""), None
        except Exception as exc:
            return "", exc
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
    )
    argv = ["git", "-C", workspace, *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except OSError as exc:
        return "", exc
    out, _ = await proc.communicate(stdin)
    text = (out or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        return text, RuntimeError(f"exit status {proc.returncode}")
    return text, None


def is_git_index_lock_conflict(output: bytes | str) -> bool:
    message = (
        output.decode("utf-8", "replace") if isinstance(output, (bytes, bytearray)) else str(output)
    ).lower()
    return "index.lock" in message and "file exists" in message


async def git_index_lock_path(ctx: Any, workspace: str) -> str:
    output, err = await _run_workspace_command(
        ctx, workspace, ["rev-parse", "--git-path", "index.lock"], stdout_only=True
    )
    if err is not None:
        raise err
    path = output.strip()
    if path == "":
        raise RuntimeError("git returned an empty index lock path")
    if not os.path.isabs(path):
        path = os.path.join(workspace, path)
    return clean_native(path)


def _ctx_error(ctx: Any) -> BaseException | None:
    if ctx is None:
        return None
    if getattr(ctx, "cancelled", False):
        return RuntimeError("context canceled")
    return None


async def clear_legacy_project_agent_git_index(ctx: Any, workspace: str) -> None:
    mode = "--no-skip-worktree"
    paths = await tracked_skipped_project_agent_config_paths(ctx, workspace)
    if not paths:
        return
    payload = b"".join(path.encode("utf-8") + b"\x00" for path in paths)

    async def run() -> tuple[str, BaseException | None]:
        return await _run_workspace_command(
            ctx, workspace, ["update-index", mode, "-z", "--stdin"], stdin=payload
        )

    output, err = await run()
    ctx_err = _ctx_error(ctx)
    if ctx_err is not None:
        raise ctx_err
    if err is None:
        return
    if not is_git_index_lock_conflict(output):
        raise RuntimeError(f"git update-index {mode}: {err}: {output.strip()}")
    try:
        lock_path = await git_index_lock_path(ctx, workspace)
    except BaseException as lock_exc:
        raise RuntimeError(
            f"git update-index {mode}: {err}: {output.strip()} (resolve index lock: {lock_exc})"
        ) from lock_exc
    in_use, confirmed, inspect_err = git_index_lock_in_use(ctx, lock_path)
    deadline = time.monotonic() + gitIndexLockWait
    while inspect_err is None and confirmed and in_use and time.monotonic() < deadline:
        ctx_err = _ctx_error(ctx)
        if ctx_err is not None:
            raise ctx_err
        await asyncio.sleep(gitIndexLockPoll)
        if not os.path.exists(lock_path):
            output, err = await run()
            if err is None:
                return
            if not is_git_index_lock_conflict(output):
                raise RuntimeError(f"git update-index {mode}: {err}: {output.strip()}")
        in_use, confirmed, inspect_err = git_index_lock_in_use(ctx, lock_path)
    ctx_err = _ctx_error(ctx)
    if ctx_err is not None:
        raise ctx_err
    if inspect_err is not None or not confirmed:
        raise RuntimeError(
            f"git update-index {mode}: {err}: {output.strip()} "
            f"(cannot safely inspect index lock: {inspect_err})"
        )
    if in_use:
        raise RuntimeError(
            f"git update-index {mode}: {err}: {output.strip()} "
            "(index lock is held by a live process)"
        )
    try:
        os.unlink(lock_path)
    except FileNotFoundError:
        pass
    except OSError as remove_err:
        raise RuntimeError(
            f"git update-index {mode}: {err}: {output.strip()} "
            f"(remove stale index lock: {remove_err})"
        ) from remove_err
    output, err = await run()
    if err is not None:
        raise RuntimeError(
            f"git update-index {mode} after stale index lock cleanup: {err}: {output.strip()}"
        )


def git_index_lock_in_use(ctx: Any, lock_path: str) -> tuple[bool, bool, BaseException | None]:
    if sys.platform.startswith("linux"):
        return git_index_lock_in_use_proc(lock_path)
    lsof = shutil.which("lsof")
    if lsof is None:
        return False, False, FileNotFoundError("lsof")
    try:
        proc = subprocess.run(
            [lsof, "-t", "--", lock_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    except OSError as exc:
        return False, False, exc
    output = proc.stdout or b""
    if output.strip():
        return True, True, None
    if proc.returncode == 0:
        return False, True, None
    if proc.returncode == 1:
        return False, True, None
    return False, False, RuntimeError(f"lsof exited with status {proc.returncode}")


def git_index_lock_in_use_proc(lock_path: str) -> tuple[bool, bool, BaseException | None]:
    return git_index_lock_held_under("/proc", lock_path, os.geteuid())


def git_index_lock_held_under(
    proc_root: str, lock_path: str, self_uid: int
) -> tuple[bool, bool, BaseException | None]:
    want = os.path.abspath(lock_path)
    try:
        lock = os.lstat(want)
    except FileNotFoundError:
        return False, True, None
    except OSError as exc:
        return False, False, exc
    if not stat.S_ISREG(lock.st_mode) or not hasattr(lock, "st_uid"):
        return False, False, RuntimeError(f"index lock {want} is not a regular file")
    try:
        entries = list(os.scandir(proc_root))
    except OSError as exc:
        return False, False, exc
    uncertain = False
    foreign_owner = lock.st_uid != self_uid
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        if not entry.name.isdigit():
            continue
        proc_dir = os.path.join(proc_root, entry.name)
        try:
            held = _fd_dir_holds_file(os.path.join(proc_dir, "fd"), want, lock)
        except FileNotFoundError:
            continue
        except OSError:
            if foreign_owner and _proc_may_own_file(proc_dir, lock.st_uid):
                uncertain = True
            continue
        if held:
            return True, True, None
    if uncertain and time.time() - lock.st_mtime >= gitIndexLockForeignStaleAfter:
        uncertain = False
    return False, not uncertain, None


def _fd_dir_holds_file(fd_dir: str, want: str, lock: os.stat_result) -> bool:
    entries = list(os.scandir(fd_dir))
    for entry in entries:
        link = os.path.join(fd_dir, entry.name)
        try:
            target = os.readlink(link)
        except OSError:
            continue
        if not target.startswith("/"):
            continue
        if target == want:
            return True
        try:
            opened = os.stat(link)
        except OSError:
            continue
        if (opened.st_dev, opened.st_ino) == (lock.st_dev, lock.st_ino):
            return True
    return False


def _proc_may_own_file(proc_dir: str, uid: int) -> bool:
    try:
        with open(os.path.join(proc_dir, "status"), "r", encoding="utf-8", errors="replace") as handle:
            status = handle.read()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for line in status.split("\n"):
        fields = line.split()
        if len(fields) < 2 or fields[0] != "Uid:":
            continue
        for field in fields[1:]:
            try:
                parsed = int(field, 10)
            except ValueError:
                return True
            if parsed == uid:
                return True
        return False
    return True


async def tracked_skipped_project_agent_config_paths(ctx: Any, workspace: str) -> list[str]:
    output, err = await _run_workspace_command(
        ctx, workspace, ["ls-files", "-v", "-z"], stdout_only=True
    )
    if err is not None:
        raise RuntimeError(f"list tracked project Agent configuration: {err}") from err
    paths: list[str] = []
    for entry in output.split("\x00"):
        if not entry:
            continue
        if len(entry) < 3 or entry[1] != " ":
            continue
        path = entry[2:]
        if entry[0] in ("S", "s") and is_legacy_project_agent_config_path(path):
            paths.append(path)
    return paths


_ = go_quote

__all__ = [
    "AGENT_FLOW_GITFILE_EXCLUDE_BLOCK",
    "AGENT_FLOW_GIT_EXCLUDE_BLOCK",
    "AGENT_FLOW_GIT_EXCLUDE_COMMENT",
    "LEGACY_PROJECT_AGENT_GIT_EXCLUDE_BLOCK",
    "agentFlowGitExcludeBlock",
    "agentFlowGitExcludeComment",
    "agentFlowGitfileExcludeBlock",
    "clear_legacy_project_agent_git_index",
    "ensure_agent_flow_git_excludes",
    "gitIndexLockForeignStaleAfter",
    "gitIndexLockPoll",
    "gitIndexLockWait",
    "git_index_lock_held_under",
    "git_index_lock_in_use",
    "git_index_lock_in_use_proc",
    "git_index_lock_path",
    "is_git_index_lock_conflict",
    "is_legacy_project_agent_config_path",
    "legacyProjectAgentGitExcludeBlock",
    "restore_legacy_project_agent_config",
    "restore_legacy_workspace_agent_config",
    "tracked_skipped_project_agent_config_paths",
]