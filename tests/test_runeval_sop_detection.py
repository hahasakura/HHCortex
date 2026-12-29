"""SOP trace detection tests."""

from __future__ import annotations

from hhcortex import locale
from hhcortex.domain import models
from hhcortex.runeval import (
    parse_sop_trace_result,
    sop_trace_candidates,
)


def test_sop_trace_avoids_double_counting_and_ungrounded_findings():
    ok = True
    failed = False
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            nodes=[
                models.WorkflowNode(id="node", name="查询", agent_id="role")
            ]
        ),
        nodes={"node": models.NodeRun(attempt=2)},
    )

    def event(phase: str, call_id: str, success: bool | None):
        return models.TelemetryEvent(
            node_id="node",
            phase=phase,
            tool=models.ToolObservation(
                name="query", call_id=call_id, success=success
            ),
        )

    candidates = sop_trace_candidates(
        run,
        [
            event("finish", "3", ok),
            event("start", "3", None),
            event("finish", "2", failed),
            event("finish", "2", failed),
            event("start", "2", None),
            event("finish", "1", ok),
            event("start", "1", None),
        ],
    )
    assert len(candidates) == 3
    assert "调用 3 次，失败 1 次" in candidates[1].detail
    result = parse_sop_trace_result(
        locale.CHINESE,
        '{"findings":[{"index":1},{"index":1},{"index":99},{}]}',
        candidates,
    )
    assert not result.passed
    assert len(result.findings) == 1
    assert result.findings[0].dimension == "工具调用失败"