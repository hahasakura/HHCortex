"""Schedule service tests."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from collections.abc import AsyncIterator, Callable
from zoneinfo import ZoneInfo

import pytest

from hhcortex import repo, schedule
from hhcortex.domain import issue as issue_domain
from hhcortex.domain import models
from hhcortex.domain import schedule_execution as se

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _shanghai_utc(
    year: int, month: int, day: int, hour: int, minute: int, second: int = 0
) -> dt.datetime:
    return (
        dt.datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI)
        .astimezone(dt.UTC)
        .replace(tzinfo=None)
    )


@pytest.fixture
async def store() -> AsyncIterator[repo.MysqlStore]:
    st = await repo.open_test()
    try:
        yield st
    finally:
        await st.close()


async def _drain_service(svc: schedule.Service, timeout: float = 3.0) -> None:
    tasks = [
        task
        for bucket in (svc._bg_tasks, svc._job_tasks, svc._loose_tasks)
        for task in list(bucket)
        if not task.done()
    ]
    if tasks:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
        )


async def _wait_job_status(
    st: repo.MysqlStore, job_id: str, status: str, timeout: float = 2.0
) -> models.ScheduleJob:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        stored = await st.catalog.schedule_job(job_id)
        if stored is not None and stored.last_status == status:
            return stored
        await asyncio.sleep(0.01)
    pytest.fail(f"job {job_id} did not reach status {status}")


async def _wait_condition(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    pytest.fail("condition not met before timeout")


# ---------------------------------------------------------------------------
# Single-test store helper for parametrized cases that need fresh state.
# ---------------------------------------------------------------------------


async def _fresh_store() -> repo.MysqlStore:
    return await repo.open_test()


# ---------------------------------------------------------------------------
# Dispatch limits and eligibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "want"),
    [
        (0, 10),
        (1, 1),
        (3, 3),
        (10, 10),
        (11, 10),
        (-1, 10),
    ],
    ids=[
        "unconfigured",
        "minimum",
        "custom",
        "maximum",
        "invalidStoredAboveMaximum",
        "invalidStoredNegative",
    ],
)
async def test_run_job_dispatch_limit(limit: int, want: int) -> None:
    st = await _fresh_store()
    try:
        for i in range(15):
            await st.issues.put_issue(
                models.Issue(
                    id=f"issue-{i:02d}", project_id="platform", status="todo"
                )
            )
        job = models.ScheduleJob(
            id="job",
            project_id="platform",
            workflow_id="wf",
            max_dispatch=limit,
            enabled=True,
        )
        await st.catalog.put_schedule_job(job)
        dispatched: dict[str, bool] = {}

        async def dispatch(_job, issue, _origin):
            assert not dispatched.get(issue.id)
            dispatched[issue.id] = True
            await st.tasks.put_task(
                models.Task(
                    id="task-" + issue.id,
                    issue_id=issue.id,
                    workflow_id="wf",
                    status="queued",
                )
            )

        svc = schedule.Service(st, None, dispatch)
        result = await svc.run_job(job.id)
        assert len(dispatched) == want
        assert result.last_dispatched == want
        assert result.last_pulled == 15
        assert result.last_status == "success"

        result = await svc.run_now(job.id)
        remaining = min(want, 15 - want)
        stored = await st.catalog.schedule_job(job.id)
        assert len(dispatched) == want + remaining
        assert result.last_dispatched == remaining
        assert stored is not None and stored.last_dispatched == remaining
    finally:
        await st.close()


async def test_run_job_dispatch_limit_counts_only_successful_dispatches() -> None:
    st = await _fresh_store()
    try:
        specs = [
            ("already-ran", ""),
            ("ignored", "ignored"),
            ("blocked", ""),
            ("duplicate", ""),
            ("unclarified", ""),
            ("first", ""),
            ("second", ""),
            ("later", ""),
        ]
        for i, (issue_id, automation_state) in enumerate(specs):
            issue = models.Issue(id=issue_id, project_id="platform", status="todo")
            issue.number = 100 - i
            issue.automation_state = automation_state
            if issue_id == "blocked":
                issue.repository_id = "blocked-repo"
            await st.issues.put_issue(issue)
        await st.tasks.put_task(
            models.Task(id="existing", issue_id="already-ran", status="completed")
        )
        job = models.ScheduleJob(
            id="job", project_id="platform", workflow_id="wf", max_dispatch=2
        )
        await st.catalog.put_schedule_job(job)
        dispatched: list[str] = []

        async def dispatch(_job, issue, _origin):
            if issue.id == "duplicate":
                raise RuntimeError("已经跑过")
            if issue.id == "unclarified":
                raise RuntimeError("澄清未达标")
            dispatched.append(issue.id)

        svc = schedule.Service(st, None, dispatch)

        async def guard(_job, _issues):
            return {
                "blocked-repo": models.ScheduleJobBlocker(
                    repository_id="blocked-repo", reason="基线冲突"
                )
            }

        svc.set_baseline_guard(guard)
        result = await svc.run_job(job.id)
        assert ",".join(dispatched) == "first,second"
        assert result.last_dispatched == 2
        assert result.last_status == "waiting"
        assert result.last_pulled == 8
    finally:
        await st.close()


async def test_run_job_only_dispatches_eligible_unprocessed_issues() -> None:
    st = await _fresh_store()
    try:
        for issue in [
            models.Issue(
                id="todo",
                project_id="platform",
                source="gongfeng",
                status="todo",
                title="todo",
            ),
            models.Issue(
                id="done",
                project_id="platform",
                source="gongfeng",
                status="done",
                title="done",
            ),
            models.Issue(
                id="ignored",
                project_id="platform",
                source="gongfeng",
                status="todo",
                title="ignored",
                automation_state="ignored",
            ),
            models.Issue(
                id="manual",
                project_id="platform",
                source="gongfeng",
                status="todo",
                title="manual",
            ),
            models.Issue(
                id="other-sop",
                project_id="platform",
                source="gongfeng",
                status="in_progress",
                title="ran another LOOP",
            ),
        ]:
            await st.issues.put_issue(issue)
        await st.tasks.put_task(
            models.Task(
                id="manual-task",
                issue_id="manual",
                run_id="manual-run",
                status="completed",
            )
        )
        await st.tasks.put_task(
            models.Task(
                id="other-task",
                issue_id="other-sop",
                workflow_id="another-sop",
                run_id="other-run",
                status="failed",
            )
        )
        job = models.ScheduleJob(
            id="job",
            name="Gongfeng",
            project_id="platform",
            source="gongfeng",
            workflow_id="wf",
            interval_sec=60,
            enabled=True,
        )
        await st.catalog.put_schedule_job(job)
        dispatched: list[str] = []
        origin = ""

        async def dispatch(_job, issue, trigger_origin):
            nonlocal origin
            dispatched.append(issue.id)
            origin = trigger_origin

        svc = schedule.Service(st, None, dispatch)
        result = await svc.run_job(job.id)
        assert dispatched == ["todo"]
        assert result.last_dispatched == 1
        assert origin == "timer"
    finally:
        await st.close()


async def test_run_now_marks_manual_schedule_trigger() -> None:
    st = await _fresh_store()
    try:
        await st.issues.put_issue(
            models.Issue(id="todo", project_id="platform", source="gongfeng", status="todo")
        )
        job = models.ScheduleJob(
            id="job",
            project_id="platform",
            source="gongfeng",
            workflow_id="wf",
            enabled=True,
        )
        await st.catalog.put_schedule_job(job)
        origin = ""

        async def dispatch(_job, _issue, value):
            nonlocal origin
            origin = value

        svc = schedule.Service(st, None, dispatch)
        await svc.run_now(job.id)
        assert origin == "manual_run"
    finally:
        await st.close()


async def test_run_job_waits_when_baseline_guard_blocks_repo() -> None:
    st = await _fresh_store()
    try:
        await st.projects.put_project(
            models.Project(id="platform", default_repository_id="repo")
        )
        await st.issues.put_issue(
            models.Issue(
                id="todo",
                project_id="platform",
                source="gongfeng",
                status="todo",
                repository_id="repo",
            )
        )
        job = models.ScheduleJob(
            id="job",
            project_id="platform",
            source="gongfeng",
            workflow_id="wf",
            enabled=True,
        )
        await st.catalog.put_schedule_job(job)
        dispatched: list[str] = []

        async def dispatch(_job, issue, _origin):
            dispatched.append(issue.id)

        svc = schedule.Service(st, None, dispatch)

        async def guard(_job, _issues):
            return {
                "repo": models.ScheduleJobBlocker(
                    reason="集成分支 agentflow/integration 与默认分支 master 存在冲突（same.txt）"
                )
            }

        svc.set_baseline_guard(guard)
        result = await svc.run_job(job.id)
        assert dispatched == []
        assert result.last_status == "waiting"
        assert "存在冲突" in result.last_error
        assert len(result.blockers) == 1
        assert result.blockers[0].repository_id == "repo"
        assert result.blockers[0].reason != ""
        assert result.blockers[0].since is not None
    finally:
        await st.close()


async def test_run_job_assistant_prep_before_dispatch() -> None:
    st = await _fresh_store()
    try:
        await st.issues.put_issue(
            models.Issue(id="todo", project_id="platform", source="gongfeng", status="todo")
        )
        job = models.ScheduleJob(
            id="job",
            project_id="platform",
            source="gongfeng",
            workflow_id="wf",
            enabled=True,
            assistant_prompt="标 ignored",
        )
        await st.catalog.put_schedule_job(job)
        dispatched: list[str] = []

        async def dispatch(_job, issue, _origin):
            dispatched.append(issue.id)

        svc = schedule.Service(st, None, dispatch)

        async def prep(_job):
            issue = await st.issues.issue("todo")
            assert issue is not None
            issue.automation_state = "ignored"
            await st.issues.put_issue(issue)
            return "ignored one"

        svc.set_assistant_prep(prep)
        result = await svc.run_job(job.id)
        assert dispatched == []
        assert result.last_assistant_message == "ignored one"
        assert result.last_dispatched == 0
    finally:
        await st.close()


async def test_run_job_skip_dispatch_does_not_start_sop() -> None:
    st = await _fresh_store()
    try:
        await st.issues.put_issue(
            models.Issue(id="todo", project_id="platform", source="gongfeng", status="todo")
        )
        job = models.ScheduleJob(
            id="job",
            project_id="platform",
            skip_dispatch=True,
            enabled=True,
            assistant_prompt="巡检",
        )
        await st.catalog.put_schedule_job(job)
        dispatched: list[str] = []

        async def dispatch(_job, issue, _origin):
            dispatched.append(issue.id)

        svc = schedule.Service(st, None, dispatch)

        async def prep(_job):
            return "inspected"

        svc.set_assistant_prep(prep)
        result = await svc.run_job(job.id)
        assert dispatched == []
        assert result.last_assistant_message == "inspected"
        assert result.last_dispatched == 0
        assert result.last_status == "success"
    finally:
        await st.close()


# ---------------------------------------------------------------------------
# Due-time maths
# ---------------------------------------------------------------------------


def test_job_due_cron() -> None:
    job = models.ScheduleJob(
        enabled=True,
        cron="0 * * * *",
        last_run_at=_shanghai_utc(2026, 9, 14, 10, 0),
    )
    assert not schedule.job_due(job, _shanghai_utc(2026, 9, 14, 10, 30))
    assert schedule.job_due(job, _shanghai_utc(2026, 9, 14, 11, 0))


def test_job_due_cron_first_run_anchors_at_creation() -> None:
    created = _shanghai_utc(2026, 12, 1, 22, 42, 56)
    job = models.ScheduleJob(enabled=True, cron="45 22 1 12 *", created_at=created)
    assert not schedule.job_due(job, created + dt.timedelta(seconds=10))
    assert schedule.job_due(job, _shanghai_utc(2026, 12, 1, 22, 45))
    assert schedule.job_due(job, created + dt.timedelta(hours=1))
    job.enabled = False
    assert not schedule.job_due(job, created + dt.timedelta(hours=1))


def test_job_due_cron_legacy_row_without_created_at() -> None:
    job = models.ScheduleJob(enabled=True, cron="0 9 * * *")
    assert schedule.job_due(job, _now())


def test_job_due_branches() -> None:
    now = dt.datetime(2026, 1, 1, 12, 0, 0)
    tests = [
        (models.ScheduleJob(), False),
        (models.ScheduleJob(enabled=True, last_status="running"), False),
        (models.ScheduleJob(enabled=True), True),
        (
            models.ScheduleJob(
                enabled=True,
                last_run_at=now - dt.timedelta(seconds=31),
                interval_sec=1,
            ),
            True,
        ),
        (
            models.ScheduleJob(
                enabled=True,
                last_run_at=now - dt.timedelta(seconds=29),
                interval_sec=1,
            ),
            False,
        ),
        (
            models.ScheduleJob(
                enabled=True,
                cron="bad",
                last_run_at=now - dt.timedelta(hours=1),
            ),
            False,
        ),
        (
            models.ScheduleJob(
                enabled=True,
                cron="* * * * *",
                last_run_at=now - dt.timedelta(minutes=2),
            ),
            True,
        ),
    ]
    for i, (job, due) in enumerate(tests):
        assert schedule.job_due(job, now) == due, f"case {i}"


def test_job_due_skips_running() -> None:
    job = models.ScheduleJob(
        enabled=True,
        interval_sec=30,
        last_status="running",
        last_run_at=_now() - dt.timedelta(hours=1),
    )
    assert not schedule.job_due(job, _now())


async def test_new_job_waits_one_period_before_first_run(
    store: repo.MysqlStore,
) -> None:
    for job in [
        models.ScheduleJob(id="hourly", name="Hourly", enabled=True, interval_sec=3600),
        models.ScheduleJob(id="cron", name="Cron", enabled=True, cron="0 * * * *"),
    ]:
        await store.catalog.put_schedule_job(job)
        saved = await store.catalog.schedule_job(job.id)
        assert saved is not None
        assert saved.enabled_at is not None
        assert saved.last_run_at is None
        svc = schedule.Service(store, None, None)
        with pytest.raises(schedule.ScheduleNotDueError):
            await svc.claim_job(job.id, saved.enabled_at + dt.timedelta(seconds=1))
        next_dt, ok = schedule.next_run_at(saved)
        assert ok and next_dt is not None
        assert next_dt > saved.enabled_at
        assert next_dt - saved.enabled_at <= dt.timedelta(hours=1)
        with pytest.raises(schedule.ScheduleNotDueError):
            await svc.claim_job(job.id, next_dt - dt.timedelta(seconds=1))
        with pytest.raises(schedule.ScheduleNotDueError):
            await schedule.Service(store, None, None).claim_job(
                job.id, next_dt - dt.timedelta(seconds=1)
            )
        claimed = await svc.claim_job(job.id, next_dt)
        assert claimed.id == job.id


async def test_reenabled_job_restarts_its_period(store: repo.MysqlStore) -> None:
    last_run = _now() - dt.timedelta(hours=48)
    await store.catalog.put_schedule_job(
        models.ScheduleJob(
            id="job",
            name="Job",
            enabled=False,
            interval_sec=3600,
            last_run_at=last_run,
            last_status="success",
        )
    )
    saved = await store.catalog.schedule_job("job")
    assert saved is not None and saved.enabled_at is None
    enabled = await store.catalog.set_schedule_job_enabled("job", True)
    assert enabled.enabled_at is not None
    svc = schedule.Service(store, None, None)
    with pytest.raises(schedule.ScheduleNotDueError):
        await svc.claim_job("job", enabled.enabled_at + dt.timedelta(minutes=1))
    stored = await store.catalog.schedule_job("job")
    assert stored is not None
    stored.name = "Renamed"
    await store.catalog.put_schedule_job(stored)
    again = await store.catalog.schedule_job("job")
    assert again is not None
    assert again.enabled_at == enabled.enabled_at
    assert again.next_run_at is None
    claimed = await svc.claim_job("job", enabled.enabled_at + dt.timedelta(hours=1))
    assert claimed.id == "job"
    disabled = await store.catalog.set_schedule_job_enabled("job", False)
    assert schedule.next_run_at(disabled) == (None, False)


def test_next_run_at_falls_back_to_created_at_for_legacy_jobs() -> None:
    created = dt.datetime(2026, 9, 1, 0, 0, 0)
    job = models.ScheduleJob(enabled=True, interval_sec=3600, created_at=created)
    next_dt, ok = schedule.next_run_at(job)
    assert ok and next_dt == created + dt.timedelta(hours=1)
    assert not schedule.job_due(job, created + dt.timedelta(minutes=30))
    assert schedule.job_due(job, created + dt.timedelta(hours=1))
    assert schedule.next_run_at(
        models.ScheduleJob(enabled=True, cron="bad", created_at=created)
    ) == (None, False)


def test_next_run_at_uses_the_later_anchor() -> None:
    last = dt.datetime(2026, 11, 1, 10, 0, 0)
    enabled = last + dt.timedelta(hours=6)
    job = models.ScheduleJob(
        enabled=True, interval_sec=3600, last_run_at=last, enabled_at=enabled
    )
    next_dt, ok = schedule.next_run_at(job)
    assert ok and next_dt == enabled + dt.timedelta(hours=1)
    job.last_run_at = enabled + dt.timedelta(hours=2)
    next_dt, ok = schedule.next_run_at(job)
    assert ok and next_dt == job.last_run_at + dt.timedelta(hours=1)
    job.last_run_at = last
    job.cron = "0 * * * *"
    next_dt, ok = schedule.next_run_at(job)
    assert ok and next_dt is not None
    assert next_dt > enabled
    assert next_dt - enabled <= dt.timedelta(hours=1)
    assert not schedule.job_due(job, enabled + dt.timedelta(minutes=1))


# ---------------------------------------------------------------------------
# Issue matching / eligibility
# ---------------------------------------------------------------------------


async def test_matching_issues_uses_current_project(store: repo.MysqlStore) -> None:
    for issue in [
        models.Issue(
            id="tapd-current",
            project_id="platform",
            source="tapd",
            status="todo",
            title="current",
        ),
        models.Issue(
            id="gongfeng-same",
            project_id="platform",
            source="gongfeng",
            status="todo",
            title="same project",
        ),
        models.Issue(
            id="tapd-other-project",
            project_id="other",
            source="tapd",
            status="todo",
            title="other project",
        ),
    ]:
        await store.issues.put_issue(issue)
    svc = schedule.Service(store, None, None)
    issues = await svc.matching_issues(models.ScheduleJob(project_id="platform"))
    ids = {issue.id for issue in issues}
    assert len(issues) == 2
    assert ids == {"tapd-current", "gongfeng-same"}

    gongfeng = {
        issue.id
        for issue in await svc.matching_issues(
            models.ScheduleJob(project_id="platform", source="gongfeng")
        )
    }
    assert gongfeng == {"gongfeng-same"}
    tapd = {
        issue.id
        for issue in await svc.matching_issues(
            models.ScheduleJob(project_id="platform", source="tapd")
        )
    }
    assert tapd == {"tapd-current"}


async def test_matching_issues_filters_statuses(store: repo.MysqlStore) -> None:
    for issue in [
        models.Issue(id="backlog", project_id="platform", status="backlog"),
        models.Issue(id="todo", project_id="platform", status="todo"),
        models.Issue(id="running", project_id="platform", status="in_progress"),
        models.Issue(id="blocked", project_id="platform", status="blocked"),
    ]:
        await store.issues.put_issue(issue)
    svc = schedule.Service(store, None, None)

    async def ids_of(job: models.ScheduleJob) -> set[str]:
        return {issue.id for issue in await svc.matching_issues(job)}

    default = await ids_of(models.ScheduleJob(project_id="platform"))
    assert default == {"backlog", "todo", "running", "blocked"}
    narrow = await ids_of(
        models.ScheduleJob(
            project_id="platform", issue_statuses=["backlog", "todo"]
        )
    )
    assert narrow == {"backlog", "todo"}
    custom = await ids_of(
        models.ScheduleJob(
            project_id="platform", issue_statuses=["in_progress", "blocked"]
        )
    )
    assert custom == {"running", "blocked"}


async def test_run_job_honors_selected_issue_statuses(store: repo.MysqlStore) -> None:
    for issue in [
        models.Issue(
            id="todo", project_id="platform", source="gongfeng", status="todo"
        ),
        models.Issue(
            id="running",
            project_id="platform",
            source="gongfeng",
            status="in_progress",
        ),
    ]:
        await store.issues.put_issue(issue)
    job = models.ScheduleJob(
        id="job",
        project_id="platform",
        workflow_id="wf",
        issue_statuses=["in_progress"],
        enabled=True,
    )
    await store.catalog.put_schedule_job(job)
    dispatched: list[str] = []

    async def dispatch(_job, issue, _origin):
        dispatched.append(issue.id)

    svc = schedule.Service(store, None, dispatch)
    result = await svc.run_job(job.id)
    assert dispatched == ["running"]
    assert result.last_pulled == 1
    assert result.last_dispatched == 1


async def test_run_job_honors_source_filter(store: repo.MysqlStore) -> None:
    for issue in [
        models.Issue(id="gf", project_id="platform", source="gongfeng", status="todo"),
        models.Issue(id="tapd", project_id="platform", source="tapd", status="todo"),
        models.Issue(id="local", project_id="platform", source="local", status="todo"),
    ]:
        await store.issues.put_issue(issue)
    job = models.ScheduleJob(
        id="job",
        project_id="platform",
        source="gongfeng",
        workflow_id="wf",
        issue_statuses=["todo"],
        enabled=True,
    )
    await store.catalog.put_schedule_job(job)
    dispatched: list[str] = []

    async def dispatch(_job, issue, _origin):
        dispatched.append(issue.id)

    svc = schedule.Service(store, None, dispatch)
    result = await svc.run_job(job.id)
    assert dispatched == ["gf"]
    assert result.last_pulled == 1
    assert result.last_dispatched == 1


async def test_run_job_dispatches_requirements_without_clarification_gate(
    store: repo.MysqlStore,
) -> None:
    for issue in [
        models.Issue(
            id="thin-req",
            project_id="platform",
            kind="requirement",
            source="tapd",
            status="todo",
            workflow_id="wf",
            clarification=models.ClarificationAssessment(
                status=issue_domain.ClarificationNeedsUser, gated=True
            ),
        ),
        models.Issue(
            id="sync-req",
            project_id="platform",
            kind="requirement",
            source="tapd",
            status="todo",
            workflow_id="wf",
            clarification=models.ClarificationAssessment(
                status=issue_domain.ClarificationNeedsUser
            ),
        ),
        models.Issue(
            id="ready-req",
            project_id="platform",
            kind="requirement",
            source="tapd",
            status="todo",
            workflow_id="wf",
            clarification=models.ClarificationAssessment(
                status=issue_domain.ClarificationReady, gated=True
            ),
        ),
        models.Issue(
            id="bug",
            project_id="platform",
            kind="issue",
            source="gongfeng",
            status="todo",
            workflow_id="wf",
        ),
    ]:
        await store.issues.put_issue(issue)
    job = models.ScheduleJob(
        id="job", project_id="platform", workflow_id="wf", enabled=True
    )
    await store.catalog.put_schedule_job(job)
    dispatched: list[str] = []

    async def dispatch(_job, issue, _origin):
        dispatched.append(issue.id)

    svc = schedule.Service(store, None, dispatch)
    result = await svc.run_job(job.id)
    assert result.last_status == "success"
    assert result.last_dispatched == 4
    assert set(dispatched) == {"thin-req", "sync-req", "ready-req", "bug"}


async def test_eligible_issues_filters_undispatchable(store: repo.MysqlStore) -> None:
    await store.tasks.put_task(
        models.Task(id="t", issue_id="has-task", run_id="r", status="completed")
    )
    svc = schedule.Service(store, None, None)
    matched = [
        models.Issue(id="ok", status="todo"),
        models.Issue(id="has-task", status="todo"),
        models.Issue(id="merged", status="todo", delivery_state="merged"),
        models.Issue(
            id="gf-closed",
            status="todo",
            source="gongfeng",
            external_ref=models.ExternalRef(external_state="closed"),
        ),
        models.Issue(id="done", status="done"),
        models.Issue(id="closed", status="closed"),
        models.Issue(id="cancelled", status="cancelled"),
        models.Issue(id="ignored", status="todo", automation_state="ignored"),
        models.Issue(id="own-wf", status="todo", workflow_id="issue-wf"),
    ]

    async def ids_of(job: models.ScheduleJob) -> list[str]:
        return [issue.id for issue in await svc.eligible_issues(job, matched)]

    assert await ids_of(models.ScheduleJob(workflow_id="wf")) == ["ok", "own-wf"]
    assert await ids_of(models.ScheduleJob(use_issue_workflow=True)) == ["own-wf"]


async def test_issue_blocked(store: repo.MysqlStore) -> None:
    await store.projects.put_project(
        models.Project(id="p", name="P", default_repository_id="default")
    )
    blocked = {
        "b": models.ScheduleJobBlocker(reason="conflict"),
        "default": models.ScheduleJobBlocker(reason="conflict"),
    }
    tests = [
        (models.Issue(id="single-free", repository_id="a"), False),
        (
            models.Issue(id="multi-one-blocked", repository_ids=["a", "b"]),
            True,
        ),
        (models.Issue(id="project-default", project_id="p"), True),
        (models.Issue(id="no-repo", project_id="missing"), False),
    ]
    for issue, want in tests:
        assert await schedule.issue_blocked(store, issue, blocked) == want, issue.id
        assert not await schedule.issue_blocked(store, issue, None), issue.id


# ---------------------------------------------------------------------------
# Running state, asynchronous execution and recovery
# ---------------------------------------------------------------------------


async def test_run_job_persists_running_status(store: repo.MysqlStore) -> None:
    job = models.ScheduleJob(
        id="job",
        project_id="platform",
        skip_dispatch=True,
        enabled=True,
        assistant_prompt="巡检",
    )
    await store.catalog.put_schedule_job(job)
    started = asyncio.Event()
    release = asyncio.Event()

    async def prep(_job):
        started.set()
        await release.wait()
        return "done"

    svc = schedule.Service(store, None, None)
    svc.set_assistant_prep(prep)
    task = asyncio.create_task(svc.run_job(job.id))
    await asyncio.wait_for(started.wait(), timeout=2)
    current = await store.catalog.schedule_job(job.id)
    assert current is not None
    assert current.last_status == "running"
    assert current.last_run_at is not None
    release.set()
    result = await task
    assert result.last_status == "success"
    assert result.last_assistant_message == "done"


async def test_start_now_returns_before_completion(store: repo.MysqlStore) -> None:
    job = models.ScheduleJob(
        id="job",
        project_id="platform",
        skip_dispatch=True,
        enabled=True,
        assistant_prompt="巡检",
    )
    await store.catalog.put_schedule_job(job)
    started = asyncio.Event()
    release = asyncio.Event()

    async def prep(_job):
        started.set()
        await release.wait()
        return "inspected"

    svc = schedule.Service(store, None, None)
    svc.set_assistant_prep(prep)
    got = await svc.start_now(job.id)
    assert got.last_status == "running"
    await asyncio.wait_for(started.wait(), timeout=2)
    current = await store.catalog.schedule_job(job.id)
    assert current is not None and current.last_status == "running"
    release.set()
    await _wait_job_status(store, job.id, "success")
    current = await store.catalog.schedule_job(job.id)
    assert current is not None and current.last_assistant_message == "inspected"
    await _wait_condition(lambda: not svc._running)


async def test_start_now_runs_different_jobs_concurrently(
    store: repo.MysqlStore,
) -> None:
    first = models.ScheduleJob(
        id="job-a",
        project_id="platform",
        skip_dispatch=True,
        enabled=True,
        assistant_prompt="a",
    )
    second = models.ScheduleJob(
        id="job-b",
        project_id="platform",
        skip_dispatch=True,
        enabled=True,
        assistant_prompt="b",
    )
    await store.catalog.put_schedule_job(first)
    await store.catalog.put_schedule_job(second)
    started: asyncio.Queue[str] = asyncio.Queue()
    release = asyncio.Event()

    async def prep(job):
        await started.put(job.id)
        await release.wait()
        return "ok"

    svc = schedule.Service(store, None, None)
    svc.set_assistant_prep(prep)
    await svc.start_now(first.id)
    await svc.start_now(second.id)
    seen: set[str] = set()
    while len(seen) < 2:
        seen.add(await asyncio.wait_for(started.get(), timeout=2))
    with pytest.raises(schedule.ScheduleAlreadyRunningError) as caught:
        await svc.start_now(first.id)
    got = caught.value.job
    assert got.id == first.id
    assert got.last_status == "running"
    release.set()
    await _wait_job_status(store, first.id, "success")
    await _wait_job_status(store, second.id, "success")
    await _wait_condition(lambda: not svc._running)


async def test_dispatch_is_serialized_across_jobs(store: repo.MysqlStore) -> None:
    workflow = models.WorkflowDefinition(
        id="wf",
        project_id="platform",
        name="wf",
        version=1,
        sandbox_profile_id="test-native",
        nodes=[
            models.WorkflowNode(
                id="n", name="n", type="approval", max_attempts=1
            )
        ],
    )
    await store.catalog.put_workflow(workflow)
    await store.issues.put_issue(
        models.Issue(
            id="shared-issue", project_id="platform", title="t", status="todo"
        )
    )
    for job_id in ("trigger-a", "trigger-b"):
        await store.catalog.put_schedule_job(
            models.ScheduleJob(
                id=job_id,
                project_id="platform",
                enabled=True,
                workflow_id="wf",
                issue_statuses=["todo"],
            )
        )
    active = 0
    max_active = 0

    async def dispatch(_job, _issue, _origin):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1

    svc = schedule.Service(store, None, dispatch)
    await asyncio.gather(svc.run_now("trigger-a"), svc.run_now("trigger-b"))
    assert max_active == 1


async def test_recover_interrupted_jobs(store: repo.MysqlStore) -> None:
    job = models.ScheduleJob(
        id="job",
        name="stale",
        last_status="running",
        last_error="",
        enabled=True,
        interval_sec=3600,
    )
    await store.catalog.put_schedule_job(job)
    svc = schedule.Service(store, None, None)
    await svc.recover_interrupted_jobs()
    got = await store.catalog.schedule_job(job.id)
    assert got is not None
    assert got.last_status == "failed"
    assert "服务重启" in got.last_error


async def test_start_and_immediate_stop(store: repo.MysqlStore) -> None:
    await store.projects.put_project(
        models.Project(id="cvs-project", name="P", default_repository_id="repo")
    )
    got = await schedule.issue_repository_ids(
        store, models.Issue(project_id="cvs-project")
    )
    assert got == ["repo"]
    got = await schedule.issue_repository_ids(
        store, models.Issue(repository_ids=["a", "b"])
    )
    assert len(got) == 2
    await store.catalog.put_schedule_job(
        models.ScheduleJob(
            id="cvs-interrupted",
            name="Interrupted",
            project_id="cvs-project",
            last_status="running",
        )
    )
    await store.catalog.put_schedule_job(
        models.ScheduleJob(
            id="cvs-idle",
            name="Idle",
            project_id="cvs-project",
            last_status="success",
        )
    )
    svc = schedule.Service(store, None, None)
    svc.start()
    svc.stop()
    await _wait_job_status(store, "cvs-interrupted", "failed")
    await _drain_service(svc)


async def test_start_after_stop_before_recovery() -> None:
    svc = schedule.Service()
    gate = asyncio.Event()
    svc.start_after(gate)
    svc.start_after(gate)
    svc.stop()
    svc.stop()
    await asyncio.sleep(0)


async def test_claim_rejects_persisted_running_regardless_of_age(
    store: repo.MysqlStore,
) -> None:
    svc = schedule.Service(store, None, None)
    for age in [
        dt.timedelta(0),
        dt.timedelta(minutes=20),
        dt.timedelta(minutes=180),
        dt.timedelta(hours=4),
    ]:
        job = models.ScheduleJob(
            id="job", last_status="running", last_run_at=_now() - age
        )
        await store.catalog.put_schedule_job(job)
        with pytest.raises(schedule.ScheduleAlreadyRunningError) as caught:
            await svc.start_now(job.id)
        assert caught.value.job.last_status == "running"


@pytest.mark.parametrize("status", ["success", "failed"])
async def test_cron_drops_occurrences_during_run(status: str) -> None:
    st = await _fresh_store()
    try:
        start = dt.datetime.now(dt.UTC).replace(
            tzinfo=None, minute=0, second=0, microsecond=0
        ) + dt.timedelta(hours=2)
        finish = start + dt.timedelta(minutes=150)
        job = models.ScheduleJob(
            id="job",
            enabled=True,
            cron="0 * * * *",
            last_status=status,
            last_run_at=start,
        )
        other = models.ScheduleJob(
            id="other",
            enabled=True,
            cron="0 * * * *",
            last_run_at=start - dt.timedelta(hours=2),
        )
        for value in (job, other):
            await st.catalog.put_schedule_job(value)
        svc = schedule.Service(st, None, None)
        svc._last_finished_at[job.id] = finish
        for moment in (finish, start + dt.timedelta(minutes=179)):
            with pytest.raises(schedule.ScheduleNotDueError):
                await svc.claim_job(job.id, moment)
        await svc.claim_job(job.id, start + dt.timedelta(minutes=180))
        await svc.claim_job(other.id, finish)
        got = await st.catalog.schedule_job(job.id)
        assert got is not None
        assert got.last_run_at != start
    finally:
        await st.close()


async def test_timer_runs_async_and_skips_overlap(store: repo.MysqlStore) -> None:
    job = models.ScheduleJob(
        id="job",
        enabled=True,
        cron="* * * * *",
        skip_dispatch=True,
        assistant_prompt="inspect",
    )
    await store.catalog.put_schedule_job(job)
    started = asyncio.Event()
    unblock = asyncio.Event()
    calls: list[str] = []

    async def prep(dispatched_job):
        calls.append(dispatched_job.id)
        started.set()
        await unblock.wait()
        return "ok"

    svc = schedule.Service(store, None, None)
    svc.set_assistant_prep(prep)
    try:
        await asyncio.wait_for(
            svc.run_due_jobs_at(_now() + dt.timedelta(minutes=2)), timeout=2
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        before = await store.catalog.schedule_job(job.id)
        assert before is not None
        assert before.last_run_at is not None
        await svc.run_due_jobs_at(before.last_run_at + dt.timedelta(hours=2))
        after = await store.catalog.schedule_job(job.id)
        assert after is not None
        assert after.last_status == "running"
        assert after.last_run_at == before.last_run_at
        assert len(calls) == 1
    finally:
        unblock.set()
        await _wait_condition(lambda: not svc._running)
        await _drain_service(svc)


async def test_start_after_defers_interrupted_job_recovery_until_gate_closes(
    store: repo.MysqlStore,
) -> None:
    job = models.ScheduleJob(
        id="job",
        project_id="platform",
        source="gongfeng",
        workflow_id="wf",
        enabled=True,
        last_status="running",
    )
    await store.catalog.put_schedule_job(job)

    async def dispatch(_job, _issue, _origin):
        return None

    svc = schedule.Service(store, None, dispatch)
    gate = asyncio.Event()
    svc.start_after(gate)
    try:
        await asyncio.sleep(0.05)
        got = await store.catalog.schedule_job(job.id)
        assert got is not None and got.last_status == "running"
        gate.set()
        await _wait_job_status(store, job.id, "failed")
    finally:
        svc.stop()
        svc.stop()
        await _drain_service(svc)


# ---------------------------------------------------------------------------
# Blocker helpers
# ---------------------------------------------------------------------------


def test_blocker_helpers() -> None:
    now = _now()
    old = now - dt.timedelta(hours=1)
    blocked = {
        "b": models.ScheduleJobBlocker(reason="same"),
        "a": models.ScheduleJobBlocker(repository_id="a", reason=" same "),
        "c": models.ScheduleJobBlocker(reason=""),
    }
    assert schedule.join_block_reasons(blocked) == "same"
    merged = schedule.merge_blockers(
        [models.ScheduleJobBlocker(repository_id="a", since=old)], blocked, now
    )
    assert len(merged) == 3
    assert merged[0].repository_id == "a"
    assert merged[0].since == old
    assert merged[1].since == now


# ---------------------------------------------------------------------------
# Execution history
# ---------------------------------------------------------------------------


async def test_executions_record_each_run_with_trace(store: repo.MysqlStore) -> None:
    for issue_id in ("issue-a", "issue-b"):
        await store.issues.put_issue(
            models.Issue(
                id=issue_id, title="title " + issue_id, project_id="platform", status="todo"
            )
        )
    job = models.ScheduleJob(
        id="job",
        name="触发配置",
        project_id="platform",
        workflow_id="wf",
        enabled=True,
    )
    await store.catalog.put_schedule_job(job)
    fail = [False]

    async def run_dispatch(_job, issue, _origin):
        if fail[0]:
            return "", RuntimeError("engine down")
        await store.tasks.put_task(
            models.Task(
                id="task-" + issue.id,
                issue_id=issue.id,
                workflow_id="wf",
                status="queued",
            )
        )
        return "run-" + issue.id, None

    svc = schedule.Service(store, None, None)
    svc.set_run_dispatcher(run_dispatch)

    first = await svc.run_now(job.id)
    assert first.last_status == "success"
    assert first.last_trace_id != ""
    await store.issues.put_issue(
        models.Issue(id="issue-c", project_id="platform", status="todo")
    )
    fail[0] = True
    with pytest.raises(schedule.ScheduleRunError) as caught:
        await svc.run_job(job.id)
    second = caught.value.job
    assert second.last_status == "failed"
    assert second.last_trace_id != ""
    assert second.last_trace_id != first.last_trace_id

    got = await store.catalog.schedule_job_executions(
        repo.ScheduleJobExecutionQuery(job_ids=[job.id])
    )
    assert len(got) == 2
    failed, ok = got[0], got[1]
    assert failed.trace_id == second.last_trace_id
    assert failed.status == "failed"
    assert failed.error == "engine down"
    assert failed.trigger_origin == "timer"
    assert failed.finished_at is not None
    assert failed.job_kind == "trigger"
    assert ok.trace_id == first.last_trace_id
    assert ok.status == "success"
    assert ok.dispatched == 2
    assert ok.trigger_origin == "manual_run"
    assert len(ok.runs) == 2
    assert ok.runs[0].run_id != ""
    assert ok.runs[0].issue_title != ""
    by_trace = await store.catalog.schedule_job_executions(
        repo.ScheduleJobExecutionQuery(trace_id=first.last_trace_id)
    )
    assert len(by_trace) == 1
    assert by_trace[0].id == ok.id
    only_failed = await store.catalog.schedule_job_executions(
        repo.ScheduleJobExecutionQuery(job_ids=[job.id], status="failed")
    )
    assert len(only_failed) == 1


async def test_recover_fails_executions_from_stopped_process(
    store: repo.MysqlStore,
) -> None:
    before = _now() - dt.timedelta(minutes=1)
    job = models.ScheduleJob(
        id="job",
        name="AI",
        project_id="platform",
        skip_dispatch=True,
        assistant_prompt="p",
        enabled=True,
        last_status="running",
        last_run_at=before,
        last_trace_id="trace-old",
    )
    await store.catalog.put_schedule_job(job)
    for execution in [
        models.ScheduleJobExecution(
            job_id="job", trace_id="trace-old", status="running", started_at=before
        ),
        models.ScheduleJobExecution(
            job_id="job",
            trace_id="trace-new",
            status="running",
            started_at=_now() + dt.timedelta(minutes=1),
        ),
    ]:
        await store.catalog.put_schedule_job_execution(execution)
    svc = schedule.Service(store, None, None)
    svc._started_at = _now()
    await svc.recover_interrupted_jobs()

    old = await store.catalog.schedule_job_execution(
        se.schedule_job_execution_id("trace-old")
    )
    assert old is not None
    assert old.status == "failed"
    assert old.error == schedule.INTERRUPTED_REASON
    assert old.finished_at is not None
    current = await store.catalog.schedule_job_execution(
        se.schedule_job_execution_id("trace-new")
    )
    assert current is not None and current.status == "running"
    stored = await store.catalog.schedule_job("job")
    assert stored is not None
    assert stored.last_status == "failed"
    assert stored.last_trace_id == "trace-old"


async def test_interrupted_execution_keeps_its_conversation(
    store: repo.MysqlStore,
) -> None:
    job = models.ScheduleJob(
        id="job",
        name="AI",
        project_id="platform",
        skip_dispatch=True,
        assistant_prompt="p",
        enabled=True,
        interval_sec=3600,
        session_mode=se.ScheduleSessionFixed,
    )
    await store.catalog.put_schedule_job(job)
    svc = schedule.Service(store, None, None)
    opened = asyncio.Event()
    release = asyncio.Event()
    done = asyncio.Event()

    async def prep(_job, report):
        await report("chat-live")
        opened.set()
        await release.wait()
        return schedule.AssistantRunResult(session_id="chat-live")

    svc.set_assistant_session_prep(prep)
    claimed = await svc.claim_job("job")

    async def run() -> None:
        try:
            await svc._execute(claimed, "manual_run")
        finally:
            done.set()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(opened.wait(), timeout=2)
        execution = await store.catalog.schedule_job_execution(
            se.schedule_job_execution_id(claimed.last_trace_id)
        )
        assert execution is not None
        assert execution.status == "running"
        assert execution.session_id == "chat-live"
        stored = await store.catalog.schedule_job("job")
        assert stored is not None
        assert stored.last_session_id == "chat-live"
        assert stored.fixed_session_id == "chat-live"
        assert stored.last_status == "running"

        stored.assistant_prompt = "edited"
        await store.catalog.put_schedule_job(stored)
        await store.catalog.save_schedule_job_run_session(
            "job", claimed.last_run_at, "chat-again"
        )
        again = await store.catalog.schedule_job("job")
        assert again is not None
        assert again.assistant_prompt == "edited"
        assert again.last_session_id == "chat-again"
        await store.catalog.save_schedule_job_run_session(
            "job", claimed.last_run_at - dt.timedelta(hours=1), "chat-stale"
        )
        again = await store.catalog.schedule_job("job")
        assert again is not None and again.last_session_id == "chat-again"

        successor = schedule.Service(store, None, None)
        successor._started_at = _now() + dt.timedelta(seconds=1)
        await successor.recover_interrupted_jobs()
        execution = await store.catalog.schedule_job_execution(
            se.schedule_job_execution_id(claimed.last_trace_id)
        )
        assert execution is not None
        assert execution.status == "failed"
        assert execution.error == schedule.INTERRUPTED_REASON
        assert execution.session_id == "chat-live"
        after = await store.catalog.schedule_job("job")
        assert after is not None
        assert after.last_status == "failed"
        assert after.last_session_id == "chat-again"
        assert after.fixed_session_id == "chat-again"
    finally:
        release.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=2)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(done.wait(), timeout=2)


async def test_start_now_returns_opened_session_while_still_running(
    store: repo.MysqlStore,
) -> None:
    job = models.ScheduleJob(
        id="job-live",
        name="巡检",
        project_id="platform",
        skip_dispatch=True,
        assistant_prompt="p",
        enabled=True,
        interval_sec=3600,
    )
    await store.catalog.put_schedule_job(job)
    release = asyncio.Event()

    async def prep(_job, report):
        await report("chat-immediate")
        await release.wait()
        return schedule.AssistantRunResult(
            session_id="chat-immediate", message="ok"
        )

    svc = schedule.Service(store, None, None)
    svc.set_assistant_session_prep(prep)
    try:
        got = await svc.start_now(job.id)
        assert got.last_status == "running"
        assert got.last_session_id == "chat-immediate"
    finally:
        release.set()
    await _wait_job_status(store, job.id, "success")
    await _wait_condition(lambda: not svc._running)