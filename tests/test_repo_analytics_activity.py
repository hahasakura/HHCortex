"""Activity analytics repository tests."""

from __future__ import annotations

from test_repo_analytics_support import (
    fetch_one,
    make_repo,
    make_store,
    utc,
    write_issue_raw,
    write_run_raw,
    write_session_raw,
)

from hhcortex.domain import models
from hhcortex.repo import analytics_activity


async def test_analytics_activity_counts_conversations_requirements_and_sops() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 10, 8, 10)
        for issue in [
            models.Issue(
                id="activity-req",
                project_id="activity",
                kind="requirement",
                source="local",
                assignee_user_id=7,
                created_at=at,
            ),
            models.Issue(
                id="activity-no-run",
                project_id="activity",
                kind="requirement",
                source="local",
                assignee_user_id=8,
                created_at=at,
            ),
            models.Issue(
                id="activity-bug",
                project_id="activity",
                kind="issue",
                source="gongfeng",
                created_at=at,
            ),
            models.Issue(
                id="activity-other",
                project_id="other",
                kind="requirement",
                created_at=at,
            ),
        ]:
            await write_issue_raw(st, issue)
        for run in [
            models.Run(
                id="activity-sop-1",
                execution_context=models.TelemetryContext(
                    project_id="activity", issue_id="activity-req", responsible_user_id=7
                ),
            ),
            models.Run(
                id="activity-sop-2",
                execution_context=models.TelemetryContext(
                    issue_id="activity-req", responsible_user_id=7
                ),
            ),
            models.Run(
                id="activity-group",
                workflow_snapshot=models.WorkflowDefinition(collaboration_mode="group"),
                execution_context=models.TelemetryContext(
                    project_id="activity", issue_id="activity-req"
                ),
            ),
            models.Run(
                id="activity-child",
                execution_context=models.TelemetryContext(
                    project_id="activity",
                    issue_id="activity-req",
                    parent_run_id="activity-sop-1",
                ),
            ),
            models.Run(
                id="activity-ws",
                kind="workspace",
                execution_context=models.TelemetryContext(
                    project_id="activity", issue_id="activity-req"
                ),
            ),
            models.Run(
                id="activity-bug-run",
                execution_context=models.TelemetryContext(
                    project_id="activity", issue_id="activity-bug"
                ),
            ),
        ]:
            run.created_at = at
            run.status = "succeeded"
            await write_run_raw(st, run)
        for session in [
            models.AssistantSession(
                id="activity-collab",
                project_id="activity",
                issue_id="activity-req",
                archived=True,
                created_at=at,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(role="user", author_id=8),
                    models.AssistantMessage(role="user", author_id=8),
                ],
            ),
            models.AssistantSession(
                id="activity-solo",
                project_id="activity",
                created_at=at,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(role="assistant", author_id=8),
                    models.AssistantMessage(role="user", author_id=8, trigger="cron"),
                    models.AssistantMessage(
                        role="user",
                        author_id=8,
                        content="已确认并执行 草稿。请核对这条草稿的保存回执，继续完成原始请求",
                    ),
                ],
            ),
            models.AssistantSession(
                id="activity-other-chat",
                project_id="other",
                created_at=at,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(role="user", author_id=8),
                ],
            ),
            models.AssistantSession(
                id="sop-activity",
                project_id="activity",
                shared=True,
                run_id="activity-sop-1",
                created_at=at,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(role="user", author_id=8),
                ],
            ),
        ]:
            await st.assistant.put_assistant_session(7, session)
        legacy = models.AssistantSession(
            id="activity-legacy",
            user_id=9,
            project_id="activity",
            created_at=utc(2026, 10, 7, 10),
            messages=[
                models.AssistantMessage(role="user", author_id=9),
                models.AssistantMessage(role="user", author_id=8),
            ],
        )
        before = await write_session_raw(st, legacy)
        filt = models.AnalyticsFilter(project_id="activity", scope="overview")
        got = await repo.analytics(filt)
        want = models.AnalyticsActivity(
            sessions=3,
            collaborative_sessions=2,
            requirements=2,
            sop_runs=2,
            session_usage=models.AnalyticsSessionUsage(
                missing_replies=1, undated_replies=1
            ),
        )
        assert not got.data_errors
        assert got.activity == want
        assert len(got.activity_trend) == 2
        assert got.activity_trend[1].date == "2026-10-08"
        assert got.activity_trend[1].sessions == 2
        full = models.AnalyticsFilter(
            project_id="activity", scope=""
        )
        assert (await repo.analytics(full)).activity == want
        cases = [
            (
                "participant",
                models.AnalyticsFilter(project_id="activity", user_id="8"),
                models.AnalyticsActivity(
                    sessions=2, collaborative_sessions=2, requirements=1
                ),
            ),
            (
                "window",
                models.AnalyticsFilter(
                    project_id="activity",
                    from_=at,
                    to=utc(2026, 10, 8, 11),
                ),
                models.AnalyticsActivity(
                    sessions=2,
                    collaborative_sessions=1,
                    requirements=2,
                    sop_runs=2,
                ),
            ),
            (
                "linked-source",
                models.AnalyticsFilter(project_id="activity", issue_source="local"),
                models.AnalyticsActivity(
                    sessions=1,
                    collaborative_sessions=1,
                    requirements=2,
                    sop_runs=2,
                ),
            ),
            (
                "external",
                models.AnalyticsFilter(project_id="activity", origin="external"),
                models.AnalyticsActivity(),
            ),
            (
                "no-projects",
                models.AnalyticsFilter(project_ids=[]),
                models.AnalyticsActivity(),
            ),
        ]
        for name, case_filter, expected in cases:
            snap = await repo.analytics(case_filter)
            assert not snap.data_errors, name
            assert snap.activity == expected, name
        row = await fetch_one(
            st, "SELECT payload FROM assistant_sessions WHERE id = :id", {"id": legacy.id}
        )
        assert row is not None
        assert row[0] == before
    finally:
        await st.close()


async def test_analytics_activity_token_usage_uses_reply_time_and_excludes_inherited_history() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        sept = utc(2026, 9, 1)
        oct_ = utc(2026, 10, 8)
        nov = utc(2026, 11, 3)

        def reply(at, total):
            return models.AssistantMessage(
                role="assistant",
                created_at=at,
                usage=models.TokenUsage(
                    input_tokens=total - 10, output_tokens=10, total_tokens=total
                ),
            )

        root = [
            models.AssistantMessage(role="user", author_id=7, created_at=oct_),
            reply(oct_, 100),
            models.AssistantMessage(role="user", author_id=8, created_at=oct_),
            models.AssistantMessage(
                role="assistant", created_at=oct_, content="legacy reply without usage"
            ),
            reply(nov, 50),
            models.AssistantMessage(
                role="assistant", created_at=oct_, usage=models.TokenUsage()
            ),
            models.AssistantMessage(
                role="user",
                author_id=7,
                created_at=oct_,
                usage=models.TokenUsage(total_tokens=9999),
            ),
        ]
        root[1].usage.cache_read_tokens = 200
        root[1].usage.cache_write_tokens = 10
        sessions = [
            models.AssistantSession(
                id="usage-root",
                user_id=7,
                project_id="usage",
                created_at=sept,
                messages=root,
            ),
            models.AssistantSession(
                id="usage-solo",
                user_id=7,
                project_id="usage",
                created_at=oct_,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    models.AssistantMessage(
                        role="user", author_id=8, trigger="cron"
                    ),
                    models.AssistantMessage(
                        role="assistant",
                        started_at=oct_,
                        usage=models.TokenUsage(
                            input_tokens=10, output_tokens=20
                        ),
                    ),
                ],
            ),
            models.AssistantSession(
                id="usage-fork",
                user_id=9,
                project_id="usage",
                created_at=nov,
                parent_session_id="usage-root",
                fork_message_index=2,
                messages=[
                    *root[:2],
                    models.AssistantMessage(role="user", author_id=9),
                    reply(nov, 70),
                ],
            ),
            models.AssistantSession(
                id="usage-undated",
                user_id=7,
                project_id="usage",
                created_at=sept,
                messages=[
                    models.AssistantMessage(role="user", author_id=7),
                    reply(None, 11),
                ],
            ),
            models.AssistantSession(
                id="usage-other",
                user_id=7,
                project_id="other",
                created_at=oct_,
                messages=[reply(oct_, 9000)],
            ),
            models.AssistantSession(
                id="sop-usage",
                user_id=7,
                project_id="usage",
                created_at=oct_,
                shared=True,
                run_id="sop",
                messages=[reply(oct_, 9000)],
            ),
        ]
        for session in sessions:
            await st.assistant.put_assistant_session(session.user_id, session)
        filt = models.AnalyticsFilter(
            project_id="usage", scope="overview", grain="month"
        )
        got = await repo.analytics(filt)
        assert not got.data_errors
        usage = got.activity.session_usage
        assert usage.tokens == 261
        assert usage.reported_replies == 6
        assert usage.missing_replies == 1
        assert usage.undated_replies == 1
        assert usage.cache_read_tokens == 200
        assert usage.cache_write_tokens == 10
        collab = got.activity.collaborative_usage
        assert collab.tokens == 220
        assert collab.reported_replies == 4
        assert collab.missing_replies == 1
        assert got.summary.total_tokens == 0
        for point in got.activity_trend:
            if point.date == "2026-10":
                assert point.session_usage.tokens == 130
                assert point.collaborative_usage.tokens == 100
                assert point.session_usage.missing_replies == 1
            if point.date == "2026-11":
                assert point.session_usage.tokens == 120
                assert point.collaborative_usage.tokens == 120
        filt.from_ = utc(2026, 11, 1)
        filt.to = utc(2026, 12, 1)
        window = (await repo.analytics(filt)).activity
        assert window.sessions == 1
        assert window.session_usage.tokens == 120
        assert window.collaborative_usage.tokens == 120
        assert window.session_usage.undated_replies == 0
        filt.from_ = None
        filt.to = None
        filt.user_id = "9"
        personal = (await repo.analytics(filt)).activity
        assert personal.sessions == 1
        assert personal.session_usage.tokens == 70
        assert personal.collaborative_usage.tokens == 70
        previous = analytics_activity.no_analytics_usage_projection
        analytics_activity.no_analytics_usage_projection = True
        try:
            filt.user_id = ""
            fallback = await repo.analytics(filt)
            assert not fallback.data_errors
            assert fallback.activity == got.activity
        finally:
            analytics_activity.no_analytics_usage_projection = previous
    finally:
        await st.close()


async def test_analytics_includes_own_projectless_conversations_and_workspaces() -> None:
    st = await make_store()
    try:
        repo = make_repo(st)
        at = utc(2026, 11, 10, 9)
        await st.projects.put_project(
            models.Project(id="p-member", name="Member Project", owner_id=7)
        )
        await st.projects.put_project(
            models.Project(id="p-other", name="Other Project", owner_id=8)
        )
        sessions = [
            models.AssistantSession(
                id="chat-proj-7",
                user_id=7,
                project_id="p-member",
                created_at=at,
                messages=[
                    models.AssistantMessage(role="user", author_id=7, created_at=at),
                    models.AssistantMessage(
                        role="assistant",
                        created_at=at.replace(minute=1),
                        usage=models.TokenUsage(
                            total_tokens=100, input_tokens=60, output_tokens=40
                        ),
                    ),
                ],
            ),
            models.AssistantSession(
                id="chat-personal-7",
                user_id=7,
                project_id="",
                created_at=at.replace(hour=10),
                messages=[
                    models.AssistantMessage(
                        role="user", author_id=7, created_at=at.replace(hour=10)
                    ),
                    models.AssistantMessage(
                        role="assistant",
                        created_at=at.replace(hour=10, minute=1),
                        usage=models.TokenUsage(
                            total_tokens=250, input_tokens=150, output_tokens=100
                        ),
                    ),
                ],
            ),
            models.AssistantSession(
                id="chat-personal-8",
                user_id=8,
                project_id="",
                created_at=at.replace(hour=11),
                messages=[
                    models.AssistantMessage(
                        role="user", author_id=8, created_at=at.replace(hour=11)
                    ),
                    models.AssistantMessage(
                        role="assistant",
                        created_at=at.replace(hour=11, minute=1),
                        usage=models.TokenUsage(total_tokens=900),
                    ),
                ],
            ),
        ]
        for session in sessions:
            await st.assistant.put_assistant_session(session.user_id, session)
        runs = [
            models.Run(
                id="ws-personal-7",
                kind="workspace",
                status="succeeded",
                created_at=at.replace(hour=10),
                updated_at=at.replace(hour=10, minute=1),
                execution_context=models.TelemetryContext(
                    project_id="", responsible_user_id=7
                ),
                usage=models.TokenUsage(
                    total_tokens=400,
                    input_tokens=250,
                    output_tokens=150,
                    cost_usd=1,
                    cost_status="reported",
                ),
            ),
            models.Run(
                id="ws-personal-8",
                kind="workspace",
                status="succeeded",
                created_at=at.replace(hour=11),
                updated_at=at.replace(hour=11, minute=1),
                execution_context=models.TelemetryContext(
                    project_id="", responsible_user_id=8
                ),
                usage=models.TokenUsage(
                    total_tokens=800, cost_usd=2, cost_status="reported"
                ),
            ),
            models.Run(
                id="ws-proj-7",
                kind="workspace",
                status="succeeded",
                created_at=at,
                updated_at=at.replace(minute=1),
                execution_context=models.TelemetryContext(
                    project_id="p-member", responsible_user_id=7
                ),
                usage=models.TokenUsage(
                    total_tokens=300, cost_usd=1, cost_status="reported"
                ),
            ),
        ]
        for run in runs:
            await st.runs.put_run(run)
        own = await repo.analytics(
            models.AnalyticsFilter(
                project_ids=["p-member"],
                user_id="7",
                personal_owner_id=7,
                scope="overview",
                include_dashboard=True,
            )
        )
        assert own.activity.sessions == 2
        assert own.activity.session_usage.tokens == 350
        assert own.summary.conversation_workspaces == 2
        assert own.summary.total_tokens == 700
        assert any(
            p.project_id == "unassigned" and p.tokens == 400
            for p in own.project_usage
        )
        no_projects = await repo.analytics(
            models.AnalyticsFilter(
                project_ids=[],
                user_id="7",
                personal_owner_id=7,
                scope="overview",
                include_dashboard=True,
            )
        )
        assert no_projects.activity.sessions == 1
        assert no_projects.activity.session_usage.tokens == 250
        assert no_projects.summary.conversation_workspaces == 1
        assert no_projects.summary.total_tokens == 400
        other = await repo.analytics(
            models.AnalyticsFilter(
                user_id="8",
                personal_owner_id=-1,
                scope="overview",
                include_dashboard=True,
            )
        )
        assert other.activity.sessions == 0
        assert other.summary.conversation_workspaces == 0
        assert other.summary.total_tokens == 0
    finally:
        await st.close()