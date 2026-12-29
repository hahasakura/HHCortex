"""Native process sandboxes (macOS seatbelt, Linux bwrap) and helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.assets import resolve_sandbox_driver

from .core import (
    SESSION_GATEWAY_ENV,
    WORKSPACE_GIT_BINS_ENV,
    CallablePath,
    CommandSpec,
    Sandbox,
    SandboxRequirements,
    merge_environment_maps,
)
from .managed_files import go_quote, maybe_await
from .managed_files import to_slash as _to_slash

GOOS = "darwin" if sys.platform == "darwin" else ("windows" if os.name == "nt" else "linux")
runtimeGOOS = GOOS

ERR_PROCESS_NOT_STARTED = "process was not started"
errProcessNotStarted = ERR_PROCESS_NOT_STARTED


def _run_command(args: list[str], cwd: str | None = None, env: list[str] | None = None, timeout: float | None = None) -> int:
    """Run a command to completion and return its exit code (probe helper)."""
    env_map = None
    if env is not None:
        env_map = {}
        for item in env:
            key, sep, value = item.partition("=")
            if sep:
                env_map[key] = value
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            env=env_map,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return -1
    return proc.returncode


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


def append_environment(base: list[str] | tuple[str, ...], *overlays: dict[str, str] | None) -> list[str]:
    values: dict[str, str] = {}
    order: list[str] = []
    for item in base or []:
        key, sep, _ = str(item).partition("=")
        if not sep or key == "":
            continue
        if key not in values:
            order.append(key)
        values[key] = str(item)
    for overlay in overlays:
        if not overlay:
            continue
        for key in sorted(overlay.keys()):
            if key not in values:
                order.append(key)
            values[key] = f"{key}={overlay[key]}"
    return [values[key] for key in order]


appendEnvironment = append_environment


def controlled_base_environment(base: list[str] | tuple[str, ...]) -> list[str]:
    blocked = (
        "CODEBUDDY_API_KEY=",
        "CODEBUDDY_BASE_URL=",
        "OPENAI_API_KEY=",
        "CODEX_API_KEY=",
        "OPENAI_BASE_URL=",
        "ANTHROPIC_API_KEY=",
        "ANTHROPIC_AUTH_TOKEN=",
        "ANTHROPIC_BASE_URL=",
        "CLAUDE_CODE_OAUTH_TOKEN=",
        "CODEX_HOME=",
        "CLAUDE_CONFIG_DIR=",
        "CLAUDE_CODE_USE_BEDROCK=",
        "CLAUDE_CODE_USE_VERTEX=",
        "CLAUDE_CODE_USE_FOUNDRY=",
        "CODEBUDDY_INTERNET_ENVIRONMENT=",
        "AGENTFLOW_GIT_TOKEN=",
        "AGENTFLOW_PROJECT_CREDENTIAL_KEY=",
        "GH_TOKEN=",
        "GITHUB_TOKEN=",
        "AGENTFLOW_MCP_CONFIG=",
        "AGENTFLOW_BIN=",
        "GIT_CONFIG_COUNT=",
        "GIT_CONFIG_KEY_",
        "GIT_CONFIG_VALUE_",
        "GIT_ASKPASS=",
        "SSH_ASKPASS=",
        "SSH_AUTH_SOCK=",
        "GIT_SSH=",
        "GIT_SSH_COMMAND=",
        "GIT_SSH_VARIANT=",
        # A commit identity exported for the control plane process (common in
        # containers and CI) would override the requester's identity that
        # bindWorkspaceGitEnvironment installs as the Git system default.
        "GIT_AUTHOR_NAME=",
        "GIT_AUTHOR_EMAIL=",
        "GIT_COMMITTER_NAME=",
        "GIT_COMMITTER_EMAIL=",
    )
    filtered: list[str] = []
    for entry in base or []:
        if any(str(entry).startswith(prefix) for prefix in blocked):
            continue
        filtered.append(str(entry))
    return filtered


controlledBaseEnvironment = controlled_base_environment


def upsert_env(env: list[str], key: str, value: str) -> list[str]:
    prefix = key + "="
    out: list[str] = []
    found = False
    for kv in env:
        if kv.startswith(prefix):
            if not found:
                out.append(prefix + value)
                found = True
            continue
        out.append(kv)
    if not found:
        out.append(prefix + value)
    return out


def lookup_env_slice(env: list[str], key: str) -> str:
    prefix = key + "="
    for entry in env or []:
        if str(entry).startswith(prefix):
            return str(entry)[len(prefix) :]
    return ""


lookupEnvSlice = lookup_env_slice


def _go_user_home_dir() -> str:
    if os.name == "nt":
        value = os.environ.get("USERPROFILE", "")
        if value:
            return value
        drive = os.environ.get("HOMEDRIVE", "")
        path = os.environ.get("HOMEPATH", "")
        if drive or path:
            return drive + path
        raise RuntimeError("USERPROFILE is not defined")
    value = os.environ.get("HOME", "")
    if value:
        return value
    raise RuntimeError("$HOME is not defined")


def _runner_login_protected(command: CommandSpec) -> list[str]:
    login = getattr(command, "runner_login", None)
    if login is None:
        return []
    if isinstance(login, dict):
        protected = login.get("protected") or []
    else:
        protected = getattr(login, "protected", None)
        if protected is None:
            protected = []
    return [str(item) for item in protected]


class ProcessSandbox(Sandbox):
    def __init__(
        self,
        id: str = "",
        workspace: str = "",
        driver: str = "",
        profile: Any = None,
        requirements: SandboxRequirements | None = None,
        binary: str = "",
    ) -> None:
        self._id = id
        self._workspace = workspace
        self.driver_name = driver
        self.profile = profile
        self.requirements = requirements if requirements is not None else SandboxRequirements()
        self.binary = binary

    def id(self) -> str:
        return self._id

    @property
    def workspace(self) -> CallablePath:
        return CallablePath(self._workspace)

    @property
    def workspace_path(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return self.driver_name

    def isolation_env(self) -> dict[str, str]:
        env = getattr(self.profile, "environment", None)
        return dict(env) if env else {}

    IsolationEnv = isolation_env

    def git_discovery_ceiling(self) -> str:
        ceiling = os.path.dirname(self._workspace)
        conversation = str(getattr(self.requirements, "conversation_root", "") or "").strip()
        if conversation != "":
            ceiling += os.pathsep + os.path.dirname(conversation)
        return ceiling

    gitDiscoveryCeiling = git_discovery_ceiling
    GitDiscoveryCeiling = git_discovery_ceiling

    async def close(self, ctx: Any = None) -> BaseException | None:
        try:
            from .browser import stop_host_browsers

            result = stop_host_browsers(self._workspace)
            await maybe_await(result)
        except Exception:
            pass
        return None

    async def exec(self, ctx: Any, command: CommandSpec, sink: Any = None) -> tuple[str, BaseException | None]:
        from .project_credentials import sandbox_command_environment

        if command.network_isolated:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: 网络隔离命令执行需要非特权 Docker 沙箱")
        try:
            command = sandbox_command_environment(ctx, command, getattr(self.profile, "environment", None))
        except Exception as exc:
            return "", RuntimeError(f"{ERR_PROCESS_NOT_STARTED}: {exc}")
        try:
            from .agent_cli_opencode import prepare_native_open_code_command

            command = await maybe_await(
                prepare_native_open_code_command(
                    ctx, self, self._workspace, command, getattr(self.profile, "environment", None)
                )
            )
        except Exception:
            pass
        from .process import run_command

        cmd, err = self.command(
            ctx, command, controlled_base_environment([f"{key}={value}" for key, value in os.environ.items()])
        )
        if err is not None:
            return "", err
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
        argv = [str(item) for item in command.argv]
        if self.driver_name == "seatbelt":
            profile, err = seatbelt_profile_command(self._workspace, self.requirements)
            if err is not None:
                return None, err
            if getattr(command, "runner_login", None) is not None:
                for path in _runner_login_protected(command):
                    for variant in seatbelt_path_variants(path):
                        profile += f"\n(deny file-read* file-write* (subpath {go_quote(variant)}))\n"
            full_argv = [self.binary, "-p", profile, *argv]
        elif self.driver_name == "bwrap":
            args, err = bwrap_args_command(self._workspace, self.requirements)
            if err is not None:
                return None, err
            args = bwrap_private_binds(
                args,
                list(getattr(command, "private_binds", None) or []),
                str(getattr(command, "managed_cli_install", "") or ""),
            )
            args, err = bwrap_git_tools(args, dict(getattr(command, "environment", None) or {}))
            if err is not None:
                return None, err
            if getattr(command, "runner_login", None) is not None:
                masks = list(args[:-1])
                for path in _runner_login_protected(command):
                    try:
                        os.stat(path)
                    except OSError:
                        continue
                    if os.path.isdir(path):
                        masks.extend(["--tmpfs", path, "--remount-ro", path])
                    else:
                        masks.extend(["--ro-bind", "/dev/null", path])
                args = [*masks, "--"]
            if command.working_dir:
                args = bwrap_chdir(args, command.working_dir)
            full_argv = [self.binary, *args, *argv]
        else:
            return None, RuntimeError(f"unsupported process sandbox {go_quote(self.driver_name)}")

        env_base = base if base is not None else controlled_base_environment(
            [f"{key}={value}" for key, value in os.environ.items()]
        )
        env = append_environment(
            env_base,
            getattr(self.profile, "environment", None) or {},
            getattr(command, "environment", None) or {},
            getattr(command, "project_credential_env", None) or {},
        )
        env = upsert_env(env, "GIT_CEILING_DIRECTORIES", self.git_discovery_ceiling())
        cwd = self._workspace
        if command.working_dir:
            env = upsert_env(env, "PWD", command.working_dir)
            if self.driver_name != "bwrap":
                cwd = command.working_dir
        if self.driver_name == "seatbelt":
            env = upsert_env(env, "TMPDIR", preferred_seatbelt_temp())
        elif self.driver_name == "bwrap":
            for key in ("TMPDIR", "TMP", "TEMP"):
                env = upsert_env(env, key, "/tmp")
        host = process_docker_host(env)
        if host != "":
            env = upsert_env(env, "DOCKER_HOST", host)
        cmd = {
            "argv": full_argv,
            "env": env,
            "cwd": cwd,
            "stdin": command.stdin,
            "own_process_group": bool(command.own_process_group),
            "ctx": ctx,
        }
        _ = maybe_await
        return cmd, None


processSandbox = ProcessSandbox


def create_seatbelt(
    id: str,
    workspace: str,
    profile: Any,
    requirements: SandboxRequirements,
) -> tuple[Sandbox | None, BaseException | None]:
    return create_process_sandbox(
        "seatbelt", "darwin", "macOS", "sandbox-exec", id, workspace, profile, requirements
    )


def create_bwrap(
    id: str,
    workspace: str,
    profile: Any,
    requirements: SandboxRequirements,
) -> tuple[Sandbox | None, BaseException | None]:
    return create_process_sandbox("bwrap", "linux", "Linux", "bwrap", id, workspace, profile, requirements)


CreateSeatbelt = create_seatbelt
CreateBwrap = create_bwrap
createSeatbelt = create_seatbelt
createBwrap = create_bwrap


class _NativeProbeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.binary = ""
        self.expires = 0.0
        self.available = False


native_sandbox_probe = _NativeProbeState()
nativeSandboxProbe = native_sandbox_probe


def NativeSandboxAvailable(driver: str) -> bool:
    try:
        driver = resolve_sandbox_driver(driver, GOOS)
    except Exception:
        return False
    binary = ""
    if driver == "seatbelt":
        binary, err = process_sandbox_binary("seatbelt", "darwin", "macOS", "sandbox-exec")
    elif driver == "bwrap":
        binary, err = process_sandbox_binary("bwrap", "linux", "Linux", "bwrap")
    else:
        return False
    if err is not None:
        return False
    state = native_sandbox_probe
    with state.lock:
        if state.binary != binary or time.time() > state.expires:
            state.binary = binary
            state.available = probe_native_sandbox(driver, binary)
            state.expires = time.time() + 30.0
        return state.available


native_sandbox_available = NativeSandboxAvailable
nativeSandboxAvailable = NativeSandboxAvailable


def probe_native_sandbox(driver: str, binary: str) -> bool:
    try:
        workspace = tempfile.mkdtemp(prefix="hhcortex-native-probe-")
    except OSError:
        return False
    try:
        sandbox = ProcessSandbox(workspace=workspace, driver=driver, binary=binary)
        cmd, err = sandbox.command(None, CommandSpec(argv=["/usr/bin/true"], own_process_group=True), None)
        if err is not None or cmd is None:
            return False
        return _run_command(
            [str(item) for item in cmd["argv"]],
            cwd=cmd.get("cwd"),
            env=[str(item) for item in cmd.get("env") or []],
            timeout=2.0,
        ) == 0
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


probeNativeSandbox = probe_native_sandbox


def create_process_sandbox(
    driver: str,
    required_os: str,
    os_name: str,
    binary_name: str,
    id: str,
    workspace: str,
    profile: Any,
    requirements: SandboxRequirements,
) -> tuple[Sandbox | None, BaseException | None]:
    binary, err = process_sandbox_binary(driver, required_os, os_name, binary_name)
    if err is not None:
        return None, err
    return (
        ProcessSandbox(
            id=id,
            workspace=workspace,
            driver=driver,
            profile=profile,
            requirements=requirements,
            binary=binary,
        ),
        None,
    )


createProcessSandbox = create_process_sandbox


def process_sandbox_binary(
    driver: str,
    required_os: str,
    os_name: str,
    binary_name: str,
) -> tuple[str, BaseException | None]:
    if GOOS != required_os:
        return "", RuntimeError(f"{driver} sandbox requires {os_name}")
    binary = shutil.which(binary_name)
    if binary is None:
        return "", RuntimeError(f"{driver} sandbox unavailable: exec: {go_quote(binary_name)}: executable file not found in $PATH")
    return binary, None


processSandboxBinary = process_sandbox_binary


def process_docker_host(env: list[str]) -> str:
    if lookup_env_slice(env, "DOCKER_HOST").strip() != "" or lookup_env_slice(env, "DOCKER_CONFIG").strip() != "":
        return ""
    try:
        host_home = _go_user_home_dir()
    except Exception:
        return ""
    if host_home.strip() == "":
        return ""
    child_home = lookup_env_slice(env, "HOME").strip()
    if child_home == "" or child_home == host_home:
        return ""
    docker_dir = os.path.join(host_home, ".docker")
    context_name = lookup_env_slice(env, "DOCKER_CONTEXT").strip()
    if context_name == "":
        try:
            with open(os.path.join(docker_dir, "config.json"), encoding="utf-8") as handle:
                cfg = json.load(handle)
        except (OSError, ValueError):
            return ""
        if not isinstance(cfg, dict):
            return ""
        context_name = str(cfg.get("currentContext") or "").strip()
    if context_name == "" or context_name == "default":
        return ""
    digest = hashlib.sha256(context_name.encode("utf-8")).hexdigest()
    meta_path = os.path.join(docker_dir, "contexts", "meta", digest, "meta.json")
    try:
        with open(meta_path, encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        return ""
    if not isinstance(meta, dict):
        return ""
    endpoints = meta.get("Endpoints")
    if not isinstance(endpoints, dict):
        return ""
    docker = endpoints.get("docker")
    if not isinstance(docker, dict):
        return ""
    return str(docker.get("Host") or "").strip()


processDockerHost = process_docker_host


def seatbelt_writable_temps() -> list[str]:
    seen: set[str] = set()
    paths: list[str] = []
    candidates = ["/private/tmp"]
    if GOOS == "darwin":
        candidates.append("/private/var/folders")
    candidates.append(tempfile.gettempdir())
    for candidate in candidates:
        try:
            candidate = os.path.realpath(candidate)
        except OSError:
            pass
        try:
            candidate = os.path.abspath(candidate)
        except OSError:
            pass
        candidate = os.path.normpath(candidate)
        root = os.path.sep
        if candidate not in (".", root) and candidate not in seen:
            seen.add(candidate)
            paths.append(candidate)
    return paths


seatbeltWritableTemps = seatbelt_writable_temps


def preferred_seatbelt_temp() -> str:
    paths = seatbelt_writable_temps()
    if len(paths) > 1:
        return paths[-1]
    if len(paths) == 1:
        return paths[0]
    return "/private/tmp"


preferredSeatbeltTemp = preferred_seatbelt_temp


@dataclass
class ResolvedCLIState:
    path: str = ""
    files: list[str] = field(default_factory=list)


resolvedCLIState = ResolvedCLIState


def agent_state_directories(requirements: SandboxRequirements) -> tuple[list[ResolvedCLIState] | None, BaseException | None]:
    states = list(getattr(requirements, "cli_states", None) or [])
    if not states:
        return None, None
    try:
        home = _go_user_home_dir()
    except Exception as exc:
        return None, RuntimeError(str(exc))
    result: list[ResolvedCLIState] = []
    seen: set[str] = set()
    for state in states:
        if isinstance(state, dict):
            directory = state.get("directory") or state.get("Directory") or ""
            files = state.get("files") or state.get("Files") or []
        else:
            directory = getattr(state, "directory", None) or getattr(state, "Directory", "") or ""
            files = getattr(state, "files", None) or getattr(state, "Files", None) or []
        name = str(directory).strip()
        if name == "" or name in seen:
            continue
        seen.add(name)
        result.append(ResolvedCLIState(path=os.path.join(home, name), files=[str(item) for item in files]))
    return result, None


agentStateDirectories = agent_state_directories


def agent_state_directory_requirements(requirements: SandboxRequirements) -> tuple[str, BaseException | None]:
    directories, err = agent_state_directories(requirements)
    if err is not None or not directories:
        return "", err
    return directories[0].path, None


agentStateDirectoryRequirements = agent_state_directory_requirements


def _conversation_guard_paths(conversation: str) -> tuple[list[str], list[str], BaseException | None]:
    try:
        from .conversation_sandbox import conversation_guard_paths

        parents, files = conversation_guard_paths(conversation)
        return list(parents), list(files), None
    except Exception as exc:
        return [], [], RuntimeError(str(exc))


def seatbelt_profile_command(workspace: str, requirements: SandboxRequirements) -> tuple[str, BaseException | None]:
    root = os.path.abspath(workspace)
    parts: list[str] = []
    parts.append("(version 1)\n")
    parts.append("(allow default)\n")
    # A broad write denial plus a narrower workspace allowance keeps the host
    # immutable while retaining the normal coding-agent workflow.
    parts.append("(deny file-write*)\n")
    for variant in seatbelt_path_variants(root):
        parts.append(f"(allow file-write* (subpath {go_quote(variant)}))\n")
    for temp in seatbelt_writable_temps():
        parts.append(f"(allow file-write* (subpath {go_quote(temp)}))\n")
    state_dirs, err = agent_state_directories(requirements)
    if err is not None:
        return "", err
    for state in state_dirs or []:
        for variant in seatbelt_path_variants(state.path):
            parts.append(f"(allow file-write* (subpath {go_quote(variant)}))\n")
    conversation = str(getattr(requirements, "conversation_root", "") or "").strip()
    if conversation != "":
        conversation = os.path.abspath(conversation)
        for variant in seatbelt_path_variants(os.path.join(conversation, "home")):
            parts.append(f"(allow file-write* (subpath {go_quote(variant)}))\n")
    parts.append('(allow file-write* (literal "/dev/null"))\n')
    if conversation != "":
        # Seatbelt evaluates rules last-match-wins: place guard file and parent
        # denials after all subpath allowances (including conversation home and
        # temp directories) so approval hooks cannot be overwritten or renamed.
        parents, files, guard_err = _conversation_guard_paths(conversation)
        if guard_err is not None:
            return "", guard_err
        for guarded in [*parents, *files]:
            for variant in seatbelt_path_variants(guarded):
                parts.append(f"(deny file-write* (literal {go_quote(variant)}))\n")
    # The cache is private to the host side even when a sandbox has access
    # to the host's temporary directory.
    parts.append('(deny file-read* file-write* (regex #"^(/private)?/tmp/[.]hhcortex-repository-cache-[0-9]+(/|$)"))\n')
    git_tools, git_err = _native_git_tools_root()
    if git_err is None:
        for path in seatbelt_path_variants(git_tools):
            parts.append(f"(deny file-write* (subpath {go_quote(path)}))\n")
    return "".join(parts), None


seatbeltProfileCommand = seatbelt_profile_command


def seatbelt_path_variants(path: str) -> list[str]:
    absolute = os.path.abspath(path)
    if not absolute.strip():
        return []
    variants = [absolute]
    resolved = seatbelt_resolve_path(absolute)
    if resolved != "" and resolved != absolute:
        variants.append(resolved)
    return variants


seatbeltPathVariants = seatbelt_path_variants


def seatbelt_resolve_path(abs_path: str) -> str:
    try:
        return os.path.realpath(abs_path)
    except OSError:
        pass
    # Resolve symlinked ancestors (e.g. /var -> /private/var or /tmp -> /private/tmp)
    # even when the target file does not yet exist.
    cur = abs_path
    tail: list[str] = []
    while True:
        parent = os.path.dirname(cur)
        if parent == cur:
            return abs_path
        tail.append(os.path.basename(cur))
        cur = parent
        try:
            if os.path.exists(cur):
                resolved = os.path.realpath(cur)
                for name in reversed(tail):
                    resolved = os.path.join(resolved, name)
                return resolved
        except OSError:
            pass


seatbeltResolvePath = seatbelt_resolve_path

# bunFSMountPoint is the virtual root Bun-compiled CLIs (Claude Code,
# CodeBuddy) resolve their embedded files under. A variable for tests.
bun_fs_mount_point = "/$bunfs"
bunFSMountPoint = bun_fs_mount_point


def ensure_bun_fs_mount_point() -> bool:
    """Make sure bwrap can mount a private tmpfs at bun_fs_mount_point."""
    point = bun_fs_mount_point
    if not point:
        return False
    try:
        info = os.stat(point)
        return info is not None and os.path.isdir(point)
    except OSError:
        pass
    try:
        os.mkdir(point, 0o755)
    except FileExistsError:
        pass
    except OSError:
        return False
    return True


ensureBunFSMountPoint = ensure_bun_fs_mount_point


def bwrap_private_binds(args: list[str], binds: list[str], managed_install: str) -> list[str]:
    if (not binds and managed_install == "") or not args or args[-1] != "--":
        return args
    out = list(args[:-1])
    for directory in binds:
        out.extend(["--bind", directory, directory])
    if managed_install != "":
        out.extend(["--ro-bind", managed_install, managed_install])
    out.append("--")
    return out


bwrapPrivateBinds = bwrap_private_binds


def _fallback_user_cache_dir() -> str:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or ""
        if base:
            return base
        raise RuntimeError("neither LOCALAPPDATA nor APPDATA is defined")
    if sys.platform == "darwin":
        home = os.environ.get("HOME", "")
        if home:
            return os.path.join(home, "Library", "Caches")
        raise RuntimeError("$HOME is not defined")
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    if xdg:
        return xdg
    home = os.environ.get("HOME", "")
    if home:
        return os.path.join(home, ".cache")
    raise RuntimeError("$XDG_CACHE_HOME and $HOME are not defined")


def _native_git_tools_root() -> tuple[str, BaseException | None]:
    try:
        from .git_workspace_tools import native_git_tools_root

        return native_git_tools_root(), None
    except Exception:
        try:
            return os.path.join(_fallback_user_cache_dir(), "HHCortex", "git-helpers"), None
        except Exception as exc:
            return "", RuntimeError(f"locate native Git helper cache: {exc}")


def _ensure_native_git_tools_root(root: str) -> BaseException | None:
    try:
        from .git_workspace_tools import ensure_native_git_tools_root

        ensure_native_git_tools_root(root)
        return None
    except Exception as exc:
        try:
            os.makedirs(os.path.dirname(root), mode=0o700, exist_ok=True)
            try:
                os.mkdir(root, 0o755)
            except FileExistsError:
                pass
            return None
        except OSError:
            return RuntimeError(str(exc))


def bwrap_git_tools(args: list[str], environment: dict[str, str]) -> tuple[list[str], BaseException | None]:
    raw_bins = environment.get(WORKSPACE_GIT_BINS_ENV, "") if environment else ""
    if isinstance(raw_bins, (list, tuple)):
        bins = [str(item) for item in raw_bins if str(item) != ""]
    else:
        sep = os.pathsep
        bins = [item for item in str(raw_bins or "").split(sep) if item != ""]
    bound = bool(bins) and bool(environment.get(SESSION_GATEWAY_ENV, ""))
    cache, err = _native_git_tools_root()
    if err is not None:
        if bound:
            return [], err
        return args, None
    try:
        info = os.stat(cache)
        missing = False
        is_dir = os.path.isdir(cache)
    except FileNotFoundError:
        missing = True
        info = None
        is_dir = False
    except OSError as stat_err:
        if not bound:
            return args, None
        return [], RuntimeError(f"locate Git helper directory: {stat_err}")
    if missing:
        # Reserve the empty mount point before Sandbox startup so a later
        # Git-bound command cannot make a new cache visible via the host root.
        _ensure_native_git_tools_root(cache)
        try:
            info = os.stat(cache)
            is_dir = os.path.isdir(cache)
            stat_err: BaseException | None = None
        except OSError as stat_exc:
            info = None
            is_dir = False
            stat_err = stat_exc
    else:
        stat_err = None
    if stat_err is not None or not is_dir:
        if not bound:
            return args, None
        if stat_err is not None:
            return [], RuntimeError(f"locate Git helper directory: {stat_err}")
        return [], RuntimeError(f"Git helper path is not a directory: {cache}")
    # The host root is already visible read-only. Mask the Git cache even
    # for commands without Git bindings, then expose only the selected tools.
    out = [*args[:-1], "--tmpfs", cache]
    if bound:
        tools = os.path.dirname(bins[-1])
        try:
            rel = os.path.relpath(tools, cache)
            sep = os.sep
            runner, sep_found, installation = rel.partition(sep)
        except ValueError:
            return [], RuntimeError(f"invalid Git tools directory: {tools}")
        if (
            not sep_found
            or not runner.startswith("runner-")
            or (installation != "credential" and not installation.startswith("git-"))
            or sep in installation
        ):
            return [], RuntimeError(f"invalid Git tools directory: {tools}")
        out.extend(["--ro-bind", tools, tools])
    out.extend(["--remount-ro", cache, "--"])
    _ = info
    return out, None


bwrapGitTools = bwrap_git_tools


def bwrap_chdir(args: list[str], directory: str) -> list[str]:
    out = list(args)
    for index in range(len(out) - 1):
        if out[index] == "--chdir":
            out[index + 1] = directory
            return out
    return out


bwrapChdir = bwrap_chdir


def bwrap_args_command(workspace: str, requirements: SandboxRequirements) -> tuple[list[str], BaseException | None]:
    root = os.path.abspath(workspace)
    args = [
        "--die-with-parent",
        "--new-session",
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--ro-bind",
        "/",
        "/",
        # The private /tmp comes before the workspace bind, or it would hide a
        # workspace under the host /tmp.
        "--tmpfs",
        "/tmp",
        "--bind",
        root,
        root,
        "--chdir",
        root,
        "--proc",
        "/proc",
        "--dev-bind",
        "/dev",
        "/dev",
    ]
    conversation = str(getattr(requirements, "conversation_root", "") or "")
    if conversation != "":
        # Same layout as the Docker workspace: the native CLI keeps its HOME
        # and cwd (<root>/ws, here the run workspace) across both modes.
        args.extend(
            [
                "--bind",
                os.path.join(conversation, "home"),
                os.path.join(conversation, "home"),
                "--bind",
                root,
                os.path.join(conversation, "ws"),
            ]
        )
        # The private /tmp can hide generated attachments under a conversation root.
        attachments = os.path.join(conversation, "attachments")
        args.extend(["--ro-bind-try", attachments, attachments])
        # The approval hooks stay read-only, as in the Docker workspace.
        parents, files, err = _conversation_guard_paths(conversation)
        if err is not None:
            return [], err
        for directory in parents:
            args.extend(["--bind", directory, directory])
        for file_path in files:
            args.extend(["--ro-bind", file_path, file_path])
    if bool(getattr(requirements, "bun_fs", False)) and ensure_bun_fs_mount_point():
        args.extend(["--tmpfs", bun_fs_mount_point])
    state_dirs, err = agent_state_directories(requirements)
    if err is not None:
        return [], err
    for state in state_dirs or []:
        try:
            info = os.stat(state.path)
            exists = True
        except FileNotFoundError:
            exists = False
            info = None
        except OSError as stat_err:
            return [], stat_err
        if exists and info is not None and os.path.isdir(state.path):
            args.extend(["--bind", state.path, state.path])
    args.append("--")
    return args, None


bwrapArgsCommand = bwrap_args_command


def docker_agent_state_mount_requirements(requirements: SandboxRequirements) -> tuple[list[str], BaseException | None]:
    state_dirs, err = agent_state_directories(requirements)
    if err is not None or not state_dirs:
        return [], err
    args: list[str] = []
    for state in state_dirs:
        try:
            info = os.stat(state.path)
        except FileNotFoundError:
            continue
        except OSError as stat_err:
            return [], stat_err
        if not os.path.isdir(state.path):
            return [], RuntimeError(f"Agent CLI state path is not a directory: {state.path}")
        target = _to_slash(os.path.join("/root", os.path.basename(state.path)))
        args.extend(["--mount", "type=bind,src=" + state.path + ",dst=" + target])
        for name in state.files:
            state_file = os.path.join(os.path.dirname(state.path), name)
            try:
                file_info = os.stat(state_file)
            except FileNotFoundError:
                continue
            except OSError as file_err:
                return [], file_err
            if file_info is not None and not os.path.isfile(state_file):
                return [], RuntimeError(f"Agent CLI state path is not a regular file: {state_file}")
            args.extend(["--mount", "type=bind,src=" + state_file + ",dst=/root/" + name])
        _ = info
    return args, None


dockerAgentStateMountRequirements = docker_agent_state_mount_requirements

_ = (merge_environment_maps, _ctx_cancelled)

__all__ = [
    "GOOS",
    "NativeSandboxAvailable",
    "ProcessSandbox",
    "ResolvedCLIState",
    "agentStateDirectories",
    "agentStateDirectoryRequirements",
    "agent_state_directories",
    "agent_state_directory_requirements",
    "appendEnvironment",
    "append_environment",
    "bwrapArgsCommand",
    "bwrapChdir",
    "bwrapGitTools",
    "bwrapPrivateBinds",
    "bwrap_args_command",
    "bwrap_chdir",
    "bwrap_git_tools",
    "bwrap_private_binds",
    "controlledBaseEnvironment",
    "controlled_base_environment",
    "createBwrap",
    "createProcessSandbox",
    "createSeatbelt",
    "create_bwrap",
    "create_process_sandbox",
    "create_seatbelt",
    "dockerAgentStateMountRequirements",
    "docker_agent_state_mount_requirements",
    "ensureBunFSMountPoint",
    "ensure_bun_fs_mount_point",
    "lookupEnvSlice",
    "lookup_env_slice",
    "nativeSandboxAvailable",
    "preferredSeatbeltTemp",
    "preferred_seatbelt_temp",
    "probeNativeSandbox",
    "probe_native_sandbox",
    "processDockerHost",
    "processSandbox",
    "processSandboxBinary",
    "process_docker_host",
    "process_sandbox_binary",
    "seatbeltPathVariants",
    "seatbeltProfileCommand",
    "seatbeltResolvePath",
    "seatbeltWritableTemps",
    "seatbelt_path_variants",
    "seatbelt_profile_command",
    "seatbelt_resolve_path",
    "seatbelt_writable_temps",
    "upsert_env",
]