"""Business analytics repository tests."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text
from test_repo_analytics_support import (
    execute,
    fetch_one,
    has_test_mysql,
    insert_mr_state,
    make_repo,
    make_store,
    utc,
    write_issue_raw,
    write_run_raw,
)

from hhcortex.domain import constants, models
from hhcortex.domain.mr import gongfeng_mr_url


async def _check_business_delivery_metrics(st) -> None:
    repo = make_repo(st)
    prefix = "business-delivery-test"
    from_ = utc(2026, 10, 20)
    to = from_ + dt.timedelta(days=1) - dt.timedelta(milliseconds=1)
    projects = [
        models.BusinessDomainProjectUsage(
            project_id=prefix + "-a", business_domain_id=prefix
        ),
        models.BusinessDomainProjectUsage(
            project_id=prefix + "-b", business_domain_id=prefix
        ),
    ]

    def put_issue(
        name: str,
        project: int,
        status: str,
        completed: dt.datetime | None,
        ops: list[models.IssueOperation] | None = None,
    ) -> models.Issue:
        project_id = prefix + "-hidden"
        if project >= 0:
            project_id = projects[project].project_id
        issue = models.Issue(
            id=prefix + "-" + name,
            project_id=project_id,
            status=status,
            kind="requirement",
            source="local",
            completed_at=completed,
            operations=ops or [],
        )
        return issue

    # Persist all historical issues directly (writeIssue equivalent).
    created_issues: dict[str, models.Issue] = {}

    def save_issue(name, project, status, completed, ops=None):
        issue = put_issue(name, project, status, completed, ops)
        created_issues[name] = issue
        return issue

    async def persist_issues() -> None:
        pass

    # Issue definitions are persisted after async helper declarations below.

    def run_model(
        name: str,
        issue: models.Issue,
        status: str,
        start: dt.datetime,
        end: dt.datetime,
        tokens: int,
        nested: bool,
    ) -> models.Run:
        context = models.TelemetryContext(issue_id=issue.id)
        if nested:
            context.parent_run_id = prefix + "-parent"
        finished = start + dt.timedelta(minutes=10)
        return models.Run(
            id=prefix + "-run-" + name,
            workflow_id=prefix,
            status=status,
            created_at=start,
            updated_at=end,
            execution_context=context,
            usage=models.TokenUsage(total_tokens=tokens),
            nodes={
                "work": models.NodeRun(
                    started_at=start,
                    finished_at=finished,
                    status=status,
                )
            },
            events=[
                models.RunEvent(
                    node_id="work",
                    type="node.started",
                    timestamp=start,
                ),
                models.RunEvent(
                    node_id="work",
                    type="node.succeeded",
                    timestamp=finished,
                ),
                models.RunEvent(type="run." + status, timestamp=end),
            ],
        )

    merge_at = from_ + dt.timedelta(hours=17)
    before = from_ - dt.timedelta(milliseconds=1)

    # Build and persist issues.
    a = save_issue("a", 0, "done", from_ + dt.timedelta(hours=2))
    b = save_issue(
        "b",
        0,
        "closed",
        None,
        [
            models.IssueOperation(
                action="close", at=from_ + dt.timedelta(hours=6)
            )
        ],
    )
    c = save_issue("c", 1, "done", None)
    failed = save_issue("failed", 0, "done", None)
    for name, project, status in [
        ("missing", 0, "done"),
        ("open", 0, "in_progress"),
        ("backlog", 1, "todo"),
        ("cancelled", 0, "cancelled"),
    ]:
        save_issue(name, project, status, None)
    outside = save_issue(
        "outside", 0, "done", to + dt.timedelta(hours=1)
    )
    save_issue("hidden", -1, "done", from_ + dt.timedelta(hours=1))
    save_issue(
        "no-start", 1, "completed", from_ + dt.timedelta(hours=16)
    )
    for issue in created_issues.values():
        await write_issue_raw(st, issue)

    # Build and persist runs.
    run_specs = [
        ("a-failed", a, "failed", from_ - dt.timedelta(days=1), from_ - dt.timedelta(hours=23), 10, False),
        ("a-success", a, "succeeded", from_ + dt.timedelta(hours=1), from_ + dt.timedelta(hours=2), 20, False),
        ("a-child", a, "succeeded", from_ + dt.timedelta(hours=1), from_ + dt.timedelta(hours=3), 5, True),
        ("b", b, "succeeded", from_ + dt.timedelta(hours=3), from_ + dt.timedelta(hours=5), 30, False),
        ("c", c, "succeeded", from_ + dt.timedelta(hours=4), from_ + dt.timedelta(hours=14), 40, False),
        ("failed", failed, "failed", from_ + dt.timedelta(hours=1), from_ + dt.timedelta(hours=2), 1, False),
        ("failed-child", failed, "succeeded", from_ + dt.timedelta(hours=3), from_ + dt.timedelta(hours=4), 1, True),
        ("outside", outside, "succeeded", from_ + dt.timedelta(hours=1), from_ + dt.timedelta(hours=2), 900, False),
    ]
    for spec in run_specs:
        await write_run_raw(st, run_model(*spec))

    # MR states.
    for iid, issue_id, at in [
        (1, a.id, merge_at),
        (2, a.id, merge_at),
        (3, b.id, None),
        (4, prefix + "-hidden", merge_at),
        (5, constants.BaselinePromoteIssueID, merge_at),
        (6, a.id, to),
        (7, a.id, before),
    ]:
        await insert_mr_state(
            st,
            prefix + "/repo",
            iid,
            issue_id=issue_id,
            state="merged",
            merged_at=at,
        )
    await execute(
        st,
        "INSERT INTO run_artifacts (id, run_id, node_id, attempt, name, content) "
        "VALUES (:id, :run_id, :node_id, 1, :name, :content)",
        {
            "id": prefix + "-mr-artifact",
            "run_id": prefix + "-run-a-success",
            "node_id": "mr",
            "name": "mr-body",
            "content": gongfeng_mr_url(prefix + "/repo", 1),
        },
    )

    filt = models.AnalyticsFilter(
        from_=from_, to=to, grain="day", time_zone="Asia/Singapore"
    )

    def make_report() -> models.BusinessDomainReport:
        return models.BusinessDomainReport(
            projects=[models.BusinessDomainProjectUsage(**p.__dict__) for p in projects],
            business_domains=[
                models.BusinessDomainUsage(
                    id=prefix,
                    delivery_metrics=models.BusinessDeliveryMetrics(),
                )
            ],
        )

    out = make_report()
    await repo.populate_business_delivery_metrics(out, filt, None, None)
    m = out.delivery_metrics
    assert m.completion_to_merge_samples == 1
    assert m.average_completion_to_merge_ms == 15 * 3600 * 1000
    assert m.completed_issues == 4
    assert m.merged_mrs == 3
    assert m.merged_mrs_missing_time == 1
    assert m.completion_time_missing_issues == 2
    assert m.estimated_completion_issues == 1
    assert m.cycle_samples == 3
    assert m.average_cycle_duration_ms == 13 * 3600 * 1000
    assert m.p50_cycle_duration_ms == 10 * 3600 * 1000
    assert m.p95_cycle_duration_ms == 26 * 3600 * 1000
    assert m.completed_tokens == 105
    assert m.average_tokens_per_completed_issue == 26
    assert m.execution_samples == 3
    assert m.average_execution_duration_ms == 800 * 1000
    assert out.projects[0].delivery_metrics.execution_samples == 2
    assert out.projects[0].delivery_metrics.average_execution_duration_ms == 15 * 60 * 1000
    g = out.business_domains[0].delivery_metrics
    assert g.completed_issues == m.completed_issues
    assert g.average_cycle_duration_ms == m.average_cycle_duration_ms
    assert g.p95_cycle_duration_ms == m.p95_cycle_duration_ms
    assert out.projects[0].delivery_metrics.completed_issues == 2
    assert out.projects[1].delivery_metrics.completed_issues == 2
    assert len(out.delivery_trend) == 2
    assert out.delivery_trend[0].date == "2026-10-20"
    assert out.delivery_trend[0].completed_issues == 3
    assert out.delivery_trend[1].date == "2026-10-21"
    assert out.delivery_trend[1].merged_mrs == 3
    empty = models.BusinessDomainReport()
    await repo.populate_business_delivery_metrics(empty, filt, None, None)
    assert empty.delivery_metrics.completed_issues == 0
    assert len(empty.delivery_trend) == 0
    for grain, want in [("week", "2026-W43"), ("month", "2026-10")]:
        filt.grain = grain
        out = make_report()
        await repo.populate_business_delivery_metrics(out, filt, None, None)
        assert len(out.delivery_trend) == 1
        assert out.delivery_trend[0].date == want
    filt.grain = "day"
    prefetched_runs, prefetched_events = await st.runs.run_summaries_with_events_for(
        models.AnalyticsFilter(
            project_ids=[projects[0].project_id, projects[1].project_id]
        ),
        "",
    )
    assert prefetched_runs
    assert prefetched_events
    reused = make_report()
    await repo.populate_business_delivery_metrics(
        reused, filt, prefetched_runs, prefetched_events
    )
    want_metrics = m
    got_metrics = reused.delivery_metrics
    want_metrics.latest_completed_at = None
    got_metrics.latest_completed_at = None
    assert got_metrics == want_metrics
    assert len(reused.delivery_trend) == 2
    assert reused.delivery_trend[1].merged_mrs == 3


@pytest.mark.parametrize("driver", ["sqlite", "mysql"])
async def test_business_delivery_metrics(driver: str) -> None:
    if driver == "mysql" and not has_test_mysql():
        pytest.skip("requires isolated MySQL")
    if driver == "mysql":
        pytest.skip("MySQL test requires explicit DSN wiring")
    st = await make_store()
    try:
        await _check_business_delivery_metrics(st)
    finally:
        await st.close()


async def test_issue_completion_timestamp_lifecycle() -> None:
    st = await make_store()
    try:
        issue = models.Issue(
            id="completion-lifecycle",
            project_id="platform",
            status="in_progress",
            completed_at=utc(2026, 12, 22) - dt.timedelta(hours=1),
        )
        await st.issues.put_issue(issue)
        stored = await st.issues.issue(issue.id)
        assert stored is not None
        assert stored.completed_at is None
        stored.status = "done"
        await st.issues.put_issue(stored)
        stored = await st.issues.issue(issue.id)
        assert stored is not None
        completed_at = stored.completed_at
        assert completed_at is not None
        stored.title = "edited after completion"
        stored.delivery_updated_at = completed_at + dt.timedelta(hours=1)
        stored.completed_at = completed_at + dt.timedelta(hours=1)
        await st.issues.put_issue(stored)
        stored = await st.issues.issue(issue.id)
        assert stored is not None
        assert stored.completed_at == completed_at
        await st.issues.put_synced_issue(
            models.Issue(
                id=stored.id, project_id=stored.project_id, status="todo"
            )
        )
        stored = await st.issues.issue(issue.id)
        assert stored is not None
        assert stored.completed_at == completed_at
        stored.status = "todo"
        await st.issues.put_issue(stored)
        stored = await st.issues.issue(issue.id)
        assert stored is not None
        assert stored.completed_at is None
        stored.status = "done"
        await st.issues.put_issue(stored)
        stored = await st.issues.issue(issue.id)
        assert stored is not None
        assert stored.completed_at is not None
        assert stored.completed_at >= completed_at
        legacy = models.Issue(
            id="legacy-completed", project_id="platform", status="done"
        )
        await write_issue_raw(st, legacy)
        await st.issues.put_issue(legacy)
        legacy_stored = await st.issues.issue(legacy.id)
        assert legacy_stored is not None
        assert legacy_stored.completed_at is None
    finally:
        await st.close()


async def test_business_domain_report_groups_project_usage_by_domain() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        prefix = "bd-report-test"
        id_ = lambda name: prefix + "-" + name
        at = utc(2026, 9, 1, 8)
        runs = [
            ("p1", "succeeded", 10),
            ("p1", "succeeded", 20),
            ("p2", "failed", 40),
            ("p3", "succeeded", 80),
            ("p4", "succeeded", 160),
        ]
        for i, (project, status, tokens) in enumerate(runs):
            run_at = at + dt.timedelta(hours=i)
            issue_id = id_(f"issue-{i}")
            run = models.Run(
                id=id_(f"run-{i}"),
                workflow_id=id_("wf"),
                status=status,
                created_at=run_at,
                updated_at=run_at,
                execution_context=models.TelemetryContext(
                    project_id=id_(project), issue_id=issue_id
                ),
                usage=models.TokenUsage(total_tokens=tokens),
            )
            await write_run_raw(st, run)
        projects = [
            models.Project(
                id=id_("p1"), name="一号", business_domain_id=id_("dom-a")
            ),
            models.Project(
                id=id_("p2"), name="二号", business_domain_id=id_("dom-a")
            ),
            models.Project(id=id_("p3"), name="未归属"),
            models.Project(
                id=id_("p4"), name="已删业务域", business_domain_id=id_("dom-gone")
            ),
            models.Project(
                id=id_("p5"), name="无运行", business_domain_id=id_("dom-z")
            ),
        ]
        domains = [
            models.BusinessDomain(id=id_("dom-z"), name="Z 业务", active=False),
            models.BusinessDomain(
                id=id_("dom-empty"), name="空业务", active=True
            ),
            models.BusinessDomain(id=id_("dom-a"), name="A 业务", active=True),
        ]
        filt = models.AnalyticsFilter(
            project_ids=[p.id for p in projects],
            from_=at - dt.timedelta(hours=1),
            to=at + dt.timedelta(hours=24),
        )
        report = await repo.business_domain_report(filt, projects, domains)
        assert len(report.projects) == len(projects)
        got_order = [g.id for g in report.business_domains]
        assert got_order == [id_("dom-z"), id_("dom-a"), ""]
        by_id = {g.id: g for g in report.business_domains}
        a = by_id[id_("dom-a")]
        assert (
            a.name,
            a.active,
            a.project_count,
            a.runs,
            a.success,
            a.failed,
            a.tokens,
            a.unique_issues,
        ) == ("A 业务", True, 2, 3, 2, 1, 70, 3)
        z = by_id[id_("dom-z")]
        assert z.name == "Z 业务"
        assert not z.active
        assert z.project_count == 1
        assert z.runs == 0
        assert z.tokens == 0
        assert z.cost_known
        u = by_id[""]
        assert (
            u.name,
            u.active,
            u.project_count,
            u.runs,
            u.tokens,
        ) == ("未分类", True, 1, 1, 80)
        assert all(g.tokens < 160 for g in report.business_domains)
        only = await repo.business_domain_report(
            models.AnalyticsFilter(
                project_ids=[id_("p1")],
                from_=filt.from_,
                to=filt.to,
            ),
            projects,
            domains,
        )
        assert len(only.projects) == 1
        assert len(only.business_domains) == 1
        assert only.business_domains[0].id == id_("dom-a")
        assert only.business_domains[0].project_count == 1
        assert only.business_domains[0].tokens == 30
    finally:
        await st.close()


async def test_business_domain_delivery_batches_and_columns() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        rows = []
        deliveries = []
        for i in range(501):
            project_id = "review-visible"
            if i == 500:
                project_id = "review-hidden"
            issue_id = f"review-batch-{i:03d}"
            rows.append(
                {"id": issue_id, "project_id": project_id, "payload": "{}"}
            )
            deliveries.append(
                models.AnalyticsDelivery(issue_id=issue_id, delivered=True)
            )
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO issues (id, project_id, payload) "
                    "VALUES (:id, :project_id, :payload)"
                ),
                rows,
            )
        selected = await fetch_one(
            st,
            "SELECT id, project_id FROM issues WHERE id = :id",
            {"id": rows[0]["id"]},
        )
        assert selected is not None
        assert selected[0] == rows[0]["id"]
        assert selected[1] == "review-visible"
        deliveries.extend(
            [
                models.AnalyticsDelivery(
                    issue_id=rows[0]["id"], delivered=True
                ),
                models.AnalyticsDelivery(issue_id=rows[1]["id"]),
                models.AnalyticsDelivery(
                    issue_id="review-missing", delivered=True
                ),
            ]
        )
        groups = {
            "review-domain": models.BusinessDomainUsage(id="review-domain")
        }
        await repo.add_business_delivery_counts(
            deliveries, {"review-visible": "review-domain"}, groups
        )
        assert groups["review-domain"].delivered == 501
        await repo.add_business_delivery_counts(deliveries, {}, {})
    finally:
        await st.close()


async def test_analytics_with_prefetched_runs_keeps_time_window() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        prefix = "analytics-prefetch-test"
        project_id = prefix + "-p"
        from_ = utc(2026, 3, 1)
        to = from_ + dt.timedelta(days=1)

        async def put(name: str, start: dt.datetime, end: dt.datetime, status: str) -> None:
            issue_id = f"{prefix}-issue-{name}"
            await write_issue_raw(
                st,
                models.Issue(
                    id=issue_id,
                    project_id=project_id,
                    status="in_progress",
                    kind="requirement",
                    source="local",
                ),
            )
            run_id = f"{prefix}-run-{name}"
            run = models.Run(
                id=run_id,
                workflow_id=prefix,
                status=status,
                created_at=start,
                updated_at=end,
                execution_context=models.TelemetryContext(
                    project_id=project_id, issue_id=issue_id
                ),
                usage=models.TokenUsage(
                    total_tokens=100, input_tokens=50, output_tokens=50
                ),
                nodes={
                    "work": models.NodeRun(
                        started_at=start, finished_at=end, status=status
                    )
                },
                events=[
                    models.RunEvent(
                        node_id="work", type="node.started", timestamp=start
                    ),
                    models.RunEvent(
                        node_id="work", type="node.succeeded", timestamp=end
                    ),
                    models.RunEvent(type="run." + status, timestamp=end),
                ],
            )
            await write_run_raw(st, run)

        await put("inside", from_ + dt.timedelta(hours=1), from_ + dt.timedelta(hours=2), "succeeded")
        await put("edge", to - dt.timedelta(hours=1), to - dt.timedelta(minutes=1), "succeeded")
        await put("before", from_ - dt.timedelta(hours=48), from_ - dt.timedelta(hours=47), "succeeded")
        await put("after", to + dt.timedelta(hours=1), to + dt.timedelta(hours=2), "failed")
        filt = models.AnalyticsFilter(
            project_ids=[project_id],
            from_=from_,
            to=to,
            grain="day",
            time_zone="UTC",
        )
        windowed = await repo.analytics(filt)
        runs, events = await st.runs.run_summaries_with_events_for(
            models.AnalyticsFilter(project_ids=[project_id]), ""
        )
        assert len(runs) == 4
        assert len(events[prefix + "-run-before"]) > 0
        prefetched = await repo.analytics_with_runs(filt, runs)
        assert prefetched.summary.total_runs == 2
        assert prefetched.summary.total_tokens == 200
        assert len(prefetched.trend) == 1
        assert prefetched.trend[0].runs == 2
        assert windowed.summary.total_runs == prefetched.summary.total_runs
        assert windowed.summary.total_tokens == prefetched.summary.total_tokens
        assert windowed.summary.success_rate == prefetched.summary.success_rate
        assert windowed.summary.unique_issues == prefetched.summary.unique_issues
        assert len(windowed.trend) == len(prefetched.trend)
        assert len(windowed.project_usage) == len(prefetched.project_usage)
    finally:
        await st.close()


async def _check_mr_merge_analytics(st) -> None:
    repo = make_repo(st)
    prefix = "mr-metrics-test"
    merge_at = utc(2026, 10, 20, 0, 30)
    checked_at = merge_at + dt.timedelta(hours=48)
    old_run_at = merge_at - dt.timedelta(days=60)
    issues = [
        models.Issue(
            id=prefix + "-requirement",
            project_id=prefix,
            source="tapd",
            kind="requirement",
            title="Multi-repository delivery",
            assignee_user_id=42,
        ),
        models.Issue(
            id=prefix + "-other-project",
            project_id=prefix + "-other",
            source="tapd",
            kind="requirement",
        ),
        models.Issue(
            id=prefix + "-bug",
            project_id=prefix,
            source="gongfeng",
            kind="issue",
        ),
        models.Issue(
            id=prefix + "-no-run",
            project_id=prefix,
            source="local",
            kind="requirement",
            assignee_user_id=99,
        ),
    ]
    for issue in issues:
        await st.issues.put_issue(issue)
    for run_id in [prefix + "-run-1", prefix + "-run-2"]:
        await write_run_raw(
            st,
            models.Run(
                id=run_id,
                workflow_id=prefix + "-workflow",
                status="succeeded",
                execution_context=models.TelemetryContext(
                    project_id=prefix,
                    issue_id=issues[0].id,
                    responsible_user_id=7,
                ),
                created_at=old_run_at,
                updated_at=old_run_at + dt.timedelta(hours=1),
            ),
        )

    async def put_mr(repository: str, iid: int, issue_id: str, state: str, at: dt.datetime | None) -> None:
        await st.delivery.ensure_mr_delivery_state(
            repository, iid, gongfeng_mr_url(repository, iid), issue_id
        )
        await st.delivery.update_mr_delivery_state(
            repository, iid, state, "agentflow/integration", at, checked_at
        )

    repo_a, repo_b = prefix + "/frontend", prefix + "/backend"
    await put_mr(repo_a, 1, issues[0].id, "merged", merge_at)
    await put_mr(repo_b, 1, issues[0].id, "merged", merge_at + dt.timedelta(hours=1))
    await put_mr(repo_a, 2, issues[0].id, "merged", merge_at - dt.timedelta(hours=48))
    await put_mr(repo_a, 3, issues[0].id, "merged", merge_at + dt.timedelta(hours=48))
    await put_mr(repo_a, 4, issues[0].id, "merged", None)
    await put_mr(repo_a, 5, issues[0].id, "opened", None)
    await put_mr(repo_a, 6, issues[0].id, "closed", merge_at)
    await put_mr(repo_a, 7, constants.BaselinePromoteIssueID, "merged", merge_at)
    await put_mr(repo_a, 8, issues[1].id, "merged", merge_at)
    await put_mr(repo_a, 9, issues[2].id, "merged", merge_at)
    await put_mr(repo_a, 10, issues[3].id, "merged", merge_at)
    await put_mr(repo_a, 1, issues[0].id, "merged", None)

    filt = models.AnalyticsFilter(
        project_id=prefix,
        from_=merge_at - dt.timedelta(hours=1),
        to=merge_at + dt.timedelta(hours=24),
        requirements_only=True,
    )
    got = await repo.analytics(filt)
    assert got.summary.total_runs == 0
    assert got.summary.merged_mrs == 3
    assert got.summary.merged_mrs_missing_time == 1
    assert len(got.mr_merges) == 3
    assert len(got.trend) == 1
    assert got.trend[0].date == "2026-10-20"
    assert got.trend[0].merged_mrs == 3
    for mr in got.mr_merges:
        assert mr.merged_at != checked_at
        assert mr.mrurl != ""
        assert mr.issue_id != ""
    cases = [
        ("workflow from old runs", lambda f: setattr(f, "workflow_id", prefix + "-workflow"), 2),
        ("unmatched workflow", lambda f: setattr(f, "workflow_id", "missing-workflow"), 0),
        ("run executor", lambda f: setattr(f, "user_id", "7"), 2),
        ("issue assignee", lambda f: setattr(f, "user_id", "42"), 2),
        ("assignee without run", lambda f: setattr(f, "user_id", "99"), 1),
        ("source", lambda f: setattr(f, "issue_source", "local"), 1),
        ("include bugs", lambda f: setattr(f, "requirements_only", False), 4),
        ("empty allowed projects", lambda f: setattr(f, "project_ids", []), 0),
        ("different allowed project", lambda f: setattr(f, "project_ids", [prefix + "-other"]), 0),
    ]
    for name, edit, want in cases:
        f = models.AnalyticsFilter(**filt.__dict__)
        edit(f)
        snap = await repo.analytics(f)
        assert snap.summary.merged_mrs == want, name
    for grain in ["week", "month"]:
        f = models.AnalyticsFilter(**filt.__dict__)
        f.grain = grain
        snap = await repo.analytics(f)
        want = {"week": "2026-W43", "month": "2026-10"}[grain]
        assert len(snap.trend) == 1
        assert snap.trend[0].date == want
        assert snap.trend[0].merged_mrs == 3
    pending = await st.delivery.mr_delivery_states_needing_refresh(
        checked_at + dt.timedelta(minutes=1)
    )
    needs = {mr.mriid for mr in pending if mr.mr_project == repo_a}
    assert 4 in needs
    assert 5 in needs
    assert 1 not in needs
    assert 6 not in needs
    await put_mr(repo_a, 4, issues[0].id, "merged", merge_at)
    got = await repo.analytics(filt)
    assert got.summary.merged_mrs == 4
    assert got.summary.merged_mrs_missing_time == 0


@pytest.mark.parametrize("driver", ["sqlite", "mysql"])
async def test_mr_merge_analytics(driver: str) -> None:
    if driver == "mysql" and not has_test_mysql():
        pytest.skip("requires isolated MySQL")
    if driver == "mysql":
        pytest.skip("MySQL test requires explicit DSN wiring")
    st = await make_store()
    try:
        await _check_mr_merge_analytics(st)
    finally:
        await st.close()


async def _check_multi_repository_mr_counts(st) -> None:
    repo = make_repo(st)
    prefix = "multi-mr-test"
    at = utc(2026, 10, 20, 8)
    project = models.Project(id=prefix, name="Multi repository")
    await st.projects.put_project(project)
    issue = models.Issue(
        id=prefix + "-issue",
        project_id=prefix,
        status="done",
        kind="requirement",
        completed_at=at + dt.timedelta(minutes=30),
    )
    await write_issue_raw(st, issue)
    a, b = prefix + "/frontend", prefix + "/backend"
    for i in range(2):
        run_id = f"{prefix}-run-{i}"
        completed = at + dt.timedelta(minutes=10 + i * 10)
        run = models.Run(
            id=run_id,
            status="succeeded",
            created_at=at,
            updated_at=at + dt.timedelta(minutes=10),
            execution_context=models.TelemetryContext(
                issue_id=issue.id, project_id=prefix
            ),
            repositories=[
                models.RepositoryContext(gongfeng_project_id=a),
                models.RepositoryContext(gongfeng_project_id=b),
            ],
            artifacts=[
                models.Artifact(
                    id=run_id + "-a",
                    name="mr-body",
                    content=gongfeng_mr_url(a, 1),
                ),
                models.Artifact(
                    id=run_id + "-b",
                    name="mr-body",
                    content=gongfeng_mr_url(b, 1),
                ),
                models.Artifact(
                    id=run_id + "-patch",
                    name="repository-patch",
                    content=gongfeng_mr_url(prefix + "/unrelated", 99),
                ),
            ],
            usage=models.TokenUsage(total_tokens=100),
            events=[models.RunEvent(type="run.succeeded", timestamp=completed)],
        )
        await write_run_raw(st, run)
    for repository in [a, b]:
        await st.delivery.ensure_mr_delivery_state(
            repository, 1, gongfeng_mr_url(repository, 1), issue.id
        )
        merged = at + dt.timedelta(hours=1)
        if repository == b:
            merged = at + dt.timedelta(hours=2)
        await st.delivery.update_mr_delivery_state(
            repository,
            1,
            "merged",
            "master",
            merged,
            at + dt.timedelta(hours=3),
        )
    filt = models.AnalyticsFilter(
        project_id=prefix,
        from_=at - dt.timedelta(hours=1),
        to=at + dt.timedelta(hours=24),
    )
    got = await repo.analytics(filt)
    assert len(got.deliveries) == 1
    assert len(got.deliveries[0].mrs) == 2
    assert got.delivery.total_mrs == 2
    assert got.delivery.mr_merged == 2
    assert got.delivery.with_mr == 1
    assert got.delivery.issues == 1
    assert got.delivery.total_tokens == 200
    assert got.summary.merged_mrs == 2
    report = await repo.business_domain_report(filt, [project], None)
    assert report.delivery_metrics.merged_mrs == 2
    assert report.delivery_metrics.completed_issues == 1
    assert report.delivery_metrics.completion_to_merge_samples == 2
    assert report.delivery_metrics.average_completion_to_merge_ms == 70 * 60 * 1000
    stored = await st.issues.issue(issue.id)
    assert stored is not None
    stored.delivery_mrs = [
        models.DeliveryMR(project=a, iid=1, url=gongfeng_mr_url(a, 1)),
        models.DeliveryMR(project=b, iid=1, url=gongfeng_mr_url(b, 1)),
    ]
    await write_issue_raw(st, stored)
    await execute(st, "DELETE FROM run_artifacts WHERE run_id LIKE :prefix", {"prefix": prefix + "%"})
    got = await repo.analytics(filt)
    assert got.delivery.total_mrs == 2
    assert got.delivery.mr_merged == 2
    assert len(got.deliveries[0].mrs) == 2
    await st.delivery.update_mr_delivery_state(
        b,
        1,
        "merged",
        constants.DefaultIntegrateBranch,
        at + dt.timedelta(hours=1),
        at + dt.timedelta(hours=3),
    )
    got = await repo.analytics(filt)
    assert got.delivery.total_mrs == 2
    assert got.delivery.mr_merged == 1
    assert got.delivery.mr_integrated == 1
    assert got.delivery.issues_with_merged_mr == 1


@pytest.mark.parametrize("driver", ["sqlite", "mysql"])
async def test_analytics_multi_repository_mr_counts(driver: str) -> None:
    if driver == "mysql" and not has_test_mysql():
        pytest.skip("requires isolated MySQL")
    if driver == "mysql":
        pytest.skip("MySQL test requires explicit DSN wiring")
    st = await make_store()
    try:
        await _check_multi_repository_mr_counts(st)
    finally:
        await st.close()