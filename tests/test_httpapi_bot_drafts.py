"""Bot draft tests for pending writes, confirmation page and card actions."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.domain.constants import BotDraftDefaultSOP
from hhcortex.httpapi import bot_drafts, create_app, new_server
from hhcortex.httpapi import bot_drafts as bd
from hhcortex.repo import open_test
from hhcortex.repo.bot_pending_drafts import BOT_DRAFT_TTL


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser] | None = None) -> None:
        self.users = dict(users or {})

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


async def _bind_user(store: Any, bot: Any, sender: str, user_id: int) -> None:
    now = _utc_now()
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


async def _fixture() -> tuple[Any, Any, Any, FakeAuthClient]:
    store = await open_test()
    try:
        await store.users.put_user(models.User(id=42, login_name="owner", chinese_name="负责人"))
        await store.users.put_user(models.User(id=43, login_name="member", chinese_name="成员"))
        await store.projects.put_project(
            models.Project(id="other", key="OTH", name="别的项目", owner_id=42)
        )
        await store.projects.put_project(
            models.Project(
                id="p",
                key="LOOP",
                name="示例项目",
                owner_id=42,
                members=[models.ProjectMember(user_id=43, role="member")],
                default_repository_id="repo-default",
                workflow_id="wf-default",
            )
        )
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id="wf-default",
                name="默认流程",
                project_id="p",
                status="published",
            )
        )
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id="wf-alt",
                name="备用流程",
                project_id="p",
                status="published",
            )
        )
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id="wf-generic",
                name="通用模板",
                project_id="",
                status="published",
                generic=True,
            )
        )
        await store.catalog.put_repository(
            models.Repository(id="repo-default", project_id="p", name="默认仓库")
        )
        await store.catalog.put_repository(
            models.Repository(id="repo-alt", project_id="p", name="备用仓库")
        )
        await store.catalog.put_repository(
            models.Repository(id="repo-other", project_id="other", name="别的仓库")
        )
        bot = models.NotificationBot(
            id="cfg-bot",
            channel="wecom",
            bot_id="bot-1",
            project_id="p",
            owner_id=42,
            name="测试机器人",
            enabled=True,
            interaction_enabled=True,
            write_approval="confirm",
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        bot = await store.notifications.notification_bot(bot.id)
        await _bind_user(store, bot, "new-wecom-user", 43)
        auth = FakeAuthClient(
            {
                "member-token": AuthUser(id=43, login_name="member"),
                "owner-token": AuthUser(id=42, login_name="owner"),
            }
        )
        return store, bot, SimpleNamespace(
            store=store,
            repo=store,
            notifications=None,
            server=SimpleNamespace(
                notifications=None,
                env_public_url="http://platform.example/",
            ),
        ), auth
    except BaseException:
        await store.close()
        raise


def _draft(
    tool: str = "issues_save",
    body: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    payload = dict(body or {"projectId": "p", "title": "网页确认的需求"})
    draft: dict[str, Any] = {
        "tool": tool,
        "body": json.dumps(payload, ensure_ascii=False),
    }
    draft.update(extra)
    return draft


def _draft_id(text: str) -> str:
    marker = text.split("draft=", 1)[1]
    return marker.split(")", 1)[0].split()[0].strip()


def _install_dispatch(target: Any, calls: list[tuple[str, Any]] | None = None):
    recorded = calls if calls is not None else []
    handler = getattr(target, "assistant", None) or target

    async def dispatch(ctx: Any, user: Any, project_id: str, call: Any) -> str:
        tool = getattr(call, "tool", None)
        args = getattr(call, "arguments", None)
        if isinstance(call, dict):
            tool = call.get("tool")
            args = call.get("arguments")
        recorded.append((str(tool), args))
        if tool == "issues_save":
            return json.dumps({"id": "issue-1", "number": 1})
        if tool == "issues_dispatch":
            return json.dumps({"runId": "run-1"})
        return "{}"

    handler.dispatch_assistant_mcp_call = dispatch
    return handler, recorded


async def _create_pending(
    handler: Any,
    bot: Any,
    drafts: list[dict[str, Any]],
    *,
    summary: str = "1. 保存需求：网页确认的需求",
    user_id: int = 43,
    sender_id: str = "new-wecom-user",
    sop: Any = None,
) -> Any:
    pending = models.BotPendingDraft(
        config_id=bot.id,
        identity_scope=bot.bot_id,
        sender_id=sender_id,
        project_id=bot.project_id,
        user_id=user_id,
        interaction_id="turn-1",
        summary=summary,
        drafts=bot_drafts._serialize_drafts(drafts),
        sop=sop,
    )
    return await handler.store.assistant.create_bot_pending_draft(pending, dt.datetime.now(dt.UTC))


async def test_pure_draft_helpers_and_labels() -> None:
    assert bd.bot_draft_label("issues_save") == "保存需求"
    assert bd.bot_draft_label(" workflows_delete ") == "删除LOOP"
    assert bd.bot_draft_label("unknown_tool") == "unknown_tool"
    assert bd.bot_draft_label("docs_update") == "docs_update"

    draft = _draft(body={"projectId": "p", "title": "  标题  "})
    assert bd.bot_draft_summary_text(draft) == "保存需求：标题"
    assert bd.bot_draft_summary_line(draft) == "保存需求：标题"
    assert (
        bd.bot_draft_summary_line_for(draft, "默认仓库", "默认流程")
        == "保存需求：标题（仓库：默认仓库）（LOOP：默认流程）"
    )
    assert bd.bot_draft_summary_line_sop(draft, "备用流程") == "保存需求：标题（LOOP：备用流程）"

    no_sop = _draft(body={"projectId": "p", "title": "不绑定流程", "sopMode": "none"})
    assert bd.bot_draft_without_sop(no_sop) is True
    assert bd.bot_draft_without_sop(draft) is False
    assert bd.bot_draft_without_sop({**draft, "tool": "projects_save"}) is False
    assert bd.bot_draft_without_sop(_draft(body={"sopMode": 1})) is False  # type: ignore[arg-type]

    repo_draft = _draft(body={"projectId": "p", "repositoryIds": ["  ", "repo-alt"], "repositoryId": "x"})
    assert bd.bot_draft_issue_repository(repo_draft) == "repo-alt"
    assert bd.bot_draft_issue_repository(_draft(body={"projectId": "p", "repositoryId": " repo-1 "})) == "repo-1"
    assert bd.bot_draft_issue_repository({"tool": "issues_save", "body": "not-json"}) == ""
    assert bd.bot_draft_issue_repository({"tool": "issues_save", "body": {}}) == ""

    created = _draft(result=json.dumps({"id": " issue-9 ", "number": 9}))
    assert bd.bot_draft_created_issue(created) == "issue-9"
    assert bd.bot_draft_created_issue({**created, "tool": "projects_save"}) == ""
    assert bd.bot_draft_created_issue({**created, "result": ""}) == ""
    assert bd.bot_draft_created_issue({**created, "result": "{bad"}) == ""

    assert bd.bot_result_run_id('{"runId":" run-1 "}') == "run-1"
    assert bd.bot_result_run_id('{"runId": 1}') == ""
    assert bd.bot_result_run_id("not-json") == ""
    assert bd.bot_result_run_id(None) == ""
    assert bd.bot_run_label("run-1") == "（运行 run-1）"
    assert bd.bot_run_label("") == ""

    assert bd.bot_draft_state_reply(
        models.BotPendingDraft(status=bd.BOT_DRAFT_EXECUTED, result="已完成：保存需求：x")
    ) == "操作已执行：\n已完成：保存需求：x"
    assert bd.bot_draft_state_reply(
        models.BotPendingDraft(status=bd.BOT_DRAFT_CANCELLED, reason="用户取消")
    ) == "这份操作已取消，没有执行。（用户取消）"
    assert bd.bot_draft_state_reply(models.BotPendingDraft(status="odd")) == "这份操作的状态：odd"


async def test_set_draft_body_field_matches_go_json() -> None:
    out = bd.set_draft_body_field('{"a":1,"b":"<x>&"}', "c", [1, 2])
    assert out == '{"a":1,"b":"\\u003cx\\u003e\\u0026","c":[1,2]}'
    removed = bd.set_draft_body_field('{"a":1,"b":2}', "b", None)
    assert removed == '{"a":1}'
    assert bd.set_draft_body_field("", "k", "v") == '{"k":"v"}'
    assert bd.set_draft_body_field("bad", "k", "v") == '{"k":"v"}'
    as_dict = bd.set_draft_body_field({"a": 1}, "b", "c")
    assert as_dict == {"a": 1, "b": "c"}
    as_bytes = bd.set_draft_body_field(b'{"a":1}', "b", None)
    assert as_bytes == b'{"a":1}'
    line_sep = bd.set_draft_body_field("{}", "k", "\u2028\u2029")
    assert line_sep == '{"k":"\\u2028\\u2029"}'


async def test_bot_draft_card_choices() -> None:
    assert bd.bot_draft_card_choices(models.BotPendingDraft()) is None
    sop = models.BotDraftSOP(index=1, workflow_id="wf-alt", repository_id="repo-alt")
    bare = models.BotPendingDraft(sop=sop)
    assert bd.bot_draft_card_choices(bare) is None
    picked = models.BotPendingDraft(sop=sop, choice="wf-default", repo_choice="repo-default")
    assert bd.bot_draft_card_choices(picked, True) == [
        {
            "index": 1,
            "workflowId": "wf-default",
            "repositoryId": "repo-default",
            "start": True,
        }
    ]
    defaulted = models.BotPendingDraft(sop=sop, choice=BotDraftDefaultSOP)
    assert bd.bot_draft_card_choices(defaulted, False) == [
        {
            "index": 1,
            "workflowId": "",
            "repositoryId": "repo-alt",
            "start": False,
        }
    ]
    empty_sop = models.BotPendingDraft(sop=models.BotDraftSOP(index=0), repo_choice="repo-x")
    assert bd.bot_draft_card_choices(empty_sop) == [
        {
            "index": 0,
            "workflowId": "",
            "repositoryId": "repo-x",
            "start": False,
        }
    ]


async def test_serialization_and_pending_draft_view() -> None:
    store, bot, handler, _auth = await _fixture()
    try:
        draft = _draft(
            body={"projectId": "p", "title": "网页确认的需求", "workflowId": "wf-alt", "repositoryId": "repo-alt"},
            warnings=["请确认"],
            save_error="boom",
            result='{"id":"should-not-appear"}',
            decision="approved",
        )
        raw = bd._serialize_drafts([draft])
        assert len(raw) > 0
        assert '"result"' not in raw
        stored = json.loads(raw)
        assert stored[0]["saveError"] == "boom"
        assert stored[0]["warnings"] == ["请确认"]
        assert stored[0]["decision"] == "approved"
        assert stored[0]["body"]["title"] == "网页确认的需求"

        class Review:
            def to_wire(self) -> dict[str, Any]:
                return {"outcome": "allow"}

        review_raw = json.loads(bd._serialize_drafts([{**draft, "review": Review(), "proposal": Review()}]))
        assert review_raw[0]["review"] == {"outcome": "allow"}
        assert review_raw[0]["proposal"] == {"outcome": "allow"}

        pending = await _create_pending(
            handler,
            bot,
            [draft],
            summary="1. 保存需求：网页确认的需求",
        )
        view = await bd.bot_draft_view(handler, pending)
        assert view["id"] == pending.id
        assert view["status"] == "pending"
        assert view["botName"] == "测试机器人"
        assert view["projectName"] == "示例项目"
        assert view["operations"] == ["1. 保存需求：网页确认的需求"]
        assert "drafts" not in view
        assert "results" not in view
        assert view["newIssues"] == [
            {
                "index": 0,
                "title": "保存需求：网页确认的需求",
                "workflowId": "wf-alt",
                "defaultWorkflowId": "wf-default",
                "defaultWorkflowName": "默认流程",
                "repositoryId": "repo-alt",
                "defaultRepositoryId": "repo-default",
                "defaultRepositoryName": "默认仓库",
            }
        ]
        assert [item["id"] for item in view["repositories"]] == ["repo-alt", "repo-default"]
        wf_names = {item["id"]: item["name"] for item in view["workflows"]}
        assert wf_names["wf-alt"] == "备用流程"
        assert wf_names["wf-default"] == "默认流程"
        assert wf_names["wf-generic"] == "通用 · 通用模板"

        # The choice picked on the chat card overrides the new issue's selection.
        pending.sop = models.BotDraftSOP(index=0, workflow_id="wf-alt", repository_id="repo-alt")
        pending.choice = BotDraftDefaultSOP
        pending.repo_choice = "repo-default"
        await store.assistant.begin_bot_pending_draft(pending.id, 43, dt.datetime.now(dt.UTC))
        await store.assistant.finish_bot_pending_draft(
            pending.id, bd.BOT_DRAFT_EXECUTED, "已完成：x", dt.datetime.now(dt.UTC)
        )
        done = await store.assistant.bot_pending_draft(pending.id, dt.datetime.now(dt.UTC))
        done_view = await bd.bot_draft_view(handler, done)
        assert done_view["results"] == ["已完成：x"]
        assert "newIssues" not in done_view
    finally:
        await store.close()


async def test_project_catalog_helpers() -> None:
    store, _bot, handler, _auth = await _fixture()
    try:
        assert await bd.bot_workflow_name(handler, "wf-default") == "默认流程"
        assert await bd.bot_workflow_name(handler, "missing") == "missing"
        assert await bd.bot_workflow_name(handler, "") == "未绑定"
        assert await bd.bot_repository_name(handler, "repo-alt") == "备用仓库"
        assert await bd.bot_repository_name(handler, "missing") == "missing"

        assert await bd.bot_default_repository(handler, "p") == ("repo-default", "默认仓库")
        assert await bd.bot_default_repository(handler, "nope") == ("", "")
        repos = await bd.bot_draft_repositories(handler, "p")
        assert repos == [
            {"id": "repo-alt", "name": "备用仓库"},
            {"id": "repo-default", "name": "默认仓库"},
        ]
        assert await bd.bot_draft_repository_label(handler, "p", "repo-alt") == "备用仓库"
        assert await bd.bot_draft_repository_label(handler, "p", "") == "项目默认 · 默认仓库"

        workflows = await bd.bot_draft_workflows(handler, "p", "wf-alt")
        assert workflows == [
            {"id": "wf-alt", "name": "备用流程"},
            {"id": "wf-default", "name": "默认流程"},
            {"id": "wf-generic", "name": "通用 · 通用模板"},
        ]
        no_generic = [w for w in workflows if w["id"] != "wf-generic"]
        assert len(no_generic) == 2

        draft = _draft(body={"projectId": "p", "title": "新需求"})
        assert await bd.bot_draft_new_issue(handler, draft) is True
        assert await bd.bot_draft_new_issue(handler, {**draft, "tool": "projects_save"}) is False
        assert await bd.bot_draft_issue_sop(handler, "p", draft) == ("", "wf-default", True)
        assert await bd.bot_draft_issue_workflow(handler, "p", draft) == ("wf-default", True)
        explicit = _draft(body={"projectId": "p", "workflowId": "wf-alt"})
        assert await bd.bot_draft_issue_sop(handler, "p", explicit) == ("wf-alt", "wf-default", True)
        assert await bd.bot_draft_issue_workflow(handler, "p", explicit) == ("wf-alt", True)
        no_sop = _draft(body={"projectId": "p", "sopMode": "none"})
        assert await bd.bot_draft_issue_sop(handler, "p", no_sop) == ("", "", False)
        issues = await bd.bot_draft_new_issues(handler, "p", [draft, no_sop, explicit])
        assert [(i["index"], i["workflowId"]) for i in issues] == [(0, ""), (2, "wf-alt")]
        assert issues[0]["defaultWorkflowName"] == "默认流程"
    finally:
        await store.close()


async def test_origin_and_record_best_effort() -> None:
    class FakeInteractions:
        def __init__(self) -> None:
            self.item = models.BotInteraction(id="turn-1", conversation_id="conv-1")
            self.conv = models.BotConversation(
                id="conv-1", bot_id="cfg-bot", chat_type="single", chat_id="chat-1"
            )

        async def bot_interaction(self, item_id: str) -> Any:
            if item_id != self.item.id:
                raise LookupError(item_id)
            return self.item

        async def bot_conversation(self, conv_id: str) -> Any:
            if conv_id != self.conv.id:
                raise LookupError(conv_id)
            return self.conv

    recorded: list[Any] = []

    class FakeStore:
        bot_interactions = FakeInteractions()

        async def record_bot_chat_origin(self, origin: Any) -> None:
            recorded.append(origin)

    handler = SimpleNamespace(store=FakeStore())
    draft = models.BotPendingDraft(
        config_id="cfg-bot",
        project_id="p",
        interaction_id="turn-1",
        sender_id="s1",
        user_id=43,
    )
    origin, ok = await bd.bot_draft_origin(handler, draft)
    assert ok is True
    assert origin.config_id == "cfg-bot"
    assert origin.project_id == "p"
    assert origin.conversation_id == "conv-1"
    assert origin.chat_type == "single"
    assert origin.chat_id == "chat-1"
    assert origin.sender_id == "s1"
    assert origin.user_id == 43

    missing, ok2 = await bd.bot_draft_origin(handler, models.BotPendingDraft(interaction_id="missing"))
    assert ok2 is False
    assert missing.config_id == ""
    wrong_conv = models.BotPendingDraft(config_id="other", interaction_id="turn-1")
    _, ok3 = await bd.bot_draft_origin(handler, wrong_conv)
    assert ok3 is False

    await bd.record_bot_origin(handler, origin, True, "issue-9")
    assert len(recorded) == 1
    assert recorded[0].issue_id == "issue-9"
    assert recorded[0].run_id == ""
    await bd.record_bot_origin(handler, origin, False, "issue-9")
    await bd.record_bot_origin(handler, origin, True, "")
    assert len(recorded) == 1

    class BrokenStore:
        async def record_bot_chat_origin(self, origin: Any) -> None:
            raise RuntimeError("db down")

    await bd.record_bot_origin(SimpleNamespace(store=BrokenStore()), origin, True, "issue-1")


async def test_confirm_bot_drafts_requires_public_url() -> None:
    handler = SimpleNamespace(server=SimpleNamespace(notifications=None, env_public_url=""))
    text = await bd.confirm_bot_drafts(handler, {}, SimpleNamespace(id="cfg", project_id="p"), SimpleNamespace(id=1), {}, [])
    assert text.startswith("\n\n这次需要修改平台数据，但平台还没有配置对外访问地址")


async def test_confirm_bot_drafts_creates_pending_and_links() -> None:
    store, bot, handler, _auth = await _fixture()
    try:
        item = models.BotInteraction(id="turn-1", sender_id="new-wecom-user")
        user = await store.users.user(43)
        text = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            item,
            [_draft(body={"projectId": "p", "title": "网页确认的需求"})],
        )
        assert "以下操作需要你在平台确认后才会执行（30 分钟内有效）：" in text
        assert "1. 保存需求：网页确认的需求（仓库：项目默认 · 默认仓库）（LOOP：项目默认 · 默认流程）" in text
        assert "确认页可以更换仓库和 LOOP，并选择创建后立即启动。" in text
        assert "[在平台确认这些操作](http://platform.example/bot-approve.html#draft=" in text
        assert "在平台确认这些操作：\n" not in text
        draft_id = _draft_id(text)
        assert len(draft_id) == 32

        # Plain-text channels keep the URL on its own line.
        plain_bot = models.NotificationBot(
            id="cfg-feishu",
            channel="feishu",
            bot_id="fb-1",
            project_id="p",
            owner_id=42,
            name="飞书机器人",
            enabled=True,
            interaction_enabled=True,
            write_approval="confirm",
        )
        plain = await bd.confirm_bot_drafts(
            handler,
            {},
            plain_bot,
            user,
            models.BotInteraction(id="turn-2", sender_id="feishu-user"),
            [_draft(body={"projectId": "p", "title": "纯文本确认"})],
        )
        assert "[在平台确认这些操作](" not in plain
        assert plain.endswith(
            "在平台确认这些操作：\nhttp://platform.example/bot-approve.html#draft=" + _draft_id(plain)
        )
        plain_saved = await store.assistant.bot_pending_draft(_draft_id(plain), dt.datetime.now(dt.UTC))
        assert plain_saved.config_id == "cfg-feishu"
        assert plain_saved.identity_scope == "cfg-feishu"
        assert plain_saved.sender_id == "feishu-user"

        saved = await store.assistant.bot_pending_draft(draft_id, dt.datetime.now(dt.UTC))
        assert saved.status == bd.BOT_DRAFT_PENDING
        assert saved.user_id == 43
        assert saved.interaction_id == "turn-1"
        assert saved.sop is not None
        assert saved.sop.workflow_id == ""
        assert saved.sop.default_name == "默认流程"
        assert saved.sop.default_repository_name == "默认仓库"
        assert [r.id for r in saved.sop.repositories] == ["repo-alt", "repo-default"]
        assert [w.id for w in saved.sop.workflows] == ["wf-alt", "wf-default", "wf-generic"]
        assert (saved.expires_at - saved.created_at) == BOT_DRAFT_TTL
    finally:
        await store.close()


async def test_confirm_bot_drafts_sop_none_and_repo_labels() -> None:
    store, bot, handler, _auth = await _fixture()
    try:
        item = models.BotInteraction(id="turn-1", sender_id="new-wecom-user")
        user = await store.users.user(43)
        no_sop = _draft(body={"projectId": "p", "title": "不用流程", "sopMode": "none"})
        text = await bd.confirm_bot_drafts(handler, {}, bot, user, item, [no_sop])
        assert "1. 保存需求：不用流程（仓库：项目默认 · 默认仓库）（LOOP：不使用 LOOP）" in text
        assert "确认页可以更换仓库和 LOOP" not in text

        # Non-empty repository named by the model is labeled by its name.
        named = _draft(body={"projectId": "p", "title": "指定仓库", "repositoryId": "repo-alt"})
        text2 = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            models.BotInteraction(id="turn-2", sender_id="new-wecom-user"),
            [named],
        )
        assert "1. 保存需求：指定仓库（仓库：备用仓库）（LOOP：项目默认 · 默认流程）" in text2
    finally:
        await store.close()


async def test_confirm_route_executes_once_and_cancel() -> None:
    store, bot, handler, auth = await _fixture()
    try:
        server = new_server(
            store=store,
            auth_client=auth,
            docker_ready=False,
            env_public_url="http://platform.example/",
        )
        bot_drafts.register_routes(server)
        assert server.handlers["assistant"] is server.assistant
        _installed, calls = _install_dispatch(server)

        item = models.BotInteraction(id="turn-1", sender_id="new-wecom-user")
        user = await store.users.user(43)
        text = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            item,
            [_draft(body={"projectId": "p", "title": "网页确认的需求!"})],
        )
        draft_id = _draft_id(text)

        async with _client(server) as client:
            # Unauthenticated and bearer requests never confirm drafts.
            no_cookie = await client.get(f"/api/bot-drafts/{draft_id}")
            assert no_cookie.status_code == 401
            assert no_cookie.json() == {"error": "请先登录平台"}
            bearer = await client.get(
                f"/api/bot-drafts/{draft_id}",
                headers={"Authorization": "Bearer token"},
            )
            assert bearer.status_code == 401
            assert bearer.json() == {"error": "请使用平台网页登录确认"}

            member_headers = {"Cookie": "agentflow_user=member-token"}
            owner_headers = {"Cookie": "agentflow_user=owner-token"}
            other = await client.get(f"/api/bot-drafts/{draft_id}", headers=owner_headers)
            assert other.status_code == 404
            assert other.json() == {"error": "确认链接无效或不属于当前账号"}

            view = await client.get(f"/api/bot-drafts/{draft_id}", headers=member_headers)
            assert view.status_code == 200
            body = view.json()
            assert body["status"] == "pending"
            assert len(body["operations"]) == 1
            assert body["operations"][0].startswith("1. 保存需求：网页确认的需求!（仓库：项目默认 · 默认仓库）（LOOP：")
            assert "drafts" not in body

            other_post = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={**owner_headers, "Origin": "http://testserver"},
                json={},
            )
            assert other_post.status_code == 404

            cross_origin = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers=member_headers,
                json={},
            )
            assert cross_origin.status_code == 403
            assert cross_origin.json() == {"error": "请从平台页面操作"}

            evil_origin = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={**member_headers, "Origin": "http://evil.example"},
                json={},
            )
            assert evil_origin.status_code == 403
            assert evil_origin.json() == {"error": "cross-origin request denied"}

            bad_json = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={**member_headers, "Origin": "http://testserver", "Content-Type": "application/json"},
                content="{bad",
            )
            assert bad_json.status_code == 400

            done = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={**member_headers, "Origin": "http://testserver"},
                json={},
            )
            assert done.status_code == 200
            done_body = done.json()
            assert done_body["status"] == "executed"
            assert done_body["results"] == [
                "已完成：保存需求：网页确认的需求!（仓库：项目默认 · 默认仓库）（LOOP：默认流程）"
            ]
            assert len(calls) == 1
            assert calls[0][0] == "issues_save"
            assert calls[0][1]["body"]["projectId"] == "p"

            again = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={**member_headers, "Origin": "http://testserver"},
                json={},
            )
            assert again.status_code == 200
            assert again.json()["status"] == "executed"
            assert len(calls) == 1

            # Second draft cancelled by the user.
            text2 = await bd.confirm_bot_drafts(
                handler,
                {},
                bot,
                user,
                models.BotInteraction(id="turn-2", sender_id="new-wecom-user"),
                [_draft(body={"projectId": "p", "title": "取消我"})],
            )
            second = _draft_id(text2)
            cancelled = await client.post(
                f"/api/bot-drafts/{second}/cancel",
                headers={**member_headers, "Origin": "http://testserver"},
                json={},
            )
            assert cancelled.status_code == 200
            cancelled_body = cancelled.json()
            assert cancelled_body["status"] == "cancelled"
            assert cancelled_body["reason"] == "用户在平台页面取消"
            after_cancel = await client.post(
                f"/api/bot-drafts/{second}/confirm",
                headers={**member_headers, "Origin": "http://testserver"},
                json={},
            )
            assert after_cancel.status_code == 200
            assert after_cancel.json()["status"] == "cancelled"
            assert len(calls) == 1
    finally:
        await store.close()


async def test_confirm_route_applies_sop_repo_choice_and_starts() -> None:
    store, bot, handler, auth = await _fixture()
    try:
        server = new_server(
            store=store,
            auth_client=auth,
            docker_ready=False,
            env_public_url="http://platform.example",
        )
        bot_drafts.register_routes(server)
        _installed, calls = _install_dispatch(server)
        item = models.BotInteraction(id="turn-1", sender_id="new-wecom-user")
        user = await store.users.user(43)
        text = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            item,
            [_draft(body={"projectId": "p", "title": "换流程和仓库"})],
        )
        draft_id = _draft_id(text)

        async with _client(server) as client:
            response = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={
                    "Cookie": "agentflow_user=member-token",
                    "Origin": "http://testserver",
                },
                json={
                    "choices": [
                        {
                            "index": 0,
                            "workflowId": "wf-alt",
                            "repositoryId": "repo-alt",
                            "start": True,
                        }
                    ]
                },
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["status"] == "executed"
            assert payload["results"] == [
                "已完成：保存需求：换流程和仓库（仓库：备用仓库）（LOOP：备用流程）",
                "已启动：备用流程（运行 run-1）",
            ]

        assert [tool for tool, _args in calls] == ["issues_save", "issues_dispatch"]
        saved_args = calls[0][1]
        assert saved_args["body"]["workflowId"] == "wf-alt"
        assert saved_args["body"]["repositoryIds"] == ["repo-alt"]
        assert saved_args["body"]["repositoryId"] == "repo-alt"
        assert "repositoryBranches" not in saved_args["body"]
        assert calls[1][1]["path"] == {"id": "issue-1"}
    finally:
        await store.close()


async def test_confirm_route_default_choice_drops_explicit_flow_and_repo() -> None:
    store, bot, handler, auth = await _fixture()
    try:
        server = new_server(
            store=store,
            auth_client=auth,
            docker_ready=False,
            env_public_url="http://platform.example",
        )
        bot_drafts.register_routes(server)
        _installed, calls = _install_dispatch(server)
        user = await store.users.user(43)
        text = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            models.BotInteraction(id="turn-1", sender_id="new-wecom-user"),
            [
                _draft(
                    body={
                        "projectId": "p",
                        "title": "改回默认",
                        "workflowId": "wf-alt",
                        "repositoryIds": ["repo-alt"],
                        "repositoryId": "repo-alt",
                        "repositoryBranches": {"repo-alt": "dev"},
                    }
                )
            ],
        )
        draft_id = _draft_id(text)
        async with _client(server) as client:
            response = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={
                    "Cookie": "agentflow_user=member-token",
                    "Origin": "http://testserver",
                },
                json={"choices": [{"index": 0, "workflowId": "", "repositoryId": "", "start": False}]},
            )
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "executed"
            assert body["results"] == [
                "已完成：保存需求：改回默认（仓库：项目默认 · 默认仓库）（LOOP：默认流程）"
            ]
        saved = calls[0][1]["body"]
        assert "workflowId" not in saved
        assert "repositoryIds" not in saved
        assert "repositoryId" not in saved
        assert "repositoryBranches" not in saved
    finally:
        await store.close()


async def test_confirm_route_rejects_foreign_sop_and_repository() -> None:
    store, bot, handler, auth = await _fixture()
    try:
        server = new_server(
            store=store,
            auth_client=auth,
            docker_ready=False,
            env_public_url="http://platform.example",
        )
        bot_drafts.register_routes(server)
        _installed, calls = _install_dispatch(server)
        user = await store.users.user(43)
        headers = {"Cookie": "agentflow_user=member-token", "Origin": "http://testserver"}

        async with _client(server) as client:
            text = await bd.confirm_bot_drafts(
                handler,
                {},
                bot,
                user,
                models.BotInteraction(id="turn-1", sender_id="new-wecom-user"),
                [_draft(body={"projectId": "p", "title": "坏选择"})],
            )
            draft_id = _draft_id(text)
            foreign_wf = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers=headers,
                json={"choices": [{"index": 0, "workflowId": "wf-missing"}]},
            )
            assert foreign_wf.status_code == 200
            wf_body = foreign_wf.json()
            assert wf_body["status"] == "failed"
            assert wf_body["results"] == ["所选 LOOP 不可用于当前项目，没有执行"]
            assert calls == []

            text2 = await bd.confirm_bot_drafts(
                handler,
                {},
                bot,
                user,
                models.BotInteraction(id="turn-2", sender_id="new-wecom-user"),
                [_draft(body={"projectId": "p", "title": "坏仓库"})],
            )
            second = _draft_id(text2)
            foreign_repo = await client.post(
                f"/api/bot-drafts/{second}/confirm",
                headers=headers,
                json={"choices": [{"index": 0, "workflowId": "wf-alt", "repositoryId": "repo-other"}]},
            )
            assert foreign_repo.status_code == 200
            repo_body = foreign_repo.json()
            assert repo_body["status"] == "failed"
            assert repo_body["results"] == ["所选仓库不属于当前项目，没有执行"]
            assert calls == []
    finally:
        await store.close()


async def test_confirm_route_invalidated_by_revoked_permission() -> None:
    store, bot, handler, auth = await _fixture()
    try:
        server = new_server(
            store=store,
            auth_client=auth,
            docker_ready=False,
            env_public_url="http://platform.example",
        )
        bot_drafts.register_routes(server)
        _installed, calls = _install_dispatch(server)
        user = await store.users.user(43)
        text = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            models.BotInteraction(id="turn-1", sender_id="new-wecom-user"),
            [_draft(body={"projectId": "p", "title": "权限被撤"})],
        )
        draft_id = _draft_id(text)

        project = await store.projects.project("p")
        assert project is not None
        project.members = []
        await store.projects.put_project(project)

        async with _client(server) as client:
            response = await client.post(
                f"/api/bot-drafts/{draft_id}/confirm",
                headers={
                    "Cookie": "agentflow_user=member-token",
                    "Origin": "http://testserver",
                },
                json={},
            )
            assert response.status_code == 409
            body = response.json()
            assert body["code"] == "draft_invalidated"
            assert body["error"] == "操作已失效：你的平台账号没有该项目的执行权限"
            assert body["draft"]["status"] == "cancelled"
            assert body["draft"]["reason"] == "你的平台账号没有该项目的执行权限"
        assert calls == []

        # A disabled bot or leaving confirm mode cancels its pending drafts.
        project = await store.projects.project("p")
        assert project is not None
        project.members = [models.ProjectMember(user_id=43, role="member")]
        await store.projects.put_project(project)
        text2 = await bd.confirm_bot_drafts(
            handler,
            {},
            bot,
            user,
            models.BotInteraction(id="turn-2", sender_id="new-wecom-user"),
            [_draft(body={"projectId": "p", "title": "机器人停用"})],
        )
        second = _draft_id(text2)
        disabled = await store.notifications.notification_bot(bot.id)
        disabled.write_approval = "readonly"
        await store.notifications.save_notification_bot_checked(disabled, "", disabled.config_version)
        current = await store.assistant.bot_pending_draft(second, dt.datetime.now(dt.UTC))
        assert current.status == "cancelled"
        assert "网页确认" in current.reason
    finally:
        await store.close()


async def test_bot_draft_card_action_confirm_cancel_and_deferred() -> None:
    store, bot, handler, _auth = await _fixture()
    try:
        handler.server.store = store
        _installed, calls = _install_dispatch(handler)
        draft = _draft(body={"projectId": "p", "title": "卡片确认"})
        pending = await _create_pending(handler, bot, [draft])
        item = SimpleNamespace(
            id="turn-1",
            sender_id="new-wecom-user",
            delivery_id=f" {pending.id} ",
            action="draft_confirm",
        )
        reply = await bd.bot_draft_card_action(handler, {}, bot, item)
        assert reply.startswith("操作已执行：\n已完成：保存需求：卡片确认")
        assert len(calls) == 1

        again = await bd.bot_draft_card_action(handler, {}, bot, item)
        assert again.startswith("操作已执行：")
        assert len(calls) == 1

        # Cancel from the chat card.
        pending2 = await _create_pending(handler, bot, [draft])
        cancel_item = SimpleNamespace(
            id="turn-2",
            sender_id="new-wecom-user",
            delivery_id=pending2.id,
            action="draft_cancel",
        )
        assert await bd.bot_draft_card_action(handler, {}, bot, cancel_item) == "已取消，这些操作不会执行。"
        current = await store.assistant.bot_pending_draft(pending2.id, dt.datetime.now(dt.UTC))
        assert current.status == "cancelled"
        assert current.reason == "用户在聊天卡片中取消"

        # Unknown or foreign delivery returns the not-found reply.
        unknown = SimpleNamespace(
            id="turn-3",
            sender_id="new-wecom-user",
            delivery_id="nope",
            action="draft_confirm",
        )
        assert (
            await bd.bot_draft_card_action(handler, {}, bot, unknown)
            == "这份操作不存在、已过期，或不是你发起的，没有执行。"
        )
        owner_item = SimpleNamespace(
            id="turn-4",
            sender_id="unknown-sender",
            delivery_id=pending2.id,
            action="draft_confirm",
        )
        with pytest.raises(Exception) as excinfo:
            await bd.bot_draft_card_action(handler, {}, bot, owner_item)
        assert "请先绑定平台账号" in str(excinfo.value)
    finally:
        await store.close()


async def test_bot_draft_card_action_confirm_start_uses_sop_choices() -> None:
    store, bot, handler, _auth = await _fixture()
    try:
        handler.server.store = store
        _installed, calls = _install_dispatch(handler)
        draft = _draft(body={"projectId": "p", "title": "卡片启动"})
        sop = models.BotDraftSOP(
            index=0,
            workflow_id="",
            default_name="默认流程",
            repository_id="",
            default_repository_name="默认仓库",
            workflows=[
                models.BotDraftSOPOption(id="wf-default", name="默认流程"),
                models.BotDraftSOPOption(id="wf-alt", name="备用流程"),
            ],
            repositories=[
                models.BotDraftSOPOption(id="repo-default", name="默认仓库"),
                models.BotDraftSOPOption(id="repo-alt", name="备用仓库"),
            ],
        )
        pending = await _create_pending(handler, bot, [draft], sop=sop)
        now = dt.datetime.now(dt.UTC)
        await store.assistant.set_bot_pending_draft_choice(
            pending.id, bot.id, "new-wecom-user", "wf-alt", now
        )
        await store.assistant.set_bot_pending_draft_repository(
            pending.id, bot.id, "new-wecom-user", "repo-alt", now
        )
        item = SimpleNamespace(
            id="turn-1",
            sender_id="new-wecom-user",
            delivery_id=pending.id,
            action="draft_confirm_start",
        )
        reply = await bd.bot_draft_card_action(handler, {}, bot, item)
        assert reply == (
            "操作已执行：\n"
            "已完成：保存需求：卡片启动（仓库：备用仓库）（LOOP：备用流程）\n"
            "已启动：备用流程（运行 run-1）"
        )
        assert [tool for tool, _args in calls] == ["issues_save", "issues_dispatch"]
        saved_body = calls[0][1]["body"]
        assert saved_body["workflowId"] == "wf-alt"
        assert saved_body["repositoryId"] == "repo-alt"
        assert saved_body["repositoryIds"] == ["repo-alt"]
    finally:
        await store.close()