"""Runeval facts, helper and repeat tracking tests."""

from __future__ import annotations

import datetime as dt
import json

from hhcortex import locale
from hhcortex.domain import models
from hhcortex.domain.run_eval import run_eval_recommendation_applyable
from hhcortex.runeval import (
    RunevalError,
    append_unique,
    build_facts,
    build_prompt,
    bump_error,
    bump_tool_repeat,
    clip,
    elapsed_ms,
    extract_json_object,
    normalize_recommendation,
    ordered_node_ids,
    parse_model_result,
    ranked_errors,
    ranked_tools,
)


def test_append_unique():
    cases = [
        ("nil list", None, "a", ["a"]),
        ("empty list", [], "a", ["a"]),
        ("already present", ["a", "b"], "b", ["a", "b"]),
        ("appended at end", ["a", "b"], "c", ["a", "b", "c"]),
        ("empty value appended once", ["a"], "", ["a", ""]),
        ("empty value already present", ["", "a"], "", ["", "a"]),
        ("case sensitive", ["A"], "a", ["A", "a"]),
    ]
    for _name, values, value, want in cases:
        assert append_unique(values, value) == want


def test_elapsed_ms():
    start = dt.datetime(2026, 9, 16, 1, 0, 0, tzinfo=dt.UTC)
    assert elapsed_ms(None, start) == 0
    assert elapsed_ms(start, start + dt.timedelta(milliseconds=1500)) == 1500
    assert elapsed_ms(start, start - dt.timedelta(minutes=1)) == 0
    open_start = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=2)
    assert elapsed_ms(open_start, None) >= 2000
    future_start = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    assert elapsed_ms(future_start, None) == 0


def test_ordered_node_ids_keeps_snapshot_order_then_runtime_extras():
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            nodes=[models.WorkflowNode(id="b"), models.WorkflowNode(id="a")]
        ),
        nodes={
            "a": models.NodeRun(node_id="a"),
            "extra": models.NodeRun(node_id="extra"),
        },
    )
    assert ordered_node_ids(run) == ["b", "a", "extra"]
    assert ordered_node_ids(models.Run()) == []


def test_build_facts_durations_use_elapsed_ms():
    start = dt.datetime(2026, 9, 16, 1, 0, 0, tzinfo=dt.UTC)
    run = models.Run(
        created_at=start,
        updated_at=start - dt.timedelta(seconds=1),
        workflow_snapshot=models.WorkflowDefinition(
            nodes=[
                models.WorkflowNode(id="a"),
                models.WorkflowNode(id="b"),
                models.WorkflowNode(id="c"),
            ]
        ),
        nodes={
            "a": models.NodeRun(
                started_at=start, finished_at=start + dt.timedelta(seconds=3)
            ),
            "b": models.NodeRun(
                started_at=start, finished_at=start + dt.timedelta(seconds=2)
            ),
            "c": models.NodeRun(),
        },
    )
    facts = build_facts(run, models.RunEvalCatalog())
    assert facts.wall_duration_ms == 0
    assert facts.exec_duration_ms == 5000
    assert len(facts.nodes) == 3
    assert facts.nodes[0].duration_ms == 3000
    assert facts.nodes[2].duration_ms == 0


def test_build_facts_detects_rework_and_tool_storm():
    start = dt.datetime(2026, 9, 16, 1, 0, 0, tzinfo=dt.UTC)
    run = models.Run(
        id="run-1",
        workflow_id="wf-fix",
        status="succeeded",
        input="fix login",
        created_at=start,
        updated_at=start + dt.timedelta(minutes=20),
        usage=models.TokenUsage(
            total_tokens=9000, input_tokens=7000, cache_read_tokens=100
        ),
        tool_calls=12,
        workflow_snapshot=models.WorkflowDefinition(
            id="wf-fix",
            name="Issue fix",
            nodes=[
                models.WorkflowNode(
                    id="fix",
                    name="修复",
                    type="agent",
                    agent_id="fixer",
                    max_attempts=1,
                    max_reworks=0,
                ),
                models.WorkflowNode(
                    id="verify",
                    name="验证",
                    type="script",
                    max_attempts=1,
                ),
            ],
        ),
        nodes={
            "fix": models.NodeRun(
                node_id="fix",
                status="succeeded",
                attempt=3,
                rework_count=2,
                tool_calls=10,
                started_at=start,
                finished_at=start + dt.timedelta(minutes=12),
                error="same boom",
                usage=models.TokenUsage(total_tokens=8000),
            ),
            "verify": models.NodeRun(
                node_id="verify",
                status="succeeded",
                attempt=1,
                started_at=start + dt.timedelta(minutes=12),
                finished_at=start + dt.timedelta(minutes=13),
            ),
        },
        events=[
            models.RunEvent(type="reject", node_id="fix", message="verify failed"),
            models.RunEvent(type="retry", node_id="fix", message="retry"),
        ],
        artifacts=[models.Artifact(node_id="fix", name="fix-report.md")],
        telemetry=[
            models.TelemetryEvent(
                sequence=1,
                node_id="fix",
                category="lifecycle",
                name="node.start",
                phase="start",
            ),
            models.TelemetryEvent(
                sequence=2,
                node_id="fix",
                category="lifecycle",
                name="node.start",
                phase="start",
            ),
            models.TelemetryEvent(
                sequence=3,
                node_id="fix",
                category="tool",
                name="Read",
                phase="start",
                tool=models.ToolObservation(name="Read"),
            ),
            models.TelemetryEvent(
                sequence=4,
                node_id="fix",
                category="tool",
                name="Read",
                phase="finish",
                tool=models.ToolObservation(name="Read"),
                error=models.ErrorObservation(message="not found"),
            ),
            models.TelemetryEvent(
                sequence=5,
                node_id="fix",
                category="tool",
                name="Read",
                phase="finish",
                tool=models.ToolObservation(name="Read"),
                error=models.ErrorObservation(message="not found"),
            ),
            models.TelemetryEvent(
                sequence=6,
                node_id="fix",
                category="tool",
                name="Read",
                phase="finish",
                tool=models.ToolObservation(name="Read"),
                error=models.ErrorObservation(message="not found"),
            ),
            models.TelemetryEvent(
                sequence=7,
                node_id="fix",
                category="error",
                message="same boom",
            ),
            models.TelemetryEvent(
                sequence=8,
                node_id="verify",
                category="verification",
                name="gate.fail",
                phase="finish",
            ),
            models.TelemetryEvent(
                sequence=9,
                category="reasoning",
                name="delta",
                phase="progress",
                message="should skip",
            ),
        ],
    )
    facts = build_facts(run, models.RunEvalCatalog())
    assert facts.exec_duration_ms >= 12 * 60 * 1000
    assert len(facts.nodes) == 2
    assert facts.nodes[0].rework_count == 2
    assert facts.nodes[0].lifecycle == 2
    assert len(facts.tool_repeats) > 0
    assert facts.tool_repeats[0].failed >= 3
    assert len(facts.ping_pong) > 0
    assert all(ev.category != "reasoning" for ev in facts.digest)
    assert len(facts.digest) >= 6


def test_parse_model_result_scores_by_weight():
    raw = """{
      "score": 96.75,
      "summary": "返工过多，建议提高 maxAttempts 并收紧门禁。",
      "dimensions": {"control":40,"latency":80,"tools":50,"tokens":70,"recovery":30,"delivery":90},
      "findings":[{"severity":"error","dimension":"control","nodeId":"fix","message":"返工 2 次"}],
      "recommendations":[{"title":"提高重试","target":"workflow","action":"update_node","nodeId":"fix","set":{"maxAttempts":3}}]
    }"""
    got = parse_model_result(raw, models.RunEvalPolicy())
    assert got.score == 59
    assert not got.passed
    assert len(got.recommendations) == 1
    assert run_eval_recommendation_applyable(got.recommendations[0])


def test_apply_recommendation_updates_agent_gate_and_workflow_attempts():
    from hhcortex.runeval import apply_recommendation

    wf = models.WorkflowDefinition(
        id="wf", nodes=[models.WorkflowNode(id="fix", max_attempts=1)]
    )
    apply_recommendation(
        models.RunEvalRecommendation(
            target="workflow",
            action="update_node",
            node_id="fix",
            set={"maxAttempts": 3},
        ),
        wf,
        None,
    )
    assert wf.nodes[0].max_attempts == 3
    agent = models.AgentDefinition(
        id="fixer",
        prompt="修 bug",
        verification=[
            models.VerificationGate(
                id="exists",
                name="文件存在",
                commands=["test -f a"],
            )
        ],
    )
    apply_recommendation(
        models.RunEvalRecommendation(
            target="agent",
            action="upsert_gate",
            target_id="fixer",
            gate=models.VerificationGate(
                id="exists",
                name="增量测试",
                commands=["go test ./..."],
                required=True,
                on_failure="reject",
            ),
        ),
        None,
        agent,
    )
    got = agent.verification[0]
    assert got.name == "增量测试"
    assert got.on_failure == "reject"
    apply_recommendation(
        models.RunEvalRecommendation(
            target="agent",
            action="append_instructions",
            text="不要空转 Read",
        ),
        None,
        agent,
    )
    assert agent.prompt != "修 bug"


def test_bump_tool_repeat_picks_tool_name():
    bag: dict[str, models.RunEvalToolRepeat] = {}
    bump_tool_repeat(
        bag,
        models.TelemetryEvent(
            node_id="n1",
            name="event-name",
            tool=models.ToolObservation(name="Bash"),
        ),
    )
    bump_tool_repeat(
        bag,
        models.TelemetryEvent(
            node_id="n1", name="Read", tool=models.ToolObservation()
        ),
    )
    bump_tool_repeat(bag, models.TelemetryEvent(node_id="n1"))
    for name in ("Bash", "Read", "tool"):
        item = bag["n1\x00" + name]
        assert item.node_id == "n1"
        assert item.tool == name
        assert item.count == 1
        assert item.failed == 0
    assert len(bag) == 3


def test_bump_tool_repeat_counts_phases_and_failures():
    bag: dict[str, models.RunEvalToolRepeat] = {}
    tool = models.ToolObservation(name="Bash")
    events = [
        models.TelemetryEvent(node_id="n1", tool=tool),
        models.TelemetryEvent(node_id="n1", tool=tool, phase="start"),
        models.TelemetryEvent(node_id="n1", tool=tool, phase="progress"),
        models.TelemetryEvent(node_id="n1", tool=tool, phase="finish"),
        models.TelemetryEvent(node_id="n1", tool=tool, phase="error"),
        models.TelemetryEvent(node_id="n1", tool=tool, phase="finish", level="error"),
        models.TelemetryEvent(
            node_id="n1",
            tool=tool,
            phase="progress",
            error=models.ErrorObservation(message="boom"),
        ),
        models.TelemetryEvent(node_id="n2", tool=tool, phase="start"),
    ]
    for event in events:
        bump_tool_repeat(bag, event)
    n1 = bag["n1\x00Bash"]
    assert n1.count == 4
    assert n1.failed == 3
    n2 = bag["n2\x00Bash"]
    assert n2.node_id == "n2"
    assert n2.count == 1
    assert n2.failed == 0


def test_prompt_parsing_catalog_and_helpers():
    system, user = build_prompt(
        models.RunEvalPolicy(), models.RunEvalFacts(run_id="r")
    )
    assert "recommendations" in system
    assert '"runId":"r"' in user
    for raw in (
        "",
        "none",
        "```json\n{}\n```",
        '{"summary":""}',
        '{"summary":"x","dimensions":{}}',
    ):
        try:
            parse_model_result(raw, models.RunEvalPolicy())
        except RunevalError:
            pass
        else:
            raise AssertionError(f"accepted invalid result {raw!r}")
    rec = normalize_recommendation(
        models.RunEvalRecommendation(action="append_instructions"), 2
    )
    assert rec.id == "rec-3"
    assert rec.status == "pending"
    rec = normalize_recommendation(
        models.RunEvalRecommendation(
            action="upsert_gate", gate=models.VerificationGate(id="g")
        ),
        0,
    )
    assert rec.target == "workflow"
    assert extract_json_object('prefix {"a":1} suffix') == '{"a":1}'
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            id="wf",
            generic=True,
            nodes=[
                models.WorkflowNode(id="a", agent_id="agent"),
                models.WorkflowNode(id="b", agent_id="agent"),
                models.WorkflowNode(id="c", agent_id="missing"),
            ],
        )
    )

    def resolve(agent_id: str):
        if agent_id == "missing":
            return models.AgentDefinition(), False
        return (
            models.AgentDefinition(id=agent_id, name="A", prompt="x" * 500),
            True,
        )

    from hhcortex.runeval import build_catalog, clone_id

    catalog = build_catalog(run, resolve)
    assert len(catalog.nodes) == 3
    assert len(catalog.agents) == 1
    assert clone_id(" wf ", "") == "wf-copy"
    assert clone_id("wf", "p") == "wf-p"


def test_rank_and_clip_helpers():
    tools: dict[str, models.RunEvalToolRepeat] = {}
    errors: dict[str, models.RunEvalErrorFact] = {}
    for i in range(15):
        tools[chr(ord("a") + i)] = models.RunEvalToolRepeat(
            tool="x", count=i, failed=i % 3
        )
        bump_error(errors, "n", " 错 " * (i + 1))
    tools["skip"] = models.RunEvalToolRepeat(count=1)
    assert len(ranked_tools(tools)) <= 12
    assert len(ranked_errors(errors)) <= 12
    assert len(append_unique(["a"], "a")) == 1
    assert clip("你好世界", 2) == "你好…"


def test_build_english_prompt_localizes_default_dimensions_and_keeps_run_facts():
    import copy

    policy = models.RunEvalPolicy(
        enabled=True,
        version=1,
        threshold=83,
        dimensions=[
            models.RunEvalDimension(
                id=d.id, name=d.name, question=d.question, weight=d.weight
            )
            for d in __import__(
                "hhcortex.domain.run_eval", fromlist=["default_run_eval_policy"]
            ).default_run_eval_policy().dimensions
        ],
    )
    control_question = policy.dimensions[0].question
    policy.dimensions[1].name = "审批等待时间"
    policy.dimensions[2].question = "重复工具调用是否交付了可验证的文件？"
    policy.dimensions.append(
        models.RunEvalDimension(
            id="handoff",
            name="交班复核",
            weight=5,
            question=control_question,
        )
    )
    saved_dimensions = copy.deepcopy(policy.dimensions)
    facts = models.RunEvalFacts(
        run_id="qa-run-17",
        workflow_id="release-handoff",
        workflow_name="发布交接",
        status="failed",
        input='检查「审批门禁」\n请保留 "error code" 原样。',
        nodes=[
            models.RunEvalNodeFact(
                node_id="approve", name="人工验收", status="failed"
            )
        ],
        digest=[
            models.RunEvalDigestEvent(
                sequence=4, node_id="approve", message="需要补充验收截图"
            )
        ],
    )
    system, user = build_prompt(policy, facts, locale.ENGLISH)
    for want in (
        "Write the findings, summary and recommendations in English. Return a single JSON object",
        "The passing threshold is 83.",
        "- control (Control flow, weight 25): Did nodes loop or repeat rework?",
        "- latency (审批等待时间, weight 20): Did one node use most of the time?",
        "- tools (Tool efficiency, weight 20): 重复工具调用是否交付了可验证的文件？",
        "- handoff (交班复核, weight 5): " + control_question,
    ):
        assert want in system
    assert policy.dimensions == saved_dimensions
    lines = system.split("\n", 2)
    assert len(lines) >= 2
    example = json.loads(lines[1])
    assert len(example["dimensions"]) == len(policy.dimensions)
    for dim in policy.dimensions:
        assert dim.id in example["dimensions"]
    prefix = "Evaluate this LOOP run. facts="
    assert user.startswith(prefix)
    raw_facts = user[len(prefix) :]
    sent_facts = models.RunEvalFacts.from_wire(json.loads(raw_facts))
    assert sent_facts == facts