from __future__ import annotations

import dataclasses
import datetime as dt

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoCanaryFailed,
    EvoCanaryPassed,
    EvoCanaryRunning,
    EvoGroupDiagnosis,
    EvoGroupHoldout,
    EvoOutcomeSame,
    EvoPrefClean,
    EvoPrefDuration,
    EvoPrefTokens,
    EvoPrefTools,
    EvoWatchDegraded,
    EvoWatchHealthy,
    EvoWatchWatching,
)
from hhcortex.domain.evolution import default_evo_sop_policy
from hhcortex.domain.models import (
    ErrorObservation,
    EvoArmStats,
    EvoCanary,
    EvoFinding,
    EvoReplay,
    EvoReplayMeasurements,
    EvoSignal,
    EvoWatch,
    NodeRun,
    Run,
    TelemetryEvent,
    TokenUsage,
    ToolObservation,
    WorkflowDefinition,
)
from hhcortex.evolution import (
    ReplayCritique,
    SignalSOPPreference,
    apply_sop_proposal_outcome,
    build_assertion_gen_prompt,
    build_evidence_with_tools,
    build_improver_prompt,
    build_refine_prompt,
    build_semantic_judge_prompt,
    build_tool_trace_summary,
    is_sop_policy_sleeping,
    judge_canary_with_preferences,
    judge_watch,
    judge_watch_with_healthy_runs,
    summarize_with_preferences,
    wake_sop_policy,
)


def test_english_evolution_prompts() -> None:
    lang = locale.ENGLISH
    finding = EvoFinding(title="The verification gate failed.")
    system, prompt = build_improver_prompt(
        lang, EvoAssetAgent, "Reviewer", "Review {{input}}.", finding, None, None
    )
    refine_system, refine_prompt = build_refine_prompt(
        lang,
        EvoAssetAgent,
        "Reviewer",
        "Review {{input}}.",
        "Check the gate.",
        finding,
        [EvoPrefTokens],
        "Two replays regressed.",
        None,
        "One holdout failed.",
        None,
    )
    assert_system, assert_prompt = build_assertion_gen_prompt(
        lang, WorkflowDefinition(name="Review"), "The report must exist.", None
    )
    judge_system, judge_prompt = build_semantic_judge_prompt(
        lang, "Baseline", "Candidate", False, None
    )
    for text in [
        system,
        prompt,
        refine_system,
        refine_prompt,
        assert_system,
        assert_prompt,
        judge_system,
        judge_prompt,
    ]:
        assert text.strip() != "" and not locale.contains_han(text)
    assert "{{input}}" in prompt
    assert "Reduce token usage" in refine_prompt


def test_build_tool_trace_summary() -> None:
    base = dt.datetime(2026, 11, 27, 10, 0, 0)
    events = [
        TelemetryEvent(
            id="e6",
            category="tool",
            node_id="code",
            sequence=6,
            timestamp=base + dt.timedelta(seconds=9),
            phase="finish",
            tool_call_id="c4",
            tool=ToolObservation(name="bash", call_id="c4", success=False, duration_ms=4200),
            error=ErrorObservation(message="exit status 1: missing mock"),
            attributes={"command": "go test ./...", "outputBytes": 16384},
        ),
        TelemetryEvent(
            id="e5",
            category="tool",
            node_id="code",
            sequence=5,
            timestamp=base + dt.timedelta(seconds=5),
            phase="start",
            tool_call_id="c4",
            tool=ToolObservation(name="bash", call_id="c4"),
            attributes={"command": "go test ./..."},
        ),
        TelemetryEvent(
            id="e4",
            category="tool",
            node_id="code",
            sequence=4,
            timestamp=base + dt.timedelta(seconds=4),
            phase="finish",
            tool_call_id="c3",
            tool=ToolObservation(name="read_file", call_id="c3", success=True, duration_ms=120),
            attributes={"path": "internal/repo/evolution.go"},
        ),
        TelemetryEvent(
            id="e3",
            category="tool",
            node_id="code",
            sequence=3,
            timestamp=base + dt.timedelta(seconds=3),
            phase="finish",
            tool_call_id="c2",
            tool=ToolObservation(name="read_file", call_id="c2", success=True, duration_ms=100),
            attributes={"path": "internal/repo/evolution.go"},
        ),
        TelemetryEvent(
            id="e2",
            category="tool",
            node_id="code",
            sequence=2,
            timestamp=base + dt.timedelta(seconds=2),
            phase="finish",
            tool_call_id="c1",
            tool=ToolObservation(name="read_file", call_id="c1", success=True, duration_ms=90),
            attributes={"path": "internal/repo/evolution.go"},
        ),
        TelemetryEvent(
            id="e1",
            category="tool",
            node_id="other",
            sequence=1,
            timestamp=base + dt.timedelta(seconds=1),
            phase="finish",
            tool_call_id="c0",
            tool=ToolObservation(name="grep", call_id="c0", success=True),
            attributes={"pattern": "ignored"},
        ),
    ]
    trace = build_tool_trace_summary(events, "code")
    assert trace is not None
    assert trace.total_calls == 4 and trace.failed_calls == 1 and trace.duplicate_calls == 2
    assert len(trace.top_tools) >= 2
    assert trace.top_tools[0].tool == "read_file"
    assert trace.top_tools[0].calls == 3 and trace.top_tools[0].duplicates == 2
    assert len(trace.duplicates) == 1
    assert "read_file(internal/repo/evolution.go) ×3" in trace.duplicates[0]
    assert len(trace.failures) == 1
    assert "bash(go test ./...)" in trace.failures[0]
    assert "missing mock" in trace.failures[0]
    assert len(trace.heavy_calls) == 1
    assert "4.2s" in trace.heavy_calls[0] and "16.0KB" in trace.heavy_calls[0]
    assert len(trace.steps) == 4
    assert trace.steps[0].startswith("1. read_file(")
    assert trace.steps[3].startswith("4. bash(")


def test_build_tool_trace_summary_truncates_long_steps() -> None:
    base = dt.datetime(2026, 11, 27, 10, 0, 0)
    events = [
        TelemetryEvent(
            id="e",
            category="tool",
            node_id="code",
            sequence=i,
            timestamp=base + dt.timedelta(seconds=i),
            tool=ToolObservation(name="read_file", success=True),
        )
        for i in range(1, 23)
    ]
    trace = build_tool_trace_summary(events, "code")
    assert trace is not None and len(trace.steps) == 16
    assert "省略中间 7 步" in trace.steps[10]


def test_build_evidence_with_tools_and_refine_prompt() -> None:
    run = Run(
        id="run-1",
        workflow_id="wf-1",
        status="succeeded",
        usage=TokenUsage(total_tokens=120000),
        tool_calls=8,
        nodes={"code": NodeRun(node_id="code", status="succeeded")},
    )
    finding = EvoFinding(
        id="f-1",
        asset_kind=EvoAssetAgent,
        asset_id="ag-1",
        asset_name="开发",
        title="减少 Token 消耗",
        summary="平均 Token 120000",
        signals=[
            EvoSignal(run_id="run-1", node_id="code", kind=SignalSOPPreference, detail="高消耗")
        ],
    )
    tools = [
        TelemetryEvent(
            category="tool",
            node_id="code",
            sequence=1,
            tool=ToolObservation(name="grep", success=True),
            attributes={"pattern": "TODO"},
        ),
        TelemetryEvent(
            category="tool",
            node_id="code",
            sequence=2,
            tool=ToolObservation(name="grep", success=True),
            attributes={"pattern": "TODO"},
        ),
    ]
    ev = build_evidence_with_tools(run, finding, tools)
    assert ev.tool_trace is not None and ev.tool_trace.duplicate_calls == 1
    sys_text, prompt = build_improver_prompt(
        locale.CHINESE,
        EvoAssetAgent,
        "开发",
        "原始正文",
        finding,
        [ev],
        ["[避免重复失败] 粗暴截断"],
    )
    assert "toolTrace" in sys_text
    assert "grep(TODO) ×2" in prompt and "避免重复失败" in prompt

    ref_sys, ref_prompt = build_refine_prompt(
        locale.CHINESE,
        EvoAssetAgent,
        "开发",
        "原始正文",
        "第一轮草稿",
        finding,
        [EvoPrefTokens],
        "未通过（P1 省 Token 未达标）",
        [
            ReplayCritique(
                source_run_id="run-1",
                outcome=EvoOutcomeSame,
                source_tokens=120000,
                replay_tokens=118000,
                tool_trace=ev.tool_trace,
            )
        ],
        "隐藏留出/回归集共 1 条：修好 0，回归 0。",
        ["[有效经验] 合并读取"],
    )
    assert "失败回放反思修正" in ref_sys
    assert "第一轮草稿" in ref_prompt
    assert "隐藏留出/回归集汇总" in ref_prompt
    assert "grep(TODO) ×2" in ref_prompt


def test_summarize_with_preferences_goal_gate() -> None:
    def make_replay(
        group: str,
        outcome: str,
        src_score: int,
        rep_score: int,
        src_tok: int,
        rep_tok: int,
        src_tools: int,
        rep_tools: int,
        src_ms: int,
        rep_ms: int,
    ) -> EvoReplay:
        return EvoReplay(
            group=group,
            outcome=outcome,
            source_score=src_score,
            score=rep_score,
            source_measurements=EvoReplayMeasurements(
                tokens=src_tok, tool_calls=src_tools, execution_ms=src_ms
            ),
            replay_measurements=EvoReplayMeasurements(
                tokens=rep_tok, tool_calls=rep_tools, execution_ms=rep_ms
            ),
        )

    passed = summarize_with_preferences(
        locale.CHINESE,
        [
            make_replay(
                EvoGroupDiagnosis, EvoOutcomeSame, 2, 2, 100000, 80000, 10, 8, 60000, 50000
            ),
            make_replay(
                EvoGroupHoldout, EvoOutcomeSame, 2, 2, 100000, 80000, 10, 8, 60000, 50000
            ),
        ],
        [EvoPrefTokens],
    )
    assert passed.passed and passed.goal_met
    assert passed.goal_metric == EvoPrefTokens and passed.goal_delta_pct == -20.0

    flat = summarize_with_preferences(
        locale.CHINESE,
        [
            make_replay(
                EvoGroupDiagnosis, EvoOutcomeSame, 2, 2, 100000, 98000, 10, 10, 60000, 59000
            )
        ],
        [EvoPrefTokens],
    )
    assert not flat.passed and not flat.goal_met and "未达标" in flat.verdict

    tools_ok = summarize_with_preferences(
        locale.CHINESE,
        [
            make_replay(
                EvoGroupDiagnosis, EvoOutcomeSame, 2, 2, 100000, 99000, 10, 8, 60000, 60000
            )
        ],
        [EvoPrefTools],
    )
    assert tools_ok.passed and tools_ok.goal_met and tools_ok.goal_metric == EvoPrefTools

    tools_flat = summarize_with_preferences(
        locale.CHINESE,
        [
            make_replay(
                EvoGroupDiagnosis, EvoOutcomeSame, 2, 2, 100000, 80000, 10, 10, 60000, 50000
            )
        ],
        [EvoPrefTools],
    )
    assert not tools_flat.passed and not tools_flat.goal_met

    dur_ok = summarize_with_preferences(
        locale.CHINESE,
        [
            make_replay(
                EvoGroupDiagnosis, EvoOutcomeSame, 2, 2, 100000, 100000, 10, 10, 60000, 50000
            )
        ],
        [EvoPrefDuration],
    )
    assert dur_ok.passed and dur_ok.goal_met

    clean_only = summarize_with_preferences(
        locale.CHINESE,
        [
            make_replay(
                EvoGroupDiagnosis, EvoOutcomeSame, 2, 2, 100000, 100000, 10, 10, 60000, 60000
            )
        ],
        [EvoPrefClean],
    )
    assert clean_only.passed and clean_only.goal_metric == ""


def test_judge_canary_with_preferences_goal_gate() -> None:
    base = EvoCanary(
        min_runs=5,
        control=EvoArmStats(
            runs=5, clean=5, rate=1, avg_tokens=100000, avg_tools=10, avg_duration=60
        ),
        canary=EvoArmStats(
            runs=5, clean=5, rate=1, avg_tokens=82000, avg_tools=8, avg_duration=48
        ),
    )
    status, verdict = judge_canary_with_preferences(locale.CHINESE, base, [EvoPrefTokens])
    assert status == EvoCanaryPassed and "已达成 P1 目标" in verdict

    worse_tok = dataclasses.replace(
        base,
        canary=dataclasses.replace(base.canary, avg_tokens=106000),
    )
    status, verdict = judge_canary_with_preferences(locale.CHINESE, worse_tok, [EvoPrefTokens])
    assert status == EvoCanaryFailed and "未达成 P1 目标" in verdict

    worse_clean = dataclasses.replace(
        base,
        canary=EvoArmStats(runs=5, clean=1, failed=4, rate=0.2, avg_tokens=20000),
    )
    status, _ = judge_canary_with_preferences(locale.CHINESE, worse_clean, [EvoPrefTokens])
    assert status == EvoCanaryFailed

    running = dataclasses.replace(
        base,
        canary=dataclasses.replace(base.canary, runs=3, clean=3),
    )
    status, verdict = judge_canary_with_preferences(locale.CHINESE, running, [EvoPrefTokens])
    assert status == EvoCanaryRunning and "当前 P1 省 Token" in verdict


def test_sop_sleep_backoff_progression_and_wake() -> None:
    now = dt.datetime(2026, 11, 27, 8, 0, 0)
    pol = default_evo_sop_policy("p1", "wf1")
    pol.enabled = True

    pol = apply_sop_proposal_outcome(pol, False, "未达标1", now)
    assert pol.consecutive_no_gain == 1 and not is_sop_policy_sleeping(pol, now)
    pol = apply_sop_proposal_outcome(pol, False, "未达标2", now)
    assert pol.consecutive_no_gain == 2 and not is_sop_policy_sleeping(pol, now)

    expected_days = [1, 3, 7, 14, 14]
    for i, want_days in enumerate(expected_days):
        step_time = now + dt.timedelta(days=i * 30)
        pol = apply_sop_proposal_outcome(pol, False, "无收益", step_time)
        assert is_sop_policy_sleeping(pol, step_time), i
        got_days = int((pol.sleeping_until - step_time).total_seconds()) // (24 * 3600)
        assert got_days == want_days, (i, got_days, want_days)

    woken = wake_sop_policy(pol)
    assert woken.enabled
    assert woken.consecutive_no_gain == 0
    assert woken.sleep_stage == 0
    assert woken.sleeping_until is None
    assert woken.sleep_reason == ""

    released = apply_sop_proposal_outcome(pol, True, "", now)
    assert released.consecutive_no_gain == 0
    assert released.sleep_stage == 0
    assert released.sleeping_until is None


def test_judge_watch_with_healthy_runs_aligned_to_sop_batch_size() -> None:
    w = EvoWatch(
        version=2,
        prev_version=1,
        min_runs=5,
        baseline=EvoArmStats(runs=20, clean=19, failed=1, rate=0.95),
        current=EvoArmStats(runs=5, clean=5, rate=1.0),
    )
    st, _ = judge_watch(w, dt.timedelta(hours=1))
    assert st == EvoWatchWatching
    st, _ = judge_watch_with_healthy_runs(locale.CHINESE, w, dt.timedelta(hours=1), 5)
    assert st == EvoWatchHealthy
    w_bad = dataclasses.replace(
        w,
        current=EvoArmStats(runs=5, clean=2, failed=3, rate=0.4),
    )
    st, _ = judge_watch_with_healthy_runs(locale.CHINESE, w_bad, dt.timedelta(hours=1), 5)
    assert st == EvoWatchDegraded