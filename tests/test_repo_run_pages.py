"""Run page query tests."""

from __future__ import annotations

from hhcortex import repo
from hhcortex.domain import constants, models


async def test_query_run_logs_pages_newest_then_older() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(id="run-logs", status="succeeded", nodes={}, log_sequence=250)
        for index in range(1, 251):
            node = "comments" if index <= 120 else "fix"
            run.logs.append(
                models.LogRecord(
                    id="l",
                    sequence=index,
                    body=node,
                    context=models.TelemetryContext(node_id=node),
                )
            )
        await st.runs.put_run(run)
        view = await st.runs.run_view(run.id)
        assert view is not None
        assert view.logs == []

        latest = await st.runs.query_run_logs(
            run.id, "comments", 0, 0, after_set=False, before_set=False, limit=100
        )
        assert latest.has_more is True
        assert len(latest.logs) == 100
        assert latest.logs[0].sequence == 21
        assert latest.logs[99].sequence == 120

        older = await st.runs.query_run_logs(
            run.id,
            "comments",
            0,
            latest.next_before,
            after_set=False,
            before_set=True,
            limit=100,
        )
        assert older.has_more is False
        assert len(older.logs) == 20
        assert older.logs[0].sequence == 1
        assert older.logs[19].sequence == 20

        from_start = await st.runs.query_run_logs(
            run.id, "fix", 0, 0, after_set=True, before_set=False, limit=100
        )
        assert from_start.has_more is True
        assert from_start.logs[0].sequence == 121
        assert len(from_start.logs) == 100
    finally:
        await st.close()


async def test_query_run_telemetry_filters_adapter() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="run-tel",
            status="succeeded",
            nodes={},
            telemetry_sequence=3,
            telemetry=[
                models.TelemetryEvent(
                    sequence=1,
                    node_id="fix",
                    message="live",
                    source=models.TelemetrySource(adapter="anthropic-stream-v1"),
                ),
                models.TelemetryEvent(
                    sequence=2,
                    node_id="fix",
                    message="hook",
                    source=models.TelemetrySource(adapter="codebuddy-hooks-v1"),
                ),
                models.TelemetryEvent(
                    sequence=3,
                    node_id="fix",
                    message="otel",
                    source=models.TelemetrySource(adapter="codebuddy-otel-v1"),
                ),
            ],
        )
        await st.runs.put_run(run)
        for adapter, message in (
            ("live", "live"),
            ("hooks", "hook"),
            ("otel", "otel"),
        ):
            page = await st.runs.query_run_telemetry(
                run.id,
                "fix",
                adapter,
                0,
                0,
                after_set=False,
                before_set=False,
                limit=100,
            )
            assert [item.message for item in page.events] == [message]
    finally:
        await st.close()


def test_adapter_sql_keeps_legacy_hooks_and_otlp_visible() -> None:
    from hhcortex.repo.runs import _adapter_sql_filter

    hooks_clause, hooks_args = _adapter_sql_filter("hooks")
    assert hooks_clause == " AND adapter IN (:adapter_a, :adapter_b)"
    assert len(hooks_args) == 2
    otel_clause, otel_args = _adapter_sql_filter("otel")
    assert otel_clause == " AND adapter IN (:adapter_a, :adapter_b)"
    assert len(otel_args) == 2
    live_clause, live_args = _adapter_sql_filter("live")
    assert live_clause == (
        " AND adapter NOT IN (:adapter_a, :adapter_b, :adapter_c, :adapter_d)"
    )
    assert len(live_args) == 4


async def test_artifact_returns_single_file_without_hydrating_run() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="run-art",
            status="succeeded",
            nodes={},
            artifacts=[
                models.Artifact(
                    id="a1",
                    name="fix-report",
                    path="fix-report.md",
                    content="hello artifact",
                    size=14,
                )
            ],
        )
        await st.runs.put_run(run)
        got = await st.runs.artifact("run-art", "a1")
        assert got is not None
        assert got.content == "hello artifact"
        view = await st.runs.run_view("run-art")
        assert view is not None
        assert not view.artifacts or view.artifacts[0].content == ""
    finally:
        await st.close()


async def test_dump_run_logs_walks_pages_in_order() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(id="run-dump-all", status="succeeded", nodes={}, log_sequence=250)
        for index in range(1, 251):
            run.logs.append(
                models.LogRecord(
                    sequence=index,
                    body="line",
                    context=models.TelemetryContext(node_id="fix"),
                )
            )
        await st.runs.put_run(run)
        got = await st.runs.dump_run_logs("run-dump-all", "")
        assert len(got) == 250
        assert got[0].sequence == 1
        assert got[249].sequence == 250
    finally:
        await st.close()


async def test_run_summaries_keep_snapshot_name_only() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="run-snap-name",
            workflow_id="sop-sandbox",
            status="succeeded",
            workflow_snapshot=models.WorkflowDefinition(
                id="sop-sandbox",
                name="Issue修复·沙箱",
                nodes=[
                    models.WorkflowNode(
                        id="comments", name="评论", script="echo secret"
                    )
                ],
            ),
            nodes={
                "comments": models.NodeRun(
                    node_id="comments", status="succeeded", output="big"
                )
            },
        )
        await st.runs.put_run(run)
        summaries = await st.runs.run_summaries()
        assert summaries is not None
        summary = next(item for item in summaries if item.id == run.id)
        assert summary.workflow_snapshot.id == "sop-sandbox"
        assert summary.workflow_snapshot.name == "Issue修复·沙箱"
        assert summary.workflow_snapshot.nodes == []
        assert summary.nodes["comments"].output == ""
    finally:
        await st.close()


async def test_run_view_keeps_undelivered_changes_warning() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="run-undelivered",
            status="succeeded",
            nodes={},
            events=[
                models.RunEvent(id="e1", node_id="implement", type="node.succeeded"),
                models.RunEvent(
                    id="e2",
                    node_id="deliver",
                    type=constants.RunEventUndeliveredChanges,
                    message="代码改动没有推送到远端仓库",
                ),
                models.RunEvent(id="e3", type="run.succeeded"),
            ],
        )
        await st.runs.put_run(run)
        view = await st.runs.run_view(run.id)
        assert view is not None
        assert len(view.events) == 1
        assert view.events[0].type == constants.RunEventUndeliveredChanges
        assert view.events[0].node_id == "deliver"
    finally:
        await st.close()