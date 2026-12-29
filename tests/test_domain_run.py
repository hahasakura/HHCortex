"""Run model, timing, terminal status and evaluation tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex.domain import run as run_mod
from hhcortex.domain import run_eval, run_timing
from hhcortex.domain.constants import RunEvalRecApplied
from hhcortex.domain.models import (
    Artifact,
    GateResult,
    NodeRun,
    Run,
    RunEvalDimension,
    RunEvalPolicy,
    RunEvalRecommendation,
    RunEvent,
    SpaceArtifact,
)
from hhcortex.domain.run_timing import RunExecutionInterval
from hhcortex.domain.space import (
    SpaceArtifactBodyLimit,
    valid_space_artifact_kind,
    validate_space_artifact,
)
from hhcortex.domain.user import DomainError


def _t0() -> dt.datetime:
    return dt.datetime(2026, 9, 21, 11, 0, 0, tzinfo=dt.UTC)


def _timing_events(t0: dt.datetime, *specs):
    out = []
    for i in range(0, len(specs) - 2, 3):
        out.append(
            RunEvent(
                timestamp=t0 + specs[i],
                node_id=specs[i + 1],
                type=specs[i + 2],
            )
        )
    return out


def test_node_question_with_localized_activity():
    node = NodeRun(
        status="waiting_approval",
        gate_result=GateResult(decision="human", action_required="Which refund window applies?"),
    )
    for activity in ("等待人工确认", "Waiting for human confirmation"):
        node.activity = activity
        assert run_mod.node_run_question(node) == node.gate_result.action_required
    node.activity = "已由用户暂停，等待补充信息"
    assert run_mod.node_run_question(node) == ""


def test_run_human_editable():
    cases = [
        (Run(status="running"), True),
        (Run(status="waiting"), True),
        (Run(status="succeeded"), True),
        (Run(status="cancelled", cancel_requested=True), True),
        (Run(status="running", cancel_requested=True), False),
        (Run(status="queued"), False),
        (Run(status="running", workspace_cleaned_at=dt.datetime.now(dt.UTC)), False),
    ]
    for run, want in cases:
        assert run_mod.run_human_editable(run) is want


def test_run_has_active_node():
    cases = [
        ("no nodes", {}, False),
        ("nil node", {"a": None}, False),
        (
            "running",
            {"a": NodeRun(status="succeeded"), "b": NodeRun(status="running")},
            True,
        ),
        ("pending input", {"a": None, "b": NodeRun(status="pending_input")}, True),
        ("waiting approval", {"a": NodeRun(status="waiting_approval")}, False),
        (
            "finished",
            {
                "a": NodeRun(status="succeeded"),
                "b": NodeRun(status="failed"),
                "c": NodeRun(status="cancelled"),
            },
            False,
        ),
    ]
    for name, nodes, want in cases:
        assert run_mod.run_has_active_node(Run(nodes=nodes)) is want, name


def test_run_workspace_and_repository_helpers():
    ws = Run(kind="workspace", status="running")
    assert run_mod.run_is_workspace(ws)
    assert run_mod.run_live_workspace(ws)
    assert run_mod.run_is_personal_workspace(ws)
    assert not run_mod.run_has_active_node(ws)
    assert not run_mod.run_historical_group(ws)
    loop = Run()
    assert not run_mod.run_is_workspace(loop)
    assert run_mod.run_repository_contexts(loop) == []
    repo = loop.repository
    repo.repository_id = "repo-1"
    loop = Run(repository=repo)
    assert [c.repository_id for c in run_mod.run_repository_contexts(loop)] == ["repo-1"]
    repo2 = type(repo)(repository_id="repo-2")
    loop2 = Run(repository=repo2)
    assert [c.repository_id for c in run_mod.run_repository_contexts(loop2)] == ["repo-2"]

    failed = Run(status="failed")
    failed.execution_context.execution_pool = "project-auto"
    assert run_mod.run_failed_before_auto_assignment(failed)
    failed.execution_context.execution_mode = "x"
    assert not run_mod.run_failed_before_auto_assignment(failed)

    convo = Run()
    convo.execution_context.execution_pinned = True
    convo.execution_context.workspace_run_id = "ws"
    assert run_mod.run_uses_conversation_workspace(convo)

    group = Run()
    group.workflow_snapshot.collaboration_mode = "group"
    assert run_mod.run_historical_group(group)


def test_run_artifact_staleness():
    run = Run(
        nodes={"code": NodeRun(status="succeeded", attempt=2)},
        artifacts=[
            Artifact(id="a", node_id="code", attempt=2),
            Artifact(id="b", node_id="code", attempt=1),
            Artifact(id="c", node_id="code", attempt=0),
            Artifact(id="d", node_id="missing", attempt=9),
        ],
    )
    assert not run_mod.run_artifact_is_stale(run, run.artifacts[0])
    assert run_mod.run_artifact_is_stale(run, run.artifacts[1])
    assert run_mod.run_artifact_is_stale(run, run.artifacts[2])
    assert not run_mod.run_artifact_is_stale(run, run.artifacts[3])
    run_mod.run_mark_stale_artifacts(run)
    assert [a.stale for a in run.artifacts] == [False, True, True, False]
    legacy = Run(
        nodes={"code": NodeRun(status="succeeded", attempt=1)},
        artifacts=[Artifact(id="c", node_id="code", attempt=0)],
    )
    assert not run_mod.run_artifact_is_stale(legacy, legacy.artifacts[0])
    failed_node = Run(
        nodes={"code": NodeRun(status="failed", attempt=1)},
        artifacts=[Artifact(id="c", node_id="code", attempt=1)],
    )
    assert run_mod.run_artifact_is_stale(failed_node, failed_node.artifacts[0])


def test_run_from_wire_lifts_legacy_node_sandbox_id():
    raw = {
        "id": "r1",
        "status": "running",
        "nodes": {
            "a": {"nodeId": "a", "sandboxId": "sbx"},
            "b": {"nodeId": "b", "sandboxId": "sbx"},
        },
    }
    decoded = run_mod.run_from_wire(raw)
    assert decoded.sandbox_id == "sbx"
    explicit = run_mod.run_from_wire({**raw, "sandboxId": "own"})
    assert explicit.sandbox_id == "own"
    conflict = {
        "id": "r1",
        "nodes": {
            "a": {"nodeId": "a", "sandboxId": "one"},
            "b": {"nodeId": "b", "sandboxId": "two"},
        },
    }
    with pytest.raises(run_mod.RunDecodeError, match="conflicting legacy node sandbox ids"):
        run_mod.run_from_wire(conflict)


def test_node_run_json_omits_unset_stage_times():
    raw = NodeRun(node_id="n", status="pending").to_wire()
    import json

    text = json.dumps(raw)
    assert "0001-01-01" not in text and "startedAt" not in text and "finishedAt" not in text
    started = dt.datetime(2026, 11, 9, 1, 2, 3, tzinfo=dt.UTC)
    raw = NodeRun(node_id="n", status="running", started_at=started).to_wire()
    text = json.dumps(raw)
    assert '"startedAt": "2026-11-09T01:02:03Z"' in text or '"startedAt":"2026-11-09T01:02:03Z"' in text
    assert "finishedAt" not in text


def test_run_timing_counts_every_attempt_and_skips_failed_wait():
    t0 = _t0()
    events = _timing_events(
        t0,
        dt.timedelta(minutes=1),
        "code",
        "node.started",
        dt.timedelta(minutes=11),
        "code",
        "node.failed",
        dt.timedelta(minutes=11),
        "",
        "run.failed",
        dt.timedelta(hours=24),
        "code",
        "node.retry_requested",
        dt.timedelta(hours=24),
        "code",
        "node.started",
        dt.timedelta(hours=24, minutes=5),
        "code",
        "node.succeeded",
        dt.timedelta(hours=24, minutes=5),
        "",
        "run.succeeded",
    )
    got = run_timing.compute_run_timing(
        Run(status="succeeded", created_at=t0), events, t0 + dt.timedelta(hours=72)
    )
    assert got.execution_ms == 15 * 60 * 1000
    assert got.wall_ms == (24 * 3600 + 5 * 60) * 1000
    assert got.waiting_ms == got.wall_ms - got.execution_ms
    assert not got.executing


def test_run_timing_excludes_human_gate_and_pause():
    t0 = _t0()
    events = _timing_events(
        t0,
        dt.timedelta(0),
        "review",
        "node.started",
        dt.timedelta(minutes=2),
        "review",
        "gate.waiting",
        dt.timedelta(hours=5),
        "review",
        "node.succeeded",
        dt.timedelta(hours=5),
        "test",
        "node.started",
        dt.timedelta(hours=5, minutes=1),
        "test",
        "node.paused",
        dt.timedelta(hours=5, minutes=1),
        "",
        "run.paused",
        dt.timedelta(hours=8),
        "test",
        "node.started",
        dt.timedelta(hours=8, minutes=1),
        "test",
        "node.succeeded",
        dt.timedelta(hours=8, minutes=1),
        "",
        "run.succeeded",
    )
    got = run_timing.compute_run_timing(
        Run(status="succeeded", created_at=t0), events, t0 + dt.timedelta(hours=10)
    )
    assert got.execution_ms == 4 * 60 * 1000


def test_run_timing_unions_parallel_nodes_and_closes_on_park():
    t0 = _t0()
    events = _timing_events(
        t0,
        dt.timedelta(0),
        "a",
        "node.started",
        dt.timedelta(minutes=5),
        "b",
        "node.started",
        dt.timedelta(minutes=10),
        "a",
        "node.succeeded",
        dt.timedelta(minutes=12),
        "",
        "run.parked",
        dt.timedelta(minutes=30),
        "b",
        "node.started",
        dt.timedelta(minutes=33),
        "b",
        "node.succeeded",
        dt.timedelta(minutes=33),
        "",
        "run.succeeded",
    )
    got = run_timing.compute_run_timing(
        Run(status="succeeded", created_at=t0), events, t0 + dt.timedelta(hours=1)
    )
    assert got.execution_ms == 15 * 60 * 1000


def test_run_timing_running_node_accrues_until_now():
    t0 = _t0()
    now = t0 + dt.timedelta(minutes=10)
    events = _timing_events(t0, dt.timedelta(minutes=7), "a", "node.started")
    got = run_timing.compute_run_timing(Run(status="running", created_at=t0), events, now)
    assert got.execution_ms == 3 * 60 * 1000
    assert got.executing
    assert got.wall_ms == 10 * 60 * 1000

    waiting = run_timing.compute_run_timing(
        Run(status="waiting", created_at=t0),
        _timing_events(
            t0,
            dt.timedelta(0),
            "a",
            "node.started",
            dt.timedelta(minutes=2),
            "a",
            "gate.waiting",
        ),
        t0 + dt.timedelta(hours=48),
    )
    assert waiting.execution_ms == 2 * 60 * 1000
    assert not waiting.executing
    assert waiting.wall_ms == 48 * 3600 * 1000


def test_run_timing_falls_back_to_node_rows():
    t0 = _t0()
    run = Run(
        status="succeeded",
        created_at=t0,
        updated_at=t0 + dt.timedelta(hours=1),
        nodes={
            "a": NodeRun(
                status="succeeded",
                started_at=t0,
                finished_at=t0 + dt.timedelta(minutes=4),
            ),
            "b": NodeRun(
                status="succeeded",
                started_at=t0 + dt.timedelta(minutes=50),
                finished_at=t0 + dt.timedelta(minutes=51),
            ),
        },
    )
    got = run_timing.compute_run_timing(run, None, t0 + dt.timedelta(hours=2))
    assert got.execution_ms == 5 * 60 * 1000
    assert got.wall_ms == 60 * 60 * 1000


def test_run_timing_wall_clock_stops_only_for_terminal_runs():
    t0 = _t0()
    now = t0 + dt.timedelta(hours=1)
    for status in ("succeeded", "failed", "cancelled"):
        events = _timing_events(
            t0,
            dt.timedelta(minutes=1),
            "a",
            "node.started",
            dt.timedelta(minutes=4),
            "a",
            "node.succeeded",
            dt.timedelta(minutes=5),
            "",
            "run." + status,
        )
        got = run_timing.compute_run_timing(Run(status=status, created_at=t0), events, now)
        assert got.wall_ms == 5 * 60 * 1000
        assert got.execution_ms == 3 * 60 * 1000
    for status in ("queued", "running", "waiting"):
        events = _timing_events(
            t0,
            dt.timedelta(minutes=1),
            "a",
            "node.started",
            dt.timedelta(minutes=4),
            "a",
            "node.succeeded",
        )
        got = run_timing.compute_run_timing(Run(status=status, created_at=t0), events, now)
        assert got.wall_ms == 60 * 60 * 1000


def test_run_execution_intervals_known_zero_and_missing():
    t0 = _t0()
    run = Run(
        status="succeeded",
        created_at=t0,
        updated_at=t0 + dt.timedelta(minutes=5),
        nodes={
            "a": NodeRun(
                status="succeeded",
                started_at=t0,
                finished_at=t0 + dt.timedelta(minutes=2),
            )
        },
    )
    intervals, known = run_timing.run_execution_intervals(run, None, t0 + dt.timedelta(hours=1))
    assert known
    assert intervals == [
        RunExecutionInterval(t0, t0 + dt.timedelta(minutes=2))
    ]
    empty = Run(status="succeeded", created_at=t0, updated_at=t0)
    intervals, known = run_timing.run_execution_intervals(empty, None, t0 + dt.timedelta(hours=1))
    assert intervals == [] and not known


def test_run_timing_end_fallbacks():
    base = dt.datetime(2026, 11, 13, 9, 0, 0, tzinfo=dt.UTC)
    now = base + dt.timedelta(hours=1)
    terminal, last, updated = (
        base + dt.timedelta(minutes=10),
        base + dt.timedelta(minutes=20),
        base + dt.timedelta(minutes=30),
    )
    cases = [
        ("open run uses now", "running", terminal, last, updated, now),
        ("terminal event wins", "succeeded", terminal, last, updated, terminal),
        ("falls back to last event", "failed", None, last, updated, last),
        ("falls back to updatedAt", "cancelled", None, None, updated, updated),
        ("falls back to now", "succeeded", None, None, None, now),
    ]
    for name, status, terminal_at, last_event, updated_at, want in cases:
        run = Run(status=status, updated_at=updated_at)
        got = run_timing.run_timing_end(run, terminal_at, last_event, now)
        assert got == want, name


def test_merge_execution_intervals_clips_and_unions():
    base = dt.datetime(2026, 11, 13, 9, 0, 0, tzinfo=dt.UTC)

    def at(m: int) -> dt.datetime:
        return base + dt.timedelta(minutes=m)

    intervals = [
        run_timing._TimingInterval(at(20), at(30)),
        run_timing._TimingInterval(at(-5), at(5)),
        run_timing._TimingInterval(at(25), at(40)),
        run_timing._TimingInterval(at(50), at(70)),
        run_timing._TimingInterval(at(80), at(90)),
    ]
    merged, total, known = run_timing.merge_execution_intervals(intervals, at(0), at(60))
    assert known
    want = [
        RunExecutionInterval(at(0), at(5)),
        RunExecutionInterval(at(20), at(40)),
        RunExecutionInterval(at(50), at(60)),
    ]
    assert merged == want
    assert total == 35 * 60 * 1000


def test_merge_execution_intervals_known_zero():
    base = dt.datetime(2026, 11, 13, 9, 0, 0, tzinfo=dt.UTC)
    merged, total, known = run_timing.merge_execution_intervals(
        [run_timing._TimingInterval(base, base)], None, base + dt.timedelta(minutes=1)
    )
    assert known and total == 0 and merged == []
    _, _, known = run_timing.merge_execution_intervals([], None, base)
    assert not known


def test_terminal_run_status():
    cases = {
        "succeeded": True,
        "failed": True,
        "cancelled": True,
        " failed\n": True,
        "": False,
        "queued": False,
        "running": False,
        "waiting": False,
        "pending": False,
        "Succeeded": False,
        "cancelling": False,
    }
    for status, want in cases.items():
        assert run_eval.terminal_run_status(status) is want, status


def test_run_eval_recommendations_and_scoring():
    recs = [
        RunEvalRecommendation(target="workflow", action="update_node", node_id="n"),
        RunEvalRecommendation(target="agent", action="upsert_gate", target_id="a"),
        RunEvalRecommendation(target="agent", action="remove_gate", target_id="a"),
        RunEvalRecommendation(target="agent", action="append_instructions", target_id="a"),
        RunEvalRecommendation(target="agent", action="append_task_prompt", target_id="a"),
    ]
    for rec in recs:
        assert run_eval.run_eval_recommendation_applyable(rec)
        rec.status = RunEvalRecApplied
        assert not run_eval.run_eval_recommendation_applyable(rec)
    assert run_eval.normalize_run_eval_action("", "") == ""
    assert run_eval.normalize_run_eval_action("", "x.y") == "x.y"
    assert run_eval.normalize_run_eval_action("Agent", "UP") == "agent.up"
    policy = RunEvalPolicy(
        dimensions=[
            RunEvalDimension(id="a", weight=0),
            RunEvalDimension(id="b", weight=2),
        ]
    )
    _, _, err = run_eval.score_run_eval_dimensions(policy, {"a": 1})
    assert err is not None
    _, _, err = run_eval.score_run_eval_dimensions(policy, {"a": 101, "b": 1})
    assert err is not None
    score, clean, err = run_eval.score_run_eval_dimensions(policy, {"a": 90, "b": 60})
    assert err is None and clean == {"a": 90, "b": 60}
    assert score == (90 * 1 + 60 * 2 + 3 // 2) // 3


def test_run_eval_policy_defaults():
    default = run_eval.default_run_eval_policy()
    assert default.enabled and default.threshold == 70 and default.version == 1
    assert [d.id for d in default.dimensions] == [
        "control",
        "latency",
        "tools",
        "tokens",
        "recovery",
        "delivery",
    ]
    assert run_eval.run_eval_policy_is_zero(RunEvalPolicy())
    assert run_eval.effective_run_eval_policy(RunEvalPolicy()).dimensions == default.dimensions
    custom = run_eval.effective_run_eval_policy(RunEvalPolicy(threshold=50))
    assert custom.enabled and custom.threshold == 50 and custom.version == 1
    assert len(custom.dimensions) == 6


def test_run_recovery_helpers():
    err = ValueError("boom")
    wrapped = run_eval.with_run_recovery(err, "missing_node_result")
    assert run_eval.run_recovery_for_error(wrapped) == "missing_node_result"
    assert run_eval.run_recovery_for_error(err) == "none"
    assert run_eval.run_recovery_for_error(None) == "none"

    node = NodeRun(status="failed", error="clear submit_gate_result: EOF")
    assert run_eval.node_run_effective_recovery_state(node) == "missing_node_result"
    assert run_eval.node_run_recovery_kind(node) == "missing_node_result"
    reason, nxt = run_eval.node_run_recovery_summary(node)
    assert reason.startswith("执行器退出前") and nxt
    mismatch = NodeRun(status="failed", error="ORIGIN differs from the frozen clone url")
    assert run_eval.node_run_effective_recovery_state(mismatch) == "repository_snapshot_mismatch"
    assert run_eval.node_run_recovery_kind(mismatch) == "repository_snapshot_mismatch"
    retry = NodeRun(status="waiting_approval", activity="模型轮次用尽，是否重试？")
    assert run_eval.node_run_effective_recovery_state(retry) == "retry_decision_required"
    assert run_eval.node_run_recovery_kind(retry) == ""
    assert run_eval.node_run_awaiting_retry_decision(retry)
    assert not run_eval.node_run_awaiting_retry_decision(NodeRun(status="waiting_approval"))
    assert run_eval.node_run_recovery_summary(NodeRun(status="succeeded")) == ("", "")

    assert run_eval.run_accepts_approval(Run(status="running"))
    assert run_eval.run_accepts_approval(Run(status="waiting"))
    assert not run_eval.run_accepts_approval(Run(status="running", pause_requested=True))
    assert not run_eval.run_accepts_approval(Run(status="running", cancel_requested=True))
    assert not run_eval.run_accepts_approval(Run(status="succeeded"))


def test_space_artifact_validation():
    assert valid_space_artifact_kind("doc")
    assert not valid_space_artifact_kind("bad")
    bad = [
        SpaceArtifact(kind="bad", title="x"),
        SpaceArtifact(kind="doc"),
        SpaceArtifact(kind="doc", title="x" * 121),
        SpaceArtifact(kind="doc", title="x", body="x" * (SpaceArtifactBodyLimit + 1)),
        SpaceArtifact(kind="doc", title="x", url="ftp://x"),
    ]
    for artifact in bad:
        with pytest.raises(DomainError):
            validate_space_artifact(artifact)
    validate_space_artifact(
        SpaceArtifact(kind="doc", title="需求说明", body="ok", url="https://example.com/x")
    )
    validate_space_artifact(SpaceArtifact(kind="prototype", title="原型", url="/preview/1"))