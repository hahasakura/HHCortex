"""Notification report tests."""

from __future__ import annotations

from test_notification_support import (
    delete_deliveries_for_run,
    force_due,
    service_fixture,
    utcnow,
)

from hhcortex.domain import models
from hhcortex.domain.constants import DefaultNotificationReportModel


async def test_independent_report_frozen_across_send_retries() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        bot.model = "gpt-6.1-sol"
        await svc.store.notifications.save_notification_bot(bot, "")
        run.workflow_snapshot.notifications = [
            models.NotificationBinding(
                bot_id=bot.id,
                scope="run",
                events=["succeeded"],
                content_mode="ai",
                template="需求完成\n{{ai.body}}",
            )
        ]
        run.status = "succeeded"
        run.nodes["n"].status = "succeeded"
        run.nodes["n"].output = "最终验证通过"
        run.artifacts = [
            models.Artifact(
                id="old",
                name="验证报告",
                attempt=1,
                content="旧尝试发现错误",
            ),
            models.Artifact(
                id="final",
                name="验证报告",
                attempt=2,
                content="最新验证无错误",
            ),
        ]
        run.events.append(
            models.RunEvent(id="complete", type="run.succeeded", timestamp=utcnow())
        )
        await svc.store.runs.put_run(run)
        bot.model = DefaultNotificationReportModel
        await svc.store.notifications.save_notification_bot(bot, "")

        calls = 0

        async def generate(_ctx, actual, model, prompt):
            nonlocal calls
            calls += 1
            assert model == "gpt-6.1-sol"
            assert actual.id == run.id
            assert "旧尝试发现错误" in prompt
            assert "最新验证无错误" in prompt
            assert "最终验证通过" in prompt
            return models.AINotificationContent(
                title="整体成果", body="需求已实现，最终验证通过。"
            )

        svc.generate_report = generate
        provider.err = Exception("send unavailable")
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert len(items) == 1
        assert items[0].report_state == "generated"
        assert items[0].report_request == ""
        assert items[0].status == "pending"
        stale = items[0]
        stale.lease_token = "stale"
        stale.content = "wrong"
        assert await svc.store.notifications.freeze_notification_report(stale) is False
        await force_due(svc, items[0].id)
        provider.err = None
        _processed, err = await svc.process_one(None)
        assert err is None
        assert calls == 1
        assert provider.sent == 1
        assert "需求已实现，最终验证通过。" in provider.content
        assert "旧尝试" not in provider.content


async def test_independent_report_failure_uses_standard_message() -> None:
    async with service_fixture() as (svc, provider, bot, run):
        await delete_deliveries_for_run(svc.store, run.id)
        run.workflow_snapshot.notifications = [
            models.NotificationBinding(
                bot_id=bot.id,
                scope="run",
                events=["succeeded"],
                content_mode="ai",
            )
        ]
        run.status = "succeeded"
        run.nodes["n"].status = "succeeded"
        run.nodes["n"].output = "不应当作整体报告发送的节点输出"
        run.events.append(
            models.RunEvent(id="complete", type="run.succeeded", timestamp=utcnow())
        )
        await svc.store.runs.put_run(run)

        async def generate(_ctx, _run, _model, _prompt):
            raise RuntimeError("missing key")

        svc.generate_report = generate
        _processed, err = await svc.process_one(None)
        assert err is None
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        assert len(items) == 1
        assert items[0].report_state == "fallback"
        assert items[0].report_error != ""
        assert provider.sent == 1
        assert "LOOP" in provider.content
        assert "节点输出" not in provider.content