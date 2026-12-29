"""Per-run sandbox environment lifecycle."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from hhcortex.domain.assets import runner_sandbox
from hhcortex.domain.constants import SandboxDriverDocker
from hhcortex.domain.models import (
    RunnerSandboxSpec,
    SandboxProfile,
    TelemetryEvent,
)
from hhcortex.gofmt import go_quote
from hhcortex.repo.errors import RunLeaseLostError, RunWorkspaceBoundError
from hhcortex.runtime.core import ProviderCredential, RunCredentials
from hhcortex.runtime.platform_mcp import MCPTarget, prepare_mcp_servers
from hhcortex.runtime.privileged_sandbox import with_privileged_sandbox_setting
from hhcortex.runtime.sandbox_docker_orphans import reclaim_orphaned_workload as runtime_reclaim_orphans
from hhcortex.runtime.sandbox_environment import SandboxResources

from ._common import (
    is_evolution_replay,
    is_zero_time,
    maybe_await,
    run_repositories,
)
from .codebuddy_auth import resolve_code_buddy_credential_async
from .git_auth import ssh_repository_urls
from .node_outputs import ReportedOutputs
from .workspace_owner import has_code_workspace, shares_workspace, workspace_run_id

_log = logging.getLogger(__name__)


class _HybridLock:
    """Lock usable both with ``with env.node_mu:`` and ``await lock.acquire()``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self) -> Any:
        async def _acquire() -> bool:
            await asyncio.to_thread(self._lock.acquire)
            return True

        return _acquire()

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> _HybridLock:
        self._lock.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._lock.release()


class RunEnvironment:
    """Owns the single sandbox/workspace assigned to a workflow run."""

    def __init__(self, sandbox: Any = None, credentials: Any = None) -> None:
        self.sandbox = sandbox
        self.node_mu = _HybridLock()
        self.credentials = credentials if credentials is not None else RunCredentials()
        self.credentials_mu = threading.RLock()
        self.repositories_prepared = False
        self.preparing = False
        self.active_executions = 0
        self.outputs_mu = threading.Lock()
        self.reported: dict[str, ReportedOutputs] = {}

    def begin_reported_outputs(self, node_id: str, inputs: list[Any] | None) -> ReportedOutputs:
        with self.outputs_mu:
            outputs = ReportedOutputs(list(inputs or []))
            self.reported[node_id] = outputs
            return outputs

    def reported_outputs(self, node_id: str) -> ReportedOutputs | None:
        with self.outputs_mu:
            return self.reported.get(node_id)

    def end_reported_outputs(self, node_id: str) -> None:
        with self.outputs_mu:
            self.reported.pop(node_id, None)

    async def prepare_repositories_once(self, prepare: Callable[[], Any]) -> None:
        if self.repositories_prepared:
            return
        result = await maybe_await(prepare())
        if isinstance(result, BaseException):
            raise result
        self.repositories_prepared = True
        return

    def id(self) -> str:
        if self.sandbox is None:
            return ""
        value = getattr(self.sandbox, "id", None)
        if callable(value):
            return str(value() or "")
        legacy = getattr(self.sandbox, "ID", None)
        if callable(legacy):
            return str(legacy() or "")
        return str(value or "")

    def workspace(self) -> str:
        if self.sandbox is None:
            return ""
        value = getattr(self.sandbox, "workspace", None)
        if callable(value):
            return str(value() or "")
        legacy = getattr(self.sandbox, "Workspace", None)
        if callable(legacy):
            return str(legacy() or "")
        return str(value or "")

    def unwrap(self) -> Any:
        if self is None or self.sandbox is None:
            return None
        fn = getattr(self.sandbox, "unwrap", None)
        if callable(fn):
            return fn()
        return self.sandbox

    def driver(self) -> str:
        if self.sandbox is None:
            return ""
        fn = getattr(self.sandbox, "driver", None)
        if callable(fn):
            try:
                return str(fn() or "")
            except Exception:
                return ""
        value = getattr(self.sandbox, "Driver", None)
        if callable(value):
            try:
                return str(value() or "")
            except Exception:
                return ""
        return ""

    async def exec(self, ctx: Any, command: Any, sink: Any = None) -> tuple[str, Any]:
        fn = getattr(self.sandbox, "exec", None)
        if not callable(fn):
            fn = getattr(self.sandbox, "Exec", None)
        if not callable(fn):
            raise AttributeError("sandbox has no exec method")
        return await maybe_await(fn(ctx, command, sink))

    async def recreate(self, ctx: Any) -> Any:
        fn = getattr(self.sandbox, "recreate", None)
        if not callable(fn):
            fn = getattr(self.sandbox, "Recreate", None)
        if not callable(fn):
            return None
        result = await maybe_await(fn(ctx))
        return result

    async def bind_workspace(self, ctx: Any) -> Any:
        fn = getattr(self.sandbox, "bind_workspace", None)
        if not callable(fn):
            fn = getattr(self.sandbox, "BindWorkspace", None)
        if callable(fn):
            result = await maybe_await(fn(ctx))
            return result
        return await self.recreate(ctx)

    async def close(self, ctx: Any = None) -> Any:
        if self.sandbox is None:
            return None
        fn = getattr(self.sandbox, "close", None)
        if not callable(fn):
            fn = getattr(self.sandbox, "Close", None)
        if not callable(fn):
            return None
        result = await maybe_await(fn(ctx))
        return result

    def detach(self) -> Any:
        if self.sandbox is None:
            return None
        fn = getattr(self.sandbox, "detach", None)
        if not callable(fn):
            fn = getattr(self.sandbox, "Detach", None)
        if not callable(fn):
            return None
        return fn()

    def credential_snapshot(self) -> RunCredentials:
        with self.credentials_mu:
            return self.credentials

    def set_credentials(self, credentials: RunCredentials) -> None:
        with self.credentials_mu:
            self.credentials = credentials
        if self.sandbox is None:
            return
        sink = getattr(self.sandbox, "set_credentials", None)
        if not callable(sink):
            sink = getattr(self.sandbox, "SetCredentials", None)
        if callable(sink):
            sink(credentials)

    ID = id
    Workspace = workspace
    Unwrap = unwrap
    Driver = driver
    Exec = exec
    Recreate = recreate
    BindWorkspace = bind_workspace
    Close = close
    Detach = detach
    CredentialSnapshot = credential_snapshot
    SetCredentials = set_credentials
    BeginReportedOutputs = begin_reported_outputs
    ReportedOutputs = reported_outputs
    EndReportedOutputs = end_reported_outputs
    PrepareRepositoriesOnce = prepare_repositories_once


def resolve_sandbox(profile: SandboxProfile) -> RunnerSandboxSpec:
    """Return the runner spec a stored profile runs as."""
    dockerfile = getattr(profile, "dockerfile", None)
    content = getattr(dockerfile, "content", "") if dockerfile is not None else ""
    if (profile.driver or "").strip() == SandboxDriverDocker and (dockerfile is None or not (content or "").strip()):
        raise ValueError(f"docker sandbox {go_quote(profile.id)} has no Dockerfile")
    return runner_sandbox(profile)


ResolveSandbox = resolve_sandbox


def resolved_sandbox_snapshot(profile: SandboxProfile, resources: SandboxResources) -> RunnerSandboxSpec:
    snapshot = RunnerSandboxSpec(profile=profile)
    dockerfile = getattr(resources, "dockerfile", None)
    if dockerfile is not None and (getattr(dockerfile, "id", "") or "").strip():
        snapshot.dockerfile = dockerfile
    return snapshot


ResolvedSandboxSnapshot = resolved_sandbox_snapshot


def sandbox_resources_from_snapshot(snapshot: RunnerSandboxSpec | None) -> SandboxResources:
    resources = SandboxResources()
    if snapshot is None:
        return resources
    if getattr(snapshot, "dockerfile", None) is not None:
        resources.dockerfile = snapshot.dockerfile
    return resources


SandboxResourcesFromSnapshot = sandbox_resources_from_snapshot


async def reclaim_orphaned_workload(ctx: Any, sandbox: Any) -> tuple[str, Any]:
    leftovers, err = await maybe_await(runtime_reclaim_orphans(ctx, sandbox))
    if err is not None:
        return "", err
    if leftovers > 0:
        return (
            f"沙箱内仍有 {leftovers} 个上一执行实例遗留的进程，已停止沙箱容器后再继续，避免旧 Agent 并发写工作区",
            None,
        )
    if leftovers < 0:
        return "无法确认沙箱内是否有上一执行实例遗留的进程，已停止沙箱容器后再继续", None
    return "", None


ReclaimOrphanedWorkload = reclaim_orphaned_workload


def _sandbox_root(sandboxes: Any) -> str:
    if sandboxes is None:
        return ""
    for name in ("get_root", "Root", "root"):
        value = getattr(sandboxes, name, None)
        if callable(value):
            return str(value() or "")
        if isinstance(value, str):
            return value
    return ""


async def _lookup_workspace_checkpoint(engine: Any, run_id: str) -> Any:
    runs = getattr(getattr(engine, "repo", None), "runs", None)
    fn = getattr(runs, "workspace_checkpoint", None)
    if callable(fn):
        return await maybe_await(fn(run_id))
    return None


async def _run_progress(engine: Any, run_id: str) -> Any:
    runs = getattr(getattr(engine, "repo", None), "runs", None)
    fn = getattr(runs, "run_progress", None)
    if callable(fn):
        return await maybe_await(fn(run_id))
    fn = getattr(runs, "run_state", None)
    if callable(fn):
        return await maybe_await(fn(run_id))
    return None


def _platform_privileged_lookup(engine: Any) -> Callable[[Any], Any]:
    def lookup(_ctx: Any) -> Any:
        runners = getattr(getattr(engine, "repo", None), "runners", None)
        fn = getattr(runners, "platform_runner_privileged_sandbox", None)
        if callable(fn):
            return fn()
        return False

    return lookup


class RunEnvironmentMixin:
    """Engine methods for run environment setup."""

    async def acquire_run_environment(
        self,
        ctx: Any,
        run: Any,
        profile: SandboxProfile,
        requirements: Any,
        on_workspace_busy: Any = None,
    ) -> tuple[Any, bool, Any]:
        needs_restore = not is_zero_time(getattr(run, "workspace_cleaned_at", None))
        if not needs_restore and not shares_workspace(run):
            runner_id = await maybe_await(self.default_execution_runner(run))
            if (runner_id or "") == "":
                meta = await _lookup_workspace_checkpoint(self, run.id)
                if meta is not None:
                    workspace = self.sandboxes.run_workspace(run.id)
                    needs_restore = not os.path.exists(workspace)
        if needs_restore:
            restore = getattr(self, "restore_checkpoint_for_execution", None)
            if callable(restore):
                await maybe_await(restore(ctx, run, on_workspace_busy))
        current = await _run_progress(self, run.id)
        if (
            current is None
            or getattr(current, "generation", 0) != run.generation
            or not self.owns_run(current)
        ):
            return None, False, RunLeaseLostError()
        try:
            await maybe_await(self.adopt_foreign_workspace(current))
        except Exception as exc:
            return None, False, exc

        with self.run_env_mu:
            existing = self.run_envs.get(run.id)
        if existing is not None:
            credentials = await self.resolve_run_credentials(current)
            with self.run_env_mu:
                if self.run_envs.get(run.id) is existing:
                    existing.set_credentials(credentials)
                    return existing, False, None
                existing = self.run_envs.get(run.id)
            if existing is not None:
                existing.set_credentials(credentials)
                return existing, False, None

        credentials = await self.resolve_run_credentials(current)
        resources = sandbox_resources_from_snapshot(getattr(run.workflow_snapshot, "sandbox_snapshot", None))
        if getattr(run.workflow_snapshot, "sandbox_snapshot", None) is None:
            try:
                spec = resolve_sandbox(profile)
            except Exception as exc:
                return None, False, exc
            profile = spec.profile
            resources = sandbox_resources_from_snapshot(spec)
        acquire_ctx = with_privileged_sandbox_setting(ctx, _platform_privileged_lookup(self))
        sandbox, err = await maybe_await(
            self.sandboxes.acquire_run_in(
                acquire_ctx,
                run.id,
                workspace_run_id(current),
                profile,
                requirements,
                credentials,
                resources,
            )
        )
        if err is not None or sandbox is None:
            return None, False, err
        env = RunEnvironment(sandbox=sandbox, credentials=credentials)
        with self.run_env_mu:
            self.run_envs[run.id] = env

        root = _sandbox_root(self.sandboxes)
        try:
            first = await maybe_await(
                self.repo.runs.bind_run_workspace(
                    run.id, self.instance_id, run.generation, self.workspace_host, root
                )
            )
        except RunWorkspaceBoundError:
            if not shares_workspace(current):
                raise
            first = await maybe_await(
                self.repo.runs.rebind_run_workspace(
                    run.id, self.instance_id, run.generation, self.workspace_host, root
                )
            )
        if not is_zero_time(getattr(current, "workspace_cleaned_at", None)):
            await maybe_await(self.repo.runs.reset_run_workspace_cleanup(run.id))
        reclaimed = ""
        try:
            reclaimed, err = await reclaim_orphaned_workload(acquire_ctx, sandbox)
        except Exception as exc:
            err = exc
        if err is not None:
            with self.run_env_mu:
                if self.run_envs.get(run.id) is env:
                    del self.run_envs[run.id]
            await env.close(None)
            return None, False, err
        if reclaimed != "":
            await maybe_await(
                self.append_run_event(run.id, "sandbox.orphans_reclaimed", reclaimed)
            )
            await maybe_await(
                self.observe(
                    run.id,
                    "",
                    TelemetryEvent(
                        category="sandbox",
                        name="sandbox.orphans_reclaimed",
                        phase="finish",
                        level="warn",
                        message=reclaimed,
                    ),
                )
            )
        return env, bool(first), None

    AcquireRunEnvironment = acquire_run_environment

    async def resolve_run_credentials(self, run: Any) -> RunCredentials:
        ec = getattr(run, "execution_context", None)
        user_id = int(getattr(ec, "responsible_user_id", 0) or 0)
        credentials = RunCredentials(
            code_buddy=await resolve_code_buddy_credential_async(self.repo, user_id)
        )
        user = None
        users = getattr(getattr(self, "repo", None), "users", None)
        fn = getattr(users, "user", None)
        if callable(fn):
            try:
                user = await maybe_await(fn(user_id))
            except Exception:
                user = None
        if user is not None:
            credentials.codex = ProviderCredential(
                api_key=getattr(user, "codex_api_key", "") or "",
                base_url=getattr(user, "codex_base_url", "") or "",
                models=list(getattr(user, "codex_models", None) or []),
            )
            credentials.claude_code = ProviderCredential(
                api_key=getattr(user, "claude_code_api_key", "") or "",
                base_url=getattr(user, "claude_code_base_url", "") or "",
            )
            from hhcortex.runtime.agent_cli import agent_cli_user_credentials

            agent_cli = agent_cli_user_credentials(user)
            if agent_cli:
                credentials.agent_cli = agent_cli
        if is_evolution_replay(run):
            return credentials
        try:
            secrets = await maybe_await(users.git_http_credential_secrets(user_id))
            if secrets is not None:
                credentials.git_http_credentials = secrets
        except Exception:
            _log.debug("resolve git http credentials failed", exc_info=True)
        from hhcortex.runtime.run_credentials_extra import extra_run_credentials

        extra = extra_run_credentials(user_id)
        if extra:
            credentials.extra = extra
        try:
            keys = await maybe_await(
                users.git_ssh_keys_for_remotes(user_id, ssh_repository_urls(run_repositories(run)))
            )
            if keys is not None:
                credentials.git_ssh_keys = keys
        except Exception:
            _log.debug("resolve git ssh keys failed", exc_info=True)
        identity = None
        resolver = getattr(self, "resolve_git_identity_for_run", None)
        if callable(resolver):
            try:
                identity = await maybe_await(resolver(run, credentials.git_http_credentials))
            except Exception:
                identity = None
        if identity is not None:
            credentials.git_user_name = getattr(identity, "name", "") or ""
            credentials.git_user_email = getattr(identity, "email", "") or ""
        assets = None
        resolve_assets = getattr(self, "resolve_run_script_mcp_assets", None)
        if callable(resolve_assets):
            try:
                assets = await maybe_await(resolve_assets(run))
            except Exception:
                assets = None
        if assets is None:
            from hhcortex.domain.models import AgentAssetBundle

            assets = AgentAssetBundle()
        bundle, _warnings, _err = prepare_mcp_servers(
            assets,
            MCPTarget(
                git_http_credentials=credentials.git_http_credentials,
                extra_credentials=credentials.extra,
            ),
        )
        credentials.mcp_servers = list(bundle.mcp_servers or [])
        return credentials

    ResolveRunCredentials = resolve_run_credentials

    async def adopt_foreign_workspace(self, run: Any) -> None:
        if not await maybe_await(self.foreign_workspace_bind(run)):
            return
        if await maybe_await(self.workspace_blocked(run)):
            raise RunWorkspaceBoundError()
        lost = has_code_workspace(run)
        message = await maybe_await(self.workspace_lost_message(run))
        if shares_workspace(run):
            raise RuntimeError(message)
        await maybe_await(self.rebind_workspace_here(run, lost))
        if lost:
            raise RuntimeError(message)
        return

    AdoptForeignWorkspace = adopt_foreign_workspace

    async def rebind_workspace_here(self, run: Any, lost: bool) -> None:
        try:
            await maybe_await(self.release_run_environment(run.id, True))
        except Exception as exc:
            raise RuntimeError(f"discard stale local workspace: {exc}") from exc
        root = _sandbox_root(self.sandboxes)
        await maybe_await(
            self.repo.runs.rebind_run_workspace(
                run.id, self.instance_id, run.generation, self.workspace_host, root
            )
        )
        message = (
            f"工作区原绑定 {run.workspace_host}:{run.workspace_root} 已离线，"
            f"改由 {self.workspace_host} 重新拉取代码"
        )
        if lost:
            message += "；之前节点的代码改动未推送到远端，已随原机器丢失"

        def mutate(r: Any) -> None:
            r.workspace_host = self.workspace_host
            r.workspace_root = root
            self.event(r, "", "workspace.rebound", message)

        await maybe_await(self.update_run(run.id, mutate))

    RebindWorkspaceHere = rebind_workspace_here

    async def release_run_environment(self, run_id: str, destroy: bool) -> Any:
        if destroy:
            return await self.close_run_environment(run_id, self.sandboxes.destroy_run)
        return await self.close_run_environment(run_id, None)

    ReleaseRunEnvironment = release_run_environment

    async def close_run_environment(self, run_id: str, remove_workspace: Any = None) -> Any:
        with self.run_env_mu:
            env = self.run_envs.pop(run_id, None)
            if remove_workspace is not None:
                self.workspace_facts.pop(run_id, None)
        close_err = None
        if env is not None:
            try:
                close_err = await env.close(None)
            except Exception as exc:
                close_err = exc
        if remove_workspace is not None:
            try:
                remove_err = await maybe_await(remove_workspace(run_id))
            except Exception as exc:
                remove_err = exc
            if remove_err is not None:
                if close_err is not None:
                    return RuntimeError(f"close run sandbox: {close_err}; destroy workspace: {remove_err}")
                return remove_err
        return close_err

    CloseRunEnvironment = close_run_environment

    def detach_run_environment(self, run_id: str) -> None:
        with self.run_env_mu:
            env = self.run_envs.pop(run_id, None)
        if env is not None:
            try:
                env.detach()
            except Exception:
                pass

    DetachRunEnvironment = detach_run_environment

    def detach_all_run_environments(self) -> None:
        with self.run_env_mu:
            ids = list(self.run_envs.keys())
        for rid in ids:
            self.detach_run_environment(rid)

    DetachAllRunEnvironments = detach_all_run_environments

    async def local_run_workspace(self, run: Any) -> tuple[str, str]:
        runner_id = await maybe_await(self.default_execution_runner(run))
        if (runner_id or "") != "":
            return "", "工作区位于远程执行机器，当前版本暂不支持远程浏览"
        if await maybe_await(self.foreign_workspace_bind(run)):
            return "", "工作区绑定在其他慧核实例"
        workspace = self.sandboxes.run_workspace(workspace_run_id(run))
        if not (workspace or "").strip():
            return "", "当前实例未配置工作区目录"
        return workspace, ""

    LocalRunWorkspace = local_run_workspace

    async def run_execution_runner(self, run: Any) -> str:
        return await maybe_await(self.default_execution_runner(run))

    RunExecutionRunner = run_execution_runner


__all__ = [
    "ReclaimOrphanedWorkload",
    "ResolveSandbox",
    "RunEnvironment",
    "RunEnvironmentMixin",
    "reclaim_orphaned_workload",
    "resolve_sandbox",
    "resolved_sandbox_snapshot",
    "sandbox_resources_from_snapshot",
]