"""Core analytics, pricing, token usage and delivery tests."""

from __future__ import annotations

import copy
import datetime as dt

import pytest
from test_repo_analytics_support import (
    has_test_mysql,
    make_repo,
    make_store,
    utc,
    write_issue_raw,
)

from hhcortex.domain import models
from hhcortex.domain.token_pricing import AnalyticsUSDToCNY
from hhcortex.repo.analytics import analytics_priced_run, usage_cost_known


async def test_analytics_scopes_runs_and_computes_operational_metrics() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        wf = models.WorkflowDefinition(
            id="delivery",
            name="Delivery",
            nodes=[
                models.WorkflowNode(
                    id="build",
                    name="Build",
                    agent_id="developer",
                    executor_id="mock",
                )
            ],
        )
        await st.runs.put_run(
            models.Run(
                id="good",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(project_id="alpha"),
                nodes={
                    "build": models.NodeRun(
                        node_id="build",
                        status="succeeded",
                        rework_count=1,
                        model="deepseek",
                        usage=models.TokenUsage(
                            total_tokens=20, cost_usd=0.02
                        ),
                        started_at=now,
                        finished_at=now + dt.timedelta(seconds=1),
                    )
                },
                usage=models.TokenUsage(total_tokens=20, cost_usd=0.02),
                tool_calls=3,
                artifacts=[models.Artifact(id="a")],
                telemetry_sequence=1,
                telemetry=[
                    models.TelemetryEvent(
                        sequence=1,
                        source=models.TelemetrySource(adapter="codebuddy"),
                    )
                ],
                log_sequence=1,
                logs=[models.LogRecord(sequence=1, level="info")],
                created_at=now,
                updated_at=now + dt.timedelta(seconds=2),
            )
        )
        await st.runs.put_run(
            models.Run(
                id="bad",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="failed",
                execution_context=models.TelemetryContext(project_id="alpha"),
                nodes={
                    "build": models.NodeRun(
                        node_id="build",
                        status="failed",
                        error="tests failed\nfull detail",
                    )
                },
                created_at=now,
                updated_at=now + dt.timedelta(seconds=4),
            )
        )
        await st.runs.put_run(
            models.Run(
                id="other",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(project_id="beta"),
                nodes={},
                created_at=now,
                updated_at=now + dt.timedelta(seconds=1),
            )
        )
        got = await repo.analytics(models.AnalyticsFilter(project_id="alpha"))
        assert got.summary.total_runs == 2
        assert got.summary.succeeded_runs == 1
        assert got.summary.failed_runs == 1
        assert got.summary.completion_rate == 50
        assert got.summary.reworked_runs == 1
        assert got.summary.total_reworks == 1
        assert got.summary.p95_duration_ms >= got.summary.p50_duration_ms
        assert got.coverage.runs_with_telemetry == 1
        assert got.coverage.adapter_events["codebuddy"] == 1
        assert len(got.failures) == 1
        assert got.failures[0].code == "tests failed"
        alpha = await st.runs.workflow_metrics_for("alpha")
        delivery = next(
            (item for item in alpha if item.workflow_id == wf.id),
            models.WorkflowMetrics(),
        )
        assert delivery.total_runs == 2
        assert delivery.succeeded_runs == 1
        assert delivery.failed_runs == 1
    finally:
        await st.close()


async def test_analytics_keeps_failures_from_retried_attempts() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        start = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        workflow = models.WorkflowDefinition(
            id="delivery",
            nodes=[models.WorkflowNode(id="test", type="script")],
        )
        fixtures = [
            (
                "recovered",
                "alpha",
                "succeeded",
                "",
                [
                    models.RunEvent(
                        node_id="test",
                        type="node.retry",
                        message="执行失败，准备重试：tests timed out",
                        timestamp=start,
                    ),
                    models.RunEvent(
                        node_id="test",
                        type="node.failed",
                        message="assertion failed",
                        timestamp=start + dt.timedelta(seconds=1),
                    ),
                    models.RunEvent(
                        node_id="test",
                        type="node.succeeded",
                        timestamp=start + dt.timedelta(seconds=3),
                    ),
                ],
            ),
            (
                "failed",
                "alpha",
                "failed",
                "assertion failed",
                [
                    models.RunEvent(
                        node_id="test",
                        type="node.failed",
                        message="assertion failed",
                        timestamp=start + dt.timedelta(seconds=3),
                    )
                ],
            ),
            ("legacy", "alpha", "failed", "legacy failure", None),
            (
                "outside",
                "beta",
                "succeeded",
                "",
                [
                    models.RunEvent(
                        node_id="test",
                        type="node.failed",
                        message="outside project",
                        timestamp=start,
                    )
                ],
            ),
        ]
        for run_id, project, status, message, events in fixtures:
            await st.runs.put_run(
                models.Run(
                    id=run_id,
                    workflow_id=workflow.id,
                    workflow_snapshot=workflow,
                    status=status,
                    execution_context=models.TelemetryContext(
                        project_id=project
                    ),
                    created_at=start,
                    updated_at=start + dt.timedelta(seconds=3),
                    events=events or [],
                    nodes={
                        "test": models.NodeRun(
                            node_id="test",
                            status=status,
                            error=message,
                            started_at=start + dt.timedelta(seconds=2),
                            finished_at=start + dt.timedelta(seconds=3),
                        )
                    },
                )
            )
        got = await repo.analytics(models.AnalyticsFilter(project_id="alpha"))
        assert got.summary.succeeded_runs == 1
        assert got.summary.failed_runs == 2
        assert len(got.failures) == 3
        assert got.failures[0].code == "assertion failed"
        assert got.failures[0].count == 2
        assert got.failures[1].code == "legacy failure"
        assert got.failures[1].count == 1
        assert got.failures[2].code == "tests timed out"
        assert got.failures[2].count == 1
    finally:
        await st.close()


async def test_analytics_workflow_versions_exclude_prepublication_runs() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        await st.catalog.put_workflow(
            models.WorkflowDefinition(
                id="trial-sop",
                name="Trial SOP",
                project_id="alpha",
                status="draft",
            )
        )
        draft = await st.catalog.workflow("trial-sop")
        assert draft is not None
        published = await st.catalog.publish_workflow(draft.id)
        legacy = copy.deepcopy(published)
        legacy.published_revision = 0
        archived = copy.deepcopy(draft)
        archived.status = "archived"
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        for run_id, status, snapshot in [
            ("failed-trial", "failed", draft),
            ("archived-trial", "failed", archived),
            ("published-v1", "succeeded", published),
            ("legacy-published-v1", "succeeded", legacy),
        ]:
            await st.runs.put_run(
                models.Run(
                    id=run_id,
                    workflow_id=draft.id,
                    workflow_snapshot=copy.deepcopy(snapshot),
                    status=status,
                    execution_context=models.TelemetryContext(
                        project_id=draft.project_id
                    ),
                    created_at=now,
                    updated_at=now + dt.timedelta(seconds=1),
                )
            )
        for scope in ["", "overview"]:
            got = await repo.analytics(
                models.AnalyticsFilter(
                    project_id=draft.project_id,
                    workflow_id=draft.id,
                    scope=scope,
                )
            )
            assert got.summary.total_runs == 4, scope
            assert got.summary.failed_runs == 2, scope
            assert len(got.workflow_versions) == 1, scope
            v1 = got.workflow_versions[0]
            assert (
                v1.version,
                v1.runs,
                v1.succeeded,
                v1.failed,
                v1.success_rate,
            ) == (1, 2, 2, 0, 100), scope
    finally:
        await st.close()


async def test_analytics_builds_loop_demo_metrics_and_trace_chain() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = utc(2026, 9, 20, 8)
        await st.issues.put_issue(
            models.Issue(
                id="tapd-1001",
                project_id="alpha",
                source="tapd",
                title="Loop demo",
                external_ref=models.ExternalRef(
                    source="tapd",
                    external_id="1001",
                    external_url="https://tapd.example/story/1001",
                ),
            )
        )
        wf = models.WorkflowDefinition(
            id="loop-demo",
            name="Loop Demo",
            nodes=[models.WorkflowNode(id="work", name="Work")],
        )
        await st.runs.put_run(
            models.Run(
                id="run-manual",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(
                    project_id="alpha",
                    issue_id="tapd-1001",
                    task_id="task-1",
                    trace_id="trace-1",
                ),
                nodes={
                    "work": models.NodeRun(
                        node_id="work",
                        status="succeeded",
                        started_at=now,
                        finished_at=now + dt.timedelta(minutes=1),
                    )
                },
                usage=models.TokenUsage(
                    total_tokens=200, cost_usd=0.2, cost_status="reported"
                ),
                tool_calls=2,
                events=[
                    models.RunEvent(
                        id="pause-1",
                        run_id="run-manual",
                        type="run.paused",
                        timestamp=now + dt.timedelta(seconds=10),
                    ),
                    models.RunEvent(
                        id="resume-1",
                        run_id="run-manual",
                        type="run.resumed",
                        timestamp=now + dt.timedelta(seconds=20),
                    ),
                    models.RunEvent(
                        id="decision-1",
                        run_id="run-manual",
                        node_id="work",
                        type="gate.approved",
                        timestamp=now + dt.timedelta(seconds=30),
                    ),
                ],
                telemetry_sequence=2,
                telemetry=[
                    models.TelemetryEvent(
                        id="tool-1",
                        run_id="run-manual",
                        node_id="work",
                        sequence=1,
                        category="tool",
                        name="tool.call",
                        phase="finish",
                        tool=models.ToolObservation(success=True),
                    ),
                    models.TelemetryEvent(
                        id="tool-2",
                        run_id="run-manual",
                        node_id="work",
                        sequence=2,
                        category="tool",
                        name="tool.call",
                        phase="finish",
                        tool=models.ToolObservation(success=False),
                    ),
                ],
                created_at=now,
                updated_at=now + dt.timedelta(minutes=1),
            )
        )
        await st.runs.put_run(
            models.Run(
                id="run-auto",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(
                    project_id="alpha",
                    issue_id="tapd-1001",
                    task_id="task-2",
                    trace_id="trace-2",
                ),
                nodes={
                    "work": models.NodeRun(
                        node_id="work",
                        status="succeeded",
                        started_at=now + dt.timedelta(hours=1),
                        finished_at=now + dt.timedelta(hours=1, minutes=1),
                    )
                },
                usage=models.TokenUsage(total_tokens=100),
                created_at=now + dt.timedelta(hours=1),
                updated_at=now + dt.timedelta(hours=1, minutes=1),
            )
        )
        got = await repo.analytics(
            models.AnalyticsFilter(project_id="alpha", scope="overview")
        )
        assert got.demo.average_tokens_per_run == 150
        assert got.demo.tool_calls_observed == 2
        assert got.demo.tool_calls_succeeded == 1
        assert got.demo.tool_calls_failed == 1
        assert got.demo.tool_success_rate == 50
        assert got.demo.human_interventions == 1
        assert got.demo.average_human_interventions == 0.5
        assert got.demo.automated_succeeded_runs == 1
        assert got.demo.automation_rate == 50
        assert len(got.run_traces) == 2
        manual = got.run_traces[1]
        assert manual.external_id == "1001"
        assert manual.issue_source == "tapd"
        assert manual.workflow_task_id == "task-1"
        assert manual.run_id == "run-manual"
        assert manual.trace_id == "trace-1"
        assert manual.human_interventions == 1
        assert manual.tool_calls_failed == 1
    finally:
        await st.close()


async def test_requirement_analytics_includes_unbound_platform_and_manual_tapd_link() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        start = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1)
        workflow = models.WorkflowDefinition(
            id="requirement-analytics",
            name="Requirement",
            nodes=[
                models.WorkflowNode(
                    id="build", name="Build", metric_stage="development"
                )
            ],
        )
        issues = [
            models.Issue(
                id="platform-unbound",
                project_id="platform",
                source="local",
                kind="requirement",
                title="Unbound",
            ),
            models.Issue(
                id="platform-bound",
                project_id="platform",
                source="local",
                kind="requirement",
                title="Bound",
                tapd_id="1001",
            ),
            models.Issue(
                id="tapd-1001",
                project_id="platform",
                source="tapd",
                kind="requirement",
                title="Synced",
                external_ref=models.ExternalRef(
                    source="tapd", external_id="1001"
                ),
            ),
            models.Issue(
                id="gongfeng-issue",
                project_id="platform",
                source="gongfeng",
                kind="issue",
                title="Bug",
            ),
        ]
        for issue in issues:
            await st.issues.put_issue(issue)
        for index, issue in enumerate(issues):
            await st.runs.put_run(
                models.Run(
                    id="run-" + issue.id,
                    workflow_id=workflow.id,
                    workflow_snapshot=workflow,
                    status="succeeded",
                    execution_context=models.TelemetryContext(
                        project_id="platform", issue_id=issue.id
                    ),
                    nodes={
                        "build": models.NodeRun(
                            node_id="build",
                            started_at=start + dt.timedelta(minutes=index),
                            finished_at=start + dt.timedelta(minutes=index + 1),
                        )
                    },
                    usage=models.TokenUsage(total_tokens=100),
                    created_at=start + dt.timedelta(minutes=index),
                    updated_at=start + dt.timedelta(minutes=index + 1),
                )
            )
        got = await repo.analytics(
            models.AnalyticsFilter(
                project_id="platform", requirements_only=True
            )
        )
        assert got.summary.total_runs == 3
        assert len(got.deliveries) == 2
        by_id = {delivery.external_id: delivery for delivery in got.deliveries}
        assert by_id[""].issue_id == "platform-unbound"
        assert by_id[""].run_count == 1
        assert by_id["1001"].run_count == 2
        assert by_id["1001"].tokens == 200
        views = await st.issues.issue_analytics_views()
        for view in views:
            if view.id == "platform-bound":
                assert view.tapd_id == "1001"
                assert view.kind == "requirement"
    finally:
        await st.close()


async def test_workflow_metrics_falls_back_to_issue_project() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        await st.issues.put_issue(
            models.Issue(id="iss-legacy", project_id="alpha", title="legacy")
        )
        wf = models.WorkflowDefinition(id="legacy-flow", name="Legacy")
        await st.catalog.put_workflow(wf)
        await st.runs.put_run(
            models.Run(
                id="legacy-run",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(
                    issue_id="iss-legacy"
                ),
                created_at=now,
                updated_at=now + dt.timedelta(seconds=1),
            )
        )
        alpha = await st.runs.workflow_metrics_for("alpha")
        got = next(
            (item for item in alpha if item.workflow_id == wf.id),
            models.WorkflowMetrics(),
        )
        assert got.total_runs == 1
        assert got.succeeded_runs == 1
        beta = await st.runs.workflow_metrics_for("beta")
        for item in beta:
            if item.workflow_id == wf.id:
                assert item.total_runs == 0
        alpha_snap = await repo.analytics(
            models.AnalyticsFilter(project_id="alpha")
        )
        assert alpha_snap.summary.total_runs == 1
        assert alpha_snap.summary.succeeded_runs == 1
        other = await repo.analytics(models.AnalyticsFilter(project_id="beta"))
        assert other.summary.total_runs == 0
    finally:
        await st.close()


async def test_analytics_overview_scope_skips_deliveries() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        await st.issues.put_issue(
            models.Issue(
                id="gf-9",
                title="COUNT 慢 SQL",
                source="gongfeng",
                project_id="alpha",
            )
        )
        wf = models.WorkflowDefinition(
            id="issue-fix-production", name="Issue 修复"
        )
        await st.runs.put_run(
            models.Run(
                id="run-ok",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(
                    project_id="alpha", issue_id="gf-9"
                ),
                artifacts=[
                    models.Artifact(
                        node_id="mr",
                        name="mr-body",
                        content="https://git.example.com/org/repo/-/merge_requests/215\n",
                        attempt=1,
                        created_at=now,
                    )
                ],
                created_at=now,
                updated_at=now + dt.timedelta(minutes=2),
            )
        )
        got = await repo.analytics(
            models.AnalyticsFilter(project_id="alpha", scope="overview")
        )
        assert got.summary.total_runs == 1
        assert got.summary.succeeded_runs == 1
        assert len(got.deliveries) == 0
        full = await repo.analytics(models.AnalyticsFilter(project_id="alpha"))
        assert got.delivery.issues == 1
        assert got.delivery.issues == full.delivery.issues
    finally:
        await st.close()


async def test_analytics_overview_delivery_count_matches_full_scan() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1)
        issues = [
            models.Issue(
                id="tapd-a",
                project_id="alpha",
                source="tapd",
                kind="requirement",
                title="Story A",
                assignee_user_id=7,
                external_ref=models.ExternalRef(source="tapd", external_id="2001"),
            ),
            models.Issue(
                id="tapd-a-copy",
                project_id="alpha",
                source="tapd",
                kind="requirement",
                title="Story A copy",
                assignee_user_id=7,
                external_ref=models.ExternalRef(source="tapd", external_id="2001"),
            ),
            models.Issue(
                id="local-b",
                project_id="alpha",
                source="local",
                kind="requirement",
                title="Local B",
                assignee_user_id=8,
            ),
            models.Issue(
                id="gf-c",
                project_id="alpha",
                source="gongfeng",
                kind="issue",
                title="Bug C",
                assignee_user_id=7,
            ),
        ]
        for issue in issues:
            await st.issues.put_issue(issue)
        wf = models.WorkflowDefinition(id="wf", name="WF")
        for index, issue in enumerate(issues):
            at = now + dt.timedelta(minutes=index)
            await st.runs.put_run(
                models.Run(
                    id="run-" + issue.id,
                    workflow_id=wf.id,
                    workflow_snapshot=wf,
                    status="succeeded",
                    execution_context=models.TelemetryContext(
                        project_id="alpha", issue_id=issue.id
                    ),
                    created_at=at,
                    updated_at=at + dt.timedelta(minutes=1),
                )
            )
        await st.runs.put_run(
            models.Run(
                id="run-no-issue",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(project_id="alpha"),
                created_at=now,
                updated_at=now + dt.timedelta(minutes=1),
            )
        )
        cases = [
            ("project with TAPD merged", models.AnalyticsFilter(project_id="alpha"), 3),
            ("owner", models.AnalyticsFilter(project_id="alpha", user_id="7"), 2),
            ("source", models.AnalyticsFilter(project_id="alpha", issue_source="tapd"), 1),
            ("requirements only", models.AnalyticsFilter(project_id="alpha", requirements_only=True), 2),
            ("external origin", models.AnalyticsFilter(project_id="alpha", origin="external"), 0),
        ]
        for name, case_filter, want in cases:
            full = await repo.analytics(case_filter)
            overview_filter = models.AnalyticsFilter(**case_filter.__dict__)
            overview_filter.scope = "overview"
            overview = await repo.analytics(overview_filter)
            assert full.delivery.issues == want, name
            assert overview.delivery.issues == want, name
            assert len(overview.deliveries) == 0, name
    finally:
        await st.close()


async def test_analytics_wip_honors_filters() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        for issue in [
            models.Issue(id="a-match", project_id="alpha", workflow_id="wf", source="gongfeng", assignee_user_id=7, status="in_progress"),
            models.Issue(id="a-other-user", project_id="alpha", workflow_id="wf", source="gongfeng", assignee_user_id=8, status="in_progress"),
            models.Issue(id="a-other-source", project_id="alpha", workflow_id="wf", source="tapd", assignee_user_id=7, status="in_progress"),
            models.Issue(id="b", project_id="beta", workflow_id="wf", source="gongfeng", assignee_user_id=7, status="in_progress"),
            models.Issue(id="done", project_id="alpha", workflow_id="wf", source="gongfeng", assignee_user_id=7, status="done"),
        ]:
            await st.issues.put_issue(issue)
        filt = models.AnalyticsFilter(
            project_id="alpha",
            workflow_id="wf",
            user_id="7",
            issue_source="gongfeng",
            scope="overview",
        )
        assert (await repo.analytics(filt)).summary.in_progress_issues == 1
    finally:
        await st.close()


async def test_analytics_deliveries_parse_mr_from_artifacts() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        await st.issues.put_issue(
            models.Issue(
                id="gf-9",
                title="COUNT 慢 SQL",
                source="gongfeng",
                project_id="alpha",
                external_ref=models.ExternalRef(
                    source="gongfeng",
                    external_iid=9,
                    external_url="https://git.example.com/org/repo/issues/9",
                ),
            )
        )
        wf = models.WorkflowDefinition(
            id="issue-fix-production", name="Issue 修复"
        )
        await st.runs.put_run(
            models.Run(
                id="run-ok",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(
                    project_id="alpha", issue_id="gf-9"
                ),
                usage=models.TokenUsage(total_tokens=1200, cost_usd=0.4),
                artifacts=[
                    models.Artifact(
                        node_id="mr",
                        name="mr-body",
                        content="https://git.example.com/org/repo/-/merge_requests/215\n",
                        attempt=1,
                        created_at=now,
                    )
                ],
                created_at=now,
                updated_at=now + dt.timedelta(minutes=2),
                nodes={
                    "mr": models.NodeRun(
                        node_id="mr",
                        status="succeeded",
                        rework_count=1,
                        started_at=now,
                        finished_at=now + dt.timedelta(minutes=2),
                    )
                },
            )
        )
        got = await repo.analytics(models.AnalyticsFilter(project_id="alpha"))
        assert got.delivery.issues == 1
        assert got.delivery.sop_succeeded == 1
        assert got.delivery.with_mr == 1
        assert len(got.deliveries) == 1
        item = got.deliveries[0]
        assert item.issue_id == "gf-9"
        assert item.title == "COUNT 慢 SQL"
        assert item.mriid == 215
        assert item.mr_project == "org/repo"
        assert item.mr_state == "unknown"
        assert not item.delivered
        assert item.tokens == 1200
        assert item.reworks == 1
        assert item.sop_succeeded
    finally:
        await st.close()


async def test_analytics_deliveries_ignore_other_issue_mr_in_patch() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        await st.issues.put_issue(
            models.Issue(
                id="gf-skillhub-31",
                title="sandbox deadlock",
                source="gongfeng",
                project_id="alpha",
                delivery_mrurl="https://git.example.com/example/team-project/-/merge_requests/286",
                delivery_mr_state="integrated",
            )
        )
        wf = models.WorkflowDefinition(
            id="issue-fix-production", name="Issue 修复"
        )
        await st.runs.put_run(
            models.Run(
                id="run-31",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="cancelled",
                execution_context=models.TelemetryContext(
                    project_id="alpha", issue_id="gf-skillhub-31"
                ),
                artifacts=[
                    models.Artifact(
                        node_id="mr",
                        name="repository-patch",
                        content="-https://git.example.com/example/team-project/merge_requests/282\n+https://git.example.com/example/team-project/-/merge_requests/286\n",
                    ),
                    models.Artifact(
                        node_id="mr",
                        name="mr-body",
                        content="https://git.example.com/example/team-project/-/merge_requests/286\n",
                    ),
                ],
                created_at=now,
                updated_at=now + dt.timedelta(minutes=1),
            )
        )
        got = await repo.analytics(models.AnalyticsFilter(project_id="alpha"))
        assert len(got.deliveries) == 1
        assert got.deliveries[0].mriid == 286
    finally:
        await st.close()


async def test_analytics_filters_runs_by_issue_assignee() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        for issue in [
            models.Issue(id="iss-mine", project_id="alpha", title="mine", assignee_user_id=7, source="gongfeng"),
            models.Issue(id="iss-other", project_id="alpha", title="other", assignee_user_id=8, source="gongfeng"),
        ]:
            await st.issues.put_issue(issue)
        wf = models.WorkflowDefinition(id="wf", name="WF")
        for run in [
            models.Run(id="run-assignee-only", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="alpha", issue_id="iss-mine"), usage=models.TokenUsage(total_tokens=10, cost_usd=0.1), created_at=now, updated_at=now + dt.timedelta(seconds=1)),
            models.Run(id="run-responsible", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="alpha", issue_id="iss-other", responsible_user_id=7), usage=models.TokenUsage(total_tokens=5, cost_usd=0.05), created_at=now, updated_at=now + dt.timedelta(seconds=1)),
            models.Run(id="run-other", workflow_id=wf.id, workflow_snapshot=wf, status="failed", execution_context=models.TelemetryContext(project_id="alpha", issue_id="iss-other", responsible_user_id=8), created_at=now, updated_at=now + dt.timedelta(seconds=1)),
        ]:
            await st.runs.put_run(run)
        got = await repo.analytics(
            models.AnalyticsFilter(project_id="alpha", user_id="7", scope="overview")
        )
        assert got.summary.total_runs == 2
        assert got.summary.total_tokens == 15
        assert len(got.trend) > 0
    finally:
        await st.close()


async def test_analytics_trend_counts_unique_issues_and_project_usage() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        day = utc(2026, 9, 10, 8)
        for issue in [
            models.Issue(id="iss-a", project_id="alpha", title="a", assignee_user_id=7),
            models.Issue(id="iss-b", project_id="beta", title="b", assignee_user_id=7),
        ]:
            await st.issues.put_issue(issue)
        wf = models.WorkflowDefinition(id="wf", name="WF")

        def ended(status, at):
            return {
                "n": models.NodeRun(
                    node_id="n", status=status, finished_at=at
                )
            }

        for run in [
            models.Run(id="a1", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="alpha", issue_id="iss-a", responsible_user_id=7), nodes=ended("succeeded", day + dt.timedelta(minutes=1)), usage=models.TokenUsage(total_tokens=100, cost_usd=0.2), created_at=day, updated_at=day + dt.timedelta(minutes=1)),
            models.Run(id="a2", workflow_id=wf.id, workflow_snapshot=wf, status="failed", execution_context=models.TelemetryContext(project_id="alpha", issue_id="iss-a", responsible_user_id=7), nodes=ended("failed", day + dt.timedelta(hours=2)), usage=models.TokenUsage(total_tokens=40, cost_usd=0.1), created_at=day + dt.timedelta(hours=1), updated_at=day + dt.timedelta(hours=2)),
            models.Run(id="b1", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="beta", issue_id="iss-b", responsible_user_id=7), nodes=ended("succeeded", day + dt.timedelta(minutes=1)), usage=models.TokenUsage(total_tokens=80, cost_usd=0.15), created_at=day, updated_at=day + dt.timedelta(minutes=1)),
        ]:
            await st.runs.put_run(run)
        got = await repo.analytics(
            models.AnalyticsFilter(user_id="7", scope="overview")
        )
        assert got.summary.total_runs == 3
        assert got.summary.total_tokens == 220
        assert len(got.trend) == 1
        assert got.trend[0].runs == 3
        assert got.trend[0].issues == 2
        assert len(got.project_usage) == 2
        by_project = {row.project_id: row for row in got.project_usage}
        assert by_project["alpha"].runs == 2
        assert by_project["alpha"].tokens == 140
        assert by_project["alpha"].unique_issues == 1
        assert by_project["beta"].runs == 1
        assert by_project["beta"].tokens == 80
        assert by_project["beta"].unique_issues == 1
        week = await repo.analytics(
            models.AnalyticsFilter(user_id="7", scope="overview", grain="week")
        )
        assert len(week.trend) == 1
        assert week.trend[0].issues == 2
        assert week.trend[0].runs == 3
        assert "W" in week.trend[0].date
        all_time = await repo.analytics(
            models.AnalyticsFilter(user_id="7", scope="overview", grain="all")
        )
        assert len(all_time.trend) == 1
        assert all_time.trend[0].date == "2026-09"
        assert all_time.trend[0].runs == 3
    finally:
        await st.close()


async def test_analytics_overview_includes_model_usage() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
        wf = models.WorkflowDefinition(
            id="wf",
            name="WF",
            nodes=[models.WorkflowNode(id="build", name="Build")],
        )
        await st.runs.put_run(
            models.Run(
                id="run-model",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(project_id="alpha"),
                nodes={
                    "build": models.NodeRun(
                        node_id="build",
                        status="succeeded",
                        model="deepseek-v3",
                        usage=models.TokenUsage(total_tokens=40, cost_usd=0.04),
                        started_at=now,
                        finished_at=now + dt.timedelta(seconds=1),
                    )
                },
                usage=models.TokenUsage(total_tokens=40, cost_usd=0.04),
                created_at=now,
                updated_at=now + dt.timedelta(seconds=1),
            )
        )
        got = await repo.analytics(
            models.AnalyticsFilter(project_id="alpha", scope="overview")
        )
        assert len(got.deliveries) == 0
        assert len(got.models) == 1
        assert got.models[0].key == "deepseek-v3"
        assert got.models[0].tokens == 40
    finally:
        await st.close()


async def test_analytics_week_hour_buckets_by_time_zone() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        wf = models.WorkflowDefinition(id="wf", name="WF")
        late = utc(2026, 9, 10, 20, 30)
        monday = utc(2026, 9, 14, 9, 10)

        def ended(at):
            return {
                "n": models.NodeRun(
                    node_id="n", status="succeeded", finished_at=at
                )
            }

        for run in [
            models.Run(id="wh1", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="alpha"), nodes=ended(late), usage=models.TokenUsage(total_tokens=100, cost_usd=0.2), created_at=late - dt.timedelta(minutes=1), updated_at=late),
            models.Run(id="wh2", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="alpha"), nodes=ended(late), usage=models.TokenUsage(total_tokens=30, cost_usd=0.1), created_at=late - dt.timedelta(minutes=1), updated_at=late),
            models.Run(id="wh3", workflow_id=wf.id, workflow_snapshot=wf, status="succeeded", execution_context=models.TelemetryContext(project_id="alpha"), nodes=ended(monday), usage=models.TokenUsage(total_tokens=7), created_at=monday - dt.timedelta(minutes=1), updated_at=monday),
        ]:
            await st.runs.put_run(run)

        def cells(snap):
            out = {}
            runs = tokens = 0
            for cell in snap.week_hour:
                assert cell.runs != 0
                out[(cell.weekday, cell.hour)] = cell
                runs += cell.runs
                tokens += cell.tokens
            assert runs == snap.summary.total_runs
            assert tokens == snap.summary.total_tokens
            return out

        for scope in ["overview", ""]:
            shanghai = cells(
                await repo.analytics(
                    models.AnalyticsFilter(project_id="alpha", scope=scope)
                )
            )
            assert len(shanghai) == 2, scope
            assert shanghai[(4, 4)].runs == 2, scope
            assert shanghai[(4, 4)].tokens == 130, scope
            assert shanghai[(0, 17)].runs == 1, scope
        utc_cells = cells(
            await repo.analytics(
                models.AnalyticsFilter(
                    project_id="alpha", scope="overview", time_zone="UTC"
                )
            )
        )
        assert utc_cells[(3, 20)].runs == 2
        assert utc_cells[(0, 9)].runs == 1
        invalid = cells(
            await repo.analytics(
                models.AnalyticsFilter(
                    project_id="alpha",
                    scope="overview",
                    time_zone="Mars/Olympus",
                )
            )
        )
        assert invalid[(4, 4)].runs == 2
        empty = await repo.analytics(
            models.AnalyticsFilter(project_id="nobody", scope="overview")
        )
        assert len(empty.week_hour) == 0
    finally:
        await st.close()


async def test_analytics_failure_reasons_exclude_nodes_waiting_for_approval() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        for run_status, node_status, message in [
            ("waiting", "waiting_approval", "choose a delivery target"),
            ("failed", "failed", "build failed"),
        ]:
            await st.runs.put_run(
                models.Run(
                    id=run_status,
                    workflow_id="delivery",
                    status=run_status,
                    execution_context=models.TelemetryContext(
                        project_id="failure-reasons"
                    ),
                    nodes={
                        "review": models.NodeRun(
                            node_id="review",
                            status=node_status,
                            error=message,
                        )
                    },
                    created_at=now,
                    updated_at=now,
                )
            )
        got = await repo.analytics(
            models.AnalyticsFilter(project_id="failure-reasons")
        )
        assert got.summary.total_runs == 2
        assert got.summary.failed_runs == 1
        assert len(got.failures) == 1
        assert got.failures[0].code == "build failed"
        assert got.failures[0].count == 1
    finally:
        await st.close()


async def _check_analytics_public_prices(st) -> None:
    repo = make_repo(st)
    run_id = "priced-test"
    run = models.Run(
        id=run_id,
        workflow_id="priced",
        execution_context=models.TelemetryContext(project_id=run_id),
        status="succeeded",
        usage=models.TokenUsage(
            input_tokens=2_000_000,
            output_tokens=2_000_000,
            total_tokens=4_000_000,
            cost_usd=0.002,
            cost_status="reported",
        ),
        nodes={
            "cn": models.NodeRun(
                model="glm-5.3-flash-ioa",
                usage=models.TokenUsage(
                    input_tokens=1_000_000,
                    output_tokens=1_000_000,
                    total_tokens=2_000_000,
                    cost_usd=0.001,
                    cost_status="estimated",
                ),
            ),
            "usd": models.NodeRun(
                model="claude-opus-4-6",
                usage=models.TokenUsage(
                    input_tokens=1_000_000,
                    output_tokens=1_000_000,
                    total_tokens=2_000_000,
                    cost_usd=0.001,
                    cost_status="estimated",
                ),
            ),
        },
    )
    await st.runs.put_run(run)
    for scope in ["", "overview"]:
        got = await repo.analytics(
            models.AnalyticsFilter(scope=scope, project_id=run_id)
        )
        want = 3.6 + 30 * 7
        assert abs(got.summary.total_cost_cny - want) <= 1e-8, scope
        assert got.summary.cost_unknown_runs == 0, scope
        assert got.summary.cost_currency == "CNY", scope
        assert len(got.models) == 2, scope
        assert abs(sum(m.cost_cny for m in got.models) - want) <= 1e-8, scope
        assert got.run_traces[0].cost_cny == got.summary.total_cost_cny, scope
    stored = await st.runs.run(run_id)
    assert stored is not None
    assert stored.usage.cost_usd == 0.002
    assert stored.nodes["cn"].usage.cost_usd == 0.001
    partial = copy.deepcopy(run)
    partial.nodes = {
        "cn": run.nodes["cn"],
        "unknown": models.NodeRun(
            model="unknown", usage=run.nodes["usd"].usage
        ),
    }
    priced = analytics_priced_run(partial)
    assert not usage_cost_known(priced.usage)
    assert abs(priced.usage.cost_usd * 7 - 3.6) <= 1e-8


async def test_analytics_public_prices_across_currencies() -> None:
    st = await make_store()
    try:
        await _check_analytics_public_prices(st)
    finally:
        await st.close()


async def test_analytics_public_prices_mysql() -> None:
    if not has_test_mysql():
        pytest.skip("local isolated MySQL required")


async def test_analytics_reported_costs_and_fallback_reconcile() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        u = models.TokenUsage(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            total_tokens=2_000_000,
        )
        zero = copy.deepcopy(u)
        reported = copy.deepcopy(u)
        zero.cost_status = "reported"
        reported.cost_status = "reported"
        reported.cost_usd = 0.25
        await st.runs.put_run(
            models.Run(
                id="reported-priority",
                status="succeeded",
                workflow_id="reported-priority",
                execution_context=models.TelemetryContext(
                    project_id="reported-priority"
                ),
                usage=models.TokenUsage(
                    input_tokens=3_000_000,
                    output_tokens=3_000_000,
                    total_tokens=6_000_000,
                ),
                nodes={
                    "free": models.NodeRun(
                        model="glm-5.3-flash", usage=zero
                    ),
                    "reported": models.NodeRun(
                        model="unknown-model", usage=reported
                    ),
                    "fallback": models.NodeRun(
                        model="claude-opus-4-6", usage=u
                    ),
                },
            )
        )
        for scope in ["", "overview"]:
            out = await repo.analytics(
                models.AnalyticsFilter(
                    project_id="reported-priority", scope=scope
                )
            )
            want = (0.25 + 30) * 7
            assert abs(out.summary.total_cost_cny - want) <= 1e-9, scope
            assert out.summary.cost_unknown_runs == 0, scope
            model_cost = sum(m.cost_cny for m in out.models)
            assert abs(model_cost - want) <= 1e-9, scope
            assert out.run_traces[0].cost_cny == out.summary.total_cost_cny, scope
            assert out.project_usage[0].cost_cny == out.summary.total_cost_cny, scope
        stored = await st.runs.run("reported-priority")
        assert stored is not None
        assert stored.nodes["reported"].usage.cost_usd == 0.25
        assert stored.nodes["free"].usage.cost_status == "reported"
    finally:
        await st.close()


def test_analytics_codebuddy_placeholder_zero_falls_back() -> None:
    u = models.TokenUsage(
        input_tokens=100,
        output_tokens=10,
        total_tokens=110,
        cost_status="reported",
    )
    run = models.Run(
        usage=u,
        nodes={
            "work": models.NodeRun(
                provider="codebuddy",
                model="claude-sonnet-4-6",
                usage=u,
            )
        },
    )
    got = analytics_priced_run(run)
    assert got.usage.cost_status == "estimated"
    assert abs(got.usage.cost_usd * 7 - 0.00315) <= 1e-10
    assert run.nodes["work"].usage.cost_status == "reported"


def test_analytics_codebuddy_input_includes_cache() -> None:
    cb = models.TokenUsage(
        input_tokens=5290722,
        output_tokens=82925,
        cache_read_tokens=5037440,
        total_tokens=5373647,
        cost_status="reported",
    )
    run = models.Run(
        usage=cb,
        nodes={
            "work": models.NodeRun(
                provider="codebuddy",
                model="deepseek-v4.1-flash",
                usage=cb,
            )
        },
    )
    got = analytics_priced_run(run)
    want = (
        (5290722 - 5037440) * 2 + 82925 * 8 + 5037440 * 0.04
    ) / 1_000_000
    assert got.usage.cost_status == "estimated"
    assert abs(got.usage.cost_usd * AnalyticsUSDToCNY - want) <= 1e-9
    cc = models.TokenUsage(
        input_tokens=100000,
        output_tokens=10000,
        cache_read_tokens=40000,
        total_tokens=110000,
    )
    run = models.Run(
        usage=cc,
        nodes={
            "work": models.NodeRun(
                provider="claude-code",
                model="gpt-5.5",
                usage=cc,
            )
        },
    )
    got = analytics_priced_run(run)
    assert abs(got.usage.cost_usd * AnalyticsUSDToCNY - 5.74) <= 1e-9


async def test_analytics_token_usage_reconciles_members_models_and_days() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 22, 16, 30)
        runs = [
            models.Run(
                id="tokens-a",
                status="succeeded",
                created_at=at,
                updated_at=at + dt.timedelta(minutes=1),
                execution_context=models.TelemetryContext(
                    project_id="tokens", responsible_user_id=7
                ),
                usage=models.TokenUsage(total_tokens=100),
                nodes={
                    "a": models.NodeRun(
                        model="model-a",
                        usage=models.TokenUsage(total_tokens=60),
                    ),
                    "b": models.NodeRun(
                        model="model-b",
                        usage=models.TokenUsage(total_tokens=40),
                    ),
                },
            ),
            models.Run(
                id="tokens-workspace",
                kind="workspace",
                status="running",
                created_at=at,
                updated_at=at + dt.timedelta(days=1),
                execution_context=models.TelemetryContext(
                    project_id="tokens", responsible_user_id=7
                ),
                usage=models.TokenUsage(total_tokens=20),
            ),
            models.Run(
                id="tokens-b",
                status="succeeded",
                created_at=at,
                updated_at=at + dt.timedelta(days=1),
                execution_context=models.TelemetryContext(
                    project_id="tokens", responsible_user_id=8
                ),
                usage=models.TokenUsage(total_tokens=200),
                nodes={
                    "b": models.NodeRun(
                        model="model-b",
                        usage=models.TokenUsage(total_tokens=200),
                    )
                },
            ),
            models.Run(
                id="tokens-other",
                status="succeeded",
                created_at=at,
                updated_at=at,
                execution_context=models.TelemetryContext(
                    project_id="other", responsible_user_id=9
                ),
                usage=models.TokenUsage(total_tokens=900),
            ),
        ]
        for run in runs:
            await st.runs.put_run(run)
        for user, want in [("", 320), ("7", 120), ("8", 200)]:
            out = await repo.analytics(
                models.AnalyticsFilter(
                    project_id="tokens",
                    user_id=user,
                    scope="overview",
                    include_dashboard=True,
                    grain="month",
                    time_zone="Asia/Shanghai",
                )
            )
            assert not out.data_errors
            total = 0
            by_day_member = {}
            for row in out.token_usage:
                total += row.tokens
                by_day_member[row.date + ":" + row.user_id] = (
                    by_day_member.get(row.date + ":" + row.user_id, 0)
                    + row.tokens
                )
                if user and row.user_id != user:
                    raise AssertionError(f"personal model usage leaked: {row}")
            assert total == want
            assert total == out.summary.total_tokens
            for row in out.user_usage:
                assert row.tokens == by_day_member[row.date + ":" + row.user_id]
            if user == "7":
                assert len(out.token_usage) == 3
                assert out.token_usage[0].model == ""
                assert out.token_usage[0].tokens == 20
                assert out.token_usage[0].date == "2026-11-22"
        legacy = await repo.analytics(
            models.AnalyticsFilter(project_id="tokens", scope="overview")
        )
        assert len(legacy.token_usage) == 0
        compact = await repo.analytics(
            models.AnalyticsFilter(
                project_id="tokens", scope="dashboard", include_dashboard=True
            )
        )
        assert len(compact.token_usage) == 0
    finally:
        await st.close()


async def test_analytics_deliveries_carry_project_and_issue_number() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        prefix = "delivery-key-test"
        at = utc(2026, 11, 20, 8)
        await st.projects.put_project(
            models.Project(id=prefix, key="SWP", name="Delivery key")
        )
        local = models.Issue(
            id=prefix + "-local",
            project_id=prefix,
            number=3,
            title="local requirement",
            status="in_progress",
        )
        github = models.Issue(
            id=prefix + "-gh",
            project_id=prefix,
            number=1,
            source="github",
            kind="issue",
            title="github issue",
            status="in_progress",
            external_ref=models.ExternalRef(
                source="github",
                external_id="9001",
                external_iid=1,
                external_url="https://github.com/o/r/issues/1",
                external_type="issue",
            ),
        )
        for issue in [local, github]:
            await write_issue_raw(st, issue)
            await st.runs.put_run(
                models.Run(
                    id=issue.id + "-run",
                    status="succeeded",
                    created_at=at,
                    updated_at=at + dt.timedelta(minutes=10),
                    execution_context=models.TelemetryContext(
                        issue_id=issue.id, project_id=prefix
                    ),
                    usage=models.TokenUsage(total_tokens=100),
                )
            )
        got = await repo.analytics(
            models.AnalyticsFilter(
                project_id=prefix,
                from_=at - dt.timedelta(hours=1),
                to=at + dt.timedelta(days=1),
            )
        )
        by_id = {delivery.issue_id: delivery for delivery in got.deliveries}
        d = by_id[local.id]
        assert d.project_id == prefix
        assert d.issue_number == 3
        assert d.external_iid == 0
        assert d.source == "local"
        d = by_id[github.id]
        assert d.project_id == prefix
        assert d.issue_number == 1
        assert d.external_iid == 1
        assert d.source == "github"
    finally:
        await st.close()

