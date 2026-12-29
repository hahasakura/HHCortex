"""Run creation and target selection."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from typing import Any

from hhcortex import apperr, locale
from hhcortex.domain.constants import (
    BaselineAlignWorkflowID,
    ExecutionModeCloud,
    ExecutionModeRunner,
    ExecutionPoolProjectAuto,
    RunEventSandboxSelected,
    RunKindWorkspace,
    RunnerSelectionModeAuto,
    RunnerWorkspaceLayoutShared,
    SandboxDriverDocker,
)
from hhcortex.domain.models import NodeRun, RepositoryContext, Run, TelemetryContext
from hhcortex.domain.project import assign_repository_dirs
from hhcortex.domain.runner import runner_supports_native_sandbox
from hhcortex.domain.shared_schedule import shared_schedule_version_has_asset
from hhcortex.domain.workflow import localized_template
from hhcortex.gofmt import go_quote

from ._common import maybe_await, utcnow
from .conversation_sop import borrows_conversation_workspace
from .evolution_replay import normalize_repositories
from .legacy_handoff import inherit_sop_handoff
from .run_environment import resolve_sandbox
from .workflow_routing import capture_routing_role_fingerprints
from .workspace_owner import workspace_run_id


def assign_work_branches(repositories: list[Any], generate: Callable[[], str]) -> None:
    """Give every repository without a branch the first repository's work branch."""
    if not repositories:
        return
    work_branch = ""
    first = repositories[0]
    if (
        not getattr(first, "require_existing_work_branch", False)
        and not getattr(first, "create_new_work_branch", False)
        and not getattr(first, "read_only", False)
    ):
        work_branch = (getattr(first, "work_branch", "") or "").strip()
    for repository in repositories:
        if getattr(repository, "read_only", False):
            repository.work_branch = ""
            continue
        if (getattr(repository, "work_branch", "") or "").strip() == "":
            if work_branch == "":
                work_branch = generate()
            repository.work_branch = work_branch


AssignWorkBranches = assign_work_branches


def _raise_if_error(result: Any) -> None:
    if isinstance(result, BaseException):
        raise result


def _logic_error_text(message: str, err: Any) -> str:
    text = str(err) if err is not None else ""
    if message:
        return f"{message}: {text}" if text else message
    return text


class RunStartMixin:
    """Engine methods for starting runs."""

    async def start(self, workflow_id: str, input_text: str) -> Run:
        return await maybe_await(self.start_with_context(workflow_id, input_text, RepositoryContext()))

    Start = start

    async def start_with_context(
        self, workflow_id: str, input_text: str, repository: Any = None
    ) -> Run:
        repo = repository if repository is not None else RepositoryContext()
        return await maybe_await(
            self.start_with_repositories_context(
                workflow_id, input_text, [repo], TelemetryContext()
            )
        )

    StartWithContext = start_with_context

    async def start_with_execution_context(
        self,
        workflow_id: str,
        input_text: str,
        repository: Any = None,
        execution_context: Any = None,
    ) -> Run:
        repo = repository if repository is not None else RepositoryContext()
        ec = execution_context if execution_context is not None else TelemetryContext()
        return await maybe_await(
            self.start_with_repositories_context(workflow_id, input_text, [repo], ec)
        )

    StartWithExecutionContext = start_with_execution_context

    async def start_with_repositories_context(
        self,
        workflow_id: str,
        input_text: str,
        repositories: list[Any] | None,
        execution_context: Any = None,
    ) -> Run:
        ec = execution_context if execution_context is not None else TelemetryContext()
        return await maybe_await(
            self.start_with_repositories(None, workflow_id, input_text, repositories, ec)
        )

    StartWithRepositoriesContext = start_with_repositories_context

    async def start_with_repositories(
        self,
        ctx: Any,
        workflow_id: str,
        input_text: str,
        repositories: list[Any] | None,
        execution_context: Any = None,
    ) -> Run:
        ec = execution_context if execution_context is not None else TelemetryContext()
        wf = await maybe_await(self.repo.catalog.workflow(workflow_id))
        if wf is None:
            raise RuntimeError("workflow not found")
        if getattr(wf, "status", "") == "archived":
            raise apperr.new(apperr.Kind.CONFLICT, "该 LOOP 已归档，请先恢复或选择其他流程")
        if ec.shared_schedule_id != "":
            version = await maybe_await(
                self.repo.catalog.shared_schedule_version(
                    ec.shared_schedule_id, ec.shared_schedule_version
                )
            )
            await maybe_await(self.repo.catalog.validate_shared_schedule_assets(version))
            allowed = shared_schedule_version_has_asset(version, "sop", workflow_id)
            if not allowed and ec.parent_run_id != "":
                parent = await maybe_await(self.repo.runs.run_state(ec.parent_run_id))
                if (
                    parent is not None
                    and parent.execution_context.shared_schedule_id == ec.shared_schedule_id
                    and parent.execution_context.shared_schedule_version == ec.shared_schedule_version
                    and parent.execution_context.project_id == ec.project_id
                    and parent.execution_context.responsible_user_id == ec.responsible_user_id
                ):
                    for node in parent.workflow_snapshot.nodes or []:
                        if (
                            node.type == "sop"
                            and node.sop_workflow_id == workflow_id
                            and node.id == ec.parent_node_id
                        ):
                            allowed = True
                            break
            if not allowed:
                raise RuntimeError("LOOP 不在共享任务的引用范围内")
        return await maybe_await(
            self.start_workflow_definition(ctx, wf, input_text, repositories, ec, False)
        )

    StartWithRepositories = start_with_repositories

    async def start_workflow_definition(
        self,
        ctx: Any,
        wf: Any,
        input_text: str,
        repositories: list[Any] | None = None,
        execution_context: Any = None,
        workspace: bool = False,
    ) -> Run:
        return await maybe_await(
            self.start_workflow_definition_seeded(
                ctx, wf, input_text, repositories, execution_context, workspace, None
            )
        )

    StartWorkflowDefinition = start_workflow_definition

    async def start_workflow_definition_seeded(
        self,
        ctx: Any,
        wf: Any,
        input_text: str,
        repositories: list[Any] | None,
        execution_context: Any,
        workspace: bool,
        seed: Callable[[Run], Any] | None = None,
    ) -> Run:
        if execution_context is None:
            execution_context = TelemetryContext()
        ec = copy.deepcopy(execution_context)
        try:
            from hhcortex.domain.evolution import is_evolution_replay as _is_replay

            replay = _is_replay(ec)
        except Exception:
            replay = bool(getattr(ec, "evolution_replay_id", ""))
        if replay:
            await maybe_await(self.validate_evolution_replay_definition(wf, repositories))
        if getattr(ec, "language", "") == "" and locale.from_context() == locale.ENGLISH:
            ec.language = locale.ENGLISH
        if getattr(wf, "id", "") == BaselineAlignWorkflowID:
            wf = localized_template(wf, getattr(ec, "language", ""))
        workflow_id = wf.id
        repositories = normalize_repositories(repositories or [])
        if (
            getattr(ec, "parent_run_id", "") == ""
            or not getattr(ec, "execution_pinned", False)
            or getattr(ec, "workspace_run_id", "") == ""
        ):
            assign_repository_dirs(repositories)
        with self.mu:
            draining = self.draining
            execute_runs = self.execute_runs
            instance_id = self.instance_id
            ttl = self.lease_ttl
        if draining:
            from .engine import ExecutionDisabledError

            raise ExecutionDisabledError()
        wf.collaboration_mode = ""
        wf.task_title = ""
        wf.group_members = []
        wf.sop_checkpoint = None
        wf.group_sop_handoff = None
        wf.group_history = []
        if getattr(wf, "generic", False):
            if (getattr(ec, "project_id", "") or "").strip() == "":
                raise RuntimeError("直接运行通用模板需要先选择项目")
            project = await maybe_await(self.repo.projects.project(ec.project_id))
            if project is None:
                raise RuntimeError(f"项目 {go_quote(ec.project_id)} 不存在，请刷新后重试")
        if (
            getattr(wf, "auto_select_sandbox", False)
            and not getattr(wf, "shared", False)
            and not getattr(wf, "generic", False)
            and getattr(wf, "project_id", "") != ""
        ):
            if ec.project_id == "":
                ec.project_id = wf.project_id
            if ec.project_id != wf.project_id:
                raise apperr.new(apperr.Kind.FORBIDDEN, "只能在当前项目运行其私有 LOOP")
        wf = await maybe_await(self.prepare_workflow_for_run(wf))
        workspace_sandbox_id = ""
        parent = None
        if getattr(ec, "parent_run_id", "") != "":
            parent = await maybe_await(self.repo.runs.run_state(ec.parent_run_id))
            if parent is None:
                raise RuntimeError("父 LOOP 运行不存在")
            if getattr(ec, "language", "") == "":
                ec.language = parent.execution_context.language
            if getattr(wf, "auto_select_sandbox", False):
                workspace_sandbox_id = parent.workflow_snapshot.sandbox_profile_id
            target = parent.execution_context
            if getattr(target, "execution_pool", "") == ExecutionPoolProjectAuto:
                ec.execution_pool = target.execution_pool
                ec.execution_mode = target.execution_mode
                ec.execution_runner_id = target.execution_runner_id
                ec.runner_workspace_layout = target.runner_workspace_layout
        if (
            not workspace
            and getattr(ec, "parent_run_id", "") == ""
            and getattr(ec, "workspace_run_id", "") != ""
        ):
            workspace_sandbox_id = await maybe_await(
                self.bind_sop_conversation_workspace(
                    getattr(ec, "language", ""), ec, repositories
                )
            )
        if not workspace:
            await maybe_await(self.apply_workflow_runner_binding(wf, ec))
        auto_assign = bool(
            await maybe_await(self.select_sop_execution_target(ec, not workspace))
        )
        if getattr(wf, "project_credential_ids", None):
            probe = Run(workflow_snapshot=wf, execution_context=ec)
            await maybe_await(self.resolve_run_project_credential_env(None, probe))
        profile = None
        sandbox_selection = ""
        candidates: list[Any] = []
        try:
            if workspace:
                profile = await maybe_await(
                    self.repo.catalog.conversation_sandbox(
                        getattr(ec, "project_id", ""), wf.sandbox_profile_id
                    )
                )
            elif auto_assign:
                prepared = await maybe_await(
                    self.prepare_auto_assign(
                        ctx, wf, ec, repositories, input_text, False
                    )
                )
                if isinstance(prepared, tuple) and len(prepared) == 4:
                    candidates, profile, sandbox_selection, err = prepared
                    _raise_if_error(err)
                else:
                    candidates, profile, sandbox_selection = prepared
            elif getattr(wf, "auto_select_sandbox", False):
                selected = await maybe_await(
                    self.select_sop_sandbox(
                        ctx,
                        wf,
                        ec,
                        repositories,
                        input_text,
                        workspace_sandbox_id,
                        False,
                    )
                )
                if isinstance(selected, tuple):
                    profile, sandbox_selection = selected[0], selected[1] if len(selected) > 1 else ""
                else:
                    profile = selected
            else:
                profile = await maybe_await(
                    self.repo.catalog.workflow_sandbox(wf.sandbox_profile_id)
                )
                if profile is None:
                    raise RuntimeError(
                        f"sandbox profile {go_quote(wf.sandbox_profile_id)} not found"
                    )
        except Exception as exc:
            raise exc
        sandbox = resolve_sandbox(profile)
        if getattr(ec, "workflow_runner_pinned", False) and profile.driver != SandboxDriverDocker:
            runner = await maybe_await(self.repo.runners.runner(ec.execution_runner_id))
            if runner is None or not runner_supports_native_sandbox(runner, profile.driver):
                raise apperr.newf(
                    apperr.Kind.CONFLICT, "绑定的执行机器不支持沙箱「%s」", profile.id
                )
        await maybe_await(self.require_runner_sandbox_version(ec.execution_runner_id, profile))
        if getattr(ec, "shared_schedule_id", "") != "":
            await maybe_await(
                self.validate_shared_schedule_workflow(
                    wf, getattr(ec, "project_id", ""), profile
                )
            )
        if profile.id != "":
            wf.sandbox_profile_id = profile.id
        wf.executor_defaults = {}
        if not auto_assign:
            await maybe_await(
                self.require_project_credential_runner(wf, ec.execution_runner_id)
            )
            await maybe_await(self.require_runner_executors(wf, ec))
            if getattr(ec, "responsible_user_id", 0) > 0:
                planned = await maybe_await(self.plan_sop_executors(wf, ec, False))
                if isinstance(planned, tuple) and len(planned) >= 1:
                    wf.executor_defaults = planned[0] or {}
                elif planned:
                    wf.executor_defaults = planned
            req_fn = getattr(self, "workflow_sandbox_requirements", None)
            if callable(req_fn):
                await maybe_await(req_fn(self.repo, wf))
            await maybe_await(
                self.assign_sop_work_branches(ctx, ec, repositories, input_text, utcnow(), None)
            )
            await maybe_await(
                self.require_runner_repository_capabilities(
                    ec.execution_runner_id, repositories
                )
            )
        now = utcnow()
        run_id = f"run-{time.time_ns()}"
        first_repository = repositories[0] if repositories else RepositoryContext()
        ec.run_id = run_id
        ec.trace_id = run_id
        ec.workflow_id = workflow_id
        ec.workflow_version = wf.version
        wf.sandbox_snapshot = sandbox
        fingerprints = await maybe_await(capture_routing_role_fingerprints(self.repo, wf))
        wf.routing_role_fingerprints = fingerprints or {}
        canary_names: list[str] = []
        if not workspace:
            canary_ids, canary_names = await maybe_await(
                self.assign_evolution_canaries(run_id, wf, ec)
            )
            ec.evolution_canary_ids = list(canary_ids or [])
        r = Run(
            id=run_id,
            workflow_id=workflow_id,
            workflow_snapshot=wf,
            status="running",
            input=input_text,
            repository=first_repository,
            execution_context=ec,
            nodes={},
            created_at=now,
            updated_at=now,
        )
        if repositories:
            r.repositories = list(repositories)
        for node in wf.nodes or []:
            r.nodes[node.id] = NodeRun(node_id=node.id, status="pending")
        if parent is not None and getattr(parent, "id", "") != "":
            inherit_error = inherit_sop_handoff(parent, r)
            if inherit_error is not None:
                raise inherit_error if isinstance(inherit_error, BaseException) else RuntimeError(
                    str(inherit_error)
                )
        if workspace:
            r.kind = RunKindWorkspace
            r.status = "waiting"
            self.event(r, "", "workspace.created", "对话工作区已创建")
        else:
            self.event(r, "", "run.started", "流水线开始执行")
            if sandbox_selection != "":
                self.event(r, "", RunEventSandboxSelected, sandbox_selection)
            if borrows_conversation_workspace(r):
                self.event(r, "", "workspace.shared", "复用对话工作区 " + workspace_run_id(r))
        if canary_names:
            self.event(
                r,
                "",
                "evolution.canary",
                "本次运行参与进化试用，使用「" + "、".join(canary_names) + "」的候选正文",
            )
        if seed is not None:
            await maybe_await(seed(r))
        borrow = borrows_conversation_workspace(r)
        blocked = False
        if borrow:
            blocked = bool(await maybe_await(self.workspace_blocked(r)))
        execute_here = execute_runs and not workspace and (not borrow or not blocked)
        if execute_here:
            if (instance_id or "").strip() == "" or ttl <= _zero_timedelta():
                from .engine import ExecutionDisabledError

                raise ExecutionDisabledError()
            r.owner_instance_id = instance_id
            r.generation = 1
            r.lease_until = utcnow() + ttl
        if auto_assign:
            result = await maybe_await(self.submit_auto_assign_run(r, candidates))
            _raise_if_error(result)
        else:
            await maybe_await(self.repo.runs.put_run(r))
        current = await maybe_await(self.repo.runs.run_state(r.id))
        if current is not None:
            r = current
        if not workspace:
            await maybe_await(self.record_run_asset_pins(r))
        await maybe_await(self.publish(r.id))
        if r.status == "queued":
            await maybe_await(self.promote_queued_runs_async())
        if not execute_here or r.status == "queued":
            return r
        self._spawn_execute(run_id)
        return r

    StartWorkflowDefinitionSeeded = start_workflow_definition_seeded

    async def select_sop_execution_target(self, execution_context: Any, allow_auto: bool) -> bool:
        ec = execution_context
        if (
            getattr(ec, "parent_run_id", "") != ""
            and getattr(ec, "execution_pool", "") == ExecutionPoolProjectAuto
        ):
            return False
        if (
            getattr(ec, "parent_run_id", "") == ""
            and not getattr(ec, "execution_pinned", False)
            and not getattr(ec, "workflow_runner_pinned", False)
        ):
            defaults = await maybe_await(
                self.repo.runners.resolve_runner_defaults(
                    getattr(ec, "responsible_user_id", 0),
                    getattr(ec, "project_id", ""),
                )
            )
            if (
                allow_auto
                and getattr(ec, "workspace_run_id", "") == ""
                and getattr(ec, "project_id", "") != ""
                and getattr(defaults, "project_runner_mode", "") == RunnerSelectionModeAuto
            ):
                ec.execution_pool = ExecutionPoolProjectAuto
                ec.execution_mode = ""
                ec.execution_runner_id = ""
                ec.runner_workspace_layout = ""
                return True
            ec.execution_runner_id = getattr(getattr(defaults, "runner", None), "id", "") or ""
            ec.workspace_run_id = ""
        if getattr(ec, "execution_runner_id", "") == "" and not getattr(
            ec, "execution_pinned", False
        ):
            picked = await maybe_await(
                self.cloud_pool_runner(getattr(ec, "project_id", ""))
            )
            if isinstance(picked, tuple):
                runner, ok = picked[0], bool(picked[1])
            else:
                runner, ok = picked, picked is not None
            if ok and runner is not None:
                ec.execution_runner_id = getattr(runner, "id", "") or ""
                ec.execution_pool = ExecutionModeCloud
            elif await maybe_await(
                self.cloud_pool_required(getattr(ec, "project_id", ""))
            ):
                ec.execution_pool = ExecutionModeCloud
        if (
            getattr(ec, "execution_runner_id", "") != ""
            or getattr(ec, "execution_pool", "") == ExecutionModeCloud
        ):
            ec.execution_mode = ExecutionModeRunner
            ec.runner_workspace_layout = RunnerWorkspaceLayoutShared
        else:
            ec.execution_mode = ExecutionModeCloud
        return False

    SelectSOPExecutionTarget = select_sop_execution_target

    def executes(self) -> bool:
        with self.mu:
            return bool(self.execute_runs and not self.draining)


def _zero_timedelta() -> Any:
    import datetime as dt

    return dt.timedelta(0)


__all__ = [
    "AssignWorkBranches",
    "RunStartMixin",
    "assign_work_branches",
]