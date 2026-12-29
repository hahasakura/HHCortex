"""TAPD task import tests."""

from __future__ import annotations

import json
import os

import pytest

from hhcortex.domain import constants, models
from hhcortex.tracker import (
    TAPD_TASK_FIELDS,
    MCPClient,
    Service,
    TapdStory,
    TrackerError,
    prune_duplicate_external_issues,
    reconcile_tapd_issues,
    tapd_task_priority,
    tapd_task_status_to_status,
)
from tests.test_tracker_helpers import MCPGateway, MemIssueStore

TEST_TAPD_TASK_URL = (
    "https://www.tapd.cn/tapd_fe/10000000/task/detail/1010000000100000444"
)


async def test_import_and_resync_tapd_task():
    calls: list[tuple[str, dict]] = []

    def respond(_name: str, args: dict) -> str:
        tool = args.get("tool_name", "")
        tool_args = args.get("tool_args") or {}
        calls.append((tool, tool_args))
        assert tool == "tasks_get"
        assert tool_args.get("workspace_id") == "10000000"
        assert tool_args.get("id") == "1010000000100000444"
        assert tool_args.get("fields") == TAPD_TASK_FIELDS
        assert tool_args.get("limit") == 1
        status, title = "open", "TAPD 任务标题"
        if len(calls) > 1:
            status, title = "progressing", "更新的任务标题"
        return json.dumps(
            {
                "limit": 1,
                "offset": 0,
                "count": 1,
                "page": 1,
                "data": [
                    {
                        "id": "1010000000100000444",
                        "name": title,
                        "description": "任务正文",
                        "status": status,
                        "priority": "1",
                        "priority_label": "High",
                        "creator": "alice",
                        "owner": "someone_else",
                        "story_id": "9001",
                    }
                ],
            },
            ensure_ascii=False,
        )

    gateway = MCPGateway(respond)
    svc = Service()
    svc.tapd = gateway.client()
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp")},
        users=[
            models.User(id=7, login_name="example-maintainer"),
            models.User(id=8, login_name="someone_else"),
        ],
    )
    issue = await svc.import_tapd_story(
        store, "dp", "复制的标题\n" + TEST_TAPD_TASK_URL, 99
    )
    assert issue.kind == "requirement"
    assert issue.title == "TAPD 任务标题"
    assert issue.description == "任务正文"
    assert issue.status == "todo"
    assert issue.priority == "high"
    assert issue.assignee_user_id == 8
    assert issue.external_ref is not None
    assert issue.external_ref.external_type == "task"
    assert issue.external_ref.external_url == TEST_TAPD_TASK_URL
    assert issue.external_ref.imported
    issue.base_branch = "feature/continue-development"
    issue.repository_id = "repo-1"
    issue.repository_ids = ["repo-1"]
    issue.clarification = models.ClarificationAssessment(
        status=constants.ClarificationReady, summary="已澄清"
    )
    store.put_issue(issue)
    updated = await svc.resync_tapd_issue(store, issue)
    assert updated.id == issue.id
    assert updated.title == "更新的任务标题"
    assert updated.status == "todo"
    assert updated.external_ref is not None
    assert updated.external_ref.external_state == "progressing"
    assert updated.external_ref.external_type == "task"
    assert updated.external_ref.external_url == TEST_TAPD_TASK_URL
    assert updated.base_branch == issue.base_branch
    assert updated.repository_id == issue.repository_id
    assert updated.clarification.summary == "已澄清"
    assert updated.external_ref.imported
    assert len(calls) == 2
    assert await reconcile_tapd_issues(store, {}) == 0


async def test_import_tapd_task_rejects_different_returned_id():
    gateway = MCPGateway(
        lambda _name, _args: '{"data":[{"id":"9999","name":"另一个任务"}]}'
    )
    svc = Service()
    svc.tapd = gateway.client()
    store = MemIssueStore(projects={"dp": models.Project(id="dp")})
    with pytest.raises(TrackerError) as exc_info:
        await svc.import_tapd_story(store, "dp", TEST_TAPD_TASK_URL, 0)
    assert "未找到 TAPD 任务" in str(exc_info.value)
    assert store.issues() == []


async def test_tapd_record_identity_includes_workspace_and_type():
    svc = Service()
    store = MemIssueStore(projects={"dp": models.Project(id="dp")})
    record_id = "1001"
    for workspace, kind in (
        ("10000000", "requirement"),
        ("10000000", "bug"),
        ("10000000", "task"),
        ("10132092", "task"),
        ("10132092", "requirement"),
    ):
        await svc.upsert_tapd_record(
            store,
            "dp",
            workspace,
            TapdStory(id=record_id, name=workspace + kind),
            kind,
            0,
            True,
        )
    assert len(store.issues()) == 5
    updated = await svc.upsert_tapd_task(
        store,
        "dp",
        "10132092",
        TapdStory(id=record_id, name="updated task"),
        0,
        True,
    )
    assert len(store.issues()) == 5
    assert updated.external_ref is not None
    assert "/10132092/task/detail/" in updated.external_ref.external_url
    await prune_duplicate_external_issues(store)
    assert len(store.issues()) == 5


async def test_write_back_tapd_task_uses_task_and_original_workspace():
    calls: list[tuple[str, dict]] = []

    def respond(_name: str, args: dict) -> str:
        tool = args.get("tool_name", "")
        tool_args = args.get("tool_args") or {}
        calls.append((tool, tool_args))
        assert tool == "comments_create"
        assert tool_args.get("entry_type") == "task"
        assert tool_args.get("entry_id") == "1010000000100000444"
        assert tool_args.get("workspace_id") == "10000000"
        assert tool_args.get("description") == "任务澄清结果"
        return '{"id":"local-mock-comment"}'

    gateway = MCPGateway(respond)
    svc = Service()
    svc.tapd = gateway.client()
    store = MemIssueStore(
        projects={
            "dp": models.Project(id="dp", tapd_workspace_id="99999")
        }
    )
    issue = models.Issue(
        id="tapd-task-1010000000100000444",
        project_id="dp",
        source="tapd",
        kind="requirement",
        external_ref=models.ExternalRef(
            external_id="1010000000100000444",
            external_type="task",
            external_url=TEST_TAPD_TASK_URL,
        ),
    )
    await svc.write_back_clarification(store, issue, "任务澄清结果")
    assert len(calls) == 1


def test_tapd_task_status_and_priority():
    for value, want in (
        ("open", "todo"),
        ("progressing", "in_progress"),
        ("done", "done"),
    ):
        assert tapd_task_status_to_status(value) == want
    for value, want in (
        ("High", "high"),
        ("Medium", "medium"),
        ("Low", "low"),
        ("", "medium"),
    ):
        assert tapd_task_priority(value) == want


async def test_live_tapd_task_import_read_only():
    token = os.getenv("AGENTFLOW_LIVE_TAPD_MCP_TOKEN", "").strip()
    endpoint = os.getenv("AGENTFLOW_LIVE_TAPD_MCP_URL", "").strip()
    if token == "" or endpoint == "":
        pytest.skip(
            "set AGENTFLOW_LIVE_TAPD_MCP_TOKEN and AGENTFLOW_LIVE_TAPD_MCP_URL "
            "for read-only TAPD verification"
        )
    from hhcortex import repo

    store = await repo.open_test()
    try:
        await store.projects.put_project(
            models.Project(
                id="live-task-readonly", name="Read-only TAPD task verification"
            )
        )
        svc = Service()
        svc.tapd = MCPClient(
            endpoint, {"Authorization": "Bearer " + token}
        )
        issue = await svc.import_tapd_story(
            store, "live-task-readonly", "开发任务\n" + TEST_TAPD_TASK_URL, 0
        )
        assert issue.kind == "requirement" and issue.title != ""
        assert issue.external_ref is not None
        assert issue.external_ref.external_type == "task"
        assert issue.external_ref.external_url == TEST_TAPD_TASK_URL
        issue.base_branch = "feature/live-readonly-verification"
        await store.issues.put_issue(issue)
        updated = await svc.resync_tapd_issue(store, issue)
        assert updated.id == issue.id
        assert updated.base_branch == issue.base_branch
        assert updated.external_ref is not None
        assert updated.external_ref.external_type == "task"
        assert updated.external_ref.external_url == TEST_TAPD_TASK_URL
    finally:
        await store.close()