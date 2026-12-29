"""TAPD bug sync, import and resync tests."""

from __future__ import annotations

import pytest

from hhcortex.domain import constants, models
from hhcortex.tracker import (
    Service,
    TapdPool,
    TapdStory,
    TrackerError,
    parse_tapd_bugs,
    tapd_bug_status_to_status,
)
from tests.test_tracker_helpers import MCPGateway, MemIssueStore


def _single_payload_gateway(payload: str) -> MCPGateway:
    return MCPGateway(lambda _name, _args: payload)


def _service_with_tapd(gateway: MCPGateway) -> Service:
    svc = Service()
    svc.tapd = gateway.client()
    return svc


def _multi_gateway(stories_payload: str, bugs_payload: str) -> MCPGateway:
    def respond(_name: str, args: dict) -> str:
        wrapper = args.get("tool_name")
        if wrapper == "bugs_get":
            return bugs_payload
        return stories_payload

    return MCPGateway(respond)


def test_parse_tapd_bugs_maps_title_and_fields():
    payload = (
        '{"count":2,"data":['
        '{"id":"1010000000100002109","title":"国际站dnssec调用digns服务失败",'
        '"description":"## 问题描述\\n连接异常","status":"new",'
        '"current_owner":"example-qa","priority":"low",'
        '"iteration_id":"1010000000100000333",'
        '"created":"2026-09-10 10:11:11","modified":"2026-09-10 10:11:11"},'
        '{"id":"1010000000100001998","title":"国际站Batch.Search报错",'
        '"description":"","status":"resolved","current_owner":"",'
        '"priority":"middle","created":"2026-09-10 10:10:59",'
        '"modified":"2026-09-10 10:10:59"}'
        "]}"
    )
    bugs = parse_tapd_bugs(payload)
    assert len(bugs) == 2
    assert bugs[0].name == "国际站dnssec调用digns服务失败"
    assert bugs[0].description != ""
    assert bugs[0].current_owner == "example-qa"


def test_tapd_bug_status_to_status_map():
    cases = {
        "new": "todo",
        "New": "todo",
        "resolved": "in_review",
        "verified": "in_review",
        "closed": "closed",
        "reopened": "in_progress",
        "rejected": "cancelled",
        "postponed": "backlog",
        "": "backlog",
    }
    for value, want in cases.items():
        assert tapd_bug_status_to_status(value) == want


async def test_upsert_tapd_by_kind_dispatches_by_record_kind():
    svc = Service()
    store = MemIssueStore(
        projects={
            "dp": models.Project(
                id="dp", name="DemoDNS", tapd_workspace_id="10000000"
            )
        }
    )
    for kind, record_id, want_type in (
        ("story", "3001", "story"),
        ("bug", "3002", "bug"),
        ("task", "3003", "task"),
        ("", "3004", "story"),
    ):
        issue = await svc.upsert_tapd_by_kind(
            store,
            kind,
            "dp",
            "10000000",
            TapdStory(id=record_id, name="记录" + record_id),
            0,
            False,
        )
        assert issue.external_ref is not None
        assert issue.external_ref.external_type == want_type, kind


async def test_upsert_tapd_bug():
    svc = Service()
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", name="DemoDNS")}
    )
    issue = await svc.upsert_tapd_bug(
        store,
        "dp",
        "10000000",
        TapdStory(
            id="1010000000100002109",
            name="国际站dnssec调用digns服务失败",
            description="## 问题描述\n连接异常",
            status="new",
            priority="low",
            current_owner="example-qa",
        ),
        0,
        False,
    )
    assert issue.kind == "bug"
    assert issue.status == "todo"
    assert issue.description != ""
    assert issue.external_ref is not None
    assert issue.external_ref.external_type == "bug"
    assert "/bug/detail/1010000000100002109" in issue.external_ref.external_url


async def test_pull_tapd_pool_pulls_stories_and_bugs():
    stories_payload = (
        '{"count":1,"data":[{"id":"1001","name":"需求A",'
        '"description":"需求正文","status":"planned","creator":"example-pm",'
        '"owner":"zhangsan(low)","priority":"middle","iteration_id":"it1",'
        '"created":"2026-09-10 10:00:00","modified":"2026-09-10 10:00:00"}]}'
    )
    bugs_payload = (
        '{"count":1,"data":[{"id":"2001","title":"缺陷B",'
        '"description":"缺陷正文","status":"new","current_owner":"lisi",'
        '"severity":"normal","priority":"low","iteration_id":"it1",'
        '"created":"2026-09-10 10:00:00","modified":"2026-09-10 10:00:00"}]}'
    )
    gateway = _multi_gateway(stories_payload, bugs_payload)
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={
            "dp": models.Project(
                id="dp",
                name="Payments",
                tapd_workspace_id="10000000",
                tapd_iteration_id="it1",
            )
        },
        users=[
            models.User(id=7, login_name="example-pm"),
            models.User(id=8, login_name="zhangsan"),
            models.User(id=9, login_name="lisi"),
        ],
    )
    client, _ = await svc.tracker_client_for_project("tapd", "dp")
    seen: dict[str, bool] = {}
    count = await svc.pull_tapd_pool(
        client,
        store,
        TapdPool(project_id="dp", workspace_id="10000000", iteration_id="it1"),
        seen,
    )
    assert count == 2
    assert seen.get("1001") and seen.get("2001")
    wrapper_calls = [args for name, args in gateway.calls if name == "proxy_execute_tool"]
    assert len(wrapper_calls) >= 2
    tool_names = {args.get("tool_name") for args in wrapper_calls}
    assert {"stories_get", "bugs_get"} <= tool_names
    for args in wrapper_calls:
        tool_args = args.get("tool_args") or {}
        assert "description" in str(tool_args.get("fields"))
    story = store.issue("tapd-1001")
    assert story is not None
    assert story.kind == "requirement" and story.description == "需求正文"
    assert story.assignee_user_id == 8
    bug = store.issue("tapd-2001")
    assert bug is not None
    assert bug.kind == "bug" and bug.description == "缺陷正文"
    assert bug.assignee_user_id == 9
    assert bug.status == "todo"


async def test_import_tapd_story_from_detail_url():
    payload = (
        '{"data":[{"id":"1010000000100000555",'
        '"name":"国际站取回绑定套餐域名逻辑对齐国内站",'
        '"status":"status_38","priority":"3",'
        '"created":"2024-07-10 17:06:47"}]}'
    )
    gateway = _single_payload_gateway(payload)
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", name="DemoDNS")}
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100000555",
        0,
    )
    assert issue.id == "tapd-1010000000100000555"
    assert issue.source == "tapd"
    assert issue.project_id == "dp"
    assert issue.title == "国际站取回绑定套餐域名逻辑对齐国内站"
    assert issue.clarification.status == ""
    assert not issue.clarification.gated
    assert issue.external_ref is not None
    assert issue.external_ref.external_id == "1010000000100000555"
    assert issue.external_ref.imported
    stored = store.issue(issue.id)
    assert stored is not None and stored.title == issue.title


async def test_import_tapd_story_from_title_and_link():
    payload = (
        '{"data":[{"id":"1010000000100001554",'
        '"name":"TAPD 中的最新标题","status":"open"}]}'
    )
    gateway = _single_payload_gateway(payload)
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(projects={"dp": models.Project(id="dp")})
    link = (
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
    )
    canonical = (
        "https://www.tapd.cn/tapd_fe/10000000/story/detail/1010000000100001554"
    )
    issue = await svc.import_tapd_story(
        store, "dp", "【DP】用户复制的标题\n" + link, 0
    )
    assert issue.title == "TAPD 中的最新标题"
    assert issue.external_ref is not None
    assert issue.external_ref.external_url == canonical
    stored = store.issue(issue.id)
    assert stored is not None
    assert stored.external_ref is not None
    assert stored.external_ref.external_url == canonical


async def test_import_tapd_story_rejects_multiple_links_before_calling_tracker():
    svc = Service()
    store = MemIssueStore(projects={"dp": models.Project(id="dp")})
    with pytest.raises(ValueError) as exc_info:
        await svc.import_tapd_story(
            store,
            "dp",
            "https://tapd.example.com/tapd_fe/10000000/story/detail/1001\n"
            "https://tapd.example.com/tapd_fe/10000000/story/detail/1002",
            0,
        )
    assert "多个不同" in str(exc_info.value)
    assert store.issues() == []


async def test_import_tapd_story_refreshes_existing():
    gateway = _single_payload_gateway(
        '{"data":[{"id":"1001","name":"updated title","status":"open"}]}'
    )
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp")},
        issues={
            "tapd-1001": models.Issue(
                id="tapd-1001",
                project_id="dp",
                title="old",
                source="tapd",
                workflow_id="wf-1",
                external_ref=models.ExternalRef(
                    source="tapd", external_id="1001"
                ),
            )
        },
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1001",
        0,
    )
    assert issue.title == "updated title"
    assert issue.workflow_id == "wf-1"


async def test_import_tapd_story_assigns_handler_not_creator():
    gateway = _single_payload_gateway(
        '{"data":[{"id":"1010000000138984079","name":"handler story",'
        '"status":"open","creator":"example-pm","owner":"example-dev;"}]}'
    )
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", owner_id=42)},
        users=[
            models.User(id=7, login_name="example-pm"),
            models.User(id=8, login_name="example-dev"),
            models.User(id=42, login_name="owner", chinese_name="项目负责人"),
        ],
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000138984079",
        99,
    )
    assert issue.assignee_user_id == 8


async def test_import_tapd_story_matches_handler_login_in_parentheses():
    gateway = _single_payload_gateway(
        '{"data":[{"id":"2002","name":"login story","status":"open",'
        '"creator":"alice","owner":"示例用户(example-maintainer);"}]}'
    )
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", owner_id=42)},
        users=[
            models.User(
                id=7, login_name="example-maintainer", chinese_name="示例用户"
            )
        ],
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/2002",
        99,
    )
    assert issue.assignee_user_id == 7


async def test_import_tapd_story_falls_back_to_importer_when_handler_missing():
    gateway = _single_payload_gateway(
        '{"data":[{"id":"2003","name":"unknown handler","status":"open",'
        '"creator":"示例用户","owner":"ghost;"}]}'
    )
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", owner_id=42)},
        users=[
            models.User(
                id=7, login_name="example-maintainer", chinese_name="示例用户"
            ),
            models.User(id=42, login_name="owner", chinese_name="项目负责人"),
        ],
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/2003",
        99,
    )
    assert issue.assignee_user_id == 99


async def test_sync_tapd_story_falls_back_to_project_owner_when_handler_missing():
    gateway = _single_payload_gateway(
        '{"data":[{"id":"2004","name":"sync unknown","status":"open",'
        '"creator":"示例用户","owner":""}]}'
    )
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", owner_id=42)},
        users=[
            models.User(
                id=7, login_name="example-maintainer", chinese_name="示例用户"
            ),
            models.User(id=42, login_name="owner", chinese_name="项目负责人"),
        ],
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/2004",
        0,
    )
    assert issue.assignee_user_id == 42


async def test_import_tapd_story_keeps_existing_assignee():
    gateway = _single_payload_gateway(
        '{"data":[{"id":"2005","name":"updated","status":"open",'
        '"creator":"示例用户","owner":"张三;"}]}'
    )
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", owner_id=42)},
        users=[
            models.User(id=8, login_name="zhangsan", chinese_name="张三")
        ],
        issues={
            "tapd-2005": models.Issue(
                id="tapd-2005",
                project_id="dp",
                title="old",
                source="tapd",
                assignee_user_id=5,
                external_ref=models.ExternalRef(
                    source="tapd", external_id="2005"
                ),
            )
        },
    )
    issue = await svc.import_tapd_story(
        store,
        "dp",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/2005",
        99,
    )
    assert issue.assignee_user_id == 5


async def test_sync_tapd_story_does_not_score_or_gate():
    svc = Service()
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", name="DemoDNS")}
    )
    issue = await svc.upsert_tapd_story(
        store,
        "dp",
        "10000000",
        TapdStory(
            id="3001",
            name="【国内站】mq_flush_dns命令CMQ SDK连接异常",
            status="open",
        ),
        0,
        False,
    )
    assert not issue.clarification.gated
    assert issue.clarification.status == ""


async def test_resync_tapd_issue_refreshes_story_content():
    stories_payload = (
        '{"count":1,"data":[{"id":"1001","name":"需求A-新标题",'
        '"description":"新正文","status":"planned","owner":"zhangsan(low)",'
        '"priority":"high","iteration_id":"it1",'
        '"created":"2026-09-10 10:00:00","modified":"2026-09-20 10:00:00"}]}'
    )
    gateway = _multi_gateway(stories_payload, '{"count":0,"data":[]}')
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={
            "dp": models.Project(
                id="dp", name="DemoDNS", tapd_workspace_id="10000000"
            )
        }
    )
    seed = await svc.upsert_tapd_story(
        store,
        "dp",
        "10000000",
        TapdStory(
            id="1001",
            name="旧标题",
            description="旧正文",
            status="planned",
            owner="zhangsan",
            priority="middle",
            created="2026-09-10 10:00:00",
            modified="2026-09-10 10:00:00",
        ),
        0,
        True,
    )
    seed.clarification = models.ClarificationAssessment(
        status=constants.ClarificationReady, summary="已澄清"
    )
    seed.repository_ids = ["repo-1"]
    seed.repository_id = "repo-1"
    seed_synced_at = seed.external_ref.synced_at
    store.put_issue(seed)
    updated = await svc.resync_tapd_issue(store, seed)
    assert updated.title == "需求A-新标题"
    assert updated.description == "新正文"
    assert updated.clarification.summary == "已澄清"
    assert updated.clarification.status == constants.ClarificationReady
    assert updated.external_ref is not None
    assert updated.external_ref.imported
    assert updated.repository_ids == ["repo-1"]
    assert updated.external_ref.synced_at > seed_synced_at


async def test_resync_tapd_issue_refreshes_bug_content():
    bugs_payload = (
        '{"count":1,"data":[{"id":"2001","title":"缺陷B-新标题",'
        '"description":"缺陷新正文","status":"new","current_owner":"lisi",'
        '"severity":"normal","priority":"low","iteration_id":"it1",'
        '"created":"2026-09-10 10:00:00","modified":"2026-09-20 10:00:00"}]}'
    )
    gateway = _multi_gateway('{"count":0,"data":[]}', bugs_payload)
    svc = _service_with_tapd(gateway)
    store = MemIssueStore(
        projects={
            "dp": models.Project(
                id="dp", name="DemoDNS", tapd_workspace_id="10000000"
            )
        }
    )
    seed = await svc.upsert_tapd_bug(
        store,
        "dp",
        "10000000",
        TapdStory(
            id="2001",
            name="缺陷B旧标题",
            description="缺陷旧正文",
            status="new",
            current_owner="lisi",
            priority="middle",
            created="2026-09-10 10:00:00",
            modified="2026-09-10 10:00:00",
        ),
        0,
        False,
    )
    updated = await svc.resync_tapd_issue(store, seed)
    assert updated.title == "缺陷B-新标题"
    assert updated.kind == "bug"


async def test_resync_tapd_issue_rejects_non_tapd_source():
    svc = Service()
    store = MemIssueStore(
        projects={"dp": models.Project(id="dp", name="DemoDNS")}
    )
    with pytest.raises(TrackerError):
        await svc.resync_tapd_issue(
            store,
            models.Issue(id="local-1", project_id="dp", source="local"),
        )
    with pytest.raises(TrackerError):
        await svc.resync_tapd_issue(
            store,
            models.Issue(id="tapd-1001", project_id="dp", source="tapd"),
        )