"""Covered here (not previously represented in tests/test_botinteraction_*.py):

- Progress and receipt ordering, including a receipt before the model and final replacement of the same stream.
- WeCom clarification-card clicks (rendering and connection tests are covered in the socket progress tests).
- Notification card rendering, including ``notification_card_issue``, absence of explicit ``action_menu`` and the fallback card subtitle.

Everything is local: SQLite via ``repo.open_test()`` and an in-memory websocket through the socket module
seam. No real WeCom/Feishu/DingTalk network or MySQL/Docker is used.

Skipped (not portable):
- Fault-injection tests require a real MySQL harness and are represented by skipped placeholders in test_botinteraction_fault_mysql.py.
- Real platform network integrations (long-connection SDKs) are replaced by fakes everywhere.

Platform notes: none of these tests rely on POSIX-only APIs; they run unchanged on win32.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import pytest
from test_botinteraction_support import FakeWS, eventually

from hhcortex import locale, repo
from hhcortex.botinteraction import (
    Service,
    notification_card,
    notification_card_details,
    notification_card_issue,
    report_progress,
    wecom_card,
)
from hhcortex.botinteraction import socket as socket_mod
from hhcortex.botinteraction.cards import card_rework_target
from hhcortex.botinteraction.channel_wecom import wecom_event
from hhcortex.botinteraction.clarify_card import (
    ActionClarifyPost,
    ClarifyActionEnd,
    ClarifyActionNext,
    ClarifyPostQuestions,
    clarify_post_card,
)
from hhcortex.botinteraction.context import Context, ContextCancelled
from hhcortex.botinteraction.socket import Frame
from hhcortex.botinteraction.wecom_card import wecom_card_task_id
from hhcortex.domain.constants import BotClarifyAsking
from hhcortex.domain.models import (
    BotClarifyQuestion,
    BotClarifySession,
    BotInteraction,
    GateFinding,
    GateResult,
    NodeRun,
    NotificationBot,
    NotificationDelivery,
    Project,
    ProjectMember,
    Run,
    User,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.repo.bot_interactions import BotSendRoutePushChat


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


# --- Progress tests ---


async def test_receipt_before_model_and_final_replaces_same_stream(monkeypatch):
    store = await repo.open_test()
    ws = FakeWS()
    frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    old = socket_mod._ws_connect
    release = asyncio.Event()

    async def on_send(frame: dict[str, Any]) -> None:
        await ws.push({"headers": frame.get("headers", {}), "errcode": 0})
        if frame.get("cmd") == "aibot_subscribe":
            await ws.push(
                {
                    "cmd": "aibot_msg_callback",
                    "headers": {"req_id": "original-request"},
                    "body": {
                        "msgid": "message",
                        "aibotid": "external",
                        "chattype": "single",
                        "from": {"userid": "user"},
                        "msgtype": "text",
                        "text": {"content": "查询项目"},
                    },
                }
            )
        if frame.get("cmd") in ("aibot_respond_msg", "aibot_send_msg"):
            await frames.put(frame)

    ws.on_send = on_send

    async def connect(_url: str) -> FakeWS:
        return ws

    monkeypatch.setattr(socket_mod, "_ws_connect", connect)
    try:
        bot = NotificationBot(
            id="progress-bot",
            bot_id="external",
            owner_id=42,
            project_id="p",
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        service = Service(store)
        service.url = "ws://fake.local"

        async def generate(ctx, b, conv, history, item):
            report_progress(ctx, "正在查询平台")
            while not release.is_set():
                if ctx.cancelled():
                    raise ContextCancelled("context canceled")
                await asyncio.sleep(0.02)
            return "实际查询结果"

        service.generate = generate
        ctx = Context()
        await service.start(ctx)
        try:
            async def read_frame() -> dict[str, Any]:
                try:
                    return await asyncio.wait_for(frames.get(), timeout=12.0)
                except TimeoutError as exc:  # pragma: no cover - diagnostic
                    raise AssertionError("missing stream frame") from exc

            first = await read_frame()
            initial_stream = first["body"]["stream"]
            assert first["cmd"] == "aibot_respond_msg"
            assert first["headers"]["req_id"] == "original-request"
            assert initial_stream["finish"] is False
            assert initial_stream["content"] == "已收到，正在处理…"
            stream_id = initial_stream["id"]
            assert stream_id

            intermediate = await read_frame()
            progress_stream = intermediate["body"]["stream"]
            assert progress_stream["id"] == stream_id
            assert progress_stream["finish"] is False
            assert "正在查询平台" in progress_stream["content"]

            release.set()
            final = await read_frame()
            result_stream = final["body"]["stream"]
            assert result_stream["id"] == stream_id
            assert result_stream["finish"] is True
            assert result_stream["content"] == "实际查询结果"
            assert final["headers"]["req_id"] == first["headers"]["req_id"]

            async def replied() -> bool:
                rows = await service.store.bot_interactions.bot_interaction_records(bot.id)
                return len(rows) == 1 and rows[0].status == "replied"

            await eventually(replied, timeout=6.0)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(frames.get(), timeout=0.15)
        finally:
            ctx.cancel()
            await asyncio.wait_for(service.done.wait(), timeout=10.0)
    finally:
        socket_mod._ws_connect = old
        await store.close()


# --- WeCom clarification card clicks ---


async def _bind_user(store, bot, sender: str, user_id: int) -> None:
    now = _utc_now()
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


def _wecom_card_frame(
    msg_id: str,
    sender: str,
    chat_type: str,
    chat_id: str,
    key: str,
    task: str,
    selected: dict[str, str] | None,
) -> Frame:
    items = [
        {"question_key": k, "option_ids": {"option_id": [v]}}
        for k, v in (selected or {}).items()
    ]
    body: dict[str, Any] = {
        "msgid": msg_id,
        "aibotid": "wecom-bot",
        "chattype": chat_type,
        "from": {"userid": sender},
        "msgtype": "event",
        "event": {
            "eventtype": "template_card_event",
            "template_card_event": {
                "card_type": "multiple_interaction",
                "event_key": key,
                "task_id": task,
                "selected_items": {"selected_item": items},
            },
        },
    }
    if chat_id:
        body["chatid"] = chat_id
    return Frame(
        cmd="aibot_event_callback",
        headers={"req_id": "req-" + msg_id},
        body=json.dumps(body, ensure_ascii=False),
    )


async def test_wecom_clarify_card_click():
    store = await repo.open_test()
    try:
        await store.users.put_user(
            User(id=42, login_name="owner", chinese_name="负责人")
        )
        await store.users.put_user(
            User(id=43, login_name="member", chinese_name="成员")
        )
        await store.projects.put_project(
            Project(
                id="p",
                owner_id=42,
                members=[ProjectMember(user_id=43, role="member")],
            )
        )
        bot = NotificationBot(
            id="cfg-wecom-card",
            bot_id="wecom-bot",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        bot = await store.notifications.notification_bot(bot.id)
        await _bind_user(store, bot, "zhangsan", 43)
        await _bind_user(store, bot, "lisi", 42)

        await store.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id="start",
                bot_id=bot.id,
                sender_id="lisi",
                content="澄清 LOOP-7",
            ),
            "group",
            "wr_group",
        )
        start = await store.bot_interactions.bot_interaction("start")
        sess = await store.assistant.create_bot_clarify_session(
            BotClarifySession(
                config_id=bot.id,
                project_id="p",
                conversation_id=start.conversation_id,
                chat_type="group",
                chat_id="wr_group",
                issue_id="iss",
                starter_sender="lisi",
                starter_user_id=42,
                status=BotClarifyAsking,
                questions=[BotClarifyQuestion(n=1, question="验收？")],
            )
        )
        post = BotInteraction(
            id="post-q",
            bot_id=bot.id,
            sender_id="lisi",
            action=ActionClarifyPost,
            delivery_id=sess.id,
            quote=ClarifyPostQuestions,
            content="LOOP-7 · 第 1 轮澄清\nQ1 验收？",
            reply="LOOP-7 · 第 1 轮澄清\nQ1 验收？",
        )
        await store.bot_interactions.enqueue_bot_interaction(
            post, "group", "wr_group"
        )
        stored = await store.bot_interactions.bot_interaction(post.id)
        card = clarify_post_card(locale.CHINESE, stored, stored.reply)
        assert card is not None
        task = wecom_card_task_id(card)
        assert task.startswith(sess.id + "_post-q_")
        assert len(task) <= 128
        rendered = wecom_card(card, task)
        assert rendered["card_type"] == "button_interaction"
        assert len(rendered["button_list"]) == 2

        ev, ok = wecom_event(
            bot,
            _wecom_card_frame(
                "k1", "zhangsan", "group", "wr_group", ClarifyActionNext, task, None
            ),
        )
        assert ok
        assert ev.delivery_id == sess.id
        assert ev.option == "post-q"
        assert ev.action == ClarifyActionNext
        assert not wecom_event(
            bot,
            _wecom_card_frame(
                "k0",
                "zhangsan",
                "group",
                "wr_group",
                ClarifyActionNext,
                sess.id,
                None,
            ),
        )[1]

        svc = Service(store)
        await svc.receive(
            Context(),
            bot,
            _wecom_card_frame(
                "k1", "zhangsan", "group", "wr_group", ClarifyActionNext, task, None
            ),
            None,
        )
        item = await store.bot_interactions.bot_interaction(
            repo.bot_message_id(bot.bot_id, "k1")
        )
        conv = await store.bot_interactions.bot_conversation(item.conversation_id)
        assert item.action == ClarifyActionNext
        assert item.quote == "post-q"
        assert item.send_route == BotSendRoutePushChat
        assert conv.chat_id == "wr_group"
        # A plain member cannot end the clarification.
        await svc.receive(
            Context(),
            bot,
            _wecom_card_frame(
                "k2", "zhangsan", "group", "wr_group", ClarifyActionEnd, task, None
            ),
            None,
        )
        with pytest.raises(repo.BotInteractionNotFoundError):
            await store.bot_interactions.bot_interaction(
                repo.bot_message_id(bot.bot_id, "k2")
            )
    finally:
        await store.close()


# --- Notification card rendering ---


def test_notification_card_rendering():
    run = Run(
        workflow_snapshot=WorkflowDefinition(
            name="Workflow",
            nodes=[
                WorkflowNode(id="review", reject_to="fix"),
                WorkflowNode(id="fix", name="修复"),
            ],
        ),
        nodes={
            "review": NodeRun(
                node_id="review",
                error="fallback",
                gate_result=GateResult(
                    reason="reason " * 20,
                    action_required="fix it",
                    findings=[GateFinding(title="finding", evidence="evidence")],
                ),
            )
        },
    )
    item = NotificationDelivery(
        id="d", node_id="review", source_name="Review", event_type="waiting"
    )
    actions = [
        {"text": "通过", "key": "approve", "style": 1},
        {"text": "重试", "key": "retry", "style": 4},
        {"text": "退回", "key": "reject", "style": 4},
    ]
    card = notification_card(run, item, actions, "需求：Issue\nLOOP：Workflow")
    assert card.get("action_menu") is None
    assert notification_card_issue("x\n需求： Issue ") == "Issue"
    assert card_rework_target(run, "review") == "修复"
    details = notification_card_details(
        run, item, "需求：Issue", "https://example.test/run"
    )
    assert "finding" in details
    assert "查看运行详情" in details
    assert "javascript" not in notification_card_details(
        run, item, "x", "javascript:bad"
    )
    fallback = notification_card(
        Run(
            workflow_snapshot=WorkflowDefinition(name="W"),
            nodes={},
        ),
        item,
        [],
        "",
    )
    assert fallback.get("sub_title_text")