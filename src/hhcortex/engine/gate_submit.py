"""Agent terminal gate result submission and validation."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass

from hhcortex.domain._util import go_quote
from hhcortex.domain.models import ArtifactContract, GateResult, VerificationGate
from hhcortex.locale import ENGLISH

GATE_RESULT_ARTIFACT_NAME = "__agentflow_gate_result"
GATE_MISSING_RETRY_MARKER = "__agentflow_missing_gate_result__"

_SAFE_RUNNER_KEEP = re.compile(r"[^A-Za-z0-9._-]")


@dataclass
class VerificationRun:
    gate: VerificationGate
    on_failure: str = ""


def safe_runner_path(value: str) -> str:
    value = (value or "").strip()
    if value == "":
        return "node"
    return _SAFE_RUNNER_KEEP.sub("-", value)


def gate_result_path(node_id: str, attempt: int) -> str:
    return "/".join((".agentflow", "gate-results", safe_runner_path(node_id), f"attempt-{attempt}.json"))


def gate_result_contract(path: str) -> ArtifactContract:
    return ArtifactContract(
        name=GATE_RESULT_ARTIFACT_NAME,
        path=path,
        media_type="application/json",
        required=False,
    )


def clear_gate_result(workspace: str, path: str) -> None:
    if not (path or "").strip():
        return
    target = os.path.join(workspace, *path.replace("\\", "/").split("/"))
    if os.path.isdir(target) and not os.path.islink(target):
        try:
            shutil.rmtree(target)
        except FileNotFoundError:
            return
        return
    try:
        os.remove(target)
    except FileNotFoundError:
        return


def _byte_len(value: str) -> int:
    return len((value or "").encode("utf-8"))


def read_gate_result(workspace: str, path: str) -> GateResult | None:
    from .node_outputs import workspace_outputs

    return read_gate_result_from(workspace_outputs(workspace), path)


def read_gate_result_from(outputs, path: str) -> GateResult | None:
    try:
        raw = outputs.read_file(path)
    except FileNotFoundError:
        return None
    if raw is None:
        return None
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("cannot unmarshal value into GateResult")
        result = GateResult.from_wire(data)
    except Exception as exc:
        raise ValueError(f"submit_gate_result payload is invalid: {exc}") from exc
    result.decision = (result.decision or "").strip().lower()
    result.reason = (result.reason or "").strip()
    result.action_required = (result.action_required or "").strip()
    result.summary = (result.summary or "").strip()
    if result.decision not in ("pass", "rework", "fail", "human"):
        raise ValueError(f"submit_gate_result decision {go_quote(result.decision)} is invalid")
    if result.reason == "":
        raise ValueError("submit_gate_result reason is required")
    if result.decision == "human" and result.action_required == "":
        raise ValueError("submit_gate_result actionRequired is required for human decisions")
    if result.route and result.decision not in ("pass", "human"):
        raise ValueError("submit_gate_result route is only valid with pass or human decisions")
    if (
        _byte_len(result.reason) > 4000
        or _byte_len(result.action_required) > 4000
        or _byte_len(result.summary) > 4000
        or len(result.findings) > 50
    ):
        raise ValueError("submit_gate_result exceeds size limits")
    for finding in result.findings:
        if (
            (finding.title or "").strip() == ""
            or _byte_len(finding.title) > 500
            or _byte_len(finding.severity) > 64
            or _byte_len(finding.evidence) > 4000
        ):
            raise ValueError("submit_gate_result contains an invalid finding")
    return result


def apply_gate_result(result: GateResult | None, reject_target: str):
    """Return ``(error, action, upstream_rework)``."""
    if result is None:
        return None, "", False
    decision = result.decision
    if decision == "pass":
        return None, "", False
    if decision == "rework":
        if not (reject_target or "").strip():
            return (
                ValueError(
                    "agent requested rework but this node has no rework target (rejectTo); "
                    f"treated as fail: {result.reason}"
                ),
                "fail",
                False,
            )
        return ValueError(f"agent requested upstream rework: {result.reason}"), "reject", True
    if decision == "fail":
        return ValueError(f"agent submitted terminal failure: {result.reason}"), "fail", False
    if decision == "human":
        return ValueError(f"agent requested human confirmation: {result.reason}"), "human", False
    return ValueError(f"unsupported agent terminal decision {go_quote(decision)}"), "fail", False


_EN_TOOL = (
    "Call submit_gate_result from the agentflow-gate MCP server. The tool may be listed as "
    "mcp__agentflow-gate__submit_gate_result, agentflow-gate_submit_gate_result, or "
    "agentflow-gate-submit_gate_result. If necessary, list the server's tools to locate it. "
    "Some CLIs load MCP configuration from HOME."
)


def append_submit_gate_instruction(lang: str, prompt: str, reject_target: str, retry: bool) -> str:
    if lang == ENGLISH:
        if retry:
            return (
                "The node has no valid terminal result. Resume only to submit the result. "
                + _EN_TOOL
                + " Submit pass, rework, fail, or human with a specific reason in English. For human, "
                "also describe the required decision in actionRequired. For pass or human, include route "
                "labels if applicable. The node completes when the call succeeds."
            )
        rework = "- rework: unavailable because this node has no rework target. Choose fail if the run must stop."
        if (reject_target or "").strip() != "":
            rework = (
                f"- rework: an upstream problem requires changes in {go_quote(reject_target)}. "
                "The platform reruns that node."
            )
        body = (
            "\n\n# Submit the node result\n\n"
            f"{_EN_TOOL} Submit exactly one terminal decision:\n"
            "- pass: the task completed successfully. Include a route when applicable.\n"
            f"{rework}\n"
            "- fail: the task cannot be completed or encountered an unrecoverable error. "
            "The run stops without upstream rework.\n"
            "- human: a person must make a decision or verify the result. State what they need to "
            "confirm in actionRequired. An optional route takes effect after approval and is discarded "
            "if the task is sent back for rework.\n\n"
            "Base the decision on what actually happened. Provide a factual reason in English. For "
            "rework, use actionRequired to describe the required changes. Include findings and evidence "
            "where relevant. A successful tool call is required even when you also provide a report. If "
            "there is no custom deliverable file and the result cites the knowledge base, give the full "
            "conclusion with its [[knowledge:<id>]] citations in the final reply.\n"
        )
        return (prompt or "").rstrip("\n") + body
    if retry:
        return (
            "刚才没有收到有效的节点终态。不要重复执行任务，也不要只输出文字；请立刻调用 MCP 服务 "
            "agentflow-gate 的工具 submit_gate_result（不同 CLI 中可能带服务前缀，如 "
            "mcp__agentflow-gate__submit_gate_result、agentflow-gate_submit_gate_result 或 Cursor 中的 "
            "agentflow-gate-submit_gate_result），提交 pass、rework、fail 或 human 之一以及具体 reason。"
            "选择 pass 或 human 时可在 route 中提交路由标签。选择 human 时还必须填写 actionRequired，"
            "明确需要人工确认什么。工具列表里没直接看到时，先列出 MCP 服务 agentflow-gate 的工具再调用；"
            "不要根据进程命令行有没有 --mcp-config 判断工具是否存在，部分 CLI 从 HOME 下的配置文件加载 "
            "MCP。只有工具调用成功才算完成本节点。"
        )
    rework_instruction = "- rework：存在应由上游节点返工的问题；平台会自动打回该节点；"
    if (reject_target or "").strip() == "":
        rework_instruction = "- rework：本节点没有配置返工目标，不可选择；需要直接终止时请选择 fail；"
    else:
        rework_instruction = f"- rework：存在应由上游节点「{reject_target}」返工的问题；平台会自动打回；"
    body = (
        "\n\n# 必须提交节点终态\n\n"
        "完成任务后必须调用 MCP 服务 agentflow-gate 提供的工具 submit_gate_result（不同 CLI 中可能带服务前缀，"
        "如 mcp__agentflow-gate__submit_gate_result、agentflow-gate_submit_gate_result 或 Cursor 中的 "
        "agentflow-gate-submit_gate_result，请以当前工具列表中的实际名称为准），提交唯一终态：\n"
        "- pass：任务正常完成；平台会按 route（如有）自动流转到下游节点；\n"
        f"{rework_instruction}\n"
        "- fail：本节点无法完成或出现不可恢复错误；平台会直接标记失败，不打回上游；\n"
        "- human：无法可靠自动判断，或必须由人决策；平台会暂停并等待人工确认，此时 actionRequired 必填，"
        "必须明确说明需要人确认或决定什么。可以同时提交 route；人工批准后才会按该 route 流转，打回上游则丢弃该 route。\n\n"
        "必须根据当前真实情况选择，不要把 fail 当成 rework，也不要用 human 掩盖明确失败。reason 必须解释作出该终态的事实依据；"
        "rework 可用 actionRequired 写清返工要求；可附带 findings 和 evidence。不要用报告文本或最终回复代替工具调用。"
        "若节点未配置自定义交付物文件且结论引用了知识库，请将含 [[knowledge:<id>]] 标记的完整结论作为最终回复输出，"
        "不要在提交终态后仅回复简短确认语覆盖前文。只有该工具调用成功，本节点才算完成。"
    )
    return (prompt or "").rstrip("\n") + body


class GateSubmitMixin:
    """Gate submission helpers."""


__all__ = [
    "GATE_MISSING_RETRY_MARKER",
    "GATE_RESULT_ARTIFACT_NAME",
    "GateSubmitMixin",
    "VerificationRun",
    "append_submit_gate_instruction",
    "apply_gate_result",
    "clear_gate_result",
    "gate_result_contract",
    "gate_result_path",
    "read_gate_result",
    "read_gate_result_from",
]