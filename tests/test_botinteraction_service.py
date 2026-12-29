"""All stores are in-memory SQLite (repo.open_test); socket tests inject a fake
websocket through the socket module seam; nothing touches a real platform.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest
from sqlalchemy import text
from test_botinteraction_support import (
    FakeChannel,
    FakeWS,
    eventually,
    wait_conn,
    wait_reply,
)

from hhcortex import repo
from hhcortex.botinteraction import Service
from hhcortex.botinteraction import socket as socket_mod
from hhcortex.botinteraction.cards import CardExpired, ErrCardExpired
from hhcortex.botinteraction.channel import (
    ChannelDingTalk,
    ChannelFeishu,
    ChannelWeCom,
    Credential,
    Delivered,
    InboundEvent,
    NotDelivered,
    OutboundMessage,
    Rejected,
    ReplyRoute,
    SendResult,
    Unknown,
)
from hhcortex.botinteraction.channel_wecom import (
    classify_we_com_send,
    normalize_incoming,
)
from hhcortex.botinteraction.context import Context, ContextCancelled
from hhcortex.botinteraction.delivery import send_policy
from hhcortex.botinteraction.inbound import (
    interaction_from_event,
    noticeTenantPending,
    noticeUnsupported,
)
from hhcortex.botinteraction.service import (
    ErrCardActionDeferred,
    _Connection,
    new_conversation_command,
)
from hhcortex.botinteraction.socket import (
    Frame,
    ReplyError,
    SendError,
    phaseAwaitAck,
    phaseBeforeWrite,
    phaseWrite,
)
from hhcortex.domain import models
from hhcortex.domain.constants import (
    BotReplied,
    BotReplyFailed,
    BotReplyUnknown,
    BotTenantAwaiting,
    BotTenantLocked,
)
from hhcortex.domain.models import (
    BotInteraction,
    NotificationBot,
    NotificationDelivery,
    Project,
    ProjectMember,
    Run,
    User,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.notification import lease_key
from hhcortex.repo.bot_interactions import (
    BotPushTargetUnverified,
    BotRouteExpired,
    BotSendRoutePush,
    BotStateConflict,
    bot_message_id,
)


class KindFakeChannel(FakeChannel):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)


class PushKindChannel(KindFakeChannel):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.pushes: asyncio.Queue[OutboundMessage] = asyncio.Queue()

    async def push(self, ctx, bot, cred, msg: OutboundMessage) -> SendResult:
        await self.pushes.put(msg)
        return SendResult(outcome=Delivered, platform_message_id="pqk")


async def start_service(
    store, service: Service, ctx: Context | None = None
) -> tuple[Context, asyncio.Task]:
    ctx = ctx or Context()
    task = await service.start(ctx)
    return ctx, task


async def stop_service(service: Service, ctx: Context) -> None:
    ctx.cancel()
    await asyncio.wait_for(service.done.wait(), timeout=10)


async def _update_interaction(store, item_id: str, **fields: object) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with store.engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE bot_interactions SET {sets} WHERE id = :id"),
            {**fields, "id": item_id},
        )


async def _bind_user(store, bot, sender: str, user_id: int) -> None:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


async def test_fake_channel_drives_service_lifecycle():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="bot-fake",
            bot_id="app-fake",
            project_id="p",
            owner_id=1,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "fake-secret")
        service = Service(store)
        fake = KindFakeChannel("fake")
        service.register_channel(fake)
        service.channel_kind = lambda _bot: "fake"
        generated: dict[str, int] = {}

        async def generate(ctx, b, c, h, item):
            generated[item.content] = generated.get(item.content, 0) + 1
            return "答复：" + item.content

        service.generate = generate
        ctx, _task = await start_service(store, service)
        try:
            conn = await wait_conn(fake)
            assert conn.secret == "fake-secret"

            async def status(msg_id: str) -> str:
                try:
                    item = await service.store.bot_interactions.bot_interaction(
                        bot_message_id(bot.bot_id, msg_id)
                    )
                except Exception:
                    return ""
                return item.status

            def event(msg_id: str, content: str) -> InboundEvent:
                return InboundEvent(
                    channel="fake",
                    app_id="app-fake",
                    event_id="evt-" + msg_id,
                    message_id=msg_id,
                    sender_id="u1",
                    chat_id="u1",
                    chat_type="single",
                    msg_type="text",
                    text=content,
                )

            ack = await conn.push(event("m1", "第一句"))
            assert ack.accepted
            assert ack.interaction_id == bot_message_id(bot.bot_id, "m1")
            msg = await wait_reply(conn)
            assert msg.text == "答复：第一句"
            assert msg.chat_id == "u1" and msg.chat_type == "single"
            await eventually(lambda: _status_is(store, bot.bot_id, "m1", "replied"))

            dup = event("m1", "第一句")
            dup.event_id = "evt-redelivered"
            ack = await conn.push(dup)
            assert not ack.accepted

            foreign = event("m-foreign", "越权")
            foreign.app_id = "other-app"
            ack = await conn.push(foreign)
            assert not ack.accepted and ack.ignored == "app_mismatch"

            fake.set_outcome(
                lambda _msg: SendResult(
                    outcome=Rejected, code="403", safe_detail="平台拒绝"
                )
            )
            await conn.push(event("m2", "被拒"))
            await wait_reply(conn)
            await eventually(lambda: _status_is(store, bot.bot_id, "m2", "reply_failed"))
            item = await service.store.bot_interactions.bot_interaction(
                bot_message_id(bot.bot_id, "m2")
            )
            assert item.last_error == "平台拒绝"

            sends = 0
            keys: list[str] = []

            def outcome(msg: OutboundMessage) -> SendResult:
                nonlocal sends
                sends += 1
                keys.append(msg.send_key)
                if sends == 1:
                    return SendResult(
                        outcome=Unknown, code="receipt_missing", safe_detail="回执超时"
                    )
                return SendResult(outcome=Delivered, platform_message_id="pm-1")

            fake.set_outcome(outcome)
            await conn.push(event("m3", "未知"))
            await wait_reply(conn)
            await eventually(lambda: _status_is(store, bot.bot_id, "m3", "reply_unknown"))
            assert not conn.done_event.is_set()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(conn.replies.get(), timeout=1.0)
            resent = await service.store.bot_interactions.resend_bot_interaction(
                bot_message_id(bot.bot_id, "m3"), 7, "action-1", "用户未收到"
            )
            assert resent.delivery_generation == 2
            again = await service.store.bot_interactions.resend_bot_interaction(
                resent.id, 7, "action-1", "重复点击"
            )
            assert again.delivery_generation == 2
            msg = await wait_reply(conn)
            assert msg.text == "答复：未知"
            await eventually(lambda: _status_is(store, bot.bot_id, "m3", "replied"))
            assert len(keys) == 2 and keys[0] != "" and keys[0] != keys[1]
            item = await service.store.bot_interactions.bot_interaction(resent.id)
            assert item.platform_message_id == "pm-1" and item.resent_by == 7
            fake.set_outcome(lambda _msg: SendResult(outcome=Delivered))

            await conn.close()
            third = await wait_conn(fake)
            await third.push(event("m4", "重连后"))
            await wait_reply(third)
            await eventually(lambda: _status_is(store, bot.bot_id, "m4", "replied"))

            assert len(generated) == 4
            assert all(n == 1 for n in generated.values())
        finally:
            await stop_service(service, ctx)
    finally:
        await store.close()


async def _status_is(store, scope_bot_id: str, msg_id: str, want: str) -> bool:
    from hhcortex.botinteraction.sqlite_guard import guard_store

    try:
        item = await guard_store(store).bot_interactions.bot_interaction(
            bot_message_id(scope_bot_id, msg_id)
        )
    except Exception:
        return False
    return item.status == want


async def test_unregistered_channel_reports_not_ready():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="bot-feishu",
            bot_id="cli_app",
            project_id="p",
            owner_id=1,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        service = Service(store)
        service.channel_kind = lambda _b: "unregistered-kind"
        with pytest.raises(Exception) as raised:
            service.channel(bot)
        assert raised.value.__class__.__name__ == "ChannelNotReady"
        ctx, _task = await start_service(store, service)
        try:
            async def check() -> bool:
                state = await service.store.bot_interactions.bot_connection_state(
                    lease_key(bot)
                )
                return state.state == "error" and state.last_error == "该渠道尚未接入"

            await eventually(check)
        finally:
            await stop_service(service, ctx)
    finally:
        await store.close()


async def test_interaction_from_event_validation():
    bot = NotificationBot(id="cfg", bot_id="app")
    valid = InboundEvent(
        app_id="app",
        message_id="m",
        sender_id="u",
        chat_id="u",
        chat_type="single",
        text="hi",
        route=ReplyRoute(request_id="req"),
    )
    item, reason = interaction_from_event(bot, valid)
    assert reason == ""
    assert item.id == bot_message_id("app", "m")
    assert item.bot_id == "cfg"
    assert item.request_id == "req"
    assert item.content == "hi"
    long = "x" * 192
    cases = {
        "app_mismatch": lambda e: setattr(e, "app_id", "other"),
        "missing_identity": lambda e: setattr(e, "sender_id", ""),
        "invalid_chat": lambda e: setattr(e, "chat_type", "channel"),
        "identity_too_long": lambda e: setattr(e, "chat_id", long),
        "empty": lambda e: setattr(e, "text", "  "),
    }
    for want, mutate in cases.items():
        ev = InboundEvent(**valid.__dict__)
        mutate(ev)
        assert interaction_from_event(bot, ev)[1] == want
    action = InboundEvent(**valid.__dict__)
    action.text, action.action, action.delivery_id = "", "approve", "d"
    assert interaction_from_event(bot, action)[1] == ""


async def test_wecom_channel_injected_verify_and_push():
    store = await repo.open_test()
    try:
        service = Service(store)
        bot = NotificationBot(id="cfg", bot_id="wecom-bot")
        ch = service.channel(bot)
        assert ch.kind() == ChannelWeCom
        with pytest.raises(Exception) as raised:
            await ch.verify(None, bot, Credential(secret="s"))
        assert raised.value.__class__.__name__ == "ChannelNotReady"
        got = await ch.push(None, bot, Credential(secret="s"), OutboundMessage(chat_id="c", text="t"))
        assert got.outcome == NotDelivered

        verified: list[str] = []
        pushed: list[str] = []

        def verify(ctx, bot_id, secret):
            verified.extend([bot_id, secret])

        def push(ctx, bot_id, secret, target, content):
            pushed.extend([bot_id, secret, target, content])
            return SendResult(outcome=Delivered)

        service.configure_we_com(verify, push)
        ch = service.channel(bot)
        await ch.verify(None, bot, Credential(secret="s"))
        assert verified == ["wecom-bot", "s"]
        got = await ch.push(
            None,
            bot,
            Credential(secret="s"),
            OutboundMessage(chat_id="chat", text="hello"),
        )
        assert got.outcome == Delivered
        assert pushed == ["wecom-bot", "s", "chat", "hello"]
    finally:
        await store.close()


def test_classify_wecom_send_cases():
    from hhcortex.botinteraction.progress import StreamUnavailable

    cases = [
        (None, Delivered, ""),
        (ReplyError(40008), Rejected, "40008"),
        (StreamUnavailable("x"), NotDelivered, "stream_unavailable"),
        (
            SendError(phaseBeforeWrite, ContextCancelled("context canceled")),
            NotDelivered,
            "not_written",
        ),
        (
            SendError(phaseWrite, RuntimeError("企业微信回复连接中断")),
            Unknown,
            "write_interrupted",
        ),
        (
            SendError(phaseAwaitAck, RuntimeError("企业微信回复回执超时")),
            Unknown,
            "receipt_missing",
        ),
        (RuntimeError("other"), Unknown, "unclassified"),
    ]
    for err, want, code in cases:
        got = classify_we_com_send(err)
        assert (got.outcome, got.code) == (want, code), (err, got)
        if err is not None:
            assert got.safe_detail == str(err)


async def test_socket_request_phases():
    ws = FakeWS()

    async def on_send(frame: dict) -> None:
        cmd = frame.get("cmd", "")
        if cmd == "silent":
            return
        if cmd == "drop":
            await ws.close()
            return
        await ws.push(
            {"headers": frame.get("headers", {}), "errcode": 93000 if cmd == "reject" else 0}
        )

    ws.on_send = on_send

    async def connect(url: str) -> FakeWS:
        return ws

    old = socket_mod._ws_connect
    socket_mod.set_ws_connect(connect)
    ctx = Context()
    try:
        sock = await socket_mod.dial(ctx, "ws://example.invalid", "bot", "secret", lambda *_: None)
        try:
            try:
                await sock.request(ctx, "ok", "", None)
            except Exception:
                raise AssertionError("request unexpectedly failed")
            got = classify_we_com_send(await _request_err(sock, ctx, "reject"))
            assert got.outcome == Rejected and got.code == "93000"
            canceled = Context(ctx)
            canceled.cancel()
            err = await _request_err(sock, canceled, "ok")
            got = classify_we_com_send(err)
            assert got.outcome == NotDelivered and isinstance(err.err, ContextCancelled)
            waiting = Context(ctx)
            asyncio.get_running_loop().call_later(0.2, waiting.cancel)
            err = await _request_err(sock, waiting, "silent")
            got = classify_we_com_send(err)
            assert got.outcome == Unknown and got.code == "receipt_missing"
            assert err.phase == phaseAwaitAck
            got = classify_we_com_send(await _request_err(sock, ctx, "drop"))
            assert got.outcome == Unknown
        finally:
            await sock.close()
    finally:
        socket_mod._ws_connect = old


async def _request_err(sock, ctx, cmd: str):
    try:
        await sock.request(ctx, cmd, "", None)
    except Exception as err:
        return err
    raise AssertionError("request unexpectedly succeeded")


async def test_feishu_private_chat_loop_with_tenant_confirmation():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-fs",
            channel=ChannelFeishu,
            bot_id="cli_app",
            project_id="p",
            owner_id=1,
            enabled=True,
            interaction_enabled=True,
        )
        saved = await store.notifications.save_notification_bot_checked(
            bot, "secret", None
        )
        service = Service(store)
        fake = KindFakeChannel(ChannelFeishu)
        service.register_channel(fake)
        generated: dict[str, int] = {}

        async def generate(ctx, b, c, h, item):
            generated[item.content] = generated.get(item.content, 0) + 1
            return "答复：" + item.content

        service.generate = generate
        ctx, _task = await start_service(store, service)
        try:
            conn = await wait_conn(fake)

            def event(event_id, msg_id, tenant, chat_type, msg_type, text):
                return InboundEvent(
                    channel=ChannelFeishu,
                    app_id="cli_app",
                    tenant_key=tenant,
                    event_id=event_id,
                    message_id=msg_id,
                    sender_id="ou_1",
                    chat_id="oc_1",
                    chat_type=chat_type,
                    msg_type=msg_type,
                    text=text,
                    route=ReplyRoute(message_id=msg_id),
                )

            await conn.push(event("e1", "om_1", "tenant-1", "single", "text", "项目状态"))
            msg = await wait_reply(conn)
            assert msg.text == noticeTenantPending
            assert msg.route.message_id == "om_1"
            pending = await service.store.notifications.notification_bot(bot.id)
            assert pending.tenant_candidate is not None
            assert pending.tenant_candidate.tenant_key == "tenant-1"
            assert pending.config_version == saved.config_version
            await service.store.notifications.confirm_bot_tenant(
                bot.id, "tenant-1", pending.config_version, 1
            )
            assert not conn.done_event.is_set()

            await conn.push(event("e2", "om_2", "tenant-1", "single", "text", "项目状态"))
            msg = await wait_reply(conn)
            assert msg.text == "答复：项目状态"
            assert msg.send_key != ""
            assert msg.route.message_id == "om_2"
            ack = await conn.push(event("e2-retry", "om_2", "tenant-1", "single", "text", "项目状态"))
            assert not ack.accepted
            ack = await conn.push(event("e3", "om_3", "tenant-x", "single", "text", "越权"))
            assert not ack.accepted and ack.ignored == "tenant_mismatch"
            ack = await conn.push(event("e4", "om_4", "tenant-1", "group", "text", "群聊"))
            assert not ack.accepted and ack.ignored == "group_not_mentioned"
            mentioned = event("e4b", "om_4b", "tenant-1", "group", "text", "群里问进度")
            mentioned.chat_id, mentioned.mentioned = "oc_group", True
            ack = await conn.push(mentioned)
            assert ack.accepted
            msg = await wait_reply(conn)
            assert msg.text == "答复：群里问进度"
            assert msg.chat_id == "oc_group" and msg.chat_type == "group"
            assert msg.route.message_id == "om_4b"
            await conn.push(event("e5", "om_5", "tenant-1", "single", "image", ""))
            msg = await wait_reply(conn)
            assert msg.text == noticeUnsupported
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(conn.replies.get(), timeout=0.5)
            assert generated == {"项目状态": 1, "群里问进度": 1}
            item = await service.store.bot_interactions.bot_interaction(
                bot_message_id(bot.id, "om_2")
            )
            assert item.status == BotReplied and item.project_id == "p"
            assert item.platform_event_id == "e2"
            state = await service.store.bot_interactions.bot_connection_state(lease_key(saved))
            assert state.ignored_group_messages == 1
            assert lease_key(saved).startswith("feishu:")
        finally:
            await stop_service(service, ctx)
    finally:
        await store.close()


async def test_dingtalk_private_chat_loop():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-dt",
            channel=ChannelDingTalk,
            bot_id="ding-app",
            project_id="p",
            owner_id=1,
            enabled=True,
            interaction_enabled=True,
            tenant_expected="ding-corp",
            tenant_expected_by=7,
        )
        saved = await store.notifications.save_notification_bot_checked(
            bot, "secret", None
        )
        assert saved.tenant_state == BotTenantAwaiting
        service = Service(store)
        fake = KindFakeChannel(ChannelDingTalk)
        service.register_channel(fake)
        generated: dict[str, int] = {}

        async def generate(ctx, b, c, h, item):
            generated[item.content] = generated.get(item.content, 0) + 1
            return "答复：" + item.content

        service.generate = generate
        ctx, _task = await start_service(store, service)
        try:
            conn = await wait_conn(fake)
            webhook = "https://oapi.dingtalk.com/robot/sendBySession?session=s-"

            def event(msg_id, corp, content, expires):
                return InboundEvent(
                    channel=ChannelDingTalk,
                    app_id="ding-app",
                    tenant_key=corp,
                    event_id="f-" + msg_id,
                    message_id=msg_id,
                    sender_id="staff-1",
                    chat_id="cid-1",
                    chat_type="single",
                    msg_type="text",
                    text=content,
                    route=ReplyRoute(webhook=webhook + msg_id, expires_at=expires),
                )

            later = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(hours=1)
            await conn.push(event("m1", "ding-corp", "项目状态", later))
            msg = await wait_reply(conn)
            assert msg.text == "答复：项目状态"
            assert msg.route.webhook == webhook + "m1"
            locked = await service.store.notifications.notification_bot(bot.id)
            assert locked.tenant_state == BotTenantLocked
            assert locked.tenant_key == "ding-corp"
            assert locked.tenant_confirmed_by == 7
            assert locked.config_version == saved.config_version + 1
            id1 = bot_message_id(bot.id, "m1")
            await eventually(lambda: _item_status(store, id1, BotReplied))
            item = await service.store.bot_interactions.bot_interaction(id1)
            assert item.reply_route == "" and item.route_expires_at_us != 0

            ack = await conn.push(event("m2", "other-corp", "越权", later))
            assert not ack.accepted and ack.ignored == "tenant_mismatch"

            fake.set_outcome(
                lambda _msg: SendResult(
                    outcome=Unknown, code="transport", safe_detail="未返回结果"
                )
            )
            await conn.push(event("m3", "ding-corp", "未知", later))
            await wait_reply(conn)
            id3 = bot_message_id(bot.id, "m3")
            await eventually(lambda: _item_status(store, id3, BotReplyUnknown))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(conn.replies.get(), timeout=1.0)
            item = await service.store.bot_interactions.bot_interaction(id3)
            assert item.reply_route.startswith("lf1:")
            assert "session" not in item.reply_route

            fake.set_outcome(lambda _msg: SendResult(outcome=Delivered))
            await conn.push(
                event(
                    "m4",
                    "ding-corp",
                    "过期",
                    dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(seconds=5),
                )
            )
            id4 = bot_message_id(bot.id, "m4")
            await eventually(lambda: _item_status(store, id4, BotReplyFailed))
            item = await service.store.bot_interactions.bot_interaction(id4)
            assert item.terminal_reason == "route_expired"
            assert item.reply == "答复：过期" and item.reply_route == ""
            with pytest.raises(BotRouteExpired):
                await service.store.bot_interactions.resend_bot_interaction(id4, 7, "k-1", "x")
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(conn.replies.get(), timeout=0.1)
        finally:
            await stop_service(service, ctx)
    finally:
        await store.close()


async def _item_status(store, item_id: str, want: str) -> bool:
    from hhcortex.botinteraction.sqlite_guard import guard_store

    try:
        item = await guard_store(store).bot_interactions.bot_interaction(item_id)
    except Exception:
        return False
    return item.status == want


async def test_dingtalk_expired_reply_resent_as_push():
    store = await repo.open_test()
    try:
        await store.users.put_user(User(id=43, login_name="member"))
        await store.projects.put_project(
            Project(
                id="p",
                owner_id=42,
                members=[ProjectMember(user_id=43, role="member")],
            )
        )
        bot = NotificationBot(
            id="cfg-dt-push",
            channel=ChannelDingTalk,
            bot_id="ding-app",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="ding-corp",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        bot = await store.notifications.notification_bot(bot.id)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        await _bind_user(store, bot, "staff-1", 43)
        service = Service(store)
        ch = PushKindChannel(ChannelDingTalk)
        service.register_channel(ch)

        async def generate(ctx, b, c, h, item):
            return "答复：" + item.content

        service.generate = generate
        ctx, _task = await start_service(store, service)
        try:
            conn = await wait_conn(ch)
            await conn.push(
                InboundEvent(
                    channel=ChannelDingTalk,
                    app_id="ding-app",
                    tenant_key="ding-corp",
                    event_id="f-x",
                    message_id="mx",
                    sender_id="staff-1",
                    chat_id="cid-1",
                    chat_type="single",
                    msg_type="text",
                    text="进度",
                    route=ReplyRoute(
                        webhook="https://oapi.dingtalk.com/robot/sendBySession?session=s",
                        expires_at=dt.datetime.now(dt.UTC).replace(tzinfo=None)
                        + dt.timedelta(seconds=5),
                    ),
                )
            )
            item_id = bot_message_id(bot.id, "mx")
            await eventually(lambda: _item_status(store, item_id, BotReplyFailed))
            expired = await service.store.bot_interactions.bot_interaction(item_id)
            assert expired.terminal_reason == "route_expired"
            with pytest.raises(BotPushTargetUnverified):
                await service.store.bot_interactions.push_resend_bot_interaction(
                    item_id, 42, 43, "k-1", "x"
                )
            await service.store.notifications.mark_bot_push_target_verified(
                bot, "staff-1", 43, now
            )
            with pytest.raises(BotPushTargetUnverified):
                await service.store.bot_interactions.push_resend_bot_interaction(
                    item_id, 42, 44, "k-2", "x"
                )
            out = await service.store.bot_interactions.push_resend_bot_interaction(
                item_id, 42, 43, "k-3", "会话回复已过期"
            )
            assert out.send_route == BotSendRoutePush
            assert out.delivery_generation == expired.delivery_generation + 1
            assert out.send_key != expired.send_key
            msg = await asyncio.wait_for(ch.pushes.get(), timeout=10.0)
            assert msg.chat_id == "staff-1"
            assert msg.text == "答复：进度"
            assert msg.send_key == out.send_key
            await eventually(lambda: _item_status(store, item_id, BotReplied))
            final = await service.store.bot_interactions.bot_interaction(item_id)
            assert final.resent_by == 42 and final.send_route == BotSendRoutePush
            again = await service.store.bot_interactions.push_resend_bot_interaction(
                item_id, 42, 43, "k-3", "x"
            )
            assert again.status == BotReplied
            with pytest.raises(BotStateConflict):
                await service.store.bot_interactions.push_resend_bot_interaction(
                    item_id, 42, 43, "k-4", "x"
                )
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ch.pushes.get(), timeout=0.5)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(conn.replies.get(), timeout=0.1)
        finally:
            await stop_service(service, ctx)
    finally:
        await store.close()


async def test_reconcile_removes_stopped_connections(monkeypatch):
    store = await repo.open_test()
    try:
        monkeypatch.setenv("AGENTFLOW_WECOM_WS_URL", "ws://local.invalid")
        service = Service(store)
        assert service.url == "ws://local.invalid"
        canceled = False

        def cancel_gone() -> None:
            nonlocal canceled
            canceled = True

        gone_done = asyncio.Event()
        gone_done.set()
        service._running["gone"] = _Connection(
            bot=NotificationBot(id="gone"), cancel=cancel_gone, done=gone_done
        )
        stay_bot = NotificationBot(
            id="stay",
            bot_id="stay-external",
            owner_id=1,
            project_id="p",
            enabled=True,
            interaction_enabled=True,
            updated_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
        )
        await store.notifications.save_notification_bot(stay_bot, "secret")
        stay_done = asyncio.Event()
        service._running["stay"] = _Connection(
            bot=stay_bot, cancel=lambda: None, done=stay_done
        )
        await service.reconcile(Context())
        try:
            assert canceled and len(service._running) == 1
        finally:
            stay_done.set()
        # _running may still be present for a moment; the running worker has no
        # task and no done callback.
        service._running.pop("stay", None)
    finally:
        await store.close()


def test_normalize_incoming_message_variants():
    bot = NotificationBot(id="bot", bot_id="external")
    tests = [
        (
            "voice",
            "aibot_msg_callback",
            {
                "msgid": "1",
                "aibotid": "external",
                "chattype": "single",
                "from": {"userid": "user"},
                "msgtype": "voice",
                "voice": {"content": "spoken"},
            },
            True,
            "spoken",
            "single",
            "user",
        ),
        (
            "group inferred",
            "aibot_event_callback",
            {
                "msgid": "2",
                "aibotid": "external",
                "chatid": "group",
                "from": {"userid": "user"},
                "msgtype": "event",
                "event": {
                    "eventtype": "template_card_event",
                    "event_key": "retry",
                    "task_id": "delivery_nonce",
                },
            },
            True,
            "",
            "group",
            "group",
        ),
        (
            "unsupported",
            "aibot_msg_callback",
            {
                "msgid": "3",
                "aibotid": "external",
                "chattype": "single",
                "from": {"userid": "user"},
                "msgtype": "image",
            },
            True,
            "[不支持的消息类型",
            "single",
            "user",
        ),
        (
            "handled action",
            "aibot_event_callback",
            {
                "msgid": "4",
                "aibotid": "external",
                "chattype": "single",
                "from": {"userid": "user"},
                "msgtype": "event",
                "event": {
                    "eventtype": "template_card_event",
                    "event_key": "handled",
                    "task_id": "delivery_nonce",
                },
            },
            False,
            "",
            "",
            "",
        ),
        (
            "wrong event",
            "aibot_event_callback",
            {
                "msgid": "5",
                "aibotid": "external",
                "chattype": "single",
                "from": {"userid": "user"},
                "msgtype": "event",
                "event": {"eventtype": "other"},
            },
            False,
            "",
            "",
            "",
        ),
        (
            "bad chat",
            "aibot_msg_callback",
            {
                "msgid": "6",
                "aibotid": "external",
                "chattype": "channel",
                "chatid": "x",
                "from": {"userid": "user"},
                "msgtype": "text",
                "text": {"content": "x"},
            },
            False,
            "",
            "",
            "",
        ),
    ]
    for name, cmd, body, ok, want_text, kind, chat in tests:
        item, got_kind, got_chat, got_ok = normalize_incoming(
            bot, Frame(cmd=cmd, body=json.dumps(body))
        )
        assert got_ok == ok, (name, item)
        if ok:
            assert got_kind == kind and got_chat == chat, name
            if want_text:
                assert want_text in item.content, name
    assert str(ReplyError(1)) != ""


def test_normalize_and_commands():
    bot = NotificationBot(id="b", bot_id="external")
    raw = json.dumps(
        {
            "aibotid": "wrong",
            "msgid": "1",
            "from": {"userid": "u"},
            "chattype": "single",
            "msgtype": "text",
            "text": {"content": "hello"},
        }
    )
    _item, _kind, _chat, ok = normalize_incoming(
        bot, Frame(cmd="aibot_msg_callback", body=raw)
    )
    assert not ok
    for cmd in ("/new", "开启新会话", "新会话", "@Bot /new", "@Bot\n开启新会话"):
        assert new_conversation_command(cmd), cmd
    assert not new_conversation_command("帮我新建一个会话数据表")


async def test_queue_notification_card_cancellation_and_validation():
    st = await repo.open_test()
    try:
        run = Run(
            id="cvs-card-run",
            status="waiting",
            workflow_snapshot=WorkflowDefinition(
                name="WF", nodes=[WorkflowNode(id="n", name="Review", reject_to="fix")]
            ),
            nodes={"n": models.NodeRun(node_id="n", status="waiting_approval", attempt=1)},
        )
        await st.runs.put_run(run)
        bot = NotificationBot(id="bot", project_id="p")
        item = NotificationDelivery(
            id="delivery",
            bot_id=bot.id,
            project_id=bot.project_id,
            run_id=run.id,
            node_id="n",
            attempt=1,
            event_type="waiting",
            source_name="Review",
            target_type="group",
            target_id="chat",
            created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
        )
        svc = Service(st)
        ctx = Context()
        ctx.cancel()
        with pytest.raises(ContextCancelled):
            await svc.queue_notification_card(
                ctx, bot, item, "需求：Issue\n" + "detail " * 30, "https://example.test/run"
            )
        valid = NotificationDelivery(**item.__dict__)
        valid.id = "delivery-valid"
        card_id = repo.bot_message_id(bot.id, "notification:" + valid.id)
        await st.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id=card_id,
                bot_id=bot.id,
                action="notification",
                delivery_id=valid.id,
            ),
            valid.target_type,
            valid.target_id,
        )
        await _update_interaction(st, card_id, status=BotReplied)
        await svc.queue_notification_card(
            Context(), bot, valid, "需求：Issue\nDetails", "https://example.test/run"
        )
        expired = NotificationDelivery(**item.__dict__)
        expired.id = "delivery-expired"
        expired_id = repo.bot_message_id(bot.id, "notification:" + expired.id)
        await st.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id=expired_id,
                bot_id=bot.id,
                action="notification",
                delivery_id=expired.id,
            ),
            expired.target_type,
            expired.target_id,
        )
        await _update_interaction(st, expired_id, status=BotReplied, last_error="expired")
        with pytest.raises(CardExpired):
            await svc.queue_notification_card(Context(), bot, expired, "Details")
        failed = NotificationDelivery(**item.__dict__)
        failed.id = "delivery-failed"
        failed_id = repo.bot_message_id(bot.id, "notification:" + failed.id)
        await st.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id=failed_id,
                bot_id=bot.id,
                action="other",
                delivery_id=failed.id,
            ),
            failed.target_type,
            failed.target_id,
        )
        await _update_interaction(st, failed_id, status=BotReplyFailed)
        with pytest.raises(Exception) as raised:
            await svc.queue_notification_card(Context(), bot, failed, "Details")
        assert not isinstance(raised.value, (CardExpired, ErrCardExpired))
        stale = NotificationDelivery(**item.__dict__)
        stale.attempt = 2
        with pytest.raises(CardExpired):
            await svc.queue_notification_card(Context(), bot, stale, "x")
    finally:
        await st.close()


def test_send_policy_and_defer_error_strings():
    assert send_policy(NotificationBot(channel=ChannelFeishu)).idempotent
    assert not send_policy(NotificationBot(channel="wecom")).idempotent
    assert str(ErrCardActionDeferred) == "等待账号确认或项目授权"


async def test_process_built_in_replies(monkeypatch):
    store = await repo.open_test()
    ws = FakeWS()
    old = socket_mod._ws_connect

    async def connect(url: str) -> FakeWS:
        return ws

    socket_mod.set_ws_connect(connect)
    try:
        bot = NotificationBot(
            id="cvs-process",
            bot_id="external",
            owner_id=9,
            project_id="p",
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        card_run = Run(
            id="cvs-live-card",
            status="waiting",
            workflow_snapshot=WorkflowDefinition(
                name="WF", nodes=[WorkflowNode(id="review")]
            ),
            nodes={
                "review": models.NodeRun(
                    node_id="review", status="waiting_approval", attempt=1
                )
            },
        )
        await store.runs.put_run(card_run)
        card_delivery = NotificationDelivery(
            id="cvs-live-delivery",
            bot_id=bot.id,
            project_id=bot.project_id,
            run_id=card_run.id,
            node_id="review",
            attempt=1,
            event_type="waiting",
            target_type="group",
            target_id="group-chat",
            status="pending",
            created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
        )
        await store.notifications.create_notification_delivery(card_delivery)

        async def action(ctx, b, item, conv):
            if item.action == "retry":
                return "", ErrCardActionDeferred
            if item.action == "approve":
                return "", RuntimeError("action failed")
            return "action completed", None

        async def generate(ctx, b, c, h, item):
            if item.content == "normal request":
                from hhcortex.botinteraction.context import DeadlineExceeded

                return "", DeadlineExceeded("context deadline exceeded")
            return "", None

        service = Service(store)
        service.url = "ws://fake.local"
        service.action = action
        service.generate = generate

        for queued in (
            BotInteraction(
                id="cvs-stale",
                bot_id=bot.id,
                sender_id="user",
                content="old request",
                created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None)
                - dt.timedelta(hours=1),
            ),
            BotInteraction(
                id="cvs-card-invalid",
                bot_id=bot.id,
                sender_id="user",
                action="notification",
                delivery_id="missing",
                created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
            ),
            BotInteraction(
                id="cvs-ready",
                bot_id=bot.id,
                sender_id="user",
                content="recovered",
                created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
            ),
        ):
            inserted = await store.bot_interactions.enqueue_bot_interaction(
                queued, "single", "user"
            )
            assert inserted
        await _update_interaction(
            store, "cvs-ready", status="ready", reply="recovered reply"
        )

        pushed_frames: list[dict] = []

        async def on_send(frame: dict) -> None:
            cmd = frame.get("cmd", "")
            await ws.push({"headers": frame.get("headers", {}), "errcode": 0})
            if cmd == "aibot_subscribe":
                for i, content in enumerate(("/new", "normal request", "empty request")):
                    await ws.push(
                        {
                            "cmd": "aibot_msg_callback",
                            "headers": {"req_id": "cvs-" + content},
                            "body": {
                                "msgid": "cvs-msg-" + chr(ord("a") + i),
                                "aibotid": "external",
                                "chattype": "single",
                                "from": {"userid": "user"},
                                "msgtype": "text",
                                "text": {"content": content},
                            },
                        }
                    )
                await ws.push(
                    {
                        "cmd": "aibot_msg_callback",
                        "headers": {"req_id": "cvs-image"},
                        "body": {
                            "msgid": "cvs-msg-image",
                            "aibotid": "external",
                            "chattype": "single",
                            "from": {"userid": "user"},
                            "msgtype": "image",
                        },
                    }
                )
                await ws.push(
                    {
                        "cmd": "aibot_event_callback",
                        "headers": {"req_id": "cvs-action"},
                        "body": {
                            "msgid": "cvs-msg-action",
                            "aibotid": "external",
                            "chattype": "single",
                            "from": {"userid": "user"},
                            "msgtype": "event",
                            "event": {
                                "eventtype": "template_card_event",
                                "event_key": "retry",
                                "task_id": "delivery_nonce",
                            },
                        },
                    }
                )
                for act in ("approve", "pass"):
                    await ws.push(
                        {
                            "cmd": "aibot_event_callback",
                            "headers": {"req_id": "cvs-" + act},
                            "body": {
                                "msgid": "cvs-msg-" + act,
                                "aibotid": "external",
                                "chattype": "single",
                                "from": {"userid": "user"},
                                "msgtype": "event",
                                "event": {
                                    "eventtype": "template_card_event",
                                    "event_key": act,
                                    "task_id": "delivery_nonce",
                                },
                            },
                        }
                    )
            if cmd in (
                "aibot_respond_msg",
                "aibot_send_msg",
                "aibot_respond_update_msg",
            ):
                pushed_frames.append(frame)

        ws.on_send = on_send
        ctx, _task = await start_service(store, service)
        try:
            card_task = asyncio.ensure_future(
                service.queue_notification_card(ctx, bot, card_delivery, "")
            )

            async def done() -> bool:
                rows = await service.store.bot_interactions.bot_interaction_records(bot.id)
                if len(rows) != 11:
                    return False
                return all(r.status in ("replied", "expired") for r in rows)

            await eventually(done, timeout=15.0)
            await asyncio.wait_for(card_task, timeout=5.0)
        finally:
            await stop_service(service, ctx)
    finally:
        socket_mod._ws_connect = old
        await store.close()