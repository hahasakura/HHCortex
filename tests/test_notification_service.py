"""Notification service tests."""

from __future__ import annotations

import datetime as dt

import pytest
from test_notification_support import (
    delete_deliveries_for_run,
    send_chat_posts,
    service_fixture,
    settle_pending,
    update_where,
    utcnow,
)

from hhcortex.botinteraction import ActionChatPost, WeComNodeQuestionRefPrefix
from hhcortex.botinteraction.clarify_card import BotSendRoutePushChat
from hhcortex.botinteraction.notification_delivery import bot_message_id
from hhcortex.domain import models
from hhcortex.domain.constants import BotReplied, BotReplyFailed, BotReplyUnknown
from hhcortex.notification import provider as notif_provider
from hhcortex.repo.bot_interactions import BotInteractionNotFoundError


def _waiting_delivery(items):
    return next(item for item in items if item.event_type == "waiting")


async def test_notification_send() -> None:
    async with service_fixture() as (svc, provider, bot, _run):
        ok, err = await svc.process_one(None)
        assert err is None
        assert ok
        assert provider.sent == 1
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        item = _waiting_delivery(items)
        assert item.status == "sent"
        assert "https://platform.example/#/runs/r" in provider.content


async def test_notification_resolved_gate_expires() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        run.nodes["n"].status = "succeeded"
        run.status = "succeeded"
        await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert provider.sent == 0
        assert _waiting_delivery(items).status == "expired"


async def test_notification_permission_requires_authorization() -> None:
    async with service_fixture() as (svc, provider, bot, _run):
        provider.err = notif_provider.failure(850003)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert provider.sent == 0
        assert _waiting_delivery(items).status == "awaiting_authorization"


async def test_notification_missing_target_is_unavailable() -> None:
    async with service_fixture() as (svc, provider, bot, _run):
        provider.chats = []
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert provider.sent == 0
        assert _waiting_delivery(items).status == "target_unavailable"


async def test_notification_disabled_bot_cancels_delivery() -> None:
    async with service_fixture() as (svc, provider, bot, _run):
        bot.enabled = False
        await svc.store.notifications.save_notification_bot(bot, "")
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert provider.sent == 0
        assert _waiting_delivery(items).status == "cancelled"


async def test_plaintext_credential() -> None:
    async with service_fixture() as (svc, _provider, bot, _run):
        secret = await svc.store.users.bot_credential(bot.id)
        assert secret == "temporary-secret"
        assert await svc._secret(bot) == secret


async def test_resolved_gate_during_session_refresh_is_not_sent() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        async def on_sessions() -> None:
            run.status = "succeeded"
            run.nodes["n"].status = "succeeded"
            await svc.store.runs.put_run(run)

        provider.on_sessions = on_sessions
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert provider.sent == 0
        assert _waiting_delivery(items).status == "expired"


@pytest.mark.parametrize("event", ["waiting", "succeeded", "failed"])
async def test_node_reminders_ignore_legacy_ai_and_completion(event: str) -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        binding = run.workflow_snapshot.nodes[0].notifications[0]
        binding.content_mode = "ai"
        binding.template = ""
        binding.events = [event]
        run.nodes["n"].output = (
            '报告\n```notification\n{"title":"自由标题","summary":"已有验证结果",'
            '"body":"模型编写的内容"}\n```'
        )
        run.events[0].type = {
            "waiting": "gate.waiting",
            "succeeded": "node.succeeded",
            "failed": "node.failed",
        }[event]
        run.status = {"waiting": "waiting", "succeeded": "succeeded", "failed": "failed"}[event]
        run.nodes["n"].status = {
            "waiting": "waiting_approval",
            "succeeded": "succeeded",
            "failed": "failed",
        }[event]
        run.id = "pure-ai-" + event
        await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        if event == "succeeded":
            assert provider.sent == 0
            assert items == []
            return
        item = next(it for it in items if it.event_type == event)
        assert provider.sent == 1
        assert item.status == "sent"
        assert item.content_source == "template"
        assert "模型编写" not in provider.content


async def test_legacy_waiting_policy_standardized_after_approval() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        run.id = "waiting-event"
        binding = run.workflow_snapshot.nodes[0].notifications[0]
        binding.waiting_policy = "event"
        binding.content_mode = "ai"
        binding.template = ""
        binding.events = ["waiting"]
        await svc.store.runs.put_run(run)
        run.status = "succeeded"
        run.nodes["n"].status = "succeeded"
        await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        await update_where(
            svc.store,
            "notification_deliveries",
            "run_id = :run_id AND event_type = :event_type",
            {"run_id": run.id, "event_type": "waiting_reminder"},
            next_attempt_at=utcnow() - dt.timedelta(seconds=1),
        )
        processed, err = await svc.process_one(None)
        assert err is None
        assert processed
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert provider.sent == 0
        assert len(items) == 2
        assert all(item.status == "expired" for item in items)


async def test_sop_completion_sends_once_after_all_node_events() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        calls: list[tuple[models.Run, str, str]] = []

        async def generate(_ctx, actual, model, prompt):
            calls.append((actual, model, prompt))
            return models.AINotificationContent(title="需求已完成", body="已实现功能，校验通过")

        svc.generate_report = generate
        run.id = "sop-report"
        run.workflow_snapshot.notifications = [
            models.NotificationBinding(
                bot_id=bot.id, scope="run", events=["succeeded"], content_mode="ai"
            )
        ]
        run.workflow_snapshot.nodes.append(
            models.WorkflowNode(id="script", name="脚本校验", type="script")
        )
        run.nodes["n"].status = "succeeded"
        run.nodes["n"].output = '```notification\n{"title":"开发完成","body":"已实现功能"}\n```'
        run.nodes["script"] = models.NodeRun(node_id="script", status="succeeded", output="校验通过")
        run.events = [
            models.RunEvent(id="node-done", node_id="n", type="node.succeeded", timestamp=utcnow())
        ]
        await svc.store.runs.put_run(run)
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert items == []
        run.status = "succeeded"
        run.events.append(
            models.RunEvent(id="sop-done", type="run.succeeded", timestamp=utcnow())
        )
        for _ in range(2):
            await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert len(calls) == 1
        actual, model, prompt = calls[0]
        assert actual.id == "sop-report"
        assert model == "default"
        assert "校验通过" in prompt
        assert len(items) == 1
        assert provider.sent == 1
        item = items[0]
        assert item.report_state == "generated"
        assert item.report_request == ""
        assert item.node_id == ""
        assert item.content_source == "ai"
        assert "已实现功能" in provider.content
        assert "校验通过" in provider.content


@pytest.mark.parametrize(
    ("kind", "event", "status", "trigger"),
    [
        ("agent", "gate.waiting", "waiting_approval", "waiting"),
        ("script", "node.failed", "failed", "failed"),
        ("approval", "gate.waiting", "waiting_approval", "waiting"),
    ],
)
async def test_unified_sop_bot_covers_nodes_without_bindings(
    kind: str, event: str, status: str, trigger: str
) -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        run.id = "unified-" + kind
        run.workflow_snapshot.notifications = [
            models.NotificationBinding(
                bot_id=bot.id,
                scope="run",
                events=["succeeded"],
                content_mode="ai",
                template="仅供完成汇报的自定义内容",
            )
        ]
        run.workflow_snapshot.nodes = [
            models.WorkflowNode(id="n", name="当前步骤", type=kind)
        ]
        run.nodes = {
            "n": models.NodeRun(node_id="n", status=status, attempt=1, error="测试原因")
        }
        run.events[0].type = event
        await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        item = next(it for it in items if it.event_type == trigger)
        assert provider.sent == 1
        assert item.bot_id == bot.id
        assert "仅供完成" not in provider.content
        assert "当前步骤" in provider.content


async def test_clearing_unified_bot_disables_all_notifications() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        run.id = "disabled-sop"
        run.workflow_snapshot.notifications = []
        run.workflow_snapshot.nodes[0].notifications = []
        run.events.append(
            models.RunEvent(id="done", type="run.succeeded", timestamp=utcnow())
        )
        await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert items == []
        assert provider.sent == 0


async def test_unified_sop_setup_failure_uses_standard_reminder() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        run.id = "setup-failure"
        run.status = "failed"
        run.workflow_snapshot.notifications = [
            models.NotificationBinding(
                bot_id=bot.id,
                scope="run",
                events=["succeeded"],
                template="完成汇报专用",
            )
        ]
        run.workflow_snapshot.nodes[0].notifications = []
        run.events = [
            models.RunEvent(
                id="failed", type="run.failed", message="沙箱启动失败", timestamp=utcnow()
            )
        ]
        await svc.store.runs.put_run(run)
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert len(items) == 1
        assert provider.sent == 1
        assert "沙箱启动失败" in provider.content
        assert "完成汇报专用" not in provider.content


async def test_wecom_origin_delivery_uses_live_connection() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        provider.err = Exception("context canceled")
        now = utcnow()
        item = models.NotificationDelivery(
            id="origin-done",
            project_id="p",
            bot_id=bot.id,
            run_id=run.id,
            event_type="succeeded",
            source_type="run",
            source_id=run.id,
            origin="chat",
            target_id="wr_group",
            target_type="group",
            content="### LOOP 已完成",
            status="pending",
            created_at=now,
            next_attempt_at=now,
        )
        await svc.store.notifications.create_notification_delivery(item)

        async def drain_once() -> None:
            for _ in range(10):
                processed, err = await svc.process_one(None)
                assert err is None
                if not processed:
                    return

        await drain_once()
        got = await svc.store.notifications.notification_delivery(item.id)
        assert got.status == "target_unavailable"
        assert "未开启对话" in got.last_error
        bot.interaction_enabled = True
        await svc.store.notifications.save_notification_bot(bot, "")
        await svc.store.notifications.retry_notification("p", item.id)
        async with send_chat_posts(svc, BotReplied):
            await drain_once()
        got = await svc.store.notifications.notification_delivery(item.id)
        assert got.status == "sent"
        assert provider.sent == 0
        rows = await svc.store.bot_interactions.bot_interaction_records(bot.id)
        post = next(
            row
            for row in rows
            if row.delivery_id == item.id and row.action == ActionChatPost
        )
        conv = await svc.store.bot_interactions.bot_conversation(post.conversation_id)
        assert post.action == ActionChatPost
        assert post.delivery_id == item.id
        assert post.send_route == BotSendRoutePushChat
        assert conv.chat_type == "group"
        assert conv.chat_id == "wr_group"
        assert "LOOP 已完成" in post.content


async def test_wecom_origin_delivery_follows_send_result() -> None:
    async with service_fixture() as (svc, _provider, bot, run):
        bot.interaction_enabled = True
        await svc.store.notifications.save_notification_bot(bot, "")
        await settle_pending(svc)
        now = utcnow()
        item = models.NotificationDelivery(
            id="origin-done",
            project_id="p",
            bot_id=bot.id,
            run_id=run.id,
            event_type="succeeded",
            source_type="run",
            source_id=run.id,
            origin="chat",
            target_id="wr_group",
            target_type="group",
            content="### LOOP 已完成",
            status="pending",
            created_at=now,
            next_attempt_at=now,
        )
        await svc.store.notifications.create_notification_delivery(item)

        async def process_chat(status: str):
            async with send_chat_posts(svc, status):
                ok, err = await svc.process_one(None)
                assert err is None
                assert ok
            return await svc.store.notifications.notification_delivery(item.id)

        got = await process_chat(BotReplyFailed)
        assert got.status == "pending"
        assert "发送失败" in got.last_error
        await update_where(
            svc.store,
            "notification_deliveries",
            "id = :id",
            {"id": item.id},
            next_attempt_at=utcnow() - dt.timedelta(seconds=1),
        )
        got = await process_chat(BotReplyUnknown)
        assert got.status == "send_unknown"
        await svc.store.notifications.retry_notification(item.project_id, item.id)
        got = await process_chat(BotReplied)
        assert got.status == "sent"
        assert got.delivery_generation == 1
        original = await svc.store.bot_interactions.bot_interaction(
            bot_message_id(bot.id, "chat-post:" + item.id)
        )
        assert original.status == BotReplyUnknown


async def test_wecom_private_origin_rechecks_sender() -> None:
    async with service_fixture() as (svc, _provider, bot, run):
        bot.interaction_enabled = True
        await svc.store.notifications.save_notification_bot(bot, "")
        await settle_pending(svc)
        await svc.store.users.put_user(models.User(id=1, login_name="owner"))
        await svc.store.users.put_user(models.User(id=7, login_name="dev"))
        await svc.store.projects.put_project(
            models.Project(
                id="p",
                owner_id=1,
                members=[models.ProjectMember(user_id=7, role="member")],
            )
        )
        now = utcnow()
        token = await svc.store.users.new_bot_binding_challenge(bot, "zhangsan", now, True)
        code = await svc.store.users.claim_bot_binding_challenge(token, 7, now)
        await svc.store.users.confirm_bot_user_binding(bot, "zhangsan", code, now)

        async def deliver(item_id: str):
            item = models.NotificationDelivery(
                id=item_id,
                project_id="p",
                bot_id=bot.id,
                run_id=run.id,
                event_type="succeeded",
                source_type="run",
                source_id=run.id,
                origin="chat",
                target_id="zhangsan",
                target_type="single",
                content="### LOOP 已完成",
                status="pending",
                created_at=now,
                next_attempt_at=now,
            )
            await svc.store.notifications.create_notification_delivery(item)
            async with send_chat_posts(svc, BotReplied):
                ok, err = await svc.process_one(None)
                assert err is None
                assert ok
            return await svc.store.notifications.notification_delivery(item_id)

        got = await deliver("member")
        assert got.status == "sent"
        project = await svc.store.projects.project("p")
        project.members = []
        await svc.store.projects.put_project(project)
        got = await deliver("removed")
        assert got.status == "target_unavailable"
        assert "没有该项目的权限" in got.last_error
        with pytest.raises(BotInteractionNotFoundError):
            await svc.store.bot_interactions.bot_interaction(
                bot_message_id(bot.id, "chat-post:removed")
            )


async def test_wecom_node_question_is_sent_as_text() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        bot.interaction_enabled = True
        await svc.store.notifications.save_notification_bot(bot, "")
        run.nodes["n"].activity = "等待人工确认"
        run.nodes["n"].gate_result = models.GateResult(
            decision="human",
            reason="缺登录方式",
            action_required="登录要不要支持邮箱？",
        )
        run.events = []
        await svc.store.runs.put_run(run)
        ok, err = await svc.process_one(None)
        assert err is None
        assert ok
        assert provider.sent == 1
        assert "问题：登录要不要支持邮箱？" in provider.content
        assert "回答方式：@我 发送「回答：你的答案」，或引用本条消息回复" in provider.content
        items = await svc.store.notifications.notification_deliveries("p")
        waiting = _waiting_delivery(items)
        assert provider.content.startswith(WeComNodeQuestionRefPrefix + waiting.id + "\n")
        with pytest.raises(BotInteractionNotFoundError):
            await svc.store.bot_interactions.bot_interaction(
                bot_message_id(bot.id, "notification:" + waiting.id)
            )

        now = utcnow()
        origin = models.NotificationDelivery(
            id="origin-q",
            project_id="p",
            bot_id=bot.id,
            run_id=run.id,
            node_id="n",
            attempt=1,
            event_type="waiting",
            source_type="run",
            source_id=run.id,
            origin="chat",
            target_id="wr_group",
            target_type="group",
            content="### 节点需要补充信息\n节点：开发",
            status="pending",
            created_at=now,
            next_attempt_at=now,
        )
        await svc.store.notifications.create_notification_delivery(origin)
        async with send_chat_posts(svc, BotReplied):
            ok, err = await svc.process_one(None)
            assert err is None
            assert ok
        post = await svc.store.bot_interactions.bot_interaction(
            bot_message_id(bot.id, "chat-post:" + origin.id)
        )
        assert post.action == ActionChatPost
        assert post.content.startswith(WeComNodeQuestionRefPrefix + origin.id + "\n")
        assert "问题：登录要不要支持邮箱？" in post.content