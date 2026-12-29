"""Command-scoped Git SSH agents and terminal SSH bindings."""

from __future__ import annotations

import os
import secrets
import shutil
import sys
import tempfile
from collections.abc import Callable
from typing import Any

from .command_binding import BIND_GIT, BIND_GIT_WORKSPACE, _ensure_control_directory
from .managed_files import maybe_await
from .sandbox_environment import merge_environment_maps

ALLOWED_PROTOCOLS = "https:http:ssh:git:file"

TERMINAL_GIT_SSH_UNAVAILABLE = (
    "sh -c 'echo \"当前工作区环境无法把个人 Git SSH 密钥只开放给这个终端，终端内不能直接用 SSH 访问仓库；"
    "请使用平台的提交/推送\" >&2; exit 1' --"
)

terminalGitSSHUnavailable = TERMINAL_GIT_SSH_UNAVAILABLE


def _noop() -> None:
    return None


def _driver(sandbox: Any) -> str:
    if sandbox is not None:
        value = getattr(sandbox, "driver", None)
        if callable(value):
            try:
                driver = str(value() or "").strip()
                if driver:
                    return driver
            except Exception:
                pass
        elif isinstance(value, str) and value.strip():
            return value.strip()
        driver_value = getattr(sandbox, "driver_value", None)
        if isinstance(driver_value, str) and driver_value.strip():
            return driver_value.strip()
    return "local"


def _rand_text() -> str:
    # 26 uppercase base-32-like characters from cryptographic randomness.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    raw = secrets.token_bytes(20)
    out: list[str] = []
    buffer = 0
    bits = 0
    for byte in raw:
        buffer = (buffer << 8) | byte
        bits += 8
        while bits >= 5 and len(out) < 26:
            bits -= 5
            out.append(alphabet[(buffer >> bits) & 31])
    return "".join(out)


def shell_single_quoted(value: str) -> str:
    text = value or ""
    text = (
        text.replace('"', "'")
        .replace("`", "'")
        .replace("$", "")
        .replace("\\", "")
        .replace("'", "")
    )
    return '"' + text + '"'


shellSingleQuoted = shell_single_quoted


def workspace_git_ssh_unavailable(env: dict[str, str], err: BaseException | str) -> None:
    env["GIT_SSH_VARIANT"] = "ssh"
    message = "个人 Git SSH 密钥不可用：" + str(err) + "；可改用 HTTPS 地址（使用个人 Git Token）"
    env["GIT_SSH_COMMAND"] = "sh -c 'echo " + shell_single_quoted(message) + " >&2; exit 1' --"


workspaceGitSSHUnavailable = workspace_git_ssh_unavailable


async def bind_sandbox_git_ssh(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: Any,
    keys: dict[str, str] | None,
    by_host: bool,
) -> tuple[Callable[[], None], BaseException | None]:
    if not keys:
        return _noop, None
    from hhcortex import gitwork

    from . import mcp_call

    try:
        root = _ensure_control_directory(os.path.normpath(workspace), "runtime")
    except BaseException as exc:
        return _noop, exc
    opts = gitwork.ssh.SSHSessionOptions(root=root)
    relay: Any = None
    if _driver(sandbox) == "docker":
        opts.client_root = mcp_call.mcp_call_guest_path("")
        if sys.platform == "darwin":
            # A macOS socket on the workspace bind mount cannot be used from a
            # Linux VM. The Docker exec owns an in-container socket.
            from .git_ssh_docker import DockerGitSSHRelay

            relay = DockerGitSSHRelay(dir="/tmp/lf-git-ssh-" + _rand_text(), optional=by_host)
            opts.agent_socket = relay.dir + "/agent"
    env = merge_environment_maps(
        getattr(command, "environment", None) or {},
        {"GIT_ALLOW_PROTOCOL": ALLOWED_PROTOCOLS},
    )
    start = gitwork.ssh.start_ssh_hosts if by_host else gitwork.ssh.start_ssh
    session: Any = None
    try:
        session = await maybe_await(start(ctx, env, keys, opts))
    except BaseException as exc:
        if not by_host:
            return _noop, exc
        # Keep the conversation usable with HTTPS and surface the cause when
        # the agent tries SSH.
        workspace_git_ssh_unavailable(env, exc)
        session = None
    command.environment = env
    serve = getattr(session, "serve_relay", None) if session is not None else None
    if relay is not None and serve is not None:
        relay.serve = serve
        command.git_ssh_relay = relay
    if session is None:
        return _noop, None
    close = getattr(session, "close", None)
    if callable(close):
        return close, None
    return _noop, None


async def bind_git_ssh(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: Any,
    keys: dict[str, str] | None,
) -> tuple[Callable[[], None], BaseException | None]:
    """Attach a command-scoped agent for the repositories it can access."""
    return await bind_sandbox_git_ssh(ctx, sandbox, workspace, command, keys, False)


BindGitSSH = bind_git_ssh


async def bind_command_git_ssh(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: Any,
    credentials: Any,
) -> tuple[Callable[[], None], BaseException | None]:
    bindings = list(getattr(command, "credential_bindings", None) or [])
    if BIND_GIT_WORKSPACE in bindings:
        return await bind_sandbox_git_ssh(
            ctx,
            sandbox,
            workspace,
            command,
            getattr(credentials, "git_ssh_host_keys", None) or {},
            True,
        )
    if BIND_GIT not in bindings:
        return _noop, None
    return await bind_git_ssh(
        ctx, sandbox, workspace, command, getattr(credentials, "git_ssh_keys", None) or {}
    )


bindCommandGitSSH = bind_command_git_ssh


async def bind_terminal_git_ssh(
    ctx: Any,
    sandbox: Any,
    command: Any,
    keys: dict[str, str] | None,
) -> tuple[Callable[[], None], BaseException | None]:
    """Give one interactive terminal its requester's SSH identity."""
    if not keys:
        return _noop, None
    if getattr(command, "environment", None) is None:
        command.environment = {}
    driver = _driver(sandbox)
    command.environment["GIT_ALLOW_PROTOCOL"] = ALLOWED_PROTOCOLS
    if driver not in ("bwrap", "local"):
        command.environment["GIT_SSH_VARIANT"] = "ssh"
        command.environment["GIT_SSH_COMMAND"] = TERMINAL_GIT_SSH_UNAVAILABLE
        return _noop, None
    from hhcortex import gitwork

    root = ""
    try:
        root = tempfile.mkdtemp(prefix="lf-term-ssh-", dir="/tmp")
        os.chmod(root, 0o700)
    except OSError as exc:
        if root:
            shutil.rmtree(root, ignore_errors=True)
        return _noop, exc
    try:
        session = await maybe_await(
            gitwork.ssh.start_ssh(
                ctx, command.environment, keys, gitwork.ssh.SSHSessionOptions(root=root)
            )
        )
    except BaseException as exc:
        shutil.rmtree(root, ignore_errors=True)
        return _noop, exc
    if driver == "bwrap":
        binds = getattr(command, "private_binds", None)
        if binds is None:
            binds = []
            command.private_binds = binds
        binds.append(root)

    def stop() -> None:
        close = getattr(session, "close", None)
        if callable(close):
            close()
        shutil.rmtree(root, ignore_errors=True)

    return stop, None


BindTerminalGitSSH = bind_terminal_git_ssh

__all__ = [
    "TERMINAL_GIT_SSH_UNAVAILABLE",
    "BindGitSSH",
    "BindTerminalGitSSH",
    "bind_command_git_ssh",
    "bind_git_ssh",
    "bind_sandbox_git_ssh",
    "bind_terminal_git_ssh",
    "shell_single_quoted",
    "terminalGitSSHUnavailable",
    "workspace_git_ssh_unavailable",
]