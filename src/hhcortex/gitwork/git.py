"""Git command execution shared by the gitwork operations.

Returns trimmed command output and raises :class:`GitError` subclasses on failure, keeping command output in the error text.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import os
from collections.abc import Iterator
from typing import Any

from .. import procwatch
from .auth import GIT_HTTP_PASS_ENV, GIT_HTTP_USER_ENV, redact, token_from, with_env_value
from .auth import env as git_env
from .context import as_context
from .http_credentials import (
    GIT_HTTP_HOST_ENV,
    GIT_HTTP_SCHEME_ENV,
    GIT_HTTP_URL_HOST_ENV,
    http_credential_for_command,
    private_http_home,
    redact_context_git_secrets,
    scoped_http_auth_args,
)
from .https_host import with_plain_http_redirects_disabled
from .ssh import ssh_command_environment
from .util import GitCommandError, GitError, env_to_map, maybe_await, run_subprocess
from .workspace_exec import WorkspaceCommand, has_workspace_executor, workspace_executor

CLONE_STALL_ENV = "AGENTFLOW_GIT_CLONE_STALL_TIMEOUT"
CLONE_TIMEOUT_ENV = "AGENTFLOW_GIT_CLONE_TIMEOUT"
CloneStallEnv = CLONE_STALL_ENV
CloneTimeoutEnv = CLONE_TIMEOUT_ENV

_PROCWATCH_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "hhcortex_gitwork_procwatch_deadline", default=None
)


@contextlib.contextmanager
def procwatch_deadline(deadline: float | None) -> Iterator[None]:
    token = _PROCWATCH_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _PROCWATCH_DEADLINE.reset(token)


def _flatten_args(args: tuple[Any, ...]) -> list[str]:
    if len(args) == 1 and isinstance(args[0], (list, tuple)):
        return [str(item) for item in args[0]]
    return [str(item) for item in args]


def _executor_result(result: Any) -> tuple[str, Exception | None]:
    if isinstance(result, tuple) and len(result) == 2:
        out, err = result
        if isinstance(err, BaseException):
            return ("" if out is None else str(out)), err
        if err:
            return ("" if out is None else str(out)), GitError(str(err))
        return ("" if out is None else str(out)), None
    return ("" if result is None else str(result)), None


def command_argv_env(workspace: str, ctx: Any, ssh_env: dict[str, str], args: list[str]):
    from .auth import command_dir

    directory = command_dir(workspace)
    credential, endpoint, remote = http_credential_for_command(ctx, args)
    auth_args = scoped_http_auth_args(credential)
    command_args = ["-c", "core.fsmonitor=", *auth_args, *args]
    environment = with_env_value(git_env(""), "PWD", directory)
    if not ssh_env:
        environment = with_env_value(environment, "GIT_CONFIG_GLOBAL", os.devnull)
        environment = with_env_value(environment, "GIT_CONFIG_NOSYSTEM", "1")
        environment = with_env_value(environment, "GIT_CONFIG_PARAMETERS", "")
        url_host = remote.host.lower() if remote is not None else ""
        if endpoint.scheme == "http" and credential.token != "":
            environment = with_plain_http_redirects_disabled(environment, remote)
        environment = with_env_value(environment, GIT_HTTP_HOST_ENV, endpoint.authority)
        environment = with_env_value(environment, GIT_HTTP_URL_HOST_ENV, url_host)
        environment = with_env_value(environment, GIT_HTTP_SCHEME_ENV, endpoint.scheme)
        environment = with_env_value(environment, GIT_HTTP_USER_ENV, credential.username)
        environment = with_env_value(environment, GIT_HTTP_PASS_ENV, credential.token)
    if ssh_env:
        environment = with_env_value(environment, "GIT_ALLOW_PROTOCOL", "ssh")
        environment = with_env_value(environment, "GIT_CONFIG_GLOBAL", os.devnull)
        environment = with_env_value(environment, "GIT_CONFIG_NOSYSTEM", "1")
        environment = with_env_value(environment, "GIT_CONFIG_PARAMETERS", "")
        for key, value in ssh_env.items():
            environment = with_env_value(environment, key, value)
    try:
        absolute = os.path.abspath(directory)
    except OSError:
        absolute = ""
    if absolute:
        environment = with_env_value(environment, "GIT_CEILING_DIRECTORIES", os.path.dirname(absolute))
    return ["git", *command_args], environment, directory


async def run(ctx: Any, workspace: str, *args: Any) -> str:
    """Execute git in workspace and return trimmed redacted output or raise."""
    argv_args = _flatten_args(args)
    if has_workspace_executor(ctx):
        executor = workspace_executor(ctx)
        result = await maybe_await(executor(as_context(ctx), workspace, WorkspaceCommand(args=argv_args)))
        out, err = _executor_result(result)
        if err is not None:
            raise err
        return out.strip()
    token = token_from(ctx)
    ssh_env, cleanup, err = ssh_command_environment(ctx, argv_args)
    if err is not None:
        raise err
    home, close_home = private_http_home(ctx)
    try:
        _argv, environment, directory = command_argv_env(workspace, ctx, ssh_env or {}, argv_args)
        if home:
            environment = with_env_value(environment, "HOME", home)
        try:
            out_bytes, code = await run_subprocess(
                _argv,
                cwd=directory,
                env=environment,
                combined=True,
            )
        except FileNotFoundError as exc:
            raise GitCommandError(str(exc)) from None
        text = redact_context_git_secrets(ctx, redact(out_bytes.decode("utf-8", errors="replace").strip(), token))
        if code != 0:
            message = f"exit status {code}: {text}" if text else f"exit status {code}"
            raise GitCommandError(message, returncode=code, output=text)
        return text
    finally:
        if cleanup is not None:
            cleanup()
        if close_home is not None:
            close_home()


Run = run


async def watch(ctx: Any, workspace: str, opts: procwatch.Options, *args: Any, _deadline: float | None = None) -> str:
    argv_args = _flatten_args(args)
    token = token_from(ctx)

    def redactor(line: str) -> str:
        return redact_context_git_secrets(ctx, redact(line, token))

    if opts is None:
        opts = procwatch.Options()
    opts = dataclasses.replace(opts, redact=redactor)
    if has_workspace_executor(ctx):
        executor = workspace_executor(ctx)
        result = await maybe_await(
            executor(as_context(ctx), workspace, WorkspaceCommand(args=argv_args, watch=opts))
        )
        out, err = _executor_result(result)
        if err is not None:
            raise err
        return out
    ssh_env, cleanup, err = ssh_command_environment(ctx, argv_args)
    if err is not None:
        raise err
    home, close_home = private_http_home(ctx)
    try:
        _argv, environment, directory = command_argv_env(workspace, ctx, ssh_env or {}, argv_args)
        if home:
            environment = with_env_value(environment, "HOME", home)
        env_map = env_to_map(environment)

        async def build(control: Any) -> asyncio.subprocess.Process:
            kwargs: dict[str, Any] = {}
            if os.name != "nt":
                kwargs["start_new_session"] = True
            return await asyncio.create_subprocess_exec(
                *_argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=directory,
                env=env_map,
                **kwargs,
            )

        try:
            effective_deadline = _deadline if _deadline is not None else _PROCWATCH_DEADLINE.get()
            text = await procwatch.run(build, opts, deadline=effective_deadline)
        except Exception as exc:
            tail = getattr(exc, "tail", "") or ""
            if tail:
                raise GitCommandError(f"{exc}: {tail}", output=tail) from None
            if (
                procwatch.stopped(exc)
                and opts.timeout > 0
                and effective_deadline is not None
                and "在调用方时限内没有完成" in getattr(exc, "reason", "")
            ):
                reclassified = procwatch.stop_error(
                    procwatch.ERR_TIMEOUT, opts, opts.timeout, getattr(exc, "err", exc)
                )
                if isinstance(reclassified, procwatch.StoppedError):
                    raise reclassified from None
            raise
        return text
    finally:
        if cleanup is not None:
            cleanup()
        if close_home is not None:
            close_home()


Watch = watch


async def c(ctx: Any, workspace: str, *args: Any) -> str:
    argv_args = _flatten_args(args)
    if has_workspace_executor(ctx):
        return await run(ctx, workspace, *argv_args)
    return await run(ctx, workspace, "-C", workspace, *argv_args)


C = c


async def rev_parse(ctx: Any, workspace: str, ref: str) -> tuple[str, bool]:
    try:
        out = await c(ctx, workspace, "rev-parse", "--verify", ref + "^{commit}")
    except Exception:
        return "", False
    return out.strip(), True


RevParse = rev_parse


async def fetch_branch(ctx: Any, workspace: str, branch: str, *options: Any) -> None:
    branch = (branch or "").strip()
    if branch == "":
        return
    extra = _flatten_args(options)
    args = ["fetch", *extra]
    refspec = "+refs/heads/" + branch + ":refs/remotes/origin/" + branch
    await c(ctx, workspace, *args, "origin", refspec)


FetchBranch = fetch_branch


async def is_shallow_repository(ctx: Any, workspace: str) -> bool:
    try:
        shallow = await c(ctx, workspace, "rev-parse", "--is-shallow-repository")
    except Exception as exc:
        raise GitError(f"check Git history depth: {exc}") from exc
    return shallow == "true"


IsShallowRepository = is_shallow_repository


async def fetch_branch_history(ctx: Any, workspace: str, branch: str, *options: Any) -> None:
    shallow = await is_shallow_repository(ctx, workspace)
    extra = _flatten_args(options)
    if shallow:
        extra = ["--unshallow", *extra]
    await fetch_branch(ctx, workspace, branch, *extra)


FetchBranchHistory = fetch_branch_history


async def track_remote_branches(ctx: Any, workspace: str) -> None:
    try:
        await c(ctx, workspace, "remote", "set-branches", "origin", "*")
    except Exception as exc:
        raise GitError(f"track remote heads: {exc}") from exc


TrackRemoteBranches = track_remote_branches