"""Human control operations on runs.

Cancel, pause, approve, pass, reject, retry,
resume paused, refresh LOOP and decline retry.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any

from hhcortex import locale
from hhcortex.domain.models import NodeRun, RouteDecision
from hhcortex.domain.preview_build import attach_preview_build
from hhcortex.domain.run import run_has_active_node, run_is_workspace
from hhcortex.domain.run_eval import (
    node_run_awaiting_retry_decision,
    node_run_recovery_kind,
    run_accepts_approval,
    terminal_run_status,
)

from ._common import is_zero_time, maybe_await, model_field, utcnow
from .align import configure_baseline_align_cli
from .artifacts import append_artifact
from .bot_control import check_node_expectation
from .human_context import record_human_context
from .lifecycle import is_script_node
from .node_outcome import (
    forbid_closed_gongfeng_issue,
    is_user_paused_node,
    parked_at_ordinary_gate,
    pause_checkpoints,
)
from .run_events import append_control_telemetry
from .run_state import is_live_status
from .workflow_graph import (
    all_routing_finished,
    all_succeeded,
    descendants,
    has_failed,
    has_waiting,
    latest_workflow_definition,
    ready_nodes,
    replay_upstream_succeeded,
    workflow_for_run,
    workflow_upstream_succeeded,
)
from .workflow_routing import (
    capture_routing_role_fingerprints,
    frozen_artifact_contract_sources,
    guard_routing_role_drift,
    mark_legacy_routing_replays,
    missing_route_decision,
    routing_artifacts_for_node,
)

_log = logging.getLogger(__name__)

RESUME_PAUSED_CHILD_ACTIVITY = "等待继续子 LOOP"
LEGACY_RESUME_PAUSED_CHILD_ACTIVITY = "等待继续子 SOP"


def _normalize_expected(values: Any) -> list[Any]:
    out: list[Any] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            out.extend(v for v in value if v is not None)
        else:
            out.append(value)
    return out


def _lease_active(lease_until: Any) -> bool:
    if lease_until is None:
        return False
    try:
        from ._common import ensure_utc

        return ensure_utc(lease_until) > utcnow()
    except Exception:
        return False


def _go_values(values: Any) -> str:
    items = [str(v) for v in (values or [])]
    return "[" + " ".join(items) + "]"


def _err_text(err: Any) -> str:
    return str(err) if err is not None else ""


def _discard_container(sandboxes: Any, ctx: Any, run_id: str) -> Any:
    fn = getattr(sandboxes, "discard_run_container", None) if sandboxes is not None else None
    if not callable(fn):
        fn = getattr(sandboxes, "DiscardRunContainer", None) if sandboxes is not None else None
    if callable(fn):
        return fn(ctx, run_id)
    return None


def _issues_repo(store: Any) -> Any:
    return getattr(store, "issues", store)


def _tasks_repo(store: Any) -> Any:
    return getattr(store, "tasks", store)


async def _lookup_issue(store: Any, issue_id: str) -> Any:
    issues = _issues_repo(store)
    fn = getattr(issues, "issue", None) if issues is not None else None
    if not callable(fn):
        return None
    try:
        return await maybe_await(fn(issue_id))
    except Exception:
        return None


async def _put_issue_best_effort(store: Any, issue: Any) -> None:
    issues = _issues_repo(store)
    fn = getattr(issues, "put_issue", None) if issues is not None else None
    if not callable(fn):
        return
    try:
        await maybe_await(fn(issue))
    except Exception:
        pass


async def _lookup_task(store: Any, task_id: str) -> Any:
    tasks = _tasks_repo(store)
    fn = getattr(tasks, "task", None) if tasks is not None else None
    if not callable(fn):
        return None
    try:
        return await maybe_await(fn(task_id))
    except Exception:
        return None


async def _put_task_best_effort(store: Any, task: Any) -> None:
    tasks = _tasks_repo(store)
    fn = getattr(tasks, "put_task", None) if tasks is not None else None
    if not callable(fn):
        return
    try:
        await maybe_await(fn(task))
    except Exception:
        pass


async def mark_run_relations_running(store: Any, r: Any) -> None:
    if store is None or r is None:
        return
    ec = r.execution_context
    issue_id = (getattr(ec, "issue_id", "") or "").strip()
    if issue_id != "":
        issue = await _lookup_issue(store, issue_id)
        if issue is not None and getattr(issue, "status", "") not in ("done", "closed"):
            issue.status = "in_progress"
            issue.updated_at = utcnow()
            await _put_issue_best_effort(store, issue)
    task_id = (getattr(ec, "task_id", "") or "").strip()
    if task_id != "":
        task = await _lookup_task(store, task_id)
        if task is not None:
            task.status = "running"
            task.updated_at = utcnow()
            await _put_task_best_effort(store, task)
    return


def all_sinks_skipped_join(r: Any) -> bool:
    if r is None or r.status != "failed" or len(r.workflow_snapshot.nodes or []) == 0:
        return False
    wf = workflow_for_run(None, r)
    return all_routing_finished(wf, r) and not all_succeeded(wf, r)


def label_retry_message(label: str, note: str) -> str:
    note = (note or "").strip()
    if note == label or note.startswith(label + "\n"):
        return note
    return label + "：" + note


def resume_children_after_admission(r: Any) -> bool:
    return (
        getattr(r, "admission_state", "") in ("released", "unstarted")
        or not is_zero_time(getattr(r, "workspace_cleaned_at", None))
    )


def is_resume_paused_child_activity(activity: str) -> bool:
    return activity in (RESUME_PAUSED_CHILD_ACTIVITY, LEGACY_RESUME_PAUSED_CHILD_ACTIVITY)


def child_run_ids(r: Any) -> list[str]:
    ids: list[str] = []
    if r is None:
        return ids
    for nr in (r.nodes or {}).values():
        if nr is not None and nr.child_run_id:
            ids.append(nr.child_run_id)
    ids.sort()
    return ids


def stale_pause_at_gate(r: Any, n: Any) -> bool:
    if not r.pause_requested or r.cancel_requested:
        return False
    if r.status not in ("running", "waiting"):
        return False
    return not is_user_paused_node(n) and parked_at_ordinary_gate(r)


def resume_unpaused_graph(r: Any) -> tuple[bool, BaseException | None]:
    if r is None:
        return False, RuntimeError("run not found")
    wf = r.workflow_snapshot
    if has_waiting(wf, r):
        return False, None
    for n in wf.nodes or []:
        if (r.nodes or {}).get(n.id) is None:
            return False, None
    ready = ready_nodes(wf, r)
    r.cancel_requested = False
    r.pause_requested = False
    if run_is_workspace(r) and len(ready) == 0:
        r.status = "waiting"
        return True, None
    if len(ready) > 0 or all_succeeded(wf, r) or has_failed(wf, r):
        r.status = "running"
        return True, None
    return False, None


def resume_node_id(r: Any) -> str:
    wf = r.workflow_snapshot
    order = [n.id for n in (wf.nodes or [])]
    if len(order) == 0:
        order = sorted((r.nodes or {}).keys())
    for node_id in order:
        nr = (r.nodes or {}).get(node_id)
        if nr is not None and nr.status in ("cancelled", "failed"):
            return node_id
    ready = ready_nodes(wf, r)
    if len(ready) > 0:
        return ready[0].id
    for node_id in order:
        nr = (r.nodes or {}).get(node_id)
        if nr is not None and nr.status not in ("succeeded", "skipped"):
            return node_id
    return ""


async def overlay_latest_node_bindings(
    store: Any, r: Any, node_ids: dict[str, bool] | None
) -> None:
    if store is None or r is None or not node_ids:
        return
    snapshot = r.workflow_snapshot
    frozen_nodes = frozen_artifact_contract_sources(snapshot)
    latest = await maybe_await(latest_workflow_definition(store, r.workflow_id))
    if latest is None:
        return
    by_id = {n.id: n for n in (latest.nodes or [])}
    for n in snapshot.nodes or []:
        if not node_ids.get(n.id) or frozen_nodes.get(n.id):
            continue
        src = by_id.get(n.id)
        if src is None:
            continue
        if n.agent_id != src.agent_id or n.executor_id != src.executor_id:
            defaults = snapshot.executor_defaults
            if isinstance(defaults, dict):
                defaults.pop(n.id, None)
        n.agent_id, n.executor_id = src.agent_id, src.executor_id
        n.node_prompt = src.node_prompt
        n.artifact_outputs = src.artifact_outputs
        n.on_failure, n.reject_to = src.on_failure, src.reject_to
        n.retry_strategy, n.carry_over = src.retry_strategy, src.carry_over
        n.max_attempts = max(n.max_attempts, src.max_attempts)
        n.max_reworks = max(n.max_reworks, src.max_reworks)
    if len(frozen_nodes) == 0 and latest.version > snapshot.version:
        snapshot.version = latest.version
    return


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _reject_field(req: Any, name: str, default: Any = "") -> Any:
    for key in (name, _camel(name)):
        value = model_field(req, key, None)
        if value is not None:
            return value if isinstance(value, str) else value
    return default


class RunOpsMixin:
    """Engine methods for run operations."""

    async def persist_control_decision(self, run_id: str, r: Any, guard_revision: bool) -> None:
        if r.status == "running":
            r.cancel_requested = False
            r.pause_requested = False
        if not guard_revision and not r.pause_requested and not r.cancel_requested:
            await maybe_await(self.repo.runs.clear_run_control(run_id))
        if guard_revision:
            await maybe_await(self.repo.runs.put_run_at_revision(r, r.revision))
        else:
            await maybe_await(self.repo.runs.put_run(r))
        await maybe_await(self.publish(run_id))
        current = await maybe_await(self.repo.runs.run_state(run_id))
        if current is not None and current.status == "queued":
            await maybe_await(self.promote_queued_runs_after_control())
            return
        if self.executes():
            await maybe_await(self.resume(run_id))
            return
        if (r.owner_instance_id or "") != "":
            try:
                await maybe_await(
                    self.repo.runs.release_run_lease(run_id, r.owner_instance_id, r.generation)
                )
            except Exception:
                pass
        return

    PersistControlDecision = persist_control_decision

    async def promote_queued_runs_after_control(self) -> None:
        fn = getattr(self, "promote_queued_runs_async", None)
        if callable(fn):
            await maybe_await(fn())
            return
        fn = getattr(self.repo.runs, "promote_queued_runs", None)
        if callable(fn):
            try:
                await maybe_await(fn())
            except Exception:
                pass
        return

    async def cancel(self, run_id: str) -> None:
        try:
            cancelled = await maybe_await(self.repo.runs.cancel_queued_run(run_id))
        except LookupError as err:
            raise RuntimeError(_err_text(err)) from err
        if cancelled:
            await maybe_await(self.publish(run_id))
            await maybe_await(self.promote_queued_runs_after_control())
            return
        r = await maybe_await(self.repo.runs.run_state(run_id))
        if r is None:
            raise RuntimeError("run not found")
        lang = getattr(r.execution_context, "language", "") or ""
        cancelled_msg = locale.text(lang, "流水线已取消", "Pipeline cancelled")
        if not is_live_status(r.status):
            if terminal_run_status(r.status) and run_has_active_node(r):
                await maybe_await(self.force_terminate(run_id, "cancelled", cancelled_msg))
                return
            raise RuntimeError("run is not active")
        try:
            r = await maybe_await(self.repo.runs.request_run_cancel(run_id))
        except ValueError as err:
            raise RuntimeError(_err_text(err)) from err
        except LookupError as err:
            raise RuntimeError(_err_text(err)) from err
        full = await maybe_await(self.repo.runs.run_state(run_id))
        for child_id in child_run_ids(full):
            child = await maybe_await(self.repo.runs.run_state(child_id))
            if child is not None and is_live_status(child.status):
                try:
                    await maybe_await(self.cancel(child_id))
                except Exception:
                    pass
        try:
            await maybe_await(self.cancel_runner_tasks_for_run(run_id))
        except Exception as err:
            raise RuntimeError(f"cancel runner tasks: {err}") from err
        await maybe_await(self.publish(run_id))
        if r.status == "waiting":
            await maybe_await(self.force_terminate(run_id, "cancelled", cancelled_msg))
            return
        if await maybe_await(self.interrupt(run_id)):
            return
        await maybe_await(self.notify_run_control(run_id))
        if (
            (r.owner_instance_id or "") != ""
            and _lease_active(r.lease_until)
            and not self.owns_run(r)
        ):
            return
        try:
            r = await maybe_await(self.acquire_lease(r))
        except Exception:
            return
        settle_msg = locale.text(
            lang,
            "运行已被手动终止（调度协程不存在，可能由服务重启导致）",
            "Run was stopped manually (no active scheduler goroutine, likely after a service restart).",
        )
        await maybe_await(self.settle_orphan(run_id, settle_msg))
        with self.mu:
            instance_id = self.instance_id
        try:
            await maybe_await(self.repo.runs.release_run_lease(run_id, instance_id, r.generation))
        except Exception:
            pass
        return

    Cancel = cancel

    async def pause(self, run_id: str) -> None:
        current = await maybe_await(self.repo.runs.run_state(run_id))
        if (
            current is not None
            and current.status == "waiting"
            and parked_at_ordinary_gate(current)
        ):
            lang = getattr(current.execution_context, "language", "") or ""
            raise RuntimeError(
                locale.text(
                    lang,
                    "运行正在等待人工确认，无需暂停",
                    "The run is already waiting for human approval and does not need to be paused.",
                )
            )
        try:
            r = await maybe_await(self.repo.runs.request_run_pause(run_id))
        except ValueError as err:
            raise RuntimeError(_err_text(err)) from err
        except LookupError as err:
            raise RuntimeError(_err_text(err)) from err
        lang = getattr(r.execution_context, "language", "") or ""
        full = await maybe_await(self.repo.runs.run_state(run_id))
        for child_id in child_run_ids(full):
            child = await maybe_await(self.repo.runs.run_state(child_id))
            if child is not None and child.status == "running":
                try:
                    await maybe_await(self.pause(child_id))
                except Exception:
                    pass
        try:
            await maybe_await(self.cancel_runner_tasks_for_run(run_id))
        except Exception as err:
            raise RuntimeError(f"pause runner tasks: {err}") from err
        await maybe_await(self.publish(run_id))
        if await maybe_await(self.interrupt(run_id)):
            return
        await maybe_await(self.notify_run_control(run_id))
        if (
            (r.owner_instance_id or "") != ""
            and _lease_active(r.lease_until)
            and not self.owns_run(r)
        ):
            return
        try:
            r = await maybe_await(self.acquire_lease(r))
        except Exception:
            return
        await maybe_await(
            self.pause_at(
                run_id,
                r.generation,
                locale.text(lang, "运行已由用户暂停", "Run paused by user"),
            )
        )
        with self.mu:
            instance_id = self.instance_id
        try:
            await maybe_await(self.repo.runs.release_run_lease(run_id, instance_id, r.generation))
        except Exception:
            pass
        return

    Pause = pause

    async def approve(
        self,
        run_id: str,
        node_id: str,
        human_context: str = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            lang = getattr(r.execution_context, "language", "") or ""
            if self.executes() and await maybe_await(self.workspace_blocked(r)):
                template = locale.text(
                    lang,
                    "run %s 的工作区绑定在 %s:%s，请在绑定实例上审批（或清理该 run 的 workspace 绑定后重试）",
                    "Run %s has its workspace bound to %s:%s. Approve it on that instance, "
                    "or clear its workspace binding and retry.",
                )
                raise RuntimeError(template % (run_id, r.workspace_host, r.workspace_root))
            if self.executes():
                r = await maybe_await(self.acquire_lease(r))
            check_node_expectation(r, expected_list)
            await forbid_closed_gongfeng_issue(self.repo, r)
            n = (r.nodes or {}).get(node_id)
            if (
                n is None
                or n.status != "waiting_approval"
                or (not run_accepts_approval(r) and not stale_pause_at_gate(r, n))
            ):
                raise RuntimeError("node is not waiting for approval")
            if node_run_recovery_kind(n) != "" or node_run_awaiting_retry_decision(n):
                raise RuntimeError(
                    locale.text(
                        lang,
                        "节点执行失败，请先恢复执行",
                        "This step failed; recover the run before approving.",
                    )
                )
            wf = workflow_for_run(self.repo, r)
            route_decision: RouteDecision | None = None
            if n.gate_result is not None:
                if n.route_decision is not None:
                    route_decision = n.route_decision
                else:
                    definition = None
                    for node in wf.nodes or []:
                        if node.id == node_id:
                            definition = node
                            break
                    if definition is None:
                        raise RuntimeError("approval node definition not found")
                    route_decision = await maybe_await(
                        self.decide_node_route(
                            None,
                            r.id,
                            wf,
                            definition,
                            n.gate_result.route,
                            routing_artifacts_for_node(r, node_id),
                        )
                    )
            n.status = "succeeded"
            n.route_decision = route_decision
            n.finished_at = utcnow()
            note = record_human_context(
                r,
                node_id,
                locale.text(lang, "人工批准继续", "Approved to continue"),
                human_context,
            )
            decision = "# Approval\n\nApproved by a human gate.\n"
            if note != "":
                decision += "\n" + note + "\n"
            append_artifact(
                r,
                node_id,
                n.attempt,
                "decision",
                "decision.md",
                "text/markdown",
                decision.encode("utf-8"),
            )
            approved_msg = locale.text(lang, "人工门禁已通过", "Human approval passed")
            self.event(r, node_id, "gate.approved", approved_msg)
            append_control_telemetry(r, node_id, "gate.approved", approved_msg)
            if route_decision is not None:
                template = locale.text(lang, "人工批准路由：%s", "Approved route: %s")
                self.event(r, node_id, "route.decided", template % _go_values(route_decision.values))
            r.status = "running"
            await maybe_await(self.persist_control_decision(run_id, r, True))

    Approve = approve

    async def _pass_inner(
        self,
        run_id: str,
        node_id: str = "",
        human_context: str = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            lang = getattr(r.execution_context, "language", "") or ""
            if self.executes() and await maybe_await(self.workspace_blocked(r)):
                template = locale.text(
                    lang,
                    "run %s 的工作区绑定在 %s:%s，请在绑定实例上通过该节点（或清理该 run 的 workspace 绑定后重试）",
                    "Run %s has its workspace bound to %s:%s. Pass the step on that instance, "
                    "or clear its workspace binding and retry.",
                )
                raise RuntimeError(template % (run_id, r.workspace_host, r.workspace_root))
            if self.executes():
                r = await maybe_await(self.acquire_lease(r))
            check_node_expectation(r, expected_list)
            await forbid_closed_gongfeng_issue(self.repo, r)
            if node_id == "":
                node_id = resume_node_id(r)
            n = (r.nodes or {}).get(node_id)
            if n is None:
                raise RuntimeError("pass node not found")
            paused_script = (
                r.status == "waiting" and r.pause_requested and n.status == "waiting_approval"
            )
            if not paused_script:
                if is_live_status(r.status):
                    raise RuntimeError("run is still active")
                if r.status != "failed" or n.status != "failed":
                    raise RuntimeError("only a failed node on a failed run can be passed")
            wf = workflow_for_run(self.repo, r)
            definition = None
            for node in wf.nodes or []:
                if node.id == node_id:
                    definition = node
                    break
            if definition is None or not is_script_node(definition):
                raise RuntimeError("only a failed script node can be passed")
            for edge in wf.edges or []:
                if edge.source == node_id and edge.condition is not None and n.route_decision is None:
                    template = locale.text(
                        lang,
                        "节点 %s 尚无有效路由决策，请重试节点而不是手动通过",
                        "Step %s has no valid routing decision yet. Retry the step instead of passing it manually.",
                    )
                    raise RuntimeError(template % node_id)
            n.status = "succeeded"
            n.finished_at = utcnow()
            passed_msg = locale.text(
                lang, "人工跳过脚本，继续下游", "Manually passed script to continue downstream"
            )
            n.activity = passed_msg
            note = record_human_context(r, node_id, passed_msg, human_context)
            decision_reason = "after the node failed"
            if paused_script:
                decision_reason = "while the run was paused mid-execution"
            decision = f"# Pass\n\nManually passed by a human {decision_reason}.\n"
            if note != "":
                decision += "\n" + note + "\n"
            append_artifact(
                r,
                node_id,
                n.attempt,
                "decision",
                "decision.md",
                "text/markdown",
                decision.encode("utf-8"),
            )
            self.event(r, node_id, "node.passed", passed_msg)
            append_control_telemetry(r, node_id, "node.passed", passed_msg)
            r.cancel_requested = False
            r.pause_requested = False
            r.status = "running"
            await mark_run_relations_running(self.repo, r)
            await maybe_await(self.persist_control_decision(run_id, r, len(expected_list) > 0))

    async def pass_(
        self,
        run_id: str,
        node_id: str = "",
        human_context: str = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        await maybe_await(
            self._pass_inner(run_id, node_id, human_context, *expected_args, expected=expected)
        )
        await maybe_await(self.resume_parent_after_child_recovery(run_id))

    Pass = pass_
    pass_node = pass_
    pass_run = pass_
    pass_and_resume_parent = pass_

    async def reject(
        self,
        run_id: str,
        req: Any,
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        node_id = str(_reject_field(req, "node_id", "") or "")
        target = str(_reject_field(req, "target_id", "") or "")
        reason = str(_reject_field(req, "reason", "") or "")
        context = str(_reject_field(req, "context", "") or "")
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            if self.executes() and await maybe_await(self.workspace_blocked(r)):
                raise RuntimeError(
                    f"run {run_id} 的工作区绑定在 {r.workspace_host}:{r.workspace_root}，"
                    "请在绑定实例上打回（或清理该 run 的 workspace 绑定后重试）"
                )
            if self.executes():
                r = await maybe_await(self.acquire_lease(r))
            check_node_expectation(r, expected_list)
            await forbid_closed_gongfeng_issue(self.repo, r)
            wf = workflow_for_run(self.repo, r)
            if target == "":
                for n in wf.nodes or []:
                    if n.id == node_id:
                        target = n.reject_to
            if target == "":
                raise RuntimeError("reject target is required")
            if (r.nodes or {}).get(target) is None:
                raise RuntimeError("reject target not found")
            for n in wf.nodes or []:
                target_run = (r.nodes or {}).get(target)
                if (
                    n.id == node_id
                    and n.max_reworks > 0
                    and target_run is not None
                    and target_run.rework_count >= n.max_reworks
                ):
                    raise RuntimeError("rework limit reached")
            await maybe_await(guard_routing_role_drift(self.repo, r, target))
            reset = set(descendants(wf, target))
            reset.add(target)
            if node_id != "" and node_id != target:
                if target in descendants(wf, node_id):
                    raise RuntimeError(f"reject target {target} is downstream of {node_id}")
                reset.add(node_id)
            if not workflow_upstream_succeeded(wf, r, target):
                raise RuntimeError(f"reject target {target} has unfinished upstream nodes")
            reset_map = {node_id_key: True for node_id_key in reset}
            mark_legacy_routing_replays(r, reset_map)
            await maybe_await(overlay_latest_node_bindings(self.repo, r, reset_map))
            stale: list[str] = []
            interrupted: dict[str, bool] = {}
            for id in reset:
                nr = (r.nodes or {}).get(id)
                if nr is None:
                    continue
                stale.append(nr.child_run_id)
                if nr.status in ("running", "pending_input"):
                    interrupted[id] = True
                nr.status = "pending"
                nr.activity = ""
                nr.resume_session_id = ""
                nr.gate_result = None
                nr.route_decision = None
                nr.skip_reason = ""
                nr.error = ""
                nr.output = ""
                nr.child_run_id = ""
                nr.finished_at = None
                if id == target:
                    nr.rework_count += 1
                    nr.feedback = record_human_context(r, node_id, reason, context)
                else:
                    nr.feedback = ""
            msg = f"打回到 {target}：{reason}"
            self.event(r, node_id, "gate.rejected", msg)
            append_control_telemetry(r, node_id, "gate.rejected", msg)
            r.status = "running"
            self.cancel_live_child_runs(stale)
            await maybe_await(self.persist_control_decision(run_id, r, len(expected_list) > 0))
            await maybe_await(self.cancel_node_executions(run_id, interrupted))

    Reject = reject

    async def retry(
        self,
        run_id: str,
        node_id: str = "",
        reason: str = "",
        human_context: str = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        return await maybe_await(
            self.retry_context(None, run_id, node_id, reason, human_context, "", *expected_list)
        )

    Retry = retry

    async def retry_context(
        self,
        ctx: Any,
        run_id: str,
        node_id: str = "",
        reason: str = "",
        human_context: str = "",
        keep_child_run_id: Any = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        extra_expected = list(expected_args)
        if isinstance(keep_child_run_id, str):
            keep_id = keep_child_run_id
        else:
            keep_id = ""
            extra_expected.insert(0, keep_child_run_id)
        expected_list = _normalize_expected(extra_expected + [expected])
        await maybe_await(
            self._retry_inner(ctx, run_id, node_id, reason, human_context, keep_id, expected_list)
        )
        await maybe_await(self.resume_parent_after_child_recovery_context(ctx, run_id))

    RetryContext = retry_context

    async def _retry_inner(
        self,
        ctx: Any,
        run_id: str,
        node_id: str,
        reason: str,
        human_context: str,
        keep_child_run_id: str,
        expected_list: list[Any],
    ) -> None:
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            if self.executes() and await maybe_await(self.workspace_blocked(r)):
                raise RuntimeError(
                    f"run {run_id} 的工作区绑定在 {r.workspace_host}:{r.workspace_root}，"
                    "请在绑定实例上重试（或清理该 run 的 workspace 绑定后重试）"
                )
            if self.executes():
                r = await maybe_await(self.acquire_lease(r))
            check_node_expectation(r, expected_list)
            await forbid_closed_gongfeng_issue(self.repo, r)
            explicit_node = node_id != ""
            if node_id == "":
                node_id = resume_node_id(r)
            if node_id == "":
                if all_sinks_skipped_join(r):
                    raise RuntimeError(
                        "没有可重试的节点：最后一步因条件汇合规则被跳过，"
                        "请检查汇合规则，或从产生路由决策的节点重新运行"
                    )
                raise RuntimeError("没有可重试的节点，请查看运行失败原因，或指定节点重跑")
            if (r.nodes or {}).get(node_id) is None:
                raise RuntimeError("retry node not found")
            if len(r.workflow_snapshot.nodes or []) > 0:
                found = False
                for node in r.workflow_snapshot.nodes or []:
                    if node.id == node_id:
                        found = True
                        break
                if not found:
                    raise RuntimeError("retry node is not in the current LOOP")
            node_status = r.nodes[node_id].status
            waiting_retry = r.status == "waiting" and node_status == "waiting_approval"
            replay_succeeded = r.status == "succeeded"
            if r.status == "running" or run_has_active_node(r):
                raise RuntimeError("run is still active")
            if r.status not in ("waiting", "failed", "cancelled") and not replay_succeeded:
                raise RuntimeError(
                    "only failed, cancelled, waiting, or succeeded replay decisions can be resumed"
                )
            if explicit_node and not replay_upstream_succeeded(r, node_id):
                raise RuntimeError(
                    f"cannot replay node {node_id}: an upstream node has not succeeded"
                )
            cleaned = not is_zero_time(getattr(r, "workspace_cleaned_at", None))
            saved_checkpoint = False
            if not explicit_node and not replay_succeeded and cleaned:
                saved_checkpoint = bool(
                    await maybe_await(self.has_saved_workspace_checkpoint(run_id))
                )
            if not explicit_node and not replay_succeeded and (
                r.status == "cancelled" or (cleaned and not saved_checkpoint)
            ):
                raise RuntimeError(
                    "run workspace has been cleaned or scheduled for cleanup; "
                    "this run can no longer be retried"
                )
            wf = r.workflow_snapshot
            reset_ids = set(descendants(wf, node_id))
            reset_ids.add(node_id)
            whole_workflow = len(reset_ids) >= len(wf.nodes or [])
            revived: list[str] = []
            for node in wf.nodes or []:
                nr = (r.nodes or {}).get(node.id)
                if not (node.id in reset_ids) and nr is not None and nr.status == "cancelled":
                    revived.append(node.name)
                    reset_ids.add(node.id)
                    reset_ids.update(descendants(wf, node.id))
            await maybe_await(guard_routing_role_drift(self.repo, r, node_id))
            await maybe_await(self.validate_execution_reconnect(r, node_id))
            defer_restore = bool(await maybe_await(self.should_defer_restore_until_admitted(r)))
            if cleaned and not defer_restore:
                await maybe_await(self.restore_checkpoint_before_execution(ctx, r))
                fresh = await maybe_await(self.repo.runs.run_state(run_id))
                if fresh is not None:
                    r = fresh
                await maybe_await(self.repo.runs.reset_run_workspace_cleanup(run_id))
                r.workspace_cleaned_at = None
                if self.executes():
                    release_err = await maybe_await(self.release_run_environment(run_id, False))
                    if release_err is not None:
                        _log.warning("discard run sandbox %s: %s", run_id, release_err)
                    try:
                        await maybe_await(_discard_container(self.sandboxes, None, run_id))
                    except Exception:
                        pass
            for node in r.workflow_snapshot.nodes or []:
                if node.id == node_id and node.max_attempts <= r.nodes[node_id].attempt:
                    node.max_attempts = r.nodes[node_id].attempt + 1
            if (reason or "").strip() == "":
                if waiting_retry:
                    reason = "对话轮次用尽后人工确认重试"
                elif replay_succeeded or explicit_node:
                    reason = "从指定节点重跑"
                else:
                    reason = "从中断处继续"
            if self.executes() and not defer_restore and whole_workflow:
                release_err = await maybe_await(self.release_run_environment(run_id, False))
                if release_err is not None:
                    _log.warning("discard run sandbox %s: %s", run_id, release_err)
                try:
                    await maybe_await(_discard_container(self.sandboxes, None, run_id))
                except Exception:
                    pass
            reset_map = {key: True for key in reset_ids}
            mark_legacy_routing_replays(r, reset_map)
            await maybe_await(overlay_latest_node_bindings(self.repo, r, reset_map))
            for node in r.workflow_snapshot.nodes or []:
                if node.id == node_id and is_script_node(node):
                    human_context = ""
                    break
            note = record_human_context(r, node_id, reason, human_context)
            stale: list[str] = []
            for id in reset_ids:
                nr = (r.nodes or {}).get(id)
                if nr is None:
                    continue
                if nr.child_run_id != keep_child_run_id:
                    stale.append(nr.child_run_id)
                nr.status = "pending"
                nr.route_decision = None
                nr.skip_reason = ""
                nr.error = ""
                nr.output = ""
                nr.child_run_id = ""
                if id == node_id:
                    nr.child_run_id = keep_child_run_id
                nr.finished_at = None
                if id == node_id:
                    nr.feedback = note
                else:
                    nr.feedback = ""
            retry_label = "从中断处继续"
            if explicit_node:
                retry_label = "从指定节点重跑"
            self.event(
                r, node_id, "node.retry_requested", label_retry_message(retry_label, note)
            )
            if revived:
                self.event(
                    r,
                    "",
                    "node.retry_requested",
                    "一并恢复被取消的并行分支：" + "、".join(revived),
                )
            append_control_telemetry(
                r, node_id, "node.retry_requested", label_retry_message(retry_label, reason)
            )
            r.cancel_requested = False
            r.pause_requested = False
            r.status = "running"
            issue_id = (getattr(r.execution_context, "issue_id", "") or "").strip()
            if issue_id != "":
                issue = await _lookup_issue(self.repo, issue_id)
                if issue is not None and getattr(issue, "status", "") not in ("done", "closed"):
                    issue.status = "in_progress"
                    issue.updated_at = utcnow()
                    await _put_issue_best_effort(self.repo, issue)
            task_id = (getattr(r.execution_context, "task_id", "") or "").strip()
            if task_id != "":
                task = await _lookup_task(self.repo, task_id)
                if task is not None:
                    task.status = "running"
                    task.updated_at = utcnow()
                    await _put_task_best_effort(self.repo, task)
            self.cancel_live_child_runs(stale)
            await maybe_await(self.persist_control_decision(run_id, r, len(expected_list) > 0))

    async def should_defer_restore_until_admitted(self, r: Any) -> bool:
        if is_zero_time(getattr(r, "workspace_cleaned_at", None)):
            return False
        try:
            queued = await maybe_await(self.repo.runs.run_would_queue_on_admission(r))
        except Exception:
            return False
        if isinstance(queued, tuple):
            ok = queued[1] if len(queued) > 1 else None
            return bool(queued[0]) and ok is None
        return bool(queued)

    ShouldDeferRestoreUntilAdmitted = should_defer_restore_until_admitted

    def cancel_live_child_runs(self, ids: list[str]) -> None:
        live = [ident for ident in ids if ident]
        if len(live) == 0:
            return

        async def run_children() -> None:
            for ident in live:
                try:
                    child = await maybe_await(self.repo.runs.run_state(ident))
                    if child is not None and is_live_status(child.status):
                        await maybe_await(self.cancel(ident))
                except Exception:
                    pass

        try:
            task = asyncio.create_task(run_children())
        except RuntimeError:  # no running loop
            return
        background = getattr(self, "_background", None)
        if background is not None:
            background.add(task)
            task.add_done_callback(background.discard)
        return

    CancelLiveChildRuns = cancel_live_child_runs

    async def resume_parent_after_child_recovery(self, child_id: str) -> None:
        return await maybe_await(self.resume_parent_after_child_recovery_context(None, child_id))

    ResumeParentAfterChildRecovery = resume_parent_after_child_recovery

    async def resume_parent_after_child_recovery_context(self, ctx: Any, child_id: str) -> None:
        child = await maybe_await(self.repo.runs.run_state(child_id))
        if child is None:
            return
        parent_id = (getattr(child.execution_context, "parent_run_id", "") or "").strip()
        node_id = (getattr(child.execution_context, "parent_node_id", "") or "").strip()
        if parent_id == "" or node_id == "":
            return
        parent = await maybe_await(self.repo.runs.run_state(parent_id))
        if parent is None or parent.status != "failed":
            return
        nr = (parent.nodes or {}).get(node_id)
        if nr is None or nr.child_run_id != child_id or nr.status != "failed":
            return
        points_at_child = False
        for node in parent.workflow_snapshot.nodes or []:
            if node.id == node_id:
                points_at_child = (node.sop_workflow_id or "").strip() == child.workflow_id
        if not points_at_child:
            return
        try:
            await maybe_await(
                self.retry_context(
                    ctx,
                    parent_id,
                    node_id,
                    "子 LOOP " + child_id + " 已恢复，父流程重新接上",
                    "",
                    child_id,
                )
            )
        except Exception as err:
            _log.warning("resume parent %s after child %s recovery: %s", parent_id, child_id, err)
            return
        await maybe_await(self.resume_parent_after_child_recovery_context(ctx, parent_id))
        return

    ResumeParentAfterChildRecoveryContext = resume_parent_after_child_recovery_context

    async def resume_paused(
        self,
        run_id: str,
        human_context: str = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        return await maybe_await(
            self.resume_paused_context(None, run_id, human_context, *expected_list)
        )

    ResumePaused = resume_paused

    async def resume_paused_context(
        self,
        ctx: Any,
        run_id: str,
        human_context: str = "",
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        r = await maybe_await(self.repo.runs.run_state(run_id))
        if r is None:
            raise RuntimeError("run not found")
        check_node_expectation(r, expected_list)
        if r.status == "waiting" and r.pause_requested:
            for nr in (r.nodes or {}).values():
                if nr is None or not is_user_paused_node(nr) or nr.child_run_id == "":
                    continue
                child = await maybe_await(self.repo.runs.run_state(nr.child_run_id))
                if child is None or not child.pause_requested:
                    continue
                if child.status == "running":
                    raise RuntimeError(f"子 LOOP {child.id} 仍在停止当前任务，请稍后再继续")
                if child.status == "waiting":
                    if not resume_children_after_admission(r):
                        try:
                            await maybe_await(
                                self.resume_paused_context(ctx, child.id, human_context)
                            )
                        except Exception as err:
                            raise RuntimeError(f"继续子 LOOP {child.id}：{err}") from err
        if not await maybe_await(self.should_defer_restore_until_admitted(r)):
            await maybe_await(self.restore_conversation_workspace_if_needed(ctx, run_id))
        await maybe_await(self.resume_paused_inner(run_id, human_context, expected_list))

    ResumePausedContext = resume_paused_context

    async def resume_paused_inner(
        self,
        run_id: str,
        human_context: str = "",
        expected_list: list[Any] | None = None,
    ) -> None:
        expected = expected_list if expected_list is not None else []
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            check_node_expectation(r, expected)
            if r.status != "waiting" or not r.pause_requested:
                raise RuntimeError("run is not paused")
            if self.executes() and await maybe_await(self.workspace_blocked(r)):
                raise RuntimeError(
                    f"run {run_id} 的工作区绑定在 {r.workspace_host}:{r.workspace_root}，"
                    "请在绑定实例上继续"
                )
            try:
                active_runner_tasks = await maybe_await(
                    self.repo.runners.active_runner_tasks_for_run(run_id)
                )
            except Exception as err:
                raise RuntimeError(f"check runner tasks: {err}") from err
            if active_runner_tasks:
                raise RuntimeError("执行机器仍在停止当前任务，请等待远端进程退出后再继续")
            paused = pause_checkpoints(r)
            if len(paused) == 0:
                if not r.cancel_requested and parked_at_ordinary_gate(r):
                    r.pause_requested = False
                    msg = "已解除暂停：运行仍在等待人工确认"
                    self.event(r, "", "run.resumed", msg)
                    append_control_telemetry(r, "", "run.resumed", msg)
                    await maybe_await(self.repo.runs.put_run_at_revision(r, r.revision))
                    await maybe_await(self.publish(run_id))
                    return
                resumed, err = resume_unpaused_graph(r)
                if err is not None:
                    if isinstance(err, BaseException):
                        raise err
                    raise RuntimeError(str(err))
                if not resumed:
                    raise RuntimeError("paused node not found")
                if self.executes() and r.status == "running":
                    r = await maybe_await(self.acquire_lease(r))
                message = "人工确认直接继续运行"
                if run_is_workspace(r) and r.status == "waiting":
                    message = "继续自由协作"
                self.event(r, "", "run.resumed", message)
                append_control_telemetry(r, "", "run.resumed", message)
                if r.status == "running":
                    await mark_run_relations_running(self.repo, r)
                await maybe_await(self.persist_control_decision(run_id, r, len(expected) > 0))
                return
            if self.executes():
                r = await maybe_await(self.acquire_lease(r))
            paused.sort()
            nodes = {node.id: node for node in (r.workflow_snapshot.nodes or [])}
            first_agent = ""
            for id in paused:
                if not is_script_node(nodes.get(id)):
                    first_agent = id
                    break
            note = ""
            if first_agent != "" and (human_context or "").strip() != "":
                note = record_human_context(r, first_agent, "", human_context)
            for id in paused:
                nr = (r.nodes or {}).get(id)
                if nr is None:
                    continue
                restored_feedback = ""
                if nr.status == "pending" and nr.activity == "切回 SOP，等待继续":
                    restored_feedback = nr.feedback or ""
                nr.status = "pending"
                nr.error = ""
                nr.activity = ""
                if nr.child_run_id != "" and resume_children_after_admission(r):
                    nr.activity = RESUME_PAUSED_CHILD_ACTIVITY
                nr.finished_at = None
                nr.feedback = ""
                nr.resume_session_id = ""
                if not is_script_node(nodes.get(id)):
                    nr.feedback = (restored_feedback + "\n" + note).strip()
                    nr.resume_session_id = (nr.session_id or "").strip()
            r.cancel_requested = False
            r.pause_requested = False
            r.status = "running"
            message = "人工确认直接继续运行"
            if note != "":
                message = "人工补充信息后继续运行"
            self.event(r, paused[0], "run.resumed", message)
            append_control_telemetry(r, paused[0], "run.resumed", message)
            await mark_run_relations_running(self.repo, r)
            await maybe_await(self.persist_control_decision(run_id, r, len(expected) > 0))
        return

    ResumePausedInner = resume_paused_inner

    async def refresh_run_sop(self, run_id: str) -> None:
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            if (
                r.status == "running"
                or run_has_active_node(r)
                or (r.status != "waiting" and not terminal_run_status(r.status))
            ):
                raise RuntimeError("only a stopped run can update its LOOP")
            if self.executes():
                r = await maybe_await(self.acquire_lease(r))
            latest = await maybe_await(latest_workflow_definition(self.repo, r.workflow_id))
            if latest is None:
                raise RuntimeError("workflow not found")
            previous_version = r.workflow_snapshot.version
            previous_revision = r.workflow_snapshot.revision
            if previous_version == latest.version and previous_revision == latest.revision:
                return
            for nr in (r.nodes or {}).values():
                if nr is not None and nr.route_decision is not None:
                    raise RuntimeError(
                        "cannot refresh SOP after a routing decision; start a new run"
                    )
            conditional_sources: dict[str, bool] = {}
            for edge in r.workflow_snapshot.edges or []:
                if edge.condition is not None:
                    conditional_sources[edge.source] = True
            latest_conditional_sources: dict[str, bool] = {}
            for edge in latest.edges or []:
                if edge.condition is not None:
                    latest_conditional_sources[edge.source] = True
            for node in r.workflow_snapshot.nodes or []:
                nr = (r.nodes or {}).get(node.id)
                if (
                    nr is None
                    or nr.status != "waiting_approval"
                    or nr.route_decision is not None
                    or is_user_paused_node(nr)
                ):
                    continue
                pending = list(nr.gate_result.route or []) if nr.gate_result is not None else []
                if len(pending) > 0:
                    if conditional_sources.get(node.id) or latest_conditional_sources.get(node.id):
                        raise RuntimeError(
                            f"节点 {node.id} 存在待处理的路由决策，不能刷新 SOP；请先审批原 SOP 或重新开始运行"
                        )
                    continue
                if latest_conditional_sources.get(node.id):
                    raise RuntimeError(
                        f"节点 {node.id} 正在等待人工确认，但新版 SOP 为它新增了条件分支；"
                        "请先按原版 SOP 审批，或重新开始运行"
                    )
            latest.sandbox_profile_id = r.workflow_snapshot.sandbox_profile_id
            latest.auto_select_sandbox = r.workflow_snapshot.auto_select_sandbox
            latest.sandbox_snapshot = r.workflow_snapshot.sandbox_snapshot
            latest, align_err = configure_baseline_align_cli(latest)
            if align_err is not None:
                if isinstance(align_err, BaseException):
                    raise align_err
                raise RuntimeError(str(align_err))
            try:
                attached = attach_preview_build(latest)
                if attached is not None:
                    latest = attached
            except Exception:
                raise
            bound = copy.deepcopy(r.execution_context)
            bound.workflow_runner_pinned = True
            binding_result = await maybe_await(self.apply_workflow_runner_binding(latest, bound))
            if binding_result is not None:
                latest = binding_result
            node_id = missing_route_decision(latest, r)
            if node_id != "":
                raise RuntimeError(
                    f"无法刷新 SOP：已完成的节点「{node_id}」在新版 SOP 中需要路由决策，"
                    "请创建新 Run 或调整 SOP"
                )
            for node in latest.nodes or []:
                if (r.nodes or {}).get(node.id) is None:
                    r.nodes[node.id] = NodeRun(node_id=node.id, status="pending")
            fingerprints = await maybe_await(capture_routing_role_fingerprints(self.repo, latest))
            latest.routing_role_fingerprints = fingerprints or {}
            r.workflow_snapshot = latest
            message = (
                f"已更新为最新 LOOP：v{previous_version} #{previous_revision} → "
                f"v{latest.version} #{latest.revision}（保留当前运行环境）"
            )
            self.event(r, "", "run.workflow_refreshed", message)
            append_control_telemetry(r, "", "run.workflow_refreshed", message)
            await maybe_await(self.repo.runs.put_run(r))
            await maybe_await(self.publish(run_id))
        return

    RefreshRunSOP = refresh_run_sop

    async def decline_retry(
        self,
        run_id: str,
        node_id: str,
        *expected_args: Any,
        expected: Any = None,
    ) -> None:
        expected_list = _normalize_expected(list(expected_args) + [expected])
        async with self.state_mu:
            r = await maybe_await(self.repo.runs.run_state(run_id))
            if r is None:
                raise RuntimeError("run not found")
            check_node_expectation(r, expected_list)
            n = (r.nodes or {}).get(node_id)
            if n is None or n.status != "waiting_approval":
                raise RuntimeError("node is not waiting for approval")
            n.status = "failed"
            if (n.error or "").strip() == "":
                n.error = "对话轮次用尽，人工选择不重试"
            n.activity = "人工选择不重试"
            n.finished_at = utcnow()
            self.event(r, node_id, "agent.turns.declined", "人工选择不重试本节点")
            append_control_telemetry(r, node_id, "agent.turns.declined", "人工选择不重试本节点")
            r.status = "failed"
            if len(expected_list) > 0:
                await maybe_await(self.repo.runs.put_run_at_revision(r, r.revision))
            else:
                await maybe_await(self.repo.runs.put_run(r))
            await maybe_await(self.publish(run_id))

    DeclineRetry = decline_retry


allSinksSkippedJoin = all_sinks_skipped_join
labelRetryMessage = label_retry_message
markRunRelationsRunning = mark_run_relations_running
overlayLatestNodeBindings = overlay_latest_node_bindings
resumeChildrenAfterAdmission = resume_children_after_admission
isResumePausedChildActivity = is_resume_paused_child_activity
childRunIDs = child_run_ids
stalePauseAtGate = stale_pause_at_gate
resumeUnpausedGraph = resume_unpaused_graph
resumeNodeID = resume_node_id
resumePausedChildActivity = RESUME_PAUSED_CHILD_ACTIVITY
legacyResumePausedChildActivity = LEGACY_RESUME_PAUSED_CHILD_ACTIVITY


__all__ = [
    "LEGACY_RESUME_PAUSED_CHILD_ACTIVITY",
    "RESUME_PAUSED_CHILD_ACTIVITY",
    "RunOpsMixin",
    "all_sinks_skipped_join",
    "child_run_ids",
    "is_resume_paused_child_activity",
    "label_retry_message",
    "mark_run_relations_running",
    "overlay_latest_node_bindings",
    "resume_children_after_admission",
    "resume_node_id",
    "resume_unpaused_graph",
    "stale_pause_at_gate",
]