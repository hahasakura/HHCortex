"""CLI Runner dispatch.

A role bound to a runner machine executes its Agent nodes there: the compiled
task book and asset bundle are queued as a durable RunnerTask, the runner
machine runs its local Agent CLI in the Run's shared workspace, and declared
artifact files are uploaded back. Verification gates execute on the same
machine and workspace (terminal tasks).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import posixpath
import threading
import time
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import (
    AgentAssetBundle,
    NodeRun,
    Runner,
    RunnerCLIStateRequirement,
    RunnerInvocation,
    RunnerRepository,
    RunnerSandboxRequirements,
    RunnerTask,
    TelemetryEvent,
    TelemetrySource,
)
from hhcortex.domain.run_eval import node_run_effective_recovery_state, with_run_recovery
from hhcortex.domain.runner import (
    runner_check_code_buddy_endpoint,
    runner_invocation_git_ssh_remotes,
    runner_supports_conversation_sop_workspace,
    runner_supports_create_new_work_branch,
    runner_supports_docker_sandbox_limits,
    runner_supports_evolution_replay_disable_browser,
    runner_supports_existing_work_branch,
    runner_supports_git_plain_http,
    runner_supports_git_ssh,
    runner_supports_provider,
    runner_validate_privileged_sandbox_version,
)
from hhcortex.gofmt import go_quote

from ._common import (
    is_evolution_replay,
    maybe_await,
    repo_call,
    run_repositories,
    run_uses_conversation_workspace,
    safe_runner_path,
    shell_single_quote,
    utcnow,
)

_logger = logging.getLogger(__name__)

_TERMINAL_TASK_STATUSES = (
    domain_constants.RunnerTaskSuccess,
    domain_constants.RunnerTaskFailed,
    domain_constants.RunnerTaskCanceled,
)
_ACTIVE_TASK_STATUSES = (
    domain_constants.RunnerTaskQueued,
    domain_constants.RunnerTaskLeased,
    domain_constants.RunnerTaskRunning,
)
_TASK_CANCELED_NAME = "RunnerDispatchAwaitCanceled"


# ---------------------------------------------------------------------------
# Pure helpers


def runner_workspace_rel(run: Any, node_id: str) -> str:
    ec = getattr(run, "execution_context", None)
    if (getattr(ec, "runner_workspace_layout", "") or "") == domain_constants.RunnerWorkspaceLayoutShared:
        from .workspace_owner import workspace_run_id

        return posixpath.join("runs", safe_runner_path(workspace_run_id(run)), "workspace")
    return posixpath.join(
        "runs",
        safe_runner_path(getattr(run, "id", "") or ""),
        safe_runner_path(node_id),
    )


def runner_preview_workspace_rel(run: Any) -> str:
    ec = getattr(run, "execution_context", None)
    if (getattr(ec, "runner_workspace_layout", "") or "") == domain_constants.RunnerWorkspaceLayoutShared:
        return runner_workspace_rel(run, "")
    return runner_run_workspace_rel(getattr(run, "id", "") or "")


def runner_run_workspace_rel(run_id: str) -> str:
    return posixpath.join("runs", safe_runner_path(run_id or ""))


def runner_repository_capability_error(runner: Any, repositories: Any) -> BaseException | None:
    for repository in repositories or []:
        provider = (getattr(repository, "provider", "") or "").strip()
        if provider == domain_constants.RepositoryProviderSSH and not runner_supports_git_ssh(runner):
            return ValueError(
                f"Git SSH 仓库需要执行机器升级至 {domain_constants.RunnerVersionGitSSH} 或更新版本，请先更新 Runner"
            )
        if provider == domain_constants.RepositoryProviderHTTP and not runner_supports_git_plain_http(runner):
            return ValueError(domain_constants.RunnerGitPlainHTTPUpgradeMessage)
        if getattr(repository, "create_new_work_branch", False):
            if not runner_supports_create_new_work_branch(runner):
                return ValueError(
                    "按指定名字新建分支需要执行机器升级至 "
                    f"{domain_constants.RunnerVersionCreateNewWorkBranch} 或更新版本，请先更新 Runner"
                )
            continue
        if not getattr(repository, "require_existing_work_branch", False):
            continue
        if not runner_supports_existing_work_branch(runner):
            return ValueError(
                f"继续已有分支需要执行机器升级至 {domain_constants.RunnerVersionExistingWorkBranch} 或更新版本，请先更新 Runner"
            )
    return None


def resolve_runner_resume_session_id(run: Any, node_id: str, options: Any) -> str:
    option_id = (getattr(options, "resume_session_id", "") or "").strip()
    if option_id != "":
        return option_id
    nodes = getattr(run, "nodes", None) or {}
    node_run = nodes.get(node_id) if isinstance(nodes, dict) else None
    if node_run is not None:
        return (getattr(node_run, "resume_session_id", "") or "").strip()
    return ""


def _is_ssh_repo(repository: Any) -> bool:
    provider = (getattr(repository, "provider", "") or "").strip()
    clone_url = (getattr(repository, "clone_url", "") or "").strip()
    if provider == domain_constants.RepositoryProviderSSH:
        return True
    from hhcortex.gitwork import IsSSHReference

    return bool(IsSSHReference(clone_url))


def _runner_repository_from_context(repository: Any, run: Any) -> RunnerRepository:
    from .repository_workspace import repository_base_branch, should_shallow_clone

    return RunnerRepository(
        repository_id=getattr(repository, "repository_id", "") or "",
        name=getattr(repository, "name", "") or "",
        clone_url=getattr(repository, "clone_url", "") or "",
        ref=repository_base_branch(repository),
        work_branch=getattr(repository, "work_branch", "") or "",
        require_existing_work_branch=bool(getattr(repository, "require_existing_work_branch", False)),
        create_new_work_branch=bool(getattr(repository, "create_new_work_branch", False)),
        shallow_clone=bool(should_shallow_clone(repository)),
        preserve_checkout=bool(run_uses_conversation_workspace(run)),
        use_ssh=_is_ssh_repo(repository),
        dir=getattr(repository, "workspace_dir", "") or "",
    )


def bind_runner_repositories(
    invocation: RunnerInvocation | None,
    run: Any,
    git_user_name: str,
    git_user_email: str,
) -> RunnerInvocation | None:
    if is_evolution_replay(run):
        return invocation
    if invocation is None:
        return invocation
    ec = getattr(run, "execution_context", None)
    responsible_user_id = int(getattr(ec, "responsible_user_id", 0) or 0)
    invocation.git_user_name = (git_user_name or "").strip()
    invocation.git_user_email = (git_user_email or "").strip()
    invocation.git_http_user_id = responsible_user_id
    legacy = getattr(run, "repository", None)
    if (
        legacy is not None
        and (getattr(legacy, "clone_url", "") or "").strip() != ""
        and len(getattr(run, "repositories", None) or []) == 0
    ):
        invocation.repository = _runner_repository_from_context(legacy, run)
        invocation.repository.dir = ""
    entries = list(getattr(invocation, "repositories", None) or [])
    for rc in run_repositories(run):
        if (getattr(rc, "clone_url", "") or "").strip() == "":
            continue
        entries.append(_runner_repository_from_context(rc, run))
    invocation.repositories = entries
    if len(runner_invocation_git_ssh_remotes(invocation)) > 0:
        invocation.git_ssh_user_id = responsible_user_id
        if invocation.repository is not None and invocation.repository.use_ssh:
            invocation.repository.git_token = ""
        for repository in invocation.repositories:
            if repository.use_ssh:
                repository.git_token = ""
    return invocation


def _call_sink_now(sink: Any, event: TelemetryEvent) -> None:
    if sink is None:
        return
    result = sink(event)
    if inspect.isawaitable(result):
        try:
            asyncio.get_running_loop().create_task(result)
        except RuntimeError:
            close = getattr(result, "close", None)
            if callable(close):
                close()


def _json_object(data: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(data if isinstance(data, (str, bytes, bytearray)) else str(data))
    except Exception:
        return None
    if not isinstance(value, dict):
        return None
    return value


def bridge_runner_events_to_sink(task: Any, events: Any, after: int, sink: Any) -> int:
    if sink is None:
        for event in events or []:
            seq = int(getattr(event, "seq", 0) or 0)
            after = max(after, seq)
        return after
    invocation = getattr(task, "invocation", None)
    provider = getattr(task, "provider", "") or ""
    for event in events or []:
        seq = int(getattr(event, "seq", 0) or 0)
        if seq <= after:
            continue
        after = seq
        event_type = getattr(event, "type", "") or ""
        data = getattr(event, "data", "") or ""
        if event_type == "observation":
            payload = _json_object(data)
            if payload is None:
                continue
            try:
                observation = TelemetryEvent.from_wire(payload)
            except Exception:
                continue
            observation.timestamp = getattr(event, "ts", None)
            source = observation.source
            if source is None:
                source = TelemetrySource()
                observation.source = source
            if not (source.layer or ""):
                source.layer = "executor"
            if not (source.adapter or ""):
                source.adapter = "runner-v1"
            if not (source.provider or ""):
                source.provider = provider
            if not (observation.provider or ""):
                observation.provider = provider
            _call_sink_now(sink, observation)
            continue
        if event_type != "stdout" and event_type != "stderr":
            continue
        if invocation is not None:
            if event_type == "stderr":
                continue
            executor = getattr(invocation, "executor", None)
            protocol = (getattr(executor, "protocol", "") or "").strip().lower()
            if protocol in ("jsonl", "stream-json") and _is_valid_json(data):
                continue
        level = "error" if event_type == "stderr" else "info"
        _call_sink_now(
            sink,
            TelemetryEvent(
                timestamp=getattr(event, "ts", None),
                category="process",
                name="process." + event_type,
                phase="progress",
                level=level,
                message=data,
                provider=provider,
                source=TelemetrySource(layer="executor", adapter="runner-v1", provider=provider),
            ),
        )
    return after


def _is_valid_json(data: Any) -> bool:
    if not isinstance(data, (str, bytes, bytearray)) or len(data) == 0:
        return False
    try:
        json.loads(data)
    except Exception:
        return False
    return True


def runner_node_error(outputs: Any, message: str) -> BaseException:
    error = ValueError(message)
    state = ""
    if outputs is not None:
        state = getattr(outputs, "recovery_state", "") or ""
    if state != "":
        return with_run_recovery(error, state)
    legacy = NodeRun(status="waiting_approval", error=message)
    return with_run_recovery(error, node_run_effective_recovery_state(legacy))


def restore_runner_artifacts(
    sandbox_workspace: str,
    contracts: Any,
    uploaded: Any,
) -> None:
    if not contracts or not uploaded:
        return
    by_name: dict[str, Any] = {}
    for contract in contracts or []:
        by_name[getattr(contract, "name", "") or ""] = contract
    for name, content in uploaded.items():
        contract = by_name.get(name)
        if contract is None:
            continue
        contract_path = getattr(contract, "path", "") or ""
        if contract_path.strip() == "":
            continue
        relative = contract_path.replace("/", os.sep).replace("\\", os.sep)
        target = os.path.join(sandbox_workspace, relative)
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
        raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        with open(target, "wb") as handle:
            handle.write(raw)
        with contextlib.suppress(OSError):
            os.chmod(target, 0o644)
    return


# ---------------------------------------------------------------------------
# Mixin


def _task_lock(engine: Any) -> threading.Lock:
    lock = getattr(engine, "_runner_task_subs_lock", None)
    if lock is None:
        lock = threading.Lock()
        for attr in ("_runner_task_subs_lock", "runner_task_mu"):
            try:
                setattr(engine, attr, lock)
                break
            except Exception:
                continue
    return lock


def _task_subs(engine: Any) -> dict[str, set[asyncio.Event]]:
    subs = getattr(engine, "runner_task_subs", None)
    if subs is None:
        subs = {}
        try:
            engine.runner_task_subs = subs
        except Exception:
            pass
    return subs


def _ctx_canceled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for attr in ("canceled", "cancelled", "is_canceled", "is_cancelled"):
        value = getattr(ctx, attr, None)
        if isinstance(value, bool):
            if value:
                return True
        elif callable(value):
            try:
                if bool(value()):
                    return True
            except Exception:
                pass
    for attr in ("is_set", "done"):
        fn = getattr(ctx, attr, None)
        if callable(fn):
            try:
                if bool(fn()):
                    return True
            except Exception:
                pass
    return False


def _ctx_waitable(ctx: Any) -> Any:
    if ctx is None or callable(getattr(ctx, "get", None)):
        return None
    wait = getattr(ctx, "wait", None)
    if callable(wait):
        return wait
    return None


async def _emit_sink(sink: Any, event: TelemetryEvent) -> None:
    if sink is None:
        return
    await maybe_await(sink(event))


async def _wait_for_change(ctx: Any, changed: asyncio.Event, timeout: float) -> str:
    if _ctx_canceled(ctx):
        return "canceled"
    changed_task = asyncio.create_task(changed.wait())
    ctx_task: asyncio.Task[Any] | None = None
    wait_fn = _ctx_waitable(ctx)
    if wait_fn is not None:
        try:
            result = wait_fn()
            if inspect.isawaitable(result):
                ctx_task = asyncio.create_task(result)
            elif result:
                changed_task.cancel()
                return "canceled"
        except Exception:
            ctx_task = None
    tasks: list[asyncio.Task[Any]] = [changed_task]
    if ctx_task is not None:
        tasks.append(ctx_task)
    try:
        done, pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if ctx_task is not None and ctx_task in done:
            return "canceled"
        if _ctx_canceled(ctx):
            return "canceled"
        if changed_task in done:
            return "changed"
        return "timeout"
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _unwrap_tuple_result(value: Any) -> Any:
    if isinstance(value, tuple) and len(value) == 2:
        result, err = value
        if err is not None:
            if isinstance(err, BaseException):
                raise err
            raise RuntimeError(str(err))
        return result
    return value


def _fallback_executor_for_node(node: Any, agent: Any) -> Any:
    from hhcortex.repo.catalog import built_in_executors

    wanted = (
        (getattr(agent, "executor_id", "") or "")
        or (getattr(node, "executor_id", "") or "")
        or ""
    ).strip()
    if wanted == "":
        return None
    for executor in built_in_executors() or []:
        if executor.id == wanted or executor.kind == wanted:
            return executor
    return None


def _workspace_profile_fallback(engine: Any, run: Any) -> tuple[Any, Any]:
    """Local fallback for go workspaceSandboxProfile."""
    from hhcortex.domain.assets import validate_frozen_sandbox
    from hhcortex.domain.models import SandboxProfile
    from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID

    from .run_environment import sandbox_resources_from_snapshot

    wf = getattr(run, "workflow_snapshot", None)
    spec = getattr(wf, "sandbox_snapshot", None) if wf is not None else None
    if spec is None:
        sandbox_id = ((getattr(wf, "sandbox_profile_id", "") or "").strip()) or DEFAULT_SANDBOX_PROFILE_ID
        # repo_call is async; callers use the async helper below instead.
        raise RuntimeError(f"sandbox profile {go_quote(sandbox_id)} not found")
    profile = getattr(spec, "profile", None) or SandboxProfile()
    validate_frozen_sandbox(profile)
    return profile, sandbox_resources_from_snapshot(spec)


class RunnerDispatchMixin:
    """Runner task dispatch, script/gate execution and reconnect helpers."""

    # -- dispatch/control notifications ----------------------------------

    def set_runner_dispatch_notify(self, fn: Any) -> None:
        lock = getattr(self, "mu", None)
        if lock is not None:
            with lock:
                self.runner_dispatch_notify = fn
        else:
            self.runner_dispatch_notify = fn

    SetRunnerDispatchNotify = set_runner_dispatch_notify

    def notify_runner_dispatch(self, provider: str) -> None:
        lock = getattr(self, "mu", None)
        if lock is not None:
            with lock:
                fn = getattr(self, "runner_dispatch_notify", None)
        else:
            fn = getattr(self, "runner_dispatch_notify", None)
        if callable(fn):
            result = fn(provider)
            if inspect.isawaitable(result):
                try:
                    asyncio.get_running_loop().create_task(result)
                except RuntimeError:
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()

    NotifyRunnerDispatch = notify_runner_dispatch

    def set_runner_control_notify(self, fn: Any) -> None:
        lock = getattr(self, "mu", None)
        if lock is not None:
            with lock:
                self.runner_control_notify = fn
        else:
            self.runner_control_notify = fn

    SetRunnerControlNotify = set_runner_control_notify

    def notify_runner_control(self, runner_id: str, task_id: str, desired_state: str) -> None:
        lock = getattr(self, "mu", None)
        if lock is not None:
            with lock:
                fn = getattr(self, "runner_control_notify", None)
        else:
            fn = getattr(self, "runner_control_notify", None)
        if callable(fn) and (runner_id or "").strip() != "":
            result = fn(runner_id, task_id, desired_state)
            if inspect.isawaitable(result):
                try:
                    asyncio.get_running_loop().create_task(result)
                except RuntimeError:
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()

    NotifyRunnerControl = notify_runner_control

    async def cancel_runner_tasks_for_run(self, run_id: str) -> None:
        ids = await repo_call(self.repo, "cancel_runner_tasks_for_run", run_id, utcnow(), domain="runners")
        for task_id in ids or []:
            self.notify_runner_task_changed(task_id)
            task = await self._runner_task(task_id)
            if task is not None:
                self.notify_runner_control(task.lease_owner, task_id, task.desired_state)

    CancelRunnerTasksForRun = cancel_runner_tasks_for_run

    # -- repository helpers ----------------------------------------------

    async def _runner_by_id(self, runner_id: str) -> Runner | None:
        value = await repo_call(self.repo, "runner", runner_id, domain="runners")
        return value if not isinstance(value, tuple) else value[0]

    async def _runner_task(self, task_id: str) -> Any:
        value = await repo_call(self.repo, "runner_task", task_id, domain="runners")
        return value if not isinstance(value, tuple) else value[0]

    async def _runner_task_events_after(self, task_id: str, after: int) -> list[Any]:
        value = await repo_call(self.repo, "runner_task_events_after", task_id, after, domain="runners")
        return list(value or [])

    async def _flush_observations(self) -> None:
        fn = getattr(self, "flush_all_observations", None)
        if callable(fn):
            await maybe_await(fn())

    # -- capability/version checks ---------------------------------------

    async def require_runner_repository_capabilities(self, runner_id: str, repositories: Any) -> None:
        if (runner_id or "") == "" or len(repositories or []) == 0:
            return
        runner = await self._runner_by_id(runner_id)
        error = runner_repository_capability_error(runner or Runner(), repositories)
        if error is not None:
            raise error
        return

    RequireRunnerRepositoryCapabilities = require_runner_repository_capabilities

    async def require_runner_sandbox_version(self, runner_id: str, profile: Any) -> None:
        from hhcortex.domain.assets import sandbox_has_cpu_memory_limits

        if (runner_id or "") == "":
            return
        privileged = bool(getattr(profile, "privileged", False))
        has_limits = bool(sandbox_has_cpu_memory_limits(profile))
        if not privileged and not has_limits:
            return
        runner = await self._runner_by_id(runner_id)
        runner = runner or Runner()
        if has_limits and not runner_supports_docker_sandbox_limits(runner):
            raise ValueError(domain_constants.RunnerDockerSandboxLimitsUpgradeMessage)
        runner_validate_privileged_sandbox_version(runner, profile)
        return

    RequireRunnerSandboxVersion = require_runner_sandbox_version

    # -- sandbox profile/spec --------------------------------------------

    async def workspace_sandbox_profile(self, run: Any) -> tuple[Any, Any, Any]:
        from hhcortex.domain.assets import validate_frozen_sandbox
        from hhcortex.domain.models import SandboxProfile
        from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID

        from .run_environment import resolve_sandbox, sandbox_resources_from_snapshot

        wf = getattr(run, "workflow_snapshot", None)
        spec = getattr(wf, "sandbox_snapshot", None) if wf is not None else None
        if spec is None:
            sandbox_id = ((getattr(wf, "sandbox_profile_id", "") or "").strip()) or DEFAULT_SANDBOX_PROFILE_ID
            profile = await repo_call(self.repo, "workflow_sandbox", sandbox_id, domain="catalog")
            if profile is None:
                raise ValueError(f"sandbox profile {go_quote(sandbox_id)} not found")
            spec = resolve_sandbox(profile)
        profile = getattr(spec, "profile", None) or SandboxProfile()
        validate_frozen_sandbox(profile)
        return profile, sandbox_resources_from_snapshot(spec), None

    WorkspaceSandboxProfile = workspace_sandbox_profile

    async def _workspace_sandbox_profile(self, run: Any) -> tuple[Any, Any]:
        fn = getattr(self, "workspace_sandbox_profile", None)
        if callable(fn):
            result = await maybe_await(fn(run))
            if isinstance(result, tuple):
                if len(result) >= 3:
                    err = result[2]
                    if err is not None:
                        if isinstance(err, BaseException):
                            raise err
                        raise RuntimeError(str(err))
                    return result[0], result[1]
                if len(result) == 2:
                    if isinstance(result[1], BaseException):
                        raise result[1]
                    return result[0], result[1]
                return result[0], None
            return result, None
        from hhcortex.domain.assets import validate_frozen_sandbox
        from hhcortex.domain.models import SandboxProfile
        from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID

        from .run_environment import resolve_sandbox, sandbox_resources_from_snapshot

        wf = getattr(run, "workflow_snapshot", None)
        spec = getattr(wf, "sandbox_snapshot", None) if wf is not None else None
        if spec is None:
            sandbox_id = ((getattr(wf, "sandbox_profile_id", "") or "").strip()) or DEFAULT_SANDBOX_PROFILE_ID
            profile = await repo_call(self.repo, "workflow_sandbox", sandbox_id, domain="catalog")
            if profile is None:
                raise ValueError(f"sandbox profile {go_quote(sandbox_id)} not found")
            spec = resolve_sandbox(profile)
        profile = getattr(spec, "profile", None) or SandboxProfile()
        validate_frozen_sandbox(profile)
        from .run_environment import SandboxResources

        resources = sandbox_resources_from_snapshot(spec)
        if resources is None:
            resources = SandboxResources()
        return profile, resources

    async def _workspace_conversation_requirements(self, wf: Any, codex_login_relay: bool) -> Any:
        fn = getattr(self, "workspace_conversation_requirements", None)
        if callable(fn):
            return await maybe_await(fn(wf, codex_login_relay))
        from hhcortex.runtime.provider import merge_sandbox_requirements, provider_requirements

        from .assets import workflow_agent

        items: list[Any] = []
        for node in getattr(wf, "nodes", None) or []:
            if getattr(node, "type", "") != "agent":
                continue
            agent = await workflow_agent(self.repo, wf, getattr(node, "agent_id", ""))
            if agent is None:
                continue
            executor: Any = None
            try:
                from .sop_executors import workflow_node_executor

                result = await maybe_await(workflow_node_executor(self.repo, wf, node, agent))
                if isinstance(result, tuple) and len(result) == 2:
                    result, err = result
                    if err is not None:
                        continue
                executor = result
            except ModuleNotFoundError as exc:
                if "node_execute" not in (exc.name or ""):
                    continue
                executor = _fallback_executor_for_node(node, agent)
            except Exception:
                continue
            if executor is None:
                continue
            kind = getattr(executor, "kind", "") or ""
            requirements = provider_requirements(kind)
            requirements.runner_login_relay = bool(codex_login_relay and kind == "codex")
            items.append(requirements)
        return merge_sandbox_requirements(*items)

    async def runner_sandbox_spec(self, run: Any) -> Any:
        runner_id = (await maybe_await(self.default_execution_runner(run))) or ""
        repositories = run_repositories(run)
        if runner_id != "" and run_uses_conversation_workspace(run) and len(repositories) > 0:
            runner = await self._runner_by_id(runner_id)
            if runner is None or not runner_supports_conversation_sop_workspace(runner):
                raise ValueError(
                    "复用对话中的仓库检出需要执行机器升级至 "
                    f"{domain_constants.RunnerVersionConversationSOPWorkspace}"
                )
        await maybe_await(self.require_runner_repository_capabilities(runner_id, repositories))
        profile, resources = await self._workspace_sandbox_profile(run)
        await maybe_await(self.require_runner_sandbox_version(runner_id, profile))
        from .run_environment import resolved_sandbox_snapshot

        spec = resolved_sandbox_snapshot(profile, resources)
        codex_login_relay = False
        if (
            (getattr(profile, "driver", "") or "").strip() == domain_constants.SandboxDriverDocker
            and runner_id != ""
        ):
            runner = await self._runner_by_id(runner_id)
            if runner is not None:
                from .sop_executors import sop_runner_auth_mode

                codex_login_relay = (
                    sop_runner_auth_mode(run.execution_context, runner, "codex")
                    == domain_constants.RuntimeAuthLocal
                )
        requirements = await self._workspace_conversation_requirements(run.workflow_snapshot, codex_login_relay)
        sandbox_requirements = RunnerSandboxRequirements(
            private_home=bool(getattr(requirements, "private_home", False)),
            bun_fs=bool(getattr(requirements, "bun_fs", False)),
            runner_login_relay=bool(getattr(requirements, "runner_login_relay", False)),
        )
        for state in getattr(requirements, "cli_states", None) or []:
            sandbox_requirements.cli_states.append(
                RunnerCLIStateRequirement(
                    directory=getattr(state, "directory", ""),
                    files=list(getattr(state, "files", None) or []),
                )
            )
        spec.requirements = sandbox_requirements
        return spec

    RunnerSandboxSpec = runner_sandbox_spec

    # -- agent dispatch ---------------------------------------------------

    async def dispatch_runner_task(
        self,
        ctx: Any,
        runner_id: str,
        run: Any,
        node: Any,
        sb: Any,
        workspace: str,
        ex: Any,
        agent: Any,
        assets: Any,
        prompt: str,
        invocation_id: str,
        options: Any,
        sink: Any,
    ) -> str:
        if sb is None:
            sb = _NullRunEnvironment()
        repositories = run_repositories(run)
        await maybe_await(self.require_runner_repository_capabilities(runner_id, repositories))
        kind = getattr(ex, "kind", "") or ""
        await maybe_await(self.require_runner_provider(runner_id, kind))
        runner = (await self._runner_by_id(runner_id)) or Runner()
        ec = run.execution_context
        from .sop_executors import sop_runner_auth_mode

        auth_mode = sop_runner_auth_mode(ec, runner, kind)
        project_share = runner.owner_user_id > 0 and runner.owner_user_id != ec.responsible_user_id
        evolution = is_evolution_replay(run)
        if evolution and auth_mode != domain_constants.RuntimeAuthPersonal:
            raise ValueError("进化回放只允许个人模型 Key，不能使用执行机器的本机登录凭据")
        if evolution and not runner_supports_evolution_replay_disable_browser(runner):
            raise ValueError(
                "进化回放需要执行机器升级至 "
                f"{domain_constants.RunnerVersionEvolutionReplay} 或更新版本以禁用浏览器 MCP"
            )
        resume_session_id = resolve_runner_resume_session_id(run, node.id, options)
        gate_result_path = getattr(options, "gate_result_path", "") or ""
        gate_result_trimmed = gate_result_path.strip()
        disable_browser = bool(getattr(options, "disable_browser", False)) or evolution
        from .git_preparation_fallback import first_repository_agent

        invocation = RunnerInvocation(
            run_id=run.id,
            node_id=node.id,
            invocation_id=invocation_id or "",
            language=ec.language or "",
            resume_session_id=resume_session_id,
            executor=ex,
            agent=agent,
            assets=assets or AgentAssetBundle(),
            artifacts=list(getattr(node, "artifact_outputs", None) or []),
            human_context=getattr(run, "human_context", "") or "",
            credential_source=auth_mode,
            gate_result_path=gate_result_path,
            disable_browser=disable_browser,
            repository_preparation_fallback=bool(first_repository_agent(run.workflow_snapshot, node)),
        )
        if gate_result_trimmed != "":
            from .gate_submit import gate_result_contract

            invocation.artifacts.append(gate_result_contract(gate_result_path))
        creds = sb.credential_snapshot()
        if auth_mode == domain_constants.RuntimeAuthPersonal:
            if kind == "codex":
                codex = creds.codex
                if not (getattr(codex, "api_key", "") or "").strip():
                    if project_share:
                        raise ValueError("项目共享执行机器需要当前责任人的 Codex API Key，请在个人配置中填写")
                    raise ValueError(
                        "当前责任人未配置 Codex API Key：请先在个人配置中配置，或将执行机器认证方式切回本机登录"
                    )
                invocation.codex_api_key = codex.api_key
                invocation.codex_base_url = codex.base_url
                invocation.codex_context_window = int(getattr(options, "codex_context_window", 0) or 0)
            elif kind == "claude-code":
                claude = creds.claude_code
                if not (getattr(claude, "api_key", "") or "").strip():
                    if project_share:
                        raise ValueError("项目共享执行机器需要当前责任人的 Claude Code API Key，请在个人配置中填写")
                    raise ValueError(
                        "当前责任人未配置 Claude Code API Key：请先在个人配置中配置，或将执行机器认证方式切回本机登录"
                    )
                invocation.claude_code_api_key = claude.api_key
                invocation.claude_code_base_url = claude.base_url
            elif kind == "codebuddy":
                credential = creds.code_buddy
                if not (getattr(credential, "api_key", "") or "").strip():
                    raise ValueError("当前责任人未配置 CodeBuddy API Key：请先在个人配置中配置")
                runner_check_code_buddy_endpoint(
                    runner,
                    getattr(credential, "internet_environment", "") or "",
                    getattr(credential, "base_url", "") or "",
                )
                invocation.code_buddy_api_key = credential.api_key
                invocation.code_buddy_base_url = credential.base_url
                invocation.code_buddy_internet_environment = credential.internet_environment
            else:
                from hhcortex.runtime import agent_cli

                if agent_cli.is_agent_cli(kind):
                    cred = (getattr(creds, "agent_cli", None) or {}).get(kind)
                    api_key = getattr(cred, "api_key", "") if cred is not None else ""
                    if not (api_key or "").strip():
                        raise ValueError(
                            f"当前责任人未配置 {agent_cli.agent_cli_label(kind)} API Key：请先在个人配置中配置"
                        )
                    invocation.agent_cliapi_key = api_key
                    invocation.agent_cli_base_url = getattr(cred, "base_url", "") or ""
                    invocation.agent_cli_protocol = getattr(cred, "protocol", "") or ""
                    invocation.agent_cli_models = list(getattr(cred, "models", None) or [])
        bind_runner_repositories(invocation, run, creds.git_user_name, creds.git_user_email)
        node_run = (getattr(run, "nodes", None) or {}).get(node.id)
        from hhcortex.domain.preview_build import is_preview_build_node

        if is_preview_build_node(node.id) and node_run is not None:
            from hhcortex.domain.repository_preview import run_repository_preview_build

            invocation.repository_preview = run_repository_preview_build(run, node_run.attempt)
        reported = sb.reported_outputs(node.id) if hasattr(sb, "reported_outputs") else None
        await maybe_await(self.set_runner_artifact_inputs(run, node.id, invocation, reported))
        if reported is not None:
            from .execution_scope import normalize_execution_scope
            from .workspace_artifacts import artifact_output_files

            invocation.artifacts = []
            invocation.report_outputs = True
            output_files = artifact_output_files(run, node)
            if gate_result_trimmed != "":
                output_files = list(output_files) + [gate_result_trimmed]
            invocation.output_files = list(output_files)
            reported.require_fresh_outputs(invocation)
            invocation.recover_outputs = (
                invocation.repository_preview is None
                and normalize_execution_scope(getattr(node, "execution_scope", "") or "")
                != domain_constants.ExecutionScopeRepositories
            )
        mcp_assets = await self._resolve_script_mcp_assets(run)
        invocation.mcp_call_servers = list(getattr(mcp_assets, "mcp_servers", None) or [])
        task_id = f"rt-{time.time_ns()}-{safe_runner_path(node.id)}"
        task = RunnerTask(
            id=task_id,
            runner_id=runner_id,
            provider=kind,
            prompt=prompt or "",
            workspace=workspace or "",
            status=domain_constants.RunnerTaskQueued,
            max_attempts=1,
            run_id=run.id,
            node_id=node.id,
            invocation=invocation,
        )
        sandbox_spec = await maybe_await(self.runner_sandbox_spec(run))
        task.project_credential_ids = list(
            getattr(getattr(run, "workflow_snapshot", None), "project_credential_ids", None) or []
        )
        task.sandbox = sandbox_spec
        from .legacy_handoff import validate_runner_artifact_payload

        payload_error = validate_runner_artifact_payload(run, task)
        if payload_error is not None:
            raise payload_error
        await repo_call(self.repo, "put_runner_task", task, domain="runners")
        self.notify_runner_dispatch(kind)
        if sink is not None:
            await _emit_sink(
                sink,
                TelemetryEvent(
                    category="sandbox",
                    name="runner.dispatch",
                    phase="start",
                    message=f"任务下发到执行机器 {runner_id}（provider={kind} task={task_id}）",
                    attributes={"provider": kind, "runnerId": runner_id, "taskId": task_id},
                ),
            )
        final = _unwrap_tuple_result(await maybe_await(self.await_runner_task(ctx, task_id, sink)))
        if reported is not None:
            reported.absorb(final.outputs)
            await maybe_await(self.record_workspace_facts(run.id, final.outputs))
        status = getattr(final, "status", "") or ""
        if status == domain_constants.RunnerTaskSuccess:
            outputs = getattr(final, "outputs", None)
            if invocation.repository_preview is not None:
                if outputs is not None and getattr(outputs, "repository_preview", "") == domain_constants.PreviewSkipped:
                    from hhcortex.preview.path import ErrNoFrontendRepositories

                    raise ErrNoFrontendRepositories()
                if outputs is None or getattr(outputs, "repository_preview", "") != domain_constants.PreviewReady:
                    raise ValueError("执行机器未返回多仓库预览结果，请更新 Runner 后重试")
            if reported is None:
                try:
                    restore_runner_artifacts(
                        sb.workspace() if hasattr(sb, "workspace") else "",
                        invocation.artifacts,
                        getattr(final, "artifacts", None),
                    )
                except Exception as exc:
                    raise RuntimeError(f"restore runner artifacts: {exc}") from exc
            if sink is not None:
                artifacts = getattr(final, "artifacts", None) or {}
                count = len(artifacts) if hasattr(artifacts, "__len__") else 0
                await _emit_sink(
                    sink,
                    TelemetryEvent(
                        category="sandbox",
                        name="runner.completed",
                        phase="finish",
                        message=(
                            f"执行机器任务完成（task={getattr(final, 'id', '')} "
                            f"attempt={getattr(final, 'attempt', 0)} 产物 {count} 个）"
                        ),
                        attributes={
                            "taskId": getattr(final, "id", ""),
                            "attempt": getattr(final, "attempt", 0),
                            "artifacts": count,
                        },
                    ),
                )
            return getattr(final, "result", "") or ""
        if status == domain_constants.RunnerTaskFailed:
            message = (getattr(final, "error", "") or "").strip()
            if message.startswith(domain_constants.RunnerResultReportError + "："):
                from .node_outputs import ArtifactTransferError

                raise ArtifactTransferError(message)
            if message == "":
                message = "runner task failed"
            exit_code = getattr(final, "exit_code", None)
            if exit_code is not None:
                message = f"{message} (exit {exit_code})"
            git_http = getattr(creds, "git_http_credentials", None) or {}
            credential = git_http.get("github.com")
            if isinstance(credential, dict):
                token = credential.get("token", "")
            else:
                token = getattr(credential, "token", "")
            token_configured = (token or "").strip() != ""
            from .git_auth import explain_git_auth_failure

            error = runner_node_error(getattr(final, "outputs", None), message)
            wrapped = explain_git_auth_failure(error, token_configured)
            raise wrapped if wrapped is not None else error
        if status == domain_constants.RunnerTaskCanceled:
            raise ValueError("runner task canceled")
        raise ValueError(f"runner task ended in unexpected state {go_quote(status)}")

    DispatchRunnerTask = dispatch_runner_task

    async def dispatch_runner_script(
        self,
        ctx: Any,
        runner_id: str,
        run: Any,
        node_id: str,
        workspace: str,
        language: str,
        script: str,
        artifact_directory: str,
        artifacts: Any,
        sb: Any,
        git_token: str,
        git_user_name: str,
        git_user_email: str,
        assets: Any,
        sink: Any,
    ) -> str:
        if sb is None:
            sb = _NullRunEnvironment()
        artifacts = list(artifacts or [])
        await maybe_await(self.require_runner_repository_capabilities(runner_id, run_repositories(run)))
        await maybe_await(self.require_runner_provider(runner_id, "terminal"))
        command = script or ""
        if (language or "").strip().lower() == "python":
            command = "python3 -c " + shell_single_quote(script or "")
        assets = assets or AgentAssetBundle()
        artifact_directory = artifact_directory or ""
        invocation = RunnerInvocation(
            run_id=run.id,
            node_id=node_id,
            artifacts=artifacts,
            artifact_directory=artifact_directory,
            assets=assets,
            mcp_call_servers=list(getattr(assets, "mcp_servers", None) or []),
            human_context=getattr(run, "human_context", "") or "",
        )
        bind_runner_repositories(invocation, run, git_user_name, git_user_email)
        reported = sb.reported_outputs(node_id) if hasattr(sb, "reported_outputs") else None
        await maybe_await(self.set_runner_artifact_inputs(run, node_id, invocation, reported))
        if reported is not None:
            from .workspace_artifacts import artifact_rel_path

            invocation.artifacts = []
            invocation.artifact_directory = ""
            invocation.report_outputs = True
            output_files: list[str] = []
            for contract in artifacts:
                rel, ok = artifact_rel_path(artifact_directory, getattr(contract, "path", "") or "")
                if ok:
                    output_files.append(rel)
            invocation.output_files = output_files
            reported.require_fresh_outputs(invocation)
            invocation.recover_outputs = artifact_directory.strip() == ""
        task_id = f"rt-{time.time_ns()}-{safe_runner_path(node_id)}-script"
        task = RunnerTask(
            id=task_id,
            runner_id=runner_id,
            provider="terminal",
            command=command,
            workspace=workspace or "",
            status=domain_constants.RunnerTaskQueued,
            max_attempts=1,
            run_id=run.id,
            node_id=node_id,
            invocation=invocation,
        )
        task.sandbox = await maybe_await(self.runner_sandbox_spec(run))
        task.project_credential_ids = list(
            getattr(getattr(run, "workflow_snapshot", None), "project_credential_ids", None) or []
        )
        from .legacy_handoff import validate_runner_artifact_payload

        payload_error = validate_runner_artifact_payload(run, task)
        if payload_error is not None:
            raise payload_error
        await repo_call(self.repo, "put_runner_task", task, domain="runners")
        self.notify_runner_dispatch("terminal")
        if sink is not None:
            await _emit_sink(
                sink,
                TelemetryEvent(
                    category="sandbox",
                    name="runner.dispatch",
                    phase="start",
                    message=f"脚本下发到执行机器 {runner_id}（task={task_id}）",
                    attributes={"provider": "terminal", "runnerId": runner_id, "taskId": task_id},
                ),
            )
        final = _unwrap_tuple_result(await maybe_await(self.await_runner_task(ctx, task_id, sink)))
        if reported is not None:
            reported.absorb(final.outputs)
            await maybe_await(self.record_workspace_facts(run.id, final.outputs))
        status = getattr(final, "status", "") or ""
        if status == domain_constants.RunnerTaskSuccess:
            if reported is None:
                base = sb.workspace() if hasattr(sb, "workspace") else ""
                target_ws = os.path.join(base, artifact_directory.replace("/", os.sep).replace("\\", os.sep))
                try:
                    restore_runner_artifacts(target_ws, artifacts, getattr(final, "artifacts", None))
                except Exception as exc:
                    raise RuntimeError(f"restore runner script artifacts: {exc}") from exc
            return getattr(final, "result", "") or ""
        if status == domain_constants.RunnerTaskCanceled:
            raise ValueError("runner script canceled")
        message = (getattr(final, "error", "") or "").strip()
        if message.startswith(domain_constants.RunnerResultReportError + "："):
            from .node_outputs import ArtifactTransferError

            raise ArtifactTransferError(message)
        if message == "":
            message = (getattr(final, "result", "") or "").strip()
        if message == "":
            message = "script failed on runner"
        raise runner_node_error(getattr(final, "outputs", None), message)

    DispatchRunnerScript = dispatch_runner_script

    async def set_runner_artifact_inputs(
        self,
        run: Any,
        node_id: str,
        invocation: RunnerInvocation,
        reported: Any,
    ) -> None:
        if reported is not None:
            invocation.artifact_transfer = bool(getattr(reported, "transfer", False))
            invocation.inputs = list(getattr(reported, "inputs", None) or [])
            invocation.stale_inputs = list(getattr(reported, "stale_inputs", None) or [])
        if invocation.artifact_transfer:
            archived_inputs = await self._call_optional(
                ("runner_archived_inputs", "runnerArchivedInputs"), run, node_id
            )
            invocation.inputs = list(archived_inputs or []) + list(invocation.inputs or [])
        else:
            archived = await self._call_optional(
                ("legacy_archived_workspace_files", "legacyArchivedWorkspaceFiles"), run, node_id
            )
            invocation.archived_files = list(archived or [])

    SetRunnerArtifactInputs = set_runner_artifact_inputs

    async def _call_optional(self, names: tuple[str, ...], *args: Any) -> Any:
        for name in names:
            fn = getattr(self, name, None)
            if callable(fn):
                return await maybe_await(fn(*args))
        return None

    async def _resolve_script_mcp_assets(self, run: Any) -> Any:
        fn = getattr(self, "resolve_run_script_mcp_assets", None)
        if callable(fn):
            assets = await maybe_await(fn(run))
            if assets is not None:
                return assets
        return AgentAssetBundle()

    async def default_execution_runner(self, run: Any) -> str:
        ec = getattr(run, "execution_context", None)
        mode = getattr(ec, "execution_mode", "") or ""
        if mode == domain_constants.ExecutionModeCloud:
            return ""
        if mode == domain_constants.ExecutionModeRunner:
            return (getattr(ec, "execution_runner_id", "") or "").strip()
        if (getattr(ec, "execution_pool", "") or "") == domain_constants.ExecutionPoolProjectAuto:
            return ""
        value = await repo_call(
            self.repo, "default_runner", int(getattr(ec, "responsible_user_id", 0) or 0), domain="runners"
        )
        if isinstance(value, tuple):
            value = value[0]
        return str(value or "")

    DefaultExecutionRunner = default_execution_runner

    async def validate_execution_reconnect(self, run: Any, node_id: str) -> None:
        runner_id = (await maybe_await(self.default_execution_runner(run))) or ""
        if runner_id == "":
            return
        from .cloud_pool import is_pool_run

        if is_pool_run(run):
            return
        ec = run.execution_context
        if (getattr(ec, "execution_pool", "") or "") == domain_constants.ExecutionPoolProjectAuto:
            fn = getattr(self, "validate_auto_assign_binding", None)
            if callable(fn):
                await maybe_await(fn(run))
        runner = await self._runner_by_id(runner_id)
        if runner is None:
            raise ValueError(f"无法重连原执行环境：执行机器 {runner_id} 不存在")
        if runner.status != domain_constants.RunnerStatusOnline:
            raise ValueError(f"无法重连原执行环境：执行机器 {runner_id}（{runner.name}）当前离线")
        for node in getattr(run.workflow_snapshot, "nodes", None) or []:
            if getattr(node, "id", "") != node_id:
                continue
            provider = "terminal"
            if getattr(node, "type", "") not in ("script", "command", "approval"):
                from .assets import workflow_agent

                agent = await workflow_agent(self.repo, run.workflow_snapshot, getattr(node, "agent_id", ""))
                if agent is None:
                    raise ValueError(f"无法重连原执行环境：agent {getattr(node, 'agent_id', '')} 不存在")
                from .sop_executors import SOPExecutorUnconfiguredError, workflow_node_executor

                try:
                    executor = await maybe_await(
                        workflow_node_executor(self.repo, run.workflow_snapshot, node, agent)
                    )
                    if isinstance(executor, tuple) and len(executor) == 2:
                        executor, err = executor
                        if err is not None:
                            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
                except SOPExecutorUnconfiguredError:
                    return
                except ModuleNotFoundError as exc:
                    if "node_execute" not in (exc.name or ""):
                        raise ValueError(f"无法重连原执行环境：{exc}") from exc
                    executor = _fallback_executor_for_node(node, agent)
                    if executor is None:
                        return
                except Exception as exc:
                    raise ValueError(f"无法重连原执行环境：{exc}") from exc
                provider = getattr(executor, "kind", "") or ""
            if not runner_supports_provider(runner, provider):
                raise ValueError(f"无法重连原执行环境：执行机器 {runner_id} 不再提供 {provider}")
            return
        raise ValueError(f"无法重连原执行环境：快照中不存在节点 {node_id}")

    ValidateExecutionReconnect = validate_execution_reconnect

    async def queue_runner_run_cleanup(self, run: Any) -> None:
        runner_id = (await maybe_await(self.default_execution_runner(run))) or ""
        if runner_id == "":
            return
        task_id = "rt-cleanup-" + safe_runner_path(run.id)
        existing = await self._runner_task(task_id)
        if existing is not None and getattr(existing, "status", "") in _ACTIVE_TASK_STATUSES:
            return
        if await self._runner_by_id(runner_id) is None:
            return
        task = RunnerTask(
            id=task_id,
            runner_id=runner_id,
            provider="terminal",
            action=domain_constants.RunnerTaskActionCleanupRun,
            workspace=runner_run_workspace_rel(run.id),
            status=domain_constants.RunnerTaskQueued,
            max_attempts=3,
            run_id=run.id,
            sandbox=getattr(getattr(run, "workflow_snapshot", None), "sandbox_snapshot", None),
        )
        await repo_call(self.repo, "put_runner_task", task, domain="runners")
        self.notify_runner_dispatch("terminal")
        return

    QueueRunnerRunCleanup = queue_runner_run_cleanup

    async def queue_runner_preview_archive(self, run: Any, spec: Any) -> None:
        runner_id = (await maybe_await(self.default_execution_runner(run))) or ""
        if runner_id == "":
            raise ValueError("preview archive requires the original runner")
        task_id = "rt-preview-archive-" + safe_runner_path(run.id)
        existing = await self._runner_task(task_id)
        if existing is not None and getattr(existing, "status", "") in _ACTIVE_TASK_STATUSES:
            return
        if await self._runner_by_id(runner_id) is None:
            raise ValueError(f"preview archive runner {runner_id} is unavailable")
        from .workspace_owner import shares_workspace, workspace_run_id

        ec = run.execution_context
        if (
            shares_workspace(run)
            and (getattr(ec, "runner_workspace_layout", "") or "") == domain_constants.RunnerWorkspaceLayoutShared
        ):
            workspace_run = safe_runner_path(workspace_run_id(run))
            if isinstance(spec, dict):
                spec["workspaceRunId"] = workspace_run
            else:
                spec.workspace_run_id = workspace_run
        task = RunnerTask(
            id=task_id,
            runner_id=runner_id,
            provider="terminal",
            action=domain_constants.RunnerTaskActionArchivePreview,
            workspace=runner_preview_workspace_rel(run),
            status=domain_constants.RunnerTaskQueued,
            max_attempts=3,
            run_id=run.id,
            preview_archive=spec,
        )
        await repo_call(self.repo, "put_runner_task", task, domain="runners")
        self.notify_runner_dispatch("terminal")
        return

    QueueRunnerPreviewArchive = queue_runner_preview_archive

    async def dispatch_runner_command(
        self,
        ctx: Any,
        runner_id: str,
        run_id: str,
        node_id: str,
        workspace: str,
        command: str,
        gate_sink: Any,
    ) -> str:
        task = RunnerTask(
            id=f"rt-{time.time_ns()}-gate",
            runner_id=runner_id,
            provider="terminal",
            command=command,
            workspace=workspace or "",
            status=domain_constants.RunnerTaskQueued,
            max_attempts=1,
            run_id=run_id,
            node_id=node_id,
        )
        run = await repo_call(self.repo, "run_state", run_id, domain="runs")
        if run is not None:
            task.sandbox = await maybe_await(self.runner_sandbox_spec(run))
            task.invocation = await maybe_await(self.gate_command_invocation(run, node_id))
            task.project_credential_ids = list(
                getattr(getattr(run, "workflow_snapshot", None), "project_credential_ids", None) or []
            )
        await repo_call(self.repo, "put_runner_task", task, domain="runners")
        self.notify_runner_dispatch("terminal")
        if gate_sink is not None:
            await _emit_sink(
                gate_sink,
                TelemetryEvent(
                    category="process",
                    name="process.started",
                    phase="start",
                    message="门禁命令下发到执行器：" + (command or ""),
                ),
            )
        final = _unwrap_tuple_result(await maybe_await(self.await_runner_task(ctx, task.id, gate_sink)))
        status = getattr(final, "status", "") or ""
        if status == domain_constants.RunnerTaskSuccess:
            if gate_sink is not None:
                await _emit_sink(
                    gate_sink,
                    TelemetryEvent(
                        category="process",
                        name="process.finished",
                        phase="finish",
                        message="门禁在执行器上执行完成",
                    ),
                )
            return getattr(final, "result", "") or ""
        if status == domain_constants.RunnerTaskCanceled:
            raise ValueError("runner task canceled")
        message = (getattr(final, "error", "") or "").strip()
        if message == "":
            message = (getattr(final, "result", "") or "").strip()
        if message == "":
            message = "command failed on runner"
        raise runner_node_error(getattr(final, "outputs", None), message)

    DispatchRunnerCommand = dispatch_runner_command

    async def gate_command_invocation(self, run: Any, node_id: str) -> RunnerInvocation:
        assets = await self._resolve_script_mcp_assets(run)
        invocation = RunnerInvocation(
            run_id=run.id,
            node_id=node_id,
            assets=assets,
            mcp_call_servers=list(getattr(assets, "mcp_servers", None) or []),
        )
        creds: Any = None
        if getattr(self, "repo", None) is not None and run.execution_context.responsible_user_id > 0:
            try:
                creds = await repo_call(
                    self.repo,
                    "git_http_credential_secrets",
                    run.execution_context.responsible_user_id,
                    domain="users",
                )
            except AttributeError:
                creds = None
        identity = await self._resolve_git_identity(run, creds or {})
        bind_runner_repositories(
            invocation,
            run,
            getattr(identity, "name", "") or "",
            getattr(identity, "email", "") or "",
        )
        return invocation

    GateCommandInvocation = gate_command_invocation

    async def _resolve_git_identity(self, run: Any, creds: dict[str, Any]) -> Any:
        fn = getattr(self, "resolve_git_identity_for_run", None)
        if callable(fn):
            return await maybe_await(fn(run, creds))
        from . import git_auth

        resolver = getattr(git_auth, "resolve_git_identity_async", None)
        if callable(resolver):
            return await maybe_await(resolver(self.repo, run.execution_context.responsible_user_id))
        return git_auth.GitIdentity()

    # -- task notifications and waiting ----------------------------------

    def notify_runner_task_changed(self, task_id: str) -> None:
        with _task_lock(self):
            events = list(_task_subs(self).get(task_id, ()))
        for event in events:
            event.set()

    NotifyRunnerTaskChanged = notify_runner_task_changed

    def subscribe_runner_task(self, task_id: str) -> tuple[asyncio.Event, Any]:
        event = asyncio.Event()
        with _task_lock(self):
            subs = _task_subs(self)
            bucket = subs.setdefault(task_id, set())
            bucket.add(event)

        def unsubscribe() -> None:
            with _task_lock(self):
                subs = _task_subs(self)
                bucket = subs.get(task_id)
                if bucket is not None:
                    bucket.discard(event)
                    if not bucket:
                        subs.pop(task_id, None)

        return event, unsubscribe

    SubscribeRunnerTask = subscribe_runner_task

    async def await_runner_task(self, ctx: Any, task_id: str, sink: Any) -> Any:
        last_event_seq = 0
        last_status = ""

        async def report_status(task: Any) -> None:
            nonlocal last_status
            status = getattr(task, "status", "") or ""
            if sink is None or status == last_status:
                return
            last_status = status
            provider = getattr(task, "provider", "") or ""
            source = TelemetrySource(layer="executor", adapter="runner-v1", provider=provider)
            if status == domain_constants.RunnerTaskLeased:
                await _emit_sink(
                    sink,
                    TelemetryEvent(
                        category="sandbox",
                        name="runner.claimed",
                        phase="progress",
                        message="执行机器已领取任务，正在准备工作区和沙箱",
                        provider=provider,
                        source=source,
                    ),
                )
            elif status == domain_constants.RunnerTaskRunning:
                await _emit_sink(
                    sink,
                    TelemetryEvent(
                        category="process",
                        name="runner.started",
                        phase="start",
                        message="执行机器已启动任务",
                        provider=provider,
                        source=source,
                    ),
                )

        while True:
            current = await self._runner_task(task_id)
            if current is None:
                raise ValueError(f"runner task {task_id} disappeared")
            events = await self._runner_task_events_after(task_id, last_event_seq)
            last_event_seq = bridge_runner_events_to_sink(current, events, last_event_seq, sink)
            await report_status(current)
            if getattr(current, "status", "") in _TERMINAL_TASK_STATUSES:
                await self._flush_observations()
                return current
            changed, unsubscribe = self.subscribe_runner_task(task_id)
            try:
                current = await self._runner_task(task_id)
                if current is None:
                    raise ValueError(f"runner task {task_id} disappeared")
                events = await self._runner_task_events_after(task_id, last_event_seq)
                last_event_seq = bridge_runner_events_to_sink(current, events, last_event_seq, sink)
                await report_status(current)
                if getattr(current, "status", "") in _TERMINAL_TASK_STATUSES:
                    await self._flush_observations()
                    return current
                outcome = await _wait_for_change(ctx, changed, 1.0)
                if outcome == "canceled":
                    with contextlib.suppress(Exception):
                        await repo_call(self.repo, "cancel_runner_task", task_id, utcnow(), domain="runners")
                    raise _TaskAwaitCanceled("context canceled")
            finally:
                unsubscribe()

    AwaitRunnerTask = await_runner_task

    async def require_runner_provider(self, runner_id: str, provider: str) -> None:
        runner = await self._runner_by_id((runner_id or "").strip())
        if runner is None:
            raise ValueError(f"执行器 {runner_id} 不存在：请到「个人 → 执行器」页面重新绑定")
        if runner.status != domain_constants.RunnerStatusOnline:
            raise ValueError(f"执行器 {runner_id}（{runner.name}）当前离线，无法路由 {provider} 任务")
        if not runner_supports_provider(runner, provider):
            raise ValueError(
                f"执行器 {runner_id}（{runner.name}）未启用 {provider} CLI：请在执行器页面开启或改用云端 API Key 模式"
            )

    RequireRunnerProvider = require_runner_provider

    def record_workspace_facts(self, run_id: str, outputs: Any) -> None:
        if outputs is None:
            return
        facts = getattr(outputs, "facts", None)
        if facts is None:
            return
        facts_map = getattr(self, "workspace_facts", None)
        if facts_map is None:
            facts_map = {}
            try:
                self.workspace_facts = facts_map
            except Exception:
                return
        lock = getattr(self, "run_env_mu", None)
        if lock is not None:
            with lock:
                facts_map[run_id] = facts
        else:
            facts_map[run_id] = facts

    RecordWorkspaceFacts = record_workspace_facts


class _TaskAwaitCanceled(RuntimeError):
    """Raised when the context passed to await_runner_task is canceled."""


# Make cancellation catchable via the standard asyncio error name too.
_TaskAwaitCanceled.__name__ = _TASK_CANCELED_NAME


class _NullRunEnvironment:
    def workspace(self) -> str:
        return ""

    def reported_outputs(self, node_id: str) -> Any:
        return None

    def credential_snapshot(self) -> Any:
        from hhcortex.runtime.core import RunCredentials

        return RunCredentials()


safeRunnerPath = safe_runner_path
shellSingleQuote = shell_single_quote
runnerWorkspaceRel = runner_workspace_rel
runnerPreviewWorkspaceRel = runner_preview_workspace_rel
runnerRunWorkspaceRel = runner_run_workspace_rel
runnerRepositoryCapabilityError = runner_repository_capability_error
resolveRunnerResumeSessionID = resolve_runner_resume_session_id
bindRunnerRepositories = bind_runner_repositories
bridgeRunnerEventsToSink = bridge_runner_events_to_sink
runnerNodeError = runner_node_error
restoreRunnerArtifacts = restore_runner_artifacts

__all__ = [
    "RunnerDispatchMixin",
    "bindRunnerRepositories",
    "bind_runner_repositories",
    "bridgeRunnerEventsToSink",
    "bridge_runner_events_to_sink",
    "resolveRunnerResumeSessionID",
    "resolve_runner_resume_session_id",
    "restoreRunnerArtifacts",
    "restore_runner_artifacts",
    "runnerNodeError",
    "runnerPreviewWorkspaceRel",
    "runnerRepositoryCapabilityError",
    "runnerRunWorkspaceRel",
    "runnerWorkspaceRel",
    "runner_node_error",
    "runner_preview_workspace_rel",
    "runner_repository_capability_error",
    "runner_run_workspace_rel",
    "runner_workspace_rel",
]