"""Interactive terminal command preparation for the sandbox drivers."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import posixpath
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .command_binding import (
    BIND_GIT,
    DOCKER_GIT_TOOLS_MOUNT,
    _ensure_control_directory,
    bind_command,
)
from .core import CommandSpec, RunCredentials, sandbox_driver
from .managed_files import maybe_await, reject_workspace_symlinks
from .run_git_credentials import prepare_run_git_binding, run_git_hosts
from .sandbox_dependency_cache import PACKAGE_CACHE_ENVIRONMENT
from .sandbox_process import append_environment
from .workspace_remove import remove_workspace_tree

try:  # Python 3.11+
    from importlib.resources import files as _resource_files
except Exception:
    _resource_files = None

TERMINAL_SHELL_LAUNCH = r"""if command -v bash >/dev/null 2>&1; then
  SHELL=$(command -v bash)
  PS1='\u@${AGENTFLOW_TERMINAL_HOST:-\h} \w \$ '
  export SHELL PS1
  exec "$SHELL" --noprofile --norc -i
fi
terminal_user=$(id -un 2>/dev/null || printf user)
terminal_host=${AGENTFLOW_TERMINAL_HOST:-$(hostname 2>/dev/null || printf workspace)}
terminal_symbol='$'
[ "$(id -u)" = 0 ] && terminal_symbol='#'
SHELL=/bin/sh
PS1="$terminal_user@$terminal_host "'$PWD'" $terminal_symbol "
export SHELL PS1
exec "$SHELL" -i
"""
terminalShellLaunch = TERMINAL_SHELL_LAUNCH

DOCKER_TERMINAL_STOP_SCRIPT = r"""pid=$(cat "$1" 2>/dev/null) || exit 0
case "$pid" in ''|*[!0-9]*) exit 0;; esac
[ "$pid" -gt 1 ] || exit 0
matches() {
  [ -r "/proc/$pid/environ" ] && tr '\000' '\n' < "/proc/$pid/environ" | grep -Fxq "AGENTFLOW_TERMINAL_ID=$2"
}
matches "$@" || exit 0
# The shell session's current foreground job may have its own process group.
stat=$(cat "/proc/$pid/stat" 2>/dev/null) || exit 0
set -- "${stat##*) }" "$2"
fields=$1
token=$2
set -- $fields
session=$4
foreground=$6
if [ "$session" = "$pid" ]; then
 case "$foreground" in ''|*[!0-9]*) ;; *)
  [ "$foreground" -gt 1 ] && kill -HUP "-$foreground" 2>/dev/null
 ;; esac
fi
kill -HUP "$pid" 2>/dev/null
sleep 0.1
# A foreground command can ignore HUP. Recheck its session before killing its
# group so a recycled PID cannot target an unrelated member's process.
case "$foreground" in ''|*[!0-9]*) ;; *)
 if [ "$foreground" -gt 1 ] && [ -r "/proc/$foreground/stat" ]; then
  childstat=$(cat "/proc/$foreground/stat" 2>/dev/null)
  set -- ${childstat##*) }
  [ "$4" = "$pid" ] && kill -KILL "-$foreground" 2>/dev/null
 fi
;; esac
if [ -r "/proc/$pid/environ" ] && tr '\000' '\n' < "/proc/$pid/environ" | grep -Fxq "AGENTFLOW_TERMINAL_ID=$token"; then
 kill -KILL "$pid" 2>/dev/null
fi
exit 0
"""
dockerTerminalStopScript = DOCKER_TERMINAL_STOP_SCRIPT

_TERMINAL_GIT_RELAYS: dict[str, Any] = {}
_terminal_git_relays_mu = threading.Lock()
terminalGitRelays = _TERMINAL_GIT_RELAYS

_DOCKER_LAUNCH_ENV_KEY = "AGENTFLOW_WORKSPACE_GIT_BINS"
_DOCKER_GIT_HTTP_BIN = "http-bin"
_DOCKER_GIT_DISTRIBUTION = "distribution"
_DOCKER_GIT_SYSTEM_GIT_ENV = "AGENTFLOW_GIT_HTTP_SYSTEM_GIT"


def _docker_mcp_call_launch() -> str:
    from .toolchain import TOOLCHAIN_PATH_SETUP

    return (
        "cd /workspace || exit\n"
        "if [ -x /workspace/.agentflow/runtime/bin/agentflow-helper ]; then\n"
        "  PATH=/workspace/.agentflow/runtime/bin:$PATH\n"
        "  export PATH\n"
        "fi\n"
        f'if [ -n "${{{_DOCKER_LAUNCH_ENV_KEY}:-}}" ]; then\n'
        f'  git_bins="${_DOCKER_LAUNCH_ENV_KEY}"\n'
        '  case "$git_bins" in\n'
        f'    {DOCKER_GIT_TOOLS_MOUNT}/{_DOCKER_GIT_HTTP_BIN}:*)\n'
        f'      if [ -x "{DOCKER_GIT_TOOLS_MOUNT}/{_DOCKER_GIT_DISTRIBUTION}/git" ]; then\n'
        "        # Git still uses the managed transport if a nested login shell resets PATH.\n"
        f'        export GIT_EXEC_PATH="{DOCKER_GIT_TOOLS_MOUNT}/{_DOCKER_GIT_DISTRIBUTION}/exec"\n'
        "      else\n"
        "        # An image without Git can install it and use the host-scoped helper directly.\n"
        f'        git_bins="${{git_bins#{DOCKER_GIT_TOOLS_MOUNT}/{_DOCKER_GIT_HTTP_BIN}:}}"\n'
        f"        export {_DOCKER_GIT_SYSTEM_GIT_ENV}=1\n"
        "      fi\n"
        "      ;;\n"
        "  esac\n"
        '  PATH="$git_bins:$PATH"\n'
        "  export PATH\n"
        "fi\n"
        'if [ -n "${AGENTFLOW_RUNTIME_CLI_PATH:-}" ] && [ -d "$AGENTFLOW_RUNTIME_CLI_PATH" ]; then\n'
        "  PATH=$PATH:$AGENTFLOW_RUNTIME_CLI_PATH\n"
        "  export PATH\n"
        "fi\n"
        + TOOLCHAIN_PATH_SETUP
    )


DOCKER_MCP_CALL_LAUNCH = _docker_mcp_call_launch()
dockerMCPCallLaunch = DOCKER_MCP_CALL_LAUNCH


@dataclass
class TerminalCommand:
    argv: list[str] = field(default_factory=list)
    environment: list[str] = field(default_factory=list)
    cwd: str = ""
    stdin: Any = None

    @property
    def args(self) -> list[str]:
        return self.argv

    @property
    def env(self) -> list[str]:
        return self.environment

    @property
    def Env(self) -> list[str]:
        return self.environment

    @property
    def Args(self) -> list[str]:
        return self.argv


def terminal_base_environment(home: str) -> list[str]:
    return [
        "PATH=" + os.environ.get("PATH", ""),
        "HOME=" + home,
        "TERM=xterm-256color",
        "LANG=C.UTF-8",
    ]


terminalBaseEnvironment = terminal_base_environment


def _sandbox_id(sandbox: Any) -> str:
    method = getattr(sandbox, "id", None)
    if callable(method):
        try:
            return str(method() or "")
        except Exception:
            return ""
    return str(getattr(sandbox, "sandbox_id", "") or "")


def _sandbox_workspace(sandbox: Any) -> str:
    value = getattr(sandbox, "workspace", None)
    if callable(value):
        return str(value() or "")
    return str(value or "")


def _driver(sandbox: Any) -> str:
    if sandbox is None:
        return ""
    return sandbox_driver(sandbox)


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
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            result = check()
        except BaseException as exc:
            return exc
        if isinstance(result, BaseException):
            return result
    is_cancelled = getattr(ctx, "is_cancelled", None)
    if callable(is_cancelled):
        try:
            if is_cancelled():
                return RuntimeError("context canceled")
        except Exception:
            return RuntimeError("context canceled")
    return None


def _is_managed_sandbox(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    if type(sandbox).__name__.lower() in ("managedsandbox", "managed_sandbox"):
        return True
    return (
        hasattr(sandbox, "sandbox")
        and hasattr(sandbox, "credentials")
        and callable(getattr(sandbox, "unwrap", None))
    )


def _managed_inner(sandbox: Any) -> Any:
    for attr in ("sandbox", "Sandbox"):
        if hasattr(sandbox, attr):
            value = getattr(sandbox, attr)
            if value is not None:
                return value
    unwrap = getattr(sandbox, "unwrap", None)
    if callable(unwrap):
        return unwrap()
    return None


def _is_docker_sandbox(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    if "dockersandbox" in type(sandbox).__name__.lower():
        return True
    return _driver(sandbox) == "docker"


def _is_local_sandbox(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    if type(sandbox).__name__.lower() in ("localsandbox", "local_sandbox"):
        return True
    return _driver(sandbox) == "local"


def _is_process_sandbox(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    if type(sandbox).__name__.lower() in ("processsandbox", "process_sandbox"):
        return True
    driver = _driver(sandbox)
    return driver in ("bwrap", "seatbelt") and hasattr(sandbox, "profile")


def _profile_environment(sandbox: Any) -> dict[str, str] | None:
    profile = getattr(sandbox, "profile", None)
    if profile is None:
        return None
    if isinstance(profile, dict):
        value = profile.get("environment", profile.get("Environment"))
        return dict(value) if isinstance(value, dict) else (None if value is None else {})
    for attr in ("environment", "Environment"):
        if hasattr(profile, attr):
            value = getattr(profile, attr)
            if value is None:
                return None
            if isinstance(value, dict):
                return dict(value)
    return None


def _docker_name(sandbox: Any) -> str:
    for attr in ("name", "container_name", "containerName"):
        value = getattr(sandbox, attr, None)
        if isinstance(value, str) and value != "":
            return value
    return _sandbox_id(sandbox)


def _dependency_cache_environment(sandbox: Any) -> dict[str, str] | None:
    for name in ("dependency_cache_environment", "dependencyCacheEnvironment"):
        method = getattr(sandbox, name, None)
        if callable(method):
            try:
                value = method()
            except Exception:
                return None
            if inspect.isawaitable(value):
                close = getattr(value, "close", None)
                if callable(close):
                    close()
                return None
            if isinstance(value, dict):
                return dict(value)
            return None
    if getattr(sandbox, "dependency_cache_ready", False):
        return dict(PACKAGE_CACHE_ENVIRONMENT)
    return None


def drop_shell_login_flag(argv: list[str]) -> list[str]:
    if not argv:
        return list(argv)
    base = os.path.basename(argv[0].replace("\\", "/"))
    if base not in ("sh", "bash", "dash", "zsh"):
        return list(argv)
    out = [argv[0]]
    for arg in argv[1:]:
        if arg in ("-lc", "-cl"):
            out.append("-c")
        elif arg in ("-l", "--login"):
            continue
        else:
            out.append(arg)
    return out


dropShellLoginFlag = drop_shell_login_flag


def docker_workspace_exec_argv(argv: list[str]) -> list[str]:
    from .conversation_sandbox import DOCKER_CLI_SHARED_PATH

    launch = (
        DOCKER_MCP_CALL_LAUNCH + "PATH=$PATH:" + DOCKER_CLI_SHARED_PATH + "\nexport PATH\n"
    )
    if not argv:
        return ["sh", "-lc", launch + "pwd"]
    return [
        "sh",
        "-lc",
        launch + 'exec "$0" "$@"',
        *drop_shell_login_flag(argv),
    ]


dockerWorkspaceExecArgv = docker_workspace_exec_argv

_DOCKER_HOST_ENV_KEYS = [
    "PATH",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    "XDG_RUNTIME_DIR",
    "KUBECONFIG",
]
_KUBE_ENV_PREFIX = "HHCORTEX_KUBE_"


def docker_terminal_command(sandbox: Any, command: CommandSpec) -> TerminalCommand:
    from .container_command import resolve_container_argv

    args = ["exec", "-it"]
    environment = command.environment if isinstance(command.environment, dict) else {}
    for value in append_environment(
        [],
        _dependency_cache_environment(sandbox),
        _profile_environment(sandbox),
        environment,
    ):
        args.extend(["-e", value])
    args.append(_docker_name(sandbox))
    args.extend(docker_workspace_exec_argv(list(command.argv or [])))
    host_env: list[str] = []
    for key in _DOCKER_HOST_ENV_KEYS:
        if key in os.environ:
            host_env.append(key + "=" + os.environ[key])
    for key in sorted(os.environ):
        if key.startswith(_KUBE_ENV_PREFIX):
            host_env.append(key + "=" + os.environ[key])
    return TerminalCommand(
        argv=resolve_container_argv(["docker", *args]),
        environment=host_env,
        cwd="",
        stdin=None,
    )


dockerTerminalCommand = docker_terminal_command


def _terminal_command_from_result(result: Any) -> TerminalCommand:
    if isinstance(result, TerminalCommand):
        return result
    if isinstance(result, dict):
        argv = list(result.get("argv") or result.get("args") or [])
        env = result.get("env")
        if env is None:
            env = result.get("environment")
        if isinstance(env, dict):
            env_list = [f"{key}={value}" for key, value in env.items()]
        else:
            env_list = [str(item) for item in (env or [])]
        return TerminalCommand(
            argv=[str(item) for item in argv],
            environment=env_list,
            cwd=str(result.get("cwd") or result.get("dir") or ""),
            stdin=result.get("stdin"),
        )
    argv = getattr(result, "argv", None)
    if argv is None:
        argv = getattr(result, "args", None)
    if argv is None:
        raise RuntimeError("terminal command unavailable")
    env = getattr(result, "environment", None)
    if env is None:
        env = getattr(result, "env", None)
    if isinstance(env, dict):
        env_list = [f"{key}={value}" for key, value in env.items()]
    else:
        env_list = [str(item) for item in (env or [])]
    return TerminalCommand(
        argv=[str(item) for item in argv],
        environment=env_list,
        cwd=str(getattr(result, "cwd", "") or getattr(result, "dir", "") or ""),
        stdin=getattr(result, "stdin", None),
    )


async def _call_maybe_error(func: Any, *args: Any) -> Any:
    result = func(*args)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, BaseException):
        raise result
    return result


async def sandbox_terminal_command_bound(
    ctx: Any,
    sandbox: Any,
    command: CommandSpec,
    base: list[str],
    https: dict[str, Any] | None = None,
    bind: Any = None,
) -> TerminalCommand:
    credentials = RunCredentials()
    credentials.git_http_credentials = dict(https) if https else None
    managed = _is_managed_sandbox(sandbox)
    if managed:
        managed_creds = getattr(sandbox, "credentials", None)
        if managed_creds is not None:
            credentials.git_user_name = str(
                getattr(
                    managed_creds,
                    "git_user_name",
                    getattr(managed_creds, "GitUserName", ""),
                )
                or ""
            )
            credentials.git_user_email = str(
                getattr(
                    managed_creds,
                    "git_user_email",
                    getattr(managed_creds, "GitUserEmail", ""),
                )
                or ""
            )
        sandbox = _managed_inner(sandbox)
    if managed or bool(https):
        command.credential_bindings = [BIND_GIT]
        prepared, close_git, err = await prepare_run_git_binding(
            None, sandbox, command, credentials
        )
        if err is not None:
            raise err
        try:
            credentials.git_http_hosts = run_git_hosts(credentials)
            bound = await maybe_await(
                bind_command(ctx, sandbox, _sandbox_workspace(sandbox), prepared, credentials)
            )
        except BaseException:
            try:
                close_git()
            except Exception:
                pass
            raise
        command = bound
        terminal_id = str(
            (getattr(command, "environment", None) or {}).get("AGENTFLOW_TERMINAL_ID", "")
        )
        with _terminal_git_relays_mu:
            _TERMINAL_GIT_RELAYS[terminal_id] = close_git
    if bind is not None:
        result = bind(command)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
    if _is_local_sandbox(sandbox):
        return await _command_from_sandbox(sandbox, ctx, command, base)
    if _is_process_sandbox(sandbox):
        return await _command_from_sandbox(sandbox, ctx, command, base)
    if _is_docker_sandbox(sandbox):
        ensure_started = getattr(sandbox, "ensure_started", None)
        if callable(ensure_started):
            await _call_maybe_error(ensure_started, ctx)
        prepare_tools = getattr(sandbox, "prepare_command_git_tools", None)
        if not callable(prepare_tools):
            prepare_tools = getattr(sandbox, "prepareCommandGitTools", None)
        if callable(prepare_tools):
            await _call_maybe_error(
                prepare_tools, ctx, getattr(command, "environment", None) or {}
            )
        return docker_terminal_command(sandbox, command)
    raise RuntimeError("工作区沙箱不支持交互终端；不能降级为宿主机终端")


sandboxTerminalCommandBound = sandbox_terminal_command_bound


async def _command_from_sandbox(
    sandbox: Any, ctx: Any, command: CommandSpec, base: list[str]
) -> TerminalCommand:
    method = getattr(sandbox, "command", None)
    if not callable(method):
        method = getattr(sandbox, "Command", None)
    if not callable(method):
        raise RuntimeError("工作区沙箱不支持交互终端；不能降级为宿主机终端")
    result = method(ctx, command, base)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, tuple):
        cmd_value = result[0] if len(result) > 0 else None
        err = result[1] if len(result) > 1 else None
        if err is not None:
            if isinstance(err, BaseException):
                raise err
            raise RuntimeError(str(err))
        if cmd_value is None:
            raise RuntimeError("empty command")
        result = cmd_value
    elif result is None:
        raise RuntimeError("empty command")
    return _terminal_command_from_result(result)


async def sandbox_terminal_command_with_binding(
    ctx: Any,
    sandbox: Any,
    https: dict[str, Any] | None = None,
    bind: Any = None,
) -> tuple[TerminalCommand, str]:
    if sandbox is None:
        raise RuntimeError("工作区执行环境不可用")
    ctx_err = _ctx_error(ctx)
    if ctx_err is not None:
        raise ctx_err
    workspace = _sandbox_workspace(sandbox)
    try:
        info = os.stat(workspace)
    except OSError:
        raise RuntimeError("工作区不可用") from None
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("工作区不可用")
    try:
        random = secrets.token_bytes(16)
    except Exception as exc:
        raise RuntimeError(str(exc)) from None
    home = _ensure_control_directory(
        workspace, "private-home", "terminal-" + random.hex()
    )
    command = CommandSpec(
        argv=["/bin/sh", "-c", TERMINAL_SHELL_LAUNCH],
        environment={
            "HOME": home,
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
            "AGENTFLOW_TERMINAL_ID": os.path.basename(home),
            "AGENTFLOW_TERMINAL_HOST": _sandbox_id(sandbox),
        },
    )
    if _driver(sandbox) == "docker" or _is_docker_sandbox(sandbox):
        try:
            rel = os.path.relpath(home, workspace)
        except ValueError as exc:
            try:
                remove_terminal_home(home)
            except Exception:
                pass
            raise RuntimeError(str(exc)) from None
        rel_slash = rel.replace(os.sep, "/") if os.sep != "/" else rel
        command.environment["HOME"] = posixpath.normpath(
            posixpath.join("/workspace", rel_slash)
        )
        command.argv[2] = (
            'umask 077\nprintf \'%s\\n\' "$$" > "$HOME/.terminal-pid" || exit\n'
            + TERMINAL_SHELL_LAUNCH
        )
    try:
        cmd = await sandbox_terminal_command_bound(
            ctx,
            sandbox,
            command,
            terminal_base_environment(home),
            https,
            bind,
        )
    except BaseException:
        try:
            remove_terminal_home(home)
        except Exception:
            pass
        raise
    ctx_err = _ctx_error(ctx)
    if ctx_err is not None:
        try:
            remove_terminal_home(home)
        except Exception:
            pass
        raise ctx_err
    return cmd, home


sandboxTerminalCommandWithBinding = sandbox_terminal_command_with_binding


async def sandbox_terminal_command(ctx: Any, sandbox: Any) -> tuple[TerminalCommand, str]:
    return await sandbox_terminal_command_with_binding(ctx, sandbox, None, None)


sandboxTerminalCommand = sandbox_terminal_command


def _go_json_marshal(value: Any, *, sort_keys: bool = False) -> bytes:
    if value is None:
        return b"null"
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=sort_keys,
        separators=(",", ":"),
    )
    text = (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return text.encode("utf-8")


def _sha256_hex(data: bytes | bytearray) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


async def _docker_inspect_identity(ctx: Any, name: str) -> bytes:
    from .container_command import resolve_container_argv

    argv = resolve_container_argv(
        [
            "docker",
            "inspect",
            "--format",
            "{{.State.Running}}|{{.Id}}|{{.State.StartedAt}}",
            name,
        ]
    )

    def run() -> tuple[bytes, BaseException | None]:
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                check=False,
            )
        except BaseException as exc:
            return b"", exc
        if result.returncode != 0:
            return result.stdout or b"", RuntimeError(f"exit status {result.returncode}")
        return result.stdout or b"", None

    import asyncio

    if asyncio.iscoroutinefunction(run):  # pragma: no cover - defensive
        out, err = await run()
    else:
        out, err = await asyncio.to_thread(run)
    ctx_err = _ctx_error(ctx)
    if ctx_err is not None:
        raise ctx_err
    if err is not None:
        raise RuntimeError(f"inspect workspace environment: {err}") from None
    return out


async def read_sandbox_environment_identity(ctx: Any, sandbox: Any) -> str:
    if sandbox is None:
        raise RuntimeError("unsupported workspace environment identity")
    if _is_managed_sandbox(sandbox):
        return await read_sandbox_environment_identity(ctx, _managed_inner(sandbox))
    if _is_docker_sandbox(sandbox):
        output = await _docker_inspect_identity(ctx, _docker_name(sandbox))
        if not output.decode("utf-8", errors="replace").strip().startswith("true|"):
            raise RuntimeError("workspace execution environment is not running")
        env = _profile_environment(sandbox)
        overlay = _go_json_marshal(
            {key: env[key] for key in sorted(env)} if env is not None else None,
            sort_keys=True,
        )
        data = bytes(output) + overlay
        return "docker:" + _sha256_hex(data)
    if _is_local_sandbox(sandbox):
        return await filesystem_environment_identity(
            _sandbox_workspace(sandbox),
            _driver(sandbox) or "local",
            getattr(sandbox, "environment", None),
        )
    if _is_process_sandbox(sandbox):
        return await filesystem_environment_identity(
            _sandbox_workspace(sandbox),
            _driver(sandbox),
            _profile_environment(sandbox),
        )
    raise RuntimeError("unsupported workspace environment identity")


ReadSandboxEnvironmentIdentity = read_sandbox_environment_identity


async def filesystem_environment_identity(
    workspace: str, driver: str, environment: dict[str, str] | None
) -> str:
    try:
        info = os.stat(workspace)
    except OSError as exc:
        raise RuntimeError(str(exc)) from None
    if os.name != "posix" or not hasattr(info, "st_dev") or not hasattr(info, "st_ino"):
        raise RuntimeError("workspace filesystem identity unavailable")
    env_value: Any
    if environment is None:
        env_value = None
    else:
        env_value = {key: str(environment[key]) for key in sorted(environment)}
    payload = {
        "Driver": driver,
        "Workspace": os.path.normpath(workspace),
        "Device": int(info.st_dev),
        "Inode": int(info.st_ino),
        "Environment": env_value,
        "ProcessEpoch": terminal_process_environment_epoch(),
    }
    data = _go_json_marshal(payload, sort_keys=False)
    return driver + ":" + _sha256_hex(data)


filesystemEnvironmentIdentity = filesystem_environment_identity


async def sandbox_environment_identity(ctx: Any, sandbox: Any) -> str:
    if sandbox is None:
        raise RuntimeError("unsupported workspace environment identity")
    if _is_managed_sandbox(sandbox):
        return await sandbox_environment_identity(ctx, _managed_inner(sandbox))
    if _is_docker_sandbox(sandbox):
        ensure_started = getattr(sandbox, "ensure_started", None)
        if callable(ensure_started):
            await _call_maybe_error(ensure_started, ctx)
        try:
            return await read_sandbox_environment_identity(ctx, sandbox)
        except BaseException:
            if _ctx_error(ctx) is not None:
                raise
            invalidate = getattr(sandbox, "invalidate", None)
            if not callable(invalidate):
                invalidate = getattr(sandbox, "Invalidate", None)
            if callable(invalidate):
                await _call_maybe_error(invalidate)
            if callable(ensure_started):
                await _call_maybe_error(ensure_started, ctx)
            return await read_sandbox_environment_identity(ctx, sandbox)
    return await read_sandbox_environment_identity(ctx, sandbox)


SandboxEnvironmentIdentity = sandbox_environment_identity


def _close_relay_for_home(home: str) -> None:
    key = os.path.basename(home)
    with _terminal_git_relays_mu:
        close_git = _TERMINAL_GIT_RELAYS.pop(key, None)
    if close_git is not None:
        close_git()


def remove_terminal_home(home: str) -> None:
    if home:
        _close_relay_for_home(home)
    else:
        _close_relay_for_home("")
    if not home:
        return
    parent = os.path.dirname(home)
    base = os.path.basename(home)
    if (
        base.startswith("terminal-")
        and os.path.basename(parent) == "private-home"
        and os.path.basename(os.path.dirname(parent)) == ".agentflow"
    ):
        workspace = os.path.dirname(os.path.dirname(parent))
        # Root-scoped deletion: reject symlinked control directories.
        reject_workspace_symlinks(
            workspace, os.path.join(".agentflow", "private-home")
        )
        target = os.path.join(workspace, ".agentflow", "private-home", base)
        remove_workspace_tree(target)
        return
    # The legacy local terminal creates homes only with this prefix in TempDir.
    temp_root = os.path.abspath(tempfile.gettempdir())
    absolute = os.path.abspath(home)
    if os.path.dirname(absolute) != temp_root or not os.path.basename(
        absolute
    ).startswith("agentflow-terminal-home-"):
        from .managed_files import go_quote

        raise RuntimeError(f"invalid terminal home {go_quote(home)}")
    remove_workspace_tree(os.path.join(temp_root, os.path.basename(absolute)))
    return


removeTerminalHome = remove_terminal_home

_epoch_mu = threading.Lock()
_terminal_process_environment_epoch_value: str | None = None


def terminal_process_environment_epoch() -> str:
    global _terminal_process_environment_epoch_value
    with _epoch_mu:
        if _terminal_process_environment_epoch_value is None:
            try:
                random = secrets.token_bytes(16)
                _terminal_process_environment_epoch_value = random.hex()
            except Exception:
                _terminal_process_environment_epoch_value = (
                    f"{os.getpid()}-{time.time_ns()}"
                )
        return _terminal_process_environment_epoch_value


terminalProcessEnvironmentEpoch = terminal_process_environment_epoch


def sandbox_terminal_cleanup(sandbox: Any, home: str) -> None:
    if sandbox is None:
        return
    if _is_managed_sandbox(sandbox):
        sandbox_terminal_cleanup(_managed_inner(sandbox), home)
        return
    if not _is_docker_sandbox(sandbox):
        return
    workspace = _sandbox_workspace(sandbox)
    try:
        rel = os.path.relpath(home, workspace)
    except ValueError:
        return
    rel_slash = rel.replace(os.sep, "/") if os.sep != "/" else rel
    path = posixpath.normpath(posixpath.join("/workspace", rel_slash, ".terminal-pid"))
    name = _docker_name(sandbox)
    try:
        from .container_command import resolve_container_argv

        subprocess.run(
            resolve_container_argv(
                [
                    "docker",
                    "exec",
                    name,
                    "sh",
                    "-c",
                    DOCKER_TERMINAL_STOP_SCRIPT,
                    "terminal-stop",
                    path,
                    os.path.basename(home),
                ]
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
    except Exception:
        pass


sandboxTerminalCleanup = sandbox_terminal_cleanup

__all__ = [
    "DOCKER_MCP_CALL_LAUNCH",
    "DOCKER_TERMINAL_STOP_SCRIPT",
    "TERMINAL_SHELL_LAUNCH",
    "ReadSandboxEnvironmentIdentity",
    "SandboxEnvironmentIdentity",
    "TerminalCommand",
    "dockerMCPCallLaunch",
    "dockerTerminalCommand",
    "dockerTerminalStopScript",
    "dockerWorkspaceExecArgv",
    "docker_terminal_command",
    "docker_workspace_exec_argv",
    "dropShellLoginFlag",
    "drop_shell_login_flag",
    "filesystemEnvironmentIdentity",
    "filesystem_environment_identity",
    "read_sandbox_environment_identity",
    "removeTerminalHome",
    "remove_terminal_home",
    "sandboxTerminalCleanup",
    "sandboxTerminalCommand",
    "sandboxTerminalCommandBound",
    "sandboxTerminalCommandWithBinding",
    "sandbox_environment_identity",
    "sandbox_terminal_cleanup",
    "sandbox_terminal_command",
    "sandbox_terminal_command_bound",
    "sandbox_terminal_command_with_binding",
    "terminalBaseEnvironment",
    "terminalGitRelays",
    "terminalProcessEnvironmentEpoch",
    "terminalShellLaunch",
    "terminal_base_environment",
    "terminal_process_environment_epoch",
]
_ = (_resource_files, sys)