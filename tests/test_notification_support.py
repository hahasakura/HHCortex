"""Shared fakes and helpers for the notification test suite.

Not a test module itself: it only defines helpers used by the
``test_notification_*.py`` files.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import inspect
import stat
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import text
from test_botinteraction_support import eventually

from hhcortex import repo
from hhcortex.botinteraction.channel import (
    BotMentions,
    Delivered,
    SendResult,
)
from hhcortex.domain import BotTenantLocked, models
from hhcortex.domain.notification import wecom_webhook_target
from hhcortex.notification import service as notif_service

__all__ = [
    "FakeProvider",
    "FakePushChannel",
    "delete_bot",
    "delete_deliveries_for_run",
    "delete_run",
    "deliveries",
    "drain",
    "empty_mentions",
    "eventually",
    "expire_lease",
    "force_due",
    "make_cli_wrapper",
    "push_fixture",
    "put_push_run",
    "send_chat_posts",
    "service_fixture",
    "settle_pending",
    "sql_time",
    "update_rows",
    "update_where",
    "utcnow",
    "verify_target",
    "webhook_fixture",
]


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def sql_time(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def _bind(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return sql_time(value)
    return value


class FakeProvider:
    """In-memory provider with optional session/send hooks."""

    def __init__(self, chats: list[models.BotChat] | None = None) -> None:
        self.chats: list[models.BotChat] = list(chats) if chats is not None else []
        self.err: BaseException | None = None
        self.sent = 0
        self.content = ""
        self.on_sessions: Any = None
        self.on_send: Any = None

    async def _hook(self, hook: Any) -> None:
        if hook is None:
            return
        result = hook()
        if inspect.isawaitable(result):
            await result

    async def sessions(self, ctx: Any, bot_id: str, secret: str) -> list[models.BotChat]:
        await self._hook(self.on_sessions)
        if self.err is not None:
            raise self.err
        return self.chats

    async def send(self, ctx: Any, bot_id: str, secret: str, target: str, content: str) -> None:
        self.sent += 1
        self.content = content
        await self._hook(self.on_send)
        if self.err is not None:
            raise self.err


class FakePushChannel:
    """Feishu or DingTalk adapter that only pushes."""

    def __init__(self, kind: str) -> None:
        self._kind = kind
        self.results: list[SendResult] = []
        self.sent: list[Any] = []

    def kind(self) -> str:
        return self._kind

    async def push(self, ctx: Any, bot: Any, cred: Any, msg: Any) -> SendResult:
        self.sent.append(msg)
        if not self.results:
            return SendResult(
                outcome=Delivered,
                platform_message_id="pm-" + msg.send_key[:6],
            )
        return self.results.pop(0)

    def count(self) -> int:
        return len(self.sent)


async def update_rows(store: Any, table: str, where: str, **fields: Any) -> None:
    await update_where(store, table, where, {}, **fields)


async def update_where(
    store: Any,
    table: str,
    where: str,
    where_params: dict[str, Any] | None = None,
    **fields: Any,
) -> None:
    sets = ", ".join(f"{name} = :{name}" for name in fields)
    params = dict(where_params or {})
    params.update({name: _bind(value) for name, value in fields.items()})
    async with store.engine.begin() as conn:
        await conn.execute(text(f"UPDATE {table} SET {sets} WHERE {where}"), params)


async def delete_bot(store: Any, bot_id: str) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text("DELETE FROM notification_bots WHERE id = :id"), {"id": bot_id})


async def delete_run(store: Any, run_id: str) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text("DELETE FROM runs WHERE id = :id"), {"id": run_id})


async def delete_deliveries_for_run(store: Any, run_id: str) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text("DELETE FROM notification_deliveries WHERE run_id = :run"), {"run": run_id})


@asynccontextmanager
async def service_fixture() -> AsyncIterator[tuple[Any, FakeProvider, models.NotificationBot, models.Run]]:
    store = await repo.open_test()
    svc = None
    try:
        svc = notif_service.Service.new(store)
        svc.public_url = "https://platform.example"
        provider = FakeProvider([models.BotChat(id="chat", name="研发群", type="group")])
        svc.provider = provider
        bot = models.NotificationBot(
            id="bot",
            project_id="p",
            name="Bot",
            bot_id="wecom",
            enabled=True,
            target=provider.chats[0],
            secret_configured=True,
        )
        await store.notifications.save_notification_bot(bot, "temporary-secret")
        node = models.WorkflowNode(
            id="n",
            name="开发",
            type="agent",
            notifications=[models.NotificationBinding(bot_id=bot.id, events=["waiting", "succeeded"])],
        )
        run = models.Run(
            id="r",
            workflow_snapshot=models.WorkflowDefinition(name="交付", nodes=[node]),
            execution_context=models.TelemetryContext(project_id="p"),
            status="waiting",
            nodes={"n": models.NodeRun(node_id="n", status="waiting_approval", attempt=1)},
            events=[models.RunEvent(id="e", node_id="n", type="gate.waiting", timestamp=utcnow())],
        )
        await store.runs.put_run(run)
        yield svc, provider, bot, run
    finally:
        if svc is not None:
            await svc.stop()
        await store.close()


@asynccontextmanager
async def push_fixture(channel: str) -> AsyncIterator[tuple[Any, FakePushChannel, models.NotificationBot]]:
    store = await repo.open_test()
    svc = None
    try:
        await store.users.put_user(models.User(id=42, login_name="owner"))
        await store.users.put_user(models.User(id=43, login_name="member", chinese_name="成员"))
        await store.projects.put_project(
            models.Project(
                id="p",
                owner_id=42,
                members=[models.ProjectMember(user_id=43, role="member")],
            )
        )
        svc = notif_service.Service.new(store)
        svc.public_url = "https://platform.example"
        fake = FakePushChannel(channel)
        svc.interactions.register_channel(fake)
        bot = models.NotificationBot(
            id="cfg-" + channel,
            project_id="p",
            owner_id=42,
            name="通知",
            channel=channel,
            bot_id="app-" + channel,
            enabled=True,
            tenant_key="tenant",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        bot = await store.notifications.notification_bot(bot.id)
        now = utcnow()
        token = await store.users.new_bot_binding_challenge(bot, "member-im", now, True)
        code = await store.users.claim_bot_binding_challenge(token, 43, now)
        await store.users.confirm_bot_user_binding(bot, "member-im", code, now)
        yield svc, fake, bot
    finally:
        if svc is not None:
            await svc.stop()
        await store.close()


@asynccontextmanager
async def webhook_fixture() -> AsyncIterator[tuple[Any, FakePushChannel, models.NotificationBot]]:
    store = await repo.open_test()
    svc = None
    try:
        await store.users.put_user(models.User(id=42, login_name="owner"))
        await store.projects.put_project(models.Project(id="p", owner_id=42))
        svc = notif_service.Service.new(store)
        svc.public_url = "https://platform.example"
        fake = FakePushChannel("wecom_webhook")
        svc.interactions.register_channel(fake)
        target = wecom_webhook_target()
        bot = models.NotificationBot(
            id="cfg-webhook",
            project_id="p",
            owner_id=42,
            name="研发群",
            channel="wecom_webhook",
            bot_id="webhook-1",
            enabled=True,
            target=target,
        )
        await store.notifications.save_notification_bot(bot, "key")
        bot = await store.notifications.notification_bot(bot.id)
        yield svc, fake, bot
    finally:
        if svc is not None:
            await svc.stop()
        await store.close()


async def verify_target(svc: Any, bot: models.NotificationBot) -> models.NotificationBot:
    target = await svc.verify_push_target(None, bot, "member-im")
    bot.target = target
    await svc.store.notifications.save_notification_bot(bot, "")
    return await svc.store.notifications.notification_bot(bot.id)


async def put_push_run(svc: Any, bot: models.NotificationBot, *events: str) -> models.Run:
    run = models.Run(
        id="r",
        execution_context=models.TelemetryContext(project_id="p"),
        status="waiting",
        nodes={},
    )
    run.workflow_snapshot.name = "交付"
    run.workflow_snapshot.notifications = [
        models.NotificationBinding(
            bot_id=bot.id,
            scope="run",
            events=["succeeded", "failed", "waiting"],
            template="### {{status}}\nLOOP：**{{workflow}}**\n[查看详情]({{url}})",
        )
    ]
    statuses = {"gate.waiting": "waiting_approval", "node.failed": "failed"}
    for i, ev in enumerate(events):
        letter = chr(ord("a") + i)
        node_id = "" if ev == "run.succeeded" else letter
        if ev != "run.succeeded":
            run.workflow_snapshot.nodes.append(
                models.WorkflowNode(id=letter, name="节点" + letter, type="agent")
            )
            run.nodes[letter] = models.NodeRun(
                node_id=letter, status=statuses[ev], attempt=1
            )
        run.events.append(
            models.RunEvent(
                id="e" + letter,
                node_id=node_id,
                type=ev,
                timestamp=utcnow(),
            )
        )
    await svc.store.runs.put_run(run)
    return run


async def deliveries(svc: Any) -> dict[str, models.NotificationDelivery]:
    items = await svc.store.notifications.notification_deliveries("p")
    out: dict[str, models.NotificationDelivery] = {}
    for item in items:
        if item.event_type != "test":
            out[item.event_type] = item
    return out


async def drain(svc: Any) -> None:
    for _ in range(10):
        processed, err = await svc.process_one(None)
        if err is not None:
            raise err
        if not processed:
            return


async def force_due(svc: Any, delivery_id: str) -> None:
    await update_rows(
        svc.store,
        "notification_deliveries",
        "id = :id",
        id=delivery_id,
        next_attempt_at=utcnow() - dt.timedelta(seconds=1),
    )


async def expire_lease(svc: Any, delivery_id: str) -> None:
    await update_rows(
        svc.store,
        "notification_deliveries",
        "id = :id",
        id=delivery_id,
        lease_until=utcnow() - dt.timedelta(seconds=1),
    )


async def settle_pending(svc: Any) -> None:
    async with svc.store.engine.begin() as conn:
        await conn.execute(
            text("UPDATE notification_deliveries SET status = 'cancelled' WHERE status = 'pending'")
        )


async def _mark_chat_posts(svc: Any, status: str) -> None:
    async with svc.store.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE bot_interactions SET status = :status "
                "WHERE action = 'chat_post' AND status NOT IN "
                "('replied', 'reply_failed', 'reply_unknown')"
            ),
            {"status": status},
        )


@asynccontextmanager
async def send_chat_posts(svc: Any, status: str) -> AsyncIterator[None]:
    """Play the live connection: queued chat posts end in ``status``."""
    await _mark_chat_posts(svc, status)
    stop = asyncio.Event()

    async def loop() -> None:
        try:
            while not stop.is_set():
                await asyncio.sleep(0.05)
                await _mark_chat_posts(svc, status)
        except asyncio.CancelledError:
            return

    task = asyncio.ensure_future(loop())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def make_cli_wrapper(tmp_path: Path, body: str, name: str = "cli") -> Path:
    script = tmp_path / (name + ".py")
    script.write_text(body, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = tmp_path / (name + ".cmd")
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / name
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def empty_mentions(mentions: BotMentions) -> bool:
    return mentions.user_ids == [] and mentions.mobiles == [] and not mentions.all