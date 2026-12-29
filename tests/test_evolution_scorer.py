from __future__ import annotations

import datetime as dt

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoAssertArtifactExists,
    EvoAssertJSONField,
    EvoAssertJSONValid,
    EvoGroupDiagnosis,
    EvoOutcomeRegressed,
    EvoPrefTokens,
)
from hhcortex.domain.models import (
    Artifact,
    EvoReplay,
    EvoReplayMeasurements,
    EvoRunAssertionReport,
    EvoSOPAssertion,
    GateResult,
    NodeRun,
    Run,
    RunTiming,
    TelemetryEvent,
    TokenUsage,
    ToolObservation,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.evolution import (
    backtest_assertion,
    combine_semantic_judge_rounds,
    compute_sop_score_baseline,
    evaluate_run_assertions,
    evaluate_run_assertions_for_source,
    parse_assertion_from_sentence,
    parse_semantic_judge_response,
    score_run_process,
    scorer,
    suggest_assertions_from_runs,
    summarize_sop_runs_with_scorer,
    summarize_with_preferences,
    validate_sop_assertion,
)


def test_score_run_process_deterministic_and_relative_baseline() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)

    def mk_run(
        id: str,
        status: str,
        tok: int,
        tools: int,
        dur_sec: int,
        rework: int,
        telemetry: list[TelemetryEvent] | None,
    ) -> Run:
        return Run(
            id=id,
            status=status,
            created_at=now,
            usage=TokenUsage(total_tokens=tok),
            tool_calls=tools,
            timing=RunTiming(execution_ms=dur_sec * 1000),
            nodes={
                "triage": NodeRun(status=status, rework_count=rework, attempt=1 + rework),
            },
            workflow_snapshot=WorkflowDefinition(
                id="wf-1",
                nodes=[WorkflowNode(id="triage", name="分流节点")],
            ),
            telemetry=telemetry,
        )

    base_runs = [
        mk_run("b1", "succeeded", 200_000, 10, 60, 0, None),
        mk_run("b2", "succeeded", 190_000, 9, 55, 0, None),
        mk_run("b3", "succeeded", 210_000, 11, 65, 0, None),
    ]
    base_runs[0].created_at = now - dt.timedelta(hours=3)
    base_runs[1].created_at = now - dt.timedelta(hours=2)
    base_runs[2].created_at = now - dt.timedelta(hours=1)

    baseline = compute_sop_score_baseline(base_runs, 5)
    assert baseline.baseline_ready
    assert baseline.median_tokens == 200_000
    assert baseline.median_tools == 10
    assert baseline.median_duration_sec == 60

    improved = mk_run("r-imp", "succeeded", 130_000, 6, 36, 0, None)
    s1 = score_run_process(improved, baseline)
    s2 = score_run_process(improved, baseline)
    assert s1.scorer_version == "process_v1" or s1.scorer_version == baseline.scorer_version
    assert s1.score == s2.score and len(s1.deductions) == len(s2.deductions)
    assert s1.score > baseline.baseline_score + 8, (s1.score, s1.deductions)

    dup_events = [
        TelemetryEvent(
            id="e1",
            sequence=1,
            category="tool",
            tool_call_id="c1",
            tool=ToolObservation(name="read_file", call_id="c1"),
            attributes={"path": "a.go"},
        ),
        TelemetryEvent(
            id="e2",
            sequence=2,
            category="tool",
            tool_call_id="c2",
            tool=ToolObservation(name="read_file", call_id="c2"),
            attributes={"path": "a.go"},
        ),
        TelemetryEvent(
            id="e3",
            sequence=3,
            category="tool",
            tool_call_id="c3",
            tool=ToolObservation(name="read_file", call_id="c3"),
            attributes={"path": "a.go"},
        ),
        TelemetryEvent(
            id="e4",
            sequence=4,
            category="tool",
            tool_call_id="c4",
            tool=ToolObservation(name="read_file", call_id="c4"),
            attributes={"path": "a.go"},
        ),
    ]
    noisy = mk_run("r-noisy", "succeeded", 240_000, 14, 80, 1, dup_events)
    sn = score_run_process(noisy, baseline)
    assert sn.score <= scorer.maxReworkedProcessScore
    saw_rework = any(
        d.dimension == "control" and d.delta < 0 and "返工" in d.reason for d in sn.deductions
    )
    saw_dup = any(
        d.dimension == "tools" and d.delta < 0 and "重复" in d.reason for d in sn.deductions
    )
    assert saw_rework and saw_dup, sn.deductions

    failed = mk_run("r-fail", "failed", 1_000, 1, 2, 0, None)
    sf = score_run_process(failed, baseline)
    assert sf.score <= scorer.maxFailedProcessScore and sf.score < sn.score

    summary = summarize_sop_runs_with_scorer([improved], baseline, None)
    assert summary.score_source == "process_v1"
    assert summary.scorer_version == s1.scorer_version
    assert summary.score is not None and summary.score == s1.score


def test_assertions_evaluate_backtest_and_parse() -> None:
    good_run = Run(
        id="run-1001",
        status="succeeded",
        artifacts=[
            Artifact(
                name="triage.json",
                path="triage.json",
                attempt=1,
                content='{"ticketId":"TOKEN-01","route":"logistics","reason":"track parcel"}',
            )
        ],
        nodes={
            "n1": NodeRun(
                status="succeeded",
                output="完成分流",
                gate_result=GateResult(decision="pass"),
            )
        },
    )
    bad_route_run = Run(
        id="run-1002",
        status="succeeded",
        artifacts=[
            Artifact(
                name="triage.json",
                path="triage.json",
                attempt=1,
                content='{"ticketId":"TOKEN-01","route":"refund","reason":"wrong"}',
            )
        ],
    )

    parsed1 = parse_assertion_from_sentence(
        "必须生成 triage.json 且包含 ticketId、route、reason", [good_run]
    )
    assert len(parsed1) > 0
    assert parsed1[0].kind == EvoAssertJSONValid and len(parsed1[0].required_fields) >= 2
    parsed2 = parse_assertion_from_sentence("route 只能是 logistics / refund / human", [good_run])
    assert len(parsed2) > 0
    assert parsed2[0].kind == EvoAssertJSONField and len(parsed2[0].allowed_values) == 3
    parsed3 = parse_assertion_from_sentence("run-1001 的 route 必须等于 logistics", [good_run])
    assert len(parsed3) > 0
    assert parsed3[0].sample_run_id == "run-1001"
    assert parsed3[0].expected_value == "logistics"

    all_assertions = [*parsed1, *parsed2, *parsed3]
    rep_good = evaluate_run_assertions(good_run, all_assertions)
    assert rep_good.configured and rep_good.all_passed
    assert rep_good.passed == rep_good.total
    rep_live_other = evaluate_run_assertions(bad_route_run, all_assertions)
    assert rep_live_other.all_passed
    rep_replay_1001 = evaluate_run_assertions_for_source(bad_route_run, "run-1001", all_assertions)
    assert not rep_replay_1001.all_passed

    bad_rule = validate_sop_assertion(
        EvoSOPAssertion(kind=EvoAssertArtifactExists, enabled=True, path="report.pdf")
    )
    bt_bad = backtest_assertion(locale.CHINESE, bad_rule, [good_run])
    assert not bt_bad.all_passed and bt_bad.passed_runs == 0 and bt_bad.tested_runs == 1

    sugg = suggest_assertions_from_runs([good_run, bad_route_run])
    assert len(sugg) > 0
    assert sugg[0].kind == EvoAssertJSONValid and sugg[0].path == "triage.json"


def test_semantic_judge_swapped_consistency_and_replay_hard_gate() -> None:
    raw_r1 = '{"winner":"B","checklist":[{"criterion":"准确","aPass":true,"bPass":true}]}'
    raw_r2 = '{"winner":"A","checklist":[{"criterion":"准确","aPass":true,"bPass":true}]}'
    w1, i1, ok1 = parse_semantic_judge_response(raw_r1, False)
    w2, i2, ok2 = parse_semantic_judge_response(raw_r2, True)
    assert ok1 and ok2 and w1 == "new" and w2 == "new"
    consistent = combine_semantic_judge_rounds(locale.CHINESE, w1, w2, i1, i2, "gpt-5")
    assert consistent.consistent and consistent.winner == "new"

    wb1, _, _ = parse_semantic_judge_response('{"winner":"A"}', False)
    wb2, _, _ = parse_semantic_judge_response('{"winner":"A"}', True)
    biased = combine_semantic_judge_rounds(locale.CHINESE, wb1, wb2, None, None, "gpt-5")
    assert not biased.consistent and biased.winner == "inconsistent"

    replays = [
        EvoReplay(
            group=EvoGroupDiagnosis,
            source_score=2,
            score=0,
            outcome=EvoOutcomeRegressed,
            source_measurements=EvoReplayMeasurements(tokens=200_000),
            replay_measurements=EvoReplayMeasurements(tokens=140_000),
            assertion_report=EvoRunAssertionReport(
                configured=True, total=2, passed=1, all_passed=False
            ),
        )
    ]
    summary = summarize_with_preferences(locale.CHINESE, replays, [EvoPrefTokens])
    assert not summary.passed and summary.assertions_failed == 1
    assert "L2 结果验收拦截" in summary.verdict