"""Workspace Git execution routed through the selected LOOP sandbox."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import inspect
import os
import posixpath
from typing import Any

from hhcortex import gitwork, procwatch
from hhcortex.procwatch import LineWriter

from .command_binding import WORKSPACE_GIT_SECRET_ENVIRONMENT
from .core import CommandSpec, RunCredentials, sandbox_driver
from .managed_files import maybe_await
from .project_credentials import _clear_project_credential_env
from .run_git_credentials import (
    redact_run_git_secrets,
    run_git_environment,
    with_command_environment,
)
from .sandbox_docker_orphans import unwrap_sandbox

_ALLOWED_PROTOCOLS = "https:http:ssh:git:file"


def _err_ssh_key_required() -> str:
    error_cls = getattr(gitwork, "ErrSSHKeyRequired", None)
    if error_cls is not None:
        try:
            return str(error_cls())
        except Exception:
            return str(getattr(error_cls, "default_message", error_cls))
    return "未配置 Git SSH 密钥"


def _go_path_dir(value: str) -> str:
    if value == "":
        return "."
    slashed = value.replace("\\", "/")
    while len(slashed) > 1 and slashed.endswith("/"):
        slashed = slashed[:-1]
    if slashed == "/":
        return "/"
    index = slashed.rfind("/")
    if index < 0:
        return "."
    if index == 0:
        return "/"
    return slashed[:index]


def _rel_is_local(rel: str) -> bool:
    if rel == "":
        return False
    if os.path.isabs(rel):
        return False
    normalized = rel.replace("\\", "/")
    if normalized == ".":
        return True
    if normalized == ".." or normalized.startswith("../"):
        return False
    parts = normalized.split("/")
    return all(part not in ("", "..") for part in parts)


def _ctx_error(ctx: Any) -> BaseException | None:
    if ctx is None:
        return None
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return RuntimeError("context canceled")
        except Exception:
            return RuntimeError("context canceled")
    elif cancelled:
        return RuntimeError("context canceled")
    is_cancelled = getattr(ctx, "is_cancelled", None)
    if callable(is_cancelled):
        try:
            if is_cancelled():
                return RuntimeError("context canceled")
        except Exception:
            return RuntimeError("context canceled")
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            result = check()
        except BaseException as exc:
            return exc
        if isinstance(result, BaseException):
            return result
    return None


def _sandbox_workspace(sandbox: Any) -> str:
    value = getattr(sandbox, "workspace", None)
    if callable(value):
        return str(value() or "")
    return str(value or "")


def _cred_attr(credential: Any, name: str, default: Any = "") -> Any:
    if isinstance(credential, dict):
        return credential.get(name, default)
    return getattr(credential, name, default)


def _close_quietly(stop: Any) -> None:
    if not callable(stop):
        return
    try:
        result = stop()
        if inspect.isawaitable(result):
            # Close callbacks are synchronous; best effort for awaitables.
            close = getattr(result, "close", None)
            if callable(close):
                close()
    except Exception:
        pass


def with_sandbox_git(ctx: Any, sandbox: Any, credentials: Any) -> Any:
    """Route Git workspace preparation through the selected LOOP sandbox."""

    async def executor(
        exec_ctx: Any, directory: str, git_command: Any
    ) -> tuple[str, BaseException | None]:
        # Automated checkout uses Git authentication scoped to the remote.
        exec_ctx = _clear_project_credential_env(exec_ctx)
        if sandbox is None:
            return "", RuntimeError("shared checkout preparation requires the LOOP sandbox")
        workspace = _sandbox_workspace(sandbox)
        try:
            rel = os.path.relpath(directory, workspace)
        except (OSError, ValueError):
            return "", RuntimeError("Git directory is outside the LOOP workspace")
        if not _rel_is_local(rel):
            return "", RuntimeError("Git directory is outside the LOOP workspace")
        guest_dir = directory
        is_docker = sandbox_driver(sandbox) == "docker"
        if is_docker:
            guest_dir = posixpath.normpath(
                posixpath.join("/workspace", rel.replace(os.sep, "/"))
            )
        args = list(getattr(git_command, "args", None) or [])
        stdin = getattr(git_command, "stdin", None)
        stdout_only = bool(getattr(git_command, "stdout_only", False))
        watch = getattr(git_command, "watch", None)
        command = CommandSpec(
            working_dir=guest_dir,
            provider="git",
            stdin=stdin,
            own_process_group=not is_docker,
            argv=[
                "git",
                "-c",
                "safe.directory=*",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "core.fsmonitor=",
                "-c",
                "core.pager=cat",
                "-c",
                "core.editor=true",
                "-c",
                "core.askPass=",
                *args,
            ],
        )
        execution = unwrap_sandbox(sandbox)
        environment: dict[str, str] = {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": _ALLOWED_PROTOCOLS,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_PAGER": "cat",
            "GIT_SSH_COMMAND": "false",
            "GIT_CEILING_DIRECTORIES": _go_path_dir(guest_dir.replace("\\", "/")),
        }
        for key in WORKSPACE_GIT_SECRET_ENVIRONMENT:
            environment[key] = ""
        deferred_stops: list[Any] = []
        try:
            ssh_keys: dict[str, str] = {}
            if args and args[0] in (
                "clone",
                "fetch",
                "pull",
                "push",
                "ls-remote",
            ):
                remote = gitwork.workspace_remote(exec_ctx, args)
                host, ok = gitwork.https_remote_host(remote)
                http_creds = getattr(credentials, "git_http_credentials", None) or {}
                credential = http_creds.get(host) if isinstance(http_creds, dict) else None
                if (
                    ok
                    and credential is not None
                    and str(_cred_attr(credential, "token", "") or "") != ""
                ):
                    scoped = RunCredentials(git_http_credentials={host: credential})
                    git_env, stop, err = await run_git_environment(
                        exec_ctx, execution, workspace, scoped
                    )
                    if err is not None:
                        return "", err
                    deferred_stops.append(stop)
                    if git_env:
                        environment.update(git_env)
                if gitwork.IsSSHReference(remote) or gitwork.UsesSSH(exec_ctx):
                    ssh_map = getattr(credentials, "git_ssh_keys", None) or {}
                    key = str(ssh_map.get(remote, "") or "")
                    if key == "":
                        return "", RuntimeError(
                            f"{remote}: {_err_ssh_key_required()}"
                        )
                    ssh_keys = {remote: key}
            command = with_command_environment(command, environment)
            if ssh_keys:
                from .git_ssh import bind_git_ssh

                stop, ssh_err = await bind_git_ssh(
                    exec_ctx, execution, workspace, command, ssh_keys
                )
                if ssh_err is not None:
                    return "", ssh_err
                deferred_stops.append(stop)
                environment_final = dict(getattr(command, "environment", None) or {})
                environment_final["GIT_ALLOW_PROTOCOL"] = "ssh"
                command.environment = environment_final
            return await _run_git_command(
                exec_ctx,
                execution,
                command,
                credentials,
                watch,
                stdout_only,
            )
        finally:
            for stop in reversed(deferred_stops):
                _close_quietly(stop)

    return gitwork.with_workspace_executor(ctx, executor)


WithSandboxGit = with_sandbox_git


async def _run_git_command(
    ctx: Any,
    execution: Any,
    command: CommandSpec,
    credentials: Any,
    watch: Any,
    stdout_only: bool,
) -> tuple[str, BaseException | None]:
    if watch is not None:
        original_redact = getattr(watch, "redact", None)
        if original_redact is None:
            original_redact = getattr(watch, "Redact", None)

        def redact_line(line: str) -> str:
            line = redact_run_git_secrets(line, credentials)
            if original_redact is not None:
                return original_redact(line)
            return line

        if dataclasses.is_dataclass(watch):
            watch_opts = dataclasses.replace(watch, redact=redact_line)
        else:
            watch_opts = copy.copy(watch)
            try:
                watch_opts.redact = redact_line
            except Exception:
                pass

        async def work(control: Any, writer: LineWriter) -> None:
            del control
            command.observe_output = lambda _stream, data, _w=writer: _w.write(data)
            _out, err = await _exec_command(ctx, execution, command)
            if err is not None:
                raise err

        try:
            result = await procwatch.run_with_output(work, watch_opts)
        except BaseException as exc:
            return "", exc
        return str(result or ""), None

    stdout_buffer = bytearray()
    if stdout_only:
        def observe(stream: str, data: bytes) -> None:
            if stream == "process.stdout":
                stdout_buffer.extend(data)

        command.observe_output = observe
    out, err = await _exec_command(ctx, execution, command)
    out = redact_run_git_secrets(out, credentials)
    if err is not None and out.strip() != "":
        err = RuntimeError(f"{err}: {out.strip()}")
    if stdout_only:
        return (
            redact_run_git_secrets(
                stdout_buffer.decode("utf-8", errors="replace"), credentials
            ),
            err,
        )
    return out, err


async def _exec_command(
    ctx: Any, execution: Any, command: CommandSpec
) -> tuple[str, BaseException | None]:
    exec_method = getattr(execution, "exec", None)
    if not callable(exec_method):
        exec_method = getattr(execution, "Exec", None)
    if not callable(exec_method):
        return "", RuntimeError("sandbox does not support exec")
    try:
        result = exec_method(ctx, command, None)
        if inspect.isawaitable(result):
            result = await result
    except BaseException as exc:
        return "", exc
    if isinstance(result, tuple):
        out = result[0] if len(result) > 0 else ""
        err = result[1] if len(result) > 1 else None
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return str(out or ""), err
    return str(result or ""), None


async def sandbox_checkouts(ctx: Any, sandbox: Any) -> list[Any]:
    """List checkouts in the sandbox using the managed Git environment."""
    git_ctx = with_sandbox_git(ctx, sandbox, RunCredentials())
    workspace = _sandbox_workspace(sandbox)
    try:
        await maybe_await(gitwork.run(git_ctx, workspace, "--version"))
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        raise RuntimeError(f"check Git in the LOOP sandbox: {exc}") from None
    result = await maybe_await(
        gitwork.checkouts_including_nested(git_ctx, workspace)
    )
    ctx_err = _ctx_error(ctx)
    if ctx_err is not None:
        raise ctx_err
    return list(result or [])


SandboxCheckouts = sandbox_checkouts

__all__ = [
    "SandboxCheckouts",
    "WithSandboxGit",
    "sandbox_checkouts",
    "with_sandbox_git",
]