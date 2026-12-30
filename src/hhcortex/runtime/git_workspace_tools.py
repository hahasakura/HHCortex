"""Read-only Git helper and CLI shim installation for workspaces."""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from typing import Any

from .command_binding import DOCKER_GIT_TOOLS_MOUNT
from .managed_files import maybe_await, write_managed_file
from .sandbox_docker_orphans import unwrap_sandbox
from .sandbox_environment import shell_single_quote

ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING = (
    "此 Docker 容器缺少 Git 凭据只读挂载，请在当前任务和终端结束后重新打开工作区"
)

errDockerGitToolsMountMissing = ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING

# Take a private snapshot even when the installed distribution uses links.
# Prefer the executable from libexec when available, including on macOS where
# the command on PATH may be the developer tools launcher. Docker images
# without Git publish an empty distribution.
COPY_GIT_DISTRIBUTION = r"""git="${2:-}"
if [ -z "$git" ]; then git=$(command -v git) || exit 0; fi
execpath="${3:-}"
if [ -z "$execpath" ]; then execpath=$("$git" --exec-path); fi
mkdir "$1/exec"
cp -aL "$execpath/." "$1/exec/"
if [ -x "$execpath/git" ]; then git="$execpath/git"; fi
cp -pL "$git" "$1/git"
cp -pL "$execpath/git-remote-http" "$1/git-remote-http"""

copyGitDistribution = COPY_GIT_DISTRIBUTION


def _geteuid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if callable(getter) else 0


def _getegid() -> int:
    getter = getattr(os, "getegid", None)
    return int(getter()) if callable(getter) else 0


def _user_cache_dir() -> str:
    """Return the per-user cache directory."""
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


def native_git_tools_root() -> str:
    try:
        cache = _user_cache_dir()
    except Exception as exc:
        raise RuntimeError(f"locate native Git helper cache: {exc}") from exc
    return os.path.join(cache, "HHCortex", "git-helpers")


def ensure_runner_git_dir(directory: str) -> None:
    try:
        os.mkdir(directory, 0o755)
    except FileExistsError:
        pass
    except OSError:
        raise
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"Git helper directory must be owned by the Runner: {directory}")
    if os.name == "nt":
        return
    if stat.S_IMODE(info.st_mode) & 0o022 != 0:
        raise RuntimeError(f"Git helper directory must be owned by the Runner: {directory}")
    if hasattr(os, "geteuid") and info.st_uid != _geteuid():
        raise RuntimeError(f"Git helper directory must be owned by the Runner: {directory}")


def ensure_native_git_tools_root(root: str) -> None:
    os.makedirs(os.path.dirname(root), mode=0o700, exist_ok=True)
    ensure_runner_git_dir(root)


def docker_git_tools_directory(workspace: str, name: str) -> str:
    absolute = os.path.abspath(workspace)
    key = hashlib.sha256((absolute + "\n" + name).encode("utf-8", errors="replace")).hexdigest()[:32]
    return os.path.join(os.path.dirname(absolute), ".hhcortex-git-helpers", key)


def ensure_docker_git_tools_directory(root: str) -> None:
    ensure_runner_git_dir(os.path.dirname(root))
    ensure_runner_git_dir(root)


def _is_docker_sandbox_obj(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    name = type(sandbox).__name__.lower()
    if "dockersandbox" in name:
        return True
    driver = getattr(sandbox, "driver", None)
    if callable(driver):
        try:
            return str(driver() or "").strip().lower() == "docker"
        except Exception:
            return False
    if isinstance(driver, str):
        return driver.strip().lower() == "docker"
    return False


def _executable_path() -> str:
    path = sys.executable or (sys.argv[0] if sys.argv else "")
    if not path:
        raise RuntimeError("executable path unavailable")
    return os.path.abspath(path)


def _render_shim(helper: str, command: str) -> str:
    return "#!/bin/sh\nexec " + shell_single_quote(helper) + " " + command + ' "$@"\n'


def write_workspace_git_shim(root: str, rel: str, helper: str, command: str) -> None:
    script = _render_shim(helper, command)
    write_managed_file(root, os.path.join(root, rel), script.encode("utf-8"), 0o755)


async def install_workspace_git_helper(ctx: Any, sandbox: Any, root: str) -> None:
    from . import mcp_call

    bin_dir = os.path.join(root, "bin")
    ensure_runner_git_dir(bin_dir)
    await mcp_call._install_mcp_call_helper_for_sandbox(
        ctx, sandbox, root, os.path.join(bin_dir, "agentflow-helper")
    )


async def _run_combined(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    from .container_command import resolve_container_argv

    args = resolve_container_argv(list(args))
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as exc:
        return b"", exc
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


async def _capture_output(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    from .container_command import resolve_container_argv

    args = resolve_container_argv(list(args))
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return b"", exc
    out, _err = await proc.communicate()
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


async def prepare_workspace_git_tools(
    ctx: Any, sandbox: Any, workspace: str, plain_http: bool
) -> tuple[str, str]:
    """Prepare helper binaries and shims; returns (guest/host root, http-bin)."""
    docker = unwrap_sandbox(sandbox)
    host = ""
    root = ""
    if docker is not None and _is_docker_sandbox_obj(docker) and hasattr(docker, "name"):
        docker_workspace = getattr(docker, "workspace", "")
        if isinstance(docker_workspace, str) and docker_workspace != "":
            workspace = docker_workspace
        host = docker_git_tools_directory(workspace, str(getattr(docker, "name", "")))
        ensure_docker_git_tools_directory(host)
        root = DOCKER_GIT_TOOLS_MOUNT
    else:
        host = native_git_tools_root()
        ensure_native_git_tools_root(host)
        self_path = _executable_path()
        info = os.stat(self_path)
        key = hashlib.sha256(
            f"{self_path}\n{info.st_size}\n{info.st_mtime_ns}".encode()
        ).hexdigest()[:32]
        host = os.path.join(host, "runner-" + key)
        ensure_runner_git_dir(host)
        git = ""
        if plain_http:
            git = shutil.which("git") or ""
            plain_http = git != ""
        try:
            host = await prepare_native_git_distribution(ctx, host, git)
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
        root = host
    await install_workspace_git_helper(ctx, sandbox, host)
    helper = os.path.join(root, "bin", "agentflow-helper")
    for name in ("gh", "glab"):
        write_workspace_git_shim(host, os.path.join("bin", name), helper, "cli-shim " + name)
        _ = name
    http_bin = ""
    if plain_http:
        ensure_runner_git_dir(os.path.join(host, "http-bin"))
        write_workspace_git_shim(host, os.path.join("http-bin", "git"), helper, "git-workspace")
        http_bin = os.path.join(root, "http-bin")
    return root, http_bin


async def _publish_git_distribution(
    path: str, install: Callable[[str], Any]
) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISDIR(info.st_mode):
            return
        raise RuntimeError(f"Git distribution is not a directory: {path}")
    parent = os.path.dirname(path)
    stage = tempfile.mkdtemp(prefix="stage-", dir=parent)
    try:
        result = install(stage)
        await maybe_await(result)
        os.chmod(stage, 0o755)
        try:
            os.rename(stage, path)
        except OSError:
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode):
                raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


async def prepare_native_git_distribution(ctx: Any, root: str, git: str) -> str:
    if git == "":
        directory = os.path.join(root, "credential")
        ensure_runner_git_dir(directory)
        return directory
    output, err = await _capture_output(ctx, [git, "--exec-path"])
    if err is not None:
        raise RuntimeError(f"read installed Git helper path: {err}")
    try:
        installed = os.path.abspath(output.decode("utf-8", errors="replace").strip())
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    info = os.stat(installed)
    git_info = os.stat(git)
    key = hashlib.sha256(
        f"{git}\n{installed}\n{info.st_mtime_ns}\n{git_info.st_mtime_ns}".encode()
    ).hexdigest()[:32]
    directory = os.path.join(root, "git-" + key)
    ensure_runner_git_dir(directory)
    distribution = os.path.join(directory, "distribution")

    async def install(stage: str) -> None:
        out, install_err = await _run_combined(
            ctx, ["sh", "-ec", COPY_GIT_DISTRIBUTION, "hhcortex-git-install", stage, git, installed]
        )
        if install_err is not None:
            text = out.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"copy installed Git helpers: {install_err}: {text}")
        write_workspace_git_shim(
            stage, os.path.join("exec", "git-remote-http"),
            os.path.join(directory, "bin", "agentflow-helper"), "git-remote-http",
        )

    await _publish_git_distribution(distribution, install)
    return directory


async def prepare_docker_git_tools(ctx: Any, root: str, container: str) -> None:
    out, err = await _capture_output(
        ctx, ["docker", "inspect", "--type", "container", "--format", "{{.Image}}", container]
    )
    if err is not None:
        raise RuntimeError(f"inspect sandbox Git image: {err}")
    image_id = out.decode("utf-8", errors="replace").strip()
    if not image_id.startswith("sha256:"):
        raise RuntimeError("could not identify the sandbox Git image")
    await prepare_docker_git_distribution(ctx, root, image_id)


async def prepare_docker_git_distribution(ctx: Any, root: str, image_id: str) -> None:
    key = hashlib.sha256(image_id.encode("utf-8", errors="replace")).hexdigest()[:32]
    name = "image-" + key

    async def install(stage: str) -> None:
        args = [
            "run", "--rm", "--network", "none", "--read-only", "--cap-drop=ALL",
            "--security-opt", "no-new-privileges",
            "--user", f"{_geteuid()}:{_getegid()}",
            "--mount", "type=bind,src=" + stage + ",dst=/git-install",
            "--entrypoint", "sh", image_id, "-ec", COPY_GIT_DISTRIBUTION, "hhcortex-git-install",
            "/git-install",
        ]
        out, run_err = await _run_combined(ctx, ["docker", *args])
        if run_err is not None:
            text = out.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"copy Git helpers from sandbox image: {run_err}: {text}")
        try:
            os.stat(os.path.join(stage, "git"))
        except FileNotFoundError:
            return
        write_workspace_git_shim(
            stage, os.path.join("exec", "git-remote-http"),
            DOCKER_GIT_TOOLS_MOUNT + "/bin/agentflow-helper", "git-remote-http",
        )

    await _publish_git_distribution(os.path.join(root, name), install)
    random_text = secrets.token_urlsafe(13).replace("-", "A").replace("_", "B")[:13]
    link = os.path.join(root, "distribution-" + random_text)
    try:
        os.symlink(name, link)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        os.rename(link, os.path.join(root, "distribution"))
    finally:
        try:
            os.unlink(link)
        except OSError:
            pass


async def refresh_workspace_git_tools(ctx: Any, sandbox: Any) -> None:
    """Revalidate or recreate a Docker workspace that lacks the Git mount."""
    s = unwrap_sandbox(sandbox)
    if s is None or not _is_docker_sandbox_obj(s):
        return
    for name in ("refresh_git_tools", "refreshGitTools", "refresh"):
        method = getattr(s, name, None)
        if callable(method):
            result = method(ctx)
            await maybe_await(result)
            return
    return


RefreshWorkspaceGitTools = refresh_workspace_git_tools
prepareWorkspaceGitTools = prepare_workspace_git_tools
publishGitDistribution = _publish_git_distribution
writeWorkspaceGitShim = write_workspace_git_shim
installWorkspaceGitHelper = install_workspace_git_helper
prepareNativeGitDistribution = prepare_native_git_distribution
prepareDockerGitTools = prepare_docker_git_tools
prepareDockerGitDistribution = prepare_docker_git_distribution

__all__ = [
    "COPY_GIT_DISTRIBUTION",
    "DOCKER_GIT_TOOLS_MOUNT",
    "ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING",
    "RefreshWorkspaceGitTools",
    "docker_git_tools_directory",
    "ensure_docker_git_tools_directory",
    "ensure_native_git_tools_root",
    "ensure_runner_git_dir",
    "errDockerGitToolsMountMissing",
    "install_workspace_git_helper",
    "native_git_tools_root",
    "prepare_docker_git_distribution",
    "prepare_docker_git_tools",
    "prepare_native_git_distribution",
    "prepare_workspace_git_tools",
    "refresh_workspace_git_tools",
    "write_workspace_git_shim",
]

