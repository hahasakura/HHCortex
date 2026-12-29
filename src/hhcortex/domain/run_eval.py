"""Run evaluation policy, scoring and recovery helpers."""

from __future__ import annotations

from dataclasses import replace

from hhcortex.gofmt import go_quote

from .constants import (
    RunEvalPolicyVersion,
    RunEvalRecApplied,
    RunRecoveryMissingResult,
    RunRecoveryNone,
    RunRecoveryRepositoryMismatch,
    RunRecoveryRetryDecision,
)
from .models import NodeRun, Run, RunEvalDimension, RunEvalPolicy, RunEvalRecommendation
from .user import DomainError

RunEvalRunning = "running"
RunEvalSucceeded = "succeeded"
RunEvalFailed = "failed"
RunEvalRecPending = "pending"


def run_eval_policy_is_zero(policy: RunEvalPolicy) -> bool:
    return (
        not policy.enabled
        and policy.threshold == 0
        and policy.version == 0
        and len(policy.dimensions) == 0
    )


def default_run_eval_policy() -> RunEvalPolicy:
    return RunEvalPolicy(
        enabled=True,
        version=RunEvalPolicyVersion,
        threshold=70,
        dimensions=[
            RunEvalDimension(
                id="control",
                name="控制流健康",
                question="节点是否多次循环、返工或 A→B→A 打回？attempt/rework 是否超过节点上限？",
                weight=25,
            ),
            RunEvalDimension(
                id="latency",
                name="耗时与等待",
                question="单节点是否占了大部分执行时间？墙钟是否远大于实际执行（空转/排队）？",
                weight=20,
            ),
            RunEvalDimension(
                id="tools",
                name="工具浪费",
                question="是否有同工具连续失败、重复 Read/Grep 无进展、或无产物的空转调用？",
                weight=20,
            ),
            RunEvalDimension(
                id="tokens",
                name="Token 效率",
                question="Token 是否集中在单一节点？缓存命中是否过低且输入很大？",
                weight=15,
            ),
            RunEvalDimension(
                id="recovery",
                name="错误恢复",
                question="相同错误是否反复出现？门禁是否多次失败才过？失败后有没有有效变化？",
                weight=10,
            ),
            RunEvalDimension(
                id="delivery",
                name="交付完整",
                question="终态是否成功？预期产物和 verification/delivery 信号是否齐全？",
                weight=10,
            ),
        ],
    )


def effective_run_eval_policy(policy: RunEvalPolicy) -> RunEvalPolicy:
    if run_eval_policy_is_zero(policy):
        return default_run_eval_policy()
    out = replace(policy, dimensions=list(policy.dimensions))
    if len(out.dimensions) == 0:
        out.dimensions = default_run_eval_policy().dimensions
    if out.threshold <= 0:
        out.threshold = default_run_eval_policy().threshold
    if out.version == 0:
        out.version = RunEvalPolicyVersion
    out.enabled = True
    return out


def normalize_run_eval_action(target: str, action: str) -> str:
    target = (target or "").strip().lower()
    action = (action or "").strip().lower()
    if action == "":
        return ""
    if "." in action:
        return action
    if target == "":
        return action
    return target + "." + action


def run_eval_recommendation_applyable(rec: RunEvalRecommendation) -> bool:
    if rec.status == RunEvalRecApplied:
        return False
    action = normalize_run_eval_action(rec.target, rec.action)
    if action in (
        "workflow.update_node",
        "agent.upsert_gate",
        "agent.remove_gate",
        "agent.append_instructions",
        "agent.append_task_prompt",
    ):
        return (rec.target_id or "").strip() != "" or (rec.node_id or "").strip() != ""
    return False


def score_run_eval_dimensions(
    policy: RunEvalPolicy, ratings: dict[str, int]
) -> tuple[int, dict[str, int] | None, DomainError | None]:
    policy = effective_run_eval_policy(policy)
    if len(policy.dimensions) == 0:
        return 0, None, DomainError("run eval policy has no dimensions")
    clean: dict[str, int] = {}
    total_weight = 0
    weighted = 0
    for dim in policy.dimensions:
        if dim.id not in ratings:
            return 0, None, DomainError(f"missing dimension score {go_quote(dim.id)}")
        score = ratings[dim.id]
        if score < 0 or score > 100:
            return 0, None, DomainError(f"dimension {go_quote(dim.id)} score {score} out of range")
        weight = dim.weight
        if weight <= 0:
            weight = 1
        clean[dim.id] = score
        total_weight += weight
        weighted += score * weight
    if total_weight == 0:
        return 0, clean, DomainError("run eval policy weights sum to 0")
    return (weighted + total_weight // 2) // total_weight, clean, None


def terminal_run_status(status: str) -> bool:
    return (status or "").strip() in ("succeeded", "failed", "cancelled")


# --- Run recovery ---


class RunRecoveryError(Exception):
    """Error wrapper carrying the run recovery state."""

    def __init__(self, err: BaseException, state: str) -> None:
        super().__init__(str(err))
        self.error = err
        self.state = state
        self.__cause__ = err

    def unwrap(self) -> BaseException:
        """Walk the wrapped cause through the ``unwrap`` chain."""
        return self.error


def with_run_recovery(err: Exception, state: str) -> Exception:
    """Attach a recovery state to an error."""
    return RunRecoveryError(err, state)


def run_recovery_for_error(err: BaseException | None) -> str:
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, RunRecoveryError):
            return current.state
        state = getattr(current, "_run_recovery_state", None)
        if isinstance(state, str) and state != "":
            return state
        current = current.__cause__ or current.__context__
    return RunRecoveryNone


def node_run_effective_recovery_state(node: NodeRun | None) -> str:
    if node is None or node.status not in ("failed", "waiting_approval"):
        return ""
    if node.recovery_state != "":
        return node.recovery_state
    detail = (node.error or "").lower()
    if "origin differs from the frozen clone url" in detail:
        return RunRecoveryRepositoryMismatch
    if node.gate_result is None and (
        "未收到 submit_gate_result" in detail
        or "未调用 submit_gate_result" in detail
        or detail.startswith("submit_gate_result ")
        or "clear submit_gate_result:" in detail
        or "without a terminal result" in detail
    ):
        return RunRecoveryMissingResult
    if node.status == "waiting_approval" and (
        "轮次用尽" in (node.activity or "")
        or "是否重试" in (node.activity or "")
        or "max turns" in detail
    ):
        return RunRecoveryRetryDecision
    return RunRecoveryNone


def node_run_recovery_kind(node: NodeRun | None) -> str:
    state = node_run_effective_recovery_state(node)
    if state in (RunRecoveryMissingResult, RunRecoveryRepositoryMismatch):
        return state
    return ""


def node_run_recovery_summary(node: NodeRun | None) -> tuple[str, str]:
    kind = node_run_recovery_kind(node)
    if kind == RunRecoveryMissingResult:
        return "执行器退出前没有提交可验证的节点结果。", "先核对产物和 Worker 日志，再重试当前节点。"
    if kind == RunRecoveryRepositoryMismatch:
        return (
            "工作区仓库地址与本次运行发起时保存的地址不同。",
            "项目仓库绑定已变更时，请按当前配置发起新运行。重试原运行仍沿用它保存的仓库。",
        )
    return "", ""


def node_run_awaiting_retry_decision(node: NodeRun | None) -> bool:
    return (
        node is not None
        and node.status == "waiting_approval"
        and node_run_effective_recovery_state(node) == RunRecoveryRetryDecision
    )


def run_accepts_approval(run: Run) -> bool:
    return (
        run.status in ("running", "waiting")
        and not run.pause_requested
        and not run.cancel_requested
    )