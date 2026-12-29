"""The analytics and MR-delivery assertions belong to the analytics and delivery test modules."""

from __future__ import annotations

import datetime as dt

from hhcortex import repo
from hhcortex.domain import constants, models


def _at() -> dt.datetime:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
    return now - dt.timedelta(hours=1)


async def _workspace(prefix: str, suffix: str) -> models.Run:
    return models.Run(
        id=prefix + "-" + suffix,
        kind=constants.RunKindWorkspace,
        workflow_id=constants.ConversationWorkspaceWorkflowID,
        status="waiting",
        input="对话改代码：" + suffix,
        created_at=_at(),
        workflow_snapshot=models.WorkflowDefinition(
            id=constants.ConversationWorkspaceWorkflowID, name="对话工作区"
        ),
        execution_context=models.TelemetryContext(
            project_id=prefix, responsible_user_id=7
        ),
        nodes={},
    )


async def test_conversation_workspace_link_and_usage() -> None:
    st = await repo.open_test()
    try:
        prefix = "conv-ws-test"
        sop = models.Run(
            id=prefix + "-run",
            workflow_id="wf",
            status="succeeded",
            created_at=_at(),
            workflow_snapshot=models.WorkflowDefinition(id="wf", name="LOOP"),
            execution_context=models.TelemetryContext(project_id=prefix),
            usage=models.TokenUsage(
                total_tokens=1000, input_tokens=900, output_tokens=100
            ),
            nodes={},
        )
        linked = await _workspace(prefix, "linked")
        await st.runs.put_run(sop)
        for run in (
            linked,
            await _workspace(prefix, "review"),
            await _workspace(prefix, "idle"),
        ):
            await st.runs.put_run(run)

        linked_id = prefix + "-linked"
        stale = await st.runs.run_state(linked_id)
        assert stale is not None

        assert await st.runs.link_conversation_run_issue(linked_id, prefix + "-conv")
        # A linked workspace keeps its requirement.
        assert not await st.runs.link_conversation_run_issue(linked_id, prefix + "-sop")
        assert not await st.runs.link_conversation_run_issue(linked_id, " ")
        # A LOOP run is never relinked, and a missing run reports nothing.
        assert not await st.runs.link_conversation_run_issue(sop.id, prefix + "-conv")
        assert not await st.runs.link_conversation_run_issue(
            prefix + "-missing", prefix + "-conv"
        )

        await st.runs.add_conversation_run_usage(
            linked_id,
            "claude-sonnet-4",
            models.TokenUsage(input_tokens=200, output_tokens=40, total_tokens=240),
        )
        await st.runs.add_conversation_run_usage(
            linked_id,
            "claude-sonnet-4",
            models.TokenUsage(input_tokens=50, output_tokens=10, total_tokens=60),
        )
        await st.runs.add_conversation_run_usage(
            prefix + "-review",
            "unpriced-model",
            models.TokenUsage(input_tokens=40, output_tokens=10, total_tokens=50),
        )
        await st.runs.add_conversation_run_usage(
            prefix + "-idle", "claude-sonnet-4", models.TokenUsage()
        )
        await st.runs.add_conversation_run_usage(
            sop.id, "claude-sonnet-4", models.TokenUsage(total_tokens=999)
        )
        unchanged = await st.runs.run_state(sop.id)
        assert unchanged is not None
        assert unchanged.usage.total_tokens == 1000

        # An engine write from a copy read before the conversation updates keeps them.
        stale.workspace_editor_id = 9
        await st.runs.put_run(stale)
        got = await st.runs.run_state(linked_id)
        assert got is not None
        assert got.execution_context.issue_id == prefix + "-conv"
        assert got.usage.total_tokens == 300
        assert got.usage.cost_status == "estimated"
        assert got.usage.cost_usd > 0

        review = await st.runs.run_state(prefix + "-review")
        assert review is not None
        assert review.usage.cost_status == "unknown"
        assert review.usage.total_tokens == 50
        idle = await st.runs.run_state(prefix + "-idle")
        assert idle is not None
        assert idle.usage.total_tokens == 0
    finally:
        await st.close()


async def test_conversation_workspace_runs_block_shared_checkout() -> None:
    st = await repo.open_test()
    try:
        owner = await _workspace("conv-ws-busy", "owner")
        owner.status = "running"
        owner.execution_context.workspace_run_id = ""
        await st.runs.put_run(owner)
        sop = models.Run(
            id="conv-ws-busy-sop",
            workflow_id="wf",
            status="queued",
            created_at=_at(),
            execution_context=models.TelemetryContext(
                project_id="conv-ws-busy", workspace_run_id=owner.id
            ),
            nodes={},
        )
        await st.runs.put_run(sop)
        assert await st.runs.has_workspace_sop_runs(
            owner.id, ["running", "queued", "waiting"]
        )
        assert not await st.runs.has_workspace_sop_runs("conv-ws-busy-other")
    finally:
        await st.close()