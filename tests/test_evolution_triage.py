from __future__ import annotations

import datetime as dt

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoLevelPropose,
    EvoVerdictFix,
    EvoVerdictNoise,
    EvoVerdictWatch,
)
from hhcortex.domain.models import (
    AgentDefinition,
    EvoSignal,
    NodeRun,
    RuleDefinition,
    Run,
    RunAssetPin,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.evolution import DiagnoseInput, SignalNodeFailed, diagnose
from hhcortex.evolution import triage as tr
from hhcortex.evolution.triage import (
    TriageFixProb,
    TriageHalfLife,
    TriageMinWeeklyExcess,
    build_clusters,
    decay_weight,
    eval_triage,
    verdict_severity,
)


def _workflow() -> WorkflowDefinition:
    return WorkflowDefinition(
        id="wf",
        nodes=[
            WorkflowNode(id="plan", agent_id="planner"),
            WorkflowNode(id="code", agent_id="coder"),
            WorkflowNode(id="gate", type="approval"),
            WorkflowNode(id="build", agent_id="preview-build"),
        ],
    )


def _run(id: str, status: str, nodes: dict[str, NodeRun]) -> Run:
    return Run(
        id=id,
        workflow_id="wf",
        status=status,
        workflow_snapshot=_workflow(),
        nodes=nodes,
        updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )


def _input(runs: list[Run]) -> DiagnoseInput:
    agents = {
        "planner": AgentDefinition(id="planner", name="规划师", rules=["r1"]),
        "coder": AgentDefinition(id="coder", name="开发"),
    }

    def agent(_wf: WorkflowDefinition, id: str) -> tuple[AgentDefinition, bool]:
        return agents.get(id, AgentDefinition()), id in agents

    def rule(id: str) -> tuple[RuleDefinition, bool]:
        if id == "r1":
            return RuleDefinition(id="r1", name="提交规范"), True
        return RuleDefinition(), False

    return DiagnoseInput(
        project_id="p1",
        runs=runs,
        agent=agent,
        rule=rule,
        level=lambda _kind, _id: EvoLevelPropose,
    )


def test_beta_cdf_and_quantile() -> None:
    for x, a, b, want in [(0.3, 1, 1, 0.3), (0.5, 2, 3, 0.6875)]:
        got = tr.beta_cdf(x, a, b)
        assert abs(got - want) <= 1e-9, (x, a, b, got, want)
    for p in [0.05, 0.5, 0.95]:
        q = tr.beta_quantile(p, 9.8, 42.2)
        got = tr.beta_cdf(q, 9.8, 42.2)
        assert abs(got - p) <= 1e-6, (p, got)
    assert tr.beta_cdf(0, 2, 2) == 0 and tr.beta_cdf(1, 2, 2) == 1


def test_eval_triage_separates_costly_from_noisy() -> None:
    p0 = 0.08

    def stat(runs: int, problems: float) -> tr.triageStats:
        return tr.triageStats(n=float(runs), k=problems, runs=runs, problem=problems, window_days=14)

    bad = eval_triage(locale.CHINESE, stat(42, 9), p0)
    assert bad.verdict == EvoVerdictFix
    assert bad.prob_worse >= 0.95 and bad.weekly_excess >= 2
    assert bad.rate_low <= bad.rate <= bad.rate_high

    near_baseline = eval_triage(locale.CHINESE, stat(100, 10), p0)
    assert near_baseline.verdict != EvoVerdictFix

    rare = eval_triage(locale.CHINESE, stat(3, 3), p0)
    assert rare.verdict == EvoVerdictWatch
    assert rare.prob_worse >= TriageFixProb
    assert rare.weekly_excess < TriageMinWeeklyExcess

    fine = eval_triage(locale.CHINESE, stat(50, 3), p0)
    assert fine.verdict == EvoVerdictNoise

    unsure = eval_triage(locale.CHINESE, stat(8, 2), p0)
    assert unsure.verdict == EvoVerdictWatch and unsure.runs_to_decide > 0
    assert bad.score > rare.score


def test_diagnose_triage_uses_exposure_versions_and_decay() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    runs: list[Run] = []
    for i in range(10):
        id = "ok-" + chr(ord("a") + i)
        runs.append(
            _run(
                id,
                "succeeded",
                {"plan": NodeRun(status="succeeded"), "code": NodeRun(status="succeeded")},
            )
        )

    def failed(id: str, at: dt.datetime) -> Run:
        r = _run(
            id,
            "failed",
            {
                "plan": NodeRun(status="succeeded"),
                "code": NodeRun(status="failed", error="编译失败 第 12 行"),
            },
        )
        r.updated_at = at
        return r

    runs.extend(
        [
            failed("f-1", now),
            failed("f-2", now),
            failed("f-old", now - dt.timedelta(days=13)),
            failed("f-stale", now),
        ]
    )
    inp = _input(runs)
    inp.now, inp.window_days = now, 14

    def pins(run_id: str) -> list[RunAssetPin]:
        if run_id == "f-stale":
            return [
                RunAssetPin(
                    run_id=run_id,
                    asset_kind=EvoAssetAgent,
                    asset_id="coder",
                    hash="older-body",
                )
            ]
        return []

    inp.pins = pins
    found = diagnose(inp)
    assert len(found) == 1 and found[0].asset_id == "coder"
    f = found[0]
    tr_data = f.triage
    assert tr_data is not None
    assert tr_data.runs == 13 and tr_data.stale_runs == 1 and tr_data.problem_runs == 3
    assert tr_data.kinds[SignalNodeFailed] == 3
    assert "f-stale" not in f.sample_run_ids
    assert tr_data.baseline_rate > 0
    assert tr_data.rate > tr_data.baseline_rate and tr_data.prob_worse > 0.5
    assert len(f.trend) == 14 and f.trend[13] == 2 and f.trend[0] == 1
    assert len(f.clusters) == 1
    assert f.clusters[0].runs == 3 and f.clusters[0].label == "编译失败 第 # 行"
    assert f.first_seen_at is not None and f.last_seen_at is not None
    assert f.last_seen_at > f.first_seen_at
    assert f.severity == verdict_severity(tr_data.verdict)


def test_clusters_keep_all_classes_and_runs() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    signals: list[EvoSignal] = []
    for i in range(40):
        signals.append(
            EvoSignal(
                run_id=chr(ord("A") + i),
                kind=SignalNodeFailed,
                node_id="code",
                detail="compile failed line 12",
                created_at=now,
            )
        )
    signals.append(signals[0])
    for i in range(8):
        signals.append(
            EvoSignal(
                run_id="other",
                kind=SignalNodeFailed,
                node_id=chr(ord("a") + i),
                detail="different",
                created_at=now - dt.timedelta(hours=24),
            )
        )
    clusters = build_clusters(signals, now, 14)
    assert len(clusters) == 9
    c = clusters[0]
    assert c.count == 41 and c.runs == 40 and len(c.occurrences) == 40
    assert c.trend[13] == 40 and c.id != ""
    assert c.occurrences[0].count == 2 and c.run_id == c.occurrences[0].run_id

    signals.reverse()
    again = build_clusters(signals, now, 14)
    for i in range(len(clusters)):
        assert clusters[i].id == again[i].id and clusters[i].run_id == again[i].run_id


def test_decay_weight() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    w = decay_weight(now, now - TriageHalfLife)
    assert abs(w - 0.5) <= 1e-9
    assert decay_weight(now, None) == 1
    assert decay_weight(now, now + dt.timedelta(hours=1)) == 1