"""Tracker pure helper and decode tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex.domain import constants, models
from hhcortex.tracker import (
    DecodeError,
    GongfengIssue,
    Service,
    TrackerError,
    actionable_auth_error,
    apply_existing_issue,
    better_issue,
    close_source_for_status,
    collect_tapd_stories,
    compact_tapd_message,
    decode_created_record,
    decode_gongfeng_issue,
    decode_tapd_story,
    delivery_fields_present,
    enrich_delivery_mr_states,
    external_issue_key,
    extract_tapd_story,
    find_gongfeng_issue,
    first_tapd_owner,
    gongfeng_issue_scope,
    gongfeng_priority,
    gongfeng_project_path_from_url,
    gongfeng_state_to_status,
    gongfeng_synced_issue,
    is_tapd_empty_error,
    is_tapd_empty_result,
    merge_issue_keep,
    new_service,
    parse_gongfeng_iid,
    parse_gongfeng_issue_id,
    parse_gongfeng_issues,
    parse_gongfeng_mr_details,
    parse_gongfeng_mr_records,
    parse_gongfeng_mr_state,
    parse_gongfeng_mr_status,
    parse_gongfeng_open_mr,
    parse_gongfeng_source_commit,
    parse_gongfeng_time,
    parse_tapd_bugs,
    parse_tapd_records,
    parse_tapd_stories,
    parse_time,
    pick_branch_mr,
    pick_issue_keeper,
    pick_tapd_record,
    prune_duplicate_external_issues,
    reconcile_tapd_issues,
    same_gongfeng_repo,
    scheduled_tapd_issue_ids,
    tapd_bug_status_to_status,
    tapd_external_id,
    tapd_external_type,
    tapd_owner_match_names,
    tapd_priority,
    tapd_pull_message,
    tapd_status_to_status,
    tapd_task_priority,
    tapd_task_status_to_status,
)
from tests.test_tracker_helpers import MemIssueStore


def test_parse_gongfeng_issues_wrapped():
    issues = parse_gongfeng_issues(
        '{"data":[{"id":10,"iid":7,"title":"closed item","state":"closed"}]}'
    )
    assert len(issues) == 1
    assert issues[0].iid == 7
    assert issues[0].state == "closed"


def test_parse_tapd_stories_variants():
    stories = parse_tapd_stories(
        '{"count":1,"data":[{"id":"1010000000100000555","name":"国际站取回","status":"status_38","priority":"3"}]}'
    )
    assert len(stories) == 1
    assert stories[0].id == "1010000000100000555"
    assert stories[0].name == "国际站取回"

    stories = parse_tapd_stories(
        '{"data":{"items":[{"Story":{"id":"1001","name":"wrapped","status":"open"}},'
        '{"Story":{"id":"1002","name":"second","status":"done"}}]}}'
    )
    assert [s.id for s in stories] == ["1001", "1002"]
    assert stories[1].name == "second"


def test_parse_tapd_stories_empty_and_errors_and_dedupe():
    empty = parse_tapd_stories(
        "未找到匹配的需求记录，建议按以下步骤排查：\n可能原因及解决方案：\n1. 查询条件设置不当"
    )
    assert empty == []
    with pytest.raises(TrackerError) as exc_info:
        parse_tapd_stories("认证失败，请重新登录 TAPD")
    assert "认证失败" in str(exc_info.value)
    stories = parse_tapd_stories(
        '{"data":{"items":[{"Story":{"id":"1001","name":"once","status":"open"}}],'
        '"stories":[{"id":"1001","name":"once","status":"open"},{"id":"1002","name":"second","status":"done"}]}}'
    )
    assert [s.id for s in stories] == ["1001", "1002"]


async def test_find_gongfeng_issue_prefers_legacy_id():
    store = MemIssueStore(
        issues={
            "gf-18": models.Issue(
                id="gf-18",
                source="gongfeng",
                repository_id="skillhub",
                latest_task_id="task-1",
                external_ref=models.ExternalRef(source="gongfeng", external_iid=18),
            ),
            "gf-skillhub-18": models.Issue(
                id="gf-skillhub-18",
                source="gongfeng",
                repository_id="skillhub",
                external_ref=models.ExternalRef(source="gongfeng", external_iid=18),
            ),
        }
    )
    issue, found = await find_gongfeng_issue(
        store, models.Repository(id="skillhub"), GongfengIssue(iid=18)
    )
    assert found and issue.id == "gf-18"


async def test_find_gongfeng_issue_does_not_reuse_other_repo_iid():
    store = MemIssueStore(
        issues={
            "gf-1": models.Issue(
                id="gf-1",
                source="gongfeng",
                repository_id="skillhub",
                latest_task_id="task-1",
                external_ref=models.ExternalRef(
                    source="gongfeng",
                    external_iid=1,
                    external_url="https://git.example.com/example/team-project/issues/1",
                ),
            )
        }
    )
    gslb_repo = models.Repository(
        id="repo-gslbweb",
        project_id="gslb",
        gongfeng_project_id="gslb/gslbweb",
        web_url="https://git.example.com/gslb/gslbweb",
    )
    _issue, found = await find_gongfeng_issue(store, gslb_repo, GongfengIssue(iid=1))
    assert not found
    skillhub, found = await find_gongfeng_issue(
        store,
        models.Repository(
            id="skillhub", gongfeng_project_id="example/team-project"
        ),
        GongfengIssue(iid=1),
    )
    assert found and skillhub.id == "gf-1"


def test_gongfeng_project_path_from_url():
    assert (
        gongfeng_project_path_from_url(
            "https://git.example.com/gslb/gslbweb/issues/1"
        )
        == "gslb/gslbweb"
    )
    assert (
        gongfeng_project_path_from_url(
            "https://git.example.com/gslb/gslbweb/-/issues/1"
        )
        == "gslb/gslbweb"
    )


async def test_prune_duplicate_external_issues_keeps_legacy():
    store = MemIssueStore(
        issues={
            "gf-5": models.Issue(
                id="gf-5",
                source="gongfeng",
                repository_id="skillhub",
                created_at=dt.datetime.fromtimestamp(1, dt.UTC).replace(tzinfo=None),
                external_ref=models.ExternalRef(source="gongfeng", external_iid=5),
            ),
            "gf-skillhub-5": models.Issue(
                id="gf-skillhub-5",
                source="gongfeng",
                repository_id="skillhub",
                created_at=dt.datetime.fromtimestamp(2, dt.UTC).replace(tzinfo=None),
                external_ref=models.ExternalRef(source="gongfeng", external_iid=5),
            ),
            "tapd-1001": models.Issue(
                id="tapd-1001",
                source="tapd",
                external_ref=models.ExternalRef(source="tapd", external_id="1001"),
            ),
        }
    )
    await prune_duplicate_external_issues(store)
    assert store.issue("gf-skillhub-5") is None
    assert store.issue("gf-5") is not None
    assert len(store.issues()) == 2


async def test_prune_duplicate_external_issues_keeps_delivery_fields():
    delivered_at = dt.datetime.fromtimestamp(100, dt.UTC).replace(tzinfo=None)
    store = MemIssueStore(
        issues={
            "gf-5": models.Issue(
                id="gf-5",
                source="gongfeng",
                repository_id="skillhub",
                latest_task_id="task-1",
                created_at=dt.datetime.fromtimestamp(1, dt.UTC).replace(tzinfo=None),
                external_ref=models.ExternalRef(source="gongfeng", external_iid=5),
            ),
            "gf-skillhub-5": models.Issue(
                id="gf-skillhub-5",
                source="gongfeng",
                repository_id="skillhub",
                created_at=dt.datetime.fromtimestamp(2, dt.UTC).replace(tzinfo=None),
                delivery_state="merged",
                delivery_mrurl="https://git.example.com/org/repo/merge_requests/5",
                delivery_mr_state="merged",
                delivery_updated_at=delivered_at,
                external_ref=models.ExternalRef(source="gongfeng", external_iid=5),
            ),
        }
    )
    await prune_duplicate_external_issues(store)
    keeper = store.issue("gf-5")
    assert keeper is not None
    assert keeper.delivery_state == "merged"
    assert keeper.delivery_mr_state == "merged"


async def test_prune_duplicate_external_issues_keeps_same_iid_across_repos():
    store = MemIssueStore(
        issues={
            "gf-1": models.Issue(
                id="gf-1",
                source="gongfeng",
                repository_id="skillhub",
                latest_task_id="task-1",
                external_ref=models.ExternalRef(
                    source="gongfeng",
                    external_iid=1,
                    external_url="https://git.example.com/example/team-project/issues/1",
                ),
            ),
            "gf-repo-gslbweb-1": models.Issue(
                id="gf-repo-gslbweb-1",
                source="gongfeng",
                repository_id="repo-gslbweb",
                external_ref=models.ExternalRef(
                    source="gongfeng",
                    external_iid=1,
                    external_url="https://git.example.com/gslb/gslbweb/issues/1",
                ),
            ),
        }
    )
    await prune_duplicate_external_issues(store)
    assert store.issue("gf-1") is not None
    assert store.issue("gf-repo-gslbweb-1") is not None
    assert len(store.issues()) == 2


async def test_reconcile_tapd():
    store = MemIssueStore(
        issues={
            "tapd-old": models.Issue(
                id="tapd-old",
                source="tapd",
                external_ref=models.ExternalRef(source="tapd", external_id="old"),
            ),
            "tapd-keep": models.Issue(
                id="tapd-keep",
                source="tapd",
                external_ref=models.ExternalRef(source="tapd", external_id="keep"),
            ),
            "gf-1": models.Issue(id="gf-1", source="gongfeng"),
            "other-1": models.Issue(id="other-1", source="gongfeng"),
        }
    )
    assert await reconcile_tapd_issues(store, {"keep": True}) == 1
    assert store.issue("tapd-old") is None
    assert store.issue("tapd-keep") is not None
    assert store.issue("gf-1") is not None
    assert store.issue("other-1") is not None


async def test_reconcile_tapd_keeps_imported_and_clears_empty():
    store = MemIssueStore(
        issues={
            "tapd-keep": models.Issue(
                id="tapd-keep",
                source="tapd",
                external_ref=models.ExternalRef(source="tapd", external_id="keep"),
            ),
            "tapd-import": models.Issue(
                id="tapd-import",
                source="tapd",
                external_ref=models.ExternalRef(
                    source="tapd",
                    external_id="imported-out-of-iteration",
                    imported=True,
                ),
                clarification=models.ClarificationAssessment(
                    gated=True, status=constants.ClarificationAnalyzing
                ),
            ),
            "tapd-legacy": models.Issue(
                id="tapd-legacy",
                source="tapd",
                external_ref=models.ExternalRef(
                    source="tapd", external_id="legacy-import"
                ),
                clarification=models.ClarificationAssessment(gated=True),
            ),
        }
    )
    assert await reconcile_tapd_issues(store, {"keep": True}) == 0
    assert store.issue("tapd-import") is not None
    assert store.issue("tapd-legacy") is not None

    store2 = MemIssueStore(
        issues={
            "tapd-a": models.Issue(
                id="tapd-a",
                source="tapd",
                external_ref=models.ExternalRef(external_id="a"),
            ),
            "tapd-b": models.Issue(
                id="tapd-b",
                source="tapd",
                external_ref=models.ExternalRef(external_id="b"),
            ),
            "gf-1": models.Issue(id="gf-1", source="gongfeng"),
        }
    )
    assert await reconcile_tapd_issues(store2, {}) == 2
    assert len(store2.issues()) == 1


async def test_scheduled_tapd_issue_ids_only_returns_pulled_stories_in_project():
    store = MemIssueStore(
        issues={
            "tapd-current": models.Issue(
                id="tapd-current",
                project_id="platform",
                source="tapd",
                external_ref=models.ExternalRef(external_id="current"),
            ),
            "tapd-old": models.Issue(
                id="tapd-old",
                project_id="platform",
                source="tapd",
                external_ref=models.ExternalRef(external_id="old"),
            ),
            "tapd-other": models.Issue(
                id="tapd-other",
                project_id="other",
                source="tapd",
                external_ref=models.ExternalRef(external_id="other"),
            ),
        }
    )
    got = await scheduled_tapd_issue_ids(
        store, "platform", {"current": True, "other": True, "missing": True}
    )
    assert got == ["tapd-current"]


def test_actionable_auth_error():
    got = actionable_auth_error("工蜂", TrackerError("backend HTTP 401"))
    assert got != "backend HTTP 401"
    svc = new_service()
    assert "catalog" in svc.auth_error("TAPD", "catalog", TrackerError("HTTP 401"))
    assert svc.auth_error("TAPD", "", TrackerError("plain")) == "plain"


def test_tracker_closed_status_mapping():
    assert gongfeng_state_to_status("closed") == "closed"
    for state in ("closed", "已关闭"):
        assert tapd_status_to_status(state) == "closed"
        assert tapd_bug_status_to_status(state) == "closed"
    assert tapd_status_to_status("已完成") == "done"


def test_apply_existing_issue_external_close_and_reopen():
    existing = models.Issue(
        id="gf-1",
        source="gongfeng",
        status="in_progress",
        automation_state="eligible",
        external_ref=models.ExternalRef(external_state="opened"),
    )
    closed = models.Issue(
        source="gongfeng",
        status="closed",
        close_source="external",
        external_ref=models.ExternalRef(external_state="closed"),
    )
    apply_existing_issue(closed, existing)
    assert closed.status == existing.status
    assert closed.close_source == existing.close_source
    assert closed.external_ref.external_state == "closed"
    assert closed.id == "gf-1"

    reopened = models.Issue(
        status="todo", external_ref=models.ExternalRef(external_state="opened")
    )
    apply_existing_issue(reopened, closed)
    assert reopened.status == existing.status
    assert reopened.close_source == ""
    assert reopened.automation_state == "eligible"

    previously_closed = models.Issue(
        status="closed", close_source="external", automation_state="ignored"
    )
    apply_existing_issue(reopened, previously_closed)
    assert reopened.status == "closed"
    assert reopened.close_source == "external"
    assert reopened.automation_state == "ignored"

    manual = models.Issue(
        id="gf-1",
        source="gongfeng",
        status="closed",
        close_source="manual",
        automation_state="eligible",
    )
    remote_reopened = models.Issue(
        status="todo", external_ref=models.ExternalRef(external_state="opened")
    )
    apply_existing_issue(remote_reopened, manual)
    assert remote_reopened.status == "closed"
    assert remote_reopened.close_source == "manual"

    delivered = models.Issue(
        id="gf-1",
        source="gongfeng",
        status="done",
        automation_state="ignored",
        delivery_state="merged",
    )
    reopened_after_delivery = models.Issue(
        status="todo", external_ref=models.ExternalRef(external_state="opened")
    )
    apply_existing_issue(reopened_after_delivery, delivered)
    assert reopened_after_delivery.status == "done"
    assert reopened_after_delivery.close_source == ""
    assert reopened_after_delivery.automation_state == "ignored"


def test_apply_existing_issue_preserves_status_for_reopened():
    existing = models.Issue(
        id="tapd-1",
        status="todo",
        delivery_state="reopened",
        delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )
    dst = models.Issue(status="done")
    apply_existing_issue(dst, existing)
    assert dst.status == "todo"


def test_tracker_mappings_and_ids():
    for state in ("opened", "closed", "other"):
        assert gongfeng_state_to_status(state) != ""
    parsed = parse_time("not-a-time")
    assert parsed is not None
    for priority in (None, 1, 3, 4, 9):
        assert gongfeng_priority(priority) != ""
    for status in ("open", "resolved", "closed", "done", "rejected", "planned", "unknown"):
        assert tapd_status_to_status(status) != ""
    for status in (
        "new",
        "in_progress",
        "reopened",
        "resolved",
        "verified",
        "closed",
        "invalid",
        "postponed",
        "unknown",
    ):
        assert tapd_bug_status_to_status(status) != ""
    assert tapd_task_status_to_status("open") == "todo"
    assert tapd_task_status_to_status("progressing") == "in_progress"
    assert tapd_task_priority("high") == "high"
    assert tapd_task_priority("low") == "low"
    assert tapd_priority("紧急") == "urgent"
    assert tapd_external_id(models.Issue(id="tapd-workspace-123")) == "123"
    cases = [
        (models.Issue(external_ref=models.ExternalRef(external_type="bug")), "bug"),
        (
            models.Issue(
                external_ref=models.ExternalRef(
                    external_url="https://www.tapd.cn/123/tasks/view/10"
                )
            ),
            "task",
        ),
        (
            models.Issue(
                id="tapd-task-2",
                external_ref=models.ExternalRef(
                    external_type="unknown", external_url="bad"
                ),
            ),
            "task",
        ),
        (models.Issue(id="tapd-task-1"), "task"),
        (models.Issue(kind="bug"), "bug"),
        (models.Issue(), "story"),
    ]
    for issue, want in cases:
        assert tapd_external_type(issue) == want
    for issue_id, repo_name, iid in (
        ("gf-repo-name-12", "repo-name", 12),
        ("gf-7", "", 7),
        ("bad", "", 0),
        ("gf-x", "", 0),
    ):
        assert parse_gongfeng_issue_id(issue_id) == (repo_name, iid)


def test_tapd_parsing_and_messages():
    raw = (
        '{"data":{"items":[{"Story":{"id":"1","name":"one"}},'
        '{"Bug":{"id":"2","title":"two"}},{"Task":{"id":"1","name":"duplicate"}}]}}'
    )
    records = parse_tapd_records(raw, "records")
    assert len(records) == 2
    assert records[1].name == "two"
    for empty in ("", "未找到匹配的需求记录", '{"data":[]}'):
        assert parse_tapd_records(empty, "stories") == []
    with pytest.raises(TrackerError) as exc_info:
        parse_tapd_records("<html>\nmore", "stories")
    assert "TAPD" in str(exc_info.value)
    assert is_tapd_empty_error(TrackerError("未查询到符合条件的记录"))
    assert not is_tapd_empty_error(None)
    for iteration_id, count, removed in (
        ("", 0, 0),
        ("i", 0, 0),
        ("i", 0, 2),
        ("i", 3, 2),
        ("i", 3, 0),
    ):
        assert tapd_pull_message(iteration_id, count, removed) != ""
    long_text = "界" * 130
    assert compact_tapd_message(long_text).endswith("…")
    assert extract_tapd_story('{"data":{"Story":{"id":"42","name":"nested"}}}').id == "42"
    assert extract_tapd_story("not-json").id == ""


def test_tracker_mappings_helpers():
    assert gongfeng_synced_issue(
        models.Repository(
            id="repo-1",
            project_id="proj-1",
            web_url="https://git.example.com/group/app/",
        ),
        GongfengIssue(
            id=9001,
            iid=42,
            title="title",
            description="desc",
            state="closed",
            priority=3,
            created_at="2026-01-02T03:04:05Z",
        ),
        models.Issue(),
        False,
    ).id == "gf-repo-1-42"

    repo = models.Repository(
        id="repo-1",
        project_id="proj-1",
        web_url="https://git.example.com/group/app/",
    )
    before = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    gi = GongfengIssue(
        id=9001,
        iid=42,
        title="title",
        description="desc",
        state="closed",
        priority=3,
        created_at="2026-01-02T03:04:05Z",
    )
    issue = gongfeng_synced_issue(repo, gi, models.Issue(), False)
    assert issue.id == "gf-repo-1-42" and issue.number == 42
    assert issue.project_id == "proj-1" and issue.repository_id == "repo-1"
    assert issue.kind == "issue" and issue.source == "gongfeng"
    assert issue.title == "title" and issue.description == "desc"
    assert issue.priority == "high"
    assert issue.status == "closed" and issue.close_source == "external"
    assert issue.created_at == dt.datetime(2026, 1, 2, 3, 4, 5)
    assert issue.updated_at >= before
    ref = issue.external_ref
    assert ref is not None
    assert ref.source == "gongfeng"
    assert ref.external_id == "9001"
    assert ref.external_iid == 42
    assert ref.external_state == "closed"
    assert ref.external_type == "issue"
    assert ref.external_url == "https://git.example.com/group/app/issues/42"
    assert ref.synced_at >= before

    created = dt.datetime(2025, 5, 6, 7, 8, 9)
    existing = models.Issue(
        id="local-7",
        number=7,
        status="in_progress",
        created_at=created,
        assignee_user_id=11,
    )
    gi2 = GongfengIssue(
        id=9002,
        iid=43,
        title="remote title",
        state="opened",
        created_at="2026-01-02T03:04:05Z",
    )
    issue2 = gongfeng_synced_issue(
        models.Repository(
            id="repo-1", project_id="proj-1", web_url="https://git.example.com/group/app"
        ),
        gi2,
        existing,
        True,
    )
    assert issue2.id == "local-7" and issue2.number == 7
    assert issue2.status == "in_progress" and issue2.close_source == ""
    assert issue2.created_at == created and issue2.assignee_user_id == 11
    assert issue2.title == "remote title" and issue2.priority == "medium"
    assert issue2.external_ref.external_state == "opened"
    assert issue2.external_ref.external_url == "https://git.example.com/group/app/issues/43"


def test_delivery_and_issue_helpers():
    items = [models.AnalyticsDelivery()]
    enrich_delivery_mr_states(items)

    ref = models.ExternalRef(
        external_id="9",
        external_type="bug",
        external_url="https://tapd.example/1/bugtrace/bugs/view?bug_id=9",
        imported=True,
    )
    existing = models.Issue(
        id="old",
        status="done",
        number=8,
        project_id="p",
        repository_id="r",
        repository_ids=["r", "r2"],
        base_branch="main",
        external_ref=ref,
    )
    dst = models.Issue(external_ref=models.ExternalRef())
    apply_existing_issue(dst, existing)
    assert dst.id == "old"
    assert dst.external_ref.imported
    assert len(dst.repository_ids) == 2
    assert tapd_external_type(models.Issue(id="tapd-task-9")) == "task"
    assert tapd_external_type(models.Issue(kind="bug")) == "bug"
    gf = models.Issue(
        id="gf-repo-4",
        source="gongfeng",
        repository_id="repo",
        external_ref=models.ExternalRef(external_iid=4),
    )
    assert external_issue_key(gf) == "gongfeng:repo:4"
    a = models.Issue(
        id="a", created_at=dt.datetime.fromtimestamp(2, dt.UTC).replace(tzinfo=None)
    )
    b = models.Issue(
        id="bb",
        latest_task_id="t",
        created_at=dt.datetime.fromtimestamp(3, dt.UTC).replace(tzinfo=None),
    )
    assert better_issue(b, a)
    assert pick_issue_keeper([a, b]).id == "bb"
    merged = merge_issue_keep(
        a,
        models.Issue(
            latest_task_id="t",
            workflow_id="wf",
            assignee_id="u",
            repository_id="r",
            delivery_state="merged",
            delivery_updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
        ),
    )
    assert merged.latest_task_id == "t"
    assert merged.delivery_state == "merged"
    repository = models.Repository(
        id="repo",
        gongfeng_project_id="group/repo",
        web_url="https://git.example.com/group/repo",
    )
    for issue, want in (
        (models.Issue(repository_id="repo"), True),
        (models.Issue(repository_id="other"), False),
        (
            models.Issue(
                external_ref=models.ExternalRef(
                    external_url="https://git.example.com/group/repo/issues/9"
                )
            ),
            True,
        ),
        (models.Issue(id="gf-repo-9"), True),
        (models.Issue(id="gf-other-9"), False),
    ):
        assert same_gongfeng_repo(issue, repository, 9) is want
    assert not same_gongfeng_repo(models.Issue(), models.Repository(), 1)
    assert same_gongfeng_repo(
        models.Issue(
            external_ref=models.ExternalRef(
                external_url="https://git.example.com/group/repo/issues/9"
            )
        ),
        models.Repository(
            id="web",
            gongfeng_project_id="other/repo",
            web_url="https://git.example.com/group/repo",
        ),
        9,
    )
    assert (
        gongfeng_issue_scope(
            models.Issue(
                external_ref=models.ExternalRef(
                    external_url="https://git.example.com/group/repo/issues/1"
                )
            )
        )
        == "group/repo"
    )
    assert gongfeng_issue_scope(models.Issue(id="gf-repo-1")) == "repo"
    assert gongfeng_issue_scope(models.Issue()) == ""
    assert better_issue(models.Issue(workflow_id="wf"), models.Issue())
    assert better_issue(models.Issue(id="a"), models.Issue(id="long"))
    assert better_issue(
        models.Issue(
            created_at=dt.datetime.fromtimestamp(1, dt.UTC).replace(tzinfo=None)
        ),
        models.Issue(
            created_at=dt.datetime.fromtimestamp(2, dt.UTC).replace(tzinfo=None)
        ),
    )
    assert better_issue(models.Issue(id="a"), models.Issue(id="b"))
    assert parse_gongfeng_iid("gf-repo-12") == 12
    assert Service().tapd_user_directory(None) is None


def test_decode_created_record():
    gi = decode_created_record(
        '{"id":7,"iid":3,"title":"t","state":"opened"}',
        decode_gongfeng_issue,
        "gongfengIssue",
    )[0]
    assert gi.id == 7 and gi.iid == 3 and gi.title == "t" and gi.state == "opened"
    st = decode_created_record(
        '[{"id":"1001","name":"first"},{"id":"1002","name":"second"}]',
        decode_tapd_story,
        "tapdStory",
    )[0]
    assert st.id == "1001" and st.name == "first"
    for name, raw in (
        ("empty array", "[]"),
        ("invalid json", "not json"),
        ("scalar", '"created"'),
    ):
        gi, err = decode_created_record(raw, decode_gongfeng_issue, "gongfengIssue")
        assert err is not None, name
        assert gi.id == 0 and gi.iid == 0 and gi.title == ""


def test_gongfeng_mr_payload_visitors():
    def visited_iids(raw, stop_at):
        out = []

        def visit(items):
            out.append([item.iid for item in items])
            return len(out) == stop_at

        from hhcortex.tracker import visit_gongfeng_mr_payload

        visit_gongfeng_mr_payload(raw, visit)
        return out

    cases = {
        "wrapped list": ('{"data":[{"iid":1},{"iid":2}]}', [[1, 2], [], [0]]),
        "wrapped object": ('{"data":{"iid":3}}', [[3], [], [0]]),
        "items": ('{"items":[{"iid":4}]}', [[4], [0]]),
        "bare list": ("[{\"iid\":5},{\"iid\":6}]", [[5, 6]]),
        "bare object": ('{"iid":7}', [[], [7]]),
        "invalid": ("not json", []),
    }
    for name, (raw, want) in cases.items():
        assert visited_iids(raw, -1) == want, name
    assert visited_iids('{"data":[{"iid":1}]}', 1) == [[1]]


def test_gongfeng_mr_payload_callers():
    for raw in (
        '{"data":[{"id":90,"iid":9,"state":"opened","target_branch":"main"}]}',
        '{"data":{"id":90,"iid":9,"state":"opened","target_branch":"main"}}',
        '{"items":[{"id":90,"iid":9,"state":"opened","target_branch":"main"}]}',
        '[{"id":90,"iid":9,"state":"opened","target_branch":"main"}]',
        '{"id":90,"iid":9,"state":"opened","target_branch":"main"}',
    ):
        state, target, _ = parse_gongfeng_mr_details(raw, 9)
        assert state == "opened" and target == "main", raw
        global_id, iid, ok = parse_gongfeng_open_mr(raw, "main")
        assert ok and global_id == 90 and iid == 9, raw
        assert not parse_gongfeng_open_mr(raw, "release")[2], raw
        records = parse_gongfeng_mr_records(raw)
        assert len(records) == 1 and records[0].iid == 9, raw
    assert parse_gongfeng_mr_details('{"data":[{"iid":1,"state":"merged"}]}', 2)[0] == ""
    assert not parse_gongfeng_open_mr('{"data":[{"iid":1,"state":"merged"}]}', "")[2]


def test_pick_branch_mr():
    raw = (
        '{"data":['
        '{"id":101,"iid":7,"state":"closed","source_branch":"feature/x","target_branch":"master"},'
        '{"id":102,"iid":9,"state":"merged","source_branch":"feature/x","target_branch":"integrate"},'
        '{"id":103,"iid":11,"state":"opened","source_branch":"feature/other","target_branch":"master"},'
        '{"id":104,"iid":8,"state":"opened","source_branch":"feature/x","target_branch":"master"}'
        "]}"
    )
    got, ok = pick_branch_mr(parse_gongfeng_mr_records(raw), "feature/x")
    assert ok and got.iid == 9
    closed_only = (
        '[{"id":1,"iid":3,"state":"closed","source_branch":"feature/x"},'
        '{"id":2,"iid":5,"state":"closed","source_branch":"feature/x"}]'
    )
    got, ok = pick_branch_mr(parse_gongfeng_mr_records(closed_only), "feature/x")
    assert ok and got.iid == 5
    assert not pick_branch_mr(parse_gongfeng_mr_records('{"data":[]}'), "feature/x")[1]


def test_parse_gongfeng_mr_state_and_json_helpers():
    assert (
        parse_gongfeng_mr_state('{"data":[{"iid":215,"state":"merged"}]}', 215)
        == "merged"
    )
    assert (
        parse_gongfeng_mr_state('{"data":{"iid":1,"state":"opened"}}', 1) == "opened"
    )
    assert parse_gongfeng_mr_state('[{"iid":8,"state":"closed"}]', 8) == "closed"
    assert parse_gongfeng_mr_status(
        '{"data":[{"iid":286,"state":"merged","target_branch":"agentflow/integration"}]}',
        286,
    ) == ("merged", "agentflow/integration")
    assert parse_gongfeng_mr_status(
        '{"data":{"iid":67,"state":"merged","target_branch":"master"}}', 67
    ) == ("merged", "master")
    assert parse_gongfeng_time("2026-10-12T03:08:58+0000") == dt.datetime(
        2026, 10, 12, 3, 8, 58
    )
    assert parse_gongfeng_time("bad") is None
    assert parse_gongfeng_source_commit('{"data":{"iid":2,"source_commit":" sha "}}', 2) == "sha"


def test_parse_tapd_records_tasks():
    payloads = (
        ('{"limit":1,"offset":0,"count":1,"page":1,"data":[{"id":"1001","name":"开发任务","description":"任务正文",'
        '"status":"open","priority":"1","priority_label":"High","story_id":"9001"}]}'),
        ('{"data":[{"Task":{"id":"1001","name":"开发任务","description":"任务正文","status":"open",'
        '"priority_label":"High","story_id":"9001"}}]}'),
        ('{"tasks":[{"task":{"id":"1001","name":"开发任务","description":"任务正文","status":"open",'
        '"priority_label":"High","story_id":"9001"}}]}'),
    )
    for payload in payloads:
        records = parse_tapd_records(payload, "tasks")
        assert len(records) == 1
        assert records[0].name == "开发任务"
        assert records[0].description == "任务正文"
        assert records[0].priority_label == "High"
        assert records[0].story_id == "9001"


def test_pick_tapd_record_and_first_owner():
    raw = '{"count":2,"data":[{"id":"1001","name":"需求A"},{"id":"1002","name":"需求B"}]}'
    st = pick_tapd_record(raw, "story", " 1002 ")
    assert st.id == "1002" and st.name == "需求B"
    for kind, want in (
        ("story", "未找到 TAPD 需求 9999"),
        ("bug", "未找到 TAPD 缺陷 9999"),
        ("task", "未找到 TAPD 任务 9999"),
    ):
        with pytest.raises(TrackerError) as exc_info:
            pick_tapd_record(raw, kind, "9999")
        assert str(exc_info.value) == want
    with pytest.raises(TrackerError):
        pick_tapd_record("not json", "story", "1001")
    for value, want in (
        ("示例用户;", "示例用户"),
        ("示例用户;张三;", "示例用户"),
        (" example-maintainer ", "example-maintainer"),
        ("; ;alice;bob", "alice"),
        ("", ""),
        (";", ""),
    ):
        assert first_tapd_owner(value) == want
    assert parse_tapd_bugs(
        '{"count":2,"data":[{"id":"1010000000100002109","title":"国际站dnssec调用digns服务失败",'
        '"description":"## 问题描述\\n连接异常","status":"new","current_owner":"example-qa",'
        '"priority":"low","iteration_id":"1010000000100000333","created":"2026-09-10 10:11:11",'
        '"modified":"2026-09-10 10:11:11"},{"id":"1010000000100001998","title":"国际站Batch.Search报错",'
        '"description":"","status":"resolved","current_owner":"","priority":"middle",'
        '"created":"2026-09-10 10:10:59","modified":"2026-09-10 10:10:59"}]}'
    )[0].current_owner == "example-qa"
    assert tapd_owner_match_names("示例用户(example-maintainer);") == [
        "示例用户(example-maintainer)",
        "示例用户",
        "example-maintainer",
    ]
    assert not is_tapd_empty_result('{"data":[]}')
    assert close_source_for_status("closed") == "external"
    assert collect_tapd_stories({"data": [{"Story": {"id": "1", "name": "n"}}]})[0].name == "n"


def test_tracker_issues_serialization_helpers():
    assert decode_gongfeng_issue({"id": 1, "iid": 2}).iid == 2
    assert decode_tapd_story({"id": "1", "name": "n"}).name == "n"
    assert delivery_fields_present(models.Issue(delivery_state="merged"))
    assert not delivery_fields_present(models.Issue())
    with pytest.raises(DecodeError):
        decode_gongfeng_issue("not-object")