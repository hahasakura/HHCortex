"""Shared gitwork helpers: errors, subprocess plumbing and path utilities."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import shlex
from pathlib import Path
from typing import Any

from .context import Context, as_context


class GitError(Exception):
    """Base error for gitwork failures."""


class GitCommandError(GitError):
    """A git process exited unsuccessfully."""

    def __init__(self, message: str, *, returncode: int | None = None, output: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.output = output


class ErrWorkBranchExists(GitError):
    default_message = "远端已存在分支"

    def __init__(self, detail: str = "") -> None:
        super().__init__(f"{self.default_message} {detail}" if detail else self.default_message)


class ErrSSHKeyRequired(GitError):
    default_message = "未配置 Git SSH 密钥。请到「个人配置 → Git SSH 密钥」为该 SSH 主机添加私钥，并在代码托管平台为对应公钥授予仓库权限"

    def __init__(self) -> None:
        super().__init__(self.default_message)


def dev_null() -> str:
    return os.devnull


def go_quote(value: str) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def is_local_path(path: str) -> bool:
    """Check whether a path is local to the workspace root."""
    if path == "":
        return False
    if os.path.isabs(path):
        return False
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    if parts and parts[0] in {"", "."}:
        parts = parts[1:]
    return ".." not in parts and all(part != "" for part in parts) or path == "."


def filepath_to_slash(path: str) -> str:
    return path.replace("\\", "/")


def from_slash(path: str) -> str:
    return path.replace("/", os.sep)


def base_name(path: str) -> str:
    return os.path.basename(path.replace("\\", "/").rstrip("/"))


def dir_name(path: str) -> str:
    return os.path.dirname(path.replace("\\", "/").rstrip("/")) or "."


def file_ext(path: str) -> str:
    base = base_name(path)
    index = base.rfind(".")
    if index <= 0:
        return ""
    return base[index:]


def shell_quote(value: str) -> str:
    return shlex.quote(value)


def clean_path(path: str) -> str:
    return os.path.normpath(path)


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def run_subprocess(
    argv: list[str],
    *,
    cwd: str | None = None,
    env: list[str] | None = None,
    stdin: bytes | list[str] | None = None,
    combined: bool = True,
) -> tuple[bytes, int]:
    """Run one command and return (output bytes, returncode)."""
    env_map = env_to_map(env) if env is not None else None
    kwargs: dict[str, Any] = {}
    if cwd is not None:
        kwargs["cwd"] = cwd
    if env_map is not None:
        kwargs["env"] = env_map
    if stdin is not None:
        kwargs["stdin"] = asyncio.subprocess.PIPE
    if combined:
        kwargs["stdout"] = asyncio.subprocess.PIPE
        kwargs["stderr"] = asyncio.subprocess.STDOUT
    else:
        kwargs["stdout"] = asyncio.subprocess.PIPE
        kwargs["stderr"] = asyncio.subprocess.PIPE
        kwargs["stdin"] = asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
    input_bytes: bytes | None = None
    if stdin is not None:
        input_bytes = stdin if isinstance(stdin, bytes) else ("\0".join(stdin) + "\0").encode()
    if combined:
        out, _ = await proc.communicate(input_bytes)
        return out or b"", proc.returncode or 0
    out, err = await proc.communicate(input_bytes)
    return (out or b"") + (err or b""), proc.returncode or 0


def env_to_map(env: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in env:
        key, sep, value = entry.partition("=")
        if sep:
            out[key] = value
    return out


def map_to_env(values: dict[str, str]) -> list[str]:
    return [f"{key}={value}" for key, value in values.items()]


async def run_command_output(argv: list[str], *, cwd: str | None = None, env: list[str] | None = None) -> str:
    out, code = await run_subprocess(argv, cwd=cwd, env=env, combined=False)
    if code != 0:
        raise GitCommandError(f"exit status {code}: {out.decode('utf-8', 'replace').strip()}")
    return out


def coerce_ctx_workspace(first: Any, workspace: Any) -> tuple[Context, str]:
    """Support both ``(ctx, workspace)`` and ``(workspace)`` call styles."""
    if isinstance(first, Context):
        return first, "" if workspace is None else str(workspace)
    if workspace is None:
        return Context(), str(first)
    return as_context(first), str(workspace)


@contextlib.contextmanager
def noop():
    yield


def temp_dir_cleanup(path: str) -> None:
    import shutil

    with contextlib.suppress(OSError):
        shutil.rmtree(path, ignore_errors=True)


def encoding_replace(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def valid_utf8_lossy(text: str) -> str:
    """Replace invalid surrogate sequences with the replacement character."""
    return text.encode("utf-8", errors="replace").decode("utf-8", errors="replace")


def path_exists(path: str) -> bool:
    return Path(path).exists()