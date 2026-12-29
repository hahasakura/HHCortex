"""Bot interaction notification delivery, persistence and WeCom end-to-end flow tests."""
from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest
from sqlalchemy import text
from test_botinteraction_support import (
    FakeChannel,
    FakeConn,
    FakeWS,
    eventually,
    wait_conn,
)

from hhcortex import repo
from hhcortex.botinteraction import Service
from hhcortex.botinteraction import socket as socket_mod
from hhcortex.botinteraction.channel import (
    ChannelDingTalk,
    Delivered,
    InboundAck,
    InboundEvent,
    OutboundMessage,
    SendResult,
)
from hhcortex.botinteraction.channel_dingtalk import (
    CardInstanceCallbackTopic,
    dingtalkConn,
    new_dingtalk_channel,
)
from hhcortex.botinteraction.clarify_card import ActionChatPost
from hhcortex.botinteraction.context import Context, ContextCancelled
from hhcortex.botinteraction.delivery import send_policy
from hhcortex.botinteraction.notification_delivery import (
    ErrWeComOriginUnavailable,
    notification_interaction_id,
)
from hhcortex.domain.constants import (
    BotTenantLocked,
    NotificationOriginChat,
)
from hhcortex.domain.models import (
    BotDraftSOP,
    BotDraftSOPOption,
    BotInteraction,
    BotPendingDraft,
    NodeRun,
    NotificationBot,
    NotificationDelivery,
    Project,
    ProjectMember,
    Run,
    User,
)
from hhcortex.domain.notification import lease_key


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _bind_user(store, bot, sender: str, user_id: int) -> None:
    now = _utc_now()
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


async def _update_item(store, item_id: str, **fields: object) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with store.engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE bot_interactions SET {sets} WHERE id = :id"),
            {**fields, "id": item_id},
        )


class NotificationTestConn(FakeConn):
    def __init__(self) -> None:
        super().__init__(channel=FakeChannel("wecom"))

    async def send_card(self, ctx, chat_id: str, _card: dict) -> SendResult:
        return await self.reply(ctx, OutboundMessage(chat_id=chat_id))

    async def update_action_card(self, ctx, item, result: str, finish: bool) -> None:
        return None


async def test_wecom_queued_private_notification_rechecks_access():
    store = await repo.open_test()
    try:
        svc = Service(store)
        bot = NotificationBot(
            id="private-origin",
            bot_id="private-bot",
            project_id="p",
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "test-secret")
        await store.users.put_user(User(id=42, login_name="member"))
        project = Project(
            id=bot.project_id,
            owner_id=1,
            members=[ProjectMember(user_id=42, role="member")],
        )
        await store.projects.put_project(project)
        await _bind_user(store, bot, "member", 42)
        run = Run(
            id="private-run",
            status="waiting",
            nodes={
                "review": NodeRun(
                    node_id="review", status="waiting_approval", attempt=1
                )
            },
        )
        await store.runs.put_run(run)
        now = _utc_now()
        delivery = NotificationDelivery(
            id="private-notification",
            project_id=bot.project_id,
            bot_id=bot.id,
            run_id=run.id,
            node_id="review",
            attempt=1,
            event_type="waiting",
            origin=NotificationOriginChat,
            origin_user_id=42,
            target_id="member",
            target_type="single",
            status="sending",
            created_at=now,
            next_attempt_at=now,
        )
        await store.notifications.create_notification_delivery(delivery)
        await svc.check_we_com_origin_target(bot, delivery)

        actions = [ActionChatPost, "notification", "notification_details"]
        for action in actions:
            item = BotInteraction(
                id=notification_interaction_id(bot.id, action, delivery),
                bot_id=bot.id,
                delivery_id=delivery.id,
                action=action,
                content="notification",
                quote="{}",
            )
            await store.bot_interactions.enqueue_bot_interaction(
                item, delivery.target_type, delivery.target_id
            )
        project = await store.projects.project(project.id)
        project.members = []
        await store.projects.put_project(project)

        lease, ok = await store.bot_interactions.claim_bot_connection(
            lease_key(bot), "worker"
        )
        assert ok
        conn = NotificationTestConn()
        ctx = Context()
        task = asyncio.ensure_future(
            svc.process(ctx, bot, lease, conn, send_policy(bot))
        )
        try:
            for action in actions:
                item_id = notification_interaction_id(bot.id, action, delivery)
                _record, err = await asyncio.wait_for(
                    svc.wait_sent(ctx, item_id, action), timeout=6
                )
                assert isinstance(err, ErrWeComOriginUnavailable), action
            assert conn.replies.qsize() == 0
        finally:
            ctx.cancel()
            with pytest.raises(ContextCancelled):
                await asyncio.wait_for(task, timeout=6)
    finally:
        await store.close()


async def test_emoji_persistence_failure_finishes_with_actionable_reply(monkeypatch):
    for code in (1366, 3988):
        store = await repo.open_test()
        try:
            bot = NotificationBot(
                id="bot",
                bot_id="external",
                project_id="p",
                owner_id=1,
                enabled=True,
                interaction_enabled=True,
            )
            await store.notifications.save_notification_bot(bot, "s")
            lease, ok = await store.bot_interactions.claim_bot_connection(
                lease_key(bot), "owner"
            )
            assert ok
            item = BotInteraction(
                id="emoji-reply",
                bot_id="bot",
                content="你好",
            )
            await store.bot_interactions.enqueue_bot_interaction(
                item, "single", "sender"
            )
            await _update_item(
                store,
                "emoji-reply",
                status="running",
                lease_owner=lease.owner,
                lease_epoch=lease.epoch,
            )
            item = await store.bot_interactions.bot_interaction("emoji-reply")

            class MySQLError(Exception):
                def __init__(self, number: int) -> None:
                    self.number = number
                    super().__init__("Incorrect string value")

            original = store.bot_interactions.save_bot_reply
            failures = 0

            async def save_failing(
                current,
                current_lease,
                reply,
                detail,
                *,
                _code=code,
                _original=original,
            ):
                nonlocal failures
                if "👋" in reply:
                    failures += 1
                    raise MySQLError(_code)
                return await _original(current, current_lease, reply, detail)

            monkeypatch.setattr(
                store.bot_interactions, "save_bot_reply", save_failing
            )
            service = Service(store)
            reply, detail, err = await service.save_reply(
                item, lease, "你好 👋", ""
            )
            assert err is None
            assert failures == 1
            assert "utf8mb4" in reply
            assert str(code) in detail
            saved = await store.bot_interactions.bot_interaction(item.id)
            assert saved.status == "ready"
            assert saved.reply == reply
            assert saved.last_error == detail
        finally:
            await store.close()


class PushKindChannel(FakeChannel):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.pushes: asyncio.Queue[OutboundMessage] = asyncio.Queue()

    async def push(self, ctx, bot, cred, msg: OutboundMessage) -> SendResult:
        await self.pushes.put(msg)
        return SendResult(outcome=Delivered, platform_message_id="pqk")


async def test_card_action_click_runs_action_and_replies_privately():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-card-click",
            channel=ChannelDingTalk,
            bot_id="ding-app",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="corp",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        now = _utc_now()
        await store.notifications.create_notification_delivery(
            NotificationDelivery(
                id="d-click",
                project_id="p",
                bot_id=bot.id,
                run_id="r",
                node_id="n",
                event_type="waiting",
                target_id="staff-1",
                target_type="single",
                content="x",
                status="sent",
                created_at=now,
                next_attempt_at=now,
            )
        )
        service = Service(store)
        ch = PushKindChannel(ChannelDingTalk)
        service.register_channel(ch)
        seen: dict[str, object] = {}

        async def action(ctx, b, item, conv):
            seen[item.sender_id] = conv
            return "「评审」操作已完成：" + item.action

        service.action = action
        ctx = Context()
        await service.start(ctx)
        try:
            conn = await wait_conn(ch)

            async def click(sender: str, event_id: str) -> None:
                ack = await conn.push(
                    InboundEvent(
                        channel=ChannelDingTalk,
                        app_id="ding-app",
                        tenant_key="corp",
                        event_id=event_id,
                        message_id="card:" + event_id,
                        sender_id=sender,
                        chat_id=sender,
                        chat_type="single",
                        msg_type="card_action",
                        action="approve",
                        delivery_id="d-click",
                    )
                )
                assert ack.accepted, ack

            await click("staff-1", "f1")
            msg = await asyncio.wait_for(ch.pushes.get(), timeout=10)
            assert msg.chat_id == "staff-1"
            assert "操作已完成：approve" in msg.text
            await click("staff-2", "f2")
            msg = await asyncio.wait_for(ch.pushes.get(), timeout=10)
            assert msg.chat_id == "staff-2"
            assert seen["staff-1"].chat_id == "staff-1"
            assert seen["staff-1"].chat_type == "single"
            assert seen["staff-2"].chat_id == "staff-2"
            assert conn.replies.qsize() == 0
        finally:
            ctx.cancel()
            await asyncio.wait_for(service.done.wait(), timeout=10)
    finally:
        await store.close()


async def test_dingtalk_card_callback_frame_answers_with_status():
    got: list[InboundEvent] = []

    async def sink(ctx, ev):
        got.append(ev)
        return InboundAck(accepted=True)

    conn = dingtalkConn(
        new_dingtalk_channel(),
        NotificationBot(bot_id="ding-app"),
        None,
        sink,
        Context(),
    )
    frame = {
        "type": "CALLBACK",
        "headers": {"topic": CardInstanceCallbackTopic, "messageId": "m1"},
        "data": json.dumps(
            {
                "outTrackId": "d-9.k",
                "userId": "u",
                "corpId": "c",
                "content": json.dumps(
                    {"cardPrivateData": {"params": {"action": "pass"}}}
                ),
            }
        ),
    }
    resp = await conn.handle_card_callback(frame)
    assert got and got[0].action == "pass"
    assert got[0].delivery_id == "d-9"
    assert resp["code"] == 200
    assert "已提交" in resp["data"]
    assert '"show_pass":"false"' in resp["data"]
    assert "updateCardDataByKey" in resp["data"]


async def test_wecom_draft_card_over_the_connection(monkeypatch):
    store = await repo.open_test()
    old_ws_connect = socket_mod._ws_connect
    try:
        await store.users.put_user(User(id=42, login_name="owner", chinese_name="负责人"))
        await store.users.put_user(User(id=43, login_name="member", chinese_name="成员"))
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

        ws = FakeWS()
        ask_frame = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "ask"},
            "body": {
                "msgid": "m-ask",
                "aibotid": "wecom-bot",
                "chattype": "group",
                "chatid": "wr_group",
                "from": {"userid": "zhangsan"},
                "msgtype": "text",
                "text": {"content": "建个需求"},
            },
        }

        async def on_send(frame: dict) -> None:
            await ws.push({"headers": frame.get("headers", {}), "errcode": 0})
            if frame.get("cmd") == "aibot_subscribe":
                await ws.push(ask_frame)

        ws.on_send = on_send

        async def connect(_url: str) -> FakeWS:
            return ws

        socket_mod.set_ws_connect(connect)
        svc = Service(store)
        svc.url = "wss://wecom.invalid/ws"
        svc.public_url = lambda: "https://platform.example"

        draft_ids: asyncio.Queue[str] = asyncio.Queue()

        async def generate(ctx, b, conv, _history, item):
            sop = BotDraftSOP(
                default_name="研发交付",
                workflows=[BotDraftSOPOption(id="wf-fix", name="缺陷修复")],
            )
            draft = await svc.store.assistant.create_bot_pending_draft(
                BotPendingDraft(
                    config_id=b.id,
                    sender_id=item.sender_id,
                    user_id=43,
                    interaction_id=item.id,
                    summary="1. 保存需求：登录优化（LOOP：项目默认 · 研发交付）",
                    drafts="[]",
                    sop=sop,
                ),
                _utc_now(),
            )
            await draft_ids.put(draft.id)
            return "我会创建这个需求。"

        async def action(ctx, b, item, conv):
            return "操作已执行：" + item.action + " 在 " + conv.chat_id

        svc.generate = generate
        svc.action = action
        ctx = Context()
        await svc.start(ctx)
        try:
            def card_frames():
                return [
                    f
                    for f in ws.sent
                    if f.get("cmd") == "aibot_send_msg"
                    and isinstance(f.get("body"), dict)
                    and f["body"].get("msgtype") == "template_card"
                ]

            await eventually(lambda: len(card_frames()) > 0, timeout=12)
            card_frame = card_frames()[0]
            sent = card_frame["body"]
            draft_id = await asyncio.wait_for(draft_ids.get(), timeout=2)
            template_card = sent["template_card"]
            task = template_card.get("task_id", "")
            assert sent["chatid"] == "wr_group"
            assert sent["msgtype"] == "template_card"
            assert template_card["card_type"] == "multiple_interaction"
            assert task.startswith(draft_id + "_")

            await ws.push(
                {
                    "cmd": "aibot_event_callback",
                    "headers": {"req_id": "click"},
                    "body": {
                        "msgid": "m-click",
                        "aibotid": "wecom-bot",
                        "chattype": "group",
                        "chatid": "wr_group",
                        "from": {"userid": "zhangsan"},
                        "msgtype": "event",
                        "event": {
                            "eventtype": "template_card_event",
                            "template_card_event": {
                                "card_type": "multiple_interaction",
                                "event_key": "draft_submit",
                                "task_id": task,
                                "selected_items": {
                                    "selected_item": [
                                        {
                                            "question_key": "draft_sop",
                                            "option_ids": {
                                                "option_id": ["wf-fix"]
                                            },
                                        },
                                        {
                                            "question_key": "draft_op",
                                            "option_ids": {
                                                "option_id": ["draft_confirm"]
                                            },
                                        },
                                    ]
                                },
                            },
                        },
                    },
                }
            )

            def update_frames():
                return [
                    f
                    for f in ws.sent
                    if f.get("cmd") == "aibot_respond_update_msg"
                    and isinstance(f.get("headers"), dict)
                    and f["headers"].get("req_id") == "click"
                ]

            await eventually(lambda: len(update_frames()) > 0, timeout=12)
            update_card = update_frames()[0].get("body", {})["template_card"]
            assert "replace_text" in update_card
            assert "已提交「确认执行」" in update_card["replace_text"]
            assert all(
                item.get("disable") is True
                for item in update_card.get("select_list", [])
            )

            async def result_arrived():
                return any(
                    f.get("cmd") == "aibot_send_msg"
                    and "操作已执行：draft_confirm 在 wr_group"
                    in json.dumps(f.get("body"), ensure_ascii=False)
                    for f in ws.sent
                )

            await eventually(result_arrived, timeout=12)
            stored = await svc.store.assistant.bot_pending_draft(draft_id, _utc_now())
            assert stored.choice == "wf-fix"
        finally:
            ctx.cancel()
            await asyncio.wait_for(svc.done.wait(), timeout=10)
            socket_mod._ws_connect = old_ws_connect
    finally:
        socket_mod._ws_connect = old_ws_connect
        await store.close()