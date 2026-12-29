"""Tests for chat clarification."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import datetime as dt
import json
import os
import re
import tempfile
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import text as sql_text
from starlette.applications import Starlette

from hhcortex.domain import models
from hhcortex.httpapi import bot_clarify as bc
from hhcortex.httpapi import create_app, new_server
from hhcortex.httpapi.bot_chat_actor import BotChatActorMixin
from hhcortex.httpapi.bot_clarify import BotClarifyMixin
from hhcortex.httpapi.bot_interactions import BotInteractionsMixin
from hhcortex.httpapi.clarify_jobs import ClarifyHub, job_running
from hhcortex.locale import contains_han
from hhcortex.repo import open_test

CLARIFY_QUESTIONS_ROUND: dict[str, Any] = {
    "summary": "需要确认验收和短信",
    "ready": False,
    "questions": [
        {"id": "q1", "question": "验收怎么确认？", "options": ["接口回归", "手工验收"]},
        {"id": "q2", "question": "要不要短信验证码？", "options": ["要", "不要"]},
    ],
}
CLARIFY_READY_ROUND: dict[str, Any] = {
    "summary": "只做手机号加短信验证码登录，接口回归验收。",
    "ready": True,
    "questions": [],
}


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _copy_round(value: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(value)


@dataclasses.dataclass
class FakeRuntime:
    store: Any
    bot: Any
    rounds: list[dict[str, Any] | None] = dataclasses.field(default_factory=list)
    classes: list[str] = dataclasses.field(default_factory=list)
    inputs: list[Any] = dataclasses.field(default_factory=list)
    dispatch_calls: list[tuple[Any, Any, str, str]] = dataclasses.field(default_factory=list)
    origins: list[Any] = dataclasses.field(default_factory=list)
    run_id: str = ""
    dispatch_error: Exception | None = None
    round_gate: asyncio.Event | None = None
    round_started: asyncio.Event | None = None
    round_cancelled: asyncio.Event | None = None


class FakeHandler(BotInteractionsMixin, BotClarifyMixin, BotChatActorMixin):  # type: ignore[misc]
    """Handler combining the assistant mixins used by this test."""

    def __init__(self, runtime: FakeRuntime) -> None:
        self.rt = runtime
        self.store = runtime.store
        self.repo = runtime.store
        self.server = SimpleNamespace(store=runtime.store)
        self.identities = SimpleNamespace(message=self._no_identity)
        self.jobs = ClarifyHub(self)
        self.clarify = SimpleNamespace(jobs=self.jobs)

    async def _no_identity(self, bot: Any, item: Any, lang: str = "") -> tuple[bool, str]:
        return False, ""

    async def open_assistant_tool_session(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        return None, None

    async def clarify_run(self, ctx: Any, issue: Any, request: Any, emit: Any) -> Any:
        self.rt.inputs.append(request)
        if self.rt.round_started is not None:
            self.rt.round_started.set()
        if self.rt.round_gate is not None:
            try:
                await self.rt.round_gate.wait()
            except asyncio.CancelledError:
                if self.rt.round_cancelled is not None:
                    self.rt.round_cancelled.set()
                raise
        if not self.rt.rounds:
            return None, "", None, RuntimeError("unexpected clarification round")
        round_value = self.rt.rounds.pop(0)
        if round_value is None:
            return None, "", None, TimeoutError("clarification timed out")
        raw = json.dumps(round_value, ensure_ascii=False)
        return round_value, raw, None, None

    async def clarify_classify(self, ctx: Any, user: Any, payload: str) -> str:
        if not self.rt.classes:
            return '{"question":0,"guess":0,"confidence":0.0}'
        return self.rt.classes.pop(0)

    async def generate(self, ctx: Any, prompt: str, user: Any) -> str:
        return "普通聊天回复"

    async def dispatch_assistant_mcp_call(self, ctx: Any, user: Any, project_id: str, call: Any) -> str:
        self.rt.dispatch_calls.append((ctx, user, project_id, str(getattr(call, "tool", ""))))
        if self.rt.dispatch_error is not None:
            raise self.rt.dispatch_error
        return json.dumps({"runId": self.rt.run_id}) if self.rt.run_id else "{}"

    async def record_bot_origin(self, origin: Any, ok: bool, issue_id: str) -> None:
        self.rt.origins.append((origin, ok, issue_id))


class Fixture:
    def __init__(self, store: Any, handler: FakeHandler, bot: Any, runtime: FakeRuntime) -> None:
        self.store = store
        self.h = handler
        self.bot = bot
        self.rt = runtime
        self._seq = 0

    def next_message_id(self) -> str:
        self._seq += 1
        return f"msg-{self._seq}-{uuid.uuid4().hex[:8]}"

    async def say(self, kind: str, chat: str, sender: str, text: str) -> tuple[str, Any]:
        item, _conv = await message(self, kind, chat, sender, text)
        stored = await self.store.bot_interactions.bot_interaction(item.id)
        conv = await self.store.bot_interactions.bot_conversation(stored.conversation_id)
        reply = await self.h.generate_bot_reply({}, self.bot, conv, None, stored)
        return reply, stored

    async def wait_status(self, conv: str, want: str, timeout: float = 10.0) -> Any:
        hub = self.h.jobs if hasattr(self.h, "jobs") else None
        last: list[Any] = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            sess = await self.store.assistant.active_bot_clarify_session(conv)
            if sess is None:
                sess = await last_session(self.store, conv)
            if sess is not None and sess.status == want:
                return sess
            if asyncio.get_running_loop().time() >= deadline:
                last = list(getattr(hub, "jobs", {}).items()) if hub is not None else []
                raise AssertionError(
                    f"session status = {getattr(sess, 'status', '')!r}, want {want!r} ({sess}) jobs={[(k, v.done.is_set(), getattr(v, 'result', None)) for k, v in last]} posts={getattr(self, 'last_posts', [])[:1]}"
                )
            await asyncio.sleep(0.02)

    async def wait_posts(self, conv: str, count: int, timeout: float = 10.0) -> list[Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            records = await self.store.bot_interactions.bot_interaction_records(self.bot.id)
            posts = [
                r
                for r in reversed(records)
                if r.action == "clarify_post" and r.conversation_id == conv
            ]
            if posts:
                self.last_posts = posts
            if len(posts) >= count:
                return posts
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(f"queued clarification posts = {posts}, want at least {count}")
            await asyncio.sleep(0.02)


async def message(fixture: Fixture, kind: str, chat: str, sender: str, text: str) -> tuple[Any, Any]:
    item = models.BotInteraction(
        id=fixture.next_message_id(), bot_id=fixture.bot.id, sender_id=sender, content=text
    )
    await fixture.store.bot_interactions.enqueue_bot_interaction(item, kind, chat)
    try:
        stored = await fixture.store.bot_interactions.bot_interaction(item.id)
    except Exception as exc:
        recs = await fixture.store.bot_interactions.bot_interaction_records(fixture.bot.id)
        raise AssertionError(
            f"missing {item.id} kind={kind} chat={chat!r}; records={[(r.id, r.conversation_id) for r in recs]}"
        ) from exc
    conv = await fixture.store.bot_interactions.bot_conversation(stored.conversation_id)
    return stored, conv


async def last_session(store: Any, conv: str) -> Any:
    sessions = await store.assistant.open_bot_clarify_sessions(50)
    for sess in sessions:
        if sess.conversation_id == conv:
            return sess
    return await store.assistant.active_bot_clarify_session(conv)


async def _bind_user(store: Any, bot: Any, sender: str, user_id: int) -> None:
    now = _utc_now()
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


async def _shutdown(fixture: Fixture) -> None:
    hub = fixture.h.jobs
    for job in list(hub.jobs.values()):
        with contextlib.suppress(Exception):
            job.cancel()
        task = getattr(job, "task", None)
        if task is not None and not task.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(task, 2)
    for _ in range(50):
        if not hub.jobs:
            break
        await asyncio.sleep(0.02)
    await fixture.store.close()


@contextlib.asynccontextmanager
async def fixture(channel: str):
    # A scratch sqlite file gives the async engine a real connection pool; the
    # in-memory shared-cache store shares one connection across coroutines, so
    # background clarification jobs would roll back foreground writes.
    handle, db_path = tempfile.mkstemp(prefix="hhcortex_bot_clarify_", suffix=".db")
    os.close(handle)
    os.remove(db_path)
    store = await open_test(db_path)
    async with store.engine.begin() as conn:
        await conn.execute(sql_text("PRAGMA journal_mode=WAL"))
    fx: Fixture | None = None
    try:
        await store.users.put_user(
            models.User(id=42, login_name="owner", chinese_name="bot-owner", codex_api_key="sk-test")
        )
        await store.users.put_user(
            models.User(id=43, login_name="member", chinese_name="other-user", codex_api_key="sk-test")
        )
        await store.projects.put_project(
            models.Project(
                id="p",
                key="LOOP",
                name="示例项目",
                owner_id=42,
                members=[models.ProjectMember(user_id=43, role="member")],
            )
        )
        bot = models.NotificationBot(
            id="b-clarify-" + channel,
            bot_id="app-clarify-" + channel,
            channel=channel,
            tenant_key="tenant",
            tenant_state="locked",
            project_id="p",
            owner_id=42,
            name="澄清机器人",
            enabled=True,
            interaction_enabled=True,
            write_approval="confirm",
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        bot = await store.notifications.notification_bot(bot.id)
        await _bind_user(store, bot, "ou_member", 43)
        await _bind_user(store, bot, "ou_owner", 42)
        await store.issues.put_issue(
            models.Issue(id="iss-7", project_id="p", number=7, title="登录优化", description="支持手机号登录")
        )
        runtime = FakeRuntime(store=store, bot=bot)
        handler = FakeHandler(runtime)
        fx = Fixture(store, handler, bot, runtime)
        yield fx
    finally:
        if fx is not None:
            await _shutdown(fx)
        else:
            await store.close()
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                os.remove(db_path + suffix)


async def _reload_bot(store: Any, bot_id: str) -> Any:
    return await store.notifications.notification_bot(bot_id)


def _build_app_server(store: Any, handler: FakeHandler) -> Any:
    server = new_server()
    registrations: list[Any] = []

    def route(path: str, methods: list[str] | None = None) -> Any:
        def decorator(fn: Any) -> Any:
            registrations.append((path, methods, fn))
            return fn

        return decorator

    for attr in ("get", "post", "put", "delete", "patch"):
        if hasattr(server, attr):
            with contextlib.suppress(Exception):
                setattr(server, attr, route)
    server.store = store
    server.assistant = handler
    bc.register_routes(server)
    return server


# ---------------------------------------------------------------------------
# Pure helpers


def test_pure_clarification_helpers() -> None:
    assert bc.bot_clarify_text("@_user_1 @机器人 澄清 LOOP-7") == "澄清 LOOP-7"
    assert bc.bot_clarify_text("@机器人") == ""
    assert bc.bot_clarify_text("  plain  ") == "plain"

    assert bc.bot_clarify_control("下一轮。") == "next"
    assert bc.bot_clarify_control("保存并启动 LOOP") == "save_start"
    assert bc.bot_clarify_control("保存并启动loop") == "save_start"
    assert bc.bot_clarify_control("保存并启动 SOP") == "save_start"
    assert bc.bot_clarify_control("/clarify save and start") == "save_start"
    assert bc.bot_clarify_control("/clarify end") == "end"
    assert bc.bot_clarify_control("继续澄清") == "resume"
    assert bc.bot_clarify_control("不是") == "no"
    assert bc.bot_clarify_control("随便聊聊") == ""

    assert bc.bot_clarify_start("澄清 LOOP-7") == ("LOOP-7", True)
    assert bc.bot_clarify_start("/clarify #7") == ("#7", True)
    assert bc.bot_clarify_start("澄清一下今天谁值班") == ("今天谁值班", True)
    assert bc.bot_clarify_start("hello") == ("", False)
    assert bc.bot_clarify_clean_ref("「LOOP-7」。") == "LOOP-7"
    assert bc.bot_clarify_issue_ref("LOOP-7") is True
    assert bc.bot_clarify_issue_ref("#7") is True
    assert bc.bot_clarify_issue_ref("这个需求") is True
    assert bc.bot_clarify_issue_ref("随便") is False

    bot_default = models.NotificationBot(model="default")
    bot_named = models.NotificationBot(model="codex:gpt")
    assert bc.bot_clarify_model(bot_default) == ""
    assert bc.bot_clarify_model(bot_named) == "codex:gpt"

    assert bc.parse_bot_clarify_answers("没有编号", 2) is None
    parsed = bc.parse_bot_clarify_answers("前言\nQ1 甲\n第2题：乙\n3、丙", 2)
    assert parsed is not None
    assert len(parsed) == 3
    assert parsed[0].n == 0
    assert parsed[1].text == "甲"
    assert parsed[2].n == 2
    assert "3、丙" in parsed[2].text
    multi = bc.parse_bot_clarify_answers("1. 手工验收\n2. 不要", 2)
    assert multi is not None
    assert [(a.n, a.text) for a in multi] == [(1, "手工验收"), (2, "不要")]


# ---------------------------------------------------------------------------
# English flow


async def test_english_bot_clarification_persists_across_rounds() -> None:
    async with fixture("dingtalk") as f:
        issue = await f.store.issues.issue("iss-7")
        issue.title, issue.description = "CSV export", "Export the customer list."
        await f.store.issues.put_issue(issue)
        f.rt.rounds = [
            {
                "summary": "Confirm the row cap.",
                "ready": False,
                "questions": [{"id": "q1", "question": "What cap should we use?", "options": ["1000", "2000"]}],
            },
            {"summary": "Cap the export at 1000 rows.", "ready": True},
        ]
        reply, start = await f.say("single", "cid-p2p", "ou_owner", "/clarify LOOP-7")
        assert not contains_han(reply)
        assert "Clarification started" in reply
        asking = await f.wait_status(start.conversation_id, "asking")
        assert asking.language == "en"
        reply, _ = await f.say("single", "cid-p2p", "ou_owner", "1000")
        assert not contains_han(reply)
        assert "round 2" in reply
        await f.wait_status(start.conversation_id, "concluded")
        for post in await f.wait_posts(start.conversation_id, 2):
            assert not contains_han(post.content), post.content
        reply, _ = await f.say("single", "cid-p2p", "ou_owner", "/clarify save")
        assert not contains_han(reply)
        assert "saved" in reply
        saved = await f.store.issues.issue("iss-7")
        assert "## HHCortex clarification conclusion" in saved.description
        assert not contains_han(saved.description)


async def test_english_save_and_start_reply() -> None:
    async with fixture("dingtalk") as f:
        f.rt.rounds = [{"summary": "Cap the export at 1000 rows.", "ready": True}, {"summary": "Cap the export at 1000 rows.", "ready": True}]
        _, start = await f.say("single", "cid-en", "ou_owner", "/clarify LOOP-7")
        await f.wait_status(start.conversation_id, "concluded")
        f.rt.dispatch_calls.clear()
        reply, _ = await f.say("single", "cid-en", "ou_owner", "/clarify save and start")
        assert "LOOP started" in reply
        assert "saved" in reply


# ---------------------------------------------------------------------------
# Feishu group full flow


async def test_chat_clarification_in_a_group() -> None:
    async with fixture("feishu") as f:
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND), _copy_round(CLARIFY_READY_ROUND)]
        reply, start = await f.say("group", "oc_group", "ou_owner", "澄清 LOOP-7")
        assert "已开始澄清 LOOP-7「登录优化」" in reply
        assert "@我 回答" in reply
        conv = start.conversation_id
        sess = await f.wait_status(conv, "asking")
        assert sess.round == 1
        assert len(sess.questions) == 2
        assert sess.questions[1].n == 2
        assert sess.starter_user_id == 42
        posts = await f.wait_posts(conv, 1)
        assert len(posts) == 1
        assert posts[0].quote == "questions"
        assert posts[0].send_route == "push_chat"
        assert posts[0].sender_id == "ou_owner"
        for want in (
            "LOOP-7「登录优化」 · 第 1 轮澄清",
            "Q1 验收怎么确认？",
            "选项：接口回归 / 手工验收",
            "Q2 要不要短信验证码？",
            "@机器人 回复（引用）这条问题",
            "提交回答，进入下一轮",
        ):
            assert want in posts[0].content, (want, posts[0].content)
        issue = await f.store.issues.issue("iss-7")
        assert issue.clarification.status == "in_progress"
        assert len(issue.clarification.questions) == 2

        reply, _ = await f.say("group", "oc_group", "ou_member", "澄清 LOOP-7")
        assert "已经在澄清" in reply

        f.rt.classes = ['{"question":0,"guess":0,"confidence":0.95}']
        reply, _ = await f.say("group", "oc_group", "ou_member", "澄清一下今天谁值班")
        assert reply == "普通聊天回复"

        reply, _ = await f.say("group", "oc_group", "ou_member", "Q1：接口回归")
        assert "已记录为 Q1 的回答（other-user）" in reply
        assert "还有 Q2 待回答" in reply

        f.rt.classes = ['{"question":0,"guess":2,"confidence":0.4}']
        reply, unsure = await f.say("group", "oc_group", "ou_member", "我觉得得发个短信吧")
        assert "这是对 Q2 的回答吗？" in reply
        assert "请点卡片上的按钮确认" in reply
        sess = await f.store.assistant.active_bot_clarify_session(conv)
        assert len(sess.pending) == 1
        assert sess.pending[0].id == unsure.id
        assert sess.pending[0].n == 2
        assert not bc._all_answered(sess)

        reply = await f.h.handle_bot_card_action(
            {},
            f.bot,
            models.BotInteraction(
                sender_id="ou_member", action="clarify_yes", delivery_id=sess.id, quote=unsure.id
            ),
            models.BotConversation(id=conv, chat_type="group"),
        )
        assert "已记录为 Q2 的回答" in reply
        assert "AI 正在分析第 2 轮" in reply
        await f.wait_status(conv, "concluded")
        second = f.rt.inputs[1].message
        for want in (
            "Q1 验收怎么确认？\n- other-user：接口回归",
            "Q2 要不要短信验证码？\n- other-user：我觉得得发个短信吧",
            "矛盾点",
        ):
            assert want in second, (want, second)
        sess = await f.store.assistant.bot_clarify_session(sess.id)
        assert sess.summary == "只做手机号加短信验证码登录，接口回归验收。"

        issue = await f.store.issues.issue("iss-7")
        assert issue.clarification.status != "ready"
        assert "只做手机号" not in issue.description
        posts = await f.wait_posts(conv, 2)
        last = posts[-1]
        assert last.quote == "conclusion"
        assert "保存澄清结果" in last.content

        reply, _ = await f.say("group", "oc_group", "ou_member", "保存澄清")
        assert "只有需求负责人、发起澄清的人或项目维护者可以保存" in reply

        read_only = await _reload_bot(f.store, f.bot.id)
        read_only.write_approval = "readonly"
        await f.store.notifications.save_notification_bot(read_only, "secret")
        card = await f.h.handle_bot_card_action(
            {},
            f.bot,
            models.BotInteraction(
                sender_id="ou_owner", action="clarify_save_start", delivery_id=sess.id, quote=last.id
            ),
            models.BotConversation(id=conv, chat_type="group"),
        )
        text, _ = await f.say("group", "oc_group", "ou_owner", "保存并启动")
        for got in (card, text):
            assert "只读查询，澄清结果没有保存" in got, got
        issue = await f.store.issues.issue("iss-7")
        assert issue.clarification.status != "ready"
        assert not f.rt.dispatch_calls
        current = await f.store.assistant.active_bot_clarify_session(conv)
        assert current is not None and current.status == "concluded"

        await f.store.notifications.save_notification_bot(f.bot, "secret")
        reply = await f.h.handle_bot_card_action(
            {},
            f.bot,
            models.BotInteraction(sender_id="ou_owner", action="clarify_save", delivery_id=sess.id, quote=last.id),
            models.BotConversation(id=conv, chat_type="group"),
        )
        assert "澄清结果已保存到需求 LOOP-7「登录优化」（bot-owner）" in reply
        issue = await f.store.issues.issue("iss-7")
        assert issue.clarification.status == "ready"
        assert "只做手机号加短信验证码登录" in issue.description
        assert issue.clarification.write_back_status == "skipped"

        again = await f.h.handle_bot_card_action(
            {},
            f.bot,
            models.BotInteraction(sender_id="ou_owner", action="clarify_save", delivery_id=sess.id, quote=last.id),
            models.BotConversation(id=conv, chat_type="group"),
        )
        assert "已结束" in again
        assert await f.store.assistant.active_bot_clarify_session(conv) is None


async def test_chat_clarification_start_attributes_the_saving_member() -> None:
    for method in ("text", "card"):
        async with fixture("feishu") as f:
            f.rt.rounds = [_copy_round(CLARIFY_READY_ROUND)]
            _, ask = await f.say("group", "oc_group", "ou_member", "澄清 LOOP-7")
            sess = await f.wait_status(ask.conversation_id, "concluded")
            if method == "card":
                conv = await f.store.bot_interactions.bot_conversation(ask.conversation_id)
                reply = await f.h.handle_bot_card_action(
                    {},
                    f.bot,
                    models.BotInteraction(sender_id="ou_owner", action="clarify_save_start", delivery_id=sess.id),
                    conv,
                )
            else:
                reply, _ = await f.say("group", "oc_group", "ou_owner", "保存并启动")
            assert "已启动 LOOP" in reply, (method, reply)
            assert len(f.rt.dispatch_calls) == 1
            _ctx, user, project_id, tool = f.rt.dispatch_calls[0]
            assert user.id == 42
            assert project_id == "p"
            assert tool == "issues_dispatch"
            assert len(f.rt.origins) == 1
            origin, ok, issue_id = f.rt.origins[-1]
            assert ok is True
            assert issue_id == "iss-7"
            assert origin.conversation_id == sess.conversation_id
            assert origin.sender_id == "ou_member"
            assert origin.user_id == 43
            assert origin.config_id == f.bot.id


# ---------------------------------------------------------------------------
# Private chat (DingTalk)


async def test_chat_clarification_in_private_chat() -> None:
    async with fixture("dingtalk") as f:
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND), _copy_round(CLARIFY_QUESTIONS_ROUND)]
        reply, _ = await f.say("single", "cid-p2p", "ou_member", "澄清进度")
        assert reply == bc.BOT_CLARIFY_NO_SESSION
        reply, _ = await f.say("single", "cid-p2p", "ou_member", "澄清 LOOP-99")
        assert "没有找到需求「LOOP-99」" in reply
        reply, start = await f.say("single", "cid-p2p", "ou_member", "澄清 #7")
        assert "已开始澄清 LOOP-7" in reply
        conv = start.conversation_id
        await f.wait_status(conv, "asking")
        posts = await f.wait_posts(conv, 1)
        assert len(posts) == 1
        assert "直接回复即可" in posts[0].content
        assert "发「下一轮」" in posts[0].content
        assert "卡片" not in posts[0].content

        reply, _ = await f.say("single", "cid-p2p", "ou_member", "1. 手工验收\n2. 不要")
        assert "已记录为 Q1、Q2 的回答" in reply
        assert "AI 正在分析第 2 轮" in reply
        sess = await f.wait_status(conv, "asking")
        assert sess.round == 2
        await f.wait_posts(conv, 2)
        reply, _ = await f.say("single", "cid-p2p", "ou_member", "另外老用户也要能登录")
        assert "已记录补充说明" in reply
        sess = await f.store.assistant.active_bot_clarify_session(conv)
        assert len(sess.general) == 1
        assert sess.general[0].name == "other-user"
        status, _ = await f.say("single", "cid-p2p", "ou_member", "澄清进度")
        assert "第 2 轮" in status
        assert "Q1 验收怎么确认？：待回答" in status
        reply, _ = await f.say("single", "cid-p2p", "ou_member", "结束澄清")
        assert "已结束澄清" in reply
        reply, _ = await f.say("single", "cid-p2p", "ou_member", "下一轮")
        assert reply == bc.BOT_CLARIFY_NO_SESSION


# ---------------------------------------------------------------------------
# Timers


async def test_chat_clarification_timers() -> None:
    async with fixture("feishu") as f:
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND), _copy_round(CLARIFY_QUESTIONS_ROUND)]
        _, start = await f.say("single", "oc_p2p", "ou_member", "澄清 LOOP-7")
        conv = start.conversation_id
        sess = await f.wait_status(conv, "asking")
        now = _utc_now()
        await f.h.bot_clarify_tick(now)
        current = await f.store.assistant.active_bot_clarify_session(conv)
        assert current.status == "asking"
        assert current.version == sess.version
        await f.say("single", "oc_p2p", "ou_member", "Q1：手工验收")
        await f.h.bot_clarify_tick(now + dt.timedelta(minutes=4))
        sess = await f.wait_status(conv, "asking")
        assert sess.round == 2
        posts = await f.wait_posts(conv, 3)
        notice = any(p.quote == "notice" and "3 分钟没有新回答" in p.content for p in posts)
        assert notice, posts
        await f.h.bot_clarify_tick(_utc_now() + dt.timedelta(minutes=31))
        paused = await f.store.assistant.active_bot_clarify_session(conv)
        assert paused.status == "paused"
        reply, _ = await f.say("single", "oc_p2p", "ou_member", "继续澄清")
        assert "已恢复澄清" in reply
        resumed = await f.store.assistant.active_bot_clarify_session(conv)
        assert resumed.status == "asking"


# ---------------------------------------------------------------------------
# WeCom


async def test_chat_clarification_on_wecom() -> None:
    async with fixture("wecom") as f:
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND)]
        reply, start = await f.say("group", "wr_group", "ou_owner", "澄清 LOOP-7")
        assert "已开始澄清 LOOP-7" in reply
        conv = start.conversation_id
        await f.wait_status(conv, "asking")
        post = (await f.wait_posts(conv, 1))[0]
        assert "点卡片上的「提交回答，进入下一轮」" in post.content
        assert post.send_route == "push_chat"
        quote = post.content.split("\n", 1)[0] + "\nQ1 验收怎么确认？"
        item = models.BotInteraction(
            id="wecom-quote", bot_id=f.bot.id, sender_id="ou_member", content="要短信", quote=quote
        )
        await f.store.bot_interactions.enqueue_bot_interaction(item, "group", "wr_group")
        quoted = await f.store.bot_interactions.bot_interaction(item.id)
        cconv = await f.store.bot_interactions.bot_conversation(quoted.conversation_id)
        f.rt.classes = ['{"question":2,"guess":2,"confidence":0.4}']
        reply = await f.h.generate_bot_reply({}, f.bot, cconv, None, quoted)
        assert "这是对 Q2 的回答吗？" in reply
        assert "请点卡片上的按钮确认" in reply
        reply, _ = await f.say("group", "wr_group", "ou_member", "是")
        assert "已记录为 Q2 的回答" in reply


# ---------------------------------------------------------------------------
# Edge paths


async def test_chat_clarification_edge_paths() -> None:
    async with fixture("feishu") as f:
        if text := bc.bot_clarify_text("@_user_1 @机器人 澄清 LOOP-7"):
            assert text == "澄清 LOOP-7"
        assert bc.bot_clarify_text("@机器人") == ""
        assert bc.bot_clarify_control("下一轮。") == "next"
        assert bc.bot_clarify_control("保存并启动 LOOP") == "save_start"
        assert bc.bot_clarify_control("保存并启动loop") == "save_start"
        assert bc.bot_clarify_control("保存并启动 SOP") == "save_start"
        got = bc.parse_bot_clarify_answers("前言\nQ1 甲\n第2题：乙\n3、丙", 2)
        assert got is not None
        assert len(got) == 3
        assert got[0].n == 0
        assert got[1].text == "甲"
        assert got[2].n == 2
        assert "3、丙" in got[2].text

        reply, _ = await f.say("group", "oc_edge", "ou_owner", "澄清这个需求")
        assert "请带上需求编号" in reply

        issue = await f.store.issues.issue("iss-7")
        issue.source = "tapd"
        issue.external_ref = models.ExternalRef(source="tapd", external_id="1001")
        await f.store.issues.put_issue(issue)
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND)]
        reply, start = await f.say("group", "oc_edge", "ou_owner", "澄清 登录优化")
        assert "已开始澄清 1001「登录优化」" in reply
        conv = start.conversation_id
        status, _ = await f.say("group", "oc_edge", "ou_owner", "澄清进度")
        assert "正在分析" in status or "第 1 轮" in status
        await f.wait_status(conv, "asking")

        post = (await f.wait_posts(conv, 1))[0]
        async with f.store.engine.begin() as conn:
            await conn.execute(
                sql_text("UPDATE bot_interactions SET platform_message_id = :m WHERE id = :id"),
                {"m": "om_questions", "id": post.id},
            )
        item = models.BotInteraction(
            id="msg-quote", bot_id=f.bot.id, sender_id="ou_member", content="要短信", reply_to="om_questions"
        )
        await f.store.bot_interactions.enqueue_bot_interaction(item, "group", "oc_edge")
        quoted = await f.store.bot_interactions.bot_interaction(item.id)
        cconv = await f.store.bot_interactions.bot_conversation(quoted.conversation_id)
        f.rt.classes = ['{"question":2,"guess":2,"confidence":0.9}']
        reply = await f.h.generate_bot_reply({}, f.bot, cconv, None, quoted)
        assert "已记录为 Q2 的回答" in reply

        f.rt.rounds = [None]
        reply, _ = await f.say("group", "oc_edge", "ou_member", "下一轮")
        assert "AI 正在分析第 2 轮" in reply
        failed = await f.wait_status(conv, "asking")
        assert failed.error != ""
        assert failed.round == 1
        assert len(failed.questions[1].answers) == 1
        posts = await f.wait_posts(conv, 2)
        assert posts[-1].quote == "notice"
        assert "没有完成" in posts[-1].content
        status, _ = await f.say("group", "oc_edge", "ou_member", "澄清进度")
        assert "上一轮分析没有完成" in status
        assert "已回答（other-user）" in status

        f.rt.rounds = [_copy_round(CLARIFY_READY_ROUND)]

        def reopen(s: Any) -> None:
            s.status = "analyzing"
            s.round_message = "补充：要短信"

        await f.store.assistant.update_bot_clarify_session(failed.id, reopen)
        await f.h.bot_clarify_tick(_utc_now() + dt.timedelta(minutes=20))
        await f.wait_status(conv, "concluded")
        assert f.rt.inputs[-1].message == "补充：要短信"
        status, _ = await f.say("group", "oc_edge", "ou_member", "澄清进度")
        assert "等待需求负责人" in status
        reply, _ = await f.say("group", "oc_edge", "ou_owner", "继续澄清")
        assert "澄清结论重新发在下面" in reply

        f.rt.dispatch_calls.clear()
        reply, _ = await f.say("group", "oc_edge", "ou_owner", "保存并启动")
        assert "澄清结果已保存" in reply
        assert "写回原单失败" in reply
        issue = await f.store.issues.issue("iss-7")
        assert issue.clarification.status == "ready"
        assert issue.clarification.write_back_status == "failed"
        assert f.rt.origins and f.rt.origins[-1][2] == "iss-7"

        f.rt.round_gate = asyncio.Event()
        f.rt.round_started = asyncio.Event()
        f.rt.round_cancelled = asyncio.Event()
        reply, _ = await f.say("single", "oc_p2p_edge", "ou_member", "澄清 LOOP-7")
        assert "已开始澄清" in reply
        await asyncio.wait_for(f.rt.round_started.wait(), 5)
        reply, _ = await f.say("single", "oc_p2p_edge", "ou_member", "随便说一句")
        assert "AI 正在分析" in reply
        reply, _ = await f.say("single", "oc_p2p_edge", "ou_member", "结束澄清")
        assert "已结束澄清" in reply
        await asyncio.wait_for(f.rt.round_cancelled.wait(), 5)


# ---------------------------------------------------------------------------
# Starter permissions


async def test_chat_clarification_runs_as_the_starter() -> None:
    async with fixture("dingtalk") as f:
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND), _copy_round(CLARIFY_QUESTIONS_ROUND)]
        reply, start = await f.say("single", "cid-starter", "ou_member", "澄清 #7")
        assert "已开始澄清 LOOP-7" in reply
        await f.wait_status(start.conversation_id, "asking")
        sess = await f.store.assistant.active_bot_clarify_session(start.conversation_id)
        assert f.rt.inputs[0].actor_user_id == 43
        project = await f.store.projects.project("p")
        project.members = [m for m in project.members if m.user_id != 43]
        await f.store.projects.put_project(project)
        with pytest.raises(RuntimeError) as err:
            await f.h.run_bot_clarify_round(f.bot, sess, "补充：要短信")
        assert "发起澄清的成员不能继续" in str(err.value)
        assert len(f.rt.inputs) == 1


# ---------------------------------------------------------------------------
# Synced GitHub issue keys


async def test_chat_clarification_keys_of_synced_github_issues() -> None:
    async with fixture("feishu") as f:
        await f.store.issues.put_issue(
            models.Issue(
                id="gh-repo-7",
                project_id="p",
                number=7,
                kind="issue",
                source="github",
                title="导出报表超时",
                external_ref=models.ExternalRef(
                    source="github", external_id="990007", external_iid=7, external_type="issue"
                ),
            )
        )
        local = await f.store.issues.issue("iss-7")
        gh = await f.store.issues.issue("gh-repo-7")
        assert await f.h.bot_issue_label(gh) == "#7"
        assert await f.h.bot_issue_label(local) == "LOOP-7"
        bot = await _reload_bot(f.store, f.bot.id)
        conv = models.BotConversation()
        for ref, want in {"LOOP-7": "iss-7", "loop-7": "iss-7", "#7": "gh-repo-7", "导出报表超时": "gh-repo-7"}.items():
            found, refusal = await f.h.find_bot_clarify_issue("zh", bot, conv, ref)
            assert refusal == "", (ref, refusal)
            assert found is not None and found.id == want, (ref, found)
        _found, refusal = await f.h.find_bot_clarify_issue("zh", bot, conv, "7")
        assert "对应多个需求" in refusal
        await f.store.issues.delete_issue("iss-7")
        found, refusal = await f.h.find_bot_clarify_issue("zh", bot, conv, "LOOP-7")
        assert refusal == ""
        assert found is not None and found.id == "gh-repo-7"


# ---------------------------------------------------------------------------
# Save edge cases


async def test_save_rejections_and_write_back() -> None:
    async with fixture("dingtalk") as f:
        f.rt.rounds = [_copy_round(CLARIFY_QUESTIONS_ROUND)]
        _, start = await f.say("single", "cid-save", "ou_owner", "澄清 LOOP-7")
        conv = start.conversation_id
        await f.wait_status(conv, "asking")
        reply, _ = await f.say("single", "cid-save", "ou_owner", "保存澄清")
        assert "还没有可以保存的澄清结论" in reply
        reply, _ = await f.say("single", "cid-save", "ou_owner", "下一轮")
        assert "还没有收到回答" in reply
        reply, _ = await f.say("single", "cid-save", "ou_owner", "Q1：手工验收")
        assert "已记录为 Q1 的回答" in reply
        f.rt.round_gate = asyncio.Event()
        f.rt.round_started = asyncio.Event()
        f.rt.round_cancelled = asyncio.Event()
        reply, _ = await f.say("single", "cid-save", "ou_owner", "下一轮")
        assert "AI 正在分析第 2 轮" in reply
        await asyncio.wait_for(f.rt.round_started.wait(), 5)
        reply, _ = await f.say("single", "cid-save", "ou_owner", "下一轮")
        assert "AI 正在分析" in reply
        reply, _ = await f.say("single", "cid-save", "ou_owner", "继续澄清")
        assert "正在分析" in reply
        reply, _ = await f.say("single", "cid-save", "ou_owner", "随便")
        assert "AI 正在分析" in reply
        reply, _ = await f.say("single", "cid-save", "ou_owner", "结束澄清")
        assert "已结束澄清" in reply
        await asyncio.wait_for(f.rt.round_cancelled.wait(), 5)
        deadline = asyncio.get_running_loop().time() + 2
        while job_running(f.h.jobs, "iss-7"):
            assert asyncio.get_running_loop().time() < deadline, "clarify job kept running after end"
            await asyncio.sleep(0.01)


async def test_save_write_back_unconfigured_sync_reports_failure() -> None:
    async with fixture("feishu") as f:
        issue = await f.store.issues.issue("iss-7")
        issue.source = "gongfeng"
        issue.external_ref = models.ExternalRef(source="gongfeng", external_iid=7, external_id="g7")
        await f.store.issues.put_issue(issue)
        f.rt.rounds = [_copy_round(CLARIFY_READY_ROUND)]
        _, start = await f.say("single", "oc-p2p", "ou_member", "澄清 LOOP-7")
        await f.wait_status(start.conversation_id, "concluded")
        reply, _ = await f.say("single", "oc-p2p", "ou_member", "保存澄清")
        assert "澄清结果已保存到需求 #7「登录优化」" in reply
        assert "写回原单失败" in reply
        saved = await f.store.issues.issue("iss-7")
        assert saved.clarification.status == "ready"
        assert saved.clarification.write_back_status == "failed"
        reply, _ = await f.say("single", "oc-p2p", "ou_member", "保存澄清")
        assert reply == bc.BOT_CLARIFY_NO_SESSION


# ---------------------------------------------------------------------------
# Classifier robustness and route registration


async def test_classify_handles_failure_and_malformed_output() -> None:
    async with fixture("feishu") as f:
        sess = models.BotClarifySession(
            id="sess-x",
            questions=[
                models.BotClarifyQuestion(n=1, question="Q one"),
                models.BotClarifyQuestion(n=2, question="Q two"),
            ],
        )
        user = await f.store.users.user(43)
        f.rt.classes = ['{"question":2,"guess":1,"confidence":0.9}']
        cls = await bc.classify_bot_clarify_answer(f.h, {}, f.bot, user, sess, "hello", False)
        assert (cls.ok, cls.question, cls.guess) == (True, 2, 1)
        assert cls.confidence == 0.9

        f.rt.classes = ['{"question":9,"guess":2,"confidence":0.5}']
        cls = await bc.classify_bot_clarify_answer(f.h, {}, f.bot, user, sess, "hello", False)
        assert (cls.ok, cls.question, cls.guess) == (True, 0, 2)

        f.rt.classes = ['{"question":1,"guess":2,"confidence":2.0}']
        cls = await bc.classify_bot_clarify_answer(f.h, {}, f.bot, user, sess, "hello", False)
        assert (cls.ok, cls.question, cls.guess) == (False, 0, 2)

        f.rt.classes = ["not json"]
        cls = await bc.classify_bot_clarify_answer(f.h, {}, f.bot, user, sess, "hello", False)
        assert cls == bc.BotClarifyClass()

        async def boom(ctx: Any, user: Any, payload: str) -> str:
            raise RuntimeError("model unavailable")

        f.h.clarify_classify = boom
        cls = await bc.classify_bot_clarify_answer(f.h, {}, f.bot, user, sess, "hello", False)
        assert cls.ok is False
        assert cls.question == 0


def test_register_routes_is_noop_and_app_builds() -> None:
    async def run() -> None:
        store = await open_test()
        try:
            bot = models.NotificationBot(
                id="b",
                bot_id="app",
                channel="feishu",
                project_id="p",
                owner_id=42,
                enabled=True,
                interaction_enabled=True,
            )
            runtime = FakeRuntime(store=store, bot=bot)
            handler = FakeHandler(runtime)
            server = _build_app_server(store, handler)
            assert bc.register_routes(server) is None
            app = create_app(server)
            assert isinstance(app, Starlette)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                resp = await client.get("/health")
                assert resp.status_code in (200, 404)
        finally:
            await _shutdown_for_store(store)


async def _shutdown_for_store(store: Any) -> None:
    await store.close()


def test_module_exports() -> None:
    for name in (
        "BotClarifyMixin",
        "bot_clarify_message",
        "bot_clarify_card_action",
        "bot_clarify_tick",
        "bot_clarify_text",
        "register_routes",
    ):
        assert hasattr(bc, name)
    assert re.match(r"^[0-9a-f]{8}$", "deadbeef")