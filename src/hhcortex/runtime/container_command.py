"""Container command factory.

Routes every ``docker`` CLI invocation in the runtime to the executable named by
``AGENTFLOW_CONTAINER_COMMAND``.  When the command is the Kubernetes adapter
(``agentflow-kubernetes``) the same argv is executed by the adapter, which
translates the supported Docker CLI subset into Kubernetes API calls.  The
choice is controlled by the operator only; nothing in a user request, workspace
variable or sandbox profile may select the executable.

System default: inside a Kubernetes cluster (``KUBERNETES_SERVICE_HOST`` set)
Docker is disabled by default and the runtime uses ``agentflow-kubernetes``;
outside a cluster the Docker CLI remains the default for local development.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

ENV_CONTAINER_COMMAND = "AGENTFLOW_CONTAINER_COMMAND"
ENV_CONTAINER_BACKEND = "AGENTFLOW_CONTAINER_BACKEND"
ENV_REQUIRE_CONTAINER_SANDBOX = "AGENTFLOW_REQUIRE_CONTAINER_SANDBOX"

BACKEND_DOCKER = "docker"
BACKEND_KUBERNETES = "kubernetes"

_KUBERNETES_COMMAND_BASENAMES = frozenset({"agentflow-kubernetes"})
_DOCKER_COMMAND_BASENAMES = frozenset({"docker"})

_ready_lock = threading.Lock()
_ready_cache: dict[str, tuple[float, bool]] = {}
_READY_TTL_SECONDS = 60.0


def _basename_without_exe(command: str) -> str:
    base = os.path.basename((command or "").strip().replace("\\", "/"))
    lowered = base.lower()
    lowered = lowered.removesuffix(".exe")
    return lowered


def configured_command() -> str:
    """Return the configured container command, or ``""`` when unset."""
    return (os.environ.get(ENV_CONTAINER_COMMAND) or "").strip()


def _in_cluster() -> bool:
    return bool((os.environ.get("KUBERNETES_SERVICE_HOST") or "").strip())


def container_backend() -> str:
    """Return ``"docker"`` or ``"kubernetes"``.

    Precedence: ``AGENTFLOW_CONTAINER_COMMAND`` basename > explicit
    ``AGENTFLOW_CONTAINER_BACKEND`` > cluster default (Kubernetes inside a
    cluster, Docker outside).  Raises ``RuntimeError`` for an unknown command
    basename or backend value instead of silently falling back to Docker.
    """
    configured = configured_command()
    if configured != "":
        base = _basename_without_exe(configured)
        if base in _KUBERNETES_COMMAND_BASENAMES:
            return BACKEND_KUBERNETES
        if base in _DOCKER_COMMAND_BASENAMES:
            return BACKEND_DOCKER
        raise RuntimeError(
            f"unsupported {ENV_CONTAINER_COMMAND} basename {base!r}: expected docker or agentflow-kubernetes"
        )
    explicit = (os.environ.get(ENV_CONTAINER_BACKEND) or "").strip().lower()
    if explicit in (BACKEND_DOCKER, BACKEND_KUBERNETES):
        return explicit
    if explicit != "":
        raise RuntimeError(
            f"unsupported {ENV_CONTAINER_BACKEND} value {explicit!r}: expected docker or kubernetes"
        )
    if _in_cluster():
        return BACKEND_KUBERNETES
    return BACKEND_DOCKER


def require_container_sandbox() -> bool:
    """Whether strict container sandbox enforcement is active.

    Explicit ``AGENTFLOW_REQUIRE_CONTAINER_SANDBOX`` wins; otherwise the
    Kubernetes runtime enables it by default (Docker is off by default).
    """
    raw = (os.environ.get(ENV_REQUIRE_CONTAINER_SANDBOX) or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    try:
        return container_backend() == BACKEND_KUBERNETES
    except RuntimeError:
        return False


def _resolve_configured_executable(configured: str) -> str:
    if os.sep in configured or (os.altsep and os.altsep in configured):
        candidate = configured
    else:
        candidate = shutil.which(configured) or ""
    if candidate == "" or not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
        raise RuntimeError(
            f"{ENV_CONTAINER_COMMAND} executable not found or not executable: {configured!r}"
        )
    return candidate


def container_executable() -> str:
    """Return the executable used to run container commands."""
    configured = configured_command()
    if configured != "":
        return _resolve_configured_executable(configured)
    if container_backend() == BACKEND_KUBERNETES:
        return shutil.which("agentflow-kubernetes") or "agentflow-kubernetes"
    return shutil.which("docker") or "docker"


def resolve_container_argv(argv: list[str]) -> list[str]:
    """Rewrite ``argv[0] == "docker"`` to the configured container command."""
    resolved = list(argv or [])
    if not resolved:
        return resolved
    if resolved[0] != "docker":
        return resolved
    try:
        resolved[0] = container_executable()
    except RuntimeError:
        # Keep the misconfigured command name so the caller fails with the
        # original executable error instead of silently using Docker.
        resolved[0] = configured_command() or resolved[0]
    return resolved


def restore_container_argv(argv: list[str], executable: str) -> list[str]:
    """Restore ``argv[0]`` to ``"docker"`` when it equals the resolved command.

    Process helpers sometimes resolve ``argv[0]`` before handing the argv to
    subsystems that expect the logical ``docker`` name.
    """
    out = list(argv or [])
    if out and executable and out[0] == executable:
        out[0] = "docker"
    return out


def container_available() -> bool:
    """Whether the configured container command executable exists."""
    try:
        executable = container_executable()
    except RuntimeError:
        return False
    if os.sep in executable or (os.altsep and os.altsep in executable):
        return os.path.isfile(executable) and os.access(executable, os.X_OK)
    return shutil.which(executable) is not None


def _executable_ready(executable: str) -> bool:
    if os.sep in executable or (os.altsep and os.altsep in executable):
        return os.path.isfile(executable) and os.access(executable, os.X_OK)
    return shutil.which(executable) is not None


def container_ready(timeout: float = 3.0) -> bool:
    """Probe the configured container backend and cache the result for 60s.

    Docker needs the daemon ``version`` probe. The Kubernetes adapter is a
    local Python CLI whose startup is expensive (seconds under CPU pressure),
    so readiness only verifies that its executable is present; actual cluster
    API failures surface when a sandbox operation is attempted.
    """
    try:
        backend = container_backend()
        executable = container_executable()
    except RuntimeError:
        return False
    key = backend + "\x00" + executable
    now = time.monotonic()
    with _ready_lock:
        cached = _ready_cache.get(key)
        if cached is not None and now - cached[0] < _READY_TTL_SECONDS:
            return cached[1]
    ok = False
    if backend == BACKEND_KUBERNETES:
        ok = _executable_ready(executable)
    else:
        try:
            completed = subprocess.run(
                [executable, "version", "--format", "{{.Server.Version}}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            ok = completed.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
    with _ready_lock:
        _ready_cache[key] = (time.monotonic(), ok)
    return ok


def reset_caches() -> None:
    """Test helper: clear the readiness cache."""
    with _ready_lock:
        _ready_cache.clear()


__all__ = [
    "BACKEND_DOCKER",
    "BACKEND_KUBERNETES",
    "ENV_CONTAINER_BACKEND",
    "ENV_CONTAINER_COMMAND",
    "ENV_REQUIRE_CONTAINER_SANDBOX",
    "configured_command",
    "container_available",
    "container_backend",
    "container_executable",
    "container_ready",
    "require_container_sandbox",
    "reset_caches",
    "resolve_container_argv",
    "restore_container_argv",
]
