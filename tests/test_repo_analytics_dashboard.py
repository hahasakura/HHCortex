"""Dashboard, coding outcome and delivery completion tests."""

from __future__ import annotations

import copy

from test_repo_analytics_support import (
    execute,
    fetch_one,
    insert_mr_state,
    make_repo,
    make_store,
    utc,
)

from hhcortex.domain import models
from hhcortex.domain.mr import gongfeng_mr_url


async def test_analytics_coding_outcome_cohorts() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 1, 1)
        for issue_id in [
            "a",
            "b",
            "c",
            "baseline",
            "reopened",
            "multi",
            "sop-only",
            "unrelated",
        ]:
            owner = 8 if issue_id == "c" else 7
            issue = models.Issue(
                id=issue_id,
                project_id="coding",
                kind="requirement",
                assignee_user_id=owner,
            )
            if issue_id == "reopened":
                issue.delivery_state = "reopened"
            await st.issues.put_issue(issue)
            if issue_id == "unrelated":
                continue
            run = models.Run(
                id=issue_id,
                kind="workspace",
                status="running",
                created_at=at,
                updated_at=at,
                execution_context=models.TelemetryContext(
                    project_id="coding",
                    issue_id=issue_id,
                    responsible_user_id=owner,
                ),
            )
            if issue_id == "sop-only":
                run.kind = ""
            await st.runs.put_run( run)
        for i, when in enumerate([at, at - __import__("datetime").timedelta(days=1)]):
            await st.runs.put_run(
                    models.Run(
                    id=["a-repeat", "a-old"][i],
                    kind="workspace",
                    created_at=when,
                    updated_at=when,
                    execution_context=models.TelemetryContext(
                        project_id="coding",
                        issue_id="a",
                        responsible_user_id=7,
                    ),
                ),
            )
        specs = [
            ("a", "merged", "main"),
            ("a", "merged", "main"),
            ("c", "opened", "main"),
            ("baseline", "merged", "agentflow/integration"),
            ("reopened", "merged", "main"),
            ("multi", "merged", "main"),
            ("multi", "opened", "main"),
            ("sop-only", "merged", "main"),
        ]
        for i, (issue, state, branch) in enumerate(specs):
            await insert_mr_state(
                st,
                "coding/repo",
                i + 1,
                issue_id=issue,
                state=state,
                target_branch=branch,
                merged_at=at + __import__("datetime").timedelta(hours=1),
            )
        cases = [
            ("", models.AnalyticsCodingOutcome(issues=6, with_mr=5, delivered=1)),
            ("7", models.AnalyticsCodingOutcome(issues=5, with_mr=4, delivered=1)),
            ("8", models.AnalyticsCodingOutcome(issues=1, with_mr=1)),
        ]
        for user, want in cases:
            out = await repo.analytics(
                models.AnalyticsFilter(
                    project_id="coding",
                    user_id=user,
                    scope="overview",
                    include_dashboard=True,
                    grain="month",
                )
            )
            assert not out.data_errors
            assert out.dashboard.coding == want
            for point in out.dashboard.trend:
                if point.date == "2026-11":
                    assert point.coding == want
                if point.date == "2026-10" and user != "8":
                    assert point.coding == models.AnalyticsCodingOutcome(
                        issues=1, with_mr=1, delivered=1
                    )
    finally:
        await st.close()


async def test_analytics_sop_performance_uses_root_cohorts() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 1, 1)
        specs = [
            ("root-a", "", "", 7, 60000, at - __import__("datetime").timedelta(days=1), False, [True]),
            ("child", "root-a", "", 8, 300000, at, False, [True, False]),
            ("root-b", "", "", 7, 180000, at, False, [False]),
            ("unknown", "", "", 7, 0, at, False, None),
            ("root-c", "", "", 8, 300000, at, False, [True]),
            ("group", "", "", 7, 900000, at, True, [True]),
            ("workspace", "", "workspace", 7, 900000, at, False, [True]),
        ]
        for (
            run_id,
            parent,
            kind,
            owner,
            elapsed,
            when,
            group,
            tools,
        ) in specs:
            run = models.Run(
                id=run_id,
                kind=kind,
                status="succeeded",
                created_at=when,
                updated_at=when + __import__("datetime").timedelta(minutes=1),
                execution_context=models.TelemetryContext(
                    project_id="performance",
                    responsible_user_id=owner,
                    parent_run_id=parent,
                ),
            )
            if group:
                run.workflow_snapshot.collaboration_mode = "group"
            if elapsed > 0:
                run.nodes = {
                    "work": models.NodeRun(
                        started_at=when,
                        finished_at=when + __import__("datetime").timedelta(milliseconds=elapsed),
                    )
                }
            if run_id == "child":
                run.usage.total_tokens = 900
                run.nodes["work"].usage.total_tokens = 900
            for i, success in enumerate(tools or []):
                run.telemetry.append(
                    models.TelemetryEvent(
                        id=run_id + chr(ord("a") + i),
                        run_id=run_id,
                        sequence=i + 1,
                        category="tool",
                        name="tool.call",
                        phase="finish",
                        tool=models.ToolObservation(success=success),
                    )
                )
            await st.runs.put_run( run)
        out = await repo.analytics(
            models.AnalyticsFilter(
                project_id="performance",
                user_id="7",
                scope="overview",
                include_dashboard=True,
                grain="month",
            )
        )
        want = models.AnalyticsSOPPerformance(
            finished_runs=3,
            measured_runs=2,
            average_execution_duration_ms=120000,
            p95_execution_duration_ms=180000,
            tool_calls_succeeded=2,
            tool_calls_failed=2,
        )
        assert not out.data_errors
        assert out.dashboard.performance == want
        assert out.dashboard.sop_runs == 3
        assert out.summary.total_tokens == 0
        for point in out.dashboard.trend:
            if point.date == "2026-10":
                assert point.performance.measured_runs == 1
                assert point.performance.average_execution_duration_ms == 60000
                assert point.performance.tool_calls_succeeded == 2
                assert point.performance.tool_calls_failed == 1
            if point.date == "2026-11":
                assert point.sop_runs == 2
                assert point.performance.finished_runs == 2
                assert point.performance.measured_runs == 1
                assert point.performance.average_execution_duration_ms == 180000
                assert point.performance.tool_calls_succeeded == 0
                assert point.performance.tool_calls_failed == 1
        window = await repo.analytics(
            models.AnalyticsFilter(
                project_id="performance",
                user_id="7",
                scope="overview",
                include_dashboard=True,
                from_=at - __import__("datetime").timedelta(days=1),
                to=at - __import__("datetime").timedelta(hours=1),
            )
        )
        assert not window.data_errors
        assert window.dashboard.sop_runs == 1
        assert window.dashboard.performance.tool_calls_succeeded == 2
        assert window.dashboard.performance.tool_calls_failed == 1
    finally:
        await st.close()


async def test_analytics_separates_awaiting_approval_from_failures() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 25, 10)
        project_id = "analytics-approval"
        samples = [
            ("waiting", "waiting", "waiting_approval", "awaiting review details", False),
            ("paused", "waiting", "waiting_approval", "paused before review", True),
            ("failed", "failed", "failed", "test failed", False),
        ]
        for sample_id, status, step_state, message, paused in samples:
            await st.issues.put_issue(
                models.Issue(
                    id=sample_id,
                    project_id=project_id,
                    kind="requirement",
                    source="local",
                )
            )
            await st.runs.put_run(
                    models.Run(
                    id=sample_id,
                    status=status,
                    pause_requested=paused,
                    workflow_id="flow-approval",
                    created_at=at,
                    updated_at=at + __import__("datetime").timedelta(minutes=1),
                    execution_context=models.TelemetryContext(
                        project_id=project_id, issue_id=sample_id
                    ),
                    workflow_snapshot=models.WorkflowDefinition(
                        nodes=[
                            models.WorkflowNode(
                                id="review", name="Review changes"
                            )
                        ]
                    ),
                    nodes={
                        "review": models.NodeRun(
                            node_id="review",
                            status=step_state,
                            error=message,
                            attempt=1,
                        )
                    },
                ),
            )
        got = await repo.analytics(
            models.AnalyticsFilter(
                project_id=project_id, grain="day", include_dashboard=True
            )
        )
        assert got.summary.failed_runs == 1
        assert got.dashboard.awaiting_approval_runs == 1
        assert len(got.dashboard.trend) == 1
        assert got.dashboard.trend[0].awaiting_approval_runs == 1
        assert len(got.failures) == 1
        assert got.failures[0].code == "test failed"
        for trace in got.run_traces:
            assert trace.awaiting_approval == (trace.run_id == "waiting")
            assert trace.paused == (trace.run_id == "paused")
            assert (trace.error_message != "") == (trace.run_id == "failed")
            if trace.awaiting_approval:
                assert trace.approval_steps == ["Review changes"]
        for delivery in got.deliveries:
            assert delivery.awaiting_approval == (delivery.run_id == "waiting")
            assert delivery.paused == (delivery.run_id == "paused")
    finally:
        await st.close()


async def test_analytics_dashboard_cohorts() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 22, 16, 30)
        old = at - __import__("datetime").timedelta(days=5)
        for issue_id in [
            "sop",
            "vibe",
            "mixed",
            "repeat",
            "baseline",
            "unattributed",
            "other",
        ]:
            project = "private" if issue_id == "other" else "dashboard"
            await st.issues.put_issue(
                models.Issue(
                    id=issue_id,
                    project_id=project,
                    kind="requirement",
                    source="local",
                )
            )
        workflow = models.WorkflowDefinition(
            id="dashboard-flow",
            name="交付",
            nodes=[models.WorkflowNode(id="review", name="代码评审")],
        )
        await st.catalog.put_workflow(workflow)

        async def put_run(
            run_id,
            issue,
            kind,
            parent,
            status,
            when,
            group,
            events,
        ):
            snapshot = copy.deepcopy(workflow)
            if group:
                snapshot.collaboration_mode = "group"
            project = "private" if issue == "other" else "dashboard"
            run = models.Run(
                id=run_id,
                kind=kind,
                workflow_id=workflow.id,
                workflow_snapshot=snapshot,
                status=status,
                created_at=when,
                updated_at=when + __import__("datetime").timedelta(minutes=3),
                execution_context=models.TelemetryContext(
                    project_id=project,
                    issue_id=issue,
                    parent_run_id=parent,
                ),
                nodes={
                    "review": models.NodeRun(
                        node_id="review",
                        status=status,
                        started_at=when,
                        finished_at=when + __import__("datetime").timedelta(minutes=3),
                    )
                },
                events=events or [],
            )
            await st.runs.put_run( run)

        decisions = [
            models.RunEvent(
                id=kind,
                type=kind,
                node_id="review",
                timestamp=at,
            )
            for kind in [
                "gate.approved",
                "node.passed",
                "gate.rejected",
                "node.retry_requested",
                "agent.turns.declined",
                "run.paused",
                "run.resumed",
            ]
        ]
        await put_run("current", "sop", "", "", "succeeded", at, False, decisions)
        await put_run("failed", "sop", "", "", "failed", at, False, None)
        await put_run("child", "sop", "", "current", "failed", at, False, decisions)
        await put_run("group", "sop", "", "", "succeeded", at, True, decisions)
        await put_run("space", "vibe", "workspace", "", "succeeded", at, False, None)
        await put_run("old-sop", "mixed", "", "", "succeeded", old, False, None)
        await put_run("old-space", "mixed", "workspace", "", "succeeded", old, False, None)
        await put_run("repeat-run", "repeat", "", "", "succeeded", old, False, None)
        await put_run("baseline-run", "baseline", "", "", "succeeded", old, False, None)
        await put_run("private-run", "other", "", "", "succeeded", at, False, decisions)
        mrs = [
            ("sop", "main", at),
            ("sop", "main", at + __import__("datetime").timedelta(hours=1)),
            ("vibe", "main", at),
            ("mixed", "main", at),
            ("repeat", "main", old),
            ("repeat", "main", at),
            ("baseline", "agentflow/integration", at),
            ("unattributed", "main", at),
            ("other", "main", at),
        ]
        for i, (issue, branch, when) in enumerate(mrs):
            await insert_mr_state(
                st,
                "dashboard/repo",
                i + 1,
                issue_id=issue,
                state="merged",
                target_branch=branch,
                merged_at=when,
            )
        for session in [
            models.AssistantSession(
                id="dashboard-chat",
                project_id="dashboard",
                created_at=at,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(role="user", author_id=8),
                ],
            ),
            models.AssistantSession(
                id="dashboard-old-chat",
                project_id="dashboard",
                created_at=old,
                messages=[models.AssistantMessage(role="user", author_id=9)],
            ),
            models.AssistantSession(
                id="sop-dashboard",
                project_id="dashboard",
                created_at=at,
                shared=True,
                run_id="current",
                messages=[models.AssistantMessage(role="user", author_id=10)],
            ),
        ]:
            await st.assistant.put_assistant_session(7, session)
        filt = models.AnalyticsFilter(
            scope="dashboard",
            project_id="dashboard",
            from_=at - __import__("datetime").timedelta(minutes=30),
            to=at + __import__("datetime").timedelta(hours=8),
            time_zone="Asia/Shanghai",
        )
        got = await repo.analytics(filt)
        assert not got.data_errors
        assert got.dashboard is not None
        d = got.dashboard
        assert len(got.run_traces) == 0
        assert len(got.mr_merges) == 0
        assert len(got.user_usage) == 0
        assert d.sop_runs == 2
        assert d.succeeded_runs == 1
        assert d.failed_runs == 1
        assert d.human_runs == 1
        assert d.p95_execution_duration_ms == 180000
        assert d.delivered_issues == 4
        assert d.sop_delivered_issues == 3
        assert d.vibe_delivered_issues == 1
        assert d.active_members == 2
        assert got.activity.sessions == 1
        assert got.activity.collaborative_sessions == 1
        assert len(d.trend) == 1
        assert d.trend[0].date == "2026-11-23"
        assert len(got.activity_trend) == 1
        assert got.activity_trend[0].date == "2026-11-23"
        p = d.trend[0]
        assert p.sop_runs == 2
        assert p.succeeded_runs == 1
        assert p.failed_runs == 1
        assert p.human_runs == 1
        assert len(d.human_trend) == 1
        assert d.human_trend[0].approvals == 4
        assert d.human_trend[0].rejections == 2
        assert d.human_trend[0].retries == 4
        assert len(d.human_nodes) == 1
        assert d.human_nodes[0].name == "交付 · 代码评审"
        row = await fetch_one(st, "SELECT COUNT(*) FROM mr_delivery_states")
        assert row is not None and row[0] == 9
        filt.project_ids = []
        empty = await repo.analytics(filt)
        assert empty.dashboard.sop_runs == 0
        assert empty.dashboard.delivered_issues == 0
        assert empty.dashboard.active_members == 0
        filt.project_ids = None
        filt.origin = "external"
        external = await repo.analytics(filt)
        assert external.dashboard.sop_runs == 0
        assert external.dashboard.delivered_issues == 0
        assert external.dashboard.active_members == 0
    finally:
        await st.close()


async def test_analytics_dashboard_nested_decisions_and_read_failure() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 23)
        for run_id, parent, decision in [
            ("root", "", ""),
            ("child", "root", "gate.approved"),
            ("grandchild", "child", "gate.rejected"),
        ]:
            run = models.Run(
                id=run_id,
                workflow_id="nested",
                status="succeeded",
                created_at=at,
                updated_at=at + __import__("datetime").timedelta(minutes=1),
                execution_context=models.TelemetryContext(
                    project_id="nested", parent_run_id=parent
                ),
            )
            if decision:
                run.events = [
                    models.RunEvent(
                        id=run_id,
                        node_id="review",
                        type=decision,
                        timestamp=at,
                    )
                ]
            await st.runs.put_run( run)
        filt = models.AnalyticsFilter(project_id="nested", scope="dashboard")
        got = await repo.analytics(filt)
        assert not got.data_errors
        assert got.dashboard.sop_runs == 1
        assert got.dashboard.human_runs == 1
        assert len(got.dashboard.human_trend) == 1
        assert got.dashboard.human_trend[0].approvals == 1
        assert got.dashboard.human_trend[0].rejections == 1
        await execute(st, "DROP TABLE mr_delivery_states")
        failed = await repo.analytics(filt)
        assert len(failed.data_errors) > 0
    finally:
        await st.close()


async def test_analytics_dashboard_delivery_completion() -> None:
    at = utc(2026, 11, 22, 12)
    old = utc(2026, 10, 22, 12)
    cases = [
        ("partial multi-repository", "", "merged", "opened", old, None, "", False, 0),
        ("last necessary PR in selected month", "", "merged", "merged", old, at, "", False, 1),
        ("both PRs in selected month count once", "", "merged", "merged", at, at, "", False, 1),
        ("completed before selected month", "", "merged", "merged", old, old, "", False, 0),
        ("baseline is incomplete", "", "merged", "merged", old, at, "agentflow/integration", False, 0),
        ("reopened requirement", "reopened", "merged", "merged", old, at, "", False, 0),
        ("closed replacement is ignored", "", "closed", "merged", None, at, "", False, 1),
        ("missing merge time is not guessed", "", "merged", "merged", None, at, "", False, 0),
        ("unregistered necessary PR", "", "merged", "opened", at, None, "", True, 0),
    ]
    for name, issue_state, first, second, first_at, last_at, branch, unregistered, want in cases:
        st = await make_store()
        try:
            repo = make_repo(st)
            issue = models.Issue(
                id="completion",
                project_id="completion",
                kind="requirement",
                assignee_user_id=7,
                delivery_state=issue_state,
            )
            if unregistered:
                issue.delivery_mrs = [
                    models.DeliveryMR(
                        project="completion/a",
                        iid=1,
                        url=gongfeng_mr_url("completion/a", 1),
                        state=first,
                    ),
                    models.DeliveryMR(
                        project="completion/b",
                        iid=1,
                        url=gongfeng_mr_url("completion/b", 1),
                        state=second,
                    ),
                ]
            await st.issues.put_issue(issue)
            for workspace in [False, True]:
                run_id, kind = ("workspace", "workspace") if workspace else ("sop", "")
                await st.runs.put_run(
                    models.Run(
                        id=run_id,
                        kind=kind,
                        status="succeeded",
                        created_at=old,
                        execution_context=models.TelemetryContext(
                            project_id=issue.project_id,
                            issue_id=issue.id,
                            responsible_user_id=7,
                        ),
                    ),
                )
            branch = branch or "main"
            await insert_mr_state(
                st,
                "completion/a",
                1,
                issue_id=issue.id,
                state=first,
                target_branch="main",
                merged_at=first_at,
            )
            if not unregistered:
                await insert_mr_state(
                    st,
                    "completion/b",
                    1,
                    issue_id=issue.id,
                    state=second,
                    target_branch=branch,
                    merged_at=last_at,
                )
            filt = models.AnalyticsFilter(
                project_id=issue.project_id,
                scope="dashboard",
                grain="month",
                user_id="7",
                from_=utc(2026, 11, 1),
                to=utc(2026, 11, 30, 23, 59, 59),
            )
            out = await repo.analytics(filt)
            assert not out.data_errors, name
            assert out.dashboard.delivered_issues == want, name
            assert out.dashboard.sop_delivered_issues == want, name
            assert out.dashboard.vibe_delivered_issues == 0, name
            if want > 0:
                assert len(out.dashboard.trend) == 1, name
                assert out.dashboard.trend[0].date == "2026-11", name
                assert out.dashboard.trend[0].sop_delivered == 1, name
        finally:
            await st.close()


async def test_analytics_grouped_dashboard_honors_personal_and_project_scope() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 22, 16, 30)
        for i, actor in enumerate([7, 8]):
            issue_id = ["scope-a", "scope-b"][i]
            await st.issues.put_issue(
                models.Issue(
                    id=issue_id,
                    project_id="scope",
                    kind="requirement",
                    source="local",
                    assignee_user_id=actor,
                )
            )
            for workspace in [False, True]:
                run_id = issue_id + "-run"
                kind = ""
                cost = float(i + 1)
                tokens = (i + 1) * 100
                if workspace:
                    run_id = issue_id + "-workspace"
                    kind = "workspace"
                    cost /= 10
                    tokens //= 10
                run = models.Run(
                    id=run_id,
                    kind=kind,
                    workflow_id=issue_id,
                    status="succeeded",
                    created_at=at,
                    updated_at=at + __import__("datetime").timedelta(minutes=1),
                    execution_context=models.TelemetryContext(
                        project_id="scope",
                        issue_id=issue_id,
                        responsible_user_id=actor,
                    ),
                    usage=models.TokenUsage(
                        total_tokens=int(tokens),
                        cost_usd=cost,
                        cost_status="reported",
                    ),
                )
                if not workspace:
                    run.events = [
                        models.RunEvent(
                            id=run_id,
                            node_id=issue_id,
                            type="gate.approved",
                            timestamp=at,
                        )
                    ]
                await st.runs.put_run( run)
            await insert_mr_state(
                st,
                "scope/repo",
                i + 1,
                issue_id=issue_id,
                state="merged",
                target_branch="main",
                merged_at=at + __import__("datetime").timedelta(hours=1),
            )
        for session_id, owner, messages in [
            (
                "scope-chat-a",
                7,
                [
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(role="user", author_id=8),
                ],
            ),
            (
                "scope-chat-b",
                8,
                [models.AssistantMessage(role="user", author_id=8)],
            ),
        ]:
            await st.assistant.put_assistant_session(
                owner,
                models.AssistantSession(
                    id=session_id,
                    project_id="scope",
                    created_at=at,
                    messages=messages,
                ),
            )
        for user, runs, sessions, spaces, cost in [
            ("7", 1, 1, 1, 7.7),
            ("8", 1, 2, 1, 15.4),
            ("", 2, 2, 2, 23.1),
        ]:
            got = await repo.analytics(
                models.AnalyticsFilter(
                    project_id="scope",
                    user_id=user,
                    scope="overview",
                    include_dashboard=True,
                    time_zone="Asia/Shanghai",
                )
            )
            assert not got.data_errors, user
            assert got.dashboard is not None, user
            assert got.dashboard.sop_runs == runs, user
            assert got.dashboard.human_runs == runs, user
            assert got.dashboard.delivered_issues == runs, user
            assert len(got.run_traces) == runs, user
            assert got.activity.sessions == sessions, user
            assert got.summary.conversation_workspaces == spaces, user
            assert abs(got.summary.total_cost_cny - cost) <= 1e-8, user
            assert len(got.dashboard.trend) == 1, user
            assert got.dashboard.trend[0].date == "2026-11-22", user
            assert got.activity_trend[0].date == "2026-11-22", user
            p = got.dashboard.trend[0]
            assert p.sop_runs == runs, user
            assert p.succeeded_runs == runs, user
            assert p.human_runs == runs, user
            if user == "7":
                assert len(got.dashboard.human_nodes) == 1
                assert got.dashboard.human_nodes[0].key == "scope-a/scope-a"
    finally:
        await st.close()


async def test_overview_dashboard_reuses_run_summaries() -> None:
    """The overview+dashboard request must load run summaries once, not per consumer."""
    import datetime as dt

    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 12, 1, 8)
        issue = models.Issue(
            id="issue-reuse",
            project_id="p1",
            kind="requirement",
            assignee_user_id=7,
        )
        await st.issues.put_issue(issue)
        for suffix, owner in (("a", 7), ("b", 7)):
            run = models.Run(
                id="run-reuse-" + suffix,
                status="succeeded",
                created_at=at,
                updated_at=at,
                execution_context=models.TelemetryContext(
                    project_id="p1",
                    issue_id="issue-reuse",
                    responsible_user_id=owner,
                ),
            )
            await st.runs.put_run(run)
        calls = 0
        original = st.runs.run_summaries_for

        async def counted(*args, **kwargs):
            nonlocal calls
            calls += 1
            return await original(*args, **kwargs)

        st.runs.run_summaries_for = counted
        base = {
            "scope": "overview",
            "include_dashboard": True,
            "user_id": "7",
            "grain": "month",
            "time_zone": "UTC",
        }
        out = await repo.analytics(models.AnalyticsFilter(**base))
        assert not out.data_errors
        assert calls == 1

        calls = 0
        out = await repo.analytics(
            models.AnalyticsFilter(
                **base,
                from_=at - dt.timedelta(days=1),
                to=at + dt.timedelta(days=1),
            )
        )
        assert not out.data_errors
        # One windowed load plus one all-time load shared by MR and delivery stats.
        assert calls == 2
    finally:
        await st.close()
