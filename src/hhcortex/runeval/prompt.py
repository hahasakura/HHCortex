"""Prompt construction and model result parsing for run evaluation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from hhcortex import locale
from hhcortex.domain import models
from hhcortex.domain.models import _JSONDecodeError
from hhcortex.domain.run_eval import (
    RunEvalRecPending,
    effective_run_eval_policy,
    normalize_run_eval_action,
    score_run_eval_dimensions,
)

from ._errors import RunevalError
from ._gojson import go_json_loads, go_json_marshal, sorted_map
from .english import english_prompt


def build_prompt(
    policy: models.RunEvalPolicy,
    facts: models.RunEvalFacts,
    *languages: str,
    language: str | None = None,
) -> tuple[str, str]:
    policy = effective_run_eval_policy(policy)
    selected: str | None = language
    if selected is None and languages:
        selected = languages[0]
    if selected == locale.ENGLISH:
        return english_prompt(policy, facts)

    parts: list[str] = []
    parts.append(
        "你是 AgentFlow 的 LOOP Run 评测员。根据提供的结构化 facts 和压缩 trace digest，"
        "按平台规则给这次 run 打分，并给出可落地的改进建议。\n"
    )
    parts.append("只输出一个 JSON 对象，不要 Markdown。字段：\n")
    parts.append('{"dimensions":{')
    for index, dim in enumerate(policy.dimensions):
        if index > 0:
            parts.append(",")
        parts.append('"' + dim.id + '":0')
    parts.append(
        '},"findings":[{"severity":"warn","dimension":"control","nodeId":"","ruleId":"",'
        '"message":"","evidence":""}],"summary":"","recommendations":[]}\n'
    )
    parts.append("规则：\n")
    parts.append(
        f"- 准入线 {policy.threshold} 分。dimensions 每维填写 0-100 的整数，必须覆盖全部维度。"
        "总分由服务端按权重计算。\n"
    )
    parts.append(
        "- findings 用中文，指向具体 nodeId 和 digest seq / event。"
        "severity 只能是 info/warn/error。\n"
    )
    parts.append(
        "- summary 用简洁中文，先给本次运行的质量结论，再说明最影响结果的问题或后续动作。"
        "不要重复罗列所有分数。\n"
    )
    parts.append(
        "- recommendations 可为空。每条包含中文 title（用一句话说清改什么）和 rationale（说明依据及原因）。"
        "title 不要用操作代码。\n"
    )
    parts.append(
        "- 可回写建议必须给出真实 targetId 和完整修改内容。targetId 和 nodeId 从 facts 取值。"
        "缺少可执行修改时，只给 title、rationale 和相关 nodeId。\n"
    )
    parts.append(
        "- 调整节点策略：target=workflow、action=update_node、nodeId、set，"
        "set 中只放要更新的 maxAttempts/maxReworks/onFailure/retryStrategy。\n"
    )
    parts.append(
        "- 追加角色任务说明：target=agent、action=append_task_prompt、text，"
        "text 填写实际要追加的完整正文。\n"
    )
    parts.append(
        "- 修改角色门禁：target=agent、action=upsert_gate、gate，"
        "gate 包含 id/name/mode/required 及适用的 stage/commands/executionScope/onFailure。"
        "移除门禁用 action=remove_gate 并给出 gate.id。\n"
    )
    parts.append("- 不要整份重写 LOOP 或角色，不要改边或删节点。\n")
    parts.append("评分维度：\n")
    for dim in policy.dimensions:
        parts.append(
            f"- {dim.id}（{dim.name}，权重 {dim.weight}）：{dim.question}\n"
        )
    wire = facts.to_wire()
    if isinstance(wire.get("eventTypes"), dict):
        wire["eventTypes"] = sorted_map(wire["eventTypes"])
    raw = go_json_marshal(wire)
    return "".join(parts), "评测这次 LOOP run。facts=" + raw


def parse_model_result(
    raw: str, policy: models.RunEvalPolicy
) -> models.RunEvalResult:
    policy = effective_run_eval_policy(policy)
    body = extract_json_object(raw)
    if body == "":
        raise RunevalError("model did not return JSON")
    try:
        parsed = go_json_loads(body)
        if not isinstance(parsed, dict):
            raise TypeError("cannot unmarshal JSON into struct")
        summary = parsed.get("summary")
        if summary is None:
            summary = ""
        if not isinstance(summary, str):
            raise TypeError("summary must be a string")
        dimensions = _parse_dimensions(parsed.get("dimensions"))
        findings = _parse_findings(parsed.get("findings"))
        recommendations = _parse_recommendations(parsed.get("recommendations"))
    except (RunevalError, ValueError, TypeError, _JSONDecodeError) as exc:
        raise RunevalError(f"invalid eval JSON: {exc}") from exc
    if summary.strip() == "":
        raise RunevalError("eval summary is required")
    score, dims, err = score_run_eval_dimensions(policy, dimensions)
    if err is not None:
        raise RunevalError(str(err))
    recs = [
        normalize_recommendation(rec, index)
        for index, rec in enumerate(recommendations)
    ]
    return models.RunEvalResult(
        score=score,
        passed=score >= policy.threshold,
        dimensions=dims or {},
        findings=findings,
        summary=summary.strip(),
        recommendations=recs,
    )


def _parse_dimensions(value: Any) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError("dimensions must be an object")
    out: dict[str, int] = {}
    for key, rating in value.items():
        if isinstance(rating, bool) or not isinstance(rating, int):
            raise TypeError(
                f"cannot unmarshal {type(rating).__name__} into Go value of type int"
            )
        out[str(key)] = rating
    return out


def _parse_findings(value: Any) -> list[models.RunEvalFinding]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError("findings must be an array")
    out: list[models.RunEvalFinding] = []
    for item in value:
        if item is not None and not isinstance(item, dict):
            raise ValueError("finding must be an object")
        out.append(models.RunEvalFinding.from_wire(item))
    return out


def _parse_recommendations(value: Any) -> list[models.RunEvalRecommendation]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError("recommendations must be an array")
    out: list[models.RunEvalRecommendation] = []
    for item in value:
        if item is not None and not isinstance(item, dict):
            raise ValueError("recommendation must be an object")
        rec = models.RunEvalRecommendation.from_wire(item)
        # JSON that omits or nulls "set" leaves the map unset; the generated
        # Python decoder uses an empty dict for both, but the unset state is
        # preserved so apply-time "update_node requires set" still triggers.
        if item is None or "set" not in item or item.get("set") is None:
            rec.set = None  # type: ignore[assignment]
        out.append(rec)
    return out


def normalize_recommendation(
    rec: models.RunEvalRecommendation, index: int
) -> models.RunEvalRecommendation:
    rec = replace(rec)
    if rec.id.strip() == "":
        rec.id = f"rec-{index + 1}"
    rec.target = (rec.target or "").strip().lower()
    rec.action = (rec.action or "").strip()
    if rec.status == "":
        rec.status = RunEvalRecPending
    if rec.target == "":
        if normalize_run_eval_action("", rec.action).startswith("agent."):
            rec.target = "agent"
        elif rec.node_id != "" or rec.gate is not None:
            rec.target = "workflow"
    return rec


def extract_json_object(raw: str) -> str:
    raw = (raw or "").strip()
    if raw == "":
        return ""
    if raw.startswith("```"):
        raw = raw.removeprefix("```json")
        raw = raw.removeprefix("```JSON")
        raw = raw.removeprefix("```")
        index = raw.rfind("```")
        if index >= 0:
            raw = raw[:index]
        raw = raw.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return ""
    return raw[start : end + 1]


BuildPrompt = build_prompt
ParseModelResult = parse_model_result
normalizeRecommendation = normalize_recommendation
extractJSONObject = extract_json_object