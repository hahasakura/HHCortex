"""Chat answers to node approval questions."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text as sql_text

from hhcortex.botinteraction import with_node_question
from hhcortex.domain import constants, models
from hhcortex.engine import Engine
from hhcortex.engine.bot_control import NodeExpectation
from hhcortex.httpapi import new_server
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.bot_identities import BotIdentityHandlers
from hhcortex.notification.service import Service as NotificationService
from hhcortex.repo import open_test
from hhcortex.repo._db import time_ptr
from hhcortex.repo.notifications import NotificationPushResult

NODE_QUESTION_TEXT = "登录方式只支持手机号，还是也要支持邮箱？"
NODE_QUESTION_WINDOW = dt.timedelta(days=7)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _bind_user(store: Any, bot: Any, sender: str, user_id: int) -> None:
    now = _now()
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


def _wecom_node_question_quote(delivery: Any, question: str) -> str:
    content = delivery.content.replace(
        constants.NotificationURLMarker,
        "https://platform.example/#/runs/" + delivery.run_id,
    )
    return with_node_question(content, question, delivery)


class _NodeQuestionFixture:
    def __init__(self, store: Any, handler: AssistantHandlers, engine: Engine, bot: Any) -> None:
        self.store = store
        self.h = handler
        self.engine = engine
        self.bot = bot
        self.conv = models.BotConversation(
            id="conv-q", bot_id=bot.id, chat_id="oc_group", chat_type="group"
        )

    async def ask(self, run_id: str, question: str) -> None:
        await self.store.assistant.record_bot_chat_origin(
            models.BotChatOrigin(
                config_id=self.bot.id,
                project_id="p",
                conversation_id=self.conv.id,
                chat_type="group",
                chat_id="oc_group",
                sender_id="ou-member",
                run_id=run_id,
            )
        )
        now = _now()
        node = models.WorkflowNode(id="define", name="需求定型", type="agent")
        run = models.Run(
            id=run_id,
            workflow_id="wf",
            status="waiting",
            execution_context=models.TelemetryContext(project_id="p", issue_id="iss-q"),
            workflow_snapshot=models.WorkflowDefinition(
                id="wf",
                project_id="p",
                name="通用交付",
                nodes=[node],
            ),
            nodes={
                "define": models.NodeRun(
                    node_id="define",
                    status="waiting_approval",
                    attempt=1,
                    activity="等待人工确认",
                    gate_result=models.GateResult(
                        decision="human",
                        reason="需求没写登录方式",
                        action_required=question,
                    ),
                )
            },
            events=[
                models.RunEvent(
                    id=run_id + "-e1",
                    run_id=run_id,
                    node_id="define",
                    type="gate.waiting",
                    message="Agent 请求人工确认：" + question,
                    timestamp=now,
                )
            ],
            created_at=now,
            updated_at=now,
        )
        await self.store.runs.put_run(run)

    async def question(self, run_id: str) -> Any:
        now = _now()
        while True:
            claimed = await self.store.notifications.claim_notification(
                now + dt.timedelta(seconds=1), "lease-" + run_id
            )
            if claimed is None:
                break
            await self.store.notifications.finish_notification_push(
                claimed,
                NotificationPushResult(
                    status="sent",
                    platform_message_id="om_" + str(claimed.run_id),
                    next=now,
                ),
            )
        items = await self.store.notifications.notification_deliveries("p")
        for item in items:
            if (
                item.run_id == run_id
                and item.origin == constants.NotificationOriginChat
                and item.event_type == "waiting"
            ):
                return item
        raise AssertionError(f"no question sent for {run_id}: {items!r}")

    async def say(self, sender: str, text: str, quote: Any = None) -> str:
        content = "@Bot " + text
        reply_to = ""
        if quote is not None:
            content = text
            reply_to = quote.platform_message_id
        item = models.BotInteraction(
            id="msg-" + uuid.uuid4().hex,
            bot_id=self.bot.id,
            conversation_id=self.conv.id,
            sender_id=sender,
            content=content,
            reply_to=reply_to,
        )
        return await self.h.generate_bot_reply({}, self.bot, self.conv, None, item)

    async def node(self, run_id: str) -> Any:
        run = await self.store.runs.run_state(run_id)
        return run.nodes["define"]

    async def runs(self) -> int:
        return len(await self.store.runs.runs())

    async def card_for(self, delivery: Any, content: str) -> Any:
        interactions = self.h.notifications.service.interactions
        return await interactions.push_card_for(delivery, content, "")


@asynccontextmanager
async def _fixture(channel: str) -> AsyncIterator[_NodeQuestionFixture]:
    store = await open_test()
    try:
        await store.users.put_user(
            models.User(
                id=42,
                login_name="bot-owner",
                code_buddy_api_key="owner-key",
                code_buddy_internet_environment="ioa",
            )
        )
        await store.users.put_user(
            models.User(
                id=43,
                login_name="other-user",
                code_buddy_api_key="other-key",
                code_buddy_internet_environment="ioa",
            )
        )
        await store.users.put_user(models.User(id=44, login_name="viewer-user"))
        await store.projects.put_project(
            models.Project(
                id="p",
                key="LOOP",
                name="示例项目",
                owner_id=42,
                members=[
                    models.ProjectMember(user_id=43, role="member"),
                    models.ProjectMember(user_id=44, role="viewer"),
                ],
            )
        )
        bot = models.NotificationBot(
            id="b-q-" + channel,
            bot_id="app-q-" + channel,
            channel=channel,
            tenant_key="tk",
            tenant_state=constants.BotTenantLocked,
            project_id="p",
            owner_id=42,
            model=constants.DefaultNotificationReportModel,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        bot = await store.notifications.notification_bot(bot.id)
        await _bind_user(store, bot, "ou-member", 43)
        await _bind_user(store, bot, "ou-viewer", 44)
        await store.issues.put_issue(
            models.Issue(id="iss-q", project_id="p", number=9, title="登录优化")
        )
        engine = Engine(store, None)
        engine.configure_execution("api", "test", dt.timedelta(minutes=1), False)
        server = new_server(store=store, engine=engine, docker_ready=False)
        notifications_service = NotificationService.new(store)
        notifications_service.public_url = "http://platform.example"
        handler = AssistantHandlers(
            server,
            engine=engine,
            notifications=SimpleNamespace(service=notifications_service),
        )
        handler.identities = BotIdentityHandlers(server, public_url="http://platform.example")
        yield _NodeQuestionFixture(store, handler, engine, bot)
    finally:
        await store.close()


async def test_group_answers_node_question_on_the_same_run() -> None:
    for channel in (constants.BotChannelFeishu, constants.BotChannelDingTalk):
        async with _fixture(channel) as f:
            await f.ask("run-q", NODE_QUESTION_TEXT)
            sent = await f.question("run-q")
            assert sent.target_type == "group"
            assert sent.target_id == "oc_group"
            assert "节点需要补充信息" in sent.content
            assert "问题：" + NODE_QUESTION_TEXT in sent.content
            assert "回答：你的答案" in sent.content
            quote = "引用本条消息" in sent.content
            assert quote == (channel == constants.BotChannelFeishu)
            card = await f.card_for(sent, sent.content)
            assert card is not None
            assert card.tag == "需要补充信息"
            assert card.required == NODE_QUESTION_TEXT
            assert len(card.actions) == 1
            assert card.actions[0].key == "answer"
            want_hint = {
                constants.BotChannelFeishu: "在下方填写答案",
                constants.BotChannelDingTalk: "@我 发送「回答：你的答案」",
            }[channel]
            assert want_hint in card.hint
            before = await f.runs()

            reply = await f.say("ou-member", "回答：手机号和邮箱都要支持")
            assert "已把答案提交给「需求定型」" in reply
            assert "回答人" in reply
            run = await f.store.runs.run_state("run-q")
            node = run.nodes["define"]
            assert run.status == "running"
            assert node.status == "pending"
            assert "手机号和邮箱都要支持" in node.feedback
            assert "平台账号：other-user" in node.feedback
            assert "发送者：ou-member" in node.feedback
            assert "手机号和邮箱都要支持" in run.human_context
            assert await f.runs() == before
            assert await f.card_for(sent, sent.content) is None


async def test_node_question_answered_only_once() -> None:
    async with _fixture(constants.BotChannelFeishu) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        assert "已把答案提交" in (await f.say("ou-member", "回答：都要"))
        feedback = (await f.node("run-q")).feedback
        sent = await f.question("run-q")
        assert "已经回答过" in (
            await f.say("ou-member", "回答：只要手机号", sent)
        )
        assert "没有待回答的节点问题" in (
            await f.say("ou-member", "回答：只要手机号")
        )
        assert (await f.node("run-q")).feedback == feedback

        await f.ask("run-p", NODE_QUESTION_TEXT)
        sent = await f.question("run-p")
        await f.engine.retry(
            "run-p",
            "define",
            "",
            "平台上的答案",
            expected=NodeExpectation(
                node_id="define",
                status="waiting_approval",
                attempt=1,
                rework_count=0,
            ),
        )
        assert "已经回答过" in (
            await f.say("ou-member", "回答：群里的答案", sent)
        )
        fb = (await f.node("run-p")).feedback
        assert "群里的答案" not in fb
        assert "平台上的答案" in fb


async def test_node_question_of_cancelled_run_is_refused() -> None:
    async with _fixture(constants.BotChannelFeishu) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        sent = await f.question("run-q")
        await f.engine.cancel("run-q")
        reply = await f.say("ou-member", "回答：都要", sent)
        assert "运行已取消" in reply
        assert (await f.node("run-q")).feedback == ""


async def test_node_answer_checks_project_permission() -> None:
    async with _fixture(constants.BotChannelFeishu) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        assert "关联你的平台账号" in (
            await f.say("ou-stranger", "回答：都要")
        )
        assert "没有该项目的执行权限" in (
            await f.say("ou-viewer", "回答：都要")
        )
        node = await f.node("run-q")
        assert node.status == "waiting_approval"
        assert node.feedback == ""


async def test_node_answer_by_quote_and_by_number() -> None:
    async with _fixture(constants.BotChannelFeishu) as f:
        await f.ask("run-a", "第一个问题：要不要支持邮箱？")
        await f.ask("run-b", "第二个问题：验证码有效期多久？")
        delivery_b = await f.question("run-b")
        ambiguous = await f.say("ou-member", "回答：随便")
        assert "2 个待回答的节点问题" in ambiguous
        assert "第一个问题" in ambiguous
        assert "第二个问题" in ambiguous
        assert "已把答案提交" in (
            await f.say("ou-member", "五分钟", delivery_b)
        )
        assert "五分钟" in (await f.node("run-b")).feedback
        assert "已把答案提交" in (await f.say("ou-member", "回答 1：要"))
        assert "要" in (await f.node("run-a")).feedback


async def test_private_chat_answers_node_question() -> None:
    async with _fixture(constants.BotChannelDingTalk) as f:
        await f.store.assistant.record_bot_chat_origin(
            models.BotChatOrigin(
                config_id=f.bot.id,
                project_id="p",
                conversation_id="conv-p2p",
                chat_type="single",
                chat_id="cid_p2p",
                sender_id="ou-member",
                run_id="run-q",
            )
        )
        await f.ask("run-q", NODE_QUESTION_TEXT)
        sent = await f.question("run-q")
        assert sent.target_type == "single"
        assert sent.target_id == "ou-member"
        assert "发送「回答：你的答案」" in sent.content

        f.conv = models.BotConversation(
            id="conv-other", bot_id=f.bot.id, chat_id="cid_other", chat_type="single"
        )
        assert "没有待回答的节点问题" in (
            await f.say("ou-viewer", "回答：都要")
        )
        f.conv = models.BotConversation(
            id="conv-p2p", bot_id=f.bot.id, chat_id="cid_p2p", chat_type="single"
        )
        reply = await f.say("ou-member", "回答：都要")
        assert "已把答案提交" in reply
        assert "回答人" not in reply
        node = await f.node("run-q")
        assert node.status == "pending"
        assert "都要" in node.feedback


async def test_feishu_card_answer_reaches_the_node() -> None:
    async with _fixture(constants.BotChannelFeishu) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        sent = await f.question("run-q")
        before = await f.runs()

        async def submit(answer: str) -> str:
            return await f.h.handle_bot_card_action(
                {},
                f.bot,
                models.BotInteraction(
                    delivery_id=sent.id,
                    action="answer",
                    sender_id="ou-member",
                    content=answer,
                ),
                f.conv,
            )

        reply = await submit("手机号和邮箱都要")
        assert "已把答案提交给「需求定型」" in reply
        assert "回答人" in reply
        node = await f.node("run-q")
        assert node.status == "pending"
        assert "手机号和邮箱都要" in node.feedback
        second = await submit("只要手机号")
        assert "已经回答过" in second
        assert "只要手机号" not in (await f.node("run-q")).feedback
        assert await f.runs() == before


async def test_wecom_quote_answers_node_question() -> None:
    async with _fixture(constants.BotChannelWeCom) as f:
        question = NODE_QUESTION_TEXT + "\n邮箱需要验证吗？"
        await f.ask("run-other", question)
        await f.ask("run-q", question)
        sent = await f.question("run-q")
        quote = _wecom_node_question_quote(sent, question)
        item = models.BotInteraction(
            id="msg-wecom-quote",
            bot_id=f.bot.id,
            conversation_id=f.conv.id,
            sender_id="ou-member",
            content="@Bot 都要",
            quote=quote,
        )
        reply = await f.h.generate_bot_reply({}, f.bot, f.conv, None, item)
        assert "已把答案提交" in reply
        assert "都要" in (await f.node("run-q")).feedback
        item.content = "@Bot 补充已回答的问题"
        reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
        assert handled is True
        assert "答案未提交" in reply
        other = await f.node("run-other")
        assert other.status == "waiting_approval"
        assert other.feedback == ""


async def test_wecom_quote_answers_the_quoted_of_similar_questions() -> None:
    async with _fixture(constants.BotChannelWeCom) as f:
        await f.ask("run-q1", NODE_QUESTION_TEXT + "邮箱需要验证吗？")
        await f.question("run-q1")
        second_question = NODE_QUESTION_TEXT + "第三方登录要不要？"
        await f.ask("run-q2", second_question)
        second = await f.question("run-q2")
        second_quote = _wecom_node_question_quote(second, second_question)
        assert "第三方登录" in second.content

        async def ask(item_id: str, quote: str) -> str:
            item = models.BotInteraction(
                id=item_id,
                bot_id=f.bot.id,
                conversation_id=f.conv.id,
                sender_id="ou-member",
                content="@Bot 都要",
                quote=quote,
            )
            return await f.h.generate_bot_reply({}, f.bot, f.conv, None, item)

        ambiguous = await ask("msg-wecom-prefix", "问题：" + NODE_QUESTION_TEXT)
        assert "2 个待回答的节点问题" in ambiguous
        assert (await f.node("run-q1")).feedback == ""
        assert (await f.node("run-q2")).feedback == ""
        assert "已把答案提交" in (
            await ask("msg-wecom-second", second_quote)
        )
        assert (await f.node("run-q1")).feedback == ""
        assert "都要" in (await f.node("run-q2")).feedback
        again = await ask("msg-wecom-again", second_quote)
        assert "答案未提交" in again
        assert "已把答案提交" not in again
        prefix_again = await ask(
            "msg-wecom-prefix-again", "问题：" + NODE_QUESTION_TEXT
        )
        assert "已把答案提交" not in prefix_again
        assert (await f.node("run-q1")).feedback == ""


async def test_wecom_quote_of_an_old_question_requires_a_number() -> None:
    old_question = NODE_QUESTION_TEXT + "\n第三方登录要不要？"
    cases = {
        "common prefix": NODE_QUESTION_TEXT + "邮箱需要验证吗？",
        "whole question prefix": NODE_QUESTION_TEXT,
        "same complete question": old_question,
    }
    for name, current in cases.items():
        async with _fixture(constants.BotChannelWeCom) as f:
            await f.ask("old", old_question)
            old = await f.question("old")
            assert "已把答案提交" in (
                await f.say("ou-member", "回答：暂时不用")
            )
            older_than_window = _now() - NODE_QUESTION_WINDOW - dt.timedelta(hours=1)
            async with f.store.engine.begin() as conn:
                await conn.execute(
                    sql_text(
                        "UPDATE notification_deliveries SET created_at = :created WHERE id = :id"
                    ),
                    {"created": time_ptr(older_than_window), "id": old.id},
                )
            await f.ask("current", current)
            await f.question("current")
            quote = old.content
            if current == old_question:
                quote = quote.replace(
                    constants.NotificationURLMarker,
                    "https://platform.example/#/runs/old",
                )
            item = models.BotInteraction(
                bot_id=f.bot.id,
                conversation_id=f.conv.id,
                sender_id="ou-member",
                quote=quote,
            )
            for content in ("@Bot 补充旧问题", "@Bot 回答：补充旧问题"):
                item.content = content
                reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
                assert handled is True, (name, content)
                assert "回答 序号：你的答案" in reply, (name, content, reply)
                node = await f.node("current")
                assert node.status == "waiting_approval", name
                assert node.feedback == "", name
            item.content = "@Bot 回答 1：确认回答当前问题"
            reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
            assert handled is True
            assert "已把答案提交" in reply
            assert "确认回答当前问题" in (await f.node("current")).feedback


async def test_wecom_quote_of_another_node_in_the_same_run_requires_a_number() -> None:
    async with _fixture(constants.BotChannelWeCom) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        old = await f.question("run-q")
        assert "已把答案提交" in (
            await f.say("ou-member", "回答：支持邮箱")
        )
        older_than_window = _now() - NODE_QUESTION_WINDOW - dt.timedelta(hours=1)
        async with f.store.engine.begin() as conn:
            await conn.execute(
                sql_text(
                    "UPDATE notification_deliveries SET created_at = :created WHERE id = :id"
                ),
                {"created": time_ptr(older_than_window), "id": old.id},
            )
        run = await f.store.runs.run_state("run-q")
        run.status = "waiting"
        run.workflow_snapshot.nodes.append(
            models.WorkflowNode(id="check", name="验收核对", type="agent")
        )
        run.nodes["check"] = models.NodeRun(
            node_id="check",
            status="waiting_approval",
            attempt=1,
            activity="等待人工确认",
            gate_result=models.GateResult(
                decision="human", action_required=NODE_QUESTION_TEXT
            ),
        )
        run.events.append(
            models.RunEvent(
                id="run-q-check",
                run_id=run.id,
                node_id="check",
                type="gate.waiting",
                timestamp=_now(),
            )
        )
        await f.store.runs.put_run(run)
        current = await f.question(run.id)
        assert current.node_id == "check"
        assert "验收核对" in current.content

        item = models.BotInteraction(
            bot_id=f.bot.id,
            conversation_id=f.conv.id,
            sender_id="ou-member",
            content="@Bot 补充需求定型的问题",
            quote=old.content.replace(
                constants.NotificationURLMarker,
                "https://platform.example/#/runs/run-q",
            ),
        )
        reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
        assert handled is True
        assert "回答 序号：你的答案" in reply
        item.quote = _wecom_node_question_quote(old, NODE_QUESTION_TEXT)
        reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
        assert handled is True
        assert "答案未提交" in reply
        item.quote = _wecom_node_question_quote(current, NODE_QUESTION_TEXT)
        other_chat = models.BotConversation(
            id=f.conv.id,
            bot_id=f.bot.id,
            chat_id="another-group",
            chat_type="group",
        )
        reply, handled = await f.h.bot_node_answer({}, f.bot, other_chat, item)
        assert handled is True
        assert "答案未提交" in reply
        run = await f.store.runs.run_state(run.id)
        node = run.nodes["check"]
        assert node.status == "waiting_approval"
        assert node.feedback == ""
        item.content = "@Bot 提交验收答案"
        reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
        assert handled is True
        assert "已把答案提交给「验收核对」" in reply


async def test_wecom_quote_of_previous_attempt_cannot_answer_the_current_attempt() -> None:
    async with _fixture(constants.BotChannelWeCom) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        old = await f.question("run-q")
        assert "已把答案提交" in (
            await f.say("ou-member", "回答：支持邮箱")
        )
        run = await f.store.runs.run_state("run-q")
        run.status = "waiting"
        run.nodes["define"] = models.NodeRun(
            node_id="define",
            status="waiting_approval",
            attempt=2,
            activity="等待人工确认",
            gate_result=models.GateResult(
                decision="human", action_required=NODE_QUESTION_TEXT
            ),
        )
        run.events.append(
            models.RunEvent(
                id="run-q-second",
                run_id=run.id,
                node_id="define",
                type="gate.waiting",
                timestamp=_now(),
            )
        )
        await f.store.runs.put_run(run)
        current = await f.question(run.id)
        assert current.id != old.id
        assert current.attempt == 2

        item = models.BotInteraction(
            bot_id=f.bot.id,
            conversation_id=f.conv.id,
            sender_id="ou-member",
            content="@Bot 补充上一次的答案",
            quote=_wecom_node_question_quote(old, NODE_QUESTION_TEXT),
        )
        reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
        assert handled is True
        assert "答案未提交" in reply
        node = await f.node(run.id)
        assert node.status == "waiting_approval"
        assert node.feedback == ""
        item.content = "@Bot 只支持手机号"
        item.quote = _wecom_node_question_quote(current, NODE_QUESTION_TEXT)
        reply, handled = await f.h.bot_node_answer({}, f.bot, f.conv, item)
        assert handled is True
        assert "已把答案提交" in reply


async def test_plain_message_is_not_a_node_answer() -> None:
    from hhcortex.httpapi.bot_node_answer import bot_node_answer_text

    async with _fixture(constants.BotChannelFeishu) as f:
        await f.ask("run-q", NODE_QUESTION_TEXT)
        _, handled = await f.h.bot_node_answer(
            {},
            f.bot,
            f.conv,
            models.BotInteraction(sender_id="ou-member", content="@Bot 现在进度怎么样"),
        )
        assert handled is False
    for content, want in {
        "回答：都要": "都要",
        "回答 2： 五分钟": "五分钟",
        "答复:可以": "可以",
    }.items():
        answer, _, ok = bot_node_answer_text(content)
        assert ok is True, content
        assert answer == want
    _, _, ok = bot_node_answer_text("回答一下进度")
    assert ok is False
