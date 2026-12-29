"""Signal attribution and findings."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable
from functools import cmp_to_key

from hhcortex import locale
from hhcortex.domain._util import go_quote
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoAssetRule,
    EvoFindingOpen,
    EvoLevelOff,
    RunEvalSucceeded,
)
from hhcortex.domain.evolution import (
    content_hash,
    evo_agent_content,
    evo_asset_ref_key,
    evo_rule_content,
    is_evolution_replay,
    trim_evo_text,
)
from hhcortex.domain.models import (
    AgentDefinition,
    EvoAssetRef,
    EvoFinding,
    EvoSignal,
    NodeRun,
    RuleDefinition,
    Run,
    RunAssetPin,
    RunEvalRecord,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.preview import is_preview_build_agent

from ._common import (
    SignalEvalLow,
    SignalNodeFailed,
    SignalRework,
    SignalSOPDetection,
    SignalUserFeedback,
    as_utc,
    first_text,
    utc_now,
)
from .triage import (
    TriageBaseline,
    build_clusters,
    build_trend,
    decay_weight,
    eval_triage,
    problem_weight,
    triageStats,
    verdict_rank,
    verdict_severity,
)


@dataclasses.dataclass
class DiagnoseInput:
    language: str = locale.CHINESE
    project_id: str = ""
    now: dt.datetime | None = None
    runs: list[Run] = dataclasses.field(default_factory=list)
    evals: dict[str, RunEvalRecord] = dataclasses.field(default_factory=dict)
    sop_detections: dict[str, RunEvalRecord] = dataclasses.field(default_factory=dict)
    feedback: list[EvoSignal] = dataclasses.field(default_factory=list)
    agent: Callable[[WorkflowDefinition, str], tuple[AgentDefinition, bool]] | None = None
    rule: Callable[[str], tuple[RuleDefinition, bool]] | None = None
    level: Callable[[str, str], int] | None = None
    window_days: int = 0
    pins: Callable[[str], list[RunAssetPin]] | None = None


class assetBucket:
    def __init__(self, ref: EvoAssetRef, name: str, content: str) -> None:
        self.ref = ref
        self.name = name
        self.hash = content_hash(content)
        self.signals: list[EvoSignal] = []
        self.runs: dict[str, int] = {}
        self.workflows: dict[str, bool] = {}
        self.failures = 0
        self.reworks = 0
        self.feedbacks = 0
        self.detections = 0
        self.exposed: dict[str, dt.datetime] = {}
        self.problems: dict[str, float] = {}
        self.kinds: dict[str, dict[str, bool]] = {}
        self.stale: dict[str, bool] = {}

    def stats(self, now: dt.datetime, days: int) -> triageStats:
        s = triageStats(runs=len(self.exposed), stale=len(self.stale), window_days=days, kinds={})
        for run_id, at in self.exposed.items():
            w = decay_weight(now, at)
            s.n += w
            s.k += w * self.problems.get(run_id, 0.0)
            s.problem += self.problems.get(run_id, 0.0)
        for kind, runs in self.kinds.items():
            s.kinds[kind] = len(runs)
        return s

    def finding(self, inp: DiagnoseInput, baseline: float) -> EvoFinding:
        run_ids = list(self.runs.keys())
        latest: dict[str, dt.datetime] = {}
        first: dt.datetime | None = None
        last: dt.datetime | None = None
        for sig in self.signals:
            created = as_utc(sig.created_at)
            prev_latest = latest.get(sig.run_id)
            if created is not None and (prev_latest is None or created > prev_latest):
                latest[sig.run_id] = created
            if created is None:
                continue
            if first is None or created < first:
                first = created
            if last is None or created > last:
                last = created

        def cmp_runs(ri: str, rj: str) -> int:
            wi, wj = self.runs.get(ri, 0), self.runs.get(rj, 0)
            if wi != wj:
                return -1 if wi > wj else 1
            li, lj = latest.get(ri), latest.get(rj)
            i_after = li is not None and (lj is None or li > lj)
            j_after = lj is not None and (li is None or lj > li)
            if i_after and not j_after:
                return -1
            if j_after and not i_after:
                return 1
            return 0

        run_ids.sort(key=cmp_to_key(cmp_runs))
        lang = inp.language
        triage = eval_triage(lang, self.stats(inp.now, inp.window_days), baseline)
        kind_label = locale.text(lang, "角色", "Role")
        if self.ref.kind == EvoAssetRule:
            kind_label = locale.text(lang, "规则", "Rule")
        parts: list[str] = []
        if self.failures > 0:
            parts.append(locale.text(lang, "%d 次节点失败", "%d node failures") % self.failures)
        if self.reworks > 0:
            parts.append(locale.text(lang, "%d 次被打回", "%d rework requests") % self.reworks)
        if self.detections > 0:
            parts.append(
                locale.text(lang, "%d 条 LOOP 自动检测问题", "%d LOOP trace findings") % self.detections
            )
        other = len(self.signals) - self.failures - self.reworks - self.detections
        if other > 0:
            parts.append(
                locale.text(lang, "%d 条评测/反馈问题", "%d evaluation or feedback findings") % other
            )
        name_value = first_text(self.name, self.ref.id)
        name_arg = go_quote(name_value) if lang == locale.ENGLISH else name_value
        title = locale.text(lang, "%s「%s」在 %d 次运行中出现 %s", "%s %s across %d runs: %s") % (
            kind_label,
            name_arg,
            len(run_ids),
            locale.text(lang, "、", ", ").join(parts),
        )
        workflows = sorted(self.workflows.keys())
        clusters = build_clusters(self.signals, inp.now, inp.window_days)
        signals = list(self.signals)
        signals.sort(key=lambda s: -signal_weight(s.kind))
        if len(signals) > 30:
            signals = signals[:30]
        run_at = dict(self.exposed)
        return EvoFinding(
            project_id=inp.project_id,
            asset_kind=self.ref.kind,
            asset_id=self.ref.id,
            asset_name=self.name,
            workflow_ids=workflows,
            title=title,
            summary=summarize_details(signals, 3),
            severity=verdict_severity(triage.verdict),
            signals=signals,
            sample_run_ids=run_ids,
            status=EvoFindingOpen,
            triage=triage,
            clusters=clusters,
            trend=build_trend(inp.now, inp.window_days, self.problems, run_at),
            first_seen_at=first,
            last_seen_at=last,
        )


def signal_weight(kind: str) -> int:
    if kind == SignalNodeFailed:
        return 3
    if kind in (SignalEvalLow, SignalUserFeedback, SignalSOPDetection):
        return 2
    return 1


def summarize_details(signals: list[EvoSignal], n: int) -> str:
    seen: dict[str, bool] = {}
    lines: list[str] = []
    for sig in signals:
        detail = (sig.detail or "").strip()
        if detail == "" or seen.get(detail):
            continue
        seen[detail] = True
        lines.append("· " + trim_evo_text(detail, 160))
        if len(lines) >= n:
            break
    return "\n".join(lines)


def agent_node(node: WorkflowNode) -> bool:
    if node.type in ("script", "command", "approval", "sop"):
        return False
    return (node.agent_id or "").strip() != "" and not is_preview_build_agent(node.agent_id)


def _resolve_agent(inp: DiagnoseInput, wf: WorkflowDefinition, agent_id: str) -> tuple[AgentDefinition, bool]:
    if inp.agent is None:
        return AgentDefinition(), False
    return inp.agent(wf, agent_id)


def _resolve_rule(inp: DiagnoseInput, rule_id: str) -> tuple[RuleDefinition, bool]:
    if inp.rule is None:
        return RuleDefinition(), False
    return inp.rule(rule_id)


def node_by_id(wf: WorkflowDefinition, node_id: str) -> tuple[WorkflowNode, bool]:
    if node_id == "":
        return WorkflowNode(), False
    for node in wf.nodes or []:
        if node.id == node_id:
            return node, True
    return WorkflowNode(), False


def feedback_node(run: Run, node_id: str) -> tuple[WorkflowNode, bool]:
    node, found = node_by_id(run.workflow_snapshot, node_id)
    if found and agent_node(node):
        nr = (run.nodes or {}).get(node.id)
        if nr is not None and nr.status != "pending":
            return node, True
    return last_agent_node(run)


def last_agent_node(run: Run) -> tuple[WorkflowNode, bool]:
    best = WorkflowNode()
    best_at = dt.datetime.min
    found = False
    for node in run.workflow_snapshot.nodes or []:
        if not agent_node(node):
            continue
        nr: NodeRun | None = (run.nodes or {}).get(node.id)
        if nr is None or nr.status == "pending":
            continue
        finished = as_utc(nr.finished_at) or dt.datetime.min
        if not found or finished > best_at:
            best, best_at, found = node, finished, True
    return best, found


def diagnose(inp: DiagnoseInput) -> list[EvoFinding]:
    now = as_utc(inp.now) or utc_now()
    inp = dataclasses.replace(inp, now=now)
    lang = inp.language
    buckets: dict[str, assetBucket] = {}
    order: list[str] = []
    pin_cache: dict[str, dict[str, str]] = {}

    def pinned_hash(run_id: str, key: str) -> tuple[str, bool]:
        if inp.pins is None:
            return "", False
        m = pin_cache.get(run_id)
        if m is None:
            m = {}
            for pin in inp.pins(run_id) or []:
                m[pin.asset_kind + ":" + pin.asset_id] = pin.hash
            pin_cache[run_id] = m
        h = m.get(key)
        if h is None:
            return "", False
        return h, True

    def expose(ref: EvoAssetRef, name: str, content: str, run: Run) -> assetBucket | None:
        if ref.id == "":
            return None
        if inp.level is not None and inp.level(ref.kind, ref.id) <= EvoLevelOff:
            return None
        key = evo_asset_ref_key(ref)
        b = buckets.get(key)
        if b is None:
            b = assetBucket(ref, name, content)
            buckets[key] = b
            order.append(key)
        h, ok = pinned_hash(run.id, key)
        if ok and h != b.hash:
            b.stale[run.id] = True
            return None
        if run.id not in b.exposed:
            b.exposed[run.id] = as_utc(run.updated_at) or now
        return b

    def add(b: assetBucket | None, workflow_id: str, sig: EvoSignal) -> None:
        if b is None:
            return
        sig = dataclasses.replace(sig, project_id=inp.project_id)
        b.signals.append(sig)
        w = signal_weight(sig.kind)
        if w > b.runs.get(sig.run_id, 0):
            b.runs[sig.run_id] = w
        pw = problem_weight(sig.kind)
        if pw > b.problems.get(sig.run_id, 0.0):
            b.problems[sig.run_id] = pw
        if sig.kind not in b.kinds:
            b.kinds[sig.kind] = {}
        b.kinds[sig.kind][sig.run_id] = True
        if workflow_id != "":
            b.workflows[workflow_id] = True
        if sig.kind == SignalNodeFailed:
            b.failures += 1
        elif sig.kind == SignalRework:
            b.reworks += 1
        elif sig.kind == SignalUserFeedback:
            b.feedbacks += 1
        elif sig.kind == SignalSOPDetection:
            b.detections += 1

    def expose_agent(agent: AgentDefinition, run: Run) -> assetBucket | None:
        ref = EvoAssetRef(kind=EvoAssetAgent, id=agent.id)
        return expose(ref, agent.name, evo_agent_content(agent), run)

    def expose_rule(rule: RuleDefinition, run: Run) -> assetBucket | None:
        ref = EvoAssetRef(kind=EvoAssetRule, id=rule.id)
        return expose(ref, rule.name, evo_rule_content(rule), run)

    run_by_id: dict[str, Run] = {}
    for run in inp.runs or []:
        if is_evolution_replay(run.execution_context):
            continue
        run_by_id[run.id] = run
        wf = run.workflow_snapshot
        at = as_utc(run.updated_at)
        for node in wf.nodes or []:
            if not agent_node(node):
                continue
            nr: NodeRun | None = (run.nodes or {}).get(node.id)
            if nr is None or nr.status == "pending":
                continue
            agent, ok = _resolve_agent(inp, wf, node.agent_id)
            if not ok:
                continue
            if inp.rule is not None:
                for rule_id in agent.rules or []:
                    rule, found = inp.rule(rule_id)
                    if found:
                        expose_rule(rule, run)
            b = expose_agent(agent, run)
            if nr.status == "failed":
                add(
                    b,
                    run.workflow_id,
                    EvoSignal(
                        run_id=run.id,
                        node_id=node.id,
                        kind=SignalNodeFailed,
                        detail=trim_evo_text(first_text(nr.error, nr.activity), 400),
                        created_at=at,
                    ),
                )
            if nr.rework_count > 0:
                fallback = locale.text(lang, "被打回 %d 次", "Sent back for rework %d times") % nr.rework_count
                add(
                    b,
                    run.workflow_id,
                    EvoSignal(
                        run_id=run.id,
                        node_id=node.id,
                        kind=SignalRework,
                        detail=trim_evo_text(first_text(nr.feedback, fallback), 400),
                        created_at=at,
                    ),
                )
        detection = (inp.sop_detections or {}).get(run.id)
        if detection is not None:
            for finding in detection.result.findings if detection.result is not None else []:
                node, found = node_by_id(wf, finding.node_id)
                if not found or not agent_node(node):
                    continue
                agent, ok = _resolve_agent(inp, wf, node.agent_id)
                if ok:
                    add(
                        expose_agent(agent, run),
                        run.workflow_id,
                        EvoSignal(
                            run_id=run.id,
                            node_id=node.id,
                            kind=SignalSOPDetection,
                            detail=trim_evo_text(finding.message, 400),
                            created_at=detection.finished_at,
                        ),
                    )
        ev = (inp.evals or {}).get(run.id)
        if ev is not None and ev.status == RunEvalSucceeded and not ev.passed:
            findings = ev.result.findings if ev.result is not None else []
            for finding in findings:
                if (finding.severity or "").strip() == "info":
                    continue
                detail = trim_evo_text(finding.message, 400)
                if finding.rule_id != "" and inp.rule is not None:
                    rule, found = inp.rule(finding.rule_id)
                    if found:
                        add(
                            expose_rule(rule, run),
                            run.workflow_id,
                            EvoSignal(
                                run_id=run.id,
                                node_id=finding.node_id,
                                kind=SignalEvalLow,
                                detail=detail,
                                created_at=ev.finished_at,
                            ),
                        )
                        continue
                node, found = node_by_id(wf, finding.node_id)
                if found and agent_node(node):
                    agent, ok = _resolve_agent(inp, wf, node.agent_id)
                    if ok:
                        add(
                            expose_agent(agent, run),
                            run.workflow_id,
                            EvoSignal(
                                run_id=run.id,
                                node_id=node.id,
                                kind=SignalEvalLow,
                                detail=detail,
                                created_at=ev.finished_at,
                            ),
                        )
    for fb in inp.feedback or []:
        run = run_by_id.get(fb.run_id)
        if run is None:
            continue
        wf = run.workflow_snapshot
        node, found = feedback_node(run, fb.node_id)
        if not found:
            continue
        agent, ok = _resolve_agent(inp, wf, node.agent_id)
        if ok:
            sig = dataclasses.replace(
                fb,
                kind=SignalUserFeedback,
                node_id=node.id,
                detail=trim_evo_text(fb.detail, 400),
            )
            add(expose_agent(agent, run), run.workflow_id, sig)
    total_n = 0.0
    total_k = 0.0
    for key in order:
        s = buckets[key].stats(now, inp.window_days)
        total_n += s.n
        total_k += s.k
    baseline = TriageBaseline(total_n, total_k)
    out: list[EvoFinding] = []
    for key in order:
        b = buckets[key]
        if b.failures == 0 and b.feedbacks == 0 and b.detections == 0 and len(b.signals) < 2:
            continue
        out.append(b.finding(inp, baseline))
    out.sort(
        key=lambda f: (
            -verdict_rank(f.triage.verdict),
            -f.triage.score,
            -f.triage.prob_worse,
            -len(f.signals),
        )
    )
    return out


Diagnose = diagnose
FeedbackNode = feedback_node
agentNode = agent_node
signalWeight = signal_weight
summarizeDetails = summarize_details


__all__ = [
    "Diagnose",
    "DiagnoseInput",
    "FeedbackNode",
    "SignalEvalLow",
    "SignalNodeFailed",
    "SignalRework",
    "SignalSOPDetection",
    "SignalUserFeedback",
    "agentNode",
    "assetBucket",
    "diagnose",
    "feedback_node",
    "signalWeight",
    "summarizeDetails",
]