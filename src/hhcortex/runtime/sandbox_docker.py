"""Docker sandbox driver and Docker CLI helpers."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import types
from dataclasses import dataclass, field
from typing import Any, Self

from hhcortex import procwatch
from hhcortex.domain.assets import validate_relative_file_path
from hhcortex.domain.models import (
    DockerfileDefinition,
    WorkspaceImageBuildProgress,
)

from .core import (
    DOCKER_GIT_TOOLS_MOUNT,
    GIT_HOSTS_ENV,
    WORKSPACE_GIT_BINS_ENV,
    WORKSPACE_GIT_HTTP_BIN,
    WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV,
    CallablePath,
    CommandSpec,
    Sandbox,
    SandboxRequirements,
    merge_environment_maps,
)
from .docker_build_progress import docker_build_progress_observer, docker_build_step
from .identifier import safe_id
from .managed_files import from_slash, go_quote, write_managed_file
from .materialize import reset_control_directory
from .process import run_command
from .sandbox_dependency_cache import (
    DEPENDENCY_CACHE_MOUNT,
    PACKAGE_CACHE_ENVIRONMENT,
    docker_sandbox_dependency_cache_directory,
    docker_sandbox_matches_dependency_cache_mount,
    docker_sandbox_probe_dependency_cache,
    touch_dependency_cache_root,
)
from .sandbox_docker_limits import (
    DOCKER_SANDBOX_LIMITS_LABEL,
    DockerHostLimits,
    DockerSandboxLimits,
    read_docker_sandbox_limits,
)
from .sandbox_docker_orphans import docker_object_gone, unwrap_sandbox
from .sandbox_docker_user import (
    DOCKER_MAPPED_PASSWD,
    docker_mapped_user_exists,
    mac_docker_mapped_user,
    prepare_docker_mapped_passwd,
)
from .sandbox_environment import catalog_dir_name
from .sandbox_image_cache import DockerImageCache, new_docker_image_cache
from .sandbox_process import (
    ERR_PROCESS_NOT_STARTED,
    append_environment,
    docker_agent_state_mount_requirements,
)

DOCKER_SANDBOX_PREFIX = "agentflow-"
DOCKER_TEMP_IMAGE_PREFIX = "agentflow-tmp-"
LEGACY_DOCKER_SCRIPT_SUFFIX = "-scripts"
DOCKER_TEARDOWN_TIMEOUT = 60.0
DOCKER_INTERRUPT_TAIL_LINES = 5
DOCKER_BUILD_STALL_ENV = "AGENTFLOW_DOCKER_BUILD_STALL_TIMEOUT"
DOCKER_BUILD_TIMEOUT_ENV = "AGENTFLOW_DOCKER_BUILD_TIMEOUT"
DOCKER_SANDBOX_MOUNT_FORMAT = (
    "{{.Name}}" + "\t" + '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}'
)

dockerSandboxPrefix = DOCKER_SANDBOX_PREFIX
dockerTempImagePrefix = DOCKER_TEMP_IMAGE_PREFIX
legacyDockerScriptSuffix = LEGACY_DOCKER_SCRIPT_SUFFIX
dockerTeardownTimeout = DOCKER_TEARDOWN_TIMEOUT
dockerInterruptTailLines = DOCKER_INTERRUPT_TAIL_LINES
dockerSandboxMountFormat = DOCKER_SANDBOX_MOUNT_FORMAT
dockerBuildStallEnv = DOCKER_BUILD_STALL_ENV
dockerBuildTimeoutEnv = DOCKER_BUILD_TIMEOUT_ENV

DOCKER_START_REUSE = 0
DOCKER_START_RECREATE = 1
DOCKER_START_REFRESH_GIT_TOOLS = 2

dockerStartReuse = DOCKER_START_REUSE
dockerStartRecreate = DOCKER_START_RECREATE
dockerStartRefreshGitTools = DOCKER_START_REFRESH_GIT_TOOLS

DOCKER_CLI_SHARED_PATH = "/opt/hhcortex/conversation-cli/bin:/opt/hhcortex/conversation-cli/.local/bin"
DOCKER_CLI_SHARED_PATH_SETUP = "PATH=" + DOCKER_CLI_SHARED_PATH + ":$PATH\nexport PATH\n"
DOCKER_GIT_DISTRIBUTION = "distribution"
DOCKER_ISOLATED_IMAGE_ENV = "AGENTFLOW_ISOLATED_IMAGE"
DOCKER_SKIP_CODEBUDDY_INSTALL_ENV = "AGENTFLOW_SKIP_CODEBUDDY_INSTALL"
DOCKER_NETWORK_ENV = "AGENTFLOW_DOCKER_NETWORK"
DOCKER_GIT_HELPER_PATH = "/workspace/.agentflow/runtime/bin/agentflow-helper"

dockerCLISharedPath = DOCKER_CLI_SHARED_PATH
dockerCLISharedPathSetup = DOCKER_CLI_SHARED_PATH_SETUP
dockerGitDistribution = DOCKER_GIT_DISTRIBUTION
dockerIsolatedImageEnv = DOCKER_ISOLATED_IMAGE_ENV
dockerSkipCodeBuddyInstallEnv = DOCKER_SKIP_CODEBUDDY_INSTALL_ENV
dockerNetworkEnv = DOCKER_NETWORK_ENV


def _docker_mcp_call_launch() -> str:
    from .toolchain import TOOLCHAIN_PATH_SETUP

    return (
        "cd /workspace || exit\n"
        "if [ -x " + DOCKER_GIT_HELPER_PATH + " ]; then\n"
        "  PATH=/workspace/.agentflow/runtime/bin:$PATH\n"
        "  export PATH\n"
        "fi\n"
        f'if [ -n "${{{WORKSPACE_GIT_BINS_ENV}:-}}" ]; then\n'
        f'  git_bins="${WORKSPACE_GIT_BINS_ENV}"\n'
        '  case "$git_bins" in\n'
        f"    {DOCKER_GIT_TOOLS_MOUNT}/{WORKSPACE_GIT_HTTP_BIN}:*)\n"
        f'      if [ -x "{DOCKER_GIT_TOOLS_MOUNT}/{DOCKER_GIT_DISTRIBUTION}/git" ]; then\n'
        "        # Git still uses the managed transport if a nested login shell resets PATH.\n"
        f'        export GIT_EXEC_PATH="{DOCKER_GIT_TOOLS_MOUNT}/{DOCKER_GIT_DISTRIBUTION}/exec"\n'
        "      else\n"
        "        # An image without Git can install it and use the host-scoped helper directly.\n"
        f'        git_bins="${{git_bins#{DOCKER_GIT_TOOLS_MOUNT}/{WORKSPACE_GIT_HTTP_BIN}:}}"\n'
        f"        export {WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV}=1\n"
        "      fi\n"
        "      ;;\n"
        "  esac\n"
        '  PATH="$git_bins:$PATH"\n'
        "  export PATH\n"
        "fi\n"
        'if [ -n "${AGENTFLOW_RUNTIME_CLI_PATH:-}" ] && [ -d "$AGENTFLOW_RUNTIME_CLI_PATH" ]; then\n'
        "  PATH=$PATH:$AGENTFLOW_RUNTIME_CLI_PATH\n"
        "  export PATH\n"
        "fi\n" + TOOLCHAIN_PATH_SETUP
    )


DOCKER_MCP_CALL_LAUNCH = _docker_mcp_call_launch()
dockerMCPCallLaunch = DOCKER_MCP_CALL_LAUNCH

PRIVILEGED_DOCKER_CGROUP_SETUP_SCRIPT = """set -eu
[ -f /sys/fs/cgroup/cgroup.controllers ] && [ -w /sys/fs/cgroup/cgroup.subtree_control ] || exit 0
IFS= read -r cg < /proc/1/cgroup 2>/dev/null || exit 0
case "$cg" in
  0::/|0::/init) ;;
  *) exit 0 ;;
esac
mkdir -p /sys/fs/cgroup/init
printf '%s\\n' "$$" > /sys/fs/cgroup/init/cgroup.procs 2>/dev/null || true
procs=$(cat /sys/fs/cgroup/cgroup.procs 2>/dev/null || true)
for p in $procs; do
  printf '%s\\n' "$p" > /sys/fs/cgroup/init/cgroup.procs 2>/dev/null || true
done
for p in $(cat /sys/fs/cgroup/cgroup.procs 2>/dev/null || true); do
  printf '%s\\n' "$p" > /sys/fs/cgroup/init/cgroup.procs 2>/dev/null || true
done
ctrls=$(cat /sys/fs/cgroup/cgroup.controllers 2>/dev/null || true)
[ -n "$ctrls" ] || exit 0
out=""
for c in $ctrls; do
  out="${out:+$out }+$c"
done
if ! printf '%s\\n' "$out" > /sys/fs/cgroup/cgroup.subtree_control 2>/dev/null; then
  for c in $ctrls; do
    printf '+%s\\n' "$c" > /sys/fs/cgroup/cgroup.subtree_control 2>/dev/null || true
  done
  enabled=$(cat /sys/fs/cgroup/cgroup.subtree_control 2>/dev/null || true)
  [ -n "$enabled" ] || exit 1
fi"""

privilegedDockerCgroupSetupScript = PRIVILEGED_DOCKER_CGROUP_SETUP_SCRIPT

_DOCKER_IMAGE_LOCK_MU = threading.Lock()
_DOCKER_IMAGE_LOCKS: dict[str, threading.Event] = {}


def _geteuid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if callable(getter) else 0


def _getegid() -> int:
    getter = getattr(os, "getegid", None)
    return int(getter()) if callable(getter) else 0


def _utf8(data: bytes | bytearray | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return bytes(data).decode("utf-8", errors="replace")


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            return check() is not None
        except Exception:
            return True
    return False


def _ctx_reason(ctx: Any) -> BaseException:
    if ctx is not None:
        check = getattr(ctx, "check", None)
        if callable(check):
            try:
                result = check()
                if isinstance(result, BaseException):
                    return result
            except Exception:
                pass
    for name in ("reason", "cause", "error"):
        value = getattr(ctx, name, None)
        if isinstance(value, BaseException):
            return value
    return RuntimeError("context canceled")


class _ExitStatusError(RuntimeError):
    """Process failure carrying the exit code."""

    def __init__(self, code: int) -> None:
        self.exit_code = int(code)
        self.returncode = self.exit_code
        super().__init__(f"exit status {self.exit_code}")


_EXIT_STATUS_RE = re.compile(r"exit status ([0-9]+)")


def _exit_status(err: BaseException | None) -> int | None:
    if err is None:
        return None
    code = getattr(err, "exit_code", None)
    if isinstance(code, int):
        return code
    match = _EXIT_STATUS_RE.search(str(err))
    if match is not None:
        return int(match.group(1))
    return None


class _DeadlineContext:
    """Context wrapper whose deadline turns checks into context deadline exceeded."""

    def __init__(self, base: Any, timeout: float) -> None:
        self.base = base
        self.deadline = time.monotonic() + max(float(timeout), 0.0)

    def check(self) -> BaseException | None:
        if _ctx_cancelled(self.base):
            return _ctx_reason(self.base)
        if time.monotonic() >= self.deadline:
            return RuntimeError("context deadline exceeded")
        return None


def _resolve_docker_executable(argv: list[str]) -> list[str]:
    resolved = list(argv)
    if resolved and resolved[0] == "docker":
        resolved[0] = shutil.which("docker") or "docker"
    return resolved


async def _run_output(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    """Run a process and capture stdout only."""
    if _ctx_cancelled(ctx):
        return b"", _ctx_reason(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_docker_executable(args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return b"", exc
    communicate = asyncio.create_task(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({communicate}, timeout=0.05)
            if communicate in done:
                out, _stderr = communicate.result()
                break
            if _ctx_cancelled(ctx):
                with contextlib.suppress(OSError):
                    proc.kill()
                await proc.wait()
                return b"", _ctx_reason(ctx)
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if proc.returncode != 0:
        return out or b"", _ExitStatusError(proc.returncode)
    return out or b"", None


async def _run_combined(
    ctx: Any,
    args: list[str],
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[bytes, BaseException | None]:
    """Run a process and capture stdout and stderr together."""
    if timeout is None and _ctx_cancelled(ctx):
        return b"", _ctx_reason(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_docker_executable(args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except OSError as exc:
        return b"", exc
    communicate = asyncio.create_task(proc.communicate())
    try:
        if timeout is not None:
            done, _ = await asyncio.wait({communicate}, timeout=timeout)
            if communicate not in done:
                with contextlib.suppress(OSError):
                    proc.kill()
                await proc.wait()
                return b"", RuntimeError("context deadline exceeded")
            out, _ = communicate.result()
        else:
            while True:
                done, _ = await asyncio.wait({communicate}, timeout=0.05)
                if communicate in done:
                    out, _ = communicate.result()
                    break
                if _ctx_cancelled(ctx):
                    with contextlib.suppress(OSError):
                        proc.kill()
                    await proc.wait()
                    return b"", _ctx_reason(ctx)
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if proc.returncode != 0:
        return out or b"", _ExitStatusError(proc.returncode)
    return out or b"", None


async def _run_docker_stdout(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    """Run docker capturing stdout only (used by the image cache)."""
    return await _run_output(ctx, list(args))


async def _run_docker_output(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    """Run docker capturing stdout and stderr together (used by the image cache)."""
    return await _run_combined(ctx, list(args))


@dataclass
class _Invocation:
    argv: list[str] = field(default_factory=list)
    env: Any = None
    stdin: Any = None
    own_process_group: bool = False
    ctx: Any = None


def _not_started(err: Any) -> RuntimeError:
    message = str(err)
    error = RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {message}")
    if isinstance(err, BaseException):
        try:
            from .conversation_process import ConversationWorkspaceSetupError

            error = RuntimeError(
                f"{ERR_PROCESS_NOT_STARTED}: {ConversationWorkspaceSetupError(err)}"
            )
            error.__cause__ = err
        except Exception:
            error.__cause__ = err
    return error


def docker_container_name(id: str) -> str:
    return DOCKER_SANDBOX_PREFIX + (id or "")


dockerContainerName = docker_container_name


def temp_docker_image_name(id: str) -> str:
    return DOCKER_TEMP_IMAGE_PREFIX + safe_id(id or "")


tempDockerImageName = temp_docker_image_name


def ephemeral_docker_image(image: str) -> bool:
    return (image or "").strip().startswith(DOCKER_TEMP_IMAGE_PREFIX)


ephemeralDockerImage = ephemeral_docker_image


def drop_ephemeral_docker_image(image: str) -> None:
    if not ephemeral_docker_image(image):
        return
    with contextlib.suppress(OSError):
        subprocess.run(
            [_resolve_docker_executable(["docker"])[0], "rmi", "-f", image],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


dropEphemeralDockerImage = drop_ephemeral_docker_image


_docker_available_lock = threading.Lock()
_docker_available_checked = False
_docker_available_value = False


def reset_docker_available_cache() -> None:
    global _docker_available_checked, _docker_available_value
    with _docker_available_lock:
        _docker_available_checked = False
        _docker_available_value = False


def docker_available() -> bool:
    global _docker_available_checked, _docker_available_value
    with _docker_available_lock:
        if not _docker_available_checked:
            _docker_available_value = shutil.which("docker") is not None
            _docker_available_checked = True
        return _docker_available_value


dockerAvailable = docker_available


def reset_docker_ready_cache() -> None:
    global _docker_ready_checked, _docker_ready_ok
    with _docker_ready_lock:
        _docker_ready_checked = 0.0
        _docker_ready_ok = False


_docker_ready_lock = threading.Lock()
_docker_ready_checked = 0.0
_docker_ready_ok = False


def docker_ready() -> bool:
    global _docker_ready_checked, _docker_ready_ok
    with _docker_ready_lock:
        if _docker_ready_checked and time.monotonic() - _docker_ready_checked < 60.0:
            return _docker_ready_ok
        ok = False
        if docker_available():
            try:
                result = subprocess.run(
                    [_resolve_docker_executable(["docker"])[0], "version", "--format", "{{.Server.Version}}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
                ok = result.returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
        _docker_ready_checked = time.monotonic()
        _docker_ready_ok = ok
        return ok


DockerReady = docker_ready


def docker_gate_container_name(sandbox_id: str) -> str:
    base = safe_id(sandbox_id or "")
    if base == "":
        base = "run"
    return f"{DOCKER_SANDBOX_PREFIX}gate-{base}-{time.time_ns() % 1_000_000}"


dockerGateContainerName = docker_gate_container_name


async def remove_docker_container(ctx: Any, name: str) -> BaseException | None:
    out, err = await _run_combined(ctx, ["docker", "rm", "-f", name])
    text = _utf8(out)
    if err is not None and not docker_object_gone(text, err):
        return RuntimeError(
            f"remove Docker container {name}: {err}: {text.strip()}"
        )
    return None


removeDockerContainer = remove_docker_container


async def remove_docker_workspace_containers(ctx: Any, container: str) -> BaseException | None:
    # Older runs can still own a script companion. Reclaim it with the workspace.
    err = await remove_docker_container(ctx, container + LEGACY_DOCKER_SCRIPT_SUFFIX)
    if err is not None:
        return err
    try:
        from .browser import remove_docker_browser

        await remove_docker_browser(ctx, container)
    except Exception:
        pass
    return await remove_docker_container(ctx, container)


removeDockerWorkspaceContainers = remove_docker_workspace_containers


def is_docker_cli_missing(err: BaseException | None) -> bool:
    return _exit_status(err) == 127


isDockerCLIMissing = is_docker_cli_missing


async def remove_docker_sandbox(ctx: Any, container: str, image: str) -> None:
    if not docker_available():
        return
    # Retry holds the engine state mutex across this call, so an unresponsive
    # daemon must not be able to block it indefinitely. rm -f is a SIGKILL and
    # the sweep retries every 20s, so giving up early costs nothing.
    cleanup_ctx = _DeadlineContext(ctx, DOCKER_TEARDOWN_TIMEOUT)
    if (container or "").strip() != "":
        try:
            await remove_docker_workspace_containers(cleanup_ctx, container)
        except Exception:
            pass
    if ephemeral_docker_image(image):
        try:
            await _run_combined(cleanup_ctx, ["docker", "rmi", "-f", image])
        except Exception:
            pass


removeDockerSandbox = remove_docker_sandbox


async def docker_image_exists(ctx: Any, image: str) -> bool:
    if (image or "").strip() == "" or not docker_available():
        return False
    _out, err = await _run_combined(ctx, ["docker", "image", "inspect", image])
    return err is None


dockerImageExists = docker_image_exists


async def lock_docker_image(ctx: Any, image: str) -> tuple[Any, BaseException | None]:
    """Serialize cold pulls and builds of the same image."""
    while True:
        if _ctx_cancelled(ctx):
            return None, _ctx_reason(ctx)
        with _DOCKER_IMAGE_LOCK_MU:
            active = _DOCKER_IMAGE_LOCKS.get(image)
            if active is None:
                event = threading.Event()
                _DOCKER_IMAGE_LOCKS[image] = event

                def unlock(image: str = image, event: threading.Event = event) -> None:
                    with _DOCKER_IMAGE_LOCK_MU:
                        if _DOCKER_IMAGE_LOCKS.get(image) is event:
                            del _DOCKER_IMAGE_LOCKS[image]
                        event.set()

                return unlock, None
        while not active.is_set():
            if _ctx_cancelled(ctx):
                return None, _ctx_reason(ctx)
            await asyncio.sleep(0.01)
        if _ctx_cancelled(ctx):
            return None, _ctx_reason(ctx)


lockDockerImage = lock_docker_image


def docker_process_argv(command: CommandSpec) -> list[str]:
    if getattr(command, "working_dir", "") == "":
        return docker_workspace_exec_argv(list(getattr(command, "argv", None) or []))
    return [
        "sh",
        "-lc",
        _docker_mcp_call_launch()
        + _docker_cli_shared_path_setup()
        + 'cd "$1" && shift && exec "$@"',
        "conversation",
        command.working_dir,
        *drop_shell_login_flag(list(getattr(command, "argv", None) or [])),
    ]


dockerProcessArgv = docker_process_argv


def docker_workspace_exec_argv(argv: list[str]) -> list[str]:
    launch = (
        DOCKER_MCP_CALL_LAUNCH
        + "PATH=$PATH:"
        + DOCKER_CLI_SHARED_PATH
        + "\nexport PATH\n"
    )
    items = list(argv or [])
    if not items:
        return ["sh", "-lc", launch + "pwd"]
    return [
        "sh",
        "-lc",
        launch + 'exec "$0" "$@"',
        *drop_shell_login_flag(items),
    ]


dockerWorkspaceExecArgv = docker_workspace_exec_argv


def drop_shell_login_flag(argv: list[str]) -> list[str]:
    items = list(argv or [])
    if not items:
        return items
    base = os.path.basename(items[0].replace("\\", "/"))
    if base not in ("sh", "bash", "dash", "zsh"):
        return items
    out = [items[0]]
    for arg in items[1:]:
        if arg in ("-lc", "-cl"):
            out.append("-c")
        elif arg in ("-l", "--login"):
            continue
        else:
            out.append(arg)
    return out


dropShellLoginFlag = drop_shell_login_flag


def _docker_mcp_call_launch_text() -> str:
    return DOCKER_MCP_CALL_LAUNCH


def _docker_cli_shared_path_setup() -> str:
    return DOCKER_CLI_SHARED_PATH_SETUP


def docker_network_isolated_run_args(
    container_name: str,
    workspace: str,
    image: str,
    profile: Any,
    limits: DockerSandboxLimits,
    skip_storage: bool,
    user_spec: str,
    command: CommandSpec,
) -> list[str]:
    args = ["run", "--rm", "--init"]
    if (container_name or "").strip() != "":
        args.extend(["--name", container_name.strip()])
    args.extend(
        [
            "--label",
            "agentflow.managed=true",
            "--network",
            "none",
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
            "-v",
            workspace + ":/workspace",
        ]
    )
    args.extend(limits.create_args(skip_storage))
    if (user_spec or "").strip() != "":
        args.extend(["--user", user_spec])
    read_only = bool(getattr(profile, "read_only_root_fs", False))
    if read_only:
        args.extend(["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m"])
    if getattr(command, "stdin", None) is not None:
        args.append("-i")
    profile_env = getattr(profile, "environment", None) or {}
    credential_env = getattr(command, "project_credential_env", None) or {}
    for env_line in append_environment(None, profile_env, getattr(command, "environment", None) or {}):
        name, _sep, _value = env_line.partition("=")
        if name in credential_env:
            continue
        args.extend(["-e", env_line])
    argv = docker_workspace_exec_argv(list(getattr(command, "argv", None) or []))
    args.extend(["--entrypoint", argv[0], image])
    args.extend(argv[1:])
    return args


dockerNetworkIsolatedRunArgs = docker_network_isolated_run_args


@dataclass
class DockerWorkspaceInspection:
    source: str = ""
    legacy_masks: bool = False
    git_tools: str = ""
    user: str = ""
    passwd: str = ""
    dependency_cache: str = ""
    image_id: str = ""
    privileged: bool = False
    cgroupns_mode: str = ""
    limits_label: str = ""
    limits: DockerHostLimits = field(default_factory=DockerHostLimits)

    @property
    def legacyMasks(self) -> bool:
        return self.legacy_masks

    @property
    def gitTools(self) -> str:
        return self.git_tools

    @property
    def dependencyCache(self) -> str:
        return self.dependency_cache

    @property
    def imageID(self) -> str:
        return self.image_id

    @property
    def cgroupnsMode(self) -> str:
        return self.cgroupns_mode

    @property
    def limitsLabel(self) -> str:
        return self.limits_label


dockerWorkspaceInspection = DockerWorkspaceInspection


def _json_field(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in data:
            return data[name]
    return default


async def inspect_docker_workspace(
    ctx: Any, name: str
) -> tuple[DockerWorkspaceInspection | None, BaseException | None]:
    format_value = (
        '{"mounts":{{json .Mounts}},"imageID":{{json .Image}},"user":{{json .Config.User}},'
        '"privileged":{{.HostConfig.Privileged}},"cgroupnsMode":{{json .HostConfig.CgroupnsMode}},'
        '"limitsLabel":{{json (index .Config.Labels "'
        + DOCKER_SANDBOX_LIMITS_LABEL
        + '")}},"limits":{"NanoCpus":{{.HostConfig.NanoCpus}},"Memory":{{.HostConfig.Memory}},'
        '"PidsLimit":{{json .HostConfig.PidsLimit}},"StorageOpt":{{json (index .HostConfig "StorageOpt")}}}}'
    )
    out, err = await _run_combined(
        ctx,
        ["docker", "inspect", "--type", "container", "--format", format_value, name],
    )
    text = _utf8(out)
    if docker_object_gone(text, err):
        return None, None
    if err is not None:
        return None, RuntimeError(f"docker inspect workspace: {err}: {text.strip()}")
    try:
        config = json.loads(text)
        if not isinstance(config, dict):
            raise TypeError("expected JSON object")
    except (TypeError, ValueError) as exc:
        return None, RuntimeError(f"decode Docker workspace for {name}: {exc}")
    raw_limits = _json_field(config, "limits", default=None)
    limits = DockerHostLimits.from_dict(raw_limits) if isinstance(raw_limits, dict) else DockerHostLimits()
    workspace = DockerWorkspaceInspection(
        user=str(_json_field(config, "user", "User", default="") or ""),
        image_id=str(_json_field(config, "imageID", "ImageID", default="") or ""),
        privileged=bool(_json_field(config, "privileged", "Privileged", default=False)),
        cgroupns_mode=str(_json_field(config, "cgroupnsMode", "CgroupnsMode", default="") or ""),
        limits_label=str(_json_field(config, "limitsLabel", "LimitsLabel", default="") or ""),
        limits=limits,
    )
    mounts = _json_field(config, "mounts", "Mounts", default=[])
    if isinstance(mounts, list):
        for mount in mounts:
            if not isinstance(mount, dict):
                continue
            destination = _json_field(mount, "Destination", "destination", default="")
            source = _json_field(mount, "Source", "source", default="")
            rw = bool(_json_field(mount, "RW", "rw", default=False))
            if destination == "/workspace":
                workspace.source = str(source or "")
            elif destination == DOCKER_GIT_TOOLS_MOUNT:
                if not rw:
                    workspace.git_tools = str(source or "")
            elif destination == "/etc/passwd":
                if not rw:
                    workspace.passwd = str(source or "")
            elif destination == DEPENDENCY_CACHE_MOUNT:
                if rw:
                    workspace.dependency_cache = str(source or "")
            elif destination in (
                "/workspace/.agentflow/isolation/empty-dir",
                "/workspace/.agentflow/isolation/empty-file",
            ):
                # Older containers keep these binds even when restarted.
                workspace.legacy_masks = True
    return workspace, None


inspectDockerWorkspace = inspect_docker_workspace


def docker_bind_matches_workspace(source: str, workspace: str) -> bool:
    if (source or "").strip() == "" or (workspace or "").strip() == "":
        return False
    try:
        want = os.path.abspath(workspace)
        got = os.path.abspath(source)
    except OSError:
        return False
    return os.path.normpath(got) == os.path.normpath(want)


dockerBindMatchesWorkspace = docker_bind_matches_workspace


async def docker_sandboxes_under(
    ctx: Any, root: str
) -> tuple[dict[str, str] | None, BaseException | None]:
    if not docker_available():
        return None, None
    try:
        abs_root = os.path.abspath(root)
    except OSError as exc:
        return None, exc
    out, err = await _run_output(
        ctx, ["docker", "ps", "-aq", "--filter", "name=^/" + DOCKER_SANDBOX_PREFIX]
    )
    if err is not None:
        return None, RuntimeError(f"docker ps: {err}")
    ids = _utf8(out).split()
    mounts, mounts_err = await collect_docker_sandbox_mounts(ctx, ids)
    if mounts_err is not None:
        return None, mounts_err
    return parse_docker_sandbox_mounts(mounts, abs_root), None


dockerSandboxesUnder = docker_sandboxes_under


async def collect_docker_sandbox_mounts(
    ctx: Any, ids: list[str]
) -> tuple[str, BaseException | None]:
    parts: list[str] = []
    for container_id in ids:
        out, err = await _run_combined(
            ctx,
            ["docker", "inspect", "-f", DOCKER_SANDBOX_MOUNT_FORMAT, container_id],
        )
        text = _utf8(out)
        if err is not None:
            if docker_object_gone(text, err):
                continue
            return "", RuntimeError(
                f"docker inspect {container_id}: {err}: {text.strip()}"
            )
        line = text.strip()
        if line == "":
            continue
        parts.append(line + "\n")
    return "".join(parts), None


collectDockerSandboxMounts = collect_docker_sandbox_mounts


def parse_docker_sandbox_mounts(out: str, abs_root: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for raw in (out or "").strip().split("\n"):
        line = raw.strip()
        if "\t" not in line:
            continue
        name, source = line.split("\t", 1)
        name = name.strip().removeprefix("/")
        source = source.strip()
        if name == "" or source == "":
            continue
        try:
            absolute = os.path.abspath(source)
        except OSError:
            continue
        if os.path.dirname(absolute) != abs_root:
            continue
        found[name] = os.path.basename(absolute)
    return found


parseDockerSandboxMounts = parse_docker_sandbox_mounts


def is_missing_docker_exec(err: BaseException | None) -> bool:
    if err is None:
        return False
    return looks_like_docker_exec_gone(str(err))


isMissingDockerExec = is_missing_docker_exec


def looks_like_docker_exec_gone(text: str) -> bool:
    msg = (text or "").lower()
    return (
        "no such exec instance" in msg
        or "no such container" in msg
        or "container not found" in msg
        or ("error response from daemon" in msg and "is not running" in msg)
    )


looksLikeDockerExecGone = looks_like_docker_exec_gone


def annotate_docker_exec_error(out: str, err: BaseException | None) -> BaseException | None:
    if err is None or looks_like_docker_exec_gone(str(err)):
        return err
    excerpt = docker_interrupt_excerpt(out)
    if excerpt == "":
        return err
    return RuntimeError(f"{err}: {excerpt}")


annotateDockerExecError = annotate_docker_exec_error


def docker_interrupt_excerpt(out: str) -> str:
    lines = (out or "").rstrip("\n").split("\n")
    if len(lines) > DOCKER_INTERRUPT_TAIL_LINES:
        lines = lines[-DOCKER_INTERRUPT_TAIL_LINES:]
    for raw in lines:
        line = raw.strip()
        lower = line.lower()
        if not lower.startswith("error response from daemon:") and not lower.startswith("error: no such"):
            continue
        if not looks_like_docker_exec_gone(lower):
            continue
        if len(line) > 300:
            return line[:300]
        return line
    return ""


dockerInterruptExcerpt = docker_interrupt_excerpt


def is_docker_cwd_unsafe(out: str, err: BaseException | None) -> bool:
    if err is None:
        return False
    msg = ((out or "") + "\n" + str(err)).lower()
    # PID exhaustion can also produce "OCI runtime exec failed". Recreating
    # in that case would kill other commands and reset the sandbox's budget.
    return (
        "outside of container mount" in msg
        or "container breakout" in msg
        or ("exit status 126" in msg and "oci runtime exec failed" not in msg)
    )


isDockerCwdUnsafe = is_docker_cwd_unsafe


def is_cwd_mount_failure(err: BaseException | None) -> bool:
    return is_docker_cwd_unsafe("", err)


IsCwdMountFailure = is_cwd_mount_failure


def is_sandbox_interrupt(err: BaseException | None) -> bool:
    if err is None:
        return False
    if isinstance(err, asyncio.CancelledError):
        return True
    message = str(err).lower()
    return (
        "context canceled" in message
        or "context cancelled" in message
        or "signal: killed" in message
        or "signal: terminated" in message
        or is_missing_docker_exec(err)
    )


IsSandboxInterrupt = is_sandbox_interrupt


def _join_errors(*errors: BaseException | None) -> BaseException | None:
    kept = [err for err in errors if err is not None]
    if not kept:
        return None
    if len(kept) == 1:
        return kept[0]
    joined = RuntimeError("\n".join(str(err) for err in kept))
    joined.__cause__ = kept[0]
    return joined


class _HybridLock:
    """Thread mutex with async context hooks."""

    def __init__(self) -> None:
        self._sync = threading.RLock()
        self._async = asyncio.Lock()

    async def __aenter__(self) -> Self:
        await self._async.acquire()
        self._sync.acquire()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        try:
            self._sync.release()
        finally:
            self._async.release()

    def acquire(self) -> bool:
        return self._sync.acquire()

    def release(self) -> None:
        self._sync.release()


class _ExecGate:
    """Read-mostly gate: concurrent Exec, exclusive Recreate."""

    RLock = True

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._readers = 0
        self._writer = False

    def try_lock(self) -> bool:
        with self._mu:
            if self._writer or self._readers > 0:
                return False
            self._writer = True
            return True

    def unlock(self) -> None:
        with self._mu:
            self._writer = False

    def acquire(self) -> None:
        while not self.try_lock():
            time.sleep(0.001)

    def release(self) -> None:
        self.unlock()

    @contextlib.asynccontextmanager
    async def read(self) -> Any:
        while True:
            with self._mu:
                if not self._writer:
                    self._readers += 1
                    break
            await asyncio.sleep(0.001)
        try:
            yield
        finally:
            with self._mu:
                self._readers -= 1

    @contextlib.asynccontextmanager
    async def write(self) -> Any:
        while True:
            with self._mu:
                if not self._writer and self._readers == 0:
                    self._writer = True
                    break
            await asyncio.sleep(0.001)
        try:
            yield
        finally:
            with self._mu:
                self._writer = False

    async def __aenter__(self) -> Self:
        while True:
            with self._mu:
                if not self._writer and self._readers == 0:
                    self._writer = True
                    return self
            await asyncio.sleep(0.001)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        with self._mu:
            self._writer = False


class DockerSandbox(Sandbox):
    """Workspace sandbox backed by a Docker container."""

    def __init__(
        self,
        id: str = "",
        workspace: str = "",
        profile: Any = None,
        requirements: Any = None,
        dockerfile: Any = None,
        limits: DockerSandboxLimits | None = None,
        privileged_setting: Any = None,
        image_cache: DockerImageCache | None = None,
        name: str = "",
    ) -> None:
        if profile is None:
            from hhcortex.domain.models import SandboxProfile

            profile = SandboxProfile()
        if requirements is None:
            requirements = SandboxRequirements()
        if dockerfile is None:
            dockerfile = getattr(profile, "dockerfile", None)
            if dockerfile is not None and not isinstance(dockerfile, DockerfileDefinition):
                dockerfile = DockerfileDefinition(
                    content=getattr(dockerfile, "content", "") or "",
                    files=dict(getattr(dockerfile, "files", None) or {}),
                )
            if dockerfile is None:
                dockerfile = DockerfileDefinition()
        if limits is None:
            limits = DockerSandboxLimits()
        if image_cache is None:
            image_cache = new_docker_image_cache("", "")
        self._id = id
        self.name = name or docker_container_name(id)
        self._workspace = str(workspace)
        self.profile = profile
        self.requirements = requirements
        self.dockerfile = dockerfile
        self.limits = limits
        self.privileged_setting = privileged_setting
        self.image_cache = image_cache
        self.built_image = ""
        self.mu = _HybridLock()
        self.browser_mu = threading.Lock()
        self.started = False
        self.git_tools_root = ""
        self.git_distribution_ready = False
        self.mapped_user_ready = False
        self.dependency_cache_ready = False
        self.active_terminals = 0
        self._cli_setup_lock = asyncio.Lock()
        self.exec_gate = _ExecGate()
        self.execGate = self.exec_gate

    def id(self) -> str:
        return self._id

    ID = id

    @property
    def sandbox_id(self) -> str:
        return self._id

    @property
    def workspace(self) -> CallablePath:
        return CallablePath(self._workspace)

    @property
    def workspace_path(self) -> str:
        return self._workspace

    @workspace.setter
    def workspace(self, value: str) -> None:
        self._workspace = str(value)

    def driver(self) -> str:
        return "docker"

    Driver = driver

    def isolation_env(self) -> dict[str, str]:
        env = getattr(self.profile, "environment", None)
        return dict(env) if env else {}

    IsolationEnv = isolation_env

    @property
    def builtImage(self) -> str:
        return self.built_image

    @builtImage.setter
    def builtImage(self, value: str) -> None:
        self.built_image = value

    @property
    def gitToolsRoot(self) -> str:
        return self.git_tools_root

    @gitToolsRoot.setter
    def gitToolsRoot(self, value: str) -> None:
        self.git_tools_root = value

    @property
    def gitDistributionReady(self) -> bool:
        return self.git_distribution_ready

    @gitDistributionReady.setter
    def gitDistributionReady(self, value: bool) -> None:
        self.git_distribution_ready = value

    @property
    def mappedUserReady(self) -> bool:
        return self.mapped_user_ready

    @mappedUserReady.setter
    def mappedUserReady(self, value: bool) -> None:
        self.mapped_user_ready = value

    @property
    def dependencyCacheReady(self) -> bool:
        return self.dependency_cache_ready

    @dependencyCacheReady.setter
    def dependencyCacheReady(self, value: bool) -> None:
        self.dependency_cache_ready = value

    @property
    def activeTerminals(self) -> int:
        return self.active_terminals

    @property
    def imageCache(self) -> DockerImageCache:
        return self.image_cache

    @imageCache.setter
    def imageCache(self, value: DockerImageCache) -> None:
        self.image_cache = value

    @property
    def privilegedSetting(self) -> Any:
        return self.privileged_setting

    @property
    def dockerfile_def(self) -> Any:
        return self.dockerfile

    async def close(self, ctx: Any = None) -> BaseException | None:
        async with self.mu:
            self.started = False
            self.dependency_cache_ready = False
            image = self.built_image
            git_tools = self.git_tools_root
            self.built_image = ""
        if image == "":
            image = temp_docker_image_name(self._id)
        await remove_docker_sandbox(ctx, self.name, image)
        if git_tools != "":
            try:
                if os.path.exists(git_tools):
                    shutil.rmtree(git_tools)
            except OSError as exc:
                return exc
        return None

    Close = close

    async def exec(
        self, ctx: Any, command: CommandSpec, sink: Any = None
    ) -> tuple[str, BaseException | None]:
        if bool(getattr(command, "network_isolated", False)):
            return await self.exec_network_isolated(ctx, command, sink)
        if getattr(command, "git_ssh_relay", None) is not None:
            err = await self.refresh_git_tools(ctx)
            if err is not None:
                return "", _not_started(err)
        started_err = await self.ensure_started(ctx)
        if started_err is not None:
            return "", _not_started(started_err)
        async with self.exec_gate.read():
            out, err = await self.exec_once(ctx, command, sink)
        if err is not None and is_docker_cwd_unsafe(out, err):
            async with self.exec_gate.write():
                rec_err = await self.recreate(ctx)
            if rec_err is not None:
                return out, RuntimeError(
                    f"current working directory is outside of container mount namespace: {err}"
                )
            async with self.exec_gate.read():
                out, err = await self.exec_once(ctx, command, sink)
            if err is not None and is_docker_cwd_unsafe(out, err):
                return out, RuntimeError(
                    f"current working directory is outside of container mount namespace: {err}"
                )
        # docker CLI reports "No such exec instance" on stderr and exits 1.
        # The engine only sees `exit status 1` unless that daemon line is kept
        # on the error; Recreate here would docker rm a still-bound workspace.
        if err is not None:
            err = annotate_docker_exec_error(out, err)
            if is_missing_docker_exec(err):
                self.invalidate()
        return str(out or ""), err

    Exec = exec

    async def exec_once(
        self, ctx: Any, command: CommandSpec, sink: Any = None
    ) -> tuple[str, BaseException | None]:
        from .project_credentials import sandbox_command_environment

        profile_env = getattr(self.profile, "environment", None) or {}
        try:
            command = sandbox_command_environment(ctx, command, profile_env)
        except Exception as exc:
            return "", _not_started(exc)
        try:
            err = await self.prepare_command_git_tools(
                ctx, getattr(command, "environment", None) or {}
            )
        except Exception as exc:
            err = exc
        if err is not None:
            return "", _not_started(err)
        command, cli_path, err = await self.prepare_sop_cli(ctx, command)
        if err is not None:
            return "", err
        try:
            from .agent_cli_opencode import (
                _needs_version,
                open_code_version,
                prepare_open_code_command,
            )

            if _needs_version(command):
                version = await open_code_version(self, ctx, command, cli_path)
                command = prepare_open_code_command(command, lambda: version)
            else:
                command = prepare_open_code_command(command, lambda: "")
        except Exception:
            pass
        stop_relay: Any = None
        relay = getattr(command, "git_ssh_relay", None)
        if relay is not None:
            try:
                from .git_ssh_docker import start_git_ssh_relay

                stop_relay = await start_git_ssh_relay(ctx, self, relay)
            except Exception as exc:
                if not bool(getattr(relay, "optional", False)) or _ctx_cancelled(ctx):
                    return "", _not_started(exc)
                command.environment = merge_environment_maps(
                    getattr(command, "environment", None) or {}
                )
                try:
                    from .git_ssh import workspace_git_ssh_unavailable

                    workspace_git_ssh_unavailable(command.environment, exc)
                except Exception:
                    pass
        try:
            args = ["exec"]
            if getattr(command, "stdin", None) is not None:
                args.append("-i")
            else:
                try:
                    from .runner_login_claude import is_managed_claude

                    if is_managed_claude(command):
                        args.append("-i")
                except Exception:
                    pass
            secret_env = merge_environment_maps(
                getattr(command, "project_credential_env", None) or {}
            )
            cmd_env = getattr(command, "environment", None) or {}
            for name in getattr(command, "credential_env_keys", None) or []:
                if name in cmd_env:
                    secret_env[name] = cmd_env[name]
            env_lines = append_environment(
                None,
                self.dependency_cache_environment(),
                profile_env,
                cmd_env,
                secret_env,
            )
            for environment in env_lines:
                name, _sep, _value = environment.partition("=")
                if name in secret_env:
                    # Docker CLI reads sensitive values from its own environment.
                    environment = name
                args.extend(["-e", environment])
            if cli_path != "":
                args.extend(["-e", "AGENTFLOW_RUNTIME_CLI_PATH=" + cli_path])
            toolchain = self.toolchain_exec_env() or []
            args.extend(toolchain)
            args.append(self.name)
            argv = docker_process_argv(command)
            process_file = ""
            conversation_root = (
                getattr(self.requirements, "conversation_root", "") or ""
            )
            if bool(getattr(command, "own_process_group", False)) and (
                conversation_root != "" or len(toolchain) > 0
            ):
                if conversation_root != "":
                    process_file = os.path.join(
                        conversation_root,
                        "home",
                        "tmp",
                        f"process-{time.time_ns()}.pid",
                    )
                else:
                    process_file = f"/tmp/agentflow-process-{time.time_ns()}.pid"
                from .conversation_docker_process import (
                    docker_conversation_process_argv,
                )

                argv = docker_conversation_process_argv(process_file, argv)
            args.extend(argv)
            invocation = _Invocation(
                argv=["docker", *args],
                stdin=getattr(command, "stdin", None),
                ctx=ctx,
            )
            if secret_env:
                base = [f"{key}={value}" for key, value in os.environ.items()]
                invocation.env = append_environment(base, secret_env)
            out = ""
            run_err: BaseException | None = None
            try:
                out, run_err = await run_command(invocation, sink, command, ctx)
            finally:
                if process_file != "":
                    stop_err: BaseException | None = None
                    try:
                        stop_err = await self._stop_conversation_process(
                            toolchain, process_file
                        )
                    except Exception as exc:
                        stop_err = exc
                    if stop_err is not None:
                        run_err = _join_errors(
                            run_err,
                            RuntimeError(f"停止 CLI 子进程失败: {stop_err}"),
                        )
            return str(out or ""), run_err
        finally:
            if callable(stop_relay):
                try:
                    stop_relay()
                except Exception:
                    pass

    ExecOnce = exec_once

    async def _stop_conversation_process(
        self, toolchain: list[str], process_file: str
    ) -> BaseException | None:
        from .conversation_docker_process import docker_conversation_stop_argv

        stop_args = [
            "docker",
            "exec",
            *toolchain,
            self.name,
            *docker_conversation_stop_argv(process_file),
        ]
        try:
            _out, err = await _run_combined(None, stop_args, timeout=10.0)
            return err
        except Exception as exc:
            return exc

    async def exec_network_isolated(
        self, ctx: Any, command: CommandSpec, sink: Any = None
    ) -> tuple[str, BaseException | None]:
        from .project_credentials import sandbox_command_environment

        if bool(getattr(self.profile, "privileged", False)):
            return "", RuntimeError(
                f"{ERR_PROCESS_NOT_STARTED}: 特权 Docker 沙箱不允许执行网络隔离门禁命令"
            )
        profile_env = getattr(self.profile, "environment", None) or {}
        try:
            command = sandbox_command_environment(ctx, command, profile_env)
        except Exception as exc:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {exc}")
        try:
            workspace = os.path.abspath(str(self.workspace))
        except OSError as exc:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: sandbox workspace: {exc}")
        image = (self.built_image or "").strip()
        release: Any = None
        err: BaseException | None = None
        if image == "":
            try:
                image, release, err = await self.image_cache.acquire(
                    ctx, workspace, self.dockerfile
                )
            except Exception as exc:
                err = exc
        else:
            try:
                release, err = self.image_cache.retain(ctx, image)
            except Exception as exc:
                err = exc
        if err is not None:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {err}")
        try:
            user_spec = ""
            if _geteuid() != 0:
                out, user_err = await _run_combined(
                    ctx,
                    [
                        "docker",
                        "image",
                        "inspect",
                        "--format",
                        "{{.Config.User}}",
                        image,
                    ],
                )
                if user_err is not None:
                    return "", RuntimeError(
                        f"{ERR_PROCESS_NOT_STARTED}: inspect sandbox image user: "
                        f"{user_err}: {_utf8(out).strip()}"
                    )
                user = _utf8(out).strip().partition(":")[0]
                if user in ("", "root", "0"):
                    user_spec = f"{_geteuid()}:{_getegid()}"
            skip_storage = False
            if int(getattr(self.limits, "storage_bytes", 0) or 0) != 0:
                # Reuse the parent workspace's actual policy, including a
                # storage-driver fallback already recorded on creation.
                metadata, inspect_err = await inspect_docker_workspace(ctx, self.name)
                if inspect_err is not None:
                    return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {inspect_err}")
                if metadata is not None:
                    skip_storage = metadata.limits_label == self.limits.label_value(True)
                else:
                    skip_storage, quota_err = await self.limits.skip_storage_quota(ctx)
                    if quota_err is not None:
                        return "", RuntimeError(
                            f"{ERR_PROCESS_NOT_STARTED}: {quota_err}"
                        )
            gate_name = docker_gate_container_name(self.id())
            args = docker_network_isolated_run_args(
                gate_name,
                workspace,
                image,
                self.profile,
                self.limits,
                skip_storage,
                user_spec,
                command,
            )
            invocation = _Invocation(
                argv=["docker", *args],
                stdin=getattr(command, "stdin", None),
                ctx=ctx,
            )
            out, run_err = await run_command(invocation, sink, command, ctx)
            if _ctx_cancelled(ctx) and gate_name != "":
                with contextlib.suppress(Exception):
                    await _run_combined(None, ["docker", "rm", "-f", gate_name])
            return str(out or ""), run_err
        finally:
            if callable(release):
                try:
                    release()
                except Exception:
                    pass

    ExecNetworkIsolated = exec_network_isolated

    async def prepare_sop_cli(
        self, ctx: Any, command: CommandSpec
    ) -> tuple[CommandSpec, str, BaseException | None]:
        from .cli_ondemand import on_demand_cli_catalog
        from .conversation_sandbox import DOCKER_CLI_PROBE, conversation_setup_output

        spec = on_demand_cli_catalog().get(getattr(command, "provider", ""))
        argv = list(getattr(command, "argv", None) or [])
        if spec is None or not argv or argv[0] != spec.binary:
            return command, "", None
        # Probe with the normal command user's PATH. This also finds installs
        # from earlier nodes without running the privileged preparation again.
        args = ["exec"]
        cmd_env = getattr(command, "environment", None) or {}
        profile_env = getattr(self.profile, "environment", None) or {}
        if "PATH" in cmd_env:
            path_value = cmd_env.get("PATH", "")
            has_path = True
        else:
            path_value = profile_env.get("PATH", "")
            has_path = "PATH" in profile_env
        if has_path:
            args.extend(["-e", "PATH=" + path_value])
        args.extend(self.toolchain_exec_env() or [])
        args.append(self.name)
        args.extend(
            docker_workspace_exec_argv(
                ["sh", "-c", DOCKER_CLI_PROBE, "hhcortex-cli-probe", spec.binary]
            )
        )
        output, err = await _run_combined(ctx, ["docker", *args])
        if err is None:
            return command, "", None
        if not is_docker_cli_missing(err):
            return (
                command,
                "",
                RuntimeError(
                    f"探测沙箱 CLI {spec.binary} 失败：{err}: "
                    f"{conversation_setup_output(output)}"
                ),
            )
        cli_path, cli_err = await self.on_demand_cli_path(ctx, command)
        if cli_err is not None or cli_path != "":
            return command, cli_path, cli_err
        binary, install_err = await self.ensure_docker_cli(
            ctx, getattr(command, "provider", ""), "/workspace"
        )
        if install_err is not None:
            return command, "", install_err
        updated = copy.copy(command)
        updated.argv = [binary, *argv[1:]]
        return updated, "", None

    PrepareSOPCLI = prepare_sop_cli

    async def on_demand_cli_path(
        self, ctx: Any, command: CommandSpec
    ) -> tuple[str, BaseException | None]:
        from . import claude_install, cli_ondemand

        argv = list(getattr(command, "argv", None) or [])
        if (
            not argv
            or claude_install.runtime_cli_dir() == ""
            or isolated_runtime_image(self.dockerfile) == ""
        ):
            return "", None
        spec = cli_ondemand.on_demand_cli_catalog().get(
            getattr(command, "provider", "")
        )
        if (
            spec is None
            or bool(getattr(spec, "bundled", False))
            or getattr(spec, "installer_url", "") != ""
            or argv[0] != spec.binary
        ):
            return "", None
        if spec.engine == "claude-code":
            try:
                await claude_install.ensure_claude_code(ctx)
            except Exception as exc:
                return "", exc
            return claude_install.claude_code_bin_dir(), None
        try:
            path = await cli_ondemand.install_on_demand_cli(ctx, spec.engine)
        except Exception as exc:
            return "", exc
        return os.path.dirname(path), None

    OnDemandCLIPath = on_demand_cli_path

    async def ensure_docker_cli(
        self, ctx: Any, provider: str, home: str
    ) -> tuple[str, BaseException | None]:
        from .conversation_sandbox import ensure_docker_cli as _ensure_cli

        async with self._cli_setup_lock:
            try:
                binary = await _ensure_cli(ctx, self, provider, home)
                return binary, None
            except Exception as exc:
                return "", exc

    EnsureDockerCLI = ensure_docker_cli

    async def recreate(self, ctx: Any) -> BaseException | None:
        return await self.start(ctx, DOCKER_START_RECREATE)

    Recreate = recreate

    def invalidate(self) -> None:
        self.mu.acquire()
        try:
            self.started = False
        finally:
            self.mu.release()

    Invalidate = invalidate

    async def bind_workspace(self, ctx: Any) -> BaseException | None:
        return await self.ensure_started(ctx)

    BindWorkspace = bind_workspace

    async def ensure_started(self, ctx: Any) -> BaseException | None:
        return await self.start(ctx, DOCKER_START_REUSE)

    EnsureStarted = ensure_started

    async def refresh_git_tools(self, ctx: Any) -> BaseException | None:
        if not self.exec_gate.try_lock():
            return None
        try:
            return await self.start(ctx, DOCKER_START_REFRESH_GIT_TOOLS)
        finally:
            self.exec_gate.unlock()

    RefreshGitTools = refresh_git_tools

    async def start_git_ssh_relay(self, ctx: Any, relay: Any) -> Any:
        from .git_ssh_docker import start_git_ssh_relay as _start

        return await _start(ctx, self, relay)

    StartGitSSHRelay = start_git_ssh_relay

    async def open_code_version(
        self, ctx: Any, command: CommandSpec, cli_path: str
    ) -> str:
        from .agent_cli_opencode import open_code_version as _version

        return await _version(self, ctx, command, cli_path)

    OpenCodeVersion = open_code_version

    def reserve_terminal(self) -> Any:
        self.mu.acquire()
        try:
            self.active_terminals += 1
        finally:
            self.mu.release()

        def release() -> None:
            self.mu.acquire()
            try:
                self.active_terminals -= 1
            finally:
                self.mu.release()

        return release

    ReserveTerminal = reserve_terminal

    async def prepare_command_git_tools(
        self, ctx: Any, env: dict[str, str] | None
    ) -> BaseException | None:
        values = env or {}
        if values.get(WORKSPACE_GIT_BINS_ENV, "") == "":
            return None
        async with self.mu:
            if self.git_tools_root == "":
                from .git_workspace_tools import ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING

                return RuntimeError(ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING)
            if self.git_distribution_ready or (
                ",http://" not in "," + values.get(GIT_HOSTS_ENV, "")
            ):
                return None
            from .git_workspace_tools import prepare_docker_git_tools

            try:
                await prepare_docker_git_tools(ctx, self.git_tools_root, self.name)
            except Exception as exc:
                return exc
            self.git_distribution_ready = True
            return None

    PrepareCommandGitTools = prepare_command_git_tools

    def dependency_cache_environment(self) -> dict[str, str] | None:
        if self.dependency_cache_ready:
            return dict(PACKAGE_CACHE_ENVIRONMENT)
        return None

    DependencyCacheEnvironment = dependency_cache_environment

    async def dependency_cache_directory(self, ctx: Any, image: str) -> str:
        try:
            return await docker_sandbox_dependency_cache_directory(self, ctx, image)
        except Exception:
            return ""

    DependencyCacheDirectory = dependency_cache_directory

    async def matches_dependency_cache_mount(self, source: str, image: str) -> bool:
        try:
            return await docker_sandbox_matches_dependency_cache_mount(
                self, source, image
            )
        except Exception:
            return False

    MatchesDependencyCacheMount = matches_dependency_cache_mount

    async def probe_dependency_cache(self, ctx: Any) -> bool:
        try:
            return await docker_sandbox_probe_dependency_cache(self, ctx)
        except Exception:
            return False

    ProbeDependencyCache = probe_dependency_cache

    def toolchain_exec_env(self) -> list[str] | None:
        from .toolchain import toolchain_exec_env as _toolchain_exec_env

        try:
            return _toolchain_exec_env(self)
        except Exception:
            return None

    ToolchainExecEnv = toolchain_exec_env

    async def toolchain_cli_exec_env(self, binary: str) -> list[str] | None:
        from .toolchain import toolchain_cli_exec_env as _toolchain_cli_exec_env

        result, err = await _toolchain_cli_exec_env(self, binary)
        if err is not None:
            raise err
        return list(result) if result else None

    ToolchainCLIExecEnv = toolchain_cli_exec_env

    async def _docker_rm_force(self, ctx: Any, name: str) -> None:
        with contextlib.suppress(Exception):
            await _run_combined(None if ctx is None else ctx, ["docker", "rm", "-f", name])

    async def start(self, ctx: Any, mode: int = DOCKER_START_REUSE) -> BaseException | None:
        async with self.mu:
            if mode == DOCKER_START_REFRESH_GIT_TOOLS and (
                self.active_terminals > 0
                or (self.started and self.git_tools_root != "" and self.mapped_user_ready)
            ):
                return None
            if mode == DOCKER_START_REUSE and self.started:
                return None
            name = self.name
            workspace = self._workspace
            p = self.profile
            privileged = bool(getattr(p, "privileged", False))
            if privileged:
                try:
                    from .privileged_sandbox import check_privileged_sandbox

                    await check_privileged_sandbox(ctx, self.privileged_setting)
                except Exception as exc:
                    return exc
            try:
                from .git_workspace_tools import docker_git_tools_directory

                git_tools = docker_git_tools_directory(workspace, name)
            except Exception as exc:
                return exc
            container, inspect_err = await inspect_docker_workspace(ctx, name)
            if inspect_err is not None:
                return inspect_err
            recreate = mode == DOCKER_START_RECREATE
            must_recreate = recreate
            has_git_tools = False
            mapped_user = mac_docker_mapped_user()
            user_ready = True
            if container is not None:
                if not docker_bind_matches_workspace(container.source, workspace):
                    return RuntimeError(
                        f"docker sandbox {name} is bound to {container.source}, not {workspace}"
                    )
                must_recreate = (
                    must_recreate
                    or container.privileged != privileged
                    or (privileged and container.cgroupns_mode == "host")
                    or container.legacy_masks
                    or not self.limits.matches(container)
                )
                recreate = must_recreate
                if container.dependency_cache != "" and not await self.matches_dependency_cache_mount(
                    container.dependency_cache, container.image_id
                ):
                    recreate = True
                has_git_tools = docker_bind_matches_workspace(container.git_tools, git_tools)
                user_ready = (
                    mapped_user == ""
                    or container.user != mapped_user
                    or docker_bind_matches_workspace(
                        container.passwd, os.path.join(git_tools, DOCKER_MAPPED_PASSWD)
                    )
                )
                if mode == DOCKER_START_REFRESH_GIT_TOOLS and not has_git_tools:
                    active, active_err = await docker_workspace_has_active_execs(ctx, name)
                    if active_err is not None or active:
                        return active_err
                    recreate = True
            self.started = False
            self.git_tools_root = ""
            self.git_distribution_ready = False
            self.mapped_user_ready = False
            self.dependency_cache_ready = False

            async def reuse() -> None:
                if has_git_tools:
                    self.git_tools_root = git_tools
                self.mapped_user_ready = user_ready
                source = container.dependency_cache if container is not None else ""
                image_id = container.image_id if container is not None else ""
                self.dependency_cache_ready = await self.matches_dependency_cache_mount(
                    source, image_id
                ) and await self.probe_dependency_cache(ctx)
                if self.dependency_cache_ready:
                    touch_dependency_cache_root(
                        getattr(self.requirements, "dependency_cache_root", "") or ""
                    )
                self.started = True

            if (
                container is not None
                and not recreate
                and not container.legacy_masks
                and await start_existing_docker_workspace(ctx, name, privileged)
            ):
                if mode == DOCKER_START_REFRESH_GIT_TOOLS and not user_ready:
                    user_ready, exists_err = await docker_mapped_user_exists(ctx, name)
                    if exists_err is not None:
                        return exists_err
                    if not user_ready:
                        active, active_err = await docker_workspace_has_active_execs(ctx, name)
                        if active_err is not None:
                            return active_err
                        recreate = not active
                if not recreate:
                    await reuse()
                    return None
            # Rebuilding to pick up a new dependency cache mount, git tools or
            # mapped user needs the preloaded image, but starting the existing
            # container does not. Without the image, keep the container as it
            # is rather than failing the run.
            if (
                container is not None
                and not must_recreate
                and await preloaded_runtime_image_missing(ctx, self.dockerfile)
                and await start_existing_docker_workspace(ctx, name, privileged)
            ):
                await reuse()
                return None
            try:
                skip_storage, quota_err = await self.limits.skip_storage_quota(ctx)
            except Exception as exc:
                return exc
            if quota_err is not None:
                return quota_err
            try:
                built, release, acquire_err = await self.image_cache.acquire(
                    ctx, workspace, self.dockerfile
                )
            except Exception as exc:
                return exc
            if acquire_err is not None:
                return acquire_err
            try:
                image = built
                args: list[str] = ["--init"]
                if privileged:
                    args.extend(["--privileged", "--cgroupns=private"])
                else:
                    args.extend(["--cap-drop=ALL", "--security-opt", "no-new-privileges"])
                args.extend(["-v", workspace + ":/workspace"])
                try:
                    from .git_workspace_tools import ensure_docker_git_tools_directory

                    ensure_docker_git_tools_directory(git_tools)
                except Exception as exc:
                    drop_ephemeral_docker_image(built)
                    return exc
                args.extend(
                    [
                        "--mount",
                        "type=bind,src=" + git_tools + ",dst=" + DOCKER_GIT_TOOLS_MOUNT + ",readonly",
                    ]
                )
                # Native installs own private (0700) workspaces as the service
                # user. Run default/root images as that user so both modes can
                # use the same workspace and leave files the service can clean
                # up. Keep explicit non-root image users.
                if _geteuid() != 0:
                    configured_out, user_err = await _run_combined(
                        ctx,
                        [
                            "docker",
                            "image",
                            "inspect",
                            "--format",
                            "{{.Config.User}}",
                            image,
                        ],
                    )
                    if user_err is not None:
                        return RuntimeError(
                            f"inspect sandbox image user: {user_err}: {_utf8(configured_out).strip()}"
                        )
                    configured_user = _utf8(configured_out).strip()
                    user, _sep, _rest = configured_user.partition(":")
                    if user in ("", "root", "0"):
                        configured_user = f"{_geteuid()}:{_getegid()}"
                        args.extend(["--user", configured_user])
                    if mapped_user != "" and configured_user == mapped_user:
                        passwd, passwd_err = await prepare_docker_mapped_passwd(
                            ctx, image, git_tools
                        )
                        if passwd_err is not None:
                            drop_ephemeral_docker_image(built)
                            return passwd_err
                        if passwd != "":
                            args.extend(
                                [
                                    "--mount",
                                    "type=bind,src=" + passwd + ",dst=/etc/passwd,readonly",
                                ]
                            )
                network = (os.environ.get("AGENTFLOW_DOCKER_NETWORK") or "").strip()
                if bool(getattr(p, "network_disabled", False)):
                    network = "none"
                elif (
                    getattr(self.requirements, "conversation_root", "") != ""
                    or bool(getattr(self.requirements, "runner_login_relay", False))
                ):
                    try:
                        from .conversation_network import conversation_docker_access

                        _host, relay_network, access_err = await conversation_docker_access(ctx)
                    except Exception as exc:
                        return exc
                    if access_err is not None:
                        return access_err if isinstance(access_err, BaseException) else RuntimeError(str(access_err))
                    if relay_network != "":
                        network = relay_network
                    args.extend(["--add-host", "host.docker.internal:host-gateway"])
                if network != "":
                    args.extend(["--network", network])
                root = getattr(self.requirements, "conversation_root", "") or ""
                if root != "":
                    home = os.path.join(root, "home")
                    args.extend(
                        [
                            "-v",
                            root + ":" + root + ":ro",
                            "-v",
                            home + ":" + home,
                            "-v",
                            workspace + ":" + os.path.join(root, "ws"),
                        ]
                    )
                    try:
                        from .conversation_sandbox import conversation_guard_mounts

                        guards = conversation_guard_mounts(root)
                    except Exception as exc:
                        return exc
                    args.extend(guards)
                try:
                    state_args, state_err = docker_agent_state_mount_requirements(
                        self.requirements
                    )
                except Exception as exc:
                    return exc
                if state_err is not None:
                    return state_err
                args.extend(state_args)
                try:
                    from . import claude_install

                    cli_dir = claude_install.runtime_cli_dir()
                except Exception:
                    cli_dir = ""
                if cli_dir != "":
                    try:
                        os.makedirs(cli_dir, mode=0o755, exist_ok=True)
                    except OSError as exc:
                        return RuntimeError(f"prepare runtime CLI directory: {exc}")
                    args.extend(
                        [
                            "--mount",
                            "type=bind,src=" + cli_dir + ",dst=" + cli_dir + ",readonly",
                        ]
                    )
                if bool(getattr(p, "read_only_root_fs", False)):
                    args.extend(
                        ["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m"]
                    )
                if image == isolated_runtime_image(
                    self.dockerfile
                ) or await inherits_platform_entrypoint(ctx, image):
                    args.extend(
                        [
                            "--entrypoint",
                            "sh",
                            image,
                            "-lc",
                            "trap : TERM INT; sleep infinity & wait",
                        ]
                    )
                else:
                    args.extend(
                        [
                            image,
                            "sh",
                            "-lc",
                            "trap : TERM INT; sleep infinity & wait",
                        ]
                    )
                # Resolve the replacement image and mounts before retiring the
                # old container. Its new ID invalidates old preparation receipts.
                if container is not None or recreate:
                    remove_err = await remove_docker_workspace_containers(ctx, name)
                    if remove_err is not None:
                        return remove_err
                self.built_image = built
                cache_path = await self.dependency_cache_directory(ctx, image)
                create_args = list(args)
                if cache_path != "":
                    create_args = [
                        "--mount",
                        "type=bind,src=" + cache_path + ",dst=" + DEPENDENCY_CACHE_MOUNT,
                        *args,
                    ]
                create_err = await self.limits.create_container(
                    ctx, name, create_args, skip_storage
                )
                if create_err is not None:
                    # A Docker daemon may not share the local cache path.
                    # Preserve normal sandbox behavior when only this optional
                    # bind cannot be created.
                    if cache_path != "" and not _ctx_cancelled(ctx):
                        cache_path = ""
                        create_err = await self.limits.create_container(
                            ctx, name, list(args), skip_storage
                        )
                    if create_err is not None:
                        drop_ephemeral_docker_image(self.built_image)
                        self.built_image = ""
                        return create_err
                if not self.limits.is_zero():
                    created, limits_err = await inspect_docker_workspace(ctx, name)
                    if limits_err is None and not self.limits.matches(created):
                        limits_err = RuntimeError(
                            "Docker daemon did not apply the configured sandbox resource limits"
                        )
                    if limits_err is not None:
                        cleanup_err: BaseException | None = None
                        try:
                            cleanup_err = await asyncio.wait_for(
                                remove_docker_container(None, name),
                                timeout=DOCKER_TEARDOWN_TIMEOUT,
                            )
                        except Exception as exc:
                            cleanup_err = exc
                        drop_ephemeral_docker_image(self.built_image)
                        self.built_image = ""
                        return _join_errors(limits_err, cleanup_err)
                start_out, start_err = await _run_combined(ctx, ["docker", "start", name])
                if start_err is not None:
                    await self._docker_rm_force(ctx, name)
                    drop_ephemeral_docker_image(self.built_image)
                    self.built_image = ""
                    return RuntimeError(
                        f"docker start: {start_err}: {_utf8(start_out)}"
                    )
                ready_err = await wait_docker_workspace_ready(ctx, name)
                if ready_err is not None:
                    await self._docker_rm_force(None, name)
                    self.started = False
                    return ready_err
                if privileged:
                    try:
                        await prepare_privileged_docker_cgroup(ctx, name)
                    except Exception as exc:
                        await self._docker_rm_force(None, name)
                        drop_ephemeral_docker_image(self.built_image)
                        self.built_image = ""
                        self.started = False
                        return exc
                self.started = True
                self.git_tools_root = git_tools
                self.mapped_user_ready = True
                self.dependency_cache_ready = cache_path != "" and await self.probe_dependency_cache(
                    ctx
                )
                return None
            finally:
                if callable(release):
                    with contextlib.suppress(Exception):
                        release()

    Start = start


async def start_existing_docker_workspace(
    ctx: Any, name: str, privileged: bool
) -> bool:
    _out, err = await _run_combined(ctx, ["docker", "start", name])
    if err is not None:
        return False
    if await wait_docker_workspace_ready(ctx, name) is not None:
        return False
    if not privileged:
        return True
    try:
        await prepare_privileged_docker_cgroup(ctx, name)
    except Exception:
        return False
    return True


StartExistingDockerWorkspace = start_existing_docker_workspace


async def inherits_platform_entrypoint(ctx: Any, image: str) -> bool:
    out, err = await _run_output(
        ctx,
        ["docker", "image", "inspect", "--format", "{{json .Config.Entrypoint}}", image],
    )
    return err is None and _utf8(out).strip() == '["/app/bin/agentflow"]'


InheritsPlatformEntrypoint = inherits_platform_entrypoint


async def docker_workspace_has_active_execs(
    ctx: Any, name: str
) -> tuple[bool, BaseException | None]:
    out, err = await _run_combined(
        ctx,
        [
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            "{{len .ExecIDs}}",
            name,
        ],
    )
    if err is not None:
        return False, RuntimeError(
            f"inspect active Docker executions: {err}: {_utf8(out)}"
        )
    return _utf8(out).strip() != "0", None


DockerWorkspaceHasActiveExecs = docker_workspace_has_active_execs


async def prepare_privileged_docker_cgroup(ctx: Any, name: str) -> None:
    out, err = await _run_combined(
        ctx,
        [
            "docker",
            "exec",
            "--user",
            "0:0",
            name,
            "sh",
            "-c",
            PRIVILEGED_DOCKER_CGROUP_SETUP_SCRIPT,
        ],
    )
    if err is not None:
        raise RuntimeError(
            f"prepare privileged sandbox cgroup: {err}: {_utf8(out).strip()}"
        )


PreparePrivilegedDockerCgroup = prepare_privileged_docker_cgroup


async def wait_docker_workspace_ready(ctx: Any, name: str) -> BaseException | None:
    deadline = time.monotonic() + 20.0
    last_out = b""
    last_err: BaseException | None = None
    while True:
        last_out, last_err = await _run_combined(
            ctx, ["docker", "exec", name, "sh", "-lc", "cd /workspace && pwd"]
        )
        text = _utf8(last_out)
        if last_err is None and "/workspace" in text:
            return None
        if _ctx_cancelled(ctx):
            return _ctx_reason(ctx)
        if time.monotonic() > deadline:
            if last_err is None:
                last_err = RuntimeError(
                    f"unexpected pwd output {go_quote(text.strip())}"
                )
            return RuntimeError(
                f"docker workspace not ready: {last_err}: {text.strip()}"
            )
        await asyncio.sleep(0.2)


WaitDockerWorkspaceReady = wait_docker_workspace_ready


def docker_build_args(image: str, context_dir: str) -> list[str]:
    return ["build", "-t", image, context_dir]


dockerBuildArgs = docker_build_args


def _df_content(dockerfile: Any) -> str:
    if isinstance(dockerfile, dict):
        return str(dockerfile.get("content") or dockerfile.get("Content") or "")
    return str(getattr(dockerfile, "content", "") or "")


def _df_files(dockerfile: Any) -> dict[str, Any]:
    if isinstance(dockerfile, dict):
        files = dockerfile.get("files")
        if files is None:
            files = dockerfile.get("Files")
        return dict(files or {})
    files = getattr(dockerfile, "files", None)
    return dict(files or {})


def _df_id(dockerfile: Any) -> str:
    if isinstance(dockerfile, dict):
        return str(dockerfile.get("id") or dockerfile.get("ID") or "")
    return str(getattr(dockerfile, "id", "") or "")


def _df_name(dockerfile: Any) -> str:
    if isinstance(dockerfile, dict):
        return str(dockerfile.get("name") or dockerfile.get("Name") or "")
    return str(getattr(dockerfile, "name", "") or "")


def _df_with_content(dockerfile: Any, content: str) -> Any:
    if isinstance(dockerfile, dict):
        out = dict(dockerfile)
        key = "Content" if "Content" in out and "content" not in out else "content"
        out[key] = content
        return out
    out = copy.copy(dockerfile)
    with contextlib.suppress(Exception):
        out.content = content
    return out


def _coerce_dockerfile(dockerfile: Any) -> DockerfileDefinition:
    if isinstance(dockerfile, DockerfileDefinition):
        return dockerfile
    if dockerfile is None:
        return DockerfileDefinition()
    return DockerfileDefinition(
        id=_df_id(dockerfile),
        name=_df_name(dockerfile),
        content=_df_content(dockerfile),
        files=_df_files(dockerfile),
    )


def prepare_dockerfile_build_context(
    workspace: str, dockerfile: Any
) -> tuple[str, BaseException | None]:
    content = _df_content(dockerfile)
    if content.strip() == "":
        return "", RuntimeError("dockerfile content is empty")
    try:
        context_id = catalog_dir_name(_df_id(dockerfile))
    except Exception:
        context_id = "default"
    try:
        root = reset_control_directory(workspace, "docker", context_id)
    except Exception as exc:
        return "", exc
    try:
        write_managed_file(
            workspace, os.path.join(root, "Dockerfile"), content.encode("utf-8"), 0o600
        )
    except Exception as exc:
        return "", exc
    for name, data in _df_files(dockerfile).items():
        try:
            validate_relative_file_path(name)
        except Exception as exc:
            return "", RuntimeError(f"dockerfile file: {exc}")
        clean = name.replace("\\", "/")
        while clean.startswith("./"):
            clean = clean[2:]
        if os.path.basename(clean) == "Dockerfile" and os.path.dirname(
            from_slash(clean)
        ) in ("", "."):
            continue
        target = os.path.join(root, from_slash(clean))
        try:
            rel = os.path.relpath(target, root)
        except ValueError:
            return "", RuntimeError(f"invalid dockerfile file path {go_quote(name)}")
        if rel == ".." or rel.startswith(".." + os.sep):
            return "", RuntimeError(f"invalid dockerfile file path {go_quote(name)}")
        try:
            os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
        except OSError as exc:
            return "", exc
        try:
            payload = (
                data.encode("utf-8") if isinstance(data, str) else bytes(data)
            )
            write_managed_file(workspace, target, payload, 0o644)
        except Exception as exc:
            return "", exc
    return root, None


PrepareDockerfileBuildContext = prepare_dockerfile_build_context


async def ensure_docker_image(
    ctx: Any,
    workspace: str,
    dockerfile: Any,
    image: str,
    legacy_image: str = "",
) -> BaseException | None:
    if await docker_image_exists(ctx, image):
        return None
    unlock, lock_err = await lock_docker_image(ctx, image)
    if lock_err is not None:
        return lock_err
    try:
        if await docker_image_exists(ctx, image):
            return None
        # Retag an existing cache before using it so older engines sweeping
        # legacy names cannot remove the reference this sandbox is about to
        # create from. Keep the old tag available to engines and runners that
        # still use it.
        if legacy_image != "" and await docker_image_exists(ctx, legacy_image):
            _tag_out, tag_err = await _run_combined(
                ctx, ["docker", "tag", legacy_image, image]
            )
            if tag_err is None:
                return None
        context_dir, context_err = prepare_dockerfile_build_context(
            workspace, dockerfile
        )
        if context_err is not None:
            return context_err
        args = docker_build_args(image, context_dir)
        watch = docker_build_watch(dockerfile)
        watch.cancel_check = lambda: _ctx_cancelled(ctx)
        report = docker_build_progress_observer(ctx)
        build_env: dict[str, str] | None = None
        if report is not None:
            build_env = dict(os.environ)
            build_env["BUILDKIT_PROGRESS"] = "plain"
        build = procwatch.command_builder(_resolve_docker_executable(["docker", *args]), env=build_env)
        build_id = ""
        if report is not None:
            build_id = secrets.token_urlsafe(16)
            step = "启动构建"

            def emit(step_value: str = step, done: bool = False, failed: bool = False) -> None:
                report(
                    WorkspaceImageBuildProgress(
                        id=build_id, step=step_value, done=done, failed=failed
                    )
                )

            emit()

            def on_line(line: str) -> None:
                nonlocal step
                next_step = docker_build_step(line)
                if next_step != "" and next_step != step:
                    step = next_step
                    report(
                        WorkspaceImageBuildProgress(id=build_id, step=step)
                    )

            watch.on_line = on_line
        try:
            await procwatch.run(build, watch)
            build_err: BaseException | None = None
            tail = ""
        except Exception as exc:
            build_err = exc
            tail = getattr(exc, "tail", "") or ""
        if report is not None:
            report(
                WorkspaceImageBuildProgress(
                    id=build_id, done=True, failed=build_err is not None
                )
            )
        if build_err is not None:
            # Only the tail: a build killed after minutes of apt output used
            # to carry all of it in the error. Keep the cause so callers can
            # still classify a stall, timeout or deadline.
            error = RuntimeError(f"docker build: {build_err}: {tail}")
            error.__cause__ = build_err
            return error
        return None
    finally:
        if callable(unlock):
            with contextlib.suppress(Exception):
                unlock()


EnsureDockerImage = ensure_docker_image


def docker_build_watch(dockerfile: Any) -> procwatch.Options:
    name = _df_name(dockerfile).strip()
    if name == "":
        name = _df_id(dockerfile).strip()
    label = "构建沙箱镜像"
    if name != "":
        label += " " + name
    return procwatch.Options(
        stage="image",
        label=label,
        stall=procwatch.duration_env(DOCKER_BUILD_STALL_ENV, 0.0),
        stall_env=DOCKER_BUILD_STALL_ENV,
        timeout=procwatch.duration_env(DOCKER_BUILD_TIMEOUT_ENV, 0.0),
        timeout_env=DOCKER_BUILD_TIMEOUT_ENV,
    )


dockerBuildWatch = docker_build_watch

ISOLATED_DOCKERFILE_HEADER = (
    "FROM node:22-bookworm\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends "
)
ISOLATED_DOCKERFILE_PACKAGES = (
    "git openssh-client python3 ripgrep ca-certificates curl && "
    "rm -rf /var/lib/apt/lists/*\n"
)
ISOLATED_DOCKERFILE_BASE = ISOLATED_DOCKERFILE_HEADER + "gh " + ISOLATED_DOCKERFILE_PACKAGES
LEGACY_ISOLATED_DOCKERFILE_BASE = ISOLATED_DOCKERFILE_HEADER + ISOLATED_DOCKERFILE_PACKAGES
ISOLATED_DOCKERFILE_CLIS = (
    "RUN npm install -g @openai/codex @anthropic-ai/claude-code\n"
    "ARG CODEBUDDY_PACKAGE=@tencent-ai/codebuddy-code\n"
    'RUN if [ -n "$CODEBUDDY_PACKAGE" ]; then npm install -g "$CODEBUDDY_PACKAGE"; fi\n'
    "WORKDIR /workspace\n"
)
SEEDED_ISOLATED_DOCKERFILE_CLIS = (
    "RUN npm install -g @openai/codex @anthropic-ai/claude-code "
    "@tencent-ai/codebuddy-code\n"
    "WORKDIR /workspace\n"
)
ISOLATED_DOCKERFILE = ISOLATED_DOCKERFILE_BASE + ISOLATED_DOCKERFILE_CLIS

isolatedDockerfileHeader = ISOLATED_DOCKERFILE_HEADER
isolatedDockerfilePackages = ISOLATED_DOCKERFILE_PACKAGES
isolatedDockerfileBase = ISOLATED_DOCKERFILE_BASE
legacyIsolatedDockerfileBase = LEGACY_ISOLATED_DOCKERFILE_BASE
isolatedDockerfileCLIs = ISOLATED_DOCKERFILE_CLIS
seededIsolatedDockerfileCLIs = SEEDED_ISOLATED_DOCKERFILE_CLIS
IsolatedDockerfile = ISOLATED_DOCKERFILE


def is_built_in_isolated_dockerfile(dockerfile: Any) -> bool:
    if _df_files(dockerfile):
        return False
    content = _df_content(dockerfile)
    return content in (
        ISOLATED_DOCKERFILE,
        ISOLATED_DOCKERFILE_BASE + SEEDED_ISOLATED_DOCKERFILE_CLIS,
        LEGACY_ISOLATED_DOCKERFILE_BASE + ISOLATED_DOCKERFILE_CLIS,
        LEGACY_ISOLATED_DOCKERFILE_BASE + SEEDED_ISOLATED_DOCKERFILE_CLIS,
    )


IsBuiltInIsolatedDockerfile = is_built_in_isolated_dockerfile


def effective_isolated_dockerfile(dockerfile: Any) -> Any:
    if not is_built_in_isolated_dockerfile(dockerfile):
        return dockerfile
    if os.environ.get("AGENTFLOW_SKIP_CODEBUDDY_INSTALL") == "1":
        content = ISOLATED_DOCKERFILE.replace(
            "ARG CODEBUDDY_PACKAGE=@tencent-ai/codebuddy-code",
            "ARG CODEBUDDY_PACKAGE=",
            1,
        )
    else:
        content = _df_content(dockerfile).replace(
            LEGACY_ISOLATED_DOCKERFILE_BASE, ISOLATED_DOCKERFILE_BASE, 1
        )
    return _df_with_content(dockerfile, content)


EffectiveIsolatedDockerfile = effective_isolated_dockerfile


def isolated_runtime_image(dockerfile: Any) -> str:
    if not is_built_in_isolated_dockerfile(dockerfile):
        return ""
    return (os.environ.get("AGENTFLOW_ISOLATED_IMAGE") or "").strip()


IsolatedRuntimeImageForDockerfile = isolated_runtime_image


def isolated_runtime_image_env() -> str:
    return (os.environ.get("AGENTFLOW_ISOLATED_IMAGE") or "").strip()


IsolatedRuntimeImage = isolated_runtime_image_env


def dockerfile_reuses_runtime_image(content: str) -> bool:
    return is_built_in_isolated_dockerfile(DockerfileDefinition(content=content))


DockerfileReusesRuntimeImage = dockerfile_reuses_runtime_image


async def preloaded_runtime_image_missing(ctx: Any, dockerfile: Any) -> bool:
    image = isolated_runtime_image(dockerfile)
    return image != "" and not await docker_image_exists(ctx, image)


PreloadedRuntimeImageMissing = preloaded_runtime_image_missing


def runtime_image_missing_error(image: str) -> RuntimeError:
    return RuntimeError(
        f"isolated runtime image {go_quote(image)} is not available in the sandbox "
        "Docker daemon. 该镜像由 AGENTFLOW_ISOLATED_IMAGE 指定，需先在沙箱所在主机的 "
        "Docker 中 pull 或 load（./start.sh export-images / load-images）后再重试"
    )


RuntimeImageMissingError = runtime_image_missing_error


async def refresh_workspace_git_tools(ctx: Any, sandbox: Any) -> BaseException | None:
    s = unwrap_sandbox(sandbox)
    if not isinstance(s, DockerSandbox):
        return None
    return await s.refresh_git_tools(ctx)


RefreshWorkspaceGitTools = refresh_workspace_git_tools


async def create_docker(
    ctx: Any,
    id: str,
    workspace: str,
    profile: Any,
    requirements: Any = None,
    dockerfile: Any = None,
) -> tuple[DockerSandbox | None, BaseException | None]:
    if profile is None:
        from hhcortex.domain.models import SandboxProfile

        profile = SandboxProfile()
    if dockerfile is None:
        dockerfile = getattr(profile, "dockerfile", None)
    dockerfile = _coerce_dockerfile(dockerfile)
    if dockerfile.content.strip() == "":
        return None, RuntimeError("docker sandbox requires a dockerfile")
    setting: Any = None
    try:
        from .privileged_sandbox import _current_lookup

        setting = _current_lookup(ctx)
    except Exception:
        setting = None
    if bool(getattr(profile, "privileged", False)):
        try:
            from .privileged_sandbox import check_privileged_sandbox

            await check_privileged_sandbox(ctx, setting)
        except Exception as exc:
            return None, exc
    try:
        limits = read_docker_sandbox_limits(profile)
    except Exception as exc:
        return None, exc
    if requirements is None:
        requirements = SandboxRequirements()
    # Delay docker create until the first Exec so the bind-mount is taken
    # after prepareRepository has cloned into this directory. Creating the
    # container first, then letting git replace the workspace inode, is the
    # runc 126 "cwd outside mount namespace" failure.
    return (
        DockerSandbox(
            id=id,
            workspace=workspace,
            profile=profile,
            requirements=requirements,
            dockerfile=dockerfile,
            limits=limits,
            privileged_setting=setting,
            image_cache=new_docker_image_cache("", ""),
        ),
        None,
    )


CreateDocker = create_docker

dockerSandbox = DockerSandbox
sandboxDocker = DockerSandbox

__all__ = [
    "DOCKER_BUILD_STALL_ENV",
    "DOCKER_BUILD_TIMEOUT_ENV",
    "DOCKER_CLI_SHARED_PATH",
    "DOCKER_CLI_SHARED_PATH_SETUP",
    "DOCKER_INTERRUPT_TAIL_LINES",
    "DOCKER_MCP_CALL_LAUNCH",
    "DOCKER_SANDBOX_MOUNT_FORMAT",
    "DOCKER_SANDBOX_PREFIX",
    "DOCKER_START_RECREATE",
    "DOCKER_START_REFRESH_GIT_TOOLS",
    "DOCKER_START_REUSE",
    "DOCKER_TEARDOWN_TIMEOUT",
    "DOCKER_TEMP_IMAGE_PREFIX",
    "ISOLATED_DOCKERFILE",
    "LEGACY_DOCKER_SCRIPT_SUFFIX",
    "PRIVILEGED_DOCKER_CGROUP_SETUP_SCRIPT",
    "DockerSandbox",
    "DockerWorkspaceInspection",
    "IsolatedDockerfile",
    "IsolatedRuntimeImage",
    "RuntimeImageMissingError",
    "annotate_docker_exec_error",
    "collect_docker_sandbox_mounts",
    "create_docker",
    "docker_available",
    "docker_bind_matches_workspace",
    "docker_build_args",
    "docker_build_watch",
    "docker_container_name",
    "docker_gate_container_name",
    "docker_image_exists",
    "docker_interrupt_excerpt",
    "docker_network_isolated_run_args",
    "docker_process_argv",
    "docker_ready",
    "docker_sandboxes_under",
    "docker_workspace_exec_argv",
    "docker_workspace_has_active_execs",
    "dockerfile_reuses_runtime_image",
    "drop_ephemeral_docker_image",
    "drop_shell_login_flag",
    "effective_isolated_dockerfile",
    "ensure_docker_image",
    "ephemeral_docker_image",
    "inherits_platform_entrypoint",
    "inspect_docker_workspace",
    "is_built_in_isolated_dockerfile",
    "is_cwd_mount_failure",
    "is_docker_cwd_unsafe",
    "is_missing_docker_exec",
    "is_sandbox_interrupt",
    "isolated_runtime_image",
    "lock_docker_image",
    "looks_like_docker_exec_gone",
    "parse_docker_sandbox_mounts",
    "preloaded_runtime_image_missing",
    "prepare_dockerfile_build_context",
    "prepare_privileged_docker_cgroup",
    "refresh_workspace_git_tools",
    "remove_docker_container",
    "remove_docker_sandbox",
    "remove_docker_workspace_containers",
    "runtime_image_missing_error",
    "start_existing_docker_workspace",
    "temp_docker_image_name",
    "wait_docker_workspace_ready",
]