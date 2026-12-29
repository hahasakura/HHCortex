from __future__ import annotations

import datetime as dt
import inspect
import logging
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.mr import mr_artifact_priority, resolve_run_delivery_mrs
from hhcortex.domain.run import run_has_active_node, run_repository_contexts
from hhcortex.domain.run_eval import terminal_run_status

from .workflow_graph import all_routing_finished, all_succeeded, has_failed, has_waiting, workflow_for_run

FINISH_OTHER = 0
FINISH_FAILED_NODE = 1
FINISH_ALL_SINKS_SKIPPED = 2

ALL_SINKS_SKIPPED_MESSAGE = "所有终点节点均被跳过，流程无法完成"
PIPELINE_FAILED_MESSAGE = "流水线执行失败"
RUN_RECOVERY_NONE = getattr(domain_constants, "RunRecoveryNone", "none")

_log = logging.getLogger(__name__)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def is_script_node(node: Any) -> bool:
    return getattr(node, "type", "") in ("script", "command")


def continuing_interrupted_attempt(nr: Any) -> bool:
    if nr is None or nr.attempt <= 0 or (nr.error or "").strip() != "":
        return False
    return "等待恢复" in (nr.activity or "")


def reset_node_for_resume(r: Any, nr: Any, activity: str) -> None:
    if nr is None:
        return
    if nr.status not in ("running", "pending_input"):
        return
    nr.status = "pending"
    nr.error = ""
    nr.activity = activity
    script = False
    for node in (r.workflow_snapshot.nodes or []):
        if node.id == nr.node_id and is_script_node(node):
            script = True
            break
    if script:
        nr.resume_session_id = ""
        return
    sid = (nr.session_id or "").strip()
    if sid:
        nr.resume_session_id = sid


def reset_in_flight_nodes_for_resume(r: Any, activity: str) -> None:
    if r is None:
        return
    for nr in (r.nodes or {}).values():
        reset_node_for_resume(r, nr, activity)


def settle_status_for_completed_graph(
    wf: Any, r: Any
) -> tuple[str, str, int, bool]:
    if (
        wf.collaboration_mode == "group"
        or not wf.nodes
        or run_has_active_node(r)
    ):
        return "", "", FINISH_OTHER, False
    if all_succeeded(wf, r):
        return "succeeded", "流水线执行完成", FINISH_OTHER, True
    if all_routing_finished(wf, r):
        return "failed", ALL_SINKS_SKIPPED_MESSAGE, FINISH_ALL_SINKS_SKIPPED, True
    if has_waiting(wf, r):
        return "", "", FINISH_OTHER, False
    if has_failed(wf, r):
        return "failed", PIPELINE_FAILED_MESSAGE, FINISH_FAILED_NODE, True
    return "", "", FINISH_OTHER, False


def scheduled_integrate_pending(r: Any) -> bool:
    if (getattr(r.execution_context, "schedule_job_id", "") or "").strip() == "":
        return False
    for rc in run_repository_contexts(r):
        if (rc.integrate_branch or "").strip() != "" and (rc.work_branch or "").strip() != "":
            return True
    return False


def can_settle_unowned(r: Any, status: str) -> bool:
    if status == "succeeded" and scheduled_integrate_pending(r):
        return False
    got, _msg, _reason, ok = settle_status_for_completed_graph(workflow_for_run(None, r), r)
    return ok and got == status


def orphan_settle_status(reason: str) -> str:
    if "手动终止" in (reason or "") or "取消" in (reason or ""):
        return "cancelled"
    return "failed"


class LifecycleMixin:
    """Engine methods for lifecycle handling."""

    def stop_run_scheduler(self, run_id: str) -> None:
        with self.mu:
            cancel = self.running.get(run_id)
        if cancel is not None:
            cancel()

    def is_run_scheduler_active(self, run_id: str) -> bool:
        with self.mu:
            return run_id in self.running

    async def force_terminate(self, run_id: str, status: str, msg: str) -> None:
        self.stop_run_scheduler(run_id)

        async def mutate(r: Any) -> None:
            now = dt.datetime.now(dt.UTC)
            for nr in (r.nodes or {}).values():
                if nr is None:
                    continue
                if nr.status in ("running", "pending_input", "waiting_approval"):
                    if status == "cancelled":
                        nr.status = "cancelled"
                        nr.error = ""
                        nr.activity = "已由用户取消"
                    else:
                        nr.status = "failed"
                        nr.error = msg
                        nr.recovery_state = RUN_RECOVERY_NONE
                    nr.finished_at = now
            if status == "cancelled" or not terminal_run_status(r.status):
                r.status = status
                self.event(r, "", "run." + status, msg)

        await self.update_run(run_id, mutate)
        if status in ("succeeded", "cancelled"):
            if status == "succeeded" and self.preview is not None:
                current = await self.repo.runs.run_state(run_id)
                if current is not None:
                    finalized = await _maybe_await(self.preview.begin_finalization(current))
                    if finalized:
                        return
            await _maybe_await(self.cleanup_run_workspace(run_id))

    async def delivery_mrs_from_run(self, run: Any) -> list[Any]:
        run.artifacts = list(run.artifacts or [])
        for i, artifact in enumerate(run.artifacts):
            if artifact.content != "" or mr_artifact_priority(
                artifact.name, artifact.path, artifact.node_id
            ) <= 0:
                continue
            stored = await self.repo.runs.artifact(run.id, artifact.id)
            if stored is not None:
                run.artifacts[i] = stored
        find_branch = getattr(self, "find_branch_mr", None)
        if find_branch is None:
            find_branch = getattr(self, "FindBranchMR", None)
        results: dict[tuple[str, str], tuple[Any, bool]] = {}
        if find_branch is not None:
            for rc in run_repository_contexts(run):
                if not (rc.gongfeng_project_id or "").strip() or not (rc.work_branch or "").strip():
                    continue
                key = (rc.gongfeng_project_id, rc.work_branch)
                try:
                    mr, ok, err = await _maybe_await(
                        find_branch(rc.gongfeng_project_id, rc.work_branch)
                    )
                except Exception as exc:
                    _log.warning(
                        "resolve delivery MR run=%s project=%s branch=%s: %s",
                        run.id,
                        rc.gongfeng_project_id,
                        rc.work_branch,
                        exc,
                    )
                    results[key] = (None, False)
                    continue
                if err is not None:
                    _log.warning(
                        "resolve delivery MR run=%s project=%s branch=%s: %s",
                        run.id,
                        rc.gongfeng_project_id,
                        rc.work_branch,
                        err,
                    )
                    results[key] = (None, False)
                else:
                    results[key] = (mr, ok)

        def by_branch(rc: Any):
            return results.get((rc.gongfeng_project_id, rc.work_branch), (None, False))

        return resolve_run_delivery_mrs(run, by_branch if results else None)


__all__ = [
    "ALL_SINKS_SKIPPED_MESSAGE",
    "FINISH_ALL_SINKS_SKIPPED",
    "FINISH_FAILED_NODE",
    "FINISH_OTHER",
    "PIPELINE_FAILED_MESSAGE",
    "LifecycleMixin",
    "can_settle_unowned",
    "continuing_interrupted_attempt",
    "orphan_settle_status",
    "reset_in_flight_nodes_for_resume",
    "reset_node_for_resume",
    "scheduled_integrate_pending",
    "settle_status_for_completed_graph",
]