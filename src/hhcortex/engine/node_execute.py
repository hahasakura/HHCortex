"""Node execution orchestration and the per-run scheduler loop.

The module exposes the mixin
``NodeExecuteMixin`` (composed by :class:`hhcortex.engine.engine.Engine`) and
a set of pure helpers: script route files, docker build telemetry labels,
gate command joining, loop messages and knowledge citation bookkeeping.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import logging
import posixpath
import threading
import time
from collections.abc import Callable
from typing import Any

from hhcortex.domain import assets as domain_assets
from hhcortex.domain import constants as domain_constants
from hhcortex.domain import preview as preview_rules
from hhcortex.domain.knowledge_ref import (
    has_knowledge_citation_markers,
    mark_knowledge_read_cited_sources,
)
from hhcortex.domain.repository_preview import run_repository_preview_build
from hhcortex.domain.run import (
    run_historical_group,
    run_is_workspace,
    run_repository_contexts,
    run_uses_conversation_workspace,
)
from hhcortex.domain.run_eval import (
    run_recovery_for_error,
    terminal_run_status,
    with_run_recovery,
)
from hhcortex.domain.workflow import approval_wait_reason, localized_template_role
from hhcortex.locale import text as locale_text
from hhcortex.repo.errors import RunLeaseLostError
from hhcortex.runtime.core import (
    BIND_GIT,
    BIND_MCP,
    CommandSpec,
    InvocationOptions,
)
from hhcortex.runtime.mcp_provision import provision_mcp_assets
from hhcortex.runtime.platform_mcp import MCPTarget, prepare_mcp_servers
from hhcortex.runtime.run_credentials_extra import command_spec_with_credential_env
from hhcortex.runtime.sandbox_docker import (
    dockerfile_reuses_runtime_image,
    is_cwd_mount_failure,
    refresh_workspace_git_tools,
)
from hhcortex.runtime.toolchain import isolated_runtime_image
from hhcortex.runtime.workspace_git import with_sandbox_git

from ._common import (
    maybe_await,
    shell_single_quote,
    sleep_seconds,
    utcnow,
)
from .align import align_only_run, auto_succeed_align_approvals
from .artifacts import (
    collect_artifacts_mode,
    materialize_inputs,
    required_node_artifacts,
    validate_artifact_outputs,
)
from .assets import knowledge_skipped_warning, workflow_agent
from .evolution_replay import apply_replay_agent, apply_replay_assets
from .execution_scope import (
    ExecutionTarget,
    bind_execution_target,
    execution_target_sink,
)
from .gate_bind import bind_verification_command
from .gate_mr import MR_PENDING_COMMAND, MRUnverifiableError, PushedWork, parse_mr_pending
from .gate_submit import (
    GATE_MISSING_RETRY_MARKER,
    VerificationRun,
    append_submit_gate_instruction,
    apply_gate_result,
    clear_gate_result,
    gate_result_path,
    read_gate_result_from,
)
from .git_auth import explain_git_auth_failure, with_git_identity, with_run_git_credentials
from .human_context import write_human_context_file
from .issue_assets import (
    join_artifact_contexts,
    materialize_issue_assets,
    runner_issue_asset_inputs,
)
from .lifecycle import (
    ALL_SINKS_SKIPPED_MESSAGE,
    FINISH_ALL_SINKS_SKIPPED,
    FINISH_FAILED_NODE,
    PIPELINE_FAILED_MESSAGE,
    continuing_interrupted_attempt,
    scheduled_integrate_pending,
    settle_status_for_completed_graph,
)
from .node_outcome import (
    NodeArtifactCommitError,
    allow_reject_on_failure,
    is_artifact_handoff_failure,
    is_max_turns_err,
    node_rejects,
    resolve_gate_on_failure,
    should_commit_node_outcome,
)
from .node_outputs import (
    ArchivedWorkspaceOutputs,
    recover_node_outputs,
    runner_artifact_inputs,
    track_replayed_outputs,
)
from .prompt import (
    append_artifact_contract,
    apply_prompt_placeholders,
    resolve_workflow_node_executor,
)
from .repository_workspace import prepare_repositories
from .runner_dispatch import runner_workspace_rel
from .sop_executors import (
    SOPExecutorUnconfiguredError,
)
from .workflow_graph import (
    all_routing_finished,
    all_succeeded,
    cancelled_node,
    has_failed,
    has_waiting,
    ready_nodes,
    workflow_for_run,
)
from .workflow_routing import (
    decide_node_route,
    frozen_artifact_contract_sources,
    missing_route_decision,
    missing_route_decision_message,
    missing_routing_role_fingerprint,
    node_readiness,
    propagate_skipped,
    route_edge_selected,
    route_labels,
)

_log = logging.getLogger(__name__)

# Node drain grace timeout: 15 seconds.
NODE_DRAIN_GRACE_TIMEOUT = 15.0

# Engine.execute runs on the scheduler context whose cancellation only
# comes from the scheduler itself; in Python the caller-provided asyncio task
# cancellation plays that role. The task-level cancel flag tracks cancellation
# for per-node checks.
_SCHEDULER_WAIT = 0.5
_RETRY_SLEEP = 0.08
_ORPHAN_RUNNING_TICKS = 10
_HUMAN_GATE_DETAIL_LIMIT = 300
_SCRIPT_TIMEOUT_NONE = None


def _node_retry_wait_seconds(nr: Any, now: dt.datetime) -> float:
    """Seconds until a pending node's interrupt backoff expires."""
    if nr is None or getattr(nr, "status", "") != "pending":
        return 0.0
    retry_at = getattr(nr, "next_retry_at", None)
    if not isinstance(retry_at, dt.datetime):
        return 0.0
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=dt.UTC)
    return max((retry_at - now).total_seconds(), 0.0)


# --- Pure helpers ---


def node_control_key(run: Any, node_id: str) -> str:
    """Control path key for one run and node."""
    from .workspace_owner import node_control_key as _owner_node_control_key

    return _owner_node_control_key(run, node_id)


def script_route_file(run: Any, node_id: str, attempt: int) -> str:
    """Return the script route file for a node."""
    digest = hashlib.sha256(node_control_key(run, node_id).encode("utf-8")).hexdigest()
    return f".agentflow/routes/{digest}/attempt-{int(attempt)}.json"


ScriptRouteFile = script_route_file


async def wait_group_with_grace(tasks: Any, grace: float) -> bool:
    """Await every task up to ``grace`` seconds.

    Returns ``True`` when all tasks finished in time, ``False`` when the grace
    period elapsed first.  The tasks keep running in the background.
    """
    pending = [t for t in list(tasks) if not t.done()]
    if not pending:
        return True
    if grace is None or grace <= 0:
        await asyncio.gather(*pending, return_exceptions=True)
        return True
    done, not_done = await asyncio.wait(pending, timeout=grace)
    del done
    return len(not_done) == 0


WaitGroupWithGrace = wait_group_with_grace


def docker_image_build_label(snap: Any) -> str:
    """Docker image build telemetry label."""
    dockerfile = getattr(snap, "dockerfile", None) if snap is not None else None
    if dockerfile is not None:
        name = (getattr(dockerfile, "name", "") or "").strip()
        if name:
            return name
        ident = (getattr(dockerfile, "id", "") or "").strip()
        if ident:
            return ident
    return "沙箱镜像"


DockerImageBuildLabel = docker_image_build_label


def dockerfile_id(snap: Any) -> str:
    """Stable Dockerfile identifier."""
    dockerfile = getattr(snap, "dockerfile", None) if snap is not None else None
    if snap is None or dockerfile is None:
        return ""
    return getattr(dockerfile, "id", "") or ""


DockerfileID = dockerfile_id


def format_elapsed_cn(seconds: float) -> str:
    """Format elapsed seconds for display."""
    value = float(seconds or 0)
    if value < 0:
        value = 0.0
    # Round to the nearest second.
    total = int(value + 0.5)
    if total < 60:
        return f"{total} 秒"
    minutes = total // 60
    rem = total % 60
    if rem == 0:
        return f"{minutes} 分钟"
    return f"{minutes} 分 {rem} 秒"


FormatElapsedCN = format_elapsed_cn


def script_language_label(language_name: str) -> str:
    """Label for the script language."""
    if language_name == "python":
        return "Python"
    return "Shell"


ScriptLanguageLabel = script_language_label


def lost_cli_session(output: str, err: BaseException | None) -> bool:
    """Detect a lost CLI session."""
    msg = (output or "").lower()
    if err is not None:
        msg += "\n" + str(err).lower()
    return (
        "no conversation found" in msg
        or "session not found" in msg
        or "no such session" in msg
        or "conversation does not exist" in msg
    )


LostCLISession = lost_cli_session


def clip_human_gate_detail(detail: str) -> str:
    """Clip human-gate detail text for display."""
    collapsed = " ".join((detail or "").split())
    if len(collapsed) <= _HUMAN_GATE_DETAIL_LIMIT:
        return collapsed
    return collapsed[:_HUMAN_GATE_DETAIL_LIMIT] + "…"


ClipHumanGateDetail = clip_human_gate_detail


def join_gate_commands(commands: list[str], artifacts: list[Any]) -> str:
    """Join gate commands for display."""
    bound: list[str] = []
    for cmd in commands or []:
        trimmed = (cmd or "").strip()
        if not trimmed:
            continue
        bound.append(bind_verification_command(trimmed, artifacts))
    if not bound:
        return ""
    if len(bound) == 1:
        return bound[0]
    return "set -e\n" + "\n".join(bound)


JoinGateCommands = join_gate_commands


def _lang_text(lang: Any, zh: str, en: str) -> str:
    code = lang if isinstance(lang, str) else str(lang or "")
    return locale_text(code, zh, en)


def agent_loop_skip_message(lang: Any, failed_action: str) -> str:
    """Message shown when an agent loop is skipped."""
    if (failed_action or "") == "":
        return _lang_text(
            lang,
            "本轮执行失败（不是门禁未通过），不进入自修正",
            "The executor failed. No verification gate requested self-correction.",
        )
    return (
        _lang_text(lang, "门禁失败策略为 ", "The gate failure policy is ")
        + failed_action
        + _lang_text(lang, "，跳过自修正", ". Skipping self-correction.")
    )


AgentLoopSkipMessage = agent_loop_skip_message


def agent_loop_human_message(
    lang: Any, iterations: int, max_iterations: int, failed_action: str
) -> str:
    """Message shown for an agent-loop human step."""
    if iterations >= max_iterations:
        return _lang_text(
            lang,
            "Agent 自修正次数已耗尽，转人工判断：",
            "The agent reached its self-correction limit. Requesting a human decision: ",
        )
    if (failed_action or "") == "":
        return _lang_text(
            lang,
            f"Agent 第 {iterations} 轮执行失败，未进入自修正，转人工判断：",
            f"The agent failed on attempt {iterations}. Requesting a human decision: ",
        )
    return _lang_text(
        lang,
        f"Agent 第 {iterations} 轮门禁未通过（失败策略为 {failed_action}），未进入自修正，转人工判断：",
        f"The gate failed on attempt {iterations} with failure policy {failed_action}. "
        "Requesting a human decision: ",
    )


AgentLoopHumanMessage = agent_loop_human_message


def mark_knowledge_reads_cited(
    reads: list[Any], attempt: int, output: str, artifacts: list[Any] | None
) -> None:
    """Mark knowledge reads as cited by the run."""
    from hhcortex.domain.models import KnowledgeCitationSource

    sources: list[Any] = [
        KnowledgeCitationSource(label="节点输出", content=output or "")
    ]
    for artifact in artifacts or []:
        label = (getattr(artifact, "path", "") or "").strip()
        if not label:
            label = (getattr(artifact, "name", "") or "").strip()
        sources.append(
            KnowledgeCitationSource(label=label, content=getattr(artifact, "content", "") or "")
        )
    for read in reads or []:
        if (getattr(read, "attempt", 0) or 0) != attempt:
            continue
        mark_knowledge_read_cited_sources(read, sources)


MarkKnowledgeReadsCited = mark_knowledge_reads_cited


def script_route_shell_prefix(run: Any, node_id: str, attempt: int) -> tuple[str, str, list[Any]]:
    """Build the route-file shell prelude and extra artifact contract."""
    route_file = script_route_file(run, node_id, attempt)
    directory = posixpath.dirname(route_file)
    prelude = (
        "mkdir -p "
        + shell_single_quote(directory)
        + " && rm -f "
        + shell_single_quote(route_file)
        + ' && export HHCORTEX_ROUTE_FILE="$PWD/'
        + route_file
        + '"\n'
    )
    contract = _artifact_contract("__hhcortex_route", route_file)
    return route_file, prelude, [contract]


def _artifact_contract(name: str, path: str) -> Any:
    from hhcortex.domain.models import ArtifactContract

    return ArtifactContract(name=name, path=path)


def _telemetry_event(**fields: Any) -> Any:
    from hhcortex.domain.models import TelemetryEvent

    return TelemetryEvent(**fields)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    err = getattr(ctx, "err", None)
    try:
        if callable(err):
            value = err()
            if value is not None:
                return True
        elif err:
            return True
    except Exception:
        return True
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return True
    return False


def _log_path(rel: str) -> str:
    return rel


def _workflow_agent(store: Any, wf: Any, agent_id: str) -> Any:
    return workflow_agent(store, wf, agent_id)


async def resolve_node_executor(store: Any, node: Any, agent: Any) -> Any:
    """Resolve the executor for a node."""
    executor_id = getattr(agent, "executor_id", "") or ""
    if not executor_id:
        executor_id = getattr(node, "executor_id", "") or ""
    if not executor_id:
        executor_id = "codebuddy"
    from hhcortex.repo import built_in_executor, built_in_executor_for_kind

    ex = built_in_executor(executor_id)
    if ex is None and executor_id == "mock":
        ex = await maybe_await(store.catalog.executor(executor_id))
    if ex is None:
        legacy = await maybe_await(store.catalog.executor(executor_id))
        if legacy is not None:
            ex = built_in_executor_for_kind(getattr(legacy, "kind", "") or "")
            if ex is not None and (getattr(agent, "model", "") or "").strip() == "" and (
                getattr(legacy, "model", "") or ""
            ).strip() != "":
                ex = _copy(ex)
                ex.model = legacy.model
    if ex is None:
        raise ValueError(f'executor "{executor_id}" not found (agent {getattr(agent, "id", "")})')
    ex = _copy(ex)
    if (getattr(agent, "model", "") or "").strip() != "":
        ex.model = agent.model
    if (getattr(agent, "effort", "") or "").strip() != "":
        ex.effort = agent.effort
    return ex


ResolveNodeExecutor = resolve_node_executor


def _copy(value: Any) -> Any:
    import copy

    return copy.copy(value)


async def workflow_sandbox_requirements(store: Any, wf: Any) -> Any:
    """Sandbox requirements for a workflow."""
    from hhcortex.runtime.provider import (
        merge_sandbox_requirements,
        provider_requirements,
    )

    requirements: list[Any] = []
    for node in getattr(wf, "nodes", None) or []:
        if getattr(node, "type", "") in ("script", "command", "approval", "sop"):
            continue
        agent = await maybe_await(workflow_agent(store, wf, node.agent_id))
        if agent is None:
            raise ValueError(f'agent "{node.agent_id}" not found')
        try:
            executor = await resolve_workflow_node_executor(store, wf, node, agent)
        except SOPExecutorUnconfiguredError:
            continue
        requirements.append(provider_requirements(getattr(executor, "kind", "") or ""))
    return merge_sandbox_requirements(*requirements)


WorkflowSandboxRequirements = workflow_sandbox_requirements


def _node_outputs(workspace: str, save: Any) -> Any:

    outputs = ArchivedWorkspaceOutputs(workspace, None, save)
    return outputs


def _runner_supports(runner: Any, name: str) -> bool:
    fn = getattr(runner, name, None)
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _supports_artifact_transfer(runner: Any) -> bool:
    fn = getattr(runner, "supports_artifact_transfer", None)
    if fn is not None:
        return _runner_supports(runner, "supports_artifact_transfer")
    return bool(getattr(runner, "artifact_transfer", False))


def _supports_integrate(runner: Any) -> bool:
    fn = getattr(runner, "supports_integrate", None)
    if fn is not None:
        return _runner_supports(runner, "supports_integrate")
    return bool(getattr(runner, "integrate", False))


def _supports_reported_outputs(runner: Any) -> bool:
    fn = getattr(runner, "supports_reported_outputs", None)
    if fn is not None:
        return _runner_supports(runner, "supports_reported_outputs")
    return bool(getattr(runner, "reported_outputs", False))


def _repo_call_names(repo: Any, names: tuple[str, ...], *args: Any, domain: str = "") -> Any:
    """Resolve a repo method by trying the domain repo then top-level names."""
    candidates: list[Any] = []
    if domain:
        sub = getattr(repo, domain, None)
        if sub is not None:
            candidates.append(sub)
    candidates.append(repo)
    for obj in candidates:
        for name in names:
            fn = getattr(obj, name, None)
            if callable(fn):
                return fn(*args)
    return None


async def _call_repo(repo: Any, names: tuple[str, ...], *args: Any, domain: str = "") -> Any:
    result = _repo_call_names(repo, names, *args, domain=domain)
    if result is None:
        return None
    return await maybe_await(result)


def _get_repo_method(repo: Any, names: tuple[str, ...], domain: str = "") -> Any:
    candidates: list[Any] = []
    if domain:
        sub = getattr(repo, domain, None)
        if sub is not None:
            candidates.append(sub)
    candidates.append(repo)
    for obj in candidates:
        for name in names:
            fn = getattr(obj, name, None)
            if callable(fn):
                return fn
    return None


async def _open_artifact_blob(repo: Any, run_id: str, blob_id: str) -> tuple[Any, bytes]:
    runs = getattr(repo, "runs", None) or repo
    open_blob = getattr(runs, "open_artifact_blob", None)
    if callable(open_blob):
        engine = getattr(runs, "engine", None)
        if engine is not None:
            async with engine.connect() as conn:
                return await open_blob(conn, run_id, blob_id)
        return await open_blob(run_id, blob_id)
    open_content = getattr(runs, "open_artifact_content", None)
    if callable(open_content):
        blob, body = await open_content(run_id, blob_id)
        return blob, body
    raise LookupError("artifact blob not found")


async def _open_artifact_content(repo: Any, run_id: str, artifact_id: str) -> tuple[Any, bytes]:
    runs = getattr(repo, "runs", None) or repo
    fn = getattr(runs, "open_artifact_content", None)
    if callable(fn):
        result = await maybe_await(fn(run_id, artifact_id))
        if isinstance(result, tuple) and len(result) == 2:
            return result
        return None, result
    raise LookupError("artifact not found")


async def _run_progress(self: Any, run_id: str) -> Any:
    store = getattr(self, "repo", None)
    if store is None:
        return None
    return await _call_repo(store, ("run_progress",), run_id, domain="runs")


async def _run_state(self: Any, run_id: str) -> Any:
    store = getattr(self, "repo", None)
    if store is None:
        return None
    return await _call_repo(store, ("run_state", "run_progress"), run_id, domain="runs")


async def _validate_shared_schedule(self: Any, run_obj: Any) -> None:
    """Validate shared-schedule references for a node."""
    shared_id = getattr(run_obj.execution_context, "shared_schedule_id", "") or ""
    if shared_id == "":
        return
    version = await _call_repo(
        self.repo,
        ("shared_schedule_version",),
        shared_id,
        getattr(run_obj.execution_context, "shared_schedule_version", 0) or 0,
        domain="shared_schedules",
    )
    if version is None:
        return
    await _call_repo(
        self.repo,
        ("validate_shared_schedule_assets",),
        version,
        domain="shared_schedules",
    )


DEFAULT_REPO_STATE_DELAY = 0.0


# ---------------------------------------------------------------------------
# Mixin
# ---------------------------------------------------------------------------


class NodeExecuteMixin:
    """Engine methods for node execution."""

    # -- docker image helpers -------------------------------------------------

    async def docker_image_needs_build(self, ctx: Any, snap: Any) -> bool:
        """Check whether a Docker image needs to be rebuilt."""
        dockerfile = getattr(snap, "dockerfile", None) if snap is not None else None
        if snap is None or dockerfile is None or (getattr(dockerfile, "content", "") or "").strip() == "":
            return True
        if dockerfile_reuses_runtime_image(dockerfile.content) and isolated_runtime_image(dockerfile) != "":
            return False
        sandboxes = getattr(self, "sandboxes", None)
        fn = getattr(sandboxes, "docker_image_cached", None)
        if fn is None:
            return True
        return not bool(await maybe_await(fn(ctx, dockerfile)))

    DockerImageNeedsBuild = docker_image_needs_build

    async def bind_docker_workspace(
        self, ctx: Any, run_id: str, node_id: str, snap: Any, sb: Any
    ) -> Any:
        """Bind a Docker workspace to the run."""
        building = await self.docker_image_needs_build(ctx, snap)
        if building:
            await self.observe(
                run_id,
                node_id,
                _telemetry_event(
                    category="sandbox",
                    name="sandbox.image.building",
                    phase="start",
                    message=(
                        f"首次运行：正在构建沙箱镜像（{docker_image_build_label(snap)}），"
                        "通常需要数分钟，完成后才会开始执行"
                    ),
                    attributes={"dockerfileId": dockerfile_id(snap)},
                ),
            )
            await self.flush_all_observations()
        started = time.monotonic()
        if int(getattr(sb, "active_executions", 0) or 0) == 0:
            err = await maybe_await(refresh_workspace_git_tools(ctx, sb))
            if isinstance(err, BaseException):
                return err
            if err is not None and not isinstance(err, (list, dict, str, bytes, int, float, bool)):
                return err
        try:
            await maybe_await(sb.bind_workspace(ctx))
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            return exc
        if building:
            elapsed = time.monotonic() - started
            await self.observe(
                run_id,
                node_id,
                _telemetry_event(
                    category="sandbox",
                    name="sandbox.image.ready",
                    phase="finish",
                    message=f"沙箱镜像已就绪，耗时 {format_elapsed_cn(elapsed)}",
                    attributes={"durationMs": int(elapsed * 1000), "dockerfileId": dockerfile_id(snap)},
                ),
            )
            await self.flush_all_observations()
        return None

    BindDockerWorkspace = bind_docker_workspace

    # -- scheduler loop -------------------------------------------------------

    async def execute(self, ctx: Any, run_id: str) -> None:
        """Run the per-run scheduler loop."""
        r = await _run_progress(self, run_id)
        if (
            r is None
            or run_is_workspace(r)
            or run_historical_group(r)
            or getattr(r, "status", "") == "queued"
            or getattr(r, "admission_state", "") == "unstarted"
        ):
            self.clear_running(run_id)
            return
        if not self.owns_run(r):
            status, msg, reason, done = settle_status_for_completed_graph(
                workflow_for_run(self.repo, r), r
            )
            if done and not (status == "succeeded" and scheduled_integrate_pending(r)):
                await self.finish_at_reason(run_id, r.generation, status, msg, reason)
            self.clear_running(run_id)
            return
        if getattr(r.execution_context, "evolution_replay_id", "") or getattr(
            r.execution_context, "is_evolution_replay", None
        ):
            try:
                await maybe_await(
                    self.validate_evolution_replay_definition(
                        workflow_for_run(self.repo, r), run_repository_contexts(r)
                    )
                )
            except Exception as exc:
                await self.finish_at(run_id, r.generation, "failed", str(exc))
                self.clear_running(run_id)
                return
        generation = r.generation
        lang = getattr(r.execution_context, "language", "") or ""
        cancel_event = asyncio.Event()
        loop_cancelled = False
        heartbeat_stop = asyncio.Event()

        async def _heartbeat() -> None:
            interval = (getattr(self, "lease_ttl", None) or dt.timedelta(seconds=30)).total_seconds() / 3
            if interval <= 0:
                interval = 1.0
            while not heartbeat_stop.is_set():
                try:
                    await asyncio.wait_for(heartbeat_stop.wait(), timeout=interval)
                    return
                except TimeoutError:
                    pass
                except asyncio.CancelledError:
                    return
                try:
                    await maybe_await(self.renew_run_lease(run_id, generation))
                except Exception:
                    cancel_event.set()
                    return
                try:
                    requested = bool(await maybe_await(self.run_control_requested(run_id)))
                except Exception:
                    requested = False
                if requested:
                    cancel_event.set()
                    return
                try:
                    await maybe_await(self.reconcile_node_executions(run_id))
                except Exception:
                    pass

        heartbeat_task = asyncio.create_task(_heartbeat())
        inflight: dict[str, bool] = {}
        inflight_mu = threading.Lock()
        wake = asyncio.Event()
        node_tasks: set[Any] = set()

        async def _stop_nodes() -> None:
            nonlocal loop_cancelled
            loop_cancelled = True
            cancel_event.set()
            for task in list(node_tasks):
                if not task.done():
                    task.cancel()
            if node_tasks:
                await wait_group_with_grace(list(node_tasks), NODE_DRAIN_GRACE_TIMEOUT)

        prepare_workspace = None
        prepare_once_done = False
        if self._borrows_conversation_workspace(r):
            async def _prepare_workspace() -> None:
                nonlocal prepare_once_done
                if prepare_once_done:
                    return None
                prepare_once_done = True
                return await maybe_await(self.prepare_borrowed_conversation_workspace(ctx, r))

            prepare_workspace = _prepare_workspace

        cancelled_flag = [False]

        def _on_schedule_cancel() -> None:
            cancelled_flag[0] = True
            if getattr(ctx, "_cancelled", lambda: False)():
                cancel_event.set()
                for task in list(node_tasks):
                    if not task.done():
                        task.cancel()

        def _spawn_node(node: Any) -> None:
            async def _runner() -> None:
                try:
                    await self.execute_node(ctx, run_id, wf, node, prepare_workspace)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _log.exception("node %s %s crashed: %s", run_id, getattr(node, "id", ""), exc)
                finally:
                    with inflight_mu:
                        inflight.pop(node.id, None)
                    wake.set()

            task = asyncio.create_task(_runner())
            node_tasks.add(task)
            task.add_done_callback(lambda _done, t=task: node_tasks.discard(t))

        orphan_running_ticks = 0
        try:
            while True:
                if cancel_event.is_set() or _ctx_cancelled(ctx):
                    await wait_group_with_grace(list(node_tasks), NODE_DRAIN_GRACE_TIMEOUT)
                    await maybe_await(self.finish_interrupted_at(run_id, generation))
                    return
                r = await _run_progress(self, run_id)
                if (
                    r is None
                    or terminal_run_status(getattr(r, "status", "") or "")
                    or run_is_workspace(r)
                    or run_historical_group(r)
                ):
                    return
                if getattr(r, "cancel_requested", False):
                    await _stop_nodes()
                    await self.finish_at(
                        run_id, generation, "cancelled", _lang_text(lang, "流水线已取消", "LOOP canceled.")
                    )
                    return
                if getattr(r, "pause_requested", False):
                    await _stop_nodes()
                    await self.pause_at(
                        run_id,
                        generation,
                        _lang_text(lang, "运行已由用户暂停", "The run was paused by the user."),
                    )
                    return
                if r.generation != generation or not self.owns_run(r):
                    return
                wf = workflow_for_run(self.repo, r)
                await maybe_await(self.reconcile_node_executions(run_id))
                missing_id = missing_route_decision(wf, r)
                if missing_id != "":
                    async def _mark_missing(current: Any) -> None:
                        if current.generation != generation or not self.owns_run(current):
                            return
                        ident = missing_route_decision(workflow_for_run(self.repo, current), current)
                        if ident == "":
                            return
                        nr = (current.nodes or {}).get(ident)
                        if nr is None:
                            return
                        nr.status = "failed"
                        nr.error = missing_route_decision_message(ident)
                        nr.finished_at = utcnow()
                        self.event(current, ident, "node.failed", nr.error)

                    await self.update_run_at(run_id, False, _mark_missing)
                    continue
                probe = _clone_run_for_skip(r)
                if propagate_skipped(wf, probe):
                    async def _apply_skips(current: Any, _wf: Any = wf) -> None:
                        if current.generation != generation or not self.owns_run(current):
                            return
                        before = {
                            ident: nr.status
                            for ident, nr in (current.nodes or {}).items()
                            if nr is not None
                        }
                        if propagate_skipped(_wf, current):
                            for ident, nr in (current.nodes or {}).items():
                                if (
                                    nr is not None
                                    and nr.status == "skipped"
                                    and before.get(ident) == "pending"
                                ):
                                    self.event(current, ident, "node.skipped", nr.skip_reason)

                    await self.update_run_at(run_id, False, _apply_skips)
                    continue
                ready: list[Any] = []
                now = utcnow()
                with inflight_mu:
                    for node in ready_nodes(wf, r):
                        if inflight.get(node.id):
                            continue
                        if _node_retry_wait_seconds((r.nodes or {}).get(node.id), now) > 0:
                            continue
                        ready.append(node)
                    running = len(inflight)
                if not ready and running > 0:
                    orphan_running_ticks = 0
                    await self._wait_for_wake(wake, cancel_event)
                    continue
                if not ready:
                    if all_succeeded(wf, r):
                        rework, err = await self._integrate_scheduled_run(run_id)
                        if err is not None:
                            await self.finish_at(
                                run_id,
                                generation,
                                "failed",
                                _lang_text(
                                    lang,
                                    "合入 integration 失败：",
                                    "Could not merge into the integration branch: ",
                                )
                                + str(err),
                            )
                            return
                        if rework:
                            continue
                        await maybe_await(self.record_undelivered_work(run_id))
                        await self.finish_at(
                            run_id,
                            generation,
                            "succeeded",
                            _lang_text(lang, "流水线执行完成", "LOOP completed."),
                        )
                        return
                    if all_routing_finished(wf, r):
                        await self.finish_at_reason(
                            run_id,
                            generation,
                            "failed",
                            ALL_SINKS_SKIPPED_MESSAGE,
                            FINISH_ALL_SINKS_SKIPPED,
                        )
                        return
                    if has_waiting(wf, r):
                        if align_only_run(r):
                            async def _auto_align(current: Any) -> None:
                                if auto_succeed_align_approvals(current, utcnow()):
                                    self.event(
                                        current,
                                        "",
                                        "gate.auto_approved",
                                        _lang_text(
                                            lang,
                                            "基线对齐无需人工确认，已自动通过",
                                            "Baseline alignment was approved automatically.",
                                        ),
                                    )

                            await self.update_run(run_id, _auto_align)
                            continue
                        parked = False
                        err = None
                        try:
                            async with self.state_mu:
                                parked, err = await _park_for_approval(self, r)
                        except Exception as exc:
                            err = exc
                        if err is not None:
                            _log.warning("park run %s for approval: %s", run_id, err)
                            await sleep_seconds(0.08)
                        if parked:
                            await maybe_await(self.publish(run_id))
                            return
                        continue
                    if has_failed(wf, r):
                        await self.finish_at_reason(
                            run_id,
                            generation,
                            "failed",
                            PIPELINE_FAILED_MESSAGE,
                            FINISH_FAILED_NODE,
                        )
                        return
                    cancel_node, cancelled = cancelled_node(wf, r)
                    if cancelled and cancel_node is not None:
                        await self.finish_at(
                            run_id,
                            generation,
                            "failed",
                            _lang_text(
                                lang,
                                "节点「" + cancel_node.name + "」已取消，流水线无法继续；请从该节点重跑",
                                f"Node {cancel_node.name!r} was canceled. Retry from that node to continue.",
                            ),
                        )
                        return
                    orphan_nodes = [
                        definition
                        for definition in (wf.nodes or [])
                        if (r.nodes or {}).get(definition.id) is not None
                        and (r.nodes or {}).get(definition.id).status in ("running", "pending_input")
                    ]
                    if orphan_nodes:
                        orphan_running_ticks += 1
                        if orphan_running_ticks >= _ORPHAN_RUNNING_TICKS:
                            orphan_running_ticks = 0

                            async def _converge_orphans(current: Any, _orphans: list[Any] = orphan_nodes) -> None:
                                if current.generation != generation or terminal_run_status(
                                    getattr(current, "status", "") or ""
                                ):
                                    return
                                now = utcnow()
                                for definition in _orphans:
                                    nr = (current.nodes or {}).get(definition.id)
                                    if nr is not None and nr.status in ("running", "pending_input"):
                                        nr.status = "failed"
                                        nr.activity = ""
                                        nr.error = _lang_text(
                                            lang,
                                            "执行器已退出但节点终态未能保存，已自动收敛为失败；请重试本节点",
                                            "The executor exited before the node result was saved. Retry this node.",
                                        )
                                        nr.finished_at = now
                                        self.event(current, definition.id, "node.failed", nr.error)

                            await self.update_run(run_id, _converge_orphans)
                            continue
                    else:
                        orphan_running_ticks = 0
                    retry_waits = [
                        _node_retry_wait_seconds(nr, now)
                        for nr in (r.nodes or {}).values()
                        if nr is not None
                    ]
                    retry_waits = [wait for wait in retry_waits if wait > 0]
                    if retry_waits:
                        await sleep_seconds(min(max(min(retry_waits), 0.1), 5.0))
                        continue
                    await sleep_seconds(_RETRY_SLEEP)
                    continue
                orphan_running_ticks = 0
                for node in ready:
                    with inflight_mu:
                        inflight[node.id] = True
                    _spawn_node(node)
        except BaseException:
            await wait_group_with_grace(list(node_tasks), NODE_DRAIN_GRACE_TIMEOUT)
            raise
        finally:
            heartbeat_stop.set()
            if not loop_cancelled:
                for task in list(node_tasks):
                    if not task.done():
                        task.cancel()
            with contextlib.suppress(Exception):
                await wait_group_with_grace(list(node_tasks), NODE_DRAIN_GRACE_TIMEOUT)
            heartbeat_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await heartbeat_task
            with contextlib.suppress(Exception):
                await _call_repo(
                    self.repo,
                    ("release_run_lease",),
                    run_id,
                    getattr(self, "instance_id", ""),
                    generation,
                    domain="runs",
                )
            mu = getattr(self, "mu", None)
            if mu is not None:
                with mu:
                    self.running.pop(run_id, None)
            else:
                self.running.pop(run_id, None)

    Execute = execute

    def _borrows_conversation_workspace(self, run: Any) -> bool:
        from .conversation_sop import borrows_conversation_workspace

        return borrows_conversation_workspace(run)

    async def _integrate_scheduled_run(self, run_id: str) -> tuple[bool, Any]:
        fn = getattr(self, "integrate_scheduled_run", None)
        if fn is None:
            return False, None
        result = await maybe_await(fn(run_id))
        if isinstance(result, tuple):
            if len(result) >= 2:
                return bool(result[0]), result[1]
            return bool(result[0]), None
        return bool(result), None

    async def _wait_for_wake(self, wake: asyncio.Event, cancel_event: asyncio.Event) -> None:
        waiters: list[Any] = [asyncio.create_task(wake.wait()), asyncio.create_task(cancel_event.wait())]
        try:
            _done, pending = await asyncio.wait(waiters, timeout=_SCHEDULER_WAIT, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            wake.clear()
        except BaseException:
            for task in waiters:
                task.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            raise

    # -- node execution -------------------------------------------------------

    async def execute_node(
        self,
        ctx: Any,
        run_id: str,
        wf: Any,
        node: Any,
        prepare_workspace: Any = None,
    ) -> None:
        """Execute one workflow node."""
        current_lease = await _run_progress(self, run_id)
        if current_lease is None or not self.owns_run(current_lease):
            return
        unlock = self.lock_node_exec(run_id, node.id)
        try:
            await self._execute_node_locked(
                ctx, run_id, wf, node, prepare_workspace, current_lease
            )
        finally:
            unlock()

    ExecuteNode = execute_node

    async def _execute_node_locked(
        self,
        ctx: Any,
        run_id: str,
        wf: Any,
        node: Any,
        prepare_workspace: Any,
        current_lease: Any,
    ) -> None:
        lang = getattr(current_lease.execution_context, "language", "") or ""
        execution_generation = current_lease.generation
        attempt_holder = {"value": 0}
        checked_role: list[Any] = [None]
        started = [False]

        def _start_node(r: Any) -> None:
            nr = (r.nodes or {}).get(node.id)
            if (
                _ctx_cancelled(ctx)
                or r.generation != execution_generation
                or not self.owns_run(r)
                or nr is None
                or nr.status != "pending"
            ):
                return
            ready, _skip, _reason = node_readiness(wf, r, node)
            if not ready:
                return
            if nr.error and is_cwd_mount_failure(RuntimeError(nr.error)):
                nr.status = "failed"
                self.event(r, node.id, "node.failed", nr.error)
                return
            if node.type == "agent":
                role_err: Exception | None = None
                expected = (getattr(wf, "routing_role_fingerprints", None) or {}).get(node.id, "")
                if expected != "":
                    try:
                        role = self._checked_routing_role_sync(wf, node, expected)
                        role_err = None
                        checked_role[0] = role
                    except Exception as exc:
                        role_err = exc
                elif nr.legacy_routing_replay and frozen_artifact_contract_sources(wf).get(node.id):
                    role_err = missing_routing_role_fingerprint(node.id)
                if role_err is not None:
                    nr.status = "failed"
                    nr.error = str(role_err)
                    nr.finished_at = utcnow()
                    nr.gate_result = None
                    self.event(r, node.id, "node.failed", nr.error)
                    return
            nr.legacy_routing_replay = False
            started[0] = True
            r.status = "running"
            nr.status = "running"
            nr.recovery_state = ""
            continuing = continuing_interrupted_attempt(nr)
            nr.next_retry_at = None
            if not continuing:
                nr.attempt = (nr.attempt or 0) + 1
                nr.output = ""
                nr.interrupt_retries = 0
                nr.interrupt_error = ""
            attempt_holder["value"] = nr.attempt or 0
            nr.started_at = utcnow()
            nr.gate_result = None
            nr.route_decision = None
            nr.skip_reason = ""
            self.event(r, node.id, "node.started", node.name + _lang_text(lang, " 开始执行", " started"))

        stored = await self.update_run_at(run_id, False, _start_node)
        if not stored or not started[0]:
            return
        execution_attempt = attempt_holder["value"]
        ctx, cancel_node = _make_node_context(ctx)
        registered = self.register_node_execution(
            run_id, node.id, execution_attempt, cancel_node
        )
        try:
            await self._run_node_body(
                ctx,
                lang,
                run_id,
                wf,
                node,
                prepare_workspace,
                current_lease,
                execution_attempt,
                execution_generation,
                checked_role[0],
            )
        finally:
            cancel_node()
            if callable(registered):
                registered()

    async def _run_node_body(
        self,
        ctx: Any,
        lang: Any,
        run_id: str,
        wf: Any,
        node: Any,
        prepare_workspace: Any,
        current_lease: Any,
        execution_attempt: int,
        execution_generation: int,
        checked_role: Any,
    ) -> None:
        async def fail_node(err: Any, allow_reject: bool) -> None:
            if err is None:
                return
            if _ctx_cancelled(ctx):
                return
            from hhcortex.runtime.sandbox_docker import is_sandbox_interrupt

            if is_sandbox_interrupt(err):
                await maybe_await(
                    self.requeue_interrupted_node(
                        run_id, node.id, execution_attempt, execution_generation, err
                    )
                )
                return
            await maybe_await(
                self.node_failed_at(
                    run_id, node, execution_attempt, execution_generation, err, allow_reject
                )
            )

        async def validate_shared_schedule(run_obj: Any) -> None:
            return await _validate_shared_schedule(self, run_obj)

        try:
            await validate_shared_schedule(current_lease)
        except Exception as exc:
            await fail_node(exc, False)
            return
        if getattr(current_lease.execution_context, "evolution_replay_id", ""):
            try:
                await maybe_await(
                    self.validate_evolution_replay_definition(wf, run_repository_contexts(current_lease))
                )
            except Exception as exc:
                await fail_node(exc, False)
                return
        if callable(prepare_workspace) and node.type != "approval":
            try:
                await maybe_await(prepare_workspace())
            except Exception as exc:
                await fail_node(
                    RuntimeError(
                        _lang_text(lang, "准备对话工作区：", "Prepare the conversation workspace: ")
                        + str(exc)
                    ),
                    False,
                )
                return
        if node.type == "sop":
            await maybe_await(
                self.execute_sop_node(ctx, run_id, wf, node, execution_attempt, execution_generation)
            )
            return
        if node.type == "approval":
            await self._execute_approval_node(lang, run_id, node)
            return
        await self._execute_graph_node(
            ctx,
            lang,
            run_id,
            wf,
            node,
            current_lease,
            execution_attempt,
            execution_generation,
            checked_role,
            fail_node,
        )

    async def _execute_approval_node(self, lang: Any, run_id: str, node: Any) -> None:
        auto = [False]

        def _mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node.id)
            if nr is None:
                return
            if r.sandbox_id:
                nr.sandbox_id = r.sandbox_id
            if not align_only_run(r):
                return
            nr.status = "succeeded"
            nr.finished_at = utcnow()
            self.event(
                r,
                node.id,
                "gate.auto_approved",
                _lang_text(
                    lang,
                    "基线对齐无需人工确认，已自动通过",
                    "Baseline alignment was approved automatically.",
                ),
            )
            auto[0] = True

        await self.update_run(run_id, _mutate)
        if auto[0]:
            return
        reason = _lang_text(lang, "等待人工批准", "Waiting for approval")
        latest = await _run_progress(self, run_id)
        if latest is not None:
            why = approval_wait_reason(latest, node.id)
            if why:
                reason += "：" + why
        await maybe_await(self.wait_approval(run_id, node, reason))

    # -- the big graph node body ----------------------------------------------

    async def _execute_graph_node(
        self,
        ctx: Any,
        lang: Any,
        run_id: str,
        wf: Any,
        node: Any,
        current_lease: Any,
        execution_attempt: int,
        execution_generation: int,
        checked_role: Any,
        fail_node: Any,
    ) -> None:
        from hhcortex.runtime.codebuddy_credential_error import (
            explain_code_buddy_credential_rejection,
        )
        from hhcortex.runtime.git_preparation_fallback import (
            git_preparation_fallback_prompt,
            verify_git_preparation,
        )

        async def _progress() -> Any:
            return await _run_progress(self, run_id)

        async def _state() -> Any:
            return await _run_state(self, run_id)

        async def _observe(name: str, **fields: Any) -> None:
            await self.observe(run_id, node.id, _telemetry_event(name=name, **fields))

        current = await _progress()
        try:
            current = await maybe_await(self.bind_pool_runner(ctx, current, node.id))
            if isinstance(current, tuple):
                current, err = current
                if err is not None:
                    raise err
        except Exception as exc:
            await fail_node(exc, False)
            return
        try:
            current = await maybe_await(self.resolve_deferred_sop_executor(current, node))
            if isinstance(current, tuple):
                current, err = current
                if err is not None:
                    raise err
        except Exception as exc:
            await fail_node(exc, node_rejects(node))
            return
        wf.executor_defaults = getattr(current.workflow_snapshot, "executor_defaults", None) or {}
        profile = None
        snapshot = getattr(current.workflow_snapshot, "sandbox_snapshot", None)
        if snapshot is not None:
            profile = snapshot.profile
        else:
            profile = await _call_repo(
                self.repo,
                ("workflow_sandbox",),
                getattr(wf, "sandbox_profile_id", "") or "",
                domain="catalog",
            )
            if profile is None:
                await fail_node(
                    ValueError(f'sandbox profile "{getattr(wf, "sandbox_profile_id", "")}" not found'),
                    node_rejects(node),
                )
                return
        try:
            domain_assets.validate_frozen_sandbox(profile)
        except Exception as exc:
            await fail_node(exc, False)
            return
        execution_runner = await maybe_await(self.default_execution_runner(current))
        try:
            await maybe_await(
                self.require_project_credential_runner(current.workflow_snapshot, execution_runner)
            )
        except Exception as exc:
            await fail_node(exc, False)
            return
        project_credential_note = ""
        credential_ids = getattr(current.workflow_snapshot, "project_credential_ids", None) or []
        if credential_ids:
            try:
                names = await _call_repo(
                    self.repo,
                    ("project_credential_variable_names",),
                    current.execution_context.project_id,
                    credential_ids,
                    domain="projects",
                )
            except Exception as exc:
                await fail_node(exc, False)
                return
            names = list(names or [])
            project_credential_note = _lang_text(
                lang,
                "\n\n项目凭据的环境变量为 %s。访问对应服务时从进程环境读取，避免输出变量值。",
                "\n\nProject credentials are available in these environment variables: %s. "
                "Read them from the process environment when connecting to their services. "
                "Never print their values.",
            ).replace("%s", _lang_text(lang, "、", ", ").join(names))
        if execution_runner == "":
            try:
                env = await maybe_await(self.resolve_run_project_credential_env(ctx, current))
            except Exception as exc:
                await fail_node(exc, False)
                return
            ctx = _with_project_credential_env(ctx, env)
        try:
            requirements = await workflow_sandbox_requirements(self.repo, wf)
        except Exception as exc:
            await fail_node(exc, node_rejects(node))
            return
        acquire_profile = profile
        if execution_runner != "":
            from hhcortex.domain.models import SandboxProfile

            acquire_profile = SandboxProfile(
                id=(profile.id or "") + "-runner-staging",
                name=(profile.name or "") + " staging",
                driver="local",
            )

        async def _on_busy() -> None:
            await _observe(
                "workspace.waiting",
                category="sandbox",
                phase="wait",
                message=_lang_text(lang, "等待工作区操作完成", "Waiting for workspace operations to finish"),
            )

        try:
            sb, created, err = await maybe_await(
                self.acquire_run_environment(ctx, current, acquire_profile, requirements, _on_busy)
            )
        except Exception as exc:
            sb, created, err = None, False, exc
        if err is not None or sb is None:
            await fail_node(err or RuntimeError("run environment unavailable"), node_rejects(node))
            return
        if created:
            root = ""
            sandboxes = getattr(self, "sandboxes", None)
            root_fn = getattr(sandboxes, "root", None)
            if callable(root_fn):
                root = root_fn()
            elif isinstance(root_fn, str):
                root = root_fn
            elif root_fn is None and sandboxes is not None:
                getter = getattr(sandboxes, "get_root", None)
                if callable(getter):
                    root = getter()
            await _observe(
                "sandbox.created",
                category="sandbox",
                phase="start",
                message=sb.id(),
                attributes={
                    "profileId": profile.id,
                    "driver": profile.driver,
                    "instanceId": getattr(self, "instance_id", ""),
                    "workspaceHost": getattr(self, "workspace_host", ""),
                    "workspaceRoot": root,
                },
            )

        def _assign_sandbox(r: Any) -> None:
            r.sandbox_id = sb.id()
            nr = (r.nodes or {}).get(node.id)
            if nr is not None:
                nr.sandbox_id = sb.id()

        await self.update_run(run_id, _assign_sandbox)

        node_mu = getattr(sb, "node_mu", None)
        preparing = [True]
        if node_mu is not None:
            await node_mu.acquire()

        def _sink(event: Any) -> Any:
            return self._observe_sync(run_id, node.id, event)

        async def gate_exec(command: str, target: ExecutionTarget, gate_sink: Any) -> str:
            is_replay = bool(getattr(current.execution_context, "evolution_replay_id", ""))
            bindings = [] if is_replay else [BIND_GIT, BIND_MCP]
            spec = CommandSpec(
                argv=["sh", "-lc", bind_execution_target(command, target)],
                provider="verification",
                own_process_group=True,
                credential_bindings=list(bindings),
                network_isolated=is_replay,
            )
            spec = command_spec_with_credential_env(
                spec, getattr(node, "credential_env", None) or {}, sb.credential_snapshot()
            )
            result = await sb.exec(ctx, spec, gate_sink)
            if isinstance(result, tuple):
                return result[0], result[1]
            return result, None

        try:
            current = await _progress()
            runner_id = await maybe_await(self.default_execution_runner(current))
            runner = None
            if runner_id != "":
                runner = await _call_repo(self.repo, ("runner",), runner_id, domain="runners")
                if isinstance(runner, tuple):
                    runner = runner[0]
            legacy_runner = runner_id != "" and runner is not None and not _supports_artifact_transfer(runner)
            if legacy_runner:
                current = await _state()
                if current is None:
                    await fail_node(
                        RuntimeError(
                            _lang_text(
                                lang,
                                "读取旧版执行机器所需的产物归档失败",
                                "Could not read the artifact archive required by the legacy runner.",
                            )
                        ),
                        False,
                    )
                    return
            elif hasattr(self, "load_handoff_text"):
                await maybe_await(self.load_handoff_text(current, wf, node.id))
            creds = sb.credential_snapshot()
            git_token = _github_token(creds)
            ctx = with_run_git_credentials(ctx, creds)
            ctx = _with_ssh_keys(ctx, creds)
            ctx = with_git_identity(
                ctx,
                getattr(creds, "git_user_name", "") or "",
                getattr(creds, "git_user_email", "") or "",
            )
            conversation = run_uses_conversation_workspace(current)
            staging_checkout = True
            if runner_id != "":
                staging_checkout = not conversation and not _supports_integrate(runner)
            from hhcortex.runtime.repository_cache import with_repository_cache_in

            checkout_ctx = with_repository_cache_in(ctx, sb.unwrap())
            if conversation:
                checkout_ctx = with_sandbox_git(ctx, sb.unwrap(), creds)
            repository_fallback = [""]

            async def _prepare_repos() -> None:
                if not staging_checkout:
                    return
                try:
                    await prepare_repositories(
                        checkout_ctx,
                        sb.workspace(),
                        run_repository_contexts(current),
                        conversation,
                    )
                except Exception as exc:
                    raise explain_git_auth_failure(
                        RuntimeError("repository checkout: " + str(exc)),
                        git_token.strip() != "" or bool(getattr(creds, "git_http_credentials", None)),
                    ) from exc
                for rc in run_repository_contexts(current):
                    await _observe(
                        "repository.checked_out",
                        category="sandbox",
                        phase="finish",
                        message=f"{rc.name} @ {rc.work_branch}",
                        attributes={
                            "repositoryId": rc.repository_id,
                            "repositoryDir": rc.workspace_dir,
                            "baseBranch": rc.base_branch,
                            "workBranch": rc.work_branch,
                        },
                    )
                return

            try:
                await sb.prepare_repositories_once(_prepare_repos)
            except Exception as exc:
                from hhcortex.gitwork import ErrWorkBranchExists

                if (
                    _ctx_cancelled(ctx)
                    or isinstance(exc, _class(ErrWorkBranchExists))
                    or not _first_repository_agent(wf, node)
                ):
                    await fail_node(exc, node_rejects(node))
                    return
                repository_fallback[0] = str(exc)
                await _observe(
                    "repository.preparation.fallback",
                    category="sandbox",
                    phase="progress",
                    level="warn",
                    message=_lang_text(
                        lang,
                        "平台仓库准备失败，交给首个 Agent 节点处理：",
                        "Repository setup failed. Passing it to the first agent node: ",
                    )
                    + repository_fallback[0],
                )
            from .legacy_handoff import validate_sop_handoff_artifacts

            handoff_err = validate_sop_handoff_artifacts(current)
            if handoff_err is not None:
                await fail_node(handoff_err, False)
                return
            issue_assets: list[Any] = []
            if getattr(current.execution_context, "issue_id", ""):
                try:
                    issue_assets = list(
                        await _call_repo(self.repo, ("run_issue_assets",), run_id, domain="runs") or []
                    )
                except Exception as exc:
                    await fail_node(
                        RuntimeError("load frozen issue attachments: " + str(exc)), node_rejects(node)
                    )
                    return
            reported: Any = None
            artifact_context = ""
            if runner is not None and _supports_reported_outputs(runner):
                artifact_context, inputs, stale_inputs = runner_artifact_inputs(
                    wf, node, current, _supports_artifact_transfer(runner)
                )
                issue_ctx, issue_files = runner_issue_asset_inputs(
                    issue_assets, _supports_artifact_transfer(runner)
                )
                artifact_context = join_artifact_contexts(artifact_context, issue_ctx)
                inputs = list(inputs) + list(issue_files)
                reported = sb.begin_reported_outputs(node.id, inputs)
                reported.transfer = _supports_artifact_transfer(runner)
                reported.stale_inputs = stale_inputs

                def _open_blob(blob_id: str) -> Any:
                    return _open_artifact_blob(self.repo, run_id, blob_id)

                reported.open_blob = _open_blob
            else:
                from hhcortex.runtime.materialize import ensure_control_root

                try:
                    ensure_control_root(sb.workspace())
                except Exception as exc:
                    await fail_node(
                        RuntimeError("prepare AgentFlow control root: " + str(exc)),
                        node_rejects(node),
                    )
                    return

                async def _open_content(artifact_id: str) -> Any:
                    _art, body = await _open_artifact_content(self.repo, run_id, artifact_id)
                    return body

                try:
                    artifact_context = await materialize_inputs(
                        sb.workspace(), wf, node, current, _open_content
                    )
                except Exception as exc:
                    await fail_node(RuntimeError("artifact handoff: " + str(exc)), node_rejects(node))
                    return
                issue_ctx, issue_err = materialize_issue_assets(sb.workspace(), issue_assets)
                if issue_err is not None:
                    await fail_node(
                        RuntimeError("issue attachments handoff: " + str(issue_err)),
                        node_rejects(node),
                    )
                    return
                artifact_context = join_artifact_contexts(artifact_context, issue_ctx)
                try:
                    write_human_context_file(sb.workspace(), getattr(current, "human_context", "") or "")
                except Exception as exc:
                    await fail_node(RuntimeError("write human context: " + str(exc)), node_rejects(node))
                    return
            if artifact_context != "":
                await _observe(
                    "artifact.inputs.materialized",
                    category="artifact",
                    phase="finish",
                    message=artifact_context,
                )
            if reported is None:
                try:
                    await maybe_await(
                        self.restore_local_archived_outputs(ctx, sb.workspace(), current, node.id)
                    )
                except Exception as exc:
                    await fail_node(
                        RuntimeError("restore archived outputs: " + str(exc)), node_rejects(node)
                    )
                    return

            def _save_blob(blob_id: str, data: Any) -> Any:
                runs = getattr(self.repo, "runs", None) or self.repo
                fn = getattr(runs, "save_artifact_blob", None)
                if fn is None:
                    raise RuntimeError("save_artifact_blob unavailable")
                return fn(run_id, blob_id, data)

            workspace_outputs = ArchivedWorkspaceOutputs(sb.workspace(), None, _save_blob)
            retro_workspace = sb.workspace()
            outputs: Any = workspace_outputs
            if reported is not None:
                outputs = reported
                retro_workspace = ""
            if (sb.driver() or "").strip().lower() == "docker":
                bind_err = await self.bind_docker_workspace(
                    ctx, run_id, node.id, getattr(current.workflow_snapshot, "sandbox_snapshot", None), sb
                )
                if bind_err is not None:
                    await fail_node(
                        RuntimeError("bind docker workspace after checkout: " + str(bind_err)),
                        node_rejects(node),
                    )
                    return
            repository_preview = None
            local_preview_build = None
            if preview_rules.is_preview_build_node(node.id):
                repository_preview = run_repository_preview_build(current, execution_attempt)
            if preview_rules.is_preview_build_node(node.id) and repository_preview is None:
                found, evidence = False, ""
                facts_ok = False
                facts = None
                if reported is not None:
                    facts_map = getattr(self, "workspace_facts", None)
                    lock = getattr(self, "run_env_mu", None)
                    if lock is not None:
                        with lock:
                            facts = facts_map.get(run_id) if facts_map else None
                    elif facts_map:
                        facts = facts_map.get(run_id)
                    facts_ok = facts is not None
                if reported is not None and facts_ok:
                    found = bool(getattr(facts, "frontend", False))
                    evidence = getattr(facts, "frontend_evidence", "") or ""
                elif reported is not None:
                    found = True
                else:
                    found, evidence = _detect_frontend_project(sb.workspace())
                if not found:
                    await self.complete_skipped_preview_build(
                        run_id, node, execution_generation, execution_attempt, current, evidence
                    )
                    return
            if repository_fallback[0] == "" and hasattr(self, "prepare_node_workspace"):
                _status, preparation_err = await maybe_await(self.prepare_node_workspace(ctx, current, sb))
                if preparation_err is not None:
                    if (
                        await maybe_await(self.default_execution_runner(current)) == ""
                        or not _first_repository_agent(wf, node)
                        or "repositories" not in str(preparation_err)
                        or _ctx_cancelled(ctx)
                    ):
                        await fail_node(preparation_err, node_rejects(node))
                        return
                    repository_fallback[0] = str(preparation_err)
            if repository_preview is not None and runner_id == "" and repository_fallback[0] == "":
                try:
                    local_preview_build = _inspect_repository_build(sb.workspace(), repository_preview)
                except Exception as exc:
                    from hhcortex.preview.path import ErrNoFrontendRepositories

                    if isinstance(exc, ErrNoFrontendRepositories):
                        await self.complete_skipped_preview_build(
                            run_id,
                            node,
                            execution_generation,
                            execution_attempt,
                            current,
                            str(exc),
                        )
                        return
                    await fail_node(exc, False)
                    return
            sb.active_executions = int(getattr(sb, "active_executions", 0) or 0) + 1
            if repository_fallback[0] == "":
                preparing[0] = False
                if node_mu is not None:
                    node_mu.release()

            async def complete_repository_fallback() -> Exception | None:
                if repository_fallback[0] == "":
                    return None
                if await maybe_await(self.default_execution_runner(current)) == "":
                    try:
                        prep_err = await maybe_await(
                            verify_git_preparation(
                                checkout_ctx, sb.workspace(), run_repository_contexts(current)
                            )
                        )
                    except Exception as exc:
                        prep_err = exc
                    if prep_err is not None and isinstance(prep_err, BaseException):
                        return RuntimeError(
                            _lang_text(
                                lang,
                                "Agent 仓库准备兜底校验失败: ",
                                "The agent checkout failed verification: ",
                            )
                            + str(prep_err)
                        )
                if hasattr(self, "prepare_node_workspace"):
                    _status, prep_err = await maybe_await(self.prepare_node_workspace(ctx, current, sb))
                    if prep_err is not None and isinstance(prep_err, BaseException):
                        return prep_err
                sb.repositories_prepared = True
                repository_fallback[0] = ""
                preparing[0] = False
                if node_mu is not None:
                    node_mu.release()
                await _observe(
                    "repository.preparation.recovered",
                    category="sandbox",
                    phase="finish",
                    message=_lang_text(
                        lang,
                        "Agent 已完成仓库准备，冻结仓库和工作分支校验通过",
                        "The agent verified the expected repository and work branch.",
                    ),
                )
                return None

            default_failure = "reject" if node_rejects(node) else "fail"
            gates: list[VerificationRun] = []
            effective_node = node
            max_iterations = 1
            loop_on_exhausted = "fail"
            loop_feedback = ""
            invocation_seq = [0]
            requires_submit = False
            err: BaseException | None = None

            if node.type in ("script", "command"):
                async def run_once(_feedback: str) -> tuple[str, BaseException | None]:
                    nonlocal gate_exec
                    if reported is not None:
                        reported.reset()
                    script = getattr(node, "script", "") or ""
                    script_lang = getattr(node, "script_language", "") or ""
                    if node.type == "command":
                        script = getattr(node, "command", "") or ""
                        script_lang = "shell"
                    script_started = time.monotonic()
                    command = script
                    if script_lang == "python":
                        command = "python3 -c " + shell_single_quote(script)
                    output_contracts = list(getattr(effective_node, "artifact_outputs", None) or [])
                    if route_labels(wf, node.id):
                        _route_file, prelude, extra = script_route_shell_prefix(
                            current, node.id, execution_attempt
                        )
                        command = prelude + command
                        output_contracts = output_contracts + extra
                    script_assets = await maybe_await(self.resolve_run_script_mcp_assets(current))

                    async def _run_store(target: ExecutionTarget) -> tuple[str, BaseException | None]:
                        bound = bind_execution_target(command, target)
                        target_sink = execution_target_sink(_sink, target)
                        machine = await maybe_await(self.default_execution_runner(current))
                        if machine != "":
                            workspace = runner_workspace_rel(current, node.id)
                            creds_now = sb.credential_snapshot()
                            return (
                                await maybe_await(
                                    self.dispatch_runner_script(
                                        ctx,
                                        machine,
                                        current,
                                        node.id,
                                        workspace,
                                        "shell",
                                        bound,
                                        target.directory(),
                                        output_contracts,
                                        sb,
                                        _github_token(creds_now),
                                        getattr(creds_now, "git_user_name", "") or "",
                                        getattr(creds_now, "git_user_email", "") or "",
                                        script_assets,
                                        target_sink,
                                    )
                                )
                            ), None
                        await maybe_await(
                            provision_mcp_assets(ctx, sb, sb.workspace(), script_assets, target_sink)
                        )
                        try:
                            script_spec = command_spec_with_credential_env(
                                CommandSpec(
                                    argv=["sh", "-lc", bound],
                                    provider="script",
                                    own_process_group=True,
                                    credential_bindings=[BIND_GIT, BIND_MCP],
                                ),
                                getattr(effective_node, "credential_env", None) or {},
                                sb.credential_snapshot(),
                            )
                        except Exception as exc:
                            return "", exc
                        result = await sb.exec(ctx, script_spec, target_sink)
                        if isinstance(result, tuple):
                            return result[0], result[1]
                        return result, None

                    machine = await maybe_await(self.default_execution_runner(current))
                    if machine != "":
                        workspace = runner_workspace_rel(current, node.id)

                        async def _gate_exec_machine(
                            gate_command: str, target: ExecutionTarget, gate_sink: Any
                        ) -> tuple[str, Any]:
                            out = await maybe_await(
                                self.dispatch_runner_command(
                                    ctx,
                                    machine,
                                    run_id,
                                    node.id,
                                    workspace,
                                    bind_execution_target(gate_command, target),
                                    gate_sink,
                                )
                            )
                            return out, None

                        gate_exec = _gate_exec_machine
                    raw_output, run_err = await _run_target_scope(
                        current, getattr(node, "execution_scope", ""), _run_store
                    )
                    if (
                        run_err is None
                        and getattr(node, "run_on_workspace_rebuild", False)
                        and hasattr(self, "record_node_workspace_preparation")
                    ):
                        try:
                            record_err = await maybe_await(
                                self.record_node_workspace_preparation(
                                    ctx, current, sb, node, raw_output
                                )
                            )
                        except Exception as exc:
                            record_err = exc
                        if record_err is not None:
                            await maybe_await(
                                self.append_run_event(
                                    run_id,
                                    "workspace.preparation.record_failed",
                                    _lang_text(
                                        lang,
                                        "脚本 %s 已正常完成，但工作区重建记录保存失败：%s；不会自动重试已完成脚本",
                                        "Script %s finished. Its workspace rebuild record could not be saved "
                                        "(%s). The script will not be retried automatically.",
                                    ).replace("%s", getattr(node, "name", "") or "", 1).replace("%s", str(record_err), 1),
                                )
                            )
                    duration_ms = int((time.monotonic() - script_started) * 1000)
                    status_text = _lang_text(lang, "成功", "Succeeded")
                    level = ""
                    if run_err is not None:
                        status_text = _lang_text(lang, "失败", "Failed")
                        level = "error"
                    _sink(
                        _telemetry_event(
                            category="script",
                            name="script.completed",
                            phase="finish",
                            level=level,
                            message=_lang_text(
                                lang,
                                "%s 脚本执行%s · %d ms · 输出 %d bytes",
                                "%s script: %s · %d ms · %d output bytes",
                            )
                            % (script_language_label(script_lang), status_text, duration_ms, len(raw_output or "")),
                            attributes={
                                "language": script_lang,
                                "status": status_text,
                                "durationMs": duration_ms,
                                "outputBytes": len(raw_output or ""),
                            },
                        )
                    )
                    if run_err is None and (raw_output or "").strip() == "":
                        raw_output = _lang_text(
                            lang,
                            "# 脚本执行结果\n\n- 语言：%s\n- 状态：%s\n- 耗时：%d ms\n- 标准输出：无\n",
                            "# Script result\n\n- Language: %s\n- Status: %s\n- Duration: %d ms\n"
                            "- Standard output: None\n",
                        ) % (script_language_label(script_lang), status_text, duration_ms)
                    return raw_output, run_err

                run_once_cb = run_once
                state_holder = {"attempt": execution_attempt}
            else:
                requires_submit = True
                agent: Any = checked_role
                if agent is None:
                    agent = await maybe_await(workflow_agent(self.repo, wf, node.agent_id))
                    if agent is None:
                        err = ValueError(f'agent "{node.agent_id}" not found')
                if err is not None and agent is None:
                    pass
                elif agent is not None:
                    agent = await maybe_await(apply_replay_agent(self.repo, agent, current))
                    if getattr(wf, "generic", False) or (
                        wf.id == domain_constants.BaselineAlignWorkflowID
                        and agent.id == domain_constants.BaselineAlignAgentID
                    ):
                        agent = localized_template_role(
                            agent, getattr(current.execution_context, "language", "") or ""
                        )
                    try:
                        ex = await resolve_workflow_node_executor(self.repo, wf, node, agent)
                        effective_node = _copy(node)
                        effective_node.artifact_outputs = merge_contracts(
                            getattr(agent, "artifact_outputs", None) or [],
                            getattr(node, "artifact_outputs", None) or [],
                        )
                        if repository_preview is not None:
                            from hhcortex.preview.repository_build import repository_build_prompt

                            agent = _copy(agent)
                            agent.prompt = repository_build_prompt(lang, repository_preview)
                            effective_node.execution_scope = domain_constants.ExecutionScopeRun
                            effective_node.artifact_outputs = merge_contracts(
                                effective_node.artifact_outputs,
                                [_repository_preview_contract(repository_preview)],
                            )
                        gates = []
                        for gate in getattr(agent, "verification", None) or []:
                            gates.append(
                                VerificationRun(
                                    gate=gate,
                                    on_failure=resolve_gate_on_failure(
                                        getattr(gate, "on_failure", "") or "", default_failure
                                    ),
                                )
                            )
                        for point in getattr(agent, "interventions", None) or []:
                            if getattr(point, "required", False) and getattr(point, "stage", "") in (
                                "after_execution",
                                "before_publish",
                            ):
                                from hhcortex.domain.models import VerificationGate

                                gates.append(
                                    VerificationRun(
                                        gate=VerificationGate(
                                            id=point.id,
                                            name=point.name,
                                            mode="manual",
                                            stage=point.stage,
                                            required=True,
                                        ),
                                        on_failure=default_failure,
                                    )
                                )
                        loop = getattr(agent, "loop", None)
                        if loop is not None and getattr(loop, "enabled", False):
                            max_iterations = max(1, int(getattr(loop, "max_iterations", 0) or 1))
                            loop_on_exhausted = getattr(loop, "on_exhausted", "") or "fail"
                    except Exception as resolve_err:
                        err = resolve_err
                    if err is None:
                        agent_lock_owner = _workspace_run_id(current)

                        async def _run_agent(_feedback: str) -> tuple[str, BaseException | None]:
                            release_agent = self.lock_agent_invocation(agent_lock_owner, agent.id)
                            try:
                                return await _run_agent_invocation(_feedback)
                            finally:
                                release_agent()

                        async def _run_agent_invocation(feedback: str) -> tuple[str, BaseException | None]:
                            nonlocal gate_exec
                            if reported is not None:
                                reported.reset()
                            live = await _progress()
                            if legacy_runner:
                                live = await _state()
                            if live is None:
                                return "", RuntimeError("run not found")
                            invocation_seq[0] += 1
                            attempt = 1
                            resume_session_id = ""
                            resume_feedback = ""
                            nr = (live.nodes or {}).get(node.id)
                            if nr is not None:
                                if (nr.attempt or 0) > 0:
                                    attempt = nr.attempt or 1
                                resume_session_id = (nr.resume_session_id or "").strip()
                                resume_feedback = (nr.feedback or "").strip()
                                if feedback == GATE_MISSING_RETRY_MARKER:
                                    resume_session_id = (nr.session_id or "").strip()
                            invocation_id = f"{node_control_key(live, node.id)}-{attempt}-{invocation_seq[0]}"
                            rendered = await maybe_await(
                                apply_prompt_placeholders(self.repo, wf, effective_node, agent, live)
                            )
                            had_catalog = "{{artifacts}}" in rendered
                            prompt = rendered.replace("{{artifacts}}", artifact_context)
                            if not had_catalog and artifact_context != "":
                                prompt += "\n\n# Upstream artifacts\n\n" + artifact_context
                            if repository_preview is None:
                                prompt = append_artifact_contract(
                                    prompt, effective_node, run_repository_contexts(live)
                                )
                            if feedback != "" and feedback != GATE_MISSING_RETRY_MARKER:
                                loop_cfg = getattr(agent, "loop", None)
                                template = getattr(loop_cfg, "feedback_prompt", "") if loop_cfg is not None else ""
                                if template == "":
                                    template = _lang_text(
                                        lang,
                                        "上一轮未通过 Agent 门禁。请根据以下反馈在同一工作区内修正，只重做失败部分：\n{{feedback}}",
                                        "The previous attempt failed a gate. Use the feedback to fix the failed part "
                                        "in the same workspace:\n{{feedback}}",
                                    )
                                prompt += "\n\n" + template.replace("{{feedback}}", feedback)
                            if resume_session_id != "":
                                prompt = _lang_text(
                                    lang,
                                    "请从刚才中断的位置继续执行。",
                                    "Resume from where you stopped. Use English for progress and results.",
                                )
                                if resume_feedback != "":
                                    prompt += _lang_text(
                                        lang,
                                        "\n\n操作员补充了以下信息，请结合它继续：\n\n",
                                        "\n\nContinue using the operator’s additional information:\n\n",
                                    ) + resume_feedback
                            if requires_submit:
                                prompt = append_submit_gate_instruction(
                                    getattr(live.execution_context, "language", "") or "",
                                    prompt,
                                    node.reject_to,
                                    feedback == GATE_MISSING_RETRY_MARKER,
                                )
                                labels = route_labels(wf, node.id)
                                if labels:
                                    prompt += _lang_text(
                                        lang,
                                        "\n\n本节点负责选择下游分支。提交 pass 或 human 时，可在 route 中提交一个或多个路由标签，"
                                        "可选值：%s。human 的 route 会在人工批准后生效；如果打回上游则会丢弃并重新计算。",
                                        "\n\nThis node selects the downstream path. With pass or human, use one or more "
                                        "labels in route. Allowed labels: %s. A human route takes effect after approval. "
                                        "Rework discards it and recalculates the route.",
                                    ).replace("%s", ", ".join(labels))
                            if repository_fallback[0] != "":
                                prompt = (
                                    git_preparation_fallback_prompt(
                                        getattr(live.execution_context, "language", "") or "",
                                        run_repository_contexts(live),
                                        repository_fallback[0],
                                    )
                                    + prompt
                                )
                            prompt += project_credential_note
                            try:
                                await _validate_shared_schedule(self, live)
                            except Exception as exc:
                                return "", exc
                            assets = await maybe_await(
                                self.resolve_node_assets(ctx, agent, live, wf.id, effective_node)
                            )
                            await maybe_await(apply_replay_assets(self.repo, assets, live))

                            def _warn_mcp_skipped(message: str) -> None:
                                _sink(
                                    _telemetry_event(
                                        category="mcp",
                                        name="mcp.skipped",
                                        phase="start",
                                        level="warn",
                                        message=message,
                                    )
                                )

                            ec = live.execution_context
                            refs_override = getattr(ec, "knowledge_refs", None)
                            effective_refs = (
                                list(refs_override)
                                if refs_override is not None
                                else list(getattr(effective_node, "knowledge_refs", None) or [])
                            )
                            kb_prefix = domain_constants.KnowledgeMCPServerID + "-"
                            has_mounted_kb = False
                            for server in getattr(assets, "mcp_servers", None) or []:
                                sid = getattr(server, "id", "") or ""
                                if sid == domain_constants.KnowledgeMCPServerID or sid.startswith(kb_prefix):
                                    has_mounted_kb = True
                                    break
                            for ref in effective_refs:
                                connector_id = getattr(ref, "connector_id", "") or ""
                                wanted_id = domain_constants.KnowledgeMCPServerID + "-" + connector_id
                                found = any(
                                    (getattr(server, "id", "") or "") == wanted_id
                                    for server in (getattr(assets, "mcp_servers", None) or [])
                                )
                                if not found:
                                    msg = (
                                        "知识连接器未装配："
                                        + connector_id
                                        + "（不存在、已停用或不属于当前执行人）"
                                    )
                                    if refs_override is None and getattr(agent, "knowledge_base", False) and has_mounted_kb:
                                        msg = (
                                            "知识连接器未装配："
                                            + connector_id
                                            + "（不存在、已停用或不属于当前执行人；已由角色级个人知识库继续提供保底检索）"
                                        )
                                    _warn_mcp_skipped(msg)
                            if refs_override is None:
                                warning = knowledge_skipped_warning(agent, assets)
                                if warning:
                                    _warn_mcp_skipped(warning)
                            options = InvocationOptions(
                                language=getattr(ec, "language", "") or "",
                                localize_builtin_assets=bool(getattr(wf, "generic", False)),
                                run_id=run_id,
                                node_id=node.id,
                                resume_session_id=resume_session_id,
                                repositories=run_repository_contexts(live),
                            )
                            if getattr(ex, "kind", "") == "codex":
                                try:
                                    from hhcortex.runtime.provider_codex import codex_model_context_window

                                    snapshot_creds = sb.credential_snapshot()
                                    options.codex_context_window = codex_model_context_window(
                                        getattr(snapshot_creds.codex, "models", None) or [],
                                        getattr(ex, "model", "") or "",
                                    )
                                except Exception:
                                    options.codex_context_window = 0
                            options.disable_browser = bool(
                                getattr(ec, "evolution_replay_id", "")
                                or (
                                    not run_is_workspace(live)
                                    and not getattr(wf, "browser_verification", False)
                                )
                            )
                            if requires_submit:
                                options.gate_result_path = gate_result_path(
                                    node_control_key(live, node.id), attempt
                                )
                            ex_now = ex
                            cb_cred = getattr(sb.credential_snapshot(), "code_buddy", None)
                            if (
                                getattr(ex, "kind", "") == "codebuddy"
                                and cb_cred is not None
                                and getattr(cb_cred, "sponsored", False)
                            ):
                                ex_now = await maybe_await(
                                    self.sponsored_executor(
                                        run_id,
                                        ex,
                                        getattr(cb_cred, "sponsored_models", None) or [],
                                        _sink,
                                    )
                                )
                            exec_machine = await maybe_await(self.default_execution_runner(live))
                            if exec_machine != "":
                                workspace = runner_workspace_rel(live, node.id)
                                result, dispatch_err = await maybe_await(
                                    self.dispatch_runner_task(
                                        ctx,
                                        exec_machine,
                                        live,
                                        effective_node,
                                        sb,
                                        workspace,
                                        ex_now,
                                        agent,
                                        assets,
                                        prompt,
                                        invocation_id,
                                        options,
                                        _sink,
                                    )
                                )
                                if getattr(ex_now, "kind", "") == "codebuddy" and not _ctx_cancelled(ctx):
                                    new_err = explain_code_buddy_credential_rejection(
                                        sb.credential_snapshot().code_buddy, result, dispatch_err
                                    )
                                    if new_err is not None:
                                        dispatch_err = new_err
                                if dispatch_err is None:
                                    async def _gate_exec_agent(
                                        gate_command: str,
                                        target: ExecutionTarget,
                                        gate_sink: Any,
                                    ) -> tuple[str, Any]:
                                        if getattr(live.execution_context, "evolution_replay_id", ""):
                                            return (
                                                "",
                                                RuntimeError(
                                                    "进化回放不支持在远程执行机器上运行命令验收门禁"
                                                    "（仅支持云端非特权 Docker 沙箱 --network none 隔离执行）"
                                                ),
                                            )
                                        out = await maybe_await(
                                            self.dispatch_runner_command(
                                                ctx,
                                                exec_machine,
                                                run_id,
                                                node.id,
                                                workspace,
                                                bind_execution_target(gate_command, target),
                                                gate_sink,
                                            )
                                        )
                                        return out, None

                                    gate_exec = _gate_exec_agent
                                return result, dispatch_err
                            repositories = run_repository_contexts(live)
                            ssh_urls = _ssh_urls(repositories)
                            bound_assets, skipped, bind_err = prepare_mcp_servers(
                                assets,
                                MCPTarget(
                                    git_http_credentials=getattr(creds, "git_http_credentials", None) or {},
                                    extra_credentials=getattr(creds, "extra", None) or {},
                                    require_credentials=True,
                                    ssh_repositories_only=len(repositories) > 0
                                    and len(ssh_urls) == len(repositories),
                                ),
                            )
                            for warning in skipped or []:
                                _warn_mcp_skipped(warning)
                            if bind_err is not None:
                                return "", bind_err
                            result, run_err = await maybe_await(
                                self.runner.run(
                                    ctx,
                                    sb,
                                    invocation_id,
                                    ex_now,
                                    agent,
                                    bound_assets,
                                    prompt,
                                    options,
                                    _sink,
                                )
                            )
                            if getattr(ex_now, "kind", "") == "codebuddy" and not _ctx_cancelled(ctx):
                                run_err = explain_code_buddy_credential_rejection(
                                    sb.credential_snapshot().code_buddy, result, run_err
                                )
                            return result, run_err

                        run_once_cb = _run_agent
                        state_holder = {"attempt": 0}
                else:
                    run_once_cb = None
                    state_holder = {"attempt": 0}

            if run_once_cb is None:
                if err is not None:
                    await fail_node(err, node_rejects(node))
                else:
                    await fail_node(RuntimeError("agent resolution failed"), node_rejects(node))
                return
            if err is None:
                outputs = track_replayed_outputs(outputs, current, effective_node)
                state_holder["attempt"] = execution_attempt
            else:
                await fail_node(err, node_rejects(node))
                return
            gate_rejected = False
            failed_action = ""
            last_iteration = 0
            submit_path = ""
            if requires_submit:
                submit_path = gate_result_path(node_control_key(current, node.id), execution_attempt)
            output = ""
            err = None
            for iteration in range(1, max_iterations + 1):
                last_iteration = iteration
                if requires_submit:
                    def _clear_gate(r: Any) -> None:
                        nr = (r.nodes or {}).get(node.id)
                        if nr is not None:
                            nr.gate_result = None

                    await self.update_run(run_id, _clear_gate)
                    if reported is None:
                        try:
                            clear_gate_result(sb.workspace(), submit_path)
                        except Exception as exc:
                            err = with_run_recovery(
                                RuntimeError("clear submit_gate_result: " + str(exc)),
                                domain_constants.RunRecoveryMissingResult,
                            )
                            failed_action = "human"
                            break
                output, err = await run_once_cb(loop_feedback)
                if await self.drop_lost_cli_session(lang, run_id, node.id, output, err):
                    output, err = await run_once_cb("")
                from hhcortex.preview.path import ErrNoFrontendRepositories

                if isinstance(err, ErrNoFrontendRepositories):
                    await self.complete_skipped_preview_build(
                        run_id, node, execution_generation, execution_attempt, current, str(err)
                    )
                    return
                if err is not None and "without a terminal result" in str(err):
                    await _observe(
                        "agent.loop",
                        category="orchestration",
                        phase="finish",
                        message=_lang_text(
                            lang,
                            "执行器未返回 result，按工作区产物继续门禁，不再重跑 Agent",
                            "The executor returned no result. Continuing verification using workspace artifacts.",
                        ),
                        attributes={"iteration": iteration},
                    )
                    err = None
                submitted = None
                if err is None and requires_submit:
                    try:
                        submitted = read_gate_result_from(outputs, submit_path)
                    except Exception as exc:
                        submitted = None
                        err = exc
                    if err is not None or submitted is None:
                        first_problem = _lang_text(
                            lang,
                            "未调用 submit_gate_result",
                            "The agent did not call submit_gate_result",
                        )
                        if err is not None:
                            first_problem = str(err)
                            if reported is None:
                                with contextlib.suppress(Exception):
                                    clear_gate_result(sb.workspace(), submit_path)
                        await self.flush_all_observations()
                        resumable = await _progress()
                        session_id = ""
                        if resumable is not None:
                            nr_res = (resumable.nodes or {}).get(node.id)
                            if nr_res is not None:
                                session_id = (nr_res.session_id or "").strip()
                        if session_id == "":
                            err = with_run_recovery(
                                RuntimeError(
                                    _lang_text(
                                        lang,
                                        "%s，且执行器没有返回可恢复的 CLI session ID",
                                        "%s, and the executor returned no resumable CLI session ID.",
                                    ).replace("%s", first_problem, 1)
                                ),
                                domain_constants.RunRecoveryMissingResult,
                            )
                        else:
                            await _observe(
                                "gate.submit.missing",
                                category="verification",
                                phase="progress",
                                level="warn",
                                message=first_problem
                                + _lang_text(
                                    lang,
                                    "，恢复同一 CLI session 要求重新提交",
                                    ". Resuming the same CLI session to request a submission.",
                                ),
                                attributes={"iteration": iteration, "sessionId": session_id},
                            )
                            prev_output = output
                            output, err = await run_once_cb(GATE_MISSING_RETRY_MARKER)
                            if await self.drop_lost_cli_session(lang, run_id, node.id, output, err):
                                output, err = await run_once_cb("")
                            elif (
                                err is None
                                and has_knowledge_citation_markers(prev_output)
                                and not has_knowledge_citation_markers(output)
                            ):
                                output = prev_output
                            if err is None:
                                try:
                                    submitted = read_gate_result_from(outputs, submit_path)
                                except Exception as exc:
                                    err = with_run_recovery(
                                        exc, domain_constants.RunRecoveryMissingResult
                                    )
                        if err is None and submitted is None:
                            err = with_run_recovery(
                                RuntimeError(
                                    _lang_text(
                                        lang,
                                        "未收到 submit_gate_result，恢复 CLI session 后仍未提交",
                                        "The agent did not submit a result after resuming its CLI session.",
                                    )
                                ),
                                domain_constants.RunRecoveryMissingResult,
                            )
                    if err is not None:
                        failed_action = "human"
                    else:
                        def _store_gate(r: Any, _submitted: Any = submitted) -> None:
                            nr_g = (r.nodes or {}).get(node.id)
                            if nr_g is not None:
                                nr_g.gate_result = _copy(_submitted)

                        await self.update_run(run_id, _store_gate)
                        await _observe(
                            "gate.submit.received",
                            category="verification",
                            phase="finish",
                            message=_lang_text(
                                lang, "收到 Agent 节点终态：", "Agent node result received: "
                            )
                            + (submitted.decision or ""),
                            attributes={
                                "decision": submitted.decision,
                                "reason": submitted.reason,
                            },
                        )
                        err, failed_action, gate_rejected = apply_gate_result(
                            submitted, getattr(node, "reject_to", "") or ""
                        )
                        if err is not None:
                            skipped_gates = 0
                            for candidate in gates:
                                if (candidate.gate.mode or "").strip().lower() in ("manual", "submit"):
                                    continue
                                if join_gate_commands(
                                    candidate.gate.commands,
                                    getattr(effective_node, "artifact_outputs", None) or [],
                                ) == "":
                                    continue
                                skipped_gates += 1
                            contract_count = len(getattr(effective_node, "artifact_outputs", None) or [])
                            if skipped_gates > 0 or contract_count > 0:
                                await _observe(
                                    "gate.terminal",
                                    category="verification",
                                    phase="finish",
                                    level="warn",
                                    message=(
                                        f"decision={submitted.decision}; skipped by terminal decision "
                                        f"(command gates {skipped_gates}, artifact contracts {contract_count})"
                                    ),
                                    attributes={
                                        "decision": submitted.decision,
                                        "skippedGates": skipped_gates,
                                        "artifactContracts": contract_count,
                                    },
                                )
                if err is None:
                    err = await complete_repository_fallback()
                if err is None and repository_preview is not None and runner_id == "":
                    if local_preview_build is None:
                        try:
                            local_preview_build = _inspect_repository_build(
                                sb.workspace(), repository_preview
                            )
                        except Exception as exc:
                            err = exc
                    if isinstance(err, ErrNoFrontendRepositories):
                        await self.complete_skipped_preview_build(
                            run_id, node, execution_generation, execution_attempt, current, str(err)
                        )
                        return
                    if err is None and local_preview_build is not None:
                        try:
                            publish = getattr(local_preview_build, "publish_index", None)
                            result = publish() if callable(publish) else None
                            await maybe_await(result)
                        except Exception as exc:
                            err = exc
                if err is None:
                    live = await _progress()
                    if live is not None:
                        recovered: list[str] = []
                        if reported is not None or repository_preview is None:
                            repo_ctx = getattr(live, "repository", None)
                            local_path = getattr(repo_ctx, "local_path", "") if repo_ctx is not None else ""
                            recovered = recover_node_outputs(
                                outputs, sb.workspace(), local_path, effective_node
                            )
                        if recovered:
                            await _observe(
                                "artifact.recovered",
                                category="artifact",
                                phase="progress",
                                message=_lang_text(
                                    lang,
                                    "从错误写入位置收回交付物：",
                                    "Recovered deliverables from the wrong location: ",
                                )
                                + "；".join(recovered),
                            )
                        try:
                            validate_artifact_outputs(outputs, live, effective_node)
                        except Exception as exc:
                            err = RuntimeError("artifact contract: " + str(exc))
                        else:
                            contracts = list(getattr(effective_node, "artifact_outputs", None) or [])
                            if contracts:
                                await _observe(
                                    "artifact.contract.validated",
                                    category="artifact",
                                    phase="finish",
                                    message=_lang_text(
                                        lang, "产物契约校验通过", "Artifact verification passed."
                                    ),
                                    attributes={"contracts": len(contracts), "iteration": iteration},
                                )
                if err is None:
                    for candidate in gates:
                        gate = candidate.gate
                        mode = (gate.mode or "").strip().lower()
                        if mode in ("manual", "submit"):
                            continue
                        if mode == domain_constants.VerificationModeMR:
                            live = await _progress()

                            async def _pending(rc: Any) -> Any:
                                target = ExecutionTarget(
                                    scope=domain_constants.ExecutionScopeRepositories,
                                    repository=rc,
                                )

                                def _tag_sink(ev: Any) -> None:
                                    ev.category = "verification"
                                    _sink(ev)

                                out, exec_err = await gate_exec(
                                    MR_PENDING_COMMAND,
                                    target,
                                    execution_target_sink(_tag_sink, target),
                                )
                                if exec_err is not None:
                                    return PushedWork(), exec_err
                                return parse_mr_pending(out)

                            try:
                                await maybe_await(self.verify_run_mrs(live, git_token, _pending))
                            except Exception as mr_exc:
                                await _observe(
                                    "gate.mr.failed",
                                    category="verification",
                                    phase="finish",
                                    level="error",
                                    message=_lang_text(lang, "门禁未通过：", "Gate failed: ") + gate.name,
                                    attributes={
                                        "gateId": gate.id,
                                        "gateName": gate.name,
                                        "iteration": iteration,
                                        "detail": str(mr_exc),
                                    },
                                )
                                err = RuntimeError(f"verification {gate.name}: {mr_exc}")
                                failed_action = candidate.on_failure
                                if isinstance(mr_exc, MRUnverifiableError):
                                    failed_action = "human"
                                gate_rejected = failed_action == "reject"
                                break
                            await _observe(
                                "gate.mr.passed",
                                category="verification",
                                phase="finish",
                                message=_lang_text(lang, "门禁通过：", "Gate passed: ") + gate.name,
                                attributes={
                                    "gateId": gate.id,
                                    "gateName": gate.name,
                                    "iteration": iteration,
                                },
                            )
                            continue
                        gate_cmd = join_gate_commands(
                            gate.commands, getattr(effective_node, "artifact_outputs", None) or []
                        )
                        if gate_cmd == "":
                            continue

                        def _gate_sink(ev: Any, _gate: Any = gate, _cmd: str = gate_cmd, _it: int = iteration) -> None:
                            ev.category = "verification"
                            if ev.attributes is None:
                                ev.attributes = {}
                            ev.attributes["gateId"] = _gate.id
                            ev.attributes["gateName"] = _gate.name
                            ev.attributes["iteration"] = _it
                            ev.attributes["command"] = _cmd
                            if ev.name == "process.started":
                                ev.message = _lang_text(lang, "门禁开始：", "Gate started: ") + _gate.name
                            elif ev.name == "process.finished":
                                if ev.level == "error":
                                    ev.message = _lang_text(lang, "门禁未通过：", "Gate failed: ") + _gate.name
                                else:
                                    ev.message = _lang_text(lang, "门禁通过：", "Gate passed: ") + _gate.name
                            _sink(ev)

                        async def _run_gate(target: ExecutionTarget, _cmd: str = gate_cmd) -> tuple[str, Any]:
                            return await gate_exec(
                                _cmd, target, execution_target_sink(_gate_sink, target)
                            )

                        verify_output, verify_err = await _run_target_scope(
                            current, getattr(gate, "execution_scope", ""), _run_gate
                        )
                        if verify_err is not None:
                            detail = (verify_output or "").strip()
                            if len(detail) > 2000:
                                detail = detail[-2000:]
                            if detail == "":
                                detail = "no command output"
                            err = RuntimeError(
                                f'verification {gate.name} command "{gate_cmd}": {verify_err} ({detail})'
                            )
                            failed_action = candidate.on_failure
                            gate_rejected = failed_action == "reject"
                        if err is not None:
                            break
                if (
                    err is None
                    or iteration == max_iterations
                    or _ctx_cancelled(ctx)
                    or is_artifact_handoff_failure(err)
                ):
                    break
                if failed_action != "loop":
                    await _observe(
                        "agent.loop",
                        category="orchestration",
                        phase="finish",
                        message=agent_loop_skip_message(lang, failed_action),
                        attributes={
                            "iteration": iteration,
                            "onFailure": failed_action,
                            "feedback": str(err),
                        },
                    )
                    break
                loop_feedback = str(err)
                await _observe(
                    "agent.loop",
                    category="orchestration",
                    phase="progress",
                    message=_lang_text(
                        lang,
                        f"第 {iteration} 轮未通过，进入自修正",
                        f"Attempt {iteration} failed. Starting self-correction.",
                    ),
                    attributes={
                        "iteration": iteration,
                        "maxIterations": max_iterations,
                        "feedback": loop_feedback,
                    },
                )
            if err is not None and _ctx_cancelled(ctx):
                return
            await maybe_await(
                self.attach_loop_retro(
                    run_id, node.id, retro_workspace, last_iteration, err, failed_action
                )
            )
            if err is not None:
                frozen: list[Any] = []
                if hasattr(self, "freeze_available_artifacts"):
                    frozen = list(
                        await maybe_await(
                            self.freeze_available_artifacts(
                                run_id,
                                effective_node,
                                execution_attempt,
                                execution_generation,
                                sb.workspace(),
                                outputs,
                                output,
                            )
                        )
                        or []
                    )
                from hhcortex.runtime.sandbox_docker import is_sandbox_interrupt

                if _ctx_cancelled(ctx) or is_sandbox_interrupt(err):
                    if not _ctx_cancelled(ctx):
                        await maybe_await(
                            self.requeue_interrupted_node(
                                run_id, node.id, execution_attempt, execution_generation, err
                            )
                        )
                    return
                if is_artifact_handoff_failure(err):
                    await fail_node(err, False)
                    return

                async def commit_waiting(mutate: Callable[[Any], None]) -> bool:
                    write_err: BaseException | None = await _commit_waiting(self, run_id, mutate)
                    if write_err is None or isinstance(write_err, (RunLeaseLostError, _lease_held_error())):
                        return True
                    await fail_node(
                        RuntimeError(
                            _lang_text(
                                lang,
                                "保存节点等待确认状态失败（" + str(write_err) + "）：",
                                "Could not save the node awaiting confirmation ("
                                + str(write_err)
                                + "): ",
                            )
                            + str(err)
                        ),
                        False,
                    )
                    return False

                if is_max_turns_err(err) or run_recovery_for_error(err) == domain_constants.RunRecoveryRetryDecision:
                    def _turns(r: Any) -> None:
                        nr_t = (r.nodes or {}).get(node.id)
                        if not should_commit_node_outcome(
                            r, nr_t, execution_generation, execution_attempt, False
                        ):
                            return
                        nr_t.output = output
                        nr_t.error = str(err)
                        nr_t.status = "waiting_approval"
                        nr_t.activity = _lang_text(
                            lang,
                            "对话轮次用尽，等待确认是否重试",
                            "Conversation turn limit reached. Waiting for a retry decision.",
                        )
                        nr_t.finished_at = utcnow()
                        nr_t.recovery_state = domain_constants.RunRecoveryRetryDecision
                        mark_knowledge_reads_cited(
                            nr_t.knowledge_reads or [], execution_attempt, output, frozen
                        )
                        self.event(
                            r,
                            node.id,
                            "agent.turns.exhausted",
                            _lang_text(
                                lang,
                                "对话轮次已用尽，请确认是否重试本节点",
                                "Conversation turn limit reached. Confirm whether to retry this node.",
                            ),
                        )

                    if not await commit_waiting(_turns):
                        return
                    await self.persist_cited_knowledge_reads(run_id, node.id, execution_attempt)
                    return
                if failed_action == "human":
                    def _human(r: Any) -> None:
                        nr_h = (r.nodes or {}).get(node.id)
                        if not should_commit_node_outcome(
                            r, nr_h, execution_generation, execution_attempt, False
                        ):
                            return
                        nr_h.output = output
                        nr_h.error = str(err)
                        nr_h.status = "waiting_approval"
                        nr_h.activity = _lang_text(
                            lang, "等待人工确认", "Waiting for human confirmation"
                        )
                        nr_h.finished_at = utcnow()
                        nr_h.recovery_state = run_recovery_for_error(err)
                        mark_knowledge_reads_cited(
                            nr_h.knowledge_reads or [], execution_attempt, output, frozen
                        )
                        message = _lang_text(
                            lang, "Agent 请求人工确认", "The agent requested human confirmation."
                        )
                        gate_res = getattr(nr_h, "gate_result", None)
                        if gate_res is not None and (getattr(gate_res, "action_required", "") or "").strip():
                            message += "：" + gate_res.action_required.strip()
                        elif (nr_h.error or "").strip():
                            message += "：" + clip_human_gate_detail((nr_h.error or "").strip())
                        self.event(r, node.id, "gate.waiting", message)

                    if not await commit_waiting(_human):
                        return
                    await self.persist_cited_knowledge_reads(run_id, node.id, execution_attempt)
                    return
                if max_iterations > 1 and loop_on_exhausted == "human":
                    def _exhausted(r: Any) -> None:
                        nr_e = (r.nodes or {}).get(node.id)
                        if not should_commit_node_outcome(
                            r, nr_e, execution_generation, execution_attempt, False
                        ):
                            return
                        nr_e.output = output
                        nr_e.error = str(err)
                        nr_e.status = "waiting_approval"
                        nr_e.finished_at = utcnow()
                        nr_e.recovery_state = run_recovery_for_error(err)
                        mark_knowledge_reads_cited(
                            nr_e.knowledge_reads or [], execution_attempt, output, frozen
                        )
                        self.event(
                            r,
                            node.id,
                            "agent.loop.exhausted",
                            agent_loop_human_message(
                                lang, last_iteration, max_iterations, failed_action
                            )
                            + str(err),
                        )

                    if not await commit_waiting(_exhausted):
                        return
                    await self.persist_cited_knowledge_reads(run_id, node.id, execution_attempt)
                    return
                await self.mark_node_knowledge_reads(
                    run_id, node.id, execution_generation, execution_attempt, output, frozen
                )
                await fail_node(
                    err,
                    failed_action == "reject"
                    or (failed_action == "" and allow_reject_on_failure(node, err, gate_rejected)),
                )
                return
            manual_gate_name = ""
            for candidate in gates:
                gate = candidate.gate
                if gate.mode == "manual" and gate.required:
                    if manual_gate_name == "":
                        manual_gate_name = gate.name
                    continue
            current = await _progress()

            def _warn_optional(warning: str) -> None:
                _sink(
                    _telemetry_event(
                        category="artifact",
                        name="artifact.optional.skipped",
                        phase="finish",
                        level="warn",
                        message=warning,
                    )
                )

            try:
                artifacts = await collect_artifacts_mode(
                    outputs, current, effective_node, output, False, [_warn_optional]
                )
            except Exception as exc:
                await self.mark_node_knowledge_reads(
                    run_id, node.id, execution_generation, execution_attempt, output, None
                )
                await fail_node(
                    RuntimeError("artifact contract: " + str(exc)),
                    node_rejects(node) and not is_artifact_handoff_failure(exc),
                )
                return
            route: list[str] | None = None
            nr_cur = (current.nodes or {}).get(node.id)
            if nr_cur is not None and nr_cur.gate_result is not None:
                route = list(getattr(nr_cur.gate_result, "route", None) or [])
            if node.type in ("script", "command") and route_labels(wf, node.id):
                route_file = script_route_file(current, node.id, execution_attempt)
                try:
                    raw = outputs.read_file(route_file)
                except FileNotFoundError:
                    raw = None
                except Exception as read_exc:
                    await fail_node(
                        RuntimeError(
                            _lang_text(lang, "读取路由文件: ", "Read the route file: ") + str(read_exc)
                        ),
                        False,
                    )
                    return
                if raw is not None:
                    try:
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8")
                        data = json.loads(raw)
                        route_value = data.get("route") if isinstance(data, dict) else None
                        route = list(route_value) if isinstance(route_value, list) else None
                    except Exception as json_exc:
                        await fail_node(
                            RuntimeError(
                                _lang_text(lang, "路由文件无效: ", "Invalid route file: ") + str(json_exc)
                            ),
                            False,
                        )
                        return
            try:
                decision = await maybe_await(
                    decide_node_route(self, ctx, run_id, wf, node, route, artifacts)
                )
            except Exception as route_exc:
                await fail_node(route_exc, False)
                return
            if not should_commit_node_outcome(
                current, (current.nodes or {}).get(node.id), execution_generation, execution_attempt, True
            ):
                return
            outcome_holder: list[Any] = [None]

            def _commit(r: Any) -> None:
                nr_c = (r.nodes or {}).get(node.id)
                if not should_commit_node_outcome(
                    r, nr_c, execution_generation, execution_attempt, True
                ):
                    return
                outcome_holder[0] = nr_c
                r.artifacts = list(r.artifacts or []) + list(artifacts)
                nr_c.route_decision = decision
                nr_c.output = output
                nr_c.error = ""
                mark_knowledge_reads_cited(
                    nr_c.knowledge_reads or [], execution_attempt, output, artifacts
                )
                if manual_gate_name != "":
                    nr_c.status = "waiting_approval"
                    nr_c.recovery_state = domain_constants.RunRecoveryNone
                    nr_c.finished_at = utcnow()
                    self.event(
                        r,
                        node.id,
                        "gate.waiting",
                        _lang_text(lang, "等待人工验证：", "Waiting for manual verification: ")
                        + manual_gate_name,
                    )
                else:
                    nr_c.status = "succeeded"
                    nr_c.finished_at = utcnow()
                    self.event(
                        r,
                        node.id,
                        "node.succeeded",
                        node.name + _lang_text(lang, " 已完成", " completed"),
                    )

            commit_err = await self.update_run_err(run_id, _commit)
            if (
                commit_err is not None
                and outcome_holder[0] is not None
                and not _ctx_cancelled(ctx)
                and not isinstance(commit_err, RunLeaseLostError)
            ):
                required = required_node_artifacts(wf, effective_node, artifacts)
                if len(required) < len(artifacts):
                    cause = commit_err
                    artifacts = required
                    outcome_holder[0] = None
                    commit_err = await self.update_run_err(run_id, _commit)
                    if commit_err is None and outcome_holder[0] is not None:
                        _sink(
                            _telemetry_event(
                                category="artifact",
                                name="artifact.optional.skipped",
                                phase="finish",
                                level="warn",
                                message=_lang_text(
                                    lang,
                                    "可选产物归档失败，必需产物、路由依据和节点终态已保存："
                                    + str(cause),
                                    "Could not archive optional artifacts. Required artifacts, routing "
                                    "evidence, and the node result were saved: "
                                    + str(cause),
                                ),
                            )
                        )
            outcome_node = outcome_holder[0]
            if outcome_node is None:
                return
            if commit_err is not None:
                if not _ctx_cancelled(ctx) and not isinstance(commit_err, RunLeaseLostError):
                    failure = NodeArtifactCommitError()
                    failure.args = (str(failure) + "：" + str(commit_err),)
                    await _observe(
                        "node.commit.failed",
                        category="orchestration",
                        phase="finish",
                        level="error",
                        message=str(failure),
                    )
                    await maybe_await(
                        self.node_failed_at(
                            run_id,
                            node,
                            getattr(outcome_node, "attempt", 0) or 0,
                            execution_generation,
                            failure,
                            False,
                        )
                    )
                return
            await self.persist_cited_knowledge_reads(run_id, node.id, execution_attempt)
            if decision is not None:
                selected: list[Any] = []
                for index, edge in enumerate(wf.edges or []):
                    if edge.source == node.id and route_edge_selected(decision, edge, index):
                        selected.append(edge)
                await _observe(
                    "route.decided",
                    category="orchestration",
                    phase="finish",
                    message=_lang_text(
                        lang,
                        "路由决策：" + str(getattr(decision, "values", "")),
                        "Route decision: " + str(getattr(decision, "values", "")),
                    ),
                    attributes={
                        "route": getattr(decision, "values", None) or [],
                        "selectedEdges": getattr(decision, "selected_edges", None) or {},
                        "matchedEdges": [
                            getattr(edge, "id", "") or f"{edge.source}->{edge.target}" for edge in selected
                        ],
                    },
                )
            for artifact in artifacts:
                await _observe(
                    "artifact.published",
                    category="artifact",
                    phase="finish",
                    message=artifact.name,
                    attributes={
                        "artifactId": artifact.id,
                        "path": artifact.path,
                        "mediaType": artifact.media_type,
                        "size": artifact.size,
                        "sha256": artifact.sha256,
                    },
                )
            if manual_gate_name != "":
                return
            if preview_rules.is_preview_build_node(node.id):
                await self.archive_preview_after_build(run_id)
        finally:
            sb.active_executions = max(0, int(getattr(sb, "active_executions", 0) or 0) - 1)
            if preparing[0] and node_mu is not None:
                node_mu.release()
            end_reported = getattr(sb, "end_reported_outputs", None)
            if reported is not None and callable(end_reported):
                end_reported(node.id)

    # -- preview / session / knowledge helpers --------------------------------

    async def archive_preview_after_build(self, run_id: str) -> None:
        """Archive the preview after a build."""
        preview = getattr(self, "preview", None)
        if preview is None:
            return
        current = await _run_state(self, run_id)
        if current is None:
            return
        snapshot = getattr(current, "workflow_snapshot", None)
        contract = getattr(snapshot, "preview", None) if snapshot is not None else None
        if not preview_rules.preview_contract_static(contract):
            return
        nr = (current.nodes or {}).get(domain_constants.PreviewBuildNodeID)
        if nr is None or nr.status != "succeeded":
            return
        await maybe_await(preview.archive_built_preview(current))

    ArchivePreviewAfterBuild = archive_preview_after_build

    async def complete_skipped_preview_build(
        self,
        run_id: str,
        node: Any,
        execution_generation: int,
        execution_attempt: int,
        current: Any,
        evidence: str,
    ) -> None:
        """Complete a preview build that was skipped."""
        lang = getattr(current.execution_context, "language", "") or ""
        reason = _lang_text(
            lang,
            "工作区没有前端工程，已跳过预览",
            "Preview skipped because the workspace has no frontend project.",
        )
        extra = (evidence or "").strip()
        if extra != "":
            reason = reason + "（" + extra + "）"
        preview = getattr(self, "preview", None)
        if preview is not None:
            await maybe_await(preview.skip(current, reason))
        output = _lang_text(
            lang,
            "# 前端预览\n\n已跳过：工作区没有可构建的前端工程。业务交付不受影响。\n",
            "# Frontend preview\n\nThe workspace has no buildable frontend project. "
            "The rest of delivery can continue.\n",
        )
        if extra != "":
            output += "\n" + extra + "\n"
        await self.observe(
            run_id,
            node.id,
            _telemetry_event(
                category="preview",
                name="preview.skipped",
                phase="finish",
                message=reason,
            ),
        )

        def _mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node.id)
            if not should_commit_node_outcome(
                r, nr, execution_generation, execution_attempt, True
            ):
                return
            nr.output = output
            nr.error = ""
            nr.status = "succeeded"
            nr.finished_at = utcnow()
            self.event(
                r,
                node.id,
                "node.succeeded",
                node.name + _lang_text(lang, " 已跳过（非前端仓库）", " skipped (no frontend project)"),
            )

        await self.update_run(run_id, _mutate)

    CompleteSkippedPreviewBuild = complete_skipped_preview_build

    async def drop_lost_cli_session(
        self, lang: Any, run_id: str, node_id: str, output: str, err: BaseException | None
    ) -> bool:
        """Drop a lost CLI session record."""
        if not lost_cli_session(output, err):
            return False
        dropped = [False]

        def _mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node_id)
            if nr is None or (
                (nr.session_id or "").strip() == ""
                and (nr.resume_session_id or "").strip() == ""
            ):
                return
            nr.session_id = ""
            nr.resume_session_id = ""
            dropped[0] = True
            self.event(
                r,
                node_id,
                "agent.session.dropped",
                _lang_text(
                    lang,
                    "原来的 CLI 会话已不在这台执行机器上，本节点将重新开始",
                    "The original CLI session is unavailable on this machine. Restarting the node.",
                ),
            )

        await self.update_run(run_id, _mutate)
        if dropped[0]:
            await self.observe(
                run_id,
                node_id,
                _telemetry_event(
                    category="lifecycle",
                    name="agent.session.dropped",
                    phase="progress",
                    level="warn",
                    message=_lang_text(
                        lang,
                        "CLI 会话不存在，已放弃续跑并重新开始本节点",
                        "The CLI session is missing. The node will run from the start.",
                    ),
                ),
            )
        return dropped[0]

    DropLostCLISession = drop_lost_cli_session

    async def mark_node_knowledge_reads(
        self,
        run_id: str,
        node_id: str,
        generation: int,
        attempt: int,
        output: str,
        artifacts: list[Any] | None,
    ) -> None:
        """Record knowledge reads for a node."""

        def _mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node_id)
            if not should_commit_node_outcome(r, nr, generation, attempt, False):
                return
            if nr.output == "" and output != "":
                nr.output = output
            mark_knowledge_reads_cited(nr.knowledge_reads or [], attempt, output, artifacts)

        await self.update_run(run_id, _mutate)
        await self.persist_cited_knowledge_reads(run_id, node_id, attempt)

    MarkNodeKnowledgeReads = mark_node_knowledge_reads

    async def persist_cited_knowledge_reads(self, run_id: str, node_id: str, attempt: int) -> None:
        """Persist cited knowledge reads."""
        if getattr(self, "repo", None) is None:
            return
        run = await _run_state(self, run_id)
        if run is None:
            return
        nr = (run.nodes or {}).get(node_id)
        if nr is None:
            return
        cited_reads = [read for read in (nr.knowledge_reads or []) if (read.attempt or 0) == attempt]
        if not cited_reads:
            return
        try:
            from hhcortex.knowledge.usage import UsageCounter

            counter = UsageCounter(self.repo)
            await maybe_await(
                counter.mark_cited(
                    None,
                    getattr(run.execution_context, "responsible_user_id", 0) or 0,
                    cited_reads,
                )
            )
        except Exception:
            _log.debug("persist cited knowledge reads failed", exc_info=True)

    PersistCitedKnowledgeReads = persist_cited_knowledge_reads

    # -- internal sync helpers used from sync callbacks -----------------------

    def _observe_sync(self, run_id: str, node_id: str, event: Any) -> Any:
        """Best-effort observation from synchronous callbacks inside a node."""
        observe = getattr(self, "observe", None)
        if not callable(observe):
            return None
        try:
            result = observe(run_id, node_id, event)
        except Exception:
            return None
        if asyncio.iscoroutine(result):
            try:
                asyncio.get_running_loop().create_task(result)
            except RuntimeError:
                result.close()
        return None

    def _checked_routing_role_sync(self, wf: Any, node: Any, expected: str) -> Any:
        """Synchronous view of the routing-role fingerprint check.

        The AsyncServer's ``checkedRoutingRole`` is awaited in the outer node
        coroutine; immediately before the run-state mutation we cannot await a
        store read through the sync callback.  We therefore rebuild the
        fingerprint check from the workflow snapshot's embedded agent when one
        is available, and otherwise defer to the caller-provided role.
        """
        from hhcortex.domain.workflow import matches_routing_role_fingerprint

        agents = getattr(wf, "agents", None) or []
        for agent in agents:
            if getattr(agent, "id", "") != getattr(node, "agent_id", ""):
                continue
            if matches_routing_role_fingerprint(agent, expected):
                return agent
            raise ValueError(
                f"节点「{node.id}」的路由角色配置已变更或不可用；请恢复原角色配置，或新建 Run"
            )
        for agent in getattr(wf, "agent_roles", None) or []:
            if getattr(agent, "id", "") == getattr(node, "agent_id", ""):
                if matches_routing_role_fingerprint(agent, expected):
                    return agent
                raise ValueError(
                    f"节点「{node.id}」的路由角色配置已变更或不可用；请恢复原角色配置，或新建 Run"
                )
        return _DeferredRole(node, expected)


class _DeferredRole:
    """Placeholder returned when the role is not embedded in the snapshot."""

    def __init__(self, node: Any, expected: str) -> None:
        self.id = getattr(node, "agent_id", "")
        self.fingerprint = expected


def _class(value: Any) -> type:
    if isinstance(value, type):
        return value
    return type(value)


def _lease_held_error() -> type:
    try:
        from hhcortex.repo.errors import RunLeaseHeldError

        return RunLeaseHeldError
    except Exception:
        return type("_NeverRaised", (Exception,), {})


async def _commit_waiting(self: Any, run_id: str, mutate: Callable[[Any], None]) -> BaseException | None:
    try:
        return await _retry_deadlock(lambda: self.update_run_err(run_id, mutate))
    except Exception as exc:
        return exc


async def _retry_deadlock(fn: Callable[[], Any]) -> Any:
    try:
        from hhcortex.repo import retry_deadlock

        return await retry_deadlock(fn)
    except Exception:
        return await fn()


async def _park_for_approval(self: Any, run: Any) -> tuple[bool, Any]:
    from .node_outcome import pause_checkpoints

    clear_pause = len(pause_checkpoints(run)) == 0
    try:
        fn = getattr(getattr(self.repo, "runs", None), "park_run_for_approval", None)
        if fn is None:
            return False, None
        result = await maybe_await(fn(run, clear_pause))
        if isinstance(result, tuple):
            return bool(result[0]), result[1] if len(result) > 1 else None
        return bool(result), None
    except Exception as exc:
        return False, exc


def _make_node_context(ctx: Any) -> tuple[Any, Callable[[], None]]:
    """Create the child context for one node execution."""
    try:
        from hhcortex.runner.client import CancelContext

        child = CancelContext(ctx)
        return child, child.cancel
    except Exception:
        _log.debug("runner CancelContext unavailable", exc_info=True)
    try:
        from hhcortex.cli.agentflow import CancelContext as CliCancelContext

        child = CliCancelContext()
        return child, child.cancel
    except Exception:
        _log.debug("cli CancelContext unavailable", exc_info=True)
    return ctx, lambda: None


def _with_project_credential_env(ctx: Any, env: Any) -> Any:
    try:
        from hhcortex.runtime.project_credentials import with_project_credential_env

        return with_project_credential_env(ctx, env)
    except Exception:
        return ctx


def _with_ssh_keys(ctx: Any, credentials: Any) -> Any:
    try:
        from hhcortex.gitwork.ssh import with_ssh_keys

        keys = getattr(credentials, "git_ssh_keys", None) or {}
        return with_ssh_keys(ctx, keys)
    except Exception:
        return ctx


def _github_token(creds: Any) -> str:
    hosts = getattr(creds, "git_http_credentials", None) or {}
    github = hosts.get("github.com") if isinstance(hosts, dict) else None
    if github is None:
        return ""
    token = getattr(github, "token", None)
    if token is None and isinstance(github, dict):
        token = github.get("token", github.get("Token"))
    return str(token or "")


def _ssh_urls(repositories: list[Any]) -> list[str]:
    try:
        from .git_auth import ssh_repository_urls

        return ssh_repository_urls(repositories)
    except Exception:
        return []


def _clone_run_for_skip(r: Any) -> Any:
    import copy

    probe = copy.copy(r)
    nodes: dict[str, Any] = {}
    for ident, nr in (r.nodes or {}).items():
        nodes[ident] = copy.copy(nr) if nr is not None else None
    probe.nodes = nodes
    return probe


def _first_repository_agent(wf: Any, node: Any) -> bool:
    from .git_preparation_fallback import first_repository_agent

    return first_repository_agent(wf, node)


def _detect_frontend_project(workspace: str) -> tuple[bool, str]:
    from hhcortex.domain.preview_detect import detect_frontend_project

    result = detect_frontend_project(workspace)
    if isinstance(result, tuple):
        return bool(result[0]), str(result[1])
    return bool(result), ""


def _inspect_repository_build(workspace: str, plan: Any) -> Any:
    from hhcortex.preview.repository_build import inspect_repository_build

    return inspect_repository_build(workspace, plan)


def _repository_preview_contract(plan: Any) -> Any:
    from hhcortex.domain.repository_preview import repository_preview_build_artifact

    return repository_preview_build_artifact(plan)


def merge_contracts(agent_contracts: list[Any], node_contracts: list[Any]) -> list[Any]:
    """Merge artifact contracts from node outputs."""
    from .node_outcome import merge_artifact_contracts

    return merge_artifact_contracts(agent_contracts, node_contracts)


MergeArtifactContracts = merge_contracts


async def _run_target_scope(
    run: Any, scope: str, execute: Callable[[ExecutionTarget], Any]
) -> tuple[str, BaseException | None]:
    """Await-aware wrapper around :func:`execute_for_targets`."""
    import inspect

    from .execution_scope import execution_targets

    try:
        targets = execution_targets(run, scope)
    except Exception as exc:
        return "", exc
    if len(targets) == 1:
        try:
            result = execute(targets[0])
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, tuple) and len(result) == 2:
                output, err = result
            else:
                output, err = result, None
        except Exception as exc:
            return "", exc
        return output, err
    outputs: list[str] = []
    for target in targets:
        try:
            result = execute(target)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, tuple) and len(result) == 2:
                output, err = result
            else:
                output, err = result, None
        except Exception as exc:
            return "\n".join(outputs), exc
        if err is not None:
            return "\n".join(outputs), err
        if output:
            outputs.append(output)
    return "\n".join(outputs), None


def _workspace_run_id(run: Any) -> str:
    from .workspace_owner import workspace_run_id

    return workspace_run_id(run)


__all__ = [
    "ALL_SINKS_SKIPPED_MESSAGE",
    "NODE_DRAIN_GRACE_TIMEOUT",
    "PIPELINE_FAILED_MESSAGE",
    "AgentLoopHumanMessage",
    "AgentLoopSkipMessage",
    "ClipHumanGateDetail",
    "DockerImageBuildLabel",
    "DockerfileID",
    "FormatElapsedCN",
    "JoinGateCommands",
    "LostCLISession",
    "MarkKnowledgeReadsCited",
    "MergeArtifactContracts",
    "NodeExecuteMixin",
    "ResolveNodeExecutor",
    "ScriptLanguageLabel",
    "ScriptRouteFile",
    "WaitGroupWithGrace",
    "WorkflowSandboxRequirements",
    "agent_loop_human_message",
    "agent_loop_skip_message",
    "clip_human_gate_detail",
    "docker_image_build_label",
    "dockerfile_id",
    "format_elapsed_cn",
    "join_gate_commands",
    "lost_cli_session",
    "mark_knowledge_reads_cited",
    "merge_contracts",
    "node_control_key",
    "resolve_node_executor",
    "script_language_label",
    "script_route_file",
    "wait_group_with_grace",
    "workflow_sandbox_requirements",
]