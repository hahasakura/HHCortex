"""Notification push tests."""

from __future__ import annotations

import datetime as dt

import pytest
from test_notification_support import (
    deliveries,
    drain,
    expire_lease,
    force_due,
    push_fixture,
    put_push_run,
    update_where,
    utcnow,
    verify_target,
)

from hhcortex.botinteraction.channel import (
    NotDelivered,
    Rejected,
    SendResult,
    Unknown,
)
from hhcortex.domain import models
from hhcortex.domain.notification import identity_scope
from hhcortex.notification import service as notif_service
from hhcortex.notification.push import (
    PUSH_IDEMPOTENCY_WINDOW_US,
    PushTargetError,
    plain_notification_text,
)


async def test_push_target_requires_binding_and_successful_trial() -> None:
    async with push_fixture("dingtalk") as (svc, fake, bot):
        targets = await svc.sessions(None, bot)
        assert len(targets) == 1
        assert targets[0].id == "member-im"
        assert targets[0].verified_at is None
        assert "成员（member）" in targets[0].name
        with pytest.raises(notif_service.NotificationTargetUnverified):
            await svc.verify_push_target(None, bot, "stranger")
        fake.results = [SendResult(outcome=Unknown, safe_detail="未知")]
        with pytest.raises(PushTargetError):
            await svc.verify_push_target(None, bot, "member-im")
        targets = await svc.sessions(None, bot)
        assert targets[0].verified_at is None
        bot = await verify_target(svc, bot)
        assert bot.target is not None
        assert bot.target.verified_at is not None
        assert fake.sent[-1].chat_id == "member-im"
        other = models.NotificationBot(
            id=bot.id,
            project_id=bot.project_id,
            owner_id=bot.owner_id,
            name=bot.name,
            channel=bot.channel,
            bot_id=bot.bot_id,
            enabled=bot.enabled,
            tenant_key=bot.tenant_key,
            tenant_state="awaiting",
            target=bot.target,
        )
        with pytest.raises(notif_service.NotificationError):
            await svc.sessions(None, other)


async def test_push_sends_all_sop_events_for_notification_only_bot() -> None:
    for channel in ("feishu", "dingtalk"):
        async with push_fixture(channel) as (svc, fake, bot):
            bot = await verify_target(svc, bot)
            trials = fake.count()
            await put_push_run(svc, bot, "gate.waiting", "run.succeeded", "node.failed")
            await drain(svc)
            got = await deliveries(svc)
            for ev in ("waiting", "succeeded", "failed"):
                item = got[ev]
                assert item.status == "sent", ev
                assert item.receipt_source == "platform", ev
                assert item.delivery_generation == 1, ev
                assert item.send_key != "", ev
            assert fake.count() - trials == 3
            for msg in fake.sent[trials:]:
                assert msg.chat_id == "member-im"
                assert "**" not in msg.text
                assert "](" not in msg.text


async def test_push_outcomes_follow_channel_idempotency() -> None:
    async with push_fixture("feishu") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "run.succeeded")
        trials = fake.count()
        fake.results = [SendResult(outcome=Unknown, safe_detail="响应丢失")]
        await drain(svc)
        item = (await deliveries(svc))["succeeded"]
        assert item.status == "pending"
        assert item.send_started_at_us != 0
        await force_due(svc, item.id)
        await drain(svc)
        item = (await deliveries(svc))["succeeded"]
        sent = fake.sent[trials:]
        assert item.status == "sent"
        assert len(sent) == 2
        assert sent[0].send_key == sent[1].send_key

    async with push_fixture("feishu") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "run.succeeded")
        trials = fake.count()
        fake.results = [
            SendResult(outcome=Unknown, safe_detail="响应丢失"),
            SendResult(outcome=NotDelivered, retryable=True, safe_detail="连接失败"),
        ]
        await drain(svc)
        first = (await deliveries(svc))["succeeded"]
        await force_due(svc, first.id)
        await drain(svc)
        item = (await deliveries(svc))["succeeded"]
        assert item.status == "pending"
        assert item.send_started_at_us == first.send_started_at_us
        await update_where(
            svc.store,
            "notification_deliveries",
            "id = :id",
            {"id": item.id},
            send_started_at_us=item.send_started_at_us - PUSH_IDEMPOTENCY_WINDOW_US - 1,
        )
        await force_due(svc, item.id)
        await drain(svc)
        item = (await deliveries(svc))["succeeded"]
        assert item.status == "send_unknown"
        assert fake.count() - trials == 2

    async with push_fixture("feishu") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "run.succeeded")
        fake.results = [
            SendResult(outcome=Unknown),
            SendResult(outcome=Rejected),
        ]
        await drain(svc)
        item = (await deliveries(svc))["succeeded"]
        await force_due(svc, item.id)
        await drain(svc)
        got = (await deliveries(svc))["succeeded"]
        assert got.status == "send_unknown"
        assert got.send_started_at_us == item.send_started_at_us
        await svc.store.notifications.confirm_notification_received(
            item.project_id, item.id, 42
        )

    async with push_fixture("dingtalk") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "node.failed")
        trials = fake.count()
        fake.results = [
            SendResult(outcome=Unknown, safe_detail="钉钉返回服务端错误，送达结果未知")
        ]
        await drain(svc)
        item = (await deliveries(svc))["failed"]
        assert item.status == "send_unknown"
        assert fake.count() - trials == 1
        await svc.store.notifications.confirm_notification_received("p", item.id, 42)
        item = (await deliveries(svc))["failed"]
        assert item.status == "sent"
        assert item.receipt_source == "manual"
        assert item.confirmed_by == 42

    async with push_fixture("dingtalk") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "node.failed")
        trials = fake.count()
        fake.results = [SendResult(outcome=Unknown)]
        await drain(svc)
        item = (await deliveries(svc))["failed"]
        await svc.store.notifications.retry_notification("p", item.id)
        await drain(svc)
        item = (await deliveries(svc))["failed"]
        sent = fake.sent[trials:]
        assert item.status == "sent"
        assert item.delivery_generation == 2
        assert len(sent) == 2
        assert sent[0].send_key != sent[1].send_key

    for channel, want in (("dingtalk", "send_unknown"), ("feishu", "sent")):
        async with push_fixture(channel) as (svc, fake, bot):
            bot = await verify_target(svc, bot)
            await put_push_run(svc, bot, "run.succeeded")
            item = await svc.store.notifications.claim_notification(utcnow(), "crashed")
            assert item is not None
            await svc.store.notifications.begin_notification_push(item)
            trials = fake.count()
            _processed, err = await svc.process_one(None)
            assert err is None
            got = await svc.store.notifications.notification_delivery(item.id)
            assert got.status == "sending"
            await expire_lease(svc, item.id)
            await drain(svc)
            got = await svc.store.notifications.notification_delivery(item.id)
            pushed = fake.count() - trials
            assert got.status == want
            if want == "send_unknown":
                assert pushed == 0
            else:
                assert pushed == 1

    async with push_fixture("dingtalk") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "run.succeeded", "node.failed")
        fake.results = [
            SendResult(outcome=NotDelivered, retryable=True, safe_detail="限流"),
            SendResult(outcome=Rejected, code="invalid_staff", safe_detail="成员不存在"),
        ]
        await drain(svc)
        got = await deliveries(svc)
        statuses = [got["succeeded"].status, got["failed"].status]
        assert "pending" in statuses
        assert "target_unavailable" in statuses
        for item in got.values():
            if item.status == "pending":
                assert item.send_started_at_us == 0


async def test_push_target_revocation_stops_delivery() -> None:
    async with push_fixture("feishu") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "run.succeeded")
        binding = await svc.store.users.bot_user_binding(identity_scope(bot), "member-im")
        assert binding is not None
        await svc.store.users.revoke_bot_user_binding(binding.id, 43, utcnow())
        trials = fake.count()
        await drain(svc)
        item = (await deliveries(svc))["succeeded"]
        assert item.status == "target_unavailable"
        assert fake.count() == trials
        reread = await svc.store.notifications.notification_bot(bot.id)
        assert reread.target is None or reread.target.verified_at is None
        now = utcnow() + dt.timedelta(minutes=2)
        token = await svc.store.users.new_bot_binding_challenge(
            bot, "member-im", now, True
        )
        code = await svc.store.users.claim_bot_binding_challenge(token, 43, now)
        await svc.store.users.confirm_bot_user_binding(bot, "member-im", code, now)
        rebound = await svc.store.users.bot_user_binding(identity_scope(bot), "member-im")
        assert rebound is not None
        assert rebound.target_verified_at is None


async def test_push_waiting_notification_expires_when_node_moves() -> None:
    async with push_fixture("dingtalk") as (svc, fake, bot):
        bot = await verify_target(svc, bot)
        run = await put_push_run(svc, bot, "gate.waiting")
        run.nodes["a"].status = "succeeded"
        run.status = "succeeded"
        await svc.store.runs.put_run(run)
        trials = fake.count()
        await drain(svc)
        item = (await deliveries(svc))["waiting"]
        assert item.status == "expired"
        assert fake.count() == trials


async def test_switch_notification_target() -> None:
    async with push_fixture("dingtalk") as (svc, _fake, bot):
        bot = await verify_target(svc, bot)
        await put_push_run(svc, bot, "run.succeeded", "node.failed")
        await update_where(
            svc.store,
            "notification_deliveries",
            "bot_id = :bot_id",
            {"bot_id": bot.id},
            origin=None,
        )
        now = utcnow()
        from_chat = models.NotificationDelivery(
            id="from-chat",
            project_id=bot.project_id,
            bot_id=bot.id,
            event_type="succeeded",
            source_type="run",
            source_id="r",
            origin="chat",
            target_id="origin-group",
            target_type="group",
            content="### LOOP 已完成",
            status="pending",
            created_at=now,
            next_attempt_at=now,
        )
        await svc.store.notifications.create_notification_delivery(from_chat)
        pending = await svc.store.notifications.pending_notifications_for_other_targets(
            bot.id, "new-target"
        )
        assert pending == 2
        migrated = await svc.store.notifications.switch_notification_target(
            bot.id, models.BotChat(id="new-target", name="新", type="single"), "migrate"
        )
        assert migrated == 2
        for item in (await deliveries(svc)).values():
            if item.id == from_chat.id:
                continue
            assert item.target_id == "new-target"
            assert item.delivery_generation == 1
            assert "改发" in item.last_error
        cancelled = await svc.store.notifications.switch_notification_target(
            bot.id, models.BotChat(id="third"), "cancel"
        )
        assert cancelled == 2
        for item in (await deliveries(svc)).values():
            if item.id == from_chat.id:
                continue
            assert item.status == "cancelled"
        got = await svc.store.notifications.notification_delivery(from_chat.id)
        assert got.status == "pending"
        assert got.target_id == "origin-group"
        assert got.delivery_generation == 0


def test_plain_notification_text_exact() -> None:
    raw = (
        "### LOOP 已完成\n"
        "> **交付** 已完成\n"
        '<font color="info">成功</font>\n'
        "[查看详情](https://platform.example/#/runs/r)（请处理）"
    )
    want = (
        "LOOP 已完成\n"
        "交付 已完成\n"
        "成功\n"
        "查看详情：\n"
        "https://platform.example/#/runs/r\n"
        "（请处理）"
    )
    assert plain_notification_text(raw) == want


async def test_push_sends_action_card_only_when_the_bot_receives_clicks() -> None:
    for interaction in (False, True):
        async with push_fixture("feishu") as (svc, fake, bot):
            bot = await verify_target(svc, bot)
            bot.interaction_enabled = interaction
            await svc.store.notifications.save_notification_bot(bot, "")
            trials = fake.count()
            await put_push_run(svc, bot, "gate.waiting", "node.failed", "run.succeeded")
            await drain(svc)
            cards = 0
            for msg in fake.sent[trials:]:
                if msg.card is not None:
                    cards += 1
                    assert len(msg.card.actions) > 0
                    assert msg.card.delivery_id != ""
                    assert msg.text != ""
            want = 2 if interaction else 0
            assert cards == want