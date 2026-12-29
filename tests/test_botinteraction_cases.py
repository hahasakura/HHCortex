"""Bot interaction service tests for socket chat discovery, reconnect and card tasks."""

from __future__ import annotations

import asyncio
import datetime as dt
import json

from sqlalchemy import text
from test_botinteraction_support import FakeWS, eventually

from hhcortex import repo
from hhcortex.botinteraction import Service
from hhcortex.botinteraction import socket as socket_mod
from hhcortex.botinteraction.cards import CardExpired
from hhcortex.botinteraction.context import Context
from hhcortex.botinteraction.notification_delivery import (
    notification_interaction_id,
)
from hhcortex.botinteraction.socket import Frame
from hhcortex.domain.constants import BotReplied
from hhcortex.domain.models import (
    BotConversation,
    BotInteraction,
    NodeRun,
    NotificationBot,
    NotificationDelivery,
    Run,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.repo.bot_interactions import bot_message_id


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _update_interaction(store, item_id: str, **fields: object) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with store.engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE bot_interactions SET {sets} WHERE id = :id"),
            {**fields, "id": item_id},
        )


async def _update_delivery(store, delivery_id: str, **fields: object) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with store.engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE notification_deliveries SET {sets} WHERE id = :id"),
            {**fields, "id": delivery_id},
        )


async def test_socket_chat_discovery_dedupe_reset_and_card_callbacks():
    store = await repo.open_test()
    ws = FakeWS()
    old_ws_connect = socket_mod._ws_connect
    try:
        bot = NotificationBot(
            id="bot-test",
            bot_id="external",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        authenticated = asyncio.Event()
        replies: asyncio.Queue[dict] = asyncio.Queue()
        wrong_secret: list[bool] = []

        async def on_send(frame: dict) -> None:
            cmd = frame.get("cmd", "")
            if cmd == "aibot_subscribe":
                body = frame.get("body")
                if not isinstance(body, dict) or body.get("secret") != "secret":
                    wrong_secret.append(True)
            await ws.push({"headers": frame.get("headers", {}), "errcode": 0})
            if cmd == "aibot_subscribe":
                authenticated.set()
            finished = False
            if cmd == "aibot_respond_msg":
                body = frame.get("body")
                if isinstance(body, dict):
                    stream = body.get("stream")
                    if isinstance(stream, dict):
                        finished = bool(stream.get("finish"))
            if finished or cmd in ("aibot_send_msg", "aibot_respond_update_msg"):
                await replies.put(frame)

        ws.on_send = on_send

        async def connect(_url: str) -> FakeWS:
            return ws

        socket_mod.set_ws_connect(connect)
        service = Service(store)
        service.url = "wss://wecom.invalid/ws"
        calls: list[dict] = []

        async def generate(ctx, b, conv, history, item):
            calls.append(
                {
                    "text": item.content,
                    "chat": conv.chat_id,
                    "session": conv.session_id,
                    "history": len(history),
                }
            )
            return "答复：" + item.content, None

        action_called: asyncio.Queue[int] = asyncio.Queue()
        action_errors: list[str] = []

        async def action(ctx, b, item, conv):
            if item.action != "approve" or conv.chat_id != "group-new":
                action_errors.append(f"{item.action}:{conv.chat_id}")
            await action_called.put(1)
            return "已通过", None

        service.generate = generate
        service.action = action
        ctx = Context()
        await service.start(ctx)
        try:
            await asyncio.wait_for(authenticated.wait(), timeout=6)

            async def send(msg_id: str, chat: str, kind: str, text_body: str) -> None:
                body = {
                    "msgid": msg_id,
                    "aibotid": "external",
                    "chatid": chat,
                    "chattype": kind,
                    "from": {"userid": "sender"},
                    "msgtype": "text",
                    "text": {"content": text_body},
                }
                await ws.push(
                    {
                        "cmd": "aibot_msg_callback",
                        "headers": {"req_id": msg_id},
                        "body": body,
                    }
                )

            async def wait_reply() -> None:
                await asyncio.wait_for(replies.get(), timeout=6)

            await send("m1", "", "single", "第一句")
            await wait_reply()
            # Duplicate event must not repeat the model call.
            await send("m1", "", "single", "第一句")
            await send("m2", "group-new", "group", "群里提问")
            await wait_reply()
            await send("m3", "", "single", "/new")
            await wait_reply()
            await send("m4", "", "single", "新话题")
            await wait_reply()
            await eventually(lambda: len(calls) == 3, timeout=6)
            assert calls[0]["chat"] == "sender"
            assert calls[1]["chat"] == "group-new"
            assert calls[2]["history"] == 0
            assert calls[0]["session"] != calls[2]["session"]
            # Card callbacks use the same new group, and duplicates do not repeat actions.
            event = {
                "msgid": "click",
                "aibotid": "external",
                "chatid": "group-new",
                "chattype": "group",
                "from": {"userid": "other-member"},
                "msgtype": "event",
                "event": {
                    "eventtype": "template_card_event",
                    "template_card_event": {
                        "event_key": "approve",
                        "task_id": "delivery",
                    },
                },
            }
            for _ in range(2):
                await ws.push(
                    {
                        "cmd": "aibot_event_callback",
                        "headers": {"req_id": "click"},
                        "body": event,
                    }
                )
            await asyncio.wait_for(action_called.get(), timeout=6)

            async def action_replied() -> bool:
                records = await service.store.bot_interactions.bot_interaction_records(
                    bot.id
                )
                for record in records:
                    if record.action == "approve":
                        return record.status == "replied"
                return False

            await eventually(action_replied, timeout=6)
            assert action_called.empty()
            assert not action_errors
            assert not wrong_secret
        finally:
            ctx.cancel()
            await asyncio.wait_for(service.done.wait(), timeout=10)
    finally:
        socket_mod._ws_connect = old_ws_connect
        await store.close()


async def test_connection_reconnects_after_local_close():
    store = await repo.open_test()
    ws_objects: list[FakeWS] = []
    old_ws_connect = socket_mod._ws_connect
    try:
        bot = NotificationBot(
            id="cvs-reconnect",
            bot_id="external-reconnect",
            owner_id=10,
            project_id="p",
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        connected: asyncio.Queue[int] = asyncio.Queue()
        attempts = 0

        async def connect(_url: str) -> FakeWS:
            nonlocal attempts
            attempts += 1
            attempt = attempts
            ws = FakeWS()
            ws_objects.append(ws)
            await connected.put(attempt)
            if attempt % 2 == 0:

                async def on_send(frame: dict) -> None:
                    await ws.push(
                        {"headers": frame.get("headers", {}), "errcode": 400}
                    )
                    await ws.close()

                ws.on_send = on_send
            else:
                await ws.push_error(ConnectionError("closed"))
            return ws

        socket_mod.set_ws_connect(connect)
        service = Service(store)
        service.url = "wss://wecom.invalid/ws"
        ctx = Context()
        await service.start(ctx)
        try:
            for _ in range(2):
                await asyncio.wait_for(connected.get(), timeout=5)
        finally:
            ctx.cancel()
            await asyncio.wait_for(service.done.wait(), timeout=10)
    finally:
        socket_mod._ws_connect = old_ws_connect
        await store.close()


async def test_notification_card_task_branches():
    st = await repo.open_test()
    try:
        bot = NotificationBot(id="bot-task", project_id="p")
        run = Run(
            id="card-task-run",
            status="waiting",
            workflow_snapshot=WorkflowDefinition(nodes=[WorkflowNode(id="n")]),
            nodes={
                "n": NodeRun(node_id="n", status="waiting_approval", attempt=1)
            },
        )
        await st.runs.put_run(run)
        delivery = NotificationDelivery(
            id="card-task-delivery",
            bot_id=bot.id,
            project_id=bot.project_id,
            run_id=run.id,
            node_id="n",
            attempt=1,
            event_type="waiting",
            target_type="group",
            target_id="chat",
            status="sent",
            created_at=_utc_now(),
        )
        await st.notifications.create_notification_delivery(delivery)
        card_id = bot_message_id(bot.id, "notification:" + delivery.id)
        await st.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id=card_id,
                bot_id=bot.id,
                card_task_id="task-1",
            ),
            "group",
            "chat",
        )
        await _update_interaction(st, card_id, status="replied")
        svc = Service(st)
        interaction = BotInteraction(
            delivery_id=delivery.id, card_task_id="task-1", action="approve"
        )
        conv = BotConversation(chat_id="chat", chat_type="group")
        got, err = await svc.notification_card_task(bot, interaction, conv)
        assert err is None and got.id == delivery.id

        delivery.delivery_generation += 1
        await _update_delivery(
            st, delivery.id, delivery_generation=delivery.delivery_generation
        )
        _got, err = await svc.notification_card_task(bot, interaction, conv)
        assert err is None, "previously sent legacy card"

        new_card_id = notification_interaction_id(bot.id, "notification", delivery)
        await st.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id=new_card_id,
                bot_id=bot.id,
                card_task_id="task-2",
            ),
            "group",
            "chat",
        )
        await _update_interaction(st, new_card_id, status=BotReplied)
        _got, err = await svc.notification_card_task(bot, interaction, conv)
        assert isinstance(err, CardExpired), f"superseded card = {err!r}"
        interaction.card_task_id = "task-2"
        _got, err = await svc.notification_card_task(bot, interaction, conv)
        assert err is None, f"resent card = {err!r}"
        interaction.card_task_id = "wrong"
        _got, err = await svc.notification_card_task(bot, interaction, conv)
        assert isinstance(err, CardExpired), f"wrong task = {err!r}"
        _got, err = await svc.notification_card_task(
            bot, BotInteraction(delivery_id="missing"), conv
        )
        assert isinstance(err, CardExpired), f"missing delivery = {err!r}"

        plain = BotInteraction(delivery_id=delivery.id, action="unknown")
        _got, err = await svc.notification_card_task(
            bot, plain, BotConversation(chat_id="other", chat_type="group")
        )
        assert isinstance(err, CardExpired), f"wrong chat = {err!r}"
        delivery.created_at = _utc_now() - dt.timedelta(hours=25)
        await _update_delivery(st, delivery.id, created_at=delivery.created_at)
        _got, err = await svc.notification_card_task(bot, plain, conv)
        assert isinstance(err, CardExpired), f"old delivery = {err!r}"
        delivery.created_at = _utc_now()
        delivery.status = "failed"
        await _update_delivery(
            st, delivery.id, created_at=delivery.created_at, status=delivery.status
        )
        _got, err = await svc.notification_card_task(bot, plain, conv)
        assert isinstance(err, CardExpired), f"failed delivery = {err!r}"
        delivery.status = "sent"
        await _update_delivery(st, delivery.id, status=delivery.status)
        _got, err = await svc.notification_card_task(bot, plain, conv)
        assert isinstance(err, CardExpired), f"unknown action = {err!r}"

        single = NotificationDelivery(**delivery.__dict__)
        single.id = "single-delivery"
        single.target_type = "single"
        single.target_id = "openid-target"
        single.status = "sent"
        await st.notifications.create_notification_delivery(single)
        single_task = "single-task_nonce"
        single_card_id = bot_message_id(bot.id, "notification:" + single.id)
        await st.bot_interactions.enqueue_bot_interaction(
            BotInteraction(
                id=single_card_id,
                bot_id=bot.id,
                card_task_id=single_task,
            ),
            "single",
            "openid-target",
        )
        await _update_interaction(st, single_card_id, status="replied")

        # The inbound path reads the current configuration, so the Bot exists.
        bot.bot_id, bot.owner_id = "external-task", 1
        bot.enabled, bot.interaction_enabled = True, True
        await st.notifications.save_notification_bot(bot, "s")
        body = json.dumps(
            {
                "msgid": "single-action",
                "aibotid": bot.bot_id,
                "chattype": "single",
                "from": {"userid": "internal-user"},
                "msgtype": "event",
                "event": {
                    "eventtype": "template_card_event",
                    "event_key": "approve",
                    "task_id": single_task,
                },
            }
        )
        await svc.receive(
            Context(), bot, Frame(cmd="aibot_event_callback", body=body), None
        )
        action = await st.bot_interactions.bot_interaction(
            bot_message_id(bot.bot_id, "single-action")
        )
        assert action.action == "approve"
        await svc.receive(
            Context(), bot, Frame(cmd="aibot_event_callback", body=body), None
        )
        await svc.receive(
            Context(), bot, Frame(cmd="aibot_event_callback", body="{"), None
        )
    finally:
        await st.close()