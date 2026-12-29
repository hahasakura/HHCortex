"""Raw git plumbing execution in a workspace."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any

from .context import Context, as_context
from .ssh import ssh_remote_context_value

_EXECUTOR_KEY = "workspace_executor"
_HTTP_REMOTE_KEY = "http_remote"


@dataclass
class WorkspaceCommand:
    args: list[str]
    stdin: Any = None
    stdout_only: bool = False
    watch: Any = None

    @property
    def Args(self) -> list[str]:
        return self.args

    @property
    def Stdin(self):
        return self.stdin

    @property
    def StdoutOnly(self) -> bool:
        return self.stdout_only

    @property
    def Watch(self):
        return self.watch


def with_workspace_executor(ctx: Context | None, executor) -> Context:
    return as_context(ctx).with_value(_EXECUTOR_KEY, executor)


WithWorkspaceExecutor = with_workspace_executor


def workspace_executor(ctx: Context | None):
    return as_context(ctx).get(_EXECUTOR_KEY)


def has_workspace_executor(ctx: Context | None) -> bool:
    return workspace_executor(ctx) is not None


HasWorkspaceExecutor = has_workspace_executor


async def _stdin_bytes(stdin: Any) -> bytes | None:
    if stdin is None:
        return None
    if isinstance(stdin, bytes):
        return stdin
    if isinstance(stdin, str):
        return stdin.encode()
    if hasattr(stdin, "read"):
        value = stdin.read()
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, str):
            return value.encode()
        return bytes(value or b"")
    return bytes(stdin)


async def run_workspace_command_raw(ctx: Context | None, dir: str, spec: WorkspaceCommand) -> tuple[bytes, bytes, int]:
    executor = workspace_executor(ctx)
    if executor is not None:
        result = executor(as_context(ctx), dir, spec)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, tuple) and len(result) == 2:
            out, err = result
            if isinstance(err, BaseException):
                raise err
            if err:
                raise _git_err_from_value(err)
            return out if isinstance(out, bytes) else str(out or "").encode(), b"", 0
        if isinstance(result, tuple):
            out = result[0]
            return out if isinstance(out, bytes) else str(out).encode(), b"", 0
        return result if isinstance(result, bytes) else str(result or "").encode(), b"", 0
    kwargs: dict[str, Any] = {}
    if dir:
        kwargs["cwd"] = dir
    if spec.stdin is not None:
        kwargs["stdin"] = asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(
        "git",
        *spec.args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    data = await _stdin_bytes(spec.stdin) if spec.stdin is not None else None
    out, err = await proc.communicate(data)
    return out or b"", err or b"", proc.returncode if proc.returncode is not None else 0


async def run_workspace_command(ctx: Context | None, dir: str, spec: WorkspaceCommand) -> str:
    out, err, code = await run_workspace_command_raw(ctx, dir, spec)
    data = out if spec.stdout_only else out + err
    if code != 0:
        raise _git_err(code, data)
    return data.decode("utf-8", errors="replace")


RunWorkspaceCommand = run_workspace_command


async def _run_offline(ctx: Context | None, dir: str, args: list[str]) -> tuple[bytes, int]:
    from .workspace_inspection import run_offline_workspace_git_raw

    return await run_offline_workspace_git_raw(ctx, dir, tuple(args))


async def read_workspace_git(ctx: Context | None, dir: str, *args: str) -> bytes:
    if not has_workspace_executor(ctx) and (len(args) != 1 or args[0] != "--version"):
        out, code = await _run_offline(ctx, dir, list(args))
        if code != 0:
            raise _git_err(code, out)
        return out
    spec = WorkspaceCommand(args=["--no-optional-locks", *args], stdout_only=True)
    out, err, code = await run_workspace_command_raw(ctx, dir, spec)
    if code != 0:
        raise _git_err(code, out + err)
    return out


ReadWorkspaceGit = read_workspace_git


def _git_err_from_value(err: Any) -> Exception:
    if isinstance(err, BaseException):
        return err
    return _git_err(1, str(err).encode())


def _git_err(code: int, out: bytes) -> Exception:
    from .util import GitCommandError

    return GitCommandError(f"exit status {code}: {out.decode('utf-8', 'replace').strip()}", returncode=code)


def workspace_remote(ctx: Context | None, args: list[str]) -> str:
    for arg in args:
        if arg.startswith(("https://", "http://")) or _is_ssh(arg):
            return arg
    remote = ssh_remote_context_value(ctx)
    if remote:
        return remote
    value = as_context(ctx).get(_HTTP_REMOTE_KEY)
    return value if isinstance(value, str) else ""


def _is_ssh(value: str) -> bool:
    from .ssh_remote import is_ssh_reference

    return is_ssh_reference(value)


WorkspaceRemote = workspace_remote