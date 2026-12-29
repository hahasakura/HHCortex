"""Workflow runner binding validation and application."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hhcortex import apperr
from hhcortex.domain.constants import (
    ExecutionPoolProjectAuto,  # noqa: F401
)
from hhcortex.domain.models import (
    AgentDefinition,
    ExecutorDefinition,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.workflow import validate_workflow_runner_bindings
from hhcortex.gofmt import go_quote  # noqa: F401

MAX_SOP_NESTING = 6


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _trim(value: str) -> str:
    return (value or "").strip()


def _cmp_or(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


@dataclass
class WorkflowRunnerBinding:
    runner_id: str = ""
    step: str = ""

    @property
    def runnerID(self) -> str:
        return self.runner_id

    @property
    def step_(self) -> str:
        return self.step


@dataclass
class GraphView:
    roles: Callable[[WorkflowDefinition, str], Any]
    workflows: Callable[[str], Any]


async def _workflow_agent(store: Any, wf: WorkflowDefinition, agent_id: str) -> Any:
    try:
        from .assets import workflow_agent

        return await workflow_agent(store, wf, agent_id)
    except Exception:
        if store is None:
            return None
        catalog = getattr(store, "catalog", store)
        try:
            return await catalog.agent(agent_id)
        except Exception:
            return None


def _template_sop_role_ids(store: Any, wf: WorkflowDefinition) -> dict[str, bool]:
    try:
        from .sop_executors import template_sop_role_ids

        result = template_sop_role_ids(store, wf)
        if inspect.isawaitable(result):
            return {}
        return result or {}
    except Exception:
        return {}


async def _template_sop_role_ids_async(store: Any, wf: WorkflowDefinition) -> dict[str, bool]:
    try:
        from .sop_executors import template_sop_role_ids

        result = template_sop_role_ids(store, wf)
        if inspect.isawaitable(result):
            result = await result
        return result or {}
    except Exception:
        return {}


def _uses_sop_executor_default(
    role_ids: dict[str, bool] | None,
    wf: WorkflowDefinition,
    node: WorkflowNode,
    role: AgentDefinition,
) -> bool:
    try:
        from .sop_executors import uses_sop_executor_default

        result = uses_sop_executor_default(role_ids, wf, node, role)
        if not inspect.isawaitable(result):
            return bool(result)
    except Exception:
        pass
    return _fallback_uses_sop_executor_default(role_ids or {}, wf, node, role)


def _fallback_follows_sop_executor_default(node: WorkflowNode, role: AgentDefinition) -> bool:
    return (
        node.type == "agent"
        and node.executor_id == ""
        and (role.executor_id == "" or role.executor_id == "codebuddy")
        and _trim(role.model) == ""
        and _trim(role.effort) == ""
    )


def _fallback_uses_sop_executor_default(
    role_ids: dict[str, bool],
    wf: WorkflowDefinition,
    node: WorkflowNode,
    role: AgentDefinition,
) -> bool:
    legacy_template = (role_ids or {}).get(role.id, False) and role.project_id == wf.project_id
    baseline_resolver = (
        wf.id == "baseline-align" and role.id == "baseline-align-resolver"
    )
    return (
        role.executor_id == "" or legacy_template or baseline_resolver
    ) and _fallback_follows_sop_executor_default(node, role)


def _runner_enabled_clis(runner: Any) -> list[str]:
    try:
        from .runner_executor_support import runner_enabled_clis

        return list(runner_enabled_clis(runner) or [])
    except Exception:
        pass
    enabled: list[str] = []
    for ex in getattr(runner, "executors", None) or []:
        ex_id = getattr(ex, "id", "") or getattr(ex, "executor_id", "")
        if ex_id and ex_id not in enabled:
            enabled.append(ex_id)
    return enabled


def _runner_without_cli_error(step: str, runner: Any) -> apperr.AppError:
    try:
        from .runner_executor_support import runner_without_cli_error

        return runner_without_cli_error(step, runner)
    except Exception:
        return apperr.new(
            apperr.Kind.CONFLICT,
            f"「{step}」绑定的执行机器 {getattr(runner, 'name', '')} 未检测到任何可用的 CLI，请升级执行机器或更改绑定",
        )


def _runner_executor_mismatch(runner: Any, ex: ExecutorDefinition, step: str) -> apperr.AppError | None:
    try:
        from .runner_executor_support import runner_executor_mismatch

        return runner_executor_mismatch(runner, ex, step)
    except Exception:
        pass
    available = set(_runner_enabled_clis(runner))
    if ex is not None and ex.kind and ex.kind not in available and ex.id not in available:
        return apperr.new(
            apperr.Kind.CONFLICT,
            f"「{step}」需要 {ex.name or ex.id or ex.kind}，但绑定的执行机器 {getattr(runner, 'name', '')} 未安装该 CLI",
        )
    return None


def _resolve_node_executor(store: Any, node: WorkflowNode, role: AgentDefinition) -> Any:
    try:
        from .node_execute import resolve_node_executor

        result = resolve_node_executor(store, node, role)
        return result
    except Exception:
        return _fallback_resolve_node_executor(store, node, role)


def _fallback_resolve_node_executor(
    store: Any, node: WorkflowNode, role: AgentDefinition
) -> ExecutorDefinition:
    from hhcortex.repo import catalog as catalog_mod

    executor_id = role.executor_id or node.executor_id or "codebuddy"
    ex = catalog_mod.built_in_executor(executor_id)
    if ex is None:
        ex = catalog_mod.built_in_executor_for_kind(executor_id)
    if ex is None:
        raise ValueError(f'executor "{executor_id}" not found (agent {role.id})')
    return ex


async def _run_async_or_sync(value: Any) -> Any:
    return await _maybe_await(value)


class WorkflowRunnerBindingMixin:
    """Engine methods for workflow runner binding."""

    async def _stored_graph_async(self) -> GraphView:
        async def roles(wf: WorkflowDefinition, agent_id: str) -> Any:
            return await _workflow_agent(self.repo, wf, agent_id)

        async def workflows(workflow_id: str) -> WorkflowDefinition | None:
            catalog = self.repo.catalog
            return await catalog.workflow(workflow_id)

        return GraphView(roles=roles, workflows=workflows)

    def stored_graph(self) -> GraphView:
        async def roles(wf: WorkflowDefinition, agent_id: str) -> Any:
            return await _workflow_agent(self.repo, wf, agent_id)

        async def workflows(workflow_id: str) -> WorkflowDefinition | None:
            catalog = self.repo.catalog
            return await catalog.workflow(workflow_id)

        return GraphView(roles=roles, workflows=workflows)

    async def walk_workflow_graph(
        self,
        wf: WorkflowDefinition,
        project_id: str,
        view: GraphView,
        visit_node: Callable[[WorkflowDefinition, WorkflowNode], Any],
    ) -> None:
        seen: dict[str, bool] = {}

        async def visit(current: WorkflowDefinition, depth: int) -> None:
            if depth > MAX_SOP_NESTING or seen.get(current.id):
                return
            seen[current.id] = True
            validate_workflow_runner_bindings(current)
            for node in current.nodes or []:
                result = visit_node(current, node)
                if inspect.isawaitable(result):
                    result = await result
                if node.type != "sop":
                    continue
                child_id = _trim(node.sop_workflow_id)
                child = await _maybe_await(view.workflows(child_id))
                if (
                    child is None
                    or seen.get(child.id)
                    or not nested_loop_visible(child, project_id)
                ):
                    continue
                try:
                    from hhcortex.domain.preview_build import attach_preview_build

                    child = attach_preview_build(child)
                except Exception:
                    pass
                await visit(child, depth + 1)

        await visit(wf, 0)

    async def workflow_runner_binding(
        self, wf: WorkflowDefinition, project_id: str
    ) -> WorkflowRunnerBinding:
        view = self.stored_graph()
        binding = WorkflowRunnerBinding()

        async def visit(current: WorkflowDefinition, node: WorkflowNode) -> None:
            nonlocal binding
            runner_id = await node_runner_binding(current, node, project_id, view)
            if runner_id == "":
                return
            step = workflow_step_label(current, node)
            if binding.runner_id != "" and binding.runner_id != runner_id:
                raise runner_conflict_error(binding.step, step)
            binding = WorkflowRunnerBinding(runner_id=runner_id, step=step)

        await self.walk_workflow_graph(wf, project_id, view, visit)
        return binding

    async def validate_workflow_runner_binding(self, wf: WorkflowDefinition) -> None:
        project_id = _trim(wf.project_id)
        if project_id == "":
            return
        try:
            from hhcortex.domain.preview_build import attach_preview_build

            wf = attach_preview_build(wf)
        except Exception:
            pass
        binding = await self.workflow_runner_binding(wf, project_id)
        if binding.runner_id == "":
            return
        runner = await _repo_runner(self.repo, binding.runner_id)
        if runner is None or not len(getattr(runner, "runtimes", None) or []):
            return
        no_cli = len(_runner_enabled_clis(runner)) == 0

        async def visit(step: str, ex: ExecutorDefinition, follows_default: bool) -> None:
            if follows_default:
                if no_cli:
                    raise _runner_without_cli_error(step, runner)
                return
            mismatch = _runner_executor_mismatch(runner, ex, step)
            if mismatch is not None:
                raise mismatch

        await self.walk_runner_agent_steps(wf, project_id, visit)

    async def walk_runner_agent_steps(
        self,
        wf: WorkflowDefinition,
        project_id: str,
        visit: Callable[[str, ExecutorDefinition, bool], Any],
    ) -> None:
        view = self.stored_graph()
        role_ids_by_wf: dict[str, dict[str, bool]] = {}

        async def step_visit(current: WorkflowDefinition, node: WorkflowNode) -> None:
            if node.type != "agent":
                return
            role = await _maybe_await(view.roles(current, node.agent_id))
            if role is None:
                return
            if current.id not in role_ids_by_wf:
                role_ids_by_wf[current.id] = await _template_sop_role_ids_async(
                    self.repo, current
                )
            step = _cmp_or(node.name, node.id)
            if current.id != wf.id:
                step = workflow_step_label(current, node)
            if _uses_sop_executor_default(role_ids_by_wf[current.id], current, node, role):
                result = visit(step, ExecutorDefinition(), True)
                if inspect.isawaitable(result):
                    await result
                return
            try:
                ex = _resolve_node_executor(self.repo, node, role)
                if inspect.isawaitable(ex):
                    ex = await ex
            except Exception:
                return
            result = visit(step, ex, False)
            if inspect.isawaitable(result):
                await result

        await self.walk_workflow_graph(wf, project_id, view, step_visit)

    async def validate_role_runner_binding(self, role: AgentDefinition) -> None:
        if _trim(role.project_id) == "":
            return
        runner = await _repo_runner(self.repo, _trim(role.execution_runner_id))
        if runner is None or not len(getattr(runner, "runtimes", None) or []):
            return
        node = WorkflowNode(type="agent", agent_id=role.id)
        if _uses_sop_executor_default(None, WorkflowDefinition(), node, role):
            return
        try:
            ex = _resolve_node_executor(self.repo, node, role)
            if inspect.isawaitable(ex):
                ex = await ex
        except Exception:
            return
        mismatch = _runner_executor_mismatch(runner, ex, _cmp_or(role.name, role.id))
        if mismatch is not None:
            raise mismatch

    async def apply_workflow_runner_binding(
        self, wf: WorkflowDefinition, execution: TelemetryContext
    ) -> None:
        project_id = _cmp_or(execution.project_id, wf.project_id)
        if project_id == "" or _is_evolution_replay(execution):
            return
        runner_id = _trim(execution.issue_runner_id)
        source = "需求指定的执行机器"
        if runner_id == "":
            binding = await self.workflow_runner_binding(wf, project_id)
            if binding.runner_id == "":
                return
            runner_id = binding.runner_id
            source = "「" + binding.step + "」绑定的执行机器"
        if (
            execution.execution_pinned
            or execution.workflow_runner_pinned
            or execution.parent_run_id != ""
            or execution.workspace_run_id != ""
        ):
            if execution.execution_runner_id != runner_id:
                raise apperr.new(
                    apperr.Kind.CONFLICT,
                    source
                    + "与现有工作区所在机器不同。请使用工作区所在机器，或从新的工作区启动 LOOP",
                )
        try:
            await self.require_workflow_runner(
                project_id, execution.responsible_user_id, runner_id
            )
        except Exception as err:
            raise _wrap_source_error(source, err) from err
        execution.project_id = project_id
        execution.execution_runner_id = runner_id
        execution.workflow_runner_pinned = True
        execution.execution_pool = ""

    async def require_workflow_runner(
        self, project_id: str, user_id: int, runner_id: str
    ) -> None:
        from hhcortex.domain.constants import RunnerVersionDefaultSelection
        from hhcortex.domain.runner import runner_supports_conversation_workspace

        runner = await _repo_runner(self.repo, runner_id)
        found = runner is not None
        can_use = False
        if found:
            try:
                can_use = bool(
                    await _maybe_await(
                        self.repo.runners.can_use_runner(runner, project_id, user_id)
                    )
                )
            except Exception:
                can_use = True
        if not found or not can_use:
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                "在当前项目不可用。请检查机器是否共享给本项目，或更改绑定",
            )
        if runner.status != "online":
            raise apperr.new(
                apperr.Kind.CONFLICT, "已离线。请启动执行机器服务或更改绑定"
            )
        if not runner_supports_conversation_workspace(runner):
            raise apperr.newf(
                apperr.Kind.CONFLICT,
                "需升级至 Runner %s 或更新版本",
                RunnerVersionDefaultSelection,
            )


def _wrap_source_error(source: str, err: BaseException) -> BaseException:
    message = f"{source}{err}"
    if isinstance(err, apperr.AppError):
        return apperr.AppError(err.kind, message, dict(err.fields))
    try:
        return type(err)(message)
    except Exception:
        return RuntimeError(message)


def _is_evolution_replay(execution: TelemetryContext) -> bool:
    if getattr(execution, "evolution_replay_id", ""):
        return True
    check = getattr(execution, "is_evolution_replay", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return False
    return False


async def _repo_runner(repo: Any, runner_id: str) -> Any:
    runners = getattr(repo, "runners", repo)
    getter = getattr(runners, "runner", None)
    if callable(getter):
        return await _maybe_await(getter(runner_id))
    getter = getattr(runners, "get_runner", None)
    if callable(getter):
        return await _maybe_await(getter(runner_id))
    getter = getattr(repo, "runner", None)
    if callable(getter):
        return await _maybe_await(getter(runner_id))
    return None


def nested_loop_visible(wf: WorkflowDefinition, project_id: str) -> bool:
    return bool(wf.generic or wf.shared or wf.project_id == project_id)


async def node_runner_binding(
    wf: WorkflowDefinition,
    node: WorkflowNode,
    project_id: str,
    view: GraphView,
) -> str:
    runner_id = ""
    if wf.project_id == project_id:
        runner_id = _trim(node.execution_runner_id)
    if runner_id == "" and node.type == "agent":
        role = await _maybe_await(view.roles(wf, node.agent_id))
        if role is not None and role.project_id == project_id:
            runner_id = _trim(role.execution_runner_id)
    return runner_id


def runner_conflict_error(first: str, second: str) -> apperr.AppError:
    return apperr.new(
        apperr.Kind.CONFLICT,
        f"「{first}」与「{second}」绑定了不同的执行机器。共享工作区的步骤必须使用同一台机器",
    )


def workflow_step_label(wf: WorkflowDefinition, node: WorkflowNode) -> str:
    return _cmp_or(wf.name, wf.id) + " / " + _cmp_or(node.name, node.id)


WorkflowRunnerBindingMixin.ValidateWorkflowRunnerBinding = (  # type: ignore[attr-defined]
    WorkflowRunnerBindingMixin.validate_workflow_runner_binding
)
WorkflowRunnerBindingMixin.ValidateRoleRunnerBinding = (  # type: ignore[attr-defined]
    WorkflowRunnerBindingMixin.validate_role_runner_binding
)


__all__ = [
    "MAX_SOP_NESTING",
    "GraphView",
    "WorkflowRunnerBinding",
    "WorkflowRunnerBindingMixin",
    "nested_loop_visible",
    "node_runner_binding",
    "runner_conflict_error",
    "workflow_step_label",
]