"""Local host sandbox driver and control-plane command execution."""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
from typing import Any

from .core import CallablePath, CommandSpec, Sandbox
from .managed_files import maybe_await
from .sandbox_process import (
    ERR_PROCESS_NOT_STARTED,
    append_environment,
    controlled_base_environment,
    upsert_env,
)


def _environment_items() -> list[str]:
    return [f"{key}={value}" for key, value in os.environ.items()]


class LocalSandbox(Sandbox):
    def __init__(
        self,
        id: str = "",
        workspace: str = "",
        environment: dict[str, str] | None = None,
        driver: str = "",
    ) -> None:
        self._id = id
        self._workspace = workspace
        self.environment = dict(environment or {})
        self.driver_name = driver

    def id(self) -> str:
        return self._id

    @property
    def workspace(self) -> CallablePath:
        return CallablePath(self._workspace)

    @property
    def workspace_path(self) -> str:
        return self._workspace

    def driver(self) -> str:
        if self.driver_name:
            return self.driver_name
        return "local"

    Driver = driver

    def isolation_env(self) -> dict[str, str]:
        return self.environment

    IsolationEnv = isolation_env

    async def close(self, ctx: Any = None) -> BaseException | None:
        del ctx
        try:
            from .browser import stop_host_browsers

            await maybe_await(stop_host_browsers(self._workspace))
        except Exception:
            pass
        return None

    Close = close

    async def exec(self, ctx: Any, command: CommandSpec, sink: Any = None) -> tuple[str, BaseException | None]:
        if command.network_isolated:
            return "", RuntimeError(
                f"{ERR_PROCESS_NOT_STARTED}: 网络隔离命令执行需要非特权 Docker 沙箱"
            )
        from .project_credentials import sandbox_command_environment

        try:
            command = sandbox_command_environment(ctx, command, self.environment)
        except Exception as exc:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {exc}")
        try:
            from .agent_cli_opencode import prepare_native_open_code_command

            command = await maybe_await(
                prepare_native_open_code_command(ctx, None, self._workspace, command, self.environment)
            )
        except Exception:
            pass
        cmd, err = self.command(ctx, command, controlled_base_environment(_environment_items()))
        if err is not None:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {err}")
        from .process import run_command

        return await run_command(cmd, sink, command, ctx)

    Exec = exec

    def command(
        self,
        ctx: Any,
        command: CommandSpec,
        base: list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, BaseException | None]:
        if not command.argv:
            return None, RuntimeError("empty command")
        try:
            workspace = os.path.abspath(self._workspace)
        except OSError as exc:
            return None, RuntimeError(f"sandbox workspace: {exc}")
        try:
            is_dir = os.path.isdir(workspace)
        except OSError as exc:
            return None, RuntimeError(f"sandbox workspace missing {workspace}: {exc}")
        if not is_dir:
            return None, RuntimeError(f"sandbox workspace missing {workspace}: not a directory")
        env_base = base if base is not None else controlled_base_environment(_environment_items())
        env = append_environment(
            env_base,
            self.environment,
            getattr(command, "environment", None) or {},
            getattr(command, "project_credential_env", None) or {},
        )
        env = upsert_env(env, "PWD", workspace)
        env = upsert_env(env, "GIT_CEILING_DIRECTORIES", os.path.dirname(workspace))
        cwd = workspace
        if command.working_dir:
            cwd = command.working_dir
            env = upsert_env(env, "PWD", command.working_dir)
        cmd = {
            "argv": [str(item) for item in command.argv],
            "env": env,
            "cwd": cwd,
            "stdin": command.stdin,
            "own_process_group": bool(command.own_process_group),
            "ctx": ctx,
        }
        return cmd, None


localSandbox = LocalSandbox


async def execute_local_command(
    ctx: Any,
    workspace: str,
    command: CommandSpec,
    credentials: Any,
    sink: Any = None,
) -> tuple[str, BaseException | None]:
    from . import sandbox_manager

    sandbox = LocalSandbox(id="control-plane", workspace=workspace)
    command, close_git, err = await sandbox_manager.prepare_run_git_binding(
        ctx, sandbox, command, credentials
    )
    if err is not None:
        return "", err
    try:
        if getattr(credentials, "git_http_credentials", None) is not None:
            credentials.git_http_hosts = sandbox_manager.run_git_hosts(credentials)
        cleanup = None
        command = copy.copy(command)
        if getattr(command, "private_home", False):
            try:
                root = tempfile.mkdtemp(prefix="agentflow-private-home-")
            except OSError as exc:
                return "", exc

            def cleanup_root() -> None:
                shutil.rmtree(root, ignore_errors=True)

            cleanup = cleanup_root
            command.private_home = False
            env = dict(getattr(command, "environment", None) or {})
            env["HOME"] = root
            env["TMPDIR"] = os.path.join(root, "tmp")
            command.environment = env
            try:
                os.makedirs(command.environment["TMPDIR"], mode=0o700)
            except OSError as exc:
                cleanup_root()
                return "", exc
        try:
            from .command_binding import bind_command

            try:
                bound = await maybe_await(bind_command(ctx, sandbox, workspace, command, credentials))
            except BaseException as bind_err:
                return "", bind_err
            stop_ssh, ssh_err = await sandbox_manager.bind_command_git_ssh(
                ctx, sandbox, workspace, bound, credentials
            )
            if ssh_err is not None:
                return "", ssh_err
            try:
                out, run_err = await sandbox.exec(
                    ctx, bound, sandbox_manager.run_git_event_sink(sink, credentials)
                )
                return sandbox_manager.redact_run_git_secrets(str(out or ""), credentials), run_err
            finally:
                try:
                    result = stop_ssh()
                    await maybe_await(result)
                except Exception:
                    pass
                await sandbox_manager.scrub_run_git_credentials(
                    ctx, sandbox, workspace, bound, credentials
                )
        finally:
            if cleanup is not None:
                cleanup()
    finally:
        try:
            result = close_git()
            await maybe_await(result)
        except Exception:
            pass


ExecuteLocalCommand = execute_local_command

# Resolve bind_command through the manager module lazily in execute_local_command.
_ = (CommandSpec,)


__all__ = [
    "ERR_PROCESS_NOT_STARTED",
    "ExecuteLocalCommand",
    "LocalSandbox",
    "execute_local_command",
    "localSandbox",
]