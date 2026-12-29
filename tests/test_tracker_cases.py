"""Additional tracker case tests."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from hhcortex.domain import constants, models
from hhcortex.tracker import (
    GongfengListedMR,
    Service,
    TrackerError,
    gongfeng_mr_merged_at,
    normalize_mr_state,
    parse_gongfeng_issues,
    parse_gongfeng_mr_details,
    parse_gongfeng_mr_records,
    parse_gongfeng_open_mr,
    parse_gongfeng_ref_names,
    parse_gongfeng_source_commit,
    parse_gongfeng_time,
    pick_branch_mr,
    work_commit_on_branch,
)
from tests.test_tracker_helpers import (
    FakeMRDeliveryStore,
    LandingStore,
    MCPGateway,
    MemIssueStore,
)


def _cv_gateway() -> MCPGateway:
    def respond(name: str, args: dict) -> str:
        if name == "search_project_issues":
            if (args or {}).get("state") == "opened":
                return (
                    '[{"id":101,"iid":7,"title":"Issue","description":"Body",'
                    '"state":"opened","priority":2,"created_at":"2026-01-01"}]'
                )
            return "[]"
        if name == "create_issue":
            return '{"id":102,"iid":8,"title":"Created","state":"opened"}'
        if name == "create_issue_note":
            return '{"id":1}'
        if name == "search_merge_request":
            return (
                '[{"id":22,"iid":9,"state":"opened",'
                '"source_branch":"feature","target_branch":"main",'
                '"source_commit":"abc123","sha":"abc123",'
                '"web_url":"https://git.example.com/group/repo/merge_requests/9"}]'
            )
        if name == "get_commit_refs":
            return '[{"name":"refs/heads/main"},{"name":"release"}]'
        if name == "proxy_execute_tool":
            tool = (args or {}).get("tool_name")
            if tool == "stories_get":
                return (
                    '{"data":[{"id":"100","name":"Story",'
                    '"description":"Story body","status":"open",'
                    '"priority":"high","owner":"alice","iteration_id":"it"}]}'
                )
            if tool == "bugs_get":
                return (
                    '{"data":[{"id":"200","title":"Bug",'
                    '"description":"Bug body","status":"new",'
                    '"priority":"middle","current_owner":"bob",'
                    '"iteration_id":"it"}]}'
                )
            if tool == "stories_create":
                return '{"id":"300","name":"Created story","status":"open"}'
            return "{}"
        return "{}"

    return MCPGateway(respond)


async def test_work_commit_landing():
    gateway = _cv_gateway()
    client = gateway.client()
    lookup = Service()
    state, target, _ = await lookup.lookup_mr_state(client, "group/repo", 9)
    assert (state, target) == ("opened", "main")
    cached, cached_target, _ = await lookup.lookup_mr_state(None, "group/repo", 9)
    assert (cached, cached_target) == (state, target)
    landed, ok = await work_commit_on_branch(client, "group/repo", 9, "main")
    assert (landed, ok) == (True, True)
    landed, ok = await work_commit_on_branch(client, "group/repo", 9, "missing")
    assert (landed, ok) == (False, True)
    store = LandingStore()
    store.repos = [
        models.Repository(
            id="repo",
            project_id="project",
            gongfeng_project_id="group/repo",
            default_branch="main",
        )
    ]
    store.rows = [
        models.MRDeliveryState(issue_id="invalid", mriid=0),
        models.MRDeliveryState(
            issue_id=constants.BaselinePromoteIssueID, mriid=8
        ),
        models.MRDeliveryState(
            issue_id="mainline", mriid=7, target_branch="main"
        ),
        models.MRDeliveryState(
            issue_id="issue",
            mr_project="group/repo",
            mriid=9,
            mrurl="https://git.example.com/group/repo/merge_requests/9",
            target_branch="integration",
        ),
    ]
    svc = Service()
    svc.gongfeng = gateway.client()
    await svc.sync_work_commits_on_default_branch(store)
    await svc.sync_work_commits_on_default_branch(store)
    assert store.landings == [True]
    bad_repo = models.Repository(
        id="bad",
        project_id="bad",
        gongfeng_project_id="bad/repo",
        default_branch="main",
    )
    bad_store = LandingStore()
    bad_store.repos = [
        models.Repository(default_branch="main"),
        models.Repository(gongfeng_project_id="x"),
        bad_repo,
    ]
    bad_store.rows = [
        models.MRDeliveryState(
            issue_id="x", mriid=1, target_branch="integration"
        )
    ]
    await Service().sync_work_commits_on_default_branch(bad_store)
    failing = LandingStore()
    failing.repos = [bad_repo]
    failing.rows_err = RuntimeError("rows")
    await svc.sync_work_commits_on_default_branch(failing)


async def test_tapd_scheduled_pool_round_trip():
    gateway = _cv_gateway()
    svc = Service()
    svc.tapd = gateway.client()
    store = MemIssueStore(
        issues={},
        repositories={},
        projects={
            "project": models.Project(
                id="project", tapd_workspace_id="ws", tapd_iteration_id="it"
            )
        },
        users=[
            models.User(id=1, login_name="alice"),
            models.User(id=2, login_name="bob"),
        ],
    )
    count, ids = await svc.pull_schedule_job(
        store,
        models.ScheduleJob(
            source="tapd",
            project_id="project",
            tapd_workspace_id="ws",
            tapd_iteration_id="it",
        ),
    )
    assert count == 2 and len(ids) == 2
    story = store.issue("tapd-100")
    assert story is not None and story.title == "Story"
    bug = store.issue("tapd-200")
    assert bug is not None and bug.kind == "bug"
    with pytest.raises(TrackerError):
        await svc.pull_schedule_job(store, models.ScheduleJob(source="tapd"))


async def test_tapd_manual_imports():
    gateway = _cv_gateway()
    svc = Service()
    svc.tapd = gateway.client()
    store = MemIssueStore(
        issues={},
        repositories={},
        projects={
            "project": models.Project(
                id="project", tapd_workspace_id="123", tapd_iteration_id="it"
            )
        },
        users=[
            models.User(id=7, login_name="alice"),
            models.User(id=8, login_name="bob"),
        ],
    )
    story = await svc.import_tapd_story(
        store,
        "project",
        "https://www.tapd.cn/123/prong/stories/view/100",
        7,
    )
    assert story.id == "tapd-100"
    bug = await svc.import_tapd_story(
        store,
        "project",
        "https://www.tapd.cn/123/bugs/view/200",
        8,
    )
    assert bug.id == "tapd-200"
    refreshed = await svc.resync_tapd_issue(store, story)
    assert refreshed.id == story.id
    refreshed = await svc.resync_tapd_issue(store, bug)
    assert refreshed.id == bug.id
    with pytest.raises(TrackerError):
        await svc.resync_tapd_issue(store, models.Issue())
    created = await svc.create_tapd_story(
        store,
        models.Issue(
            id="local-tapd",
            project_id="project",
            title="Create",
            description="Body",
        ),
    )
    assert created.id == "tapd-300"
    assert created.external_ref is not None
    with pytest.raises(TrackerError):
        await svc.create_tapd_story(
            store, models.Issue(project_id="missing")
        )
    with pytest.raises(TrackerError):
        await svc.import_tapd_story(store, "", "bad", 0)
    with pytest.raises(TrackerError):
        await svc.import_tapd_story(
            store,
            "missing",
            "https://www.tapd.cn/123/prong/stories/view/100",
            0,
        )


async def test_mr_state_sync_lifecycle_branches():
    svc = Service()
    assert await svc.sync_mr_delivery_states_once(None) is None
    svc.start_mr_state_sync(None)
    await svc.discover_promote_mrs(FakeMRDeliveryStore())
    await svc.discover_promote_mrs(None)
    store = FakeMRDeliveryStore()
    await svc.sync_mr_delivery_states_once(None)
    await svc.sync_mr_delivery_states_once(store)
    svc.start_mr_state_sync(store)
    svc.start_mr_state_sync(store)
    svc.stop_mr_state_sync()
    svc.stop_mr_state_sync()
    assert await work_commit_on_branch(None, "", 0, "") == (False, False)
    failing = FakeMRDeliveryStore()
    failing.discover_err = RuntimeError("discover")
    await Service().sync_mr_delivery_states_once(failing)
    pending = FakeMRDeliveryStore()
    pending.pending = [
        models.MRDeliveryState(mr_project="missing/repo", mriid=1)
    ]
    await Service().sync_mr_delivery_states_once(pending)
    unknown = Service()
    state, _, _ = await unknown.lookup_mr_state(None, "missing/repo", 2)
    assert state == "unknown"


async def test_tracker_does_not_use_host_codebuddy_credentials(
    tmp_path, monkeypatch
):
    home = tmp_path
    monkeypatch.setenv("HOME", str(home))
    directory = home / ".codebuddy"
    directory.mkdir(parents=True)
    (directory / "mcp.json").write_text(
        '{"mcpServers":{"gongfeng":{"headers":{"Authorization":"Bearer fixture-gf"}},'
        '"tapd":{"headers":{"Authorization":"Bearer fixture-tapd"}}}}',
        encoding="utf-8",
    )
    svc = Service()
    cfg = models.SyncConfig(
        gongfeng_mcpurl="https://mcp.example.test/gongfeng",
        tapdmcpurl="https://mcp.example.test/tapd",
    )
    svc.configure(cfg)
    assert svc.gongfeng is not None and svc.tapd is not None
    assert svc.gf_source == "none" and svc.tapd_source == "none"
    svc.set_auth_token("explicit-fixture-token")
    svc.configure(cfg)
    assert svc.gf_source == "env:AGENTFLOW_MCP_TOKEN"
    assert svc.tapd_source == "env:AGENTFLOW_MCP_TOKEN"


class _AuthDirectory:
    def users(self):
        return [models.User(id=99, login_name="auth-user")]

    def user_by_login_name(self, name: str):
        return models.User(id=99, login_name=name)


async def test_project_auth_user_directory_fallback():
    svc = Service()
    svc.project_auth = _AuthDirectory()
    directory = svc.tapd_user_directory(None)
    assert directory is not None
    assert await svc.resolve_tapd_assignee(None, "", "auth-user", 0) == 99


def test_gongfeng_parsing_variants():
    raw = (
        '{"data":[{"iid":1,"state":"closed","source_branch":"other"},'
        '{"iid":2,"state":"opened","source_branch":"feature",'
        '"target_branch":"main","source_commit":"abc",'
        '"merged_at":"2026-01-01T00:00:00Z"}]}'
    )
    items = parse_gongfeng_mr_records(raw)
    assert len(items) == 2
    issues = parse_gongfeng_issues(
        '{"issues":[{"id":4,"iid":4,"title":"wrapped"}]}'
    )
    assert len(issues) == 1
    issues = parse_gongfeng_issues('{"data":[]}')
    assert issues == []
    with pytest.raises(TrackerError):
        parse_gongfeng_issues("bad")
    picked, ok = pick_branch_mr(items, "feature")
    assert ok and picked.iid == 2
    assert parse_gongfeng_open_mr(raw, "main") == (0, 2, True)
    for variant in (
        ('{"data":{"iid":2,"state":"merged","target_branch":"main",'
        '"resolved_at":"2026-01-01 01:02:03"}}'),
        '{"items":[{"iid":2,"state":"reopened","target_branch":"dev"}]}',
        '[{"iid":2,"state":"opened","target_branch":"main"}]',
        '{"iid":2,"state":"closed","target_branch":"main"}',
    ):
        state, _, _ = parse_gongfeng_mr_details(variant, 2)
        assert state != "", variant
    assert (
        parse_gongfeng_source_commit(
            '{"data":{"iid":2,"source_commit":" sha "}}', 2
        )
        == "sha"
    )
    refs, ok = parse_gongfeng_ref_names(
        '{"data":[{"type":"branch","name":"main"},'
        '{"type":"tag","name":"v1"},{"name":" dev "}]}'
    )
    assert ok and len(refs or []) == 2
    _, ok = parse_gongfeng_ref_names("bad")
    assert not ok
    assert gongfeng_mr_merged_at(
        GongfengListedMR(
            state="merged", resolved_at="2026-01-01T00:00:00Z"
        )
    ) == dt.datetime(2026, 1, 1, 0, 0, 0)
    assert parse_gongfeng_time("bad") is None
    assert normalize_mr_state("unknown") == ""


async def test_service_state_and_empty_pull():
    svc = Service()
    svc.set_auth_token(" token ")
    svc.configure(models.SyncConfig())
    with pytest.raises(TrackerError):
        await svc.tracker_client_for_project("tapd", "")
    with pytest.raises(TrackerError):
        await svc.tracker_client_for_project("gongfeng", "")
    assert svc.begin_sync()
    assert not svc.begin_sync()
    assert svc.is_syncing()
    svc.end_sync()
    assert not svc.is_syncing()
    for index in range(205):
        svc.add_log(models.SyncLog(id=str(index)))
    logs = svc.logs()
    assert len(logs) == 100 and logs[0].id == "204"
    store = MemIssueStore(issues={}, repositories={}, projects={})
    await svc.pull_all(store)
    svc.configure(
        models.SyncConfig(
            auto_sync_enabled=True, auto_sync_interval_sec=1
        )
    )
    svc.start_auto_sync(store)
    svc.start_auto_sync(store)
    svc.stop_auto_sync()
    svc.stop_auto_sync()
    await asyncio.sleep(0)


async def test_gongfeng_service_round_trip():
    gateway = _cv_gateway()
    svc = Service()
    svc.gongfeng = gateway.client()
    repository = models.Repository(
        id="repo",
        project_id="project",
        provider="gongfeng",
        gongfeng_project_id="group/repo",
        web_url="https://git.example/group/repo",
    )
    store = MemIssueStore(
        issues={},
        repositories={"repo": repository},
        projects={"project": models.Project(id="project")},
    )
    count = await svc.pull_gongfeng_issues(svc.gongfeng, store, repository)
    assert count == 1
    pulled = store.issue("gf-repo-7")
    assert pulled is not None
    assert pulled.title == "Issue" and pulled.priority == "urgent"
    created = await svc.create_gongfeng_issue(
        store,
        models.Issue(
            id="local",
            repository_id="repo",
            project_id="project",
            title="New",
            priority="high",
        ),
    )
    assert created.id == "gf-repo-8"
    assert store.issue("local") is None
    await svc.write_back_clarification(store, pulled, " clarified ")
    with pytest.raises(TrackerError):
        await svc.write_back_clarification(store, pulled, "")
    await svc.write_back_clarification(store, models.Issue(), "x")
    await svc.pull_all(store)
    mr, ok = await svc.find_branch_mr("group/repo", "feature")
    assert ok and mr.iid == 9
    merged = await svc.ensure_and_merge_branch_mr(
        "group/repo", "feature", "main", "merge title", ""
    )
    assert merged == "!9"
    merged = await svc.ensure_and_merge_branch_mr(
        "group/repo", "same", "same", "", ""
    )
    assert merged == ""
    with pytest.raises(TrackerError):
        await svc.ensure_and_merge_branch_mr("", "", "", "", "")
    with pytest.raises(TrackerError):
        await svc.ensure_and_merge_branch_mr("", "feature", "main", "", "")
    with pytest.raises(TrackerError):
        await svc.create_gongfeng_issue(
            store, models.Issue(repository_id="missing")
        )
    mr, ok = await svc.find_branch_mr("", "feature")
    assert not ok
    assert mr.iid == 0
    job = models.ScheduleJob(source="gongfeng", project_id="project")
    count, _ = await svc.pull_schedule_job(store, job)
    assert count == 1
    with pytest.raises(TrackerError):
        await svc.pull_schedule_job(
            store, models.ScheduleJob(source="unknown")
        )