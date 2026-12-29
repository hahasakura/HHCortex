from __future__ import annotations

import dataclasses
import datetime as dt

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoProposalCanary,
    EvoProposalPending,
    EvoProposalReleased,
    EvoSOPStageGray,
    EvoSOPStageMonitor,
    EvoSOPStageOptimize,
    EvoVersionBaseline,
    EvoVersionChatbot,
    EvoVersionManual,
    EvoVersionRollback,
    RunEvalSucceeded,
)
from hhcortex.domain.evolution import content_hash
from hhcortex.domain.models import (
    AssetVersion,
    EvoProposal,
    EvoSOPAssetRef,
    EvoSOPPolicy,
    NodeRun,
    Run,
    RunEvalRecord,
    RunTiming,
    TokenUsage,
    WorkflowDefinition,
)
from hhcortex.evolution import (
    build_sop_change_files,
    build_sop_preference_finding,
    build_sop_versions,
    compute_run_heuristic_score,
    determine_sop_stage,
    normalize_sop_batch_size,
    normalize_sop_preferences,
    sop_preference_labels,
    sop_preference_priority_text,
    sop_preference_prompt_guidance,
    split_sop_versions_by_asset_history,
    summarize_sop_runs,
)


def test_normalize_sop_preferences_and_batch_size() -> None:
    got = normalize_sop_preferences(["tools", "tokens", "tools", "invalid", "clean"])
    assert len(got) == 3 and got == ["tools", "tokens", "clean"]
    default = normalize_sop_preferences(None)
    assert len(default) == 1 and default[0] == "tokens"
    assert normalize_sop_batch_size(0) == 10
    assert normalize_sop_batch_size(-5) == 10
    assert normalize_sop_batch_size(200) == 100
    assert normalize_sop_batch_size(15) == 15


def test_summarize_sop_runs_and_versions() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    wf = WorkflowDefinition(id="wf-1", name="Bug 修复", version=2)
    runs = [
        Run(
            id="r1",
            workflow_id="wf-1",
            status="succeeded",
            created_at=now - dt.timedelta(hours=4),
            workflow_snapshot=WorkflowDefinition(id="wf-1", version=1),
            usage=TokenUsage(total_tokens=100000),
            tool_calls=20,
            timing=RunTiming(execution_ms=120000),
            nodes={"n1": NodeRun(status="succeeded", rework_count=1)},
        ),
        Run(
            id="r2",
            workflow_id="wf-1",
            status="succeeded",
            created_at=now - dt.timedelta(hours=2),
            workflow_snapshot=WorkflowDefinition(id="wf-1", version=2),
            usage=TokenUsage(total_tokens=42000),
            tool_calls=10,
            timing=RunTiming(execution_ms=60000),
            nodes={"n1": NodeRun(status="succeeded")},
        ),
        Run(
            id="r3",
            workflow_id="wf-1",
            status="failed",
            created_at=now - dt.timedelta(hours=1),
            workflow_snapshot=WorkflowDefinition(id="wf-1", version=2),
            usage=TokenUsage(total_tokens=58000),
            tool_calls=14,
            timing=RunTiming(execution_ms=90000),
            nodes={"n1": NodeRun(status="failed")},
        ),
    ]
    evals = {"r2": RunEvalRecord(run_id="r2", status=RunEvalSucceeded, score=92)}
    versions = build_sop_versions(wf, runs, evals, 10)
    assert len(versions) == 2
    assert versions[0].version == "v1" and not versions[0].current
    assert versions[0].metrics.score_source == "heuristic" and versions[0].metrics.score is not None
    assert versions[1].version == "v2" and versions[1].current
    assert versions[1].metrics.runs == 2
    assert versions[1].metrics.avg_tokens == 50000
    assert versions[1].metrics.avg_tools == 12
    assert versions[1].metrics.clean_count == 1
    assert versions[1].metrics.score_source == "eval"
    assert versions[1].metrics.score is not None and versions[1].metrics.score == 92


def test_determine_sop_stage_and_change_files() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    p_pending = EvoProposal(id="p1", status=EvoProposalPending, updated_at=now)
    p_canary = EvoProposal(
        id="p2", status=EvoProposalCanary, updated_at=now - dt.timedelta(minutes=1)
    )
    p_released = EvoProposal(
        id="p3", status=EvoProposalReleased, updated_at=now - dt.timedelta(minutes=2)
    )

    st, active, _ = determine_sop_stage([p_pending, p_canary])
    assert st == EvoSOPStageGray and active is not None and active.id == "p2"
    st, active, _ = determine_sop_stage([p_pending, p_released])
    assert st == EvoSOPStageOptimize and active is not None and active.id == "p1"
    st, active, last = determine_sop_stage([p_released])
    assert st == EvoSOPStageMonitor and active is None and last is not None and last.id == "p3"

    diff_prop = EvoProposal(
        asset_kind=EvoAssetAgent,
        asset_id="coder",
        asset_name="Coder",
        base_content="line 1\nold rule\nline 3",
        candidate_content="line 1\nnew rule\nline 3",
    )
    files = build_sop_change_files(diff_prop)
    assert len(files) == 1 and files[0].path == "roles/coder.md"
    has_del = any(line[0] == "del" and line[1] == "old rule" for line in files[0].lines)
    has_add = any(line[0] == "add" and line[1] == "new rule" for line in files[0].lines)
    assert has_del and has_add, files[0].lines


def test_sop_preference_priority_guidance_and_sample_ranking() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    prefs = ["tools", "duration", "tokens"]
    assert (
        sop_preference_priority_text(locale.CHINESE, prefs)
        == "P1 减少工具调用次数 > P2 缩短执行耗时 > P3 减少 Token 消耗"
    )
    guidance = sop_preference_prompt_guidance(locale.CHINESE, prefs)
    assert "P1 减少工具调用次数" in guidance and "冲突" in guidance

    runs = [
        Run(
            id="r-low-tools-high-tok",
            status="succeeded",
            created_at=now,
            tool_calls=8,
            usage=TokenUsage(total_tokens=900000),
            timing=RunTiming(execution_ms=90000),
        ),
        Run(
            id="r-tie-tools-fast",
            status="succeeded",
            created_at=now,
            tool_calls=20,
            usage=TokenUsage(total_tokens=500000),
            timing=RunTiming(execution_ms=30000),
        ),
        Run(
            id="r-tie-tools-slow",
            status="succeeded",
            created_at=now,
            tool_calls=20,
            usage=TokenUsage(total_tokens=100000),
            timing=RunTiming(execution_ms=120000),
        ),
    ]
    finding = build_sop_preference_finding(
        locale.CHINESE,
        "p1",
        WorkflowDefinition(id="wf-1", name="测试 SOP"),
        EvoAssetAgent,
        "a1",
        "角色 A",
        "n1",
        EvoSOPPolicy(preferences=prefs),
        runs,
        summarize_sop_runs(runs, None),
    )
    assert len(finding.sample_run_ids) == 3
    assert finding.sample_run_ids == [
        "r-tie-tools-slow",
        "r-tie-tools-fast",
        "r-low-tools-high-tok",
    ]
    assert "P1 减少工具调用次数 > P2 缩短执行耗时" in finding.title


def test_split_sop_versions_by_asset_history_handles_multiple_edits_rollback_and_read_only() -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    wf = WorkflowDefinition(id="wf-1", name="Test SOP", version=2)
    asset = EvoSOPAssetRef(kind=EvoAssetAgent, id="coder", name="开发工程师", current_version=4)
    v1_hash = content_hash("prompt v1")
    v2_hash = content_hash("prompt v2")
    v3_hash = content_hash("prompt v3")
    versions_desc = [
        AssetVersion(
            asset_kind=EvoAssetAgent,
            asset_id="coder",
            version=4,
            source=EvoVersionRollback,
            hash=v1_hash,
            created_at=now - dt.timedelta(hours=1),
        ),
        AssetVersion(
            asset_kind=EvoAssetAgent,
            asset_id="coder",
            version=3,
            source=EvoVersionManual,
            hash=v3_hash,
            created_at=now - dt.timedelta(hours=2),
        ),
        AssetVersion(
            asset_kind=EvoAssetAgent,
            asset_id="coder",
            version=2,
            source=EvoVersionChatbot,
            hash=v2_hash,
            created_at=now - dt.timedelta(hours=3),
        ),
        AssetVersion(
            asset_kind=EvoAssetAgent,
            asset_id="coder",
            version=1,
            source=EvoVersionBaseline,
            hash=v1_hash,
            created_at=now - dt.timedelta(hours=5),
        ),
    ]
    runs = [
        Run(
            id="r-v4",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="succeeded",
            created_at=now - dt.timedelta(minutes=30),
            usage=TokenUsage(total_tokens=30000),
        ),
        Run(
            id="r-v3",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="succeeded",
            created_at=now - dt.timedelta(minutes=90),
            usage=TokenUsage(total_tokens=50000),
        ),
        Run(
            id="r-v1",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="succeeded",
            created_at=now - dt.timedelta(hours=4),
            usage=TokenUsage(total_tokens=90000),
        ),
    ]
    pins_by_run = {"r-v1": 1, "r-v3": 3, "r-v4": 4}
    base = build_sop_versions(wf, runs, None, 10)
    got = split_sop_versions_by_asset_history(
        wf, base, runs, None, asset, versions_desc, pins_by_run, 10
    )
    assert len(got) == 3, got
    assert got[0].rollback_version == 0
    assert got[1].rollback_version == 3
    assert got[1].metrics.avg_tokens == 50000
    assert got[2].current and got[2].rollback_version == 0
    assert got[2].source == EvoVersionRollback

    ro_asset = dataclasses.replace(asset, read_only=True)
    got_ro = split_sop_versions_by_asset_history(
        wf, base, runs, None, ro_asset, versions_desc, pins_by_run, 10
    )
    for row in got_ro:
        assert row.rollback_version == 0, row


def test_compute_run_heuristic_score_continuous_distinction() -> None:
    def mk(status: str, tokens: int, tools: int, dur_sec: int, rework: int) -> Run:
        return Run(
            id="r",
            status=status,
            usage=TokenUsage(total_tokens=tokens),
            tool_calls=tools,
            timing=RunTiming(execution_ms=dur_sec * 1000),
            nodes={
                "n1": NodeRun(status=status, rework_count=rework, attempt=1 + rework),
            },
        )

    heavy = compute_run_heuristic_score(mk("succeeded", 312_000, 9, 120, 0))
    mid_high = compute_run_heuristic_score(mk("succeeded", 160_000, 4, 70, 0))
    mid_low = compute_run_heuristic_score(mk("succeeded", 140_000, 3, 45, 0))
    lean = compute_run_heuristic_score(mk("succeeded", 35_000, 2, 15, 0))
    reworked_heavy = compute_run_heuristic_score(mk("succeeded", 400_000, 30, 300, 2))
    reworked = compute_run_heuristic_score(mk("succeeded", 80_000, 6, 40, 1))
    failed_fast = compute_run_heuristic_score(mk("failed", 5_000, 1, 10, 0))
    failed_zero = compute_run_heuristic_score(mk("failed", 0, 0, 0, 0))

    assert failed_fast <= 20 and failed_zero <= 20
    assert (
        failed_fast < reworked_heavy
        and failed_zero < reworked_heavy < reworked < heavy < mid_high < mid_low < lean <= 100
    ), (
        failed_zero,
        failed_fast,
        reworked_heavy,
        reworked,
        heavy,
        mid_high,
        mid_low,
        lean,
    )


_ = sop_preference_labels