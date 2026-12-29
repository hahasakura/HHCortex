"""Covers skip/wiring/metric-stage/phase/overlay-state and store-level delivery cases. Analytics-filter cases needing the analytics repository are tracked as gaps."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.repo.delivery import (
    DeliveryError,
    DeliveryRepo,
    MRRef,
    better_analytics_mr,
    issue_delivery_skipped,
    node_metric_stage,
    overlay_issue_mr_state,
    requirement_phase_durations,
    requirement_phase_measurements,
)

OWN_URL = "https://git.example.com/org/repo/merge_requests/286"
OTHER_URL = "https://git.example.com/org/repo/merge_requests/282"


@pytest.fixture
async def store() -> repo.MysqlStore:
    st = await repo.open_test()
    try:
        yield st
    finally:
        await st.close()


@pytest.fixture
async def delivery(store: repo.MysqlStore) -> DeliveryRepo:
    return DeliveryRepo(
        store.engine,
        issues=store.issues,
        tasks=store.tasks,
        catalog=store.catalog,
        runs=store.runs,
        projects=store.projects,
    )


# ---------------------------------------------------------------------------
# Pure helpers


async def test_issue_delivery_skipped() -> None:
    at = dt.datetime(2026, 11, 14, 10, 0, 0)
    own = [models.DeliveryMR(url=OWN_URL)]
    other = [models.DeliveryMR(url=OTHER_URL)]
    with_own = models.Issue(id="i-1", status="in_review", delivery_mrs=own)
    cases = [
        ("manually closed blocks poll", models.Issue(status="closed"), own, at, False, True),
        ("manually closed blocks LOOP", models.Issue(status="closed"), own, at, True, True),
        (
            "externally closed is not manual",
            models.Issue(status="closed", close_source="external"),
            own,
            at,
            False,
            False,
        ),
        ("reopened blocks poll", models.Issue(delivery_state="Reopened"), own, at, False, True),
        ("reopened allows LOOP", models.Issue(delivery_state="reopened"), own, at, True, False),
        ("leftover MR blocks poll", with_own, other, at, False, True),
        ("leftover MR allowed for LOOP", with_own, other, at, True, False),
        ("own MR allows poll", with_own, own, at, False, False),
        ("no recorded MRs allows poll", models.Issue(), other, at, False, False),
        (
            "merged with older signal",
            models.Issue(delivery_state="merged", delivery_updated_at=at),
            None,
            at - dt.timedelta(minutes=1),
            False,
            True,
        ),
        (
            "merged with same time",
            models.Issue(delivery_state="merged", delivery_updated_at=at),
            None,
            at,
            False,
            True,
        ),
        (
            "merged with newer signal",
            models.Issue(delivery_state="merged", delivery_updated_at=at),
            None,
            at + dt.timedelta(minutes=1),
            False,
            False,
        ),
        (
            "merged older blocks LOOP too",
            models.Issue(delivery_state="merged", delivery_updated_at=at),
            None,
            at - dt.timedelta(minutes=1),
            True,
            True,
        ),
    ]
    for name, issue, mrs, delivered_at, from_sop, want in cases:
        got = issue_delivery_skipped(issue, mrs or [], delivered_at, from_sop)
        assert got is want, name


async def test_issue_delivery_skipped_only_compares_time_for_merged() -> None:
    at = dt.datetime(2026, 11, 14, 10, 0, 0)
    later = at + dt.timedelta(hours=1)
    cases = [
        ("no delivery state", models.Issue(status="in_review", delivery_updated_at=later), False),
        (
            "opened delivery state",
            models.Issue(status="in_review", delivery_state="opened", delivery_updated_at=later),
            False,
        ),
        (
            "reopened via LOOP",
            models.Issue(status="todo", delivery_state="reopened", delivery_updated_at=later),
            True,
        ),
    ]
    for name, issue, from_sop in cases:
        assert issue_delivery_skipped(issue, [], at, from_sop) is False, name


async def test_node_metric_stage() -> None:
    cases = [
        (
            "explicit stage from frozen snapshot",
            "build",
            models.WorkflowNode(name="需求澄清", metric_stage=" development "),
            "",
            True,
            "development",
            "explicit",
        ),
        (
            "explicit stage from live fallback definition is inferred",
            "build",
            models.WorkflowNode(metric_stage="testing"),
            "",
            False,
            "testing",
            "inferred",
        ),
        (
            "explicit none is passed through",
            "notify",
            models.WorkflowNode(name="测试通知", metric_stage="none"),
            "",
            True,
            "none",
            "explicit",
        ),
        (
            "blank stage on frozen snapshot falls back to name inference",
            "verify",
            models.WorkflowNode(name="测试验证", metric_stage="   "),
            "",
            True,
            "testing",
            "inferred",
        ),
        (
            "blank stage falls back to lane inference",
            "draft",
            models.WorkflowNode(name="整理"),
            "product",
            True,
            "clarification",
            "inferred",
        ),
        (
            "unrecognised node stays unclassified",
            "misc",
            models.WorkflowNode(name="杂项"),
            "",
            False,
            "",
            "inferred",
        ),
    ]
    for name, node_id, definition, lane, frozen, want_stage, want_source in cases:
        stage, source = node_metric_stage(node_id, definition, lane, frozen)
        assert (stage, source) == (want_stage, want_source), name


async def test_overlay_issue_mr_state() -> None:
    url = "https://git.example.com/org/repo/-/merge_requests/286"
    own = [
        models.DeliveryMR(
            url="https://git.example.com/org/repo/merge_requests/282", state="closed"
        ),
        models.DeliveryMR(
            url="https://git.example.com/ORG/repo/merge_requests/286", state="merged"
        ),
    ]
    cases = [
        ("no own MRs", "opened", url, None, "opened"),
        (
            "no matching MR",
            "unknown",
            "https://git.example.com/org/repo/merge_requests/999",
            own,
            "unknown",
        ),
        ("unknown falls back to recorded", "unknown", url, own, "merged"),
        ("empty falls back to recorded", "", url, own, "merged"),
        (
            "empty recorded keeps unknown",
            "unknown",
            url,
            [models.DeliveryMR(url=url)],
            "unknown",
        ),
        ("integrated upgraded by merged", "integrated", url, own, "merged"),
        ("opened not overridden", "opened", url, own, "opened"),
        (
            "first match wins",
            "unknown",
            url,
            [models.DeliveryMR(url=url, state="opened"), models.DeliveryMR(url=url, state="merged")],
            "opened",
        ),
    ]
    for name, state, target, own_mrs, want in cases:
        assert overlay_issue_mr_state(state, target, own_mrs or []) == want, name


async def test_better_analytics_mr_prefers_issue_delivery() -> None:
    now = dt.datetime(2026, 1, 1, 0, 0, 0)
    older = MRRef(project="org/repo", iid=282, created_at=now, source_rank=10)
    own = MRRef(project="org/repo", iid=286, created_at=now - dt.timedelta(hours=1), source_rank=10)
    assert better_analytics_mr("org/repo", 286, older, "integrated", own, "integrated")
    assert not better_analytics_mr("org/repo", 286, own, "integrated", older, "integrated")


def _phase_run() -> tuple[models.Run, dt.datetime]:
    start = dt.datetime(2026, 9, 21, 8, 0, 0)
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            id="requirement-delivery",
            nodes=[
                models.WorkflowNode(id="shape", name="需求澄清"),
                models.WorkflowNode(id="code", name="后端研发"),
                models.WorkflowNode(id="verify", name="测试验证"),
            ],
        ),
        nodes={
            "shape": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(minutes=10)),
            "code": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(minutes=35)),
            "verify": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(minutes=12)),
        },
    )
    return run, start


async def test_requirement_phase_durations() -> None:
    run, _ = _phase_run()
    clarification, development, test_duration = requirement_phase_durations(
        run, models.WorkflowDefinition()
    )
    assert clarification == 10 * 60 * 1000
    assert development == 35 * 60 * 1000
    assert test_duration == 12 * 60 * 1000


async def test_requirement_phase_measurements_prefer_frozen_stage() -> None:
    start = dt.datetime(2026, 9, 21, 8, 0, 0)
    run = models.Run(
        id="run-1",
        workflow_snapshot=models.WorkflowDefinition(
            id="delivery",
            nodes=[
                models.WorkflowNode(id="test-named-code", name="测试脚本", metric_stage="development"),
                models.WorkflowNode(id="verify", name="测试验证", metric_stage="none"),
                models.WorkflowNode(id="opaque", name="自定义步骤"),
            ],
        ),
        nodes={
            "test-named-code": models.NodeRun(
                started_at=start, finished_at=start + dt.timedelta(minutes=5)
            ),
            "verify": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(minutes=2)),
            "opaque": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(minutes=1)),
        },
    )
    measured = requirement_phase_measurements(run, models.WorkflowDefinition())
    assert measured.development == 5 * 60 * 1000
    assert measured.test == 0
    assert measured.samples.development == 1
    assert measured.samples.testing == 0
    assert measured.samples.inferred == 0
    assert measured.unclassified == 1
    assert len(measured.evidence) == 1
    assert measured.evidence[0].run_id == "run-1"
    assert measured.evidence[0].source == "explicit"


async def test_requirement_phase_measurements_marks_legacy_inference() -> None:
    start = dt.datetime(2026, 9, 21, 8, 0, 0)
    run = models.Run(
        id="run-old",
        workflow_snapshot=models.WorkflowDefinition(
            id="old", nodes=[models.WorkflowNode(id="test", name="测试")]
        ),
        nodes={
            "test": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(minutes=3))
        },
    )
    measured = requirement_phase_measurements(run, models.WorkflowDefinition())
    assert measured.samples.testing == 1
    assert measured.samples.inferred == 1
    assert measured.evidence[0].source == "inferred"


async def test_requirement_phase_measurements_skips_composed_sop_node() -> None:
    start = dt.datetime(2026, 9, 21, 8, 0, 0)
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            id="parent",
            nodes=[
                models.WorkflowNode(
                    id="child", name="研发 LOOP", type="sop", metric_stage="development"
                )
            ],
        ),
        nodes={
            "child": models.NodeRun(started_at=start, finished_at=start + dt.timedelta(hours=1))
        },
    )
    measured = requirement_phase_measurements(run, models.WorkflowDefinition())
    assert measured.development == 0
    assert measured.samples.development == 0
    assert measured.evidence == []


# ---------------------------------------------------------------------------
# Store-level delivery behaviour


async def test_mark_issue_delivered_zero_time_uses_now(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    past = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1)
    issue = models.Issue(
        id="dtest-zero",
        project_id="platform",
        source="tapd",
        status="done",
        delivery_state="merged",
        delivery_updated_at=past,
    )
    await store.issues.put_issue(issue)
    before = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(seconds=1)
    await delivery.mark_issue_delivered(
        issue.id, "https://git.example.com/org/repo/merge_requests/7", None
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_updated_at is not None
    assert got.delivery_updated_at >= before
    assert got.delivery_state == "merged"


async def test_mark_issue_delivered_poll_keeps_own_mr_against_leftover(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    own = "https://git.example.com/org/repo/merge_requests/286"
    leftover = "https://git.example.com/org/repo/merge_requests/282"
    issue = models.Issue(id="dtest-own", project_id="platform", source="tapd", status="in_review")
    await store.issues.put_issue(issue)
    sop_at = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0) - dt.timedelta(hours=1)
    await delivery.mark_issue_delivered_from_sop(issue.id, own, sop_at)
    delivered = await store.issues.issue(issue.id)
    assert delivered is not None
    assert any(mr.url == own for mr in delivered.delivery_mrs)

    await delivery.mark_issue_delivered(
        issue.id, leftover, dt.datetime.now(dt.UTC).replace(tzinfo=None)
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_updated_at == delivered.delivery_updated_at
    assert all(mr.url != leftover for mr in got.delivery_mrs)
    assert len(got.delivery_mrs) == len(delivered.delivery_mrs)


async def test_mark_and_reopen_delivered_issue(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    issue = models.Issue(
        id="dtest-1",
        project_id="platform",
        source="tapd",
        status="in_review",
        automation_state="eligible",
    )
    await store.issues.put_issue(issue)
    merged_at = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=1)
    first = "https://git.example.com/org/repo/merge_requests/1"
    await delivery.mark_issue_delivered(issue.id, first, merged_at)
    locked = await store.issues.issue(issue.id)
    assert locked is not None
    assert locked.delivery_state == "merged"
    assert locked.status == "done"
    assert locked.automation_state == "ignored"

    reopened = await delivery.reopen_delivered_issue(issue.id)
    assert reopened.delivery_state == "reopened"
    assert reopened.status == "todo"
    assert reopened.automation_state == "eligible"

    await delivery.mark_issue_delivered(issue.id, locked.delivery_mrurl, merged_at)
    still_open = await store.issues.issue(issue.id)
    assert still_open is not None
    assert still_open.delivery_state == "reopened"

    await delivery.mark_issue_delivered(
        issue.id,
        locked.delivery_mrurl,
        dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=1),
    )
    still_open = await store.issues.issue(issue.id)
    assert still_open is not None
    assert still_open.delivery_state == "reopened"

    await delivery.mark_issue_delivered_from_sop(
        issue.id,
        "https://git.example.com/org/repo/merge_requests/2",
        dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=2),
    )
    locked_again = await store.issues.issue(issue.id)
    assert locked_again is not None
    assert locked_again.delivery_state == "merged"


async def test_external_closed_issue_keeps_status_during_delivery(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    issue = models.Issue(
        id="dtest-gf-closed",
        project_id="platform",
        source="gongfeng",
        status="closed",
        close_source="external",
        external_ref=models.ExternalRef(source="gongfeng", external_state="closed"),
    )
    await store.issues.put_issue(issue)
    await delivery.mark_issue_delivered(
        issue.id,
        "https://git.example.com/org/repo/merge_requests/1",
        dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.status == "closed"
    assert got.close_source == "external"
    assert got.delivery_state == "merged"
    with pytest.raises(DeliveryError):
        await delivery.reopen_delivered_issue(issue.id)


async def test_reconcile_completed_deliveries(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    issue = models.Issue(id="dtest-done", project_id="platform", source="tapd", latest_task_id="dtest-task-1")
    await store.issues.put_issue(issue)
    await store.tasks.put_task(
        models.Task(id="dtest-task-1", issue_id=issue.id, run_id="dtest-run-1", status="completed")
    )
    await store.runs.put_run(
        models.Run(
            id="dtest-run-1",
            status="succeeded",
            execution_context=models.TelemetryContext(issue_id=issue.id),
        )
    )
    await delivery.reconcile_completed_deliveries()
    locked = await store.issues.issue(issue.id)
    assert locked is not None
    assert locked.delivery_state == "merged"


async def test_classify_mr_delivery_uses_repo_branches(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    await store.catalog.put_repository(
        models.Repository(
            id="dtest-repo-skillhub",
            project_id="platform",
            name="skillhub",
            gongfeng_project_id="example/team-project",
            default_branch="master",
            integrate_branch="agentflow/integration",
        )
    )
    baseline = await delivery.classify_mr_delivery(
        models.MRDeliveryState(
            mr_project="example/team-project",
            state="merged",
            target_branch="agentflow/integration",
        )
    )
    assert baseline == "integrated"
    mainline = await delivery.classify_mr_delivery(
        models.MRDeliveryState(
            mr_project="example/team-project", state="merged", target_branch="master"
        )
    )
    assert mainline == "merged"
    pending = await delivery.classify_mr_delivery(
        models.MRDeliveryState(
            mr_project="example/team-project", state="merged", target_branch=""
        )
    )
    assert pending == "unknown"


async def test_promote_issue_to_mainline_keeps_work_mr(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    url = "https://git.example.com/example/team-project/merge_requests/293"
    issue = models.Issue(
        id="dtest-gf-skillhub-32",
        project_id="platform",
        source="gongfeng",
        status="done",
        delivery_state="merged",
        delivery_mr_state="integrated",
        delivery_mrurl=url,
        delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1),
    )
    await store.issues.put_issue(issue)
    at = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    await delivery.promote_issue_to_mainline(issue.id, issue.delivery_mrurl, at)
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_mr_state == "merged"
    assert got.delivery_mrurl == url
    await delivery.reconcile_delivery_mr_states()
    still = await store.issues.issue(issue.id)
    assert still is not None
    assert still.delivery_mr_state == "merged"


async def test_promote_skips_work_after_promote(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    promote_at = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1)
    old = models.Issue(
        id="dtest-gf-old",
        project_id="platform",
        delivery_state="merged",
        delivery_mr_state="integrated",
        delivery_mrurl="https://git.example.com/org/repo/merge_requests/10",
        delivery_updated_at=promote_at - dt.timedelta(hours=1),
    )
    newer = models.Issue(
        id="dtest-gf-new",
        project_id="platform",
        delivery_state="merged",
        delivery_mr_state="integrated",
        delivery_mrurl="https://git.example.com/org/repo/merge_requests/20",
        delivery_updated_at=promote_at + dt.timedelta(hours=1),
    )
    await store.issues.put_issue(old)
    await store.issues.put_issue(newer)
    await delivery.promote_integrated_issues("org/repo", promote_at)
    got_old = await store.issues.issue(old.id)
    got_new = await store.issues.issue(newer.id)
    assert got_old is not None and got_new is not None
    assert got_old.delivery_mr_state == "merged"
    assert got_new.delivery_mr_state == "integrated"


async def test_apply_default_branch_landing_uses_commit_not_time(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    missing = "https://git.example.com/example/team-project/merge_requests/463"
    missing_issue = models.Issue(
        id="dtest-gf-skillhub-77",
        project_id="platform",
        status="done",
        delivery_state="merged",
        delivery_mr_state="merged",
        delivery_mrurl=missing,
    )
    present = "https://git.example.com/example/team-project/merge_requests/457"
    present_issue = models.Issue(
        id="dtest-gf-skillhub-76",
        project_id="platform",
        status="done",
        delivery_state="merged",
        delivery_mr_state="integrated",
        delivery_mrurl=present,
    )
    for issue in (missing_issue, present_issue):
        await store.issues.put_issue(issue)
    await delivery.apply_default_branch_landing(missing_issue.id, missing, False)
    await delivery.apply_default_branch_landing(present_issue.id, present, True)
    got_missing = await store.issues.issue(missing_issue.id)
    assert got_missing is not None
    assert got_missing.delivery_mr_state == "integrated"
    assert got_missing.delivery_mrurl == missing
    got_present = await store.issues.issue(present_issue.id)
    assert got_present is not None
    assert got_present.delivery_mr_state == "merged"
    assert got_present.delivery_mrurl == present


async def test_apply_mr_delivery_states_memory_store(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    items = [
        models.AnalyticsDelivery(
            issue_id="dtest-gf-1",
            mr_project="org/repo",
            mriid=9,
            mrurl="https://git.example.com/org/repo/merge_requests/9",
            mr_state="unknown",
            sop_succeeded=True,
        )
    ]
    issue = await store.issues.issue("dtest-gf-1")
    await delivery.apply_mr_delivery_states(
        items,
        {"dtest-gf-1": [MRRef(project="org/repo", iid=9, url=items[0].mrurl)]},
        {"dtest-gf-1": issue if issue is not None else models.Issue()},
    )
    assert items[0].mr_state == "unknown"
    assert items[0].delivered is False


async def test_apply_mr_delivery_states_honors_promoted_issue(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    await store.issues.put_issue(
        models.Issue(
            id="dtest-gf-promoted",
            delivery_state="merged",
            delivery_mr_state="merged",
            delivery_mrurl="https://git.example.com/org/repo/merge_requests/9",
        )
    )
    items = [
        models.AnalyticsDelivery(
            issue_id="dtest-gf-promoted",
            mr_project="org/repo",
            mriid=9,
            mrurl="https://git.example.com/org/repo/merge_requests/9",
            mr_state="integrated",
            sop_succeeded=True,
        )
    ]
    issue = await store.issues.issue("dtest-gf-promoted")
    await delivery.apply_mr_delivery_states(
        items,
        {"dtest-gf-promoted": [MRRef(project="org/repo", iid=9, url=items[0].mrurl)]},
        {"dtest-gf-promoted": issue if issue is not None else models.Issue()},
    )
    assert items[0].mr_state == "merged"
    assert items[0].delivered is True


async def test_stale_opened_mr_does_not_overwrite_canonical_delivery(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    canonical = "https://git.example.com/example/team-project/merge_requests/248"
    stale = "https://git.example.com/example/team-project/merge_requests/183"
    issue = models.Issue(
        id="dtest-gf-19",
        project_id="skillhub",
        source="gongfeng",
        status="done",
        delivery_state="merged",
        delivery_mr_state="merged",
        delivery_mrurl=canonical,
        delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1),
    )
    await store.issues.put_issue(issue)
    await delivery.ensure_mr_delivery_state("example/team-project", 248, canonical, issue.id)
    await delivery.update_mr_delivery_state(
        "example/team-project",
        248,
        "merged",
        "master",
        None,
        dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1),
    )
    await delivery.ensure_mr_delivery_state("example/team-project", 183, stale, issue.id)
    await delivery.update_mr_delivery_state(
        "example/team-project",
        183,
        "opened",
        "master",
        None,
        dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_mrurl == canonical
    assert got.delivery_mr_state == "merged"


async def test_canonical_mr_poll_still_updates_delivery_label(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    canonical = "https://git.example.com/org/repo/-/merge_requests/9"
    issue = models.Issue(
        id="dtest-gf-canonical",
        status="done",
        delivery_state="merged",
        delivery_mr_state="opened",
        delivery_mrurl="https://git.example.com/org/repo/merge_requests/9",
        delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1),
    )
    await store.issues.put_issue(issue)
    await delivery.ensure_mr_delivery_state("org/repo", 9, canonical, issue.id)
    await delivery.update_mr_delivery_state(
        "org/repo", 9, "merged", "master", None, dt.datetime.now(dt.UTC).replace(tzinfo=None)
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_mr_state == "merged"


async def test_multi_repository_delivery_mrs(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    issue = models.Issue(id="dtest-tapd-multi", project_id="platform", source="tapd", status="in_review")
    await store.issues.put_issue(issue)
    url_a = "https://git.example.com/org/a/-/merge_requests/1"
    url_b = "https://git.example.com/org/b/-/merge_requests/2"
    at = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1)
    await delivery.mark_issue_delivered_from_sop_mrs(
        issue.id,
        [
            models.DeliveryMR(
                repository_id="a",
                repository="a",
                project="org/a",
                iid=1,
                url=url_a,
                gongfeng_state="merged",
                target_branch="master",
            ),
            models.DeliveryMR(
                repository_id="b",
                repository="b",
                project="org/b",
                iid=2,
                url=url_b,
                gongfeng_state="opened",
                target_branch="master",
            ),
        ],
        at,
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_state == "merged"
    assert len(got.delivery_mrs) == 2
    assert got.delivery_mrurl == url_a
    assert got.delivery_mr_state == "opened"
    assert got.delivery_mrs[0].state == "merged"
    assert got.delivery_mrs[1].state == "opened"

    await delivery.update_mr_delivery_state(
        "org/b", 2, "merged", "master", None, dt.datetime.now(dt.UTC).replace(tzinfo=None)
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert got.delivery_mr_state == "merged"
    assert got.delivery_mrurl == url_a

    await delivery.ensure_mr_delivery_state(
        "org/a", 9, "https://git.example.com/org/a/-/merge_requests/9", issue.id
    )
    await delivery.update_mr_delivery_state(
        "org/a", 9, "closed", "master", None, dt.datetime.now(dt.UTC).replace(tzinfo=None)
    )
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert len(got.delivery_mrs) == 2
    assert got.delivery_mr_state == "merged"


async def test_reconcile_delivery_mr_states_recovers_http_artifact_link(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    issue = models.Issue(
        id="dtest-tapd-http-mr",
        project_id="privatedns",
        status="done",
        delivery_state="merged",
        latest_task_id="dtest-task-http",
        delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=1),
    )
    await store.issues.put_issue(issue)
    await store.tasks.put_task(
        models.Task(
            id="dtest-task-http",
            issue_id=issue.id,
            run_id="dtest-run-http",
            status="completed",
        )
    )
    await store.runs.put_run(
        models.Run(
            id="dtest-run-http",
            status="succeeded",
            execution_context=models.TelemetryContext(issue_id=issue.id),
            repositories=[
                models.RepositoryContext(
                    repository_id="demodns",
                    name="dns-service",
                    gongfeng_project_id="example/dns/dns-service",
                    work_branch="feature/story-1",
                )
            ],
            artifacts=[
                models.Artifact(
                    node_id="mr",
                    name="mr-body",
                    content="http://git.example.com/example/dns/dns-service/merge_requests/558",
                )
            ],
        )
    )
    await delivery.reconcile_unlinked_delivery_mrs()
    got = await store.issues.issue(issue.id)
    assert got is not None
    want = "https://git.example.com/example/dns/dns-service/-/merge_requests/558"
    assert len(got.delivery_mrs) == 1
    assert got.delivery_mrurl == want
    assert got.delivery_mrs[0].iid == 558
    assert got.delivery_state == "merged"
    assert got.status == "done"


async def test_reconcile_delivery_mr_states_migrates_legacy_single_mr(
    store: repo.MysqlStore, delivery: DeliveryRepo
) -> None:
    url = "https://git.example.com/org/a/-/merge_requests/3"
    issue = models.Issue(
        id="dtest-tapd-legacy",
        project_id="platform",
        status="done",
        delivery_state="merged",
        delivery_mrurl=url,
        delivery_mr_state="opened",
        delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )
    await store.issues.put_issue(issue)
    await delivery.ensure_mr_delivery_state("org/a", 3, url, issue.id)
    await delivery.record_mr_state(
        "org/a", 3, "merged", "master", None, dt.datetime.now(dt.UTC).replace(tzinfo=None)
    )
    await delivery.reconcile_delivery_mr_states()
    got = await store.issues.issue(issue.id)
    assert got is not None
    assert len(got.delivery_mrs) == 1
    assert got.delivery_mrs[0].url == url
    assert got.delivery_mr_state == "merged"


async def test_integration_lock_serializes_local_callers() -> None:
    from hhcortex.repo.delivery import integration_lock_name

    assert integration_lock_name("") == "agentflow:integrate:_"
    assert integration_lock_name("repo-1") == "agentflow:integrate:repo-1"
    long_name = integration_lock_name("x" * 100)
    assert len(long_name.encode()) == len("agentflow:integrate:") + 40
    assert long_name.startswith("agentflow:integrate:")