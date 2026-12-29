"""Evidence collection, prompts and response parsing."""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

from hhcortex import locale
from hhcortex.domain.constants import EvoAssetRule
from hhcortex.domain.evolution import trim_evo_text
from hhcortex.domain.models import (
    EvoChangePoint,
    EvoChangeReview,
    EvoFinding,
    Run,
    TelemetryEvent,
)

from ._common import (
    SignalNodeFailed,
    extract_json_object,
    first_text,
    go_json_marshal,
    round1,
)
from .sop_metrics import SOPPreferencePriorityText, SOPPreferencePromptGuidance
from .trace_evidence import ToolTraceSummary, build_tool_trace_summary

MaxRefineRounds = 1
maxCandidateBytes = 60000

_placeholder_pattern = re.compile(r"\{\{[a-zA-Z_]+\}\}")


@dataclasses.dataclass
class Evidence:
    run_id: str = ""
    workflow_id: str = ""
    status: str = ""
    node_id: str = ""
    tokens: int = 0
    tool_calls: int = 0
    duration_sec: float = 0.0
    input: str = ""
    error: str = ""
    feedback: str = ""
    output: str = ""
    tool_trace: ToolTraceSummary | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"runId": self.run_id}
        if self.workflow_id != "":
            out["workflowId"] = self.workflow_id
        out["status"] = self.status
        if self.node_id != "":
            out["nodeId"] = self.node_id
        if self.tokens != 0:
            out["tokens"] = self.tokens
        if self.tool_calls != 0:
            out["toolCalls"] = self.tool_calls
        if self.duration_sec != 0:
            out["durationSec"] = self.duration_sec
        if self.input != "":
            out["input"] = self.input
        if self.error != "":
            out["error"] = self.error
        if self.feedback != "":
            out["feedback"] = self.feedback
        if self.output != "":
            out["output"] = self.output
        if self.tool_trace is not None:
            out["toolTrace"] = self.tool_trace.to_wire()
        return out


@dataclasses.dataclass
class ReplayCritique:
    source_run_id: str = ""
    replay_run_id: str = ""
    source_status: str = ""
    replay_status: str = ""
    outcome: str = ""
    error: str = ""
    source_tokens: int = 0
    replay_tokens: int = 0
    source_tools: int = 0
    replay_tools: int = 0
    source_dur_sec: float = 0.0
    replay_dur_sec: float = 0.0
    tool_trace: ToolTraceSummary | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"sourceRunId": self.source_run_id}
        if self.replay_run_id != "":
            out["replayRunId"] = self.replay_run_id
        if self.source_status != "":
            out["sourceStatus"] = self.source_status
        if self.replay_status != "":
            out["replayStatus"] = self.replay_status
        out["outcome"] = self.outcome
        if self.error != "":
            out["error"] = self.error
        if self.source_tokens != 0:
            out["sourceTokens"] = self.source_tokens
        if self.replay_tokens != 0:
            out["replayTokens"] = self.replay_tokens
        if self.source_tools != 0:
            out["sourceTools"] = self.source_tools
        if self.replay_tools != 0:
            out["replayTools"] = self.replay_tools
        if self.source_dur_sec != 0:
            out["sourceDurSec"] = self.source_dur_sec
        if self.replay_dur_sec != 0:
            out["replayDurSec"] = self.replay_dur_sec
        if self.tool_trace is not None:
            out["toolTrace"] = self.tool_trace.to_wire()
        return out


@dataclasses.dataclass
class Candidate:
    title: str = ""
    rationale: str = ""
    content: str = ""
    review: EvoChangeReview | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "title": self.title,
            "rationale": self.rationale,
            "content": self.content,
        }
        if self.review is not None:
            out["review"] = self.review.to_wire()
        return out


def _run_tokens_import():
    from .sop_metrics import RunDurationMs, RunTokens, RunToolCalls

    return RunTokens, RunToolCalls, RunDurationMs


def build_evidence(run: Run, finding: EvoFinding) -> Evidence:
    run_tokens, run_tool_calls, run_duration_ms = _run_tokens_import()
    ev = Evidence(
        run_id=run.id,
        workflow_id=run.workflow_id,
        status=run.status,
        tokens=run_tokens(run),
        tool_calls=run_tool_calls(run),
        duration_sec=round1(float(run_duration_ms(run)) / 1000.0),
        input=trim_evo_text(run.input, 1200),
    )
    for sig in finding.signals or []:
        if sig.run_id != run.id:
            continue
        ev.node_id = sig.node_id
        if sig.kind == SignalNodeFailed:
            ev.error = trim_evo_text(sig.detail, 800)
        elif ev.feedback == "":
            ev.feedback = trim_evo_text(sig.detail, 800)
        break
    nr = (run.nodes or {}).get(ev.node_id)
    if nr is not None:
        if ev.error == "":
            ev.error = trim_evo_text(nr.error, 800)
        if ev.feedback == "":
            ev.feedback = trim_evo_text(nr.feedback, 800)
        ev.output = trim_evo_text(nr.output, 1500)
    return ev


def build_evidence_with_tools(
    run: Run, finding: EvoFinding, tools: list[TelemetryEvent] | None
) -> Evidence:
    ev = build_evidence(run, finding)
    if (not tools) and run.telemetry:
        tools = run.telemetry
    ev.tool_trace = build_tool_trace_summary(tools or [], ev.node_id)
    return ev


_IMPROVER_EN_SYSTEM = (
    "You improve a HHCortex role prompt or rule using the supplied evidence while preserving behavior that already works.\n"
    "Consider a minimal fix to missing constraints, steps, or checks and a broader rewrite of the domain procedure. "
    "Prefer the smallest effective change. Preserve structure, headings, placeholders such as {{input}} and "
    "{{repository}}, and requirements unrelated to the problem.\n"
    "Use general rules that apply beyond the examples. Do not hard-code sample filenames, IDs, branches, or answers, "
    "reduce security, permission, approval, or gate requirements, fabricate outcomes, or direct external writes. "
    "When toolTrace is available, address duplicate, failed, slow, and heavy calls with specific strategies such as "
    "combining queries, narrowing the search first, and limiting output.\n"
)

_IMPROVER_ZH_HEAD = "你是慧核平台的资产改进器。你要改进一份"
_IMPROVER_ZH_BODY = (
    "，让它在下面这些失败或被用户反馈的样本上表现更好，同时不破坏原本做得好的场景。\n"
    "工作方法：\n"
    "1. 先在心里列出两种改法：A 最小不变量修补（只补缺失的约束/步骤/检查），B 领域视角重写（重新组织该领域的关键做法）。\n"
    "2. 输出时只给 A 为主、必要时吸收 B 中关键点的合成版本，尽量少改；保留原有结构、标题、占位符（如 {{input}}、{{repository}}）和所有未出问题的要求。\n"
    "3. 不要针对单个样本写死具体文件名、ID、分支名或答案；写成可泛化的做法。\n"
    "4. 不得加入：放宽安全/权限/审批要求、跳过门禁、伪造结果、调用外部写操作的指示。\n"
    "5. 若样本包含 toolTrace（工具调用热点轨迹），优先针对其中的重复调用（duplicates）、失败调用（failures）和高耗时/大输出调用（heavyCalls）给出具体、可泛化的执行策略约束（例如合并查询、先定位范围再读取、控制输出体积、失败后避免同类盲目重试）。\n"
    "只输出一个 JSON 对象，不要 Markdown 代码块：\n"
    '{"title":"24字以内说明改了什么","rationale":"修改理由和适用边界","content":"改进后的完整正文",'
    '"review":{"problem":"24字以内说明用户遇到的问题","reason":"70字以内解释问题原因和修改目的，不承诺已修复",'
    '"changes":[{"title":"20字以内的改动要点","reason":"60字以内说明为什么改","before":"从当前正文原样摘取的连续片段",'
    '"after":"从新正文原样摘取的连续片段","sourceRunIds":["关联的失败样本 runId"]}]}}\n'
    "content 必须是完整替换后的正文，而不是 diff。\n"
    "review 供用户审查：changes 最多 3 项；before/after 各不超过 160 字，必须逐字来自对应正文，不使用省略号拼接。"
    "纯新增可令 before 为空，纯删除可令 after 为空。sourceRunIds 只能引用本次给出的失败样本；"
    "不要编造验证成绩、线上效果或修改了权限等未经验证的结论。\n"
)

_ENGLISH_IMPROVER_RESULT = (
    "Return exactly one JSON object with no Markdown fences:\n"
    '{"title":"Short description","rationale":"Reason and scope","content":"Complete replacement body",'
    '"review":{"problem":"Short problem statement","reason":"Cause and purpose of the change",'
    '"changes":[{"title":"Change","reason":"Reason for the change","before":"Exact excerpt from the current baseline",'
    '"after":"Exact excerpt from the candidate","sourceRunIds":["An ID from the supplied failing samples"]}]}}\n'
    "Use English for the title, rationale, review, and new instructions. Preserve existing asset text, exact excerpts, "
    "identifiers, and placeholders wherever required. Supply the full replacement body, not a diff. Report at most "
    "three review changes. Each before or after excerpt may be empty for a pure addition or deletion and otherwise "
    "must be a continuous verbatim excerpt of up to 160 characters. Cite only supplied sample IDs and do not claim an "
    "unverified outcome.\n"
)


def _evidence_json(evidence: list[Evidence] | None) -> str:
    if evidence is None:
        return "null"
    return go_json_marshal([ev.to_wire() for ev in evidence])


def _critiques_json(critiques: list[ReplayCritique] | None) -> str:
    if critiques is None:
        return "null"
    return go_json_marshal([c.to_wire() for c in critiques])


def build_improver_prompt(
    lang: str,
    kind: str,
    name: str,
    content: str,
    finding: EvoFinding,
    evidence: list[Evidence] | None,
    experience: list[str] | None,
) -> tuple[str, str]:
    label = locale.text(lang, "角色 Prompt", "Role prompt")
    if kind == EvoAssetRule:
        label = locale.text(lang, "规则正文", "Rule body")
    b: list[str] = []
    if lang == locale.ENGLISH:
        b.append(_IMPROVER_EN_SYSTEM)
        b.append(_ENGLISH_IMPROVER_RESULT)
    else:
        b.append(_IMPROVER_ZH_HEAD + label + _IMPROVER_ZH_BODY)

    p: list[str] = []
    p.append(
        locale.text(
            lang,
            "资产类型：%s\n资产名称：%s\n\n## 当前正文\n\n%s\n\n",
            "Asset type: %s\nAsset name: %s\n\n## Current content\n\n%s\n\n",
        )
        % (label, first_text(name, finding.asset_id), content)
    )
    p.append(locale.text(lang, "## 诊断结论\n\n", "## Finding\n\n") + finding.title + "\n")
    if (finding.summary or "").strip() != "":
        p.append(finding.summary + "\n")
    if experience:
        p.append(
            locale.text(
                lang,
                "\n## 平台经验（历史发布成功的做法与需避免的失败教训，供参考）\n\n",
                "\n## Lessons from previous releases and failed proposals\n\n",
            )
        )
        for line in experience:
            p.append("- " + trim_evo_text(line, 300) + "\n")
    p.append(locale.text(lang, "\n## 失败样本\n\n", "\n## Failed samples\n\n") + _evidence_json(evidence) + "\n")
    return "".join(b), "".join(p)


_REFINE_EN_SYSTEM = (
    "Revise a HHCortex role prompt or rule after a candidate failed replay validation. Identify the cause from the "
    "verdict, metrics, and tool traces. Make a targeted change starting from the current production baseline. Do not "
    "repeat the failed change or return the previous candidate or baseline verbatim.\n"
    "For regressions and errors, look for over-aggressive rules or missing steps. If the outcome held steady but the "
    "highest efficiency goal was missed, use the trace to reduce redundant calls, output, or steps.\n"
    "Preserve the baseline's structure, headings, placeholders such as {{input}} and {{repository}}, and requirements "
    "unrelated to the problem. Do not hard-code sample filenames or IDs or weaken security, approval, or gate "
    "requirements.\n"
)

_REFINE_ZH_BODY_A = (
    "你是慧核平台的资产改进器，当前正在执行「失败回放反思修正」阶段。\n"
    "上一轮你生成的候选"
)
_REFINE_ZH_BODY_B = (
    "在真实历史回放中没有通过验证。你需要根据回放判定、诊断样本的指标变化和工具轨迹，"
    "找出上一轮改法失效或退化的根本原因，并基于「线上基线正文」生成一版更精准的新候选正文。\n"
    "反思修正要求：\n"
    "1. 禁止重复上一轮已失效的改法，也不要直接原样返回上一轮草稿或基线正文。\n"
    "2. 若回放显示回归（regressed）或报错，优先定位新加规则是否过于激进/缺失必要步骤，并修复该副作用。\n"
    "3. 若回放显示未退化但 P1 效率目标未达标，结合回放后的 toolTrace 找出仍然存在的重复调用、冗余输出或无效步骤，给出更直接可执行的约束。\n"
    "4. 保留基线正文原有结构、标题、占位符（如 {{input}}、{{repository}}）和所有未出问题的要求；"
    "不要针对单条样本写死文件名/ID；不得放宽安全/审批/门禁要求。\n"
    "只输出一个 JSON 对象，不要 Markdown 代码块：\n"
    '{"title":"24字以内说明本轮修正了什么","rationale":"结合上轮失败原因说明本轮修正思路与边界",'
    '"content":"改进后的完整正文","review":{"problem":"24字以内说明要解决的问题",'
    '"reason":"70字以内说明针对上轮未通过原因做了哪些调整，不承诺已修复",'
    '"changes":[{"title":"20字以内的改动要点","reason":"60字以内说明为什么改",'
    '"before":"从当前线上基线正文原样摘取的连续片段","after":"从新正文原样摘取的连续片段",'
    '"sourceRunIds":["关联的诊断样本 sourceRunId"]}]}}\n'
    "content 必须是完整替换后的正文，而不是 diff；review.changes 中的 before 必须逐字来自「当前线上基线正文」，"
    "after 必须逐字来自新正文。\n"
)


def build_refine_prompt(
    lang: str,
    kind: str,
    name: str,
    base_content: str,
    prev_candidate: str,
    finding: EvoFinding,
    preferences: list[str] | None,
    prev_verdict: str,
    critiques: list[ReplayCritique] | None,
    hidden_note: str,
    experience: list[str] | None,
) -> tuple[str, str]:
    label = locale.text(lang, "角色 Prompt", "Role prompt")
    if kind == EvoAssetRule:
        label = locale.text(lang, "规则正文", "Rule body")
    b: list[str] = []
    if lang == locale.ENGLISH:
        b.append(_REFINE_EN_SYSTEM)
        b.append(_ENGLISH_IMPROVER_RESULT)
    else:
        b.append(_REFINE_ZH_BODY_A + label + _REFINE_ZH_BODY_B)

    p: list[str] = []
    p.append(
        locale.text(
            lang,
            "资产类型：%s\n资产名称：%s\n\n## 当前线上基线正文\n\n%s\n\n",
            "Asset type: %s\nAsset name: %s\n\n## Current production baseline\n\n%s\n\n",
        )
        % (label, first_text(name, finding.asset_id), base_content)
    )
    p.append(locale.text(lang, "## 原始诊断目标\n\n", "## Original diagnosis\n\n") + finding.title + "\n")
    if (finding.summary or "").strip() != "":
        p.append(finding.summary + "\n")
    if preferences:
        p.append(locale.text(lang, "优化优先级：", "Optimization priorities: ") + SOPPreferencePriorityText(lang, preferences) + "\n")
        p.append(SOPPreferencePromptGuidance(lang, preferences) + "\n")
    p.append(locale.text(lang, "\n## 上一轮未通过的候选正文\n\n", "\n## Candidate that failed\n\n") + prev_candidate + "\n\n")
    p.append(locale.text(lang, "## 上一轮回放判定（未通过）\n\n", "## Previous replay verdict\n\n") + prev_verdict + "\n")
    if (hidden_note or "").strip() != "":
        p.append(
            locale.text(
                lang,
                "\n## 隐藏留出/回归集汇总（不展示单条详情，防止过拟合）\n\n",
                "\n## Holdout and regression aggregate results\n\n",
            )
            + hidden_note
            + "\n"
        )
    if experience:
        p.append(
            locale.text(
                lang,
                "\n## 平台经验（历史发布成功的做法与需避免的失败教训）\n\n",
                "\n## Lessons from previous releases and failed proposals\n\n",
            )
        )
        for line in experience:
            p.append("- " + trim_evo_text(line, 300) + "\n")
    p.append(
        locale.text(
            lang,
            "\n## 诊断样本回放结果与工具轨迹\n\n",
            "\n## Diagnosis replays and tool traces\n\n",
        )
        + _critiques_json(critiques)
        + "\n"
    )
    return "".join(b), "".join(p)


def _get_ci(data: dict[str, Any], key: str) -> tuple[bool, Any]:
    if key in data:
        return True, data[key]
    folded = key.lower()
    for name, value in data.items():
        if isinstance(name, str) and name.lower() == folded:
            return True, value
    return False, None


def _string_field(data: dict[str, Any], key: str) -> str:
    found, value = _get_ci(data, key)
    if not found or value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(
            f"json: cannot unmarshal {type(value).__name__} into Go struct field .{key} of type string"
        )
    return value


def _decode_change_point(raw: Any) -> EvoChangePoint:
    if raw is None:
        return EvoChangePoint()
    if not isinstance(raw, dict):
        raise ValueError("invalid change point")
    title = _string_field(raw, "title")
    reason = _string_field(raw, "reason")
    before = _string_field(raw, "before")
    after = _string_field(raw, "after")
    source_ids: list[str] = []
    found, value = _get_ci(raw, "sourceRunIds")
    if found and value is not None:
        if not isinstance(value, list):
            raise ValueError("invalid sourceRunIds")
        for item in value:
            if item is None:
                source_ids.append("")
            elif isinstance(item, str):
                source_ids.append(item)
            else:
                raise ValueError("invalid sourceRunIds item")
    return EvoChangePoint(
        title=title,
        reason=reason,
        before=before,
        after=after,
        source_run_ids=source_ids,
    )


def _decode_review(raw: Any) -> EvoChangeReview | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    try:
        problem = _string_field(raw, "problem")
        reason = _string_field(raw, "reason")
        changes: list[EvoChangePoint] = []
        found, value = _get_ci(raw, "changes")
        if found and value is not None:
            if not isinstance(value, list):
                return None
            for item in value:
                changes.append(_decode_change_point(item))
        return EvoChangeReview(problem=problem, reason=reason, changes=changes)
    except ValueError:
        return None


def _decode_candidate_payload(body: str) -> dict[str, Any]:
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(parsed, dict):
        raise ValueError("json: cannot unmarshal value into Go value of type struct")
    return parsed


def parse_candidate(raw: str) -> Candidate:
    body = extract_json_object(raw)
    if body == "":
        raise ValueError("改进器没有返回 JSON")
    try:
        payload = _decode_candidate_payload(body)
        title = _string_field(payload, "title")
        rationale = _string_field(payload, "rationale")
        content = _string_field(payload, "content")
    except ValueError as first_err:
        try:
            payload = _decode_candidate_payload(repair_json_strings(body))
            title = _string_field(payload, "title")
            rationale = _string_field(payload, "rationale")
            content = _string_field(payload, "content")
        except ValueError as exc:
            raise ValueError(f"改进器返回的 JSON 无法解析：{first_err}") from exc
    review: EvoChangeReview | None = None
    found, raw_review = _get_ci(payload, "review")
    if found and raw_review is not None:
        review = _decode_review(raw_review)
    c = Candidate(title=title, rationale=rationale, content=content, review=review)
    c.title = c.title.strip()
    c.rationale = c.rationale.strip()
    c.content = c.content.strip()
    if c.content == "":
        raise ValueError("改进器没有给出新正文")
    if c.title == "":
        c.title = "改进正文"
    return c


def candidate_review(c: Candidate, base: str, evidence: list[Evidence] | None) -> EvoChangeReview | None:
    if c.review is None:
        return None
    allowed: dict[str, bool] = {}
    for ev in evidence or []:
        allowed[ev.run_id] = ev.run_id != ""
    review = EvoChangeReview(
        problem=trim_evo_text(c.review.problem, 40),
        reason=trim_evo_text(c.review.reason, 100),
    )
    for change in c.review.changes or []:
        before = (change.before or "").strip()
        after = (change.after or "").strip()
        if (
            before == after
            or len(before) > 160
            or len(after) > 160
            or (before != "" and before not in base)
            or (after != "" and after not in c.content)
        ):
            continue
        point = EvoChangePoint(
            title=trim_evo_text(change.title, 30),
            reason=trim_evo_text(change.reason, 80),
            before=before,
            after=after,
        )
        if point.title == "":
            continue
        seen: dict[str, bool] = {}
        for run_id in change.source_run_ids or []:
            if allowed.get(run_id) and not seen.get(run_id):
                point.source_run_ids.append(run_id)
                seen[run_id] = True
        review.changes.append(point)
        if len(review.changes) == 3:
            break
    if review.problem == "" and review.reason == "" and not review.changes:
        return None
    return review


def closes_json_string(rest: str) -> bool:
    rest = rest.lstrip(" \t\r\n")
    if rest == "":
        return True
    first = rest[0]
    if first == ":":
        return True
    if first == ",":
        nxt = rest[1:].lstrip(" \t\r\n")
        return nxt != "" and nxt[0] in '"{['
    if first in "}]":
        nxt = rest[1:].lstrip(" \t\r\n")
        return nxt == "" or nxt[0] in ",}]"
    return False


def repair_json_strings(body: str) -> str:
    out: list[str] = []
    in_string = False
    escaped = False
    for i, ch in enumerate(body):
        if not in_string:
            if ch == '"':
                in_string = True
            out.append(ch)
            continue
        if escaped:
            escaped = False
            out.append(ch)
        elif ch == "\\":
            escaped = True
            out.append(ch)
        elif ch == '"' and closes_json_string(body[i + 1 :]):
            in_string = False
            out.append(ch)
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def static_check(base: str, candidate: str) -> None:
    base = (base or "").strip()
    candidate = (candidate or "").strip()
    if candidate == "":
        raise ValueError("新正文为空")
    if candidate == base:
        raise ValueError("新正文与当前版本相同")
    if len(candidate.encode("utf-8")) > maxCandidateBytes:
        raise ValueError(f"新正文超过 {maxCandidateBytes} 字节")
    if len(base) >= 200 and len(candidate) * 3 < len(base):
        raise ValueError("新正文比当前版本短了三分之二以上，疑似丢失内容")
    for ph in _placeholder_pattern.findall(base):
        if ph not in candidate:
            raise ValueError(f"新正文丢失了占位符 {ph}")


BuildEvidence = build_evidence
BuildEvidenceWithTools = build_evidence_with_tools
BuildImproverPrompt = build_improver_prompt
BuildRefinePrompt = build_refine_prompt
ParseCandidate = parse_candidate
CandidateReview = candidate_review
repairJSONStrings = repair_json_strings
closesJSONString = closes_json_string
StaticCheck = static_check