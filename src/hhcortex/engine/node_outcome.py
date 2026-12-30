"""Node failure/retry outcomes, cancellation, pausing and run finishing."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import logging
from typing import Any

from hhcortex import locale
from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import RejectRequest, TelemetryEvent
from hhcortex.domain.run import run_has_active_node, run_is_workspace
from hhcortex.domain.run_eval import RunRecoveryRetryDecision, run_recovery_for_error, terminal_run_status
from hhcortex.repo.errors import RunLeaseHeldError, RunLeaseLostError

from ._common import ensure_utc, maybe_await
from .bot_control import NodeExpectation
from .lifecycle import (
    FINISH_ALL_SINKS_SKIPPED,
    FINISH_FAILED_NODE,
    FINISH_OTHER,
    can_settle_unowned,
    is_script_node,
    reset_in_flight_nodes_for_resume,
    reset_node_for_resume,
    scheduled_integrate_pending,
    settle_status_for_completed_graph,
)
from .node_outputs import (
    ERR_LEGACY_OUTPUT_TOO_LARGE,
    ERR_OUTPUT_TOO_LARGE,
    ArtifactTransferError,
    LegacyOutputTooLargeError,
    OutputTooLargeError,
)
from .run_state import is_live_status, run_write_lock_error_code
from .sop_node import SOPArtifactWriteError
from .workflow_graph import (
    all_routing_finished,
    all_succeeded,
    has_failed,
    has_waiting,
    replay_upstream_succeeded,
    workflow_for_run,
)

log = logging.getLogger(__name__)

MYSQL_LOCK_WAIT_TIMEOUT = 1205
mysqlLockWaitTimeout = MYSQL_LOCK_WAIT_TIMEOUT
MYSQL_DEADLOCK = 1213
mysqlDeadlock = MYSQL_DEADLOCK

ERR_NODE_ARTIFACT_COMMIT = "保存节点终态和产物失败"
ERR_GONGFENG_ISSUE_CLOSED = "工蜂 Issue 已关闭，不能触发 LOOP"
ERR_WORKSPACE_CONTROL_CONFIGURATION = "工作区控制通道配置错误"

_RUN_RECOVERY_NONE = getattr(domain_constants, "RunRecoveryNone", "none")

SANDBOX_INTERRUPT_MAX_RETRIES = 5
SANDBOX_INTERRUPT_BACKOFF_CAP_SECONDS = 30.0


def sandbox_interrupt_backoff_seconds(retry_number: int) -> float:
    """Exponential backoff for resumable sandbox interruptions: 1s, 2s, 4s, 8s, 16s (capped at 30s)."""
    exponent = max(int(retry_number) - 1, 0)
    return float(min(2 ** exponent, SANDBOX_INTERRUPT_BACKOFF_CAP_SECONDS))


class NodeArtifactCommitError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(ERR_NODE_ARTIFACT_COMMIT)


class GongfengIssueClosedError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(ERR_GONGFENG_ISSUE_CLOSED)


class WorkspaceControlConfigurationError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(ERR_WORKSPACE_CONTROL_CONFIGURATION)


errNodeArtifactCommit = NodeArtifactCommitError()
errGongfengIssueClosed = GongfengIssueClosedError()
ErrWorkspaceControlConfiguration = WorkspaceControlConfigurationError()


def _err_chain(err: BaseException | None) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return chain


def _matches_error(
    err: BaseException | None,
    types: tuple[type[BaseException], ...] = (),
    messages: tuple[str, ...] = (),
) -> bool:
    for item in _err_chain(err):
        if types and isinstance(item, types):
            return True
        if messages and str(item) in messages:
            return True
    return False


def _is_workspace_control_configuration_error(err: BaseException | None) -> bool:
    if err is None:
        return False
    for item in _err_chain(err):
        if type(item).__name__ == "WorkspaceControlConfigurationError":
            return True
        if str(item) == ERR_WORKSPACE_CONTROL_CONFIGURATION:
            return True
    return False


def _is_node_artifact_commit_error(err: BaseException | None) -> bool:
    for item in _err_chain(err):
        if lang_type_is(item, NodeArtifactCommitError):
            return True
        if str(item) == ERR_NODE_ARTIFACT_COMMIT:
            return True
    return False


def lang_type_is(item: BaseException, cls: type[BaseException]) -> bool:
    return isinstance(item, cls) or type(item).__name__ == cls.__name__


def is_artifact_handoff_failure(err: BaseException | None) -> bool:
    return _matches_error(
        err,
        (ArtifactTransferError, OutputTooLargeError, LegacyOutputTooLargeError),
        (
            "产物交接失败",
            ERR_OUTPUT_TOO_LARGE,
            ERR_LEGACY_OUTPUT_TOO_LARGE,
        ),
    ) or any(
        str(item).startswith("产物交接失败：") for item in _err_chain(err)
    )


def is_max_turns_err(err: BaseException | None) -> bool:
    if err is None:
        return False
    runtime_max_turns = None
    try:
        from hhcortex.runtime import runner as runtime_runner

        runtime_max_turns = getattr(runtime_runner, "ErrMaxTurns", None)
    except Exception:
        runtime_max_turns = None
    if runtime_max_turns is not None:
        for item in _err_chain(err):
            if item is runtime_max_turns or type(item).__name__ == "MaxTurnsError":
                return True
    if run_recovery_for_error(err) == RunRecoveryRetryDecision:
        return True
    msg = str(err).lower()
    return "max turns" in msg or "executor reached max turns" in msg


def _is_cwd_mount_failure(err: BaseException | None) -> bool:
    if err is None:
        return False
    try:
        from hhcortex.runtime import sandbox_docker

        fn = getattr(sandbox_docker, "is_docker_cwd_unsafe", None)
        if callable(fn):
            return bool(fn("", err))
    except Exception:
        pass
    msg = str(err).lower()
    return (
        "outside of container mount" in msg
        or "container breakout" in msg
        or ("exit status 126" in msg and "oci runtime exec failed" not in msg)
    )


def should_commit_node_outcome(
    r: Any, nr: Any, generation: int, attempt: int, success: bool
) -> bool:
    if (r.generation or 0) != generation or nr is None:
        return False
    if nr.status not in ("running", "pending_input"):
        return False
    if success:
        return True
    return (nr.attempt or 0) == attempt


def should_retry_failed_attempt(node: Any, attempt: int, err: BaseException | None) -> bool:
    if (
        _is_workspace_control_configuration_error(err)
        or _matches_error(err, (SOPArtifactWriteError,))
        or _is_node_artifact_commit_error(err)
        or is_artifact_handoff_failure(err)
    ):
        return False
    if err is not None and (
        is_max_turns_err(err)
        or "verification " in str(err)
        or _is_cwd_mount_failure(err)
    ):
        return False
    return attempt < max(1, getattr(node, "max_attempts", 0) or 0)


def gate_rework_reject(allow_reject: bool, nr: Any) -> bool:
    if not allow_reject or nr is None:
        return False
    result = getattr(nr, "gate_result", None)
    if result is None:
        return False
    decision = (getattr(result, "decision", "") or "").strip().lower()
    return decision == "rework"


def resolve_gate_on_failure(gate_on_failure: str, fallback: str) -> str:
    for candidate in (gate_on_failure, fallback):
        value = (candidate or "").strip().lower()
        if value in ("loop", "reject", "fail", "human"):
            return value
    return "fail"


def node_rejects(node: Any) -> bool:
    return (getattr(node, "reject_to", "") or "") != "" and (
        (getattr(node, "on_failure", "") or "") in ("", "reject")
    )


def allow_reject_on_failure(node: Any, err: BaseException | None, gate_rejected: bool) -> bool:
    if gate_rejected:
        return True
    if not node_rejects(node) or err is None:
        return False
    if node.type in ("script", "command"):
        return True
    msg = str(err)
    if "without a terminal result" in msg:
        return False
    if is_max_turns_err(err):
        return False
    return "verification " in msg


def merge_artifact_contracts(agent_contracts: Any, node_contracts: Any) -> list[Any]:
    merged: list[Any] = []
    index: dict[str, int] = {}
    for contract in list(agent_contracts or []) + list(node_contracts or []):
        key = (contract.name or "").strip()
        if key == "":
            key = (contract.path or "").strip()
        if key in index:
            merged[index[key]] = contract
            continue
        index[key] = len(merged)
        merged.append(contract)
    return merged


async def forbid_closed_gongfeng_issue(store: Any, r: Any) -> None:
    issue_id = (getattr(r.execution_context, "issue_id", "") or "").strip()
    if issue_id == "":
        return
    issue = None
    issues = getattr(store, "issues", None) if store is not None else None
    fn = getattr(issues, "issue", None)
    if callable(fn):
        try:
            issue = await maybe_await(fn(issue_id))
        except Exception:
            issue = None
    if issue is None:
        return
    try:
        from hhcortex.domain.issue import issue_gongfeng_closed
    except Exception:
        def issue_gongfeng_closed(item: Any) -> bool:
            return bool(getattr(item, "gongfeng_closed", False))

    if issue_gongfeng_closed(issue):
        raise GongfengIssueClosedError()


def pause_checkpoints(r: Any) -> list[str]:
    paused: list[str] = []
    for node_id, nr in (getattr(r, "nodes", None) or {}).items():
        if is_user_paused_node(nr):
            paused.append(node_id)
    if len(paused) == 0 and not run_is_workspace(r):
        events = getattr(r, "events", None) or []
        for ev in reversed(events):
            if getattr(ev, "type", "") == "group.sop_restored":
                nr = (r.nodes or {}).get(ev.node_id)
                if (
                    nr is not None
                    and nr.status == "pending"
                    and nr.activity == "切回 SOP，等待继续"
                    and replay_upstream_succeeded(r, ev.node_id)
                ):
                    paused.append(ev.node_id)
                break
    return paused


def is_user_paused_node(nr: Any) -> bool:
    if nr is None or nr.status != "waiting_approval":
        return False
    activity = nr.activity or ""
    return "用户暂停" in activity or "paused by user" in activity.lower()


def parked_at_ordinary_gate(r: Any) -> bool:
    return (
        not run_has_active_node(r)
        and has_waiting(r.workflow_snapshot, r)
        and len(pause_checkpoints(r)) == 0
    )


def has_active_node(r: Any) -> bool:
    for nr in (getattr(r, "nodes", None) or {}).values():
        if nr is not None and nr.status in ("running", "waiting_approval", "pending_input"):
            return True
    return False


def _write_lock_code(err: BaseException | None) -> int:
    if err is None:
        return 0
    try:
        return run_write_lock_error_code(err)
    except Exception:
        return 0


async def _retry_write(fn: Any) -> BaseException | None:
    last: BaseException | None = None
    for attempt in range(6):
        try:
            result = fn()
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            result = exc
        if isinstance(result, BaseException):
            last = result
            code = _write_lock_code(result)
            if code == MYSQL_DEADLOCK and attempt < 5:
                await asyncio.sleep(min((1 << attempt) * 0.005, 0.08))
                continue
            return result
        return result
    return last


class NodeOutcomeMixin:
    """Engine methods for node outcomes."""

    def owns_run(self, r: Any) -> bool:
        enabled = bool(getattr(self, "execute_runs", False))
        instance_id = getattr(self, "instance_id", "") or ""
        lease_until = ensure_utc(getattr(r, "lease_until", None))
        now = dt.datetime.now(dt.UTC)
        return (
            enabled
            and (r.owner_instance_id or "") == instance_id
            and (r.generation or 0) > 0
            and lease_until is not None
            and lease_until > now
        )

    async def wait_approval(self, run_id: str, node: Any, msg: str) -> None:
        def mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node.id)
            if nr is None:
                return
            nr.status = "waiting_approval"
            nr.recovery_state = _RUN_RECOVERY_NONE
            nr.finished_at = dt.datetime.now(dt.UTC)
            self.event(r, node.id, "gate.waiting", msg)

        await self.update_run(run_id, mutate)

    async def node_failed(
        self, run_id: str, node: Any, err: BaseException, allow_reject: bool
    ) -> None:
        r = await self.repo.runs.run_state(run_id)
        if r is None:
            return
        nr = (r.nodes or {}).get(node.id)
        if nr is None:
            return
        await self.node_failed_at(
            run_id, node, nr.attempt, r.generation, err, allow_reject
        )

    async def node_failed_at(
        self,
        run_id: str,
        node: Any,
        attempt: int,
        generation: int,
        err: BaseException,
        allow_reject: bool,
    ) -> None:
        reject_from: NodeExpectation | None = None
        configuration_failure = _is_workspace_control_configuration_error(err)

        def store_failure(r: Any) -> None:
            nonlocal reject_from
            nr = (r.nodes or {}).get(node.id)
            if not should_commit_node_outcome(r, nr, generation, attempt, False):
                return
            previous_status = nr.status
            nr.error = str(err)
            nr.recovery_state = run_recovery_for_error(err)
            nr.finished_at = dt.datetime.now(dt.UTC)
            target = (r.nodes or {}).get(node.reject_to) if node.reject_to else None
            rework_budget = (
                (node.reject_to or "") != ""
                and target is not None
                and (target.rework_count or 0) >= max(1, getattr(node, "max_reworks", 0) or 0)
            )
            if should_retry_failed_attempt(node, nr.attempt, err) and not gate_rework_reject(
                allow_reject, nr
            ):
                nr.feedback = str(err)
                nr.status = "pending"
                nr.child_run_id = ""
                self.event(r, node.id, "node.retry", "执行失败，准备重试：" + str(err))
            elif not configuration_failure and gate_rework_reject(allow_reject, nr) and rework_budget:
                nr.status = "waiting_approval"
                nr.recovery_state = _RUN_RECOVERY_NONE
                nr.activity = "返工预算耗尽，等待人工决策"
                nr.error = (
                    f"上游节点 {node.reject_to} 返工次数已用尽（MaxReworks="
                    f"{max(1, getattr(node, 'max_reworks', 0) or 0)}），无法再次打回，等待人工决策"
                    f"（批准=接受当前结果继续下游）。Agent 理由：{err}"
                )
                self.event(
                    r, node.id, "gate.waiting", "返工预算耗尽，等待人工决策：" + str(err)
                )
            else:
                nr.status = "failed"
                self.event(r, node.id, "node.failed", str(err))
            if (
                not configuration_failure
                and allow_reject
                and nr.status == "failed"
                and (node.reject_to or "") != ""
                and target is not None
                and not rework_budget
            ):
                reject_from = NodeExpectation(
                    node_id=node.id,
                    status=previous_status,
                    attempt=nr.attempt,
                    rework_count=nr.rework_count,
                )

        async def write_failure() -> BaseException | None:
            nonlocal reject_from
            reject_from = None
            return await self.update_run_err(run_id, store_failure)

        write_err = await _retry_write(write_failure)
        if _write_lock_code(write_err) == MYSQL_LOCK_WAIT_TIMEOUT:
            write_err = await _retry_write(write_failure)
        if _matches_error(write_err, (RunLeaseLostError, RunLeaseHeldError)):
            return
        if reject_from is not None and (reject_from.node_id or "") != "":
            if write_err is None:
                reject_from.status = "failed"
            req = RejectRequest(
                node_id=node.id,
                target_id=node.reject_to,
                reason="节点失败自动打回：" + str(err),
            )
            reject_fn = getattr(self, "reject", None)
            if callable(reject_fn):
                try:
                    reject_err = await maybe_await(reject_fn(run_id, req, reject_from))
                    if reject_err is not None and not isinstance(reject_err, bool):
                        log.warning(
                            "automatically reject run %s node %s: %s",
                            run_id,
                            node.id,
                            reject_err,
                        )
                except Exception as reject_err:
                    log.warning(
                        "automatically reject run %s node %s: %s", run_id, node.id, reject_err
                    )

    async def node_cancelled(self, run_id: str, node: Any) -> None:
        def mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node.id)
            if nr is None:
                return
            if r.pause_requested:
                nr.status = "waiting_approval"
                nr.recovery_state = _RUN_RECOVERY_NONE
                nr.error = ""
                nr.activity = "已由用户暂停，等待补充信息"
                if is_script_node(node):
                    nr.activity = "已由用户暂停，继续后脚本将从头执行"
            else:
                nr.status = "cancelled"
                nr.error = ""
                nr.activity = "已由用户取消"
            nr.finished_at = dt.datetime.now(dt.UTC)
            if r.pause_requested:
                self.event(r, node.id, "node.paused", (node.name or "") + " 已暂停")
            else:
                self.event(r, node.id, "node.cancelled", (node.name or "") + " 已取消")

        await self.update_run(run_id, mutate)

    async def finish_interrupted_at(self, run_id: str, generation: int) -> None:
        current = await self.repo.runs.run_state(run_id)
        if current is not None and current.pause_requested:
            await self.pause_at(run_id, generation, "运行已由用户暂停")
            return
        if current is not None and current.cancel_requested:
            await self.finish_at(run_id, generation, "cancelled", "流水线已取消")
            return
        if current is not None:
            status, msg, reason, done = settle_status_for_completed_graph(
                workflow_for_run(self.repo, current), current
            )
            if done and not (status == "succeeded" and scheduled_integrate_pending(current)):
                await self.finish_at_reason(run_id, generation, status, msg, reason)
                return
        await self.park_for_resume_at(run_id, generation, "执行实例正在退出，已挂起等待接管")

    async def park_for_resume_at(self, run_id: str, generation: int, message: str) -> None:
        self.stop_run_scheduler(run_id)
        parked = False

        def mutate(r: Any) -> None:
            nonlocal parked
            if (r.generation or 0) != generation or (
                ((r.owner_instance_id or "") != "" or (r.generation or 0) > 0)
                and not self.owns_run(r)
            ):
                return
            if terminal_run_status(r.status):
                return
            reset_in_flight_nodes_for_resume(r, "执行实例退出，等待恢复")
            r.status = "running"
            self.event(r, "", "run.parked", message)
            parked = True

        await self.update_run(run_id, mutate)
        if parked:
            detach = getattr(self, "detach_run_environment", None)
            if callable(detach):
                await maybe_await(detach(run_id))
            await self.observe(
                run_id,
                "",
                TelemetryEvent(
                    category="orchestration",
                    name="run.parked",
                    phase="finish",
                    message=message,
                ),
            )

    async def requeue_interrupted_node(
        self, run_id: str, node_id: str, attempt: int, generation: int, err: Any = None
    ) -> None:
        error_text = str(err or "").strip()[:400]

        def mutate(r: Any) -> None:
            nr = (r.nodes or {}).get(node_id)
            if not should_commit_node_outcome(r, nr, generation, attempt, False):
                return
            if nr.status not in ("running", "pending_input"):
                return
            retries = int(getattr(nr, "interrupt_retries", 0) or 0) + 1
            nr.interrupt_retries = retries
            if error_text:
                nr.interrupt_error = error_text
            if retries > SANDBOX_INTERRUPT_MAX_RETRIES:
                nr.status = "failed"
                nr.activity = ""
                nr.next_retry_at = None
                nr.failure_kind = "sandbox_interrupt"
                nr.error = (
                    f"沙箱连续中断 {retries} 次，已停止重试"
                    + (f"：{error_text}" if error_text else "")
                )
                nr.finished_at = dt.datetime.now(dt.UTC)
                self.event(r, node_id, "node.failed", nr.error)
                return
            delay = sandbox_interrupt_backoff_seconds(retries)
            nr.next_retry_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=delay)
            reset_node_for_resume(
                r,
                nr,
                f"沙箱执行中断，等待恢复（第 {retries}/{SANDBOX_INTERRUPT_MAX_RETRIES} 次，"
                f"{int(delay)} 秒后重试）",
            )
            r.status = "running"
            self.event(
                r,
                node_id,
                "node.interrupted",
                f"执行中断，节点已挂起等待恢复（第 {retries}/{SANDBOX_INTERRUPT_MAX_RETRIES} 次，"
                f"{int(delay)} 秒后重试）"
                + (f"：{error_text}" if error_text else ""),
            )

        await self.update_run(run_id, mutate)

    async def pause_at(self, run_id: str, generation: int, message: str) -> None:
        self.stop_run_scheduler(run_id)

        async def check(r: Any) -> tuple[bool, bool, BaseException | None]:
            if (r.generation or 0) != generation or (
                ((r.owner_instance_id or "") != "" or (r.generation or 0) > 0)
                and not self.owns_run(r)
            ):
                return False, False, None
            if not r.pause_requested or r.cancel_requested or not is_live_status(r.status):
                return True, False, None
            if not parked_at_ordinary_gate(r):
                if not run_has_active_node(r):
                    revision, ok = await self.repo.runs.run_revision(run_id)
                    if not ok or revision != r.revision:
                        return True, False, None
                return False, False, None
            settled = False
            err: BaseException | None = None
            try:
                settled = bool(await maybe_await(self.repo.runs.settle_run_pause_at_gate(r)))
            except Exception as exc:
                err = exc
                log.warning("settle superseded pause for run %s: %s", run_id, exc)
            return True, settled, err

        def mutate(r: Any) -> None:
            if (r.generation or 0) != generation or (
                ((r.owner_instance_id or "") != "" or (r.generation or 0) > 0)
                and not self.owns_run(r)
            ):
                return
            now = dt.datetime.now(dt.UTC)
            for node_id, nr in (r.nodes or {}).items():
                if nr is None or nr.status not in ("running", "pending_input"):
                    continue
                nr.status = "waiting_approval"
                nr.recovery_state = _RUN_RECOVERY_NONE
                nr.error = ""
                nr.activity = "已由用户暂停，等待补充信息"
                for node in getattr(r.workflow_snapshot, "nodes", None) or []:
                    if node.id == node_id and is_script_node(node):
                        nr.activity = "已由用户暂停，继续后脚本将从头执行"
                        break
                nr.finished_at = now
                self.event(r, node_id, "node.paused", "执行已暂停，等待人工补充信息")
            r.status = "waiting"
            r.cancel_requested = False
            r.pause_requested = True
            self.event(r, "", "run.paused", message)

        await self.update_run_after_check(run_id, False, check, mutate)

    async def finish(self, run_id: str, status: str, msg: str) -> None:
        r = await self.repo.runs.run_state(run_id)
        if r is None:
            return
        await self.finish_at(run_id, r.generation, status, msg)

    async def stale_graph_failure(self, run_id: str, reason: int) -> bool:
        if reason not in (FINISH_FAILED_NODE, FINISH_ALL_SINKS_SKIPPED):
            return False
        current = await self.repo.runs.run_state(run_id)
        if current is None:
            return False
        wf = workflow_for_run(self.repo, current)
        if reason == FINISH_FAILED_NODE:
            return not has_failed(wf, current)
        return not all_routing_finished(wf, current) or all_succeeded(wf, current)

    async def finish_at(self, run_id: str, generation: int, status: str, msg: str) -> None:
        await self.finish_at_reason(run_id, generation, status, msg, FINISH_OTHER)

    async def finish_at_reason(
        self, run_id: str, generation: int, status: str, msg: str, reason: int
    ) -> None:
        if await self.stale_graph_failure(run_id, reason):
            return
        self.stop_run_scheduler(run_id)
        settled_status = ""
        delivered: Any = None
        delivered_at: dt.datetime | None = None

        def mutate(r: Any) -> None:
            nonlocal settled_status, delivered, delivered_at
            settled_status, delivered = "", None
            unowned = ((r.owner_instance_id or "") != "" or (r.generation or 0) > 0) and not (
                self.owns_run(r)
            )
            if ((r.generation or 0) != generation or unowned) and not can_settle_unowned(r, status):
                return
            if terminal_run_status(r.status):
                return
            final_status, final_message = status, msg
            if r.cancel_requested and final_status != "cancelled":
                final_status = "cancelled"
                final_message = locale.text(
                    getattr(r.execution_context, "language", "") or "",
                    "流水线已取消",
                    "Pipeline cancelled",
                )
            wf = workflow_for_run(self.repo, r)
            if final_status == "failed":
                if reason == FINISH_FAILED_NODE and not has_failed(wf, r):
                    self.event(r, "", "run.finish_ignored", "失败节点已被打回，忽略过期的失败收尾")
                    return
                if reason == FINISH_ALL_SINKS_SKIPPED and (
                    not all_routing_finished(wf, r) or all_succeeded(wf, r)
                ):
                    return
                if has_active_node(r):
                    self.event(r, "", "run.finish_ignored", "仍有活动节点，忽略过期的失败收尾")
                    return
            if final_status in ("cancelled", "failed"):
                self.cancel_running_nodes(r)
            r.status = final_status
            settled_status = final_status
            self.event(r, "", "run." + final_status, final_message)
            ec = r.execution_context
            if (
                final_status == "succeeded"
                and (getattr(ec, "issue_id", "") or "") != ""
                and (getattr(ec, "parent_run_id", "") or "") == ""
                and not _is_evolution_replay(ec)
            ):
                delivered = copy.copy(r)
                delivered_at = dt.datetime.now(dt.UTC)

        updated = await self.update_run_settling(run_id, mutate)
        if not updated or settled_status == "":
            return
        if delivered is not None:
            try:
                mrs = await self.delivery_mrs_from_run(delivered)
                await _mark_issue_delivered_from_sop_mrs(
                    self.repo,
                    delivered.execution_context.issue_id,
                    mrs,
                    delivered_at,
                )
            except Exception:
                pass
        if settled_status in ("succeeded", "cancelled"):
            await self.observe(
                run_id,
                "",
                TelemetryEvent(
                    category="sandbox",
                    name="sandbox.closed",
                    phase="finish",
                    message="run sandbox released",
                ),
            )
            if settled_status == "succeeded" and getattr(self, "preview", None) is not None:
                current = await self.repo.runs.run_state(run_id)
                if current is not None:
                    finalized = await maybe_await(self.preview.begin_finalization(current))
                    if finalized:
                        return
            cleanup = getattr(self, "cleanup_run_workspace", None)
            if callable(cleanup):
                await maybe_await(cleanup(run_id))

    def cancel_running_nodes(self, r: Any) -> None:
        now = dt.datetime.now(dt.UTC)
        for node_id, nr in (getattr(r, "nodes", None) or {}).items():
            if nr is None or nr.status != "running":
                continue
            nr.status = "cancelled"
            if nr.finished_at is None or _is_zero_time(nr.finished_at):
                nr.finished_at = now
            if (nr.activity or "").strip() == "":
                nr.activity = "运行终止时仍在执行，已收敛为已取消"
            self.event(r, node_id, "node.cancelled", "运行终止，节点由执行中收敛为已取消")


def _is_zero_time(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, dt.datetime):
        return value.year <= 1
    return False


def _is_evolution_replay(ec: Any) -> bool:
    try:
        from hhcortex.domain.evolution import is_evolution_replay

        return bool(is_evolution_replay(ec))
    except Exception:
        return bool(getattr(ec, "evolution_replay_id", ""))


async def _mark_issue_delivered_from_sop_mrs(
    store: Any, issue_id: str, mrs: list[Any], delivered_at: dt.datetime | None
) -> None:
    if store is None:
        return
    candidates = [getattr(store, "delivery", None), store]
    for target in candidates:
        fn = getattr(target, "mark_issue_delivered_from_sop_mrs", None)
        if callable(fn):
            await maybe_await(fn(issue_id, mrs, delivered_at))
            return


waitApproval = NodeOutcomeMixin.wait_approval
nodeFailed = NodeOutcomeMixin.node_failed
nodeFailedAt = NodeOutcomeMixin.node_failed_at
nodeCancelled = NodeOutcomeMixin.node_cancelled
finishInterruptedAt = NodeOutcomeMixin.finish_interrupted_at
parkForResumeAt = NodeOutcomeMixin.park_for_resume_at
requeueInterruptedNode = NodeOutcomeMixin.requeue_interrupted_node
pauseAt = NodeOutcomeMixin.pause_at
finishAt = NodeOutcomeMixin.finish_at
finishAtReason = NodeOutcomeMixin.finish_at_reason
shouldCommitNodeOutcome = should_commit_node_outcome
shouldRetryFailedAttempt = should_retry_failed_attempt
isArtifactHandoffFailure = is_artifact_handoff_failure
gateReworkReject = gate_rework_reject
resolveGateOnFailure = resolve_gate_on_failure
isMaxTurnsErr = is_max_turns_err
forbidClosedGongfengIssue = forbid_closed_gongfeng_issue
nodeRejects = node_rejects
allowRejectOnFailure = allow_reject_on_failure
mergeArtifactContracts = merge_artifact_contracts
hasActiveNode = has_active_node
parkedAtOrdinaryGate = parked_at_ordinary_gate
pauseCheckpoints = pause_checkpoints

__all__ = [
    "ERR_GONGFENG_ISSUE_CLOSED",
    "ERR_NODE_ARTIFACT_COMMIT",
    "ERR_WORKSPACE_CONTROL_CONFIGURATION",
    "MYSQL_DEADLOCK",
    "MYSQL_LOCK_WAIT_TIMEOUT",
    "GongfengIssueClosedError",
    "NodeArtifactCommitError",
    "NodeOutcomeMixin",
    "WorkspaceControlConfigurationError",
    "allowRejectOnFailure",
    "allow_reject_on_failure",
    "cancelRunningNodes",
    "errGongfengIssueClosed",
    "errNodeArtifactCommit",
    "finishAt",
    "finishAtReason",
    "finishInterruptedAt",
    "forbidClosedGongfengIssue",
    "forbid_closed_gongfeng_issue",
    "gateReworkReject",
    "gate_rework_reject",
    "hasActiveNode",
    "has_active_node",
    "isArtifactHandoffFailure",
    "isMaxTurnsErr",
    "is_artifact_handoff_failure",
    "is_max_turns_err",
    "mergeArtifactContracts",
    "merge_artifact_contracts",
    "nodeCancelled",
    "nodeFailed",
    "nodeFailedAt",
    "nodeRejects",
    "node_cancelled",
    "node_failed",
    "node_failed_at",
    "node_rejects",
    "owns_run",
    "parkForResumeAt",
    "parkedAtOrdinaryGate",
    "parked_at_ordinary_gate",
    "pauseAt",
    "pauseCheckpoints",
    "pause_at",
    "pause_checkpoints",
    "requeueInterruptedNode",
    "requeue_interrupted_node",
    "resolveGateOnFailure",
    "resolve_gate_on_failure",
    "shouldCommitNodeOutcome",
    "shouldRetryFailedAttempt",
    "should_commit_node_outcome",
    "should_retry_failed_attempt",
    "staleGraphFailure",
    "waitApproval",
    "wait_approval",
]

staleGraphFailure = NodeOutcomeMixin.stale_graph_failure
cancelRunningNodes = NodeOutcomeMixin.cancel_running_nodes
wait_approval = NodeOutcomeMixin.wait_approval
node_failed = NodeOutcomeMixin.node_failed
node_failed_at = NodeOutcomeMixin.node_failed_at
node_cancelled = NodeOutcomeMixin.node_cancelled
owns_run = NodeOutcomeMixin.owns_run
requeue_interrupted_node = NodeOutcomeMixin.requeue_interrupted_node
pause_at = NodeOutcomeMixin.pause_at