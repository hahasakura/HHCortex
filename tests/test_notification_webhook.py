"""Notification webhook tests."""

from __future__ import annotations

import pytest
from test_notification_support import (
    deliveries,
    drain,
    empty_mentions,
    put_push_run,
    utcnow,
    webhook_fixture,
)

from hhcortex.botinteraction.channel import Rejected, SendResult
from hhcortex.domain import models
from hhcortex.domain.user import DomainError
from hhcortex.notification import service as notif_service
from hhcortex.notification.push import PushTargetError


async def test_webhook_delivers_markdown_and_reminds_nobody_unless_asked() -> None:
    async with webhook_fixture() as (svc, fake, bot):
        assert bot.tenant_state == ""
        assert bot.target is not None
        assert bot.target.id == "webhook"
        targets = await svc.sessions(None, bot)
        assert len(targets) == 1
        assert targets[0].type == "group"
        await put_push_run(svc, bot, "run.succeeded", "node.failed")
        await drain(svc)
        got = await deliveries(svc)
        for ev in ("succeeded", "failed"):
            assert got[ev].status == "sent", ev
        assert len(fake.sent) == 2
        for msg in fake.sent:
            failed = msg.interaction_id == got["failed"].id
            assert msg.chat_type == "group"
            assert msg.card is None
            assert msg.markdown != ""
            if failed:
                assert msg.markdown.startswith("### ")
                assert not msg.text.startswith("#")
            assert empty_mentions(msg.mentions)


async def test_webhook_notification_chooses_its_own_members() -> None:
    async with webhook_fixture() as (svc, fake, bot):
        run = models.Run(
            id="r",
            execution_context=models.TelemetryContext(project_id="p"),
            status="succeeded",
            nodes={"a": models.NodeRun(node_id="a", status="failed", attempt=1)},
        )
        run.workflow_snapshot.name = "交付"
        run.workflow_snapshot.nodes = [
            models.WorkflowNode(id="a", name="节点a", type="agent")
        ]
        run.workflow_snapshot.notifications = [
            models.NotificationBinding(
                bot_id=bot.id,
                scope="run",
                events=["succeeded", "failed"],
                mentions=models.BotMentions(
                    user_ids=[" lisi ", "lisi"], mobiles=["138-0000-0000"]
                ),
            )
        ]
        now = utcnow()
        run.events = [
            models.RunEvent(id="ea", node_id="a", type="node.failed", timestamp=now),
            models.RunEvent(id="eb", type="run.succeeded", timestamp=now),
        ]
        await svc.store.runs.put_run(run)
        await drain(svc)
        got = await deliveries(svc)
        assert got["succeeded"].status == "sent"
        assert got["failed"].status == "sent"
        assert len(fake.sent) == 2
        for msg in fake.sent:
            assert msg.mentions.user_ids == ["lisi"]
            assert msg.mentions.mobiles == ["13800000000"]

        other = models.NotificationBot(
            id="cfg-feishu",
            project_id="p",
            owner_id=42,
            name="飞书",
            channel="feishu",
            bot_id="cli_x",
            enabled=True,
            target=models.BotChat(id="oc_1", type="group"),
        )
        await svc.store.notifications.save_notification_bot(other, "secret")
        reminder = [
            models.NotificationBinding(
                bot_id=other.id,
                events=["failed"],
                mentions=models.BotMentions(user_ids=["lisi"]),
            )
        ]
        with pytest.raises(ValueError) as caught:
            await svc.store.notifications.validate_notification_bindings(
                "p", reminder, True
            )
        assert "企业微信群机器人" in str(caught.value)
        reminder[0].bot_id = bot.id
        await svc.store.notifications.validate_notification_bindings("p", reminder, True)
        reminder[0].mentions = models.BotMentions(user_ids=["bad id"])
        with pytest.raises(DomainError):
            await svc.store.notifications.validate_notification_bindings(
                "p", reminder, True
            )


async def test_webhook_test_message() -> None:
    async with webhook_fixture() as (svc, fake, bot):
        target = await svc.send_webhook_test(None, bot)
        assert target.id == "webhook"
        msg = fake.sent[0]
        assert empty_mentions(msg.mentions)
        assert msg.markdown.startswith("### 平台通知测试")
        items = await svc.store.notifications.notification_deliveries("p")
        assert len(items) == 1
        assert items[0].event_type == "test"
        assert items[0].status == "sent"
        fake.results = [
            SendResult(
                outcome=Rejected,
                code="credential_invalid",
                safe_detail="Webhook 地址无效",
            )
        ]
        with pytest.raises(PushTargetError) as caught:
            await svc.send_webhook_test(None, bot)
        assert str(caught.value) == "Webhook 地址无效"
        bot.enabled = False
        with pytest.raises(notif_service.NotificationError):
            await svc.send_webhook_test(None, bot)