"""Runner daemon: registration, heartbeats, claim loop and task execution.

The daemon is async: the long-lived
``run`` coroutine registers the machine, starts the heartbeat/control/rescan
loops, long-polls the server for tasks (claim loop) and dispatches each claimed
task concurrently up to the effective concurrency limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from hhcortex.domain.constants import (
    PreviewReady,
    PreviewSkipped,
    RunnerResultReportError,
    RunnerTaskActionAlignBaseline,
    RunnerTaskActionArchivePreview,
    RunnerTaskActionCleanupRun,
    RunnerTaskActionIntegrate,
    RunnerTaskActionPullWorkBranch,
    RunnerTaskActionPushWorkBranch,
    RunnerTaskFailed,
    RunnerTaskSuccess,
    RunnerVersionRunLimitConcurrency,
    RunRecoveryNone,
    RuntimeAuthLocal,
    RuntimeAuthPersonal,
    RuntimeStatusDisabled,
    SandboxDriverDocker,
    SandboxDriverNative,
)
from hhcortex.domain.models import (
    AgentAssetBundle,
    RepositoryContext,
    RunnerHeartbeat,
    RunnerInvocation,
    RunnerRepository,
    RunnerRuntime,
    RunnerTask,
    RunnerTaskEvent,
    RunnerTaskOutputs,
)

from . import (
    align,
    control,
    conversation,
    detect,
    git_http,
    integrate,
    maintenance,
    managed_cli,
    outputs,
    preview_archive,
    repository_cache,
    repository_checkout,
    run_sandbox,
    task_lease,
    update,
    work_branch,
    workspace,
    workspace_edit_gate,
    workspace_preparation,
    workspace_preview_service,
    workspace_roots,
)
from . import (
    client as client_module,
)
from . import (
    exec as exec_module,
)
from .client import (
    CancelContext,
    ClaimRequest,
    Client,
    CompleteRequest,
    HeartbeatResponse,
    RegisterRequest,
    RunnerHTTPError,
    TaskLeaseLost,
    Unauthorized,
    ctx_cancelled,
    wait_context,
)

log = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL = 30.0
DEFAULT_LONG_POLL_TIMEOUT = 35.0
MAX_CONCURRENCY = 32
MAX_ARTIFACT_UPLOAD_BYTES = 1 << 20
maxArtifactUploadBytes = MAX_ARTIFACT_UPLOAD_BYTES
RUNNER_STATE_FILE_MODE = 0o700

_ERR_UPDATE_READY = "runner update ready"
_DISCONNECT_TIMEOUT = 5.0
_HEARTBEAT_TIMEOUT = 20.0
_HEARTBEAT_MAX_BACKOFF = 30.0
_CLAIM_WAIT_EXTRA = 15.0
_HEARTBEAT_PERSIST_REFRESH = 7 * 24 * 3600.0
_SESSION_MIN_VALID_MARGIN = 5 * 60.0
_COMPLETE_TIMEOUT = 30.0
_FAILURE_REPORT_TIMEOUT = 10.0
_CLOSE_SANDBOXES_TIMEOUT = 30.0
_RETRY_BACKOFF = 3.0
_NO_PROVIDER_BACKOFF = 10.0
_CAPACITY_BACKOFF = 0.5
_REREGISTER_BACKOFF = 5.0
_RESCAN_INTERVAL = 5 * 60.0

# Re-exported constants other runner modules reference.
leaseRenewInterval = exec_module.LEASE_RENEW_INTERVAL
controlFallbackInterval = exec_module.CONTROL_FALLBACK_INTERVAL
runSandboxIdleTTL = run_sandbox.RUN_SANDBOX_IDLE_TTL


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class UpdateReadyError(RuntimeError):
    """Sentinel raised when an automatic update is ready and the daemon must exit."""

    def __init__(self, message: str = _ERR_UPDATE_READY) -> None:
        super().__init__(message)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return other == _ERR_UPDATE_READY
        return super().__eq__(other)

    def __hash__(self) -> int:
        return hash(_ERR_UPDATE_READY)


ERR_UPDATE_READY = UpdateReadyError()
ErrUpdateReady = UpdateReadyError
_update_ready_error = ERR_UPDATE_READY


def _is_update_ready(err: BaseException | None) -> bool:
    if err is None:
        return False
    if isinstance(err, UpdateReadyError):
        return True
    return str(err) == _ERR_UPDATE_READY


# ---------------------------------------------------------------------------
# Configuration and persisted state
# ---------------------------------------------------------------------------


@dataclass
class Config:
    server_url: str = ""
    bootstrap_token: str = ""
    state_path: str = ""
    name: str = ""
    labels: list[str] = field(default_factory=list)
    max_concurrency: int = 1
    default_workspace_root: str = ""
    heartbeat_interval: float = 0.0
    long_poll_timeout: float = 0.0
    disable_auto_update: bool = False
    disable_run_sandbox_reuse: bool = False
    extra_binaries: dict[str, str] = field(default_factory=dict)
    managed_cli_root: str = ""

    @property
    def ServerURL(self) -> str:
        return self.server_url

    @ServerURL.setter
    def ServerURL(self, value: str) -> None:
        self.server_url = value

    @property
    def BootstrapToken(self) -> str:
        return self.bootstrap_token

    @BootstrapToken.setter
    def BootstrapToken(self, value: str) -> None:
        self.bootstrap_token = value

    @property
    def StatePath(self) -> str:
        return self.state_path

    @StatePath.setter
    def StatePath(self, value: str) -> None:
        self.state_path = value

    @property
    def MaxConcurrency(self) -> int:
        return self.max_concurrency

    @MaxConcurrency.setter
    def MaxConcurrency(self, value: int) -> None:
        self.max_concurrency = value

    @property
    def HeartbeatInterval(self) -> float:
        return self.heartbeat_interval

    @HeartbeatInterval.setter
    def HeartbeatInterval(self, value: float) -> None:
        self.heartbeat_interval = value

    @property
    def LongPollTimeout(self) -> float:
        return self.long_poll_timeout

    @LongPollTimeout.setter
    def LongPollTimeout(self, value: float) -> None:
        self.long_poll_timeout = value

    @property
    def DefaultWorkspaceRoot(self) -> str:
        return self.default_workspace_root

    @DefaultWorkspaceRoot.setter
    def DefaultWorkspaceRoot(self, value: str) -> None:
        self.default_workspace_root = value

    @property
    def DisableAutoUpdate(self) -> bool:
        return self.disable_auto_update

    @DisableAutoUpdate.setter
    def DisableAutoUpdate(self, value: bool) -> None:
        self.disable_auto_update = value

    @property
    def DisableRunSandboxReuse(self) -> bool:
        return self.disable_run_sandbox_reuse

    @DisableRunSandboxReuse.setter
    def DisableRunSandboxReuse(self, value: bool) -> None:
        self.disable_run_sandbox_reuse = value

    @property
    def ExtraBinaries(self) -> dict[str, str]:
        return self.extra_binaries

    @ExtraBinaries.setter
    def ExtraBinaries(self, value: dict[str, str]) -> None:
        self.extra_binaries = value

    @property
    def ManagedCLIRoot(self) -> str:
        return self.managed_cli_root

    @ManagedCLIRoot.setter
    def ManagedCLIRoot(self, value: str) -> None:
        self.managed_cli_root = value

    @classmethod
    def from_object(cls, cfg: Any) -> Config:
        """Best-effort adapter for ``cli.agentflow_runner.RunnerConfig`` and similar objects."""
        if isinstance(cfg, Config):
            return copy.copy(cfg)

        def pick(*names: str, default: Any = None) -> Any:
            for name in names:
                if hasattr(cfg, name):
                    value = getattr(cfg, name)
                    if value is not None:
                        return value
            return default

        return cls(
            server_url=str(pick("server_url", "ServerURL", default="") or ""),
            bootstrap_token=str(pick("bootstrap_token", "BootstrapToken", default="") or ""),
            state_path=str(pick("state_path", "StatePath", default="") or ""),
            name=str(pick("name", "Name", default="") or ""),
            labels=list(pick("labels", "Labels", default=[]) or []),
            max_concurrency=int(pick("max_concurrency", "MaxConcurrency", default=0) or 0),
            default_workspace_root=str(
                pick("default_workspace_root", "DefaultWorkspaceRoot", default="") or ""
            ),
            heartbeat_interval=float(pick("heartbeat_interval", "HeartbeatInterval", default=0.0) or 0.0),
            long_poll_timeout=float(pick("long_poll_timeout", "LongPollTimeout", default=0.0) or 0.0),
            disable_auto_update=bool(pick("disable_auto_update", "DisableAutoUpdate", default=False)),
            disable_run_sandbox_reuse=bool(
                pick("disable_run_sandbox_reuse", "DisableRunSandboxReuse", default=False)
            ),
            extra_binaries=dict(pick("extra_binaries", "ExtraBinaries", default={}) or {}),
            managed_cli_root=str(pick("managed_cli_root", "ManagedCLIRoot", default="") or ""),
        )


def _as_utc(value: dt.datetime | str | None) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        parsed = client_module._parse_time(value)
        return parsed
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or (value.year <= 1 and value.month == 1)


def _go_time_rfc3339(value: dt.datetime | None) -> str:
    if _is_zero_time(value):
        return "0001-01-01T00:00:00Z"
    assert value is not None
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


@dataclass
class DaemonState:
    runner_id: str = ""
    server_url: str = ""
    session_token: str = ""
    expires_at: dt.datetime | None = None

    def usable(self, now: dt.datetime | None = None) -> bool:
        if not self.runner_id or not self.session_token:
            return False
        expires = _as_utc(self.expires_at)
        if _is_zero_time(expires):
            return True
        assert expires is not None
        current = now or dt.datetime.now(dt.UTC)
        return expires > current + dt.timedelta(seconds=_SESSION_MIN_VALID_MARGIN)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"runnerId": self.runner_id}
        if self.server_url:
            out["serverUrl"] = self.server_url
        out["sessionToken"] = self.session_token
        out["expiresAt"] = _go_time_rfc3339(_as_utc(self.expires_at))
        return out

    @classmethod
    def from_wire(cls, data: Any) -> DaemonState:
        if not isinstance(data, dict):
            raise TypeError("runner state must be a JSON object")
        try:
            return cls(
                runner_id=str(data.get("runnerId") or ""),
                server_url=str(data.get("serverUrl") or ""),
                session_token=str(data.get("sessionToken") or ""),
                expires_at=_as_utc(data.get("expiresAt")),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"runner state decode: {exc}") from exc

    @property
    def RunnerID(self) -> str:
        return self.runner_id

    @RunnerID.setter
    def RunnerID(self, value: str) -> None:
        self.runner_id = value

    @property
    def SessionToken(self) -> str:
        return self.session_token

    @SessionToken.setter
    def SessionToken(self, value: str) -> None:
        self.session_token = value

    @property
    def ServerURL(self) -> str:
        return self.server_url

    @ServerURL.setter
    def ServerURL(self, value: str) -> None:
        self.server_url = value

    @property
    def ExpiresAt(self) -> dt.datetime | None:
        return self.expires_at

    @ExpiresAt.setter
    def ExpiresAt(self, value: dt.datetime | None) -> None:
        self.expires_at = value


def trim_trailing_slash(value: str) -> str:
    return (value or "").rstrip("/")


trimTrailingSlash = trim_trailing_slash


def default_state_path() -> str:
    home = os.path.expanduser("~")
    return os.path.join(home, ".agentflow-runner", "state.json")


DefaultStatePath = default_state_path
defaultStatePath = default_state_path


def write_runner_state_file(path: str, raw: bytes) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=RUNNER_STATE_FILE_MODE, exist_ok=True)
    tmp, name = _create_temp_state(dir=directory, prefix=".state-")
    try:
        tmp.write(raw)
        tmp.flush()
        with contextlib.suppress(OSError):
            os.fsync(tmp.fileno())
        tmp.close()
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(Exception):
            tmp.close()
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def _create_temp_state(*, dir: str, prefix: str) -> tuple[Any, str]:
    import tempfile

    fd, name = tempfile.mkstemp(prefix=prefix, dir=dir)
    return os.fdopen(fd, "wb"), name


writeRunnerStateFile = write_runner_state_file


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def workspace_contains_path(workspace: str, candidate: str) -> bool:
    """Return whether a candidate lies within or equals the workspace."""
    try:
        root = os.path.abspath(workspace)
        path = os.path.abspath(candidate)
    except (OSError, ValueError, TypeError):
        return False
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return False
    return rel != ".." and not rel.startswith(".." + os.sep)


workspaceContainsPath = workspace_contains_path


def docker_object_gone(output: str, err: BaseException | None) -> bool:
    """Return whether a container or image vanished between ps and inspect/rm."""
    if err is None:
        return False
    msg = (str(output or "") + "\n" + str(err)).casefold()
    return "no such object" in msg or "no such container" in msg or "container not found" in msg


dockerObjectGone = docker_object_gone


def _looks_like_gone_message(text: str) -> bool:
    lowered = (text or "").casefold()
    return "no such object" in lowered or "no such container" in lowered or "container not found" in lowered


def _run_docker(args: list[str], *, ctx: Any = None) -> tuple[bytes, BaseException | None]:
    del ctx
    from hhcortex.runtime.container_command import resolve_container_argv

    try:
        argv = resolve_container_argv(["docker", *args])
        proc = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, RuntimeError) as exc:
        return b"", exc
    out = proc.stdout or b""
    err_out = proc.stderr or b""
    if proc.returncode != 0:
        return out, RuntimeError(err_out.decode("utf-8", errors="replace").strip() or f"exit status {proc.returncode}")
    return out, None


def _docker_lookpath(ctx: Any = None) -> tuple[str, bool]:
    del ctx
    from hhcortex.runtime.container_command import container_available, container_executable

    if not container_available():
        return "", False
    try:
        return container_executable(), True
    except RuntimeError:
        return "", False


def cleanup_docker_workspace(ctx: Any, workspace: str) -> None:
    """Clean up a Docker workspace through the Docker CLI."""
    if not _docker_lookpath(ctx)[1]:
        return
    out, err = _run_docker(["ps", "-aq", "--filter", "name=^/agentflow-rt-"], ctx=ctx)
    if err is not None:
        text = out.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"list containers: {err}: {text}")
    for cid in out.decode("utf-8", errors="replace").split():
        mount_out, mount_err = _run_docker(
            ["inspect", "-f", "{{range .Mounts}}{{println .Source}}{{end}}", cid], ctx=ctx
        )
        if mount_err is not None:
            text = mount_out.decode("utf-8", errors="replace")
            if docker_object_gone(text, mount_err):
                continue
            raise RuntimeError(
                f"inspect container {cid} mounts: {mount_err}: {text.strip()}"
            )
        belongs = any(
            workspace_contains_path(workspace, source)
            for source in mount_out.decode("utf-8", errors="replace").split()
        )
        if not belongs:
            continue
        image_out, _ = _run_docker(["inspect", "-f", "{{.Config.Image}}", cid], ctx=ctx)
        image = image_out.decode("utf-8", errors="replace").strip()
        remove_out, remove_err = _run_docker(["rm", "-f", cid], ctx=ctx)
        if remove_err is not None:
            text = remove_out.decode("utf-8", errors="replace")
            if docker_object_gone(text, remove_err):
                continue
            raise RuntimeError(f"remove container {cid}: {remove_err}: {text.strip()}")
        if image.startswith("agentflow-tmp-rt-"):
            _run_docker(["rmi", "-f", image], ctx=ctx)


cleanupDockerWorkspace = cleanup_docker_workspace


def write_runner_human_context(workspace: str, context: str) -> None:
    context_text = (context or "").strip()
    if not context_text:
        return
    path = os.path.join(workspace, "human-context.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("# 人工补充上下文\n\n" + context_text + "\n")


writeRunnerHumanContext = write_runner_human_context


def safe_runner_repo_dir(directory: str) -> str:
    raw = (directory or "").strip()
    if not raw:
        return ""
    normalized = os.path.normpath(raw.replace("/", os.sep))
    if normalized in (".", "..") or os.path.isabs(normalized) or normalized.startswith(".." + os.sep):
        return ""
    return normalized


safeRunnerRepoDir = safe_runner_repo_dir


def runner_task_sandbox_driver(task: RunnerTask) -> str:
    sandbox = getattr(task, "sandbox", None)
    if sandbox is None:
        return "local"
    profile = getattr(sandbox, "profile", None)
    driver = str(getattr(profile, "driver", "") or "").strip() if profile is not None else ""
    return driver or "local"


runnerTaskSandboxDriver = runner_task_sandbox_driver


def resolve_command_path(argv: list[str]) -> list[str]:
    if not argv or not argv[0]:
        return argv
    if os.sep in argv[0] or (os.altsep and os.altsep in argv[0]):
        return argv
    resolved = shutil.which(argv[0])
    if resolved:
        argv = list(argv)
        argv[0] = resolved
    return argv


resolveCommandPath = resolve_command_path


def clone_output(out: bytes | str, token: str) -> str:
    from hhcortex.gitwork import redact

    text = out.decode("utf-8", errors="replace") if isinstance(out, (bytes, bytearray)) else str(out or "")
    detail = redact(text.strip(), token or "")
    if len(detail) > 300:
        detail = detail[-300:]
    return detail


cloneOutput = clone_output


def runner_clone_watch(repo: RunnerRepository) -> Any:
    from hhcortex.gitwork import CLONE_STALL_ENV, CLONE_TIMEOUT_ENV
    from hhcortex.procwatch import Options, duration_env

    name = (getattr(repo, "name", "") or "").strip()
    if not name:
        clone_url = (getattr(repo, "clone_url", "") or "").strip()
        base = os.path.basename(clone_url.replace("\\", "/").rstrip("/"))
        base = base.removesuffix(".git")
        name = base

    def redact(line: str) -> str:
        from hhcortex.gitwork import redact as do_redact

        return do_redact(line, getattr(repo, "git_token", "") or "")

    return Options(
        stage="clone",
        label="克隆仓库 " + name,
        stall=duration_env(CLONE_STALL_ENV, 5 * 60.0),
        stall_env=CLONE_STALL_ENV,
        timeout=duration_env(CLONE_TIMEOUT_ENV, 10 * 60.0),
        timeout_env=CLONE_TIMEOUT_ENV,
        redact=redact,
    )


runnerCloneWatch = runner_clone_watch


def skipped_repository_preview() -> Any:
    return exec_module.ExecResult(
        status=RunnerTaskSuccess, outputs=RunnerTaskOutputs(repository_preview=PreviewSkipped)
    )


skippedRepositoryPreview = skipped_repository_preview


def invocation_repositories(inv: RunnerInvocation | None) -> list[RunnerRepository]:
    if inv is None:
        return []
    repos = list(getattr(inv, "repositories", None) or [])
    legacy = getattr(inv, "repository", None)
    if not repos and legacy is not None:
        return [legacy]
    return repos


invocationRepositories = invocation_repositories


def invocation_repository_contexts(inv: RunnerInvocation | None) -> list[RepositoryContext]:
    if inv is None:
        return []
    out: list[RepositoryContext] = []
    for repo in invocation_repositories(inv):
        out.append(
            RepositoryContext(
                repository_id=getattr(repo, "repository_id", "") or "",
                name=getattr(repo, "name", "") or "",
                workspace_dir=getattr(repo, "dir", "") or "",
                clone_url=getattr(repo, "clone_url", "") or "",
                base_branch=getattr(repo, "ref", "") or "",
                work_branch=getattr(repo, "work_branch", "") or "",
                require_existing_work_branch=bool(getattr(repo, "require_existing_work_branch", False)),
                create_new_work_branch=bool(getattr(repo, "create_new_work_branch", False)),
            )
        )
    return out


invocationRepositoryContexts = invocation_repository_contexts


def collect_runner_invocation_artifacts(workspace: str, inv: RunnerInvocation | None) -> dict[str, str] | None:
    return _collect_runner_invocation_artifacts(workspace, inv)


def _collect_runner_invocation_artifacts(workspace: str, inv: RunnerInvocation | None) -> dict[str, str] | None:
    if inv is None:
        return None
    base = workspace
    directory = safe_runner_repo_dir(getattr(inv, "artifact_directory", "") or "")
    if directory:
        base = os.path.join(workspace, directory)
    artifacts: dict[str, str] = {}
    for contract in getattr(inv, "artifacts", None) or []:
        rel = (getattr(contract, "path", "") or "").strip()
        if not rel:
            continue
        target = os.path.join(base, rel.replace("/", os.sep))
        try:
            data = Path(target).read_bytes()
        except OSError:
            continue
        if len(data) > MAX_ARTIFACT_UPLOAD_BYTES:
            continue
        artifacts[getattr(contract, "name", "") or ""] = data.decode("utf-8", errors="replace")
    return artifacts or None


collectRunnerInvocationArtifacts = collect_runner_invocation_artifacts


def bind_sandbox_private_home(
    workspace: str, driver: str, provider: str, env: dict[str, str] | None
) -> dict[str, str]:
    home = os.path.join(workspace, ".agentflow", "private-home", provider)
    tmp = os.path.join(workspace, ".agentflow", "tmp", provider)
    os.makedirs(home, mode=0o700, exist_ok=True)
    os.makedirs(tmp, mode=0o700, exist_ok=True)
    out = dict(env or {})
    if (driver or "").casefold() == "docker":
        out["HOME"] = "/workspace/.agentflow/private-home/" + provider
        out["TMPDIR"] = "/workspace/.agentflow/tmp/" + provider
    else:
        out["HOME"] = home
        out["TMPDIR"] = tmp
    if provider == "codex":
        os.makedirs(os.path.join(home, ".codex"), mode=0o700, exist_ok=True)
        out["CODEX_HOME"] = out["HOME"].rstrip("/") + "/.codex"
    elif provider == "claude-code":
        os.makedirs(os.path.join(home, ".claude"), mode=0o700, exist_ok=True)
        out["CLAUDE_CONFIG_DIR"] = out["HOME"].rstrip("/") + "/.claude"
    return out


bindSandboxPrivateHome = bind_sandbox_private_home


def bind_invocation_credentials(
    inv: RunnerInvocation,
    bindings: list[Any],
    argv: list[str],
    workspace: str,
    docker: bool,
) -> tuple[list[str], dict[str, str]]:
    from hhcortex.runtime import claude_endpoint, codebuddy_credentials, command_binding
    from hhcortex.runtime.core import (
        BIND_CLAUDE_CODE,
        BIND_CODEBUDDY,
        BIND_CODEX,
        CodeBuddyCredential,
    )

    env: dict[str, str] = {}
    personal = getattr(inv, "credential_source", "") == RuntimeAuthPersonal
    out_argv = list(argv)
    for binding in bindings or []:
        if binding == BIND_CODEBUDDY:
            key = (getattr(inv, "code_buddy_api_key", "") or "").strip()
            if not key:
                raise RuntimeError("CodeBuddy 个人 API Key 未配置")
            cred = CodeBuddyCredential(
                api_key=key,
                base_url=getattr(inv, "code_buddy_base_url", "") or "",
                internet_environment=getattr(inv, "code_buddy_internet_environment", "") or "",
            )
            out_argv = _bind_codebuddy(out_argv, env, cred, workspace, docker)
        elif binding == BIND_CODEX:
            if not personal:
                continue
            key = (getattr(inv, "codex_api_key", "") or "").strip()
            if not key:
                raise RuntimeError("Codex 个人 API Key 未配置")
            env["CODEX_API_KEY"] = key
            out_argv = command_binding.codex_user_provider_argv(out_argv, getattr(inv, "codex_base_url", "") or "")
        elif binding == BIND_CLAUDE_CODE:
            if not personal:
                continue
            if not claude_endpoint.bind_claude_code_credential(
                env,
                getattr(inv, "claude_code_api_key", "") or "",
                getattr(inv, "claude_code_base_url", "") or "",
            ):
                raise RuntimeError("Claude Code 个人 API Key 未配置")
        else:
            continue
    _ = codebuddy_credentials
    return out_argv, env


bindInvocationCredentials = bind_invocation_credentials


def _bind_codebuddy(argv: list[str], env: dict[str, str], cred: Any, workspace: str, docker: bool) -> list[str]:
    from hhcortex.runtime import codebuddy_credentials

    binder = getattr(codebuddy_credentials, "bind_code_buddy_credential", None)
    if binder is None:
        env["CODEBUDDY_BASE_URL"] = cred.base_url
        if cred.internet_environment:
            env["CODEBUDDY_INTERNET_ENVIRONMENT"] = cred.internet_environment
        return argv
    try:
        result = binder(argv, env, cred, workspace, "", docker)
    except TypeError:
        result = binder(argv, env, cred, workspace, docker)
    if isinstance(result, tuple) and len(result) == 2:
        new_argv, _ = result
        return list(new_argv)
    return list(result or argv)


async def configure_repository_git_identity(
    ctx: Any, workspace: str, name: str, email: str
) -> None:
    from hhcortex.gitwork import C

    name = (name or "").strip()
    email = (email or "").strip()
    if not name or not email:
        return
    try:
        await C(ctx, workspace, "config", "--local", "user.name", name)
    except Exception as exc:
        raise RuntimeError(f"configure git user.name: {exc}") from exc
    try:
        await C(ctx, workspace, "config", "--local", "user.email", email)
    except Exception as exc:
        raise RuntimeError(f"configure git user.email: {exc}") from exc


configureRepositoryGitIdentity = configure_repository_git_identity


def _spawn(coro: Any) -> Any:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return None
    return loop.create_task(coro)


def repository_git_context(ctx: Any, repo: RunnerRepository) -> Any:
    from hhcortex.gitwork import ssh as git_ssh

    clone_url = getattr(repo, "clone_url", "") or ""
    if getattr(repo, "use_ssh", False):
        return git_ssh.with_ssh_remote(ctx, clone_url)
    from hhcortex.gitwork import with_http_remote

    return with_http_remote(ctx, clone_url)


repositoryGitContext = repository_git_context


async def checkout_invocation_repositories(
    ctx: Any, workspace: str, inv: RunnerInvocation | None, refresh_clean: bool = False
) -> None:
    if inv is None:
        return
    from hhcortex.gitwork import record_baseline_context, with_workspace_checkout_root
    from hhcortex.gitwork import ssh as git_ssh

    ctx = git_ssh.with_ssh_keys(ctx, getattr(inv, "git_ssh_keys", None) or {})
    ctx = git_http.invocation_git_http_context(ctx, inv)
    ctx = with_workspace_checkout_root(ctx, workspace)
    for repo in invocation_repositories(inv):
        clone_url = (getattr(repo, "clone_url", "") or "").strip()
        if not clone_url:
            continue
        target = workspace
        rel = safe_runner_repo_dir(getattr(repo, "dir", "") or "")
        if rel:
            target = os.path.join(workspace, rel)
            try:
                os.makedirs(target, mode=0o755, exist_ok=True)
            except OSError as exc:
                raise RuntimeError(f"create repository directory {rel}: {exc}") from exc
        await repository_checkout.checkout_repository_for_preparation(ctx, target, repo, refresh_clean)
        try:
            await record_baseline_context(ctx, target, getattr(repo, "ref", "") or "")
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
        await configure_repository_git_identity(
            ctx, target, getattr(inv, "git_user_name", "") or "", getattr(inv, "git_user_email", "") or ""
        )


checkoutInvocationRepositories = checkout_invocation_repositories


async def checkout_repository(ctx: Any, workspace: str, repo: RunnerRepository) -> None:
    await repository_checkout.checkout_repository_for_preparation(ctx, workspace, repo, False)


checkoutRepository = checkout_repository


async def clone_repository(ctx: Any, workspace: str, repo: RunnerRepository) -> None:
    from hhcortex.gitwork import clone as git_clone

    work_branch = (getattr(repo, "work_branch", "") or "").strip()
    if getattr(repo, "require_existing_work_branch", False) and not work_branch:
        raise RuntimeError("继续已有分支时必须指定工作分支")
    try:
        info = os.stat(workspace)
    except OSError:
        info = None
    if info is None or not os.path.isdir(workspace):
        raise RuntimeError(f"clone workspace is not a directory: {workspace}")
    url = (getattr(repo, "clone_url", "") or "").strip()
    from hhcortex.gitwork import validate_remote_url

    try:
        validate_remote_url(url, True)
    except Exception as exc:
        raise RuntimeError(f"git clone: {exc}") from exc
    ref = (getattr(repo, "ref", "") or "").strip()
    options = git_clone.CloneOptions(shallow=bool(getattr(repo, "shallow_clone", False)))
    args: list[str] = []
    if ref:
        args += ["--branch", ref]
    args += ["--", url, "."]
    watch = runner_clone_watch(repo)
    cached_ctx = repository_git_context(ctx, repo)
    cache_result = repository_cache.clone_from_repository_cache(
        cached_ctx, workspace, repo, options, watch
    )
    if hasattr(cache_result, "__await__"):
        cache_result = await cache_result
    if isinstance(cache_result, tuple):
        cached = bool(cache_result[0]) if cache_result else False
        cache_err = cache_result[1] if len(cache_result) > 1 else None
        if cache_err is not None:
            raise cache_err
    else:
        cached = bool(cache_result)
    if not cached:
        try:
            await git_clone.watch_clone(cached_ctx, workspace, watch, options, *args)
        except Exception as exc:
            from hhcortex.domain.clone_url import strip_url_credentials

            detail = clone_output(str(exc), getattr(repo, "git_token", "") or "")
            raise RuntimeError(
                f"git clone {strip_url_credentials(url)} : {exc} ({detail})"
            ) from exc
    clone_ctx = cached_ctx
    if getattr(watch, "timeout", 0) and watch.timeout > 0:
        clone_ctx = _with_timeout_ctx(clone_ctx, watch.timeout)
    if getattr(repo, "require_existing_work_branch", False):
        await checkout_existing_repository_branch(clone_ctx, workspace, repo)
        return
    if getattr(repo, "create_new_work_branch", False):
        await create_new_repository_branch(clone_ctx, workspace, repo)
        return
    if work_branch and work_branch != ref:
        await checkout_generated_repository_branch(clone_ctx, workspace, work_branch, options.shallow)


cloneRepository = clone_repository


def _with_timeout_ctx(ctx: Any, _timeout: float) -> Any:
    return ctx


async def checkout_generated_repository_branch(ctx: Any, workspace: str, branch: str, check_remote: bool) -> None:
    from hhcortex.gitwork import C, workbranch
    from hhcortex.gitwork import git as gw_git

    if check_remote:
        from hhcortex.gitwork import track_remote_branches

        await track_remote_branches(ctx, workspace)
    remote_ref = "refs/remotes/origin/" + branch
    _, found = await gw_git.RevParse(ctx, workspace, remote_ref)
    if check_remote and not found:
        try:
            await workbranch.fetch_work_branch_history_if_exists(ctx, workspace, branch)
        except Exception as exc:
            raise RuntimeError(f'fetch work branch "{branch}": {exc}') from exc
        _, found = await gw_git.RevParse(ctx, workspace, remote_ref)
    args = ["checkout", "--quiet", "-b", branch]
    if found:
        args += ["--track", "origin/" + branch]
    try:
        await C(ctx, workspace, *args)
    except Exception as exc:
        raise RuntimeError(f"git checkout work branch {branch}: {exc}") from exc


checkoutGeneratedRepositoryBranch = checkout_generated_repository_branch


async def checkout_existing_repository_branch(ctx: Any, workspace: str, repo: RunnerRepository) -> None:
    from hhcortex.gitwork import C, workbranch
    from hhcortex.gitwork import git as gw_git

    branch = (getattr(repo, "work_branch", "") or "").strip()
    if not branch:
        raise RuntimeError("继续已有分支时必须指定工作分支")
    repo_ctx = repository_git_context(ctx, repo)
    tracking_ref = "refs/remotes/origin/" + branch
    try:
        await workbranch.fetch_branch_history(repo_ctx, workspace, branch, "--no-tags")
    except Exception as exc:
        raise RuntimeError(f"无法读取已有远端分支 {branch}，请确认分支存在且有访问权限: {exc}") from exc
    _, ok = await gw_git.RevParse(repo_ctx, workspace, tracking_ref)
    if not ok:
        raise RuntimeError(f"找不到已有远端分支 {branch}")
    try:
        current, _ = await C(repo_ctx, workspace, "branch", "--show-current")
    except Exception as exc:
        log.debug("branch --show-current: %s", exc)
        current = ""
    if (current or "").strip() == branch:
        return
    args = ["checkout", "--quiet", branch]
    _, local_ok = await gw_git.RevParse(repo_ctx, workspace, "refs/heads/" + branch)
    if not local_ok:
        args = ["checkout", "--quiet", "-b", branch, "--track", "origin/" + branch]
    try:
        await C(repo_ctx, workspace, *args)
    except Exception as exc:
        raise RuntimeError(f"检出已有工作分支 {branch}: {exc}") from exc


checkoutExistingRepositoryBranch = checkout_existing_repository_branch


async def create_new_repository_branch(ctx: Any, workspace: str, repo: RunnerRepository) -> None:
    from hhcortex.gitwork import C, workbranch

    branch = (getattr(repo, "work_branch", "") or "").strip()
    if not branch:
        raise RuntimeError("新建分支时必须指定工作分支")
    repo_ctx = repository_git_context(ctx, repo)
    try:
        await workbranch.require_new_remote_work_branch(repo_ctx, workspace, branch)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    from hhcortex.gitwork import track_remote_branches

    try:
        await track_remote_branches(repo_ctx, workspace)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        await C(ctx, workspace, "checkout", "--quiet", "-b", branch)
    except Exception as exc:
        raise RuntimeError(f"git create work branch {branch}: {exc}") from exc


createNewRepositoryBranch = create_new_repository_branch


async def checkout_created_repository_branch(ctx: Any, workspace: str, repo: RunnerRepository) -> None:
    from hhcortex.gitwork import C, workbranch
    from hhcortex.gitwork import git as gw_git

    branch = (getattr(repo, "work_branch", "") or "").strip()
    if not branch:
        raise RuntimeError("新建分支时必须指定工作分支")
    repo_ctx = repository_git_context(ctx, repo)
    try:
        current, _ = await C(repo_ctx, workspace, "branch", "--show-current")
    except Exception as exc:
        log.debug("branch --show-current: %s", exc)
        current = ""
    if (current or "").strip() == branch:
        return
    _, local_ok = await gw_git.RevParse(repo_ctx, workspace, "refs/heads/" + branch)
    if local_ok:
        try:
            await C(repo_ctx, workspace, "checkout", "--quiet", branch)
        except Exception as exc:
            raise RuntimeError(f"检出工作分支 {branch}: {exc}") from exc
        return
    try:
        await workbranch.require_new_remote_work_branch(repo_ctx, workspace, branch)
        await workbranch.track_remote_branches(repo_ctx, workspace)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    base = (getattr(repo, "ref", "") or "").strip()
    if not base:
        base = "HEAD"
    else:
        _, remote_ok = await gw_git.RevParse(repo_ctx, workspace, "refs/remotes/origin/" + base)
        if remote_ok:
            base = "origin/" + base
    try:
        await C(ctx, workspace, "checkout", "--quiet", "-b", branch, base)
    except Exception as exc:
        raise RuntimeError(f"git create work branch {branch}: {exc}") from exc


checkoutCreatedRepositoryBranch = checkout_created_repository_branch


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


def _wire_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return [item.to_wire() if hasattr(item, "to_wire") else item for item in value]


def _response_wire(response: Any) -> Any:
    if response is None:
        return None
    if isinstance(response, (bytes, bytearray)):
        return bytes(response)
    if hasattr(response, "to_wire"):
        return response.to_wire()
    return response


def _codebuddy_runtime_bindings() -> list[Any]:
    try:
        from hhcortex.runtime.core import BIND_CODEBUDDY

        return [BIND_CODEBUDDY]
    except Exception:
        return ["codebuddy"]


class Daemon:
    """Long-running runner daemon process."""

    def __init__(self, cfg: Config | Any, *, client: Any = None, executor: Any = None) -> None:
        self.cfg = Config.from_object(cfg) if not isinstance(cfg, Config) else cfg
        self.client = client if client is not None else Client(self.cfg.server_url)
        self.executor = executor
        self.conversation_processes = _ConversationProcessPoolProxy()
        self.conversation_mu = threading.RLock()
        self.conversation_forward: Any = None
        self.conversation_replies: dict[str, asyncio.Future[Any]] = {}
        self.conversation_tool_seq = 0
        self.mu = threading.RLock()
        self.state = DaemonState()
        self.runtimes: list[RunnerRuntime] = []
        self.running = 0
        self.run_limit: int | None = None
        self.awaiting_run_limit = False
        self.register_mu = threading.RLock()
        self.control_mu = threading.RLock()
        self.controls: dict[str, asyncio.Queue[Any]] = {}
        self.pending_controls: dict[str, str] = {}
        self.ws_online = False
        self.update_mu = _RWLock()
        self.update_ready = False
        self.update_download_mu = _RWLock()
        self.docker_helper_sync_done: asyncio.Event | None = None
        self._own_docker_helper_sync_done: asyncio.Event | None = None
        self._pinned_runtimes_task: asyncio.Task[Any] | None = None
        self.pinned_runtimes_cache: list[RunnerRuntime] = []
        self.cancel_claim_loop: Callable[[], None] | None = None
        self.heartbeat_wake: asyncio.Event | None = None
        self.maintenance = maintenance.MaintenanceState()
        self.run_sandbox_mu = threading.Lock()
        self.run_sandboxes: dict[str, Any] = {}
        self.managed_tasks: dict[str, Any] = {}
        self.workspace_preparing: dict[str, Any] = {}
        self.workspace_preparation: dict[str, Any] = {}
        self.workspace_terminals = _make_terminal_pool()
        self.checkpoint_transfers = _make_checkpoint_transfers()
        self.workspace_gates: dict[str, Any] = {}
        self._workspace_gates_lock = threading.Lock()
        self.workspace_requests = _make_workspace_request_slots()
        self.workspace_roots: Any = None
        self._helper_ready: asyncio.Event | None = None

    # ---------- properties / deferred helpers ----------

    @property
    def _update_ready(self) -> bool:
        return bool(self.update_ready)

    def update_lock(self) -> Any:
        return _RWLock(self.update_mu)

    # ---------- construction ----------

    def _ensure_runtime_init(self) -> None:
        if self.workspace_roots is None:
            roots = workspace_roots.load_workspace_roots(
                self.cfg.default_workspace_root, self.cfg.state_path
            )
            self.workspace_roots = roots
            self.cfg.default_workspace_root = roots.legacy
        try:
            from hhcortex.runtime.repository_cache import set_repository_cache_root

            set_repository_cache_root(self.cfg.default_workspace_root)
        except Exception as exc:
            log.warning("repository cache disabled: %s", exc)
        if self.executor is None:
            self.executor = _make_executor()

    # ---------- run / disconnect ----------

    async def run(self, ctx: Any = None) -> None:
        own = CancelContext(ctx)
        child = CancelContext(own)
        try:
            await self.ensure_registered(child)
            self.refresh_runtimes(child)
            claim_ctx = CancelContext(child)

            def cancel_claim() -> None:
                claim_ctx.cancel()

            self.cancel_claim_loop = cancel_claim
            if self.heartbeat_wake is None:
                self.heartbeat_wake = asyncio.Event()
            if self._docker_helper_sync_due():
                sync_done = asyncio.Event()
                self.docker_helper_sync_done = sync_done
                self._own_docker_helper_sync_done = sync_done
            rescan_task = asyncio.ensure_future(self.rescan_loop(child, _RESCAN_INTERVAL))
            heartbeat_done = self.start_heartbeats(child)
            control_done = asyncio.ensure_future(control.control_loop(self, child))
            err: BaseException | None = None
            try:
                await self.claim_loop(claim_ctx)
            except asyncio.CancelledError:
                err = None
            except BaseException as exc:
                err = exc
            if self.update_ready:
                err = ERR_UPDATE_READY
            child.cancel()
            claim_ctx.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(control_done), timeout=5.0)
            if not control_done.done():
                control_done.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await control_done
            await self._wait_maintenance_jobs()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(heartbeat_done), timeout=5.0)
            if not heartbeat_done.done():
                heartbeat_done.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await heartbeat_done
            rescan_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await rescan_task
            self.close_docker_helper_sync()
            close_ctx = CancelContext()
            try:
                await asyncio.wait_for(run_sandbox.close_all_run_sandboxes(self, close_ctx), timeout=_CLOSE_SANDBOXES_TIMEOUT)
            except (TimeoutError, Exception) as exc:
                log.warning("close run sandboxes: %s", exc)
            await self.disconnect(CancelContext())
            if _is_update_ready(err):
                raise UpdateReadyError()
            if err is not None:
                raise err
        finally:
            own.cancel()

    Run = run

    def _docker_helper_sync_due(self) -> bool:
        return detect.goos() == "darwin" and not self.cfg.disable_auto_update

    async def _wait_maintenance_jobs(self) -> None:
        jobs = list(self.maintenance.jobs or [])
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def disconnect(self, ctx: Any = None) -> None:
        with self.mu:
            has_session = self.state.session_token != ""
        if not has_session:
            return
        try:
            await asyncio.wait_for(self.client.disconnect(ctx), timeout=_DISCONNECT_TIMEOUT)
        except (TimeoutError, Exception) as exc:
            log.warning("disconnect (server will time out the heartbeat instead): %s", exc)

    # ---------- state persistence ----------

    def load_state(self) -> DaemonState:
        with self.mu:
            if self.state.runner_id != "":
                return self.state
            raw = Path(self.cfg.state_path).read_bytes()
            try:
                st = DaemonState.from_wire(json.loads(raw.decode("utf-8")))
            except (ValueError, TypeError, UnicodeDecodeError) as exc:
                raise ValueError(f"invalid runner state: {exc}") from exc
            if st.server_url != "" and st.server_url != self.cfg.server_url:
                # Return the parsed state so a caller holding a fresh binding
                # code can rebind this machine (keeping the runner ID for
                # renewal) instead of treating the mismatch as fatal.
                raise _ServerMismatchError(
                    "runner state belongs to a different server; rebind with a new runner binding code or use a separate state path",
                    st,
                )
            self.state = st
            return st

    LoadState = load_state

    def save_state(self, st: DaemonState) -> None:
        raw = json.dumps(st.to_wire(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        write_runner_state_file(self.cfg.state_path, raw)
        with self.mu:
            self.state = st

    SaveState = save_state

    def refresh_session_expiry(self, expires: dt.datetime | None) -> None:
        expires = _as_utc(expires)
        if _is_zero_time(expires) or expires is None:
            return  # older servers do not include the renewal field
        with self.register_mu, self.mu:
            st = DaemonState(
                runner_id=self.state.runner_id,
                server_url=self.state.server_url,
                session_token=self.state.session_token,
                expires_at=self.state.expires_at,
            )
            old = _as_utc(st.expires_at)
            threshold = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=_HEARTBEAT_PERSIST_REFRESH)
            if st.session_token == "" or (old is not None and not old < threshold):
                return
            st.expires_at = expires
            try:
                self.save_state(st)
            except Exception as exc:
                log.warning("warning: persist renewed runner session: %s", exc)

    refreshSessionExpiry = refresh_session_expiry

    # ---------- registration ----------

    async def ensure_registered(self, ctx: Any = None) -> None:
        with self.register_mu:
            if self.client.session_token() != "":
                return
            st = DaemonState()
            try:
                st = self.load_state()
            except FileNotFoundError:
                st = DaemonState()
            except Exception as exc:
                if not self.cfg.bootstrap_token:
                    raise RuntimeError(f"load runner session: {exc}") from exc
                # A fresh binding code rebinds this machine, including to a new
                # server address. The saved session never travels to the new
                # address: drop it, keep the runner ID so the server can renew
                # it, and register with the binding code.
                log.warning("discarding saved runner session (%s); re-registering with a new binding code", exc)
                partial = getattr(exc, "state", None)
                st = DaemonState(runner_id=getattr(partial, "runner_id", "") if partial is not None else "")
            if st.usable():
                self.awaiting_run_limit = True
                self.client.set_session(st.session_token)
                if st.server_url == "":
                    st.server_url = self.cfg.server_url
                    try:
                        self.save_state(st)
                    except Exception as exc:
                        log.warning("warning: persist runner server URL: %s", exc)
                return
            await self.register_locked(ctx or CancelContext(), st.runner_id)

    EnsureRegistered = ensure_registered

    async def register_locked(self, ctx: Any, runner_id: str) -> None:
        if not self.cfg.bootstrap_token:
            raise RuntimeError("the saved runner session is no longer valid; generate a new runner binding code")
        self.refresh_runtimes(ctx)
        name = self.cfg.name or "runner"
        try:
            resp = await self.client.register(
                ctx,
                self.cfg.bootstrap_token,
                RegisterRequest(
                    runner_id=runner_id,
                    name=name,
                    os=detect.goos(),
                    arch=detect.goarch(),
                    version=runner_version(),
                    labels=list(self.cfg.labels or []),
                    max_concurrency=self.cfg.max_concurrency,
                    runtimes=self.current_runtimes(),
                    native_sandbox_available=runtime_native_sandbox_available(),
                ),
            )
        except Exception as exc:
            raise RuntimeError(f"register: {exc}") from exc
        self.client.set_session(resp.session_token)
        self.apply_run_limit(resp.run_limit)
        try:
            self.save_state(
                DaemonState(
                    runner_id=resp.runner_id,
                    server_url=self.cfg.server_url,
                    session_token=resp.session_token,
                    expires_at=_as_utc(resp.expires_at),
                )
            )
        except Exception as exc:
            log.warning("warning: persist runner state: %s", exc)
        log.info(
            "registered as %s (session expires %s, concurrency=%d)",
            resp.runner_id,
            _go_time_rfc3339(_as_utc(resp.expires_at)),
            self.task_concurrency(),
        )

    registerLocked = register_locked

    def client_session(self) -> str:
        with self.mu:
            return self.state.session_token

    clientSession = client_session

    def runner_id(self) -> str:
        with self.mu:
            return self.state.runner_id

    runnerID = runner_id

    async def reregister(self, ctx: Any = None) -> None:
        with self.register_mu:
            with self.mu:
                runner_id = self.state.runner_id
            await self.register_locked(ctx or CancelContext(), runner_id)

    Reregister = reregister

    # ---------- runtime discovery ----------

    def refresh_runtimes(self, ctx: Any = None) -> None:
        if (self.cfg.managed_cli_root or "").strip() == "":
            runtimes = detect.detect_runtimes(ctx, self.cfg.extra_binaries)
            with self.mu:
                self.runtimes = list(runtimes or [])
            return
        # Managed CLI discovery is async (it takes a claim lease). Most callers
        # are synchronous, so run the coroutine on a private event loop unless
        # we are called from an async coroutine (then schedule it there).
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                runtimes = asyncio.run(managed_cli.detect_managed_runtimes(self, ctx))
            except Exception as exc:
                log.warning("managed CLI discovery: %s", exc)
                return
            with self.mu:
                self.runtimes = list(runtimes or [])
            return
        task = asyncio.ensure_future(self._refresh_managed_runtimes_async(ctx))
        self._pinned_runtimes_task = task
        if task.done():
            with self.mu:
                self.runtimes = list(self.pinned_runtimes_cache or [])

    async def _refresh_managed_runtimes_async(self, ctx: Any = None) -> list[RunnerRuntime]:
        try:
            runtimes = await managed_cli.detect_managed_runtimes(self, ctx)
        except Exception as exc:
            log.warning("managed CLI discovery: %s", exc)
            return list(self.pinned_runtimes_cache)
        with self.mu:
            self.runtimes = list(runtimes or [])
            self.pinned_runtimes_cache = list(runtimes or [])
        return list(self.pinned_runtimes_cache)

    RefreshRuntimes = refresh_runtimes

    def current_runtimes(self) -> list[RunnerRuntime]:
        with self.mu:
            return list(self.runtimes)

    CurrentRuntimes = current_runtimes

    def available_providers(self) -> list[str]:
        providers: list[str] = []
        for rt in self.current_runtimes():
            if getattr(rt, "status", "") != RuntimeStatusDisabled:
                providers.append(getattr(rt, "provider", "") or "")
        return providers

    AvailableProviders = available_providers

    async def rescan_loop(self, ctx: Any, interval: float) -> None:
        helper_synced = False
        if self.docker_helper_sync_done is not None:
            try:
                helper_synced = await update.refresh_docker_runner_helper(self, ctx, False)
            except Exception as exc:
                log.warning("docker runner helper sync: %s", exc)
                helper_synced = False
            self.docker_helper_sync_done.set()
        while True:
            if ctx_cancelled(ctx):
                return
            try:
                await asyncio.wait_for(_wait_cancelled(ctx), timeout=interval)
                return
            except TimeoutError:
                pass
            if ctx_cancelled(ctx):
                return
            self.refresh_runtimes(ctx)
            if self.docker_helper_sync_done is not None:
                with contextlib.suppress(Exception):
                    helper_synced = await update.refresh_docker_runner_helper(self, ctx, helper_synced)
            with contextlib.suppress(Exception):
                await run_sandbox.reap_idle_run_sandboxes(self, ctx, runSandboxIdleTTL)

    rescanLoop = rescan_loop

    def close_docker_helper_sync(self) -> None:
        done = self.docker_helper_sync_done
        if done is not None and not done.is_set():
            done.set()

    # ---------- heartbeat ----------

    def start_heartbeats(self, ctx: Any) -> asyncio.Task[None]:
        """Spawn the heartbeat loop. The first heartbeat fires immediately.

        The returned task closes when the loop exits, acting as the done handle.
        """
        if self.heartbeat_wake is None:
            self.heartbeat_wake = asyncio.Event()
        return _start_background(self._heartbeat_outer_loop(ctx))

    startHeartbeats = start_heartbeats

    async def _heartbeat_outer_loop(self, ctx: Any) -> None:
        await self.heartbeat(ctx)
        interval = self.cfg.heartbeat_interval if self.cfg.heartbeat_interval > 0 else DEFAULT_HEARTBEAT_INTERVAL
        backoff = 1.0
        while not ctx_cancelled(ctx):
            retry: float | None = None
            if self.awaiting_run_limit and backoff < interval:
                retry = backoff
                backoff = min(2 * backoff, _HEARTBEAT_MAX_BACKOFF)
            else:
                backoff = 1.0
            timeout = retry if retry is not None else interval
            await _wait_any(ctx, self.heartbeat_wake, timeout)
            if ctx_cancelled(ctx):
                return
            await self.heartbeat(ctx)

    def wake_heartbeat(self) -> None:
        wake = self.heartbeat_wake
        if wake is not None:
            wake.set()

    wakeHeartbeat = wake_heartbeat

    async def heartbeat(self, ctx: Any = None) -> None:
        running = int(self.running)
        req = RunnerHeartbeat(
            status="busy" if running > 0 else "idle",
            running_tasks=running,
            version=runner_version(),
            runtimes=self.current_runtimes(),
            native_sandbox_available=runtime_native_sandbox_available(),
        )
        if not self.awaiting_run_limit:
            req.max_concurrency = self.task_concurrency()
        hb_ctx = CancelContext(ctx)
        try:
            response = await asyncio.wait_for(self.client.heartbeat(hb_ctx, req), timeout=_HEARTBEAT_TIMEOUT)
            if response is None or (response.run_limit is None and self.run_limit is not None):
                response = await asyncio.wait_for(self.client.heartbeat(hb_ctx, req), timeout=_HEARTBEAT_TIMEOUT)
        except Unauthorized:
            try:
                await self.reregister(ctx)
            except Exception as reg_err:
                log.warning("re-register failed: %s", reg_err)
            return
        except (TimeoutError, Exception) as exc:
            log.warning("heartbeat: %s", exc)
            return
        finally:
            hb_ctx.cancel()
        if response is None:
            response = HeartbeatResponse()
        self.refresh_session_expiry(response.expires_at)
        if self.apply_run_limit(response.run_limit):
            self.wake_heartbeat()

    Heartbeat = heartbeat

    def apply_run_limit(self, limit: int | None) -> bool:
        if limit is not None and limit < 0:
            return False
        prev = self.run_limit
        self.run_limit = limit
        pending = self.awaiting_run_limit
        self.awaiting_run_limit = False
        if limit is not None and (prev is None or prev != limit):
            log.info("personal runner task concurrency=%d (workspace limit, 0=unlimited)", limit)
            return True
        if limit is None and (pending or prev is not None):
            log.info("runner task concurrency=%d (local setting)", self.cfg.max_concurrency)
        return pending

    applyRunLimit = apply_run_limit

    def task_concurrency(self) -> int:
        if self.run_limit is not None:
            return self.run_limit
        return self.cfg.max_concurrency

    taskConcurrency = task_concurrency

    def claim_capacity(self) -> int:
        if self.awaiting_run_limit:
            return 0
        limit = self.task_concurrency()
        if limit == 0:
            return 1
        return limit - int(self.running)

    claimCapacity = claim_capacity

    # ---------- claim loop ----------

    async def claim_loop(self, ctx: Any) -> BaseException | None:
        tasks: list[asyncio.Task[Any]] = []
        try:
            while True:
                if self.update_ready:
                    return ERR_UPDATE_READY
                if ctx_cancelled(ctx):
                    return None
                capacity = self.claim_capacity()
                if capacity <= 0:
                    if not await wait_context(ctx, _CAPACITY_BACKOFF):
                        return None
                    continue
                providers = self.available_providers()
                if not providers:
                    if not await wait_context(ctx, _NO_PROVIDER_BACKOFF):
                        return None
                    continue
                try:
                    task, found, err = await self.claim_task(ctx, providers, capacity)
                except Exception as exc:
                    task, found, err = None, False, exc
                if err is None:
                    if found and task is not None:
                        tasks.append(asyncio.ensure_future(self.execute_task(ctx, task)))
                    continue
                if _is_update_ready(err):
                    return ERR_UPDATE_READY
                if isinstance(err, Unauthorized):
                    try:
                        await self.reregister(ctx)
                    except Exception as reg_err:
                        log.warning("re-register failed: %s", reg_err)
                        if not await wait_context(ctx, _REREGISTER_BACKOFF):
                            return None
                    continue
                if ctx_cancelled(ctx):
                    return None
                log.warning("claim: %s", err)
                if not await wait_context(ctx, _RETRY_BACKOFF):
                    return None
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    claimLoop = claim_loop

    async def claim_task(self, ctx: Any, providers: list[str], capacity: int) -> tuple[RunnerTask | None, bool, Any]:
        if (self.cfg.managed_cli_root or "").strip() == "":
            return await self.claim_task_uncoordinated(ctx, providers, capacity)
        return await managed_cli.claim_task(self, ctx, providers, capacity)

    async def claim_task_uncoordinated(
        self, ctx: Any, providers: list[str], capacity: int
    ) -> tuple[RunnerTask | None, bool, Any]:
        wait_ctx = CancelContext(ctx)
        try:
            ready, legacy_task = await asyncio.wait_for(
                self._call_wait_for_task(wait_ctx, ClaimRequest(available_runtimes=list(providers), capacity=capacity)),
                timeout=self._long_poll_timeout() + _CLAIM_WAIT_EXTRA,
            )
        except TimeoutError as exc:
            return None, False, exc
        except Exception as exc:
            return None, False, exc
        finally:
            wait_ctx.cancel()
        if legacy_task is not None:
            self.running += 1
            return legacy_task, True, None
        if not ready:
            return None, False, None
        if not self.cfg.disable_auto_update:
            try:
                await update.check_updates_before_claim(self, ctx)
            except Exception as exc:
                log.warning("update check before claim: %s", exc)
        if self.update_ready:
            return None, False, ERR_UPDATE_READY
        capacity = self.claim_capacity()
        if capacity <= 0:
            return None, False, None
        claim_ctx = CancelContext(ctx)
        try:
            task, found = await asyncio.wait_for(
                self._call_claim(
                    claim_ctx,
                    ClaimRequest(available_runtimes=list(providers), capacity=capacity, no_wait=True),
                ),
                timeout=self._long_poll_timeout() + _CLAIM_WAIT_EXTRA,
            )
        except TimeoutError as exc:
            return None, False, exc
        except Exception as exc:
            return None, False, exc
        finally:
            claim_ctx.cancel()
        if found and task is not None:
            self.running += 1
        return task, found, None

    claimTaskUncoordinated = claim_task_uncoordinated

    def _long_poll_timeout(self) -> float:
        return self.cfg.long_poll_timeout if self.cfg.long_poll_timeout > 0 else DEFAULT_LONG_POLL_TIMEOUT

    async def _call_wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, RunnerTask | None]:
        result = self.client.wait_for_task(ctx, req)
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def _call_claim(self, ctx: Any, req: ClaimRequest) -> tuple[RunnerTask | None, bool]:
        result = self.client.claim(ctx, req)
        if hasattr(result, "__await__"):
            result = await result
        return result

    # ---------- task execution ----------

    async def execute_task(self, ctx: Any, task: RunnerTask) -> None:
        try:
            await self._execute_task(ctx, task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("task %s execute: %s", getattr(task, "id", ""), exc)
        finally:
            self.running = max(0, self.running - 1)

    ExecuteTask = execute_task

    async def _execute_task(self, ctx: Any, task: RunnerTask) -> None:
        lease_ctx = CancelContext(ctx)
        lease_stop: Any = None
        try:
            try:
                lease_ctx, lease_stop = task_lease.keep_task_lease(self, ctx, task, leaseRenewInterval)
            except Exception:
                lease_stop = None
            task_ctx = self._task_ctx(lease_ctx, task)
            release_gate = await self._acquire_gate_async(task)
            control.register_task_control(self, task.id)
            try:
                log.info(
                    "task %s claimed (provider=%s attempt=%d)",
                    task.id,
                    getattr(task, "provider", ""),
                    getattr(task, "attempt", 0),
                )
                artifacts: dict[str, str] | None = None
                managed = managed_cli.managed_task_state(self, task.id)
                result = await self._dispatch_task(task_ctx, task, managed)
                if isinstance(result, tuple):
                    result, artifacts = result
                await self._upload_outputs(task_ctx, task, result.outputs)
                if getattr(task, "invocation", None) is not None and result.status == RunnerTaskFailed:
                    if result.outputs is None:
                        result.outputs = RunnerTaskOutputs()
                    result.outputs.recovery_state = result.recovery_state or RunRecoveryNone
                release_gate()
                release_gate = _noop
                req = CompleteRequest(
                    status=result.status,
                    result=result.result,
                    error=result.error,
                    artifacts=artifacts,
                    outputs=result.outputs,
                    exit_code=result.exit_code if result.status in (RunnerTaskFailed, RunnerTaskSuccess) else None,
                )
                complete_ctx = CancelContext()
                try:
                    await self.report_task_completion(complete_ctx, task.id, req)
                except Exception as exc:
                    log.warning("task %s complete report: %s", task.id, exc)
                    if not isinstance(exc, (TaskLeaseLost, Unauthorized)):
                        report_ctx = CancelContext()
                        report = CompleteRequest(
                            status=RunnerTaskFailed,
                            error=f"{RunnerResultReportError}：{str(exc)[:512]}",
                        )
                        try:
                            await asyncio.wait_for(
                                outputs.retry_task_transfer(
                                    report_ctx, lambda: self.client.complete(report_ctx, task.id, report)
                                ),
                                timeout=_FAILURE_REPORT_TIMEOUT,
                            )
                        except TaskLeaseLost:
                            pass
                        except Exception as report_err:
                            log.warning("task %s report completion failure: %s", task.id, report_err)
                        finally:
                            report_ctx.cancel()
                log.info("task %s finished (%s)", task.id, result.status)
            finally:
                control.unregister_task_control(self, task.id)
                release_gate()
        finally:
            if lease_stop is not None:
                with contextlib.suppress(Exception):
                    lease_stop.cancel()
                if hasattr(lease_stop, "wait"):
                    with contextlib.suppress(Exception):
                        await lease_stop.wait()
            lease_ctx.cancel()
            with contextlib.suppress(Exception):
                await managed_cli.release_managed_task(self, task.id)

    def _task_ctx(self, ctx: Any, task: RunnerTask) -> Any:
        from hhcortex.runtime.project_credentials import with_project_credential_env

        try:
            ctx = with_project_credential_env(ctx, getattr(task, "project_credential_env", None) or {})
        except Exception as exc:
            log.warning("project credential env: %s", exc)
        try:
            ctx = self.with_docker_runner_helper_wait(ctx)
        except Exception as exc:
            log.warning("docker runner helper wait: %s", exc)
        known_hosts = getattr(task, "git_ssh_known_hosts", None)
        if known_hosts is not None:
            try:
                from hhcortex.gitwork.ssh import with_ssh_known_hosts

                ctx = with_ssh_known_hosts(ctx, known_hosts)
            except Exception as exc:
                log.warning("git ssh known hosts: %s", exc)
        return ctx

    async def _acquire_gate_async(self, task: RunnerTask) -> Callable[[], None]:
        run_id = getattr(task, "run_id", "") or ""
        if not run_id:
            return _noop
        try:
            gate = workspace_edit_gate.workspace_gate(self, workspace_edit_gate.task_gate_key(self, task))
        except Exception as exc:
            log.warning("workspace gate: %s", exc)
            return _noop
        while not gate.try_rlock():
            await asyncio.sleep(0.01)
        return workspace_preparation.once_release(gate.unlock)

    def _acquire_gate(self, task: RunnerTask) -> Callable[[], None]:
        run_id = getattr(task, "run_id", "") or ""
        if not run_id:
            return _noop
        try:
            gate = workspace_edit_gate.workspace_gate(self, workspace_edit_gate.task_gate_key(self, task))
            acquired = gate.try_rlock()
            if not acquired:
                gate.rlock()
            return workspace_preparation.once_release(gate.unlock)
        except Exception as exc:
            log.warning("workspace gate: %s", exc)
            return _noop

    async def _dispatch_task(self, ctx: Any, task: RunnerTask, managed: Any) -> Any:
        invocation = getattr(task, "invocation", None)
        action = getattr(task, "action", "") or ""
        command = getattr(task, "command", "") or ""
        provider = getattr(task, "provider", "") or ""
        cred_ids = list(getattr(task, "project_credential_ids", None) or [])
        cred_env = dict(getattr(task, "project_credential_env", None) or {})
        workspace_err: BaseException | None = None
        if (getattr(task, "run_id", "") or "") and not action:
            try:
                self.bind_workspace(workspace_roots.relative_workspace_owner(getattr(task, "workspace", "") or ""), True)
            except Exception as exc:
                workspace_err = exc
        if cred_ids and not cred_env:
            return _failed("未收到任务绑定的项目凭据")
        if managed is not None and getattr(managed, "err", None) is not None:
            return _failed(f"pin managed CLI inventory: {managed.err}")
        if workspace_err is not None:
            return _failed(f"bind workspace: {workspace_err}")
        if action == RunnerTaskActionCleanupRun:
            return await self.execute_run_cleanup(ctx, task)
        if action == RunnerTaskActionArchivePreview:
            return await preview_archive.execute_preview_archive(self, ctx, task)
        if action in (RunnerTaskActionPullWorkBranch, RunnerTaskActionPushWorkBranch):
            return await work_branch.execute_work_branch_sync(self, ctx, task)
        if action == RunnerTaskActionIntegrate:
            return await integrate.execute_integrate(self, ctx, task)
        if action == RunnerTaskActionAlignBaseline:
            return await align.execute_align_baseline(self, ctx, task)
        if action != "":
            return _failed(f'unsupported runner action "{action}"; update the runner')
        if command != "":
            result = await self.execute_terminal(ctx, task)
            if result.status == RunnerTaskSuccess:
                return result, collect_runner_invocation_artifacts(self.task_workspace(task), invocation)
            return result
        if invocation is not None:
            return await self.execute_invocation(ctx, task)
        if provider == detect.mock_provider_kind:
            return await self.execute_mock(ctx, task)
        binary, ok = managed_cli.task_provider_binary(self, task)
        if not ok:
            return _failed(f"provider {provider} is no longer available on this runner")
        try:
            argv = detect.provider_argv(provider, binary, getattr(task, "prompt", "") or "", getattr(task, "args", None) or [])
        except Exception as err:
            return _failed(str(err))
        return await exec_module.execute_process(
            self, ctx, task, argv, managed_cli.task_managed_environment(self, task) or {}
        )

    async def _upload_outputs(self, ctx: Any, task: RunnerTask, outputs_obj: Any) -> None:
        try:
            await outputs.upload_task_outputs(self, ctx, task, outputs_obj)
        except Exception as exc:
            log.warning("task %s upload outputs: %s", getattr(task, "id", ""), exc)

    async def report_task_completion(self, ctx: Any, task_id: str, req: CompleteRequest) -> None:
        err: BaseException | None = None
        try:
            await outputs.retry_task_transfer(ctx, lambda: self.client.complete(ctx, task_id, req))
            return
        except Exception as exc:
            err = exc
        if (
            req.outputs is None
            or len(list(req.outputs.patches or {})) + len(list(req.outputs.recovered or [])) == 0
            or not isinstance(err, RunnerHTTPError)
            or err.status not in (400, 413)
        ):
            raise err
        log.warning("task %s retrying completion without optional diagnostics: %s", task_id, err)
        stripped = copy.copy(req.outputs)
        stripped.patches = {}
        stripped.recovered = []
        req2 = copy.copy(req)
        req2.outputs = stripped
        await outputs.retry_task_transfer(ctx, lambda: self.client.complete(ctx, task_id, req2))

    reportTaskCompletion = report_task_completion

    async def execute_run_cleanup(self, ctx: Any, task: RunnerTask) -> Any:
        try:
            await self.client.start_task(ctx, task.id)
        except Exception as exc:
            return _failed(f"start cleanup: {exc}")
        try:
            root = os.path.abspath(self.task_workspace_base(task))
        except OSError as exc:
            return _failed(f"resolve workspace root: {exc}")
        try:
            target = os.path.abspath(self.task_workspace(task))
        except OSError as exc:
            return _failed(f"resolve cleanup workspace: {exc}")
        try:
            rel = os.path.relpath(target, root)
        except ValueError:
            rel = ""
        expected = os.path.join("runs", getattr(task, "run_id", "") or "")
        run_id = getattr(task, "run_id", "") or ""
        if (
            not rel
            or not run_id
            or os.path.normpath(rel) != os.path.normpath(expected)
            or rel in (".", "..")
            or rel.startswith(".." + os.sep)
        ):
            return _failed(f'refusing unsafe runner workspace cleanup "{target}"')
        try:
            self.bind_workspace(workspace_roots.relative_workspace_owner(getattr(task, "workspace", "") or ""), False)
        except Exception as exc:
            return _failed(f"bind workspace for cleanup: {exc}")
        await self.close_run_sandboxes(ctx, run_id)
        sandbox = getattr(task, "sandbox", None)
        profile = getattr(sandbox, "profile", None) if sandbox is not None else None
        driver = str(getattr(profile, "driver", "") or "") if profile is not None else ""
        if sandbox is not None and driver.casefold() == "docker":
            try:
                await _maybe_await(cleanupDockerWorkspace(ctx, target))
            except Exception as exc:
                return _failed(f"cleanup docker sandbox: {exc}")
        try:
            from hhcortex.runtime.workspace_remove import remove_workspace_tree

            remove_workspace_tree(target)
        except Exception as exc:
            return _failed(f"remove runner workspace: {exc}")
        with contextlib.suppress(Exception):
            await self.client.send_events(
                ctx,
                task.id,
                [RunnerTaskEvent(seq=1, type="system", data="run sandbox and workspace removed", ts=dt.datetime.now(dt.UTC))],
            )
        return exec_module.ExecResult(
            status=RunnerTaskSuccess, exit_code=0, result="run sandbox and workspace removed"
        )

    executeRunCleanup = execute_run_cleanup

    def task_workspace(self, task: RunnerTask) -> str:
        ws = (getattr(task, "workspace", "") or "").strip()
        if not ws:
            return self.default_workspace(getattr(task, "id", "") or "")
        if os.path.isabs(ws):
            return ws
        return os.path.join(self.task_workspace_base(task), ws.replace("/", os.sep))

    taskWorkspace = task_workspace

    def task_workspace_base(self, task: RunnerTask) -> str:
        if not (getattr(task, "run_id", "") or ""):
            return self.cfg.default_workspace_root
        return self.workspace_base(workspace_roots.relative_workspace_owner(getattr(task, "workspace", "") or ""))

    taskWorkspaceBase = task_workspace_base

    def default_workspace(self, task_id: str) -> str:
        return os.path.join(self.cfg.default_workspace_root, task_id)

    defaultWorkspace = default_workspace

    async def execute_terminal(self, ctx: Any, task: RunnerTask) -> Any:
        workspace = self.task_workspace(task)
        try:
            os.makedirs(workspace, mode=0o755, exist_ok=True)
        except OSError as exc:
            return _failed(f"workspace {workspace}: {exc}")
        sandbox, release, err = await self.acquire_execution_task_sandbox(ctx, task)
        if err is not None:
            return _failed(f"create runner sandbox: {err}")
        try:
            return await self._execute_terminal_in_sandbox(ctx, task, sandbox, workspace)
        finally:
            if release is not None:
                release()

    async def _execute_terminal_in_sandbox(self, ctx: Any, task: RunnerTask, sandbox: Any, workspace: str) -> Any:
        inv = getattr(task, "invocation", None)
        if inv is not None:
            checkout_ctx = self.task_repository_context(ctx, task, sandbox, inv)
            try:
                await checkout_invocation_repositories(checkout_ctx, workspace, inv)
            except Exception as exc:
                return exec_module.ExecResult(
                    status=RunnerTaskFailed,
                    error=f"repository checkout: {exc}",
                    recovery_state=_recovery_for(exc),
                )
            try:
                write_runner_human_context(workspace, getattr(inv, "human_context", "") or "")
            except OSError as exc:
                return _failed(f"write human context: {exc}")
            try:
                await outputs.prepare_task_invocation(self, ctx, workspace, task)
            except Exception as exc:
                return _failed(str(exc))
        from hhcortex.runtime.core import CommandSpec
        from hhcortex.runtime.remote_sandbox import command_environment, open_remote_sandbox  # noqa: F401

        command = CommandSpec(argv=["sh", "-lc", getattr(task, "command", "") or ""], provider="script")
        env: dict[str, str] = {}
        if inv is not None:
            servers = _inv_mcp_servers(inv)
            if servers:
                from hhcortex.runtime.platform_mcp import prepare_mcp_servers

                bound_assets, _, _ = prepare_mcp_servers(
                    AgentAssetBundle(mcp_servers=servers, mcp_files=dict(getattr(inv, "assets", None).mcp_files or {}))
                    if getattr(inv, "assets", None) is not None
                    else AgentAssetBundle(mcp_servers=servers),
                    self.mcp_target(False, getattr(inv, "git_http_credentials", None) or {}),
                )
                try:
                    await _maybe_await(_provision_mcp(self, ctx, sandbox, workspace, bound_assets))
                except Exception as exc:
                    return _failed(f"provision MCP: {exc}")
                try:
                    mcp_env = await _maybe_await(_script_mcp_env(ctx, sandbox, workspace, list(bound_assets.mcp_servers or [])))
                except Exception as exc:
                    return _failed(f"prepare mcp call: {exc}")
                env.update(mcp_env or {})
                command.argv = _bind_mcp_argvs(sandbox, command.argv)
        if env:
            command = _with_command_environment(command, env)
        try:
            baseline = (
                _snapshot_outputs(workspace, list(getattr(inv, "fresh_output_files", None) or []))
                if inv is not None
                else None
            )
        except Exception as exc:
            return _failed(f"check prior outputs: {exc}")
        if sandbox is not None:
            result = await self.execute_sandbox_process(ctx, task, sandbox, command)
        else:
            result = await exec_module.execute_process(
                self, ctx, task, list(command.argv or []), command_environment(command) or {}
            )
        try:
            result.outputs = await outputs.collect_task_outputs(workspace, inv, baseline)
        except Exception as exc:
            log.warning("task %s collect outputs: %s", getattr(task, "id", ""), exc)
        return result

    executeTerminal = execute_terminal

    def mcp_target(self, require_credentials: bool, host_credentials: dict[str, Any] | None = None) -> Any:
        from hhcortex.runtime.platform_mcp import MCPTarget

        try:
            return MCPTarget(
                server_url=self.cfg.server_url,
                git_http_credentials=dict(host_credentials or {}),
                require_credentials=require_credentials,
            )
        except TypeError:
            target = MCPTarget()
            target.server_url = self.cfg.server_url
            target.git_http_credentials = dict(host_credentials or {})
            target.require_credentials = require_credentials
            return target

    mcpTarget = mcp_target

    async def execute_invocation(self, ctx: Any, task: RunnerTask) -> Any:
        inv = getattr(task, "invocation", None)
        if inv is None:
            return _failed("task has no invocation")
        workspace = self.task_workspace(task)
        try:
            os.makedirs(workspace, mode=0o755, exist_ok=True)
        except OSError as exc:
            return _failed(f"workspace {workspace}: {exc}"), None
        sandbox, release, err = await self.acquire_execution_task_sandbox(ctx, task)
        if err is not None:
            return _failed(f"create runner sandbox: {err}"), None
        try:
            return await self._execute_invocation_in_sandbox(ctx, task, inv, workspace, sandbox)
        finally:
            if release is not None:
                release()

    async def _execute_invocation_in_sandbox(
        self, ctx: Any, task: RunnerTask, inv: Any, workspace: str, sandbox: Any
    ) -> Any:
        try:
            checkout_ctx = self.task_repository_context(ctx, task, sandbox, inv)
            checkout_err: BaseException | None = None
            try:
                await checkout_invocation_repositories(checkout_ctx, workspace, inv)
            except Exception as exc:
                checkout_err = exc
            fallback = bool(
                checkout_err is not None
                and not _is_work_branch_exists(checkout_err)
                and getattr(inv, "repository_preparation_fallback", False)
                and not ctx_cancelled(ctx)
            )
            if checkout_err is not None and not fallback:
                return (
                    exec_module.ExecResult(
                        status=RunnerTaskFailed,
                        error=f"repository checkout: {checkout_err}",
                        recovery_state=_recovery_for(checkout_err),
                    ),
                    None,
                )
            return await self._prepare_and_run_invocation(ctx, task, inv, workspace, sandbox, checkout_ctx, fallback)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _failed(str(exc)), None

    executeInvocation = execute_invocation

    async def _prepare_and_run_invocation(
        self, ctx: Any, task: RunnerTask, inv: Any, workspace: str, sandbox: Any, checkout_ctx: Any, fallback: bool
    ) -> Any:
        if fallback and getattr(inv, "repository_preparation_fallback", False):
            task.prompt = await _fallback_prompt(inv, checkout_ctx) + (getattr(task, "prompt", "") or "")
        try:
            write_runner_human_context(workspace, getattr(inv, "human_context", "") or "")
        except OSError as exc:
            return _failed(f"write human context: {exc}"), None
        try:
            await outputs.prepare_task_invocation(self, ctx, workspace, task)
        except Exception as exc:
            return _failed(str(exc)), None
        preview_build = None
        repo_preview = getattr(inv, "repository_preview", None)
        no_frontend = False
        if repo_preview is not None and not fallback:
            try:
                preview_build, no_frontend = await _inspect_repository_build(workspace, repo_preview)
            except Exception as exc:
                return _failed(str(exc)), None
            if no_frontend:
                try:
                    await self.client.start_task(ctx, task.id)
                except Exception as exc:
                    return _failed(f"start: {exc}"), None
                return skipped_repository_preview(), None
        try:
            baseline = _snapshot_outputs(workspace, list(getattr(inv, "fresh_output_files", None) or []))
        except Exception as exc:
            return _failed(f"check prior outputs: {exc}"), None

        async def finish(result: Any) -> Any:
            missing_terminal = (not fallback) and ("without a terminal result" in (result.error or ""))
            build = preview_build
            if repo_preview is not None and (result.status == RunnerTaskSuccess or missing_terminal):
                if build is None:
                    try:
                        build, no_fe = await _inspect_repository_build(workspace, repo_preview)
                    except Exception as exc:
                        return _failed(str(exc)), None
                    if no_fe:
                        return skipped_repository_preview(), None
                publish_err = await _publish_index(build)
                if publish_err is not None:
                    return _failed(str(publish_err)), None
            try:
                result.outputs = await outputs.collect_task_outputs(workspace, inv, baseline)
            except Exception as exc:
                log.warning("task %s collect outputs: %s", getattr(task, "id", ""), exc)
            if result.status != RunnerTaskSuccess:
                return result, None
            if repo_preview is not None:
                if result.outputs is None:
                    result.outputs = RunnerTaskOutputs()
                result.outputs.repository_preview = PreviewReady
            return result, collect_runner_invocation_artifacts(workspace, inv)

        driver = "runner"
        sandbox_spec = getattr(task, "sandbox", None)
        if sandbox_spec is not None:
            profile = getattr(sandbox_spec, "profile", None)
            driver = str(getattr(profile, "driver", "") or "runner")
        target = self.mcp_target(True, getattr(inv, "git_http_credentials", None) or {})
        ssh_remotes = getattr(inv, "git_ssh_remotes", None)
        ssh_count = len(ssh_remotes() if callable(ssh_remotes) else (ssh_remotes or {}))
        with contextlib.suppress(Exception):
            target.ssh_repositories_only = ssh_count > 0 and ssh_count == max(len(invocation_repositories(inv)), 1)
        from hhcortex.runtime.platform_mcp import prepare_mcp_servers

        assets = getattr(inv, "assets", None) or AgentAssetBundle()
        bound_assets, _, prep_err = prepare_mcp_servers(assets, target)
        if prep_err is not None:
            return _failed(f"bind MCP credentials: {prep_err}"), None
        try:
            await _maybe_await(_provision_mcp(self, ctx, sandbox, workspace, bound_assets))
        except Exception as exc:
            return _failed(f"provision MCP: {exc}"), None
        executor = managed_cli.invocation_executor(self, task)
        browser_mcp = None
        with contextlib.suppress(Exception):
            from hhcortex.runtime.browser import browser_wanted_for_executor

            if not getattr(inv, "disable_browser", False) and browser_wanted_for_executor(
                str(getattr(executor, "kind", "") or "")
            ):
                from hhcortex.runtime.browser import ensure_sandbox_browser

                browser_mcp = await _maybe_await(
                    ensure_sandbox_browser(ctx, sandbox, workspace, getattr(inv, "run_id", "") or "", None)
                )
        try:
            from hhcortex.runtime.runner import RemoteInvocation

            prepared = await self.executor.prepare_remote(
                workspace,
                RemoteInvocation(
                    invocation_id=getattr(inv, "invocation_id", "") or "",
                    executor=executor,
                    agent=getattr(inv, "agent", None),
                    assets=bound_assets,
                    prompt=getattr(task, "prompt", "") or "",
                    options=_invocation_options(inv, browser_mcp),
                    driver=driver,
                ),
            )
        except Exception as exc:
            return _failed(f"prepare invocation: {exc}"), None
        if getattr(prepared, "builtin", False):
            if fallback:
                return _failed("builtin executor cannot recover a failed repository checkout"), None
            try:
                await self.client.start_task(ctx, task.id)
            except Exception as exc:
                return _failed(f"start: {exc}"), None
            with contextlib.suppress(Exception):
                await self.client.send_events(
                    ctx,
                    task.id,
                    [
                        RunnerTaskEvent(
                            seq=1,
                            type="system",
                            data="builtin executor completed in-process",
                            ts=dt.datetime.now(dt.UTC),
                        )
                    ],
                )
            return await finish(
                exec_module.ExecResult(
                    status=RunnerTaskSuccess, exit_code=0, result=getattr(prepared, "builtin_result", "") or ""
                )
            )
        return await self._run_invocation_command(ctx, task, inv, workspace, sandbox, prepared, driver, finish)

    async def _run_invocation_command(
        self, ctx: Any, task: RunnerTask, inv: Any, workspace: str, sandbox: Any, prepared: Any, driver: str, finish: Any
    ) -> Any:
        from hhcortex.runtime.core import ProviderCredential
        from hhcortex.runtime.remote_sandbox import command_environment, with_command_environment

        command = getattr(prepared, "command", None)
        if command is None:
            return _failed("prepared invocation missing command"), None
        command = copy.copy(command)
        argv = list(getattr(command, "argv", None) or [])
        sandbox_spec = getattr(task, "sandbox", None)
        sandbox_driver = ""
        if sandbox_spec is not None:
            sandbox_driver = str(getattr(getattr(sandbox_spec, "profile", None), "driver", "") or "")
        if sandbox is None or sandbox_driver.casefold() != "docker":
            argv = resolve_command_path(argv)
        try:
            argv, credential_env = bind_invocation_credentials(
                inv,
                list(getattr(command, "credential_bindings", None) or []),
                argv,
                workspace,
                driver == SandboxDriverDocker,
            )
        except Exception as exc:
            return _failed(str(exc)), None
        provider = str(getattr(command, "provider", "") or "")
        if _is_agent_cli(provider):
            try:
                if getattr(inv, "credential_source", "") == RuntimeAuthLocal and _supports_runner_login(provider):
                    agent_env = await _prepare_runner_agent_cli_login(sandbox, command)
                else:
                    cred = ProviderCredential(
                        api_key=getattr(inv, "agent_cli_api_key", "") or "",
                        base_url=getattr(inv, "agent_cli_base_url", "") or "",
                        protocol=getattr(inv, "agent_cli_protocol", "") or "",
                        models=list(getattr(inv, "agent_cli_models", None) or []),
                    )
                    argv, agent_env = await _bind_agent_cli_command(sandbox, workspace, command, cred, argv)
            except Exception as exc:
                return _failed(str(exc)), None
            credential_env.update(agent_env or {})
        elif sandbox is not None and getattr(inv, "credential_source", "") == RuntimeAuthPersonal and getattr(
            command, "private_home", False
        ):
            try:
                credential_env = bind_sandbox_private_home(workspace, sandbox_driver, getattr(task, "provider", "") or "", credential_env)
            except OSError as exc:
                return _failed(str(exc)), None
        command_env = dict(command_environment(command) or {})
        command_env.update(managed_cli.task_managed_environment(self, task) or {})
        if getattr(command, "hook_output", ""):
            command_env["AGENTFLOW_HOOK_OUTPUT"] = command.hook_output
        command_env.update(credential_env or {})
        bindings = list(getattr(command, "credential_bindings", None) or [])
        if _has_binding(bindings, "git"):
            try:
                git_env = await _run_git_environment(ctx, sandbox, workspace, git_http.invocation_git_credentials(inv))
            except Exception as exc:
                return _failed(f"prepare git credentials: {exc}"), None
            command_env.update(git_env or {})
        if _has_binding(bindings, "mcp"):
            try:
                servers = _inv_mcp_servers(inv)
                if not servers:
                    servers = list(getattr(bound_assets_of(inv), "mcp_servers", None) or [])
                mcp_env = await _maybe_await(_script_mcp_env(ctx, sandbox, workspace, servers))
            except Exception as exc:
                return _failed(f"prepare mcp call: {exc}"), None
            command_env.update(mcp_env or {})
            argv = _bind_mcp_argvs(sandbox, argv)
        command.argv = argv
        with contextlib.suppress(Exception):
            command = with_command_environment(command, command_env)
        if sandbox is not None:
            result = await self.execute_sandbox_process(ctx, task, sandbox, command)
        else:
            with contextlib.suppress(Exception):
                from hhcortex.runtime.core import with_codex_shell_credentials

                command = with_codex_shell_credentials(command)
            result = await self.execute_host_command(ctx, task, command, dict(command.environment or command_env))
        return await finish(result)

    async def execute_mock(self, ctx: Any, task: RunnerTask) -> Any:
        batcher = exec_module.new_event_batcher(task, self.client)
        try:
            await self.client.start_task(ctx, task.id)
        except Exception as exc:
            return _failed(f"start: {exc}")
        text = "MOCK " + (getattr(task, "prompt", "") or "")
        batcher.add_line("stdout", text)
        with contextlib.suppress(Exception):
            result = batcher.flush(ctx)
            if hasattr(result, "__await__"):
                await result
        return exec_module.ExecResult(status=RunnerTaskSuccess, exit_code=0, result=text)

    executeMock = execute_mock

    # ---------- delegation to sibling runner modules ----------

    def workspace_base(self, owner: str) -> str:
        return workspace_roots.workspace_base(self, owner)

    def bind_workspace(self, owner: str, allow_new_root: bool) -> None:
        workspace_roots.bind_workspace(self, owner, allow_new_root)

    def workspace_gate(self, key: str) -> Any:
        return workspace_edit_gate.workspace_gate(self, key)

    def task_gate_key(self, task: RunnerTask) -> str:
        return workspace_edit_gate.task_gate_key(self, task)

    def request_gate(self, request: Any) -> Any:
        return workspace_edit_gate.request_gate(self, request)

    def runner_workspace_root(self, request: Any) -> str:
        return workspace.runner_workspace_root(self, request)

    async def read_runner_workspace(self, ctx: Any, request: Any) -> Any:
        return await workspace.read_runner_workspace(self, ctx, request)

    async def conversation_process(self, ctx: Any, request: Any) -> Any:
        return await conversation.conversation_process(self, ctx, request)

    def deliver_conversation_reply(self, request_id: str, response: Any) -> None:
        control.deliver_conversation_reply(self, request_id, response)

    async def maintenance_response(self, ctx: Any, daemon_ctx: Any, request: Any) -> Any:
        return await maintenance.maintenance_response(self, ctx, daemon_ctx, request)

    async def runner_update_hashes(self, ctx: Any, binary: str) -> tuple[str, str]:
        return await update.runner_update_hashes(self, ctx, binary)

    async def install_runner_update(self, ctx: Any, binary: str) -> tuple[bool, Exception | None]:
        return await update.install_runner_update(self, ctx, binary)

    def runner_execution_active(self) -> bool:
        return update.runner_execution_active(self)

    def with_docker_runner_helper_wait(self, ctx: Any) -> Any:
        return update.with_docker_runner_helper_wait(self, ctx)

    def workspace_sandbox_task(self, root: str, request: Any) -> Any:
        return workspace_preparation.workspace_sandbox_task(self, root, request)

    async def acquire_task_sandbox(self, ctx: Any, task: RunnerTask) -> Any:
        return await run_sandbox.acquire_task_sandbox(self, ctx, task)

    async def acquire_execution_task_sandbox(self, ctx: Any, task: RunnerTask) -> Any:
        return await run_sandbox.acquire_execution_task_sandbox(self, ctx, task)

    def acquire_existing_task_sandbox(self, task: RunnerTask) -> Any:
        return run_sandbox.acquire_existing_task_sandbox(self, task)

    def task_repository_context(self, ctx: Any, task: RunnerTask, sandbox: Any, inv: Any) -> Any:
        return run_sandbox.task_repository_context(self, ctx, task, sandbox, inv)

    async def close_run_sandboxes(self, ctx: Any, run_id: str) -> None:
        await run_sandbox.close_run_sandboxes(self, ctx, run_id)

    def touch_run_sandboxes(self, run_id: str) -> None:
        run_sandbox.touch_run_sandboxes(self, run_id)

    async def close_all_run_sandboxes(self, ctx: Any) -> None:
        await run_sandbox.close_all_run_sandboxes(self, ctx)

    async def reap_idle_run_sandboxes(self, ctx: Any, idle: float) -> None:
        await run_sandbox.reap_idle_run_sandboxes(self, ctx, idle)

    def closeAllRunSandboxes(self, ctx: Any) -> Any:
        return self.close_all_run_sandboxes(ctx)

    async def checkout_invocation_repositories(
        self, ctx: Any, workspace: str, inv: RunnerInvocation | None, refresh_clean: bool = False
    ) -> None:
        await checkout_invocation_repositories(ctx, workspace, inv, refresh_clean)

    checkoutInvocationRepositories = checkout_invocation_repositories

    async def prepare_runner_workspace(self, ctx: Any, root: str, request: Any) -> Any:
        return await workspace_preparation.prepare_runner_workspace(self, ctx, root, request)

    async def record_runner_workspace_preparation(self, ctx: Any, root: str, request: Any) -> Any:
        return await workspace_preparation.record_runner_workspace_preparation(self, ctx, root, request)

    async def runner_workspace_preparation_status(self, ctx: Any, root: str, request: Any) -> Any:
        return await workspace_preparation.runner_workspace_preparation_status(self, ctx, root, request)

    async def handle_runner_workspace_terminal(
        self, ctx: Any, root: str, scope: str, request: Any, concurrent: bool
    ) -> Any:
        return await workspace_preparation.handle_runner_workspace_terminal(self, ctx, root, scope, request, concurrent)

    async def workspace_execution_sandbox(self, ctx: Any, sb: Any, request: Any) -> Any:
        return await workspace_preparation.workspace_execution_sandbox(self, ctx, sb, request)

    async def workspace_preview_service(self, ctx: Any, root: str, request: Any) -> Any:
        return await workspace_preview_service.workspace_preview_service_request(self, ctx, root, request)

    def managed_run_key(self, task: RunnerTask) -> str:
        return managed_cli.managed_run_key(self, task)

    def signal_task_control(self, task_id: str, desired_state: str) -> None:
        control.signal_task_control(self, task_id, desired_state)

    def active_task_ids(self) -> list[str]:
        return control.active_task_ids(self)

    async def execute_sandbox_process(self, ctx: Any, task: RunnerTask, sandbox: Any, command: Any) -> Any:
        return await exec_module.execute_sandbox_process(self, ctx, task, sandbox, command)

    async def execute_host_command(self, ctx: Any, task: RunnerTask, command: Any, *extra_env: Any) -> Any:
        return await exec_module.execute_host_command(self, ctx, task, command, *extra_env)


# Keep the class alias discoverable.
RunnerDaemon = Daemon


class _ConversationProcessPoolProxy:
    """Lazily constructs the runtime ConversationProcessPool (lazy import avoids cycles)."""

    def __init__(self) -> None:
        self._pool: Any = None

    def _get(self) -> Any:
        if self._pool is None:
            from hhcortex.runtime.conversation_process import ConversationProcessPool

            self._pool = ConversationProcessPool()
        return self._pool

    def active(self) -> bool:
        return self._get().active()

    def handle(self, *args: Any, **kwargs: Any) -> Any:
        return self._get().handle(*args, **kwargs)


class _ServerMismatchError(RuntimeError):
    def __init__(self, message: str, state: DaemonState) -> None:
        super().__init__(message)
        self.state = state


class _HeartbeatStop(Exception):
    """Retained for compatibility; the async heartbeat loop returns instead."""



class _RWLock:
    """Minimal read/write mutex facade for the runner's update lock.

    Sibling modules call ``update_mu.rlock()``/``runlock()``,
    ``try_lock()``/``unlock()`` and ``acquire(blocking=False)``/``release()``
    directly (without a context manager), so this mirrors those names.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def lock(self) -> None:
        self._lock.acquire()

    def try_lock(self) -> bool:
        return self._lock.acquire(blocking=False)

    def unlock(self) -> None:
        self._lock.release()

    def rlock(self) -> None:
        self._lock.acquire()

    def runlock(self) -> None:
        self._lock.release()

    def acquire(self, blocking: bool = True) -> bool:
        return self._lock.acquire(blocking=blocking)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> Self:
        self._lock.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def _noop() -> None:
    return None


def _failed(message: str) -> Any:
    return exec_module.ExecResult(status=RunnerTaskFailed, error=message)


def _recovery_for(err: BaseException) -> str:
    try:
        return exec_module.runner_error_recovery_state(err)
    except Exception:
        return ""


def _is_work_branch_exists(err: BaseException | None) -> bool:
    if err is None:
        return False
    name = type(err).__name__
    return "WorkBranchExists" in name or getattr(err, "code", "") == "work_branch_exists"


def _is_agent_cli(provider: str) -> bool:
    try:
        from hhcortex.runtime.agent_cli import is_agent_cli

        return bool(is_agent_cli(provider))
    except Exception:
        return provider in ("claude-code", "codex", "codebuddy", "opencode", "cursor", "kimi", "antigravity", "zcode")


def _supports_runner_login(provider: str) -> bool:
    try:
        from hhcortex.domain import assets

        fn = getattr(assets, "supports_runner_login", None)
        if callable(fn):
            return bool(fn(provider))
    except Exception as exc:
        log.debug("supports_runner_login lookup failed: %s", exc)
    return False


def _has_binding(bindings: list[Any], name: str) -> bool:
    for binding in bindings:
        text = str(binding or "").casefold()
        if text == name or text.endswith("-" + name):
            return True
    return False


def _inv_mcp_servers(inv: Any) -> list[Any]:
    servers = list(getattr(inv, "mcp_call_servers", None) or [])
    if servers:
        return servers
    assets = getattr(inv, "assets", None)
    return list(getattr(assets, "mcp_servers", None) or []) if assets is not None else []


def bound_assets_of(inv: Any) -> Any:
    assets = getattr(inv, "assets", None)
    return assets if assets is not None else AgentAssetBundle()


def _invocation_options(inv: Any, browser_mcp: Any) -> Any:
    from hhcortex.runtime.core import InvocationOptions

    try:
        return InvocationOptions(
            language=getattr(inv, "language", "") or "",
            run_id=getattr(inv, "run_id", "") or "",
            node_id=getattr(inv, "node_id", "") or "",
            resume_session_id=getattr(inv, "resume_session_id", "") or "",
            gate_result_path=getattr(inv, "gate_result_path", "") or "",
            repositories=invocation_repository_contexts(inv),
            browser_mcp=browser_mcp,
            runner_login=getattr(inv, "credential_source", "") == RuntimeAuthLocal,
            disable_browser=bool(getattr(inv, "disable_browser", False)),
            codex_context_window=int(getattr(inv, "codex_context_window", 0) or 0),
        )
    except TypeError:
        options = InvocationOptions()
        options.language = getattr(inv, "language", "") or ""
        options.run_id = getattr(inv, "run_id", "") or ""
        options.node_id = getattr(inv, "node_id", "") or ""
        options.resume_session_id = getattr(inv, "resume_session_id", "") or ""
        options.gate_result_path = getattr(inv, "gate_result_path", "") or ""
        options.repositories = invocation_repository_contexts(inv)
        options.browser_mcp = browser_mcp
        options.runner_login = getattr(inv, "credential_source", "") == RuntimeAuthLocal
        options.disable_browser = bool(getattr(inv, "disable_browser", False))
        options.codex_context_window = int(getattr(inv, "codex_context_window", 0) or 0)
        return options


def _provision_mcp(daemon: Any, ctx: Any, sandbox: Any, workspace: str, assets: Any) -> Any:
    from hhcortex.runtime.mcp_provision import provision_mcp_assets

    return provision_mcp_assets(ctx, sandbox, workspace, assets, None)


def _script_mcp_env(ctx: Any, sandbox: Any, workspace: str, servers: list[Any]) -> Any:
    from hhcortex.runtime.mcp_call import script_mcp_environment

    return script_mcp_environment(ctx, sandbox, workspace, servers)


def _bind_mcp_argvs(sandbox: Any, argv: list[str]) -> list[str]:
    try:
        from hhcortex.runtime.mcp_call import bind_mcp_call_argv

        return list(bind_mcp_call_argv(sandbox, argv))
    except Exception:
        return list(argv)


def _with_command_environment(command: Any, env: dict[str, str]) -> Any:
    try:
        from hhcortex.runtime.remote_sandbox import with_command_environment

        return with_command_environment(command, env)
    except Exception:
        return command


def _snapshot_outputs(workspace: str, paths: list[str]) -> Any:
    from hhcortex.runtime.workspace_artifacts import snapshot_artifact_outputs

    return snapshot_artifact_outputs(workspace, paths)


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


async def _resolve_result(value: Any) -> Any:
    return await _maybe_await(value)


async def _wait_cancelled(ctx: Any) -> None:
    while not ctx_cancelled(ctx):
        await asyncio.sleep(0.02)


async def _wait_any(ctx: Any, wake: asyncio.Event, timeout: float) -> None:
    """Sleep up to ``timeout``, returning early on ``wake`` or ctx cancel."""
    if ctx_cancelled(ctx):
        return
    deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
    while not ctx_cancelled(ctx):
        if wake is not None and wake.is_set():
            wake.clear()
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        slice_timeout = min(remaining, 0.05)
        if wake is None:
            await asyncio.sleep(slice_timeout)
            continue
        try:
            await asyncio.wait_for(wake.wait(), timeout=slice_timeout)
        except TimeoutError:
            continue
        wake.clear()
        return


def _start_background(coro: Any) -> asyncio.Task[Any]:
    return asyncio.ensure_future(coro)


async def _fallback_prompt(inv: Any, checkout_ctx: Any) -> str:
    try:
        from hhcortex.runtime.git_preparation_fallback import git_preparation_fallback_prompt

        prompt = git_preparation_fallback_prompt(
            getattr(inv, "language", "") or "",
            invocation_repository_contexts(inv),
            "",
        )
        return await _maybe_await(prompt) if not isinstance(prompt, str) else prompt
    except Exception:
        return ""


async def _inspect_repository_build(workspace: str, repo_preview: Any) -> tuple[Any, bool]:
    """Return (build, no_frontend). Raises on real inspection errors."""
    try:
        from hhcortex.preview import inspect_repository_build
        from hhcortex.preview import no_frontend_repositories_error as _no_fe
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        result = inspect_repository_build(workspace, repo_preview)
        if hasattr(result, "__await__"):
            result = await result
    except Exception as exc:
        try:
            if _no_fe(exc):
                return None, True
        except Exception as no_fe_exc:
            log.debug("no_frontend_repositories_error failed: %s", no_fe_exc)
        if "no frontend" in str(exc).casefold():
            return None, True
        raise
    return result, False


async def _publish_index(build: Any) -> BaseException | None:
    try:
        publish = getattr(build, "publish_index", None) or getattr(build, "PublishIndex", None)
        if callable(publish):
            result = publish()
            if hasattr(result, "__await__"):
                await result
        return None
    except Exception as exc:
        return exc


async def _prepare_runner_agent_cli_login(sandbox: Any, command: Any) -> dict[str, str]:
    try:
        from hhcortex.runtime.conversation_runner_login import prepare_runner_agent_cli_login

        result = prepare_runner_agent_cli_login(sandbox, command)
        if hasattr(result, "__await__"):
            result = await result
        env = result[0] if isinstance(result, tuple) else result
        return dict(env or {})
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc


async def _bind_agent_cli_command(sandbox: Any, workspace: str, command: Any, cred: Any, argv: list[str]) -> tuple[list[str], dict[str, str]]:
    from hhcortex.runtime import command_binding

    for name in ("bind_agent_cli_command", "BindAgentCLICommand"):
        fn = getattr(command_binding, name, None)
        if callable(fn):
            try:
                result = fn(sandbox, workspace, command, cred, argv)
            except TypeError:
                result = fn(sandbox, workspace, command, cred, argv, None)
            if hasattr(result, "__await__"):
                result = await result
            if isinstance(result, tuple) and len(result) >= 2:
                return list(result[0] or argv), dict(result[1] or {})
    return list(argv), {}


async def _run_git_environment(ctx: Any, sandbox: Any, workspace: str, credentials: Any) -> dict[str, str]:
    try:
        from hhcortex.runtime.run_git_credentials import run_git_environment

        result = run_git_environment(ctx, sandbox, workspace, credentials)
        if hasattr(result, "__await__"):
            result = await result
        env = result[0] if isinstance(result, tuple) else result
        return dict(env or {})
    except Exception:
        return {}


def _make_executor() -> Any:
    try:
        from hhcortex.runtime.runner import new_executor_runner

        return new_executor_runner()
    except Exception:
        return _LazyExecutor()


class _LazyExecutor:
    def __init__(self) -> None:
        self._impl: Any = None

    def _get(self) -> Any:
        if self._impl is None:
            from hhcortex.runtime.runner import new_executor_runner

            self._impl = new_executor_runner()
        return self._impl

    async def prepare_remote(self, workspace: str, inv: Any) -> Any:
        return await self._get().prepare_remote(workspace, inv)

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        return await self._get().run(*args, **kwargs)


def _make_terminal_pool() -> Any:
    try:
        from hhcortex.runtime.workspace_terminal import TerminalPool

        return TerminalPool()
    except Exception:
        return _NullObject()


def _make_checkpoint_transfers() -> Any:
    try:
        from hhcortex.runtime.workspace_checkpoint_transfer import CheckpointTransfers

        return CheckpointTransfers()
    except Exception:
        return _NullObject()


def _make_workspace_request_slots() -> Any:
    try:
        from hhcortex.runtime.workspace_request_slots import WorkspaceRequestSlots

        return WorkspaceRequestSlots()
    except Exception:
        return _NullObject()


class _NullObject:
    def active(self) -> bool:
        return False

    def close(self) -> None:
        return None

    def enqueue(self, key: str) -> Any:
        class _Slot:
            def wait(self, _ctx: Any) -> Any:
                return None

        return _Slot()


# ---------------------------------------------------------------------------
# Version and factory
# ---------------------------------------------------------------------------

_RUNNER_VERSION = RunnerVersionRunLimitConcurrency


def Version() -> str:
    return _RUNNER_VERSION


def runner_version() -> str:
    return _RUNNER_VERSION


version = runner_version
runnerVersion = runner_version


def runtime_native_sandbox_available() -> bool:
    try:
        from hhcortex.runtime.sandbox_process import NativeSandboxAvailable

        return bool(NativeSandboxAvailable(SandboxDriverNative))
    except Exception:
        return False


def New(cfg: Config | Any | None = None, **kwargs: Any) -> Daemon:
    """Create and validate a Daemon from Config."""
    raw = Config.from_object(cfg) if cfg is not None else Config(**kwargs)
    if not isinstance(raw, Config):
        raw = Config.from_object(raw)
    raw.managed_cli_root = (raw.managed_cli_root or "").strip()
    raw.server_url = trim_trailing_slash(raw.server_url)
    if raw.server_url == "":
        raise ValueError("server URL is required")
    if raw.state_path == "":
        raw.state_path = default_state_path()
    raw.max_concurrency = max(raw.max_concurrency, 1)
    raw.max_concurrency = min(raw.max_concurrency, MAX_CONCURRENCY)
    if raw.heartbeat_interval is None or raw.heartbeat_interval <= 0:
        raw.heartbeat_interval = DEFAULT_HEARTBEAT_INTERVAL
    if raw.long_poll_timeout is None or raw.long_poll_timeout <= 0:
        raw.long_poll_timeout = DEFAULT_LONG_POLL_TIMEOUT
    if raw.default_workspace_root == "":
        home = os.path.expanduser("~")
        raw.default_workspace_root = os.path.join(home, ".agentflow-runner", "workspace")
    if raw.name == "":
        import socket

        try:
            raw.name = socket.gethostname()
        except OSError:
            raw.name = ""
    try:
        roots = workspace_roots.load_workspace_roots(raw.default_workspace_root, raw.state_path)
    except Exception as exc:
        raise RuntimeError(f"load workspace roots: {exc}") from exc
    raw.default_workspace_root = roots.legacy
    daemon = Daemon(raw)
    daemon.executor = _make_executor()
    daemon.workspace_roots = roots
    try:
        from hhcortex.runtime.repository_cache import set_repository_cache_root

        set_repository_cache_root(raw.default_workspace_root)
    except Exception as exc:
        log.warning("repository cache disabled: %s", exc)
    if raw.bootstrap_token == "":
        try:
            state = daemon.load_state()
        except FileNotFoundError:
            state = DaemonState()
        except _ServerMismatchError:
            raise
        except Exception as exc:
            raise RuntimeError(f"load runner session: {exc}") from exc
        if not state.usable():
            raise RuntimeError("a new runner binding code is required when there is no valid saved session")
    return daemon


def new_daemon(cfg: Config | Any | None = None, **kwargs: Any) -> Daemon:
    return New(cfg, **kwargs)


def create_daemon(cfg: Config | Any | None = None, **kwargs: Any) -> Daemon:
    return New(cfg, **kwargs)


NewDaemon = New
newDaemon = New
createDaemon = New


__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DEFAULT_LONG_POLL_TIMEOUT",
    "ERR_UPDATE_READY",
    "MAX_ARTIFACT_UPLOAD_BYTES",
    "Config",
    "Daemon",
    "DaemonState",
    "ErrUpdateReady",
    "New",
    "NewDaemon",
    "RunnerDaemon",
    "UpdateReadyError",
    "Version",
    "bindInvocationCredentials",
    "bindSandboxPrivateHome",
    "bind_invocation_credentials",
    "bind_sandbox_private_home",
    "checkoutCreatedRepositoryBranch",
    "checkoutExistingRepositoryBranch",
    "checkoutGeneratedRepositoryBranch",
    "checkoutInvocationRepositories",
    "checkoutRepository",
    "checkout_created_repository_branch",
    "checkout_existing_repository_branch",
    "checkout_generated_repository_branch",
    "checkout_invocation_repositories",
    "checkout_repository",
    "cleanupDockerWorkspace",
    "cleanup_docker_workspace",
    "cloneOutput",
    "cloneRepository",
    "clone_output",
    "clone_repository",
    "collectRunnerInvocationArtifacts",
    "collect_runner_invocation_artifacts",
    "configureRepositoryGitIdentity",
    "configure_repository_git_identity",
    "controlFallbackInterval",
    "createDaemon",
    "create_daemon",
    "defaultStatePath",
    "default_state_path",
    "dockerObjectGone",
    "docker_object_gone",
    "invocationRepositories",
    "invocationRepositoryContexts",
    "invocation_repositories",
    "invocation_repository_contexts",
    "leaseRenewInterval",
    "maxArtifactUploadBytes",
    "newDaemon",
    "new_daemon",
    "repositoryGitContext",
    "repository_git_context",
    "resolveCommandPath",
    "resolve_command_path",
    "runSandboxIdleTTL",
    "runnerCloneWatch",
    "runnerTaskSandboxDriver",
    "runnerVersion",
    "runner_clone_watch",
    "runner_task_sandbox_driver",
    "runner_version",
    "safeRunnerRepoDir",
    "safe_runner_repo_dir",
    "skippedRepositoryPreview",
    "skipped_repository_preview",
    "trimTrailingSlash",
    "trim_trailing_slash",
    "version",
    "workspaceContainsPath",
    "workspace_contains_path",
    "writeRunnerHumanContext",
    "writeRunnerStateFile",
    "write_runner_human_context",
    "write_runner_state_file",
]