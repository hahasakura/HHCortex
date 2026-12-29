"""Notification waiting and reminder tests."""

from __future__ import annotations

import datetime as dt

from test_notification_support import (
    delete_deliveries_for_run,
    service_fixture,
    update_where,
    utcnow,
)

from hhcortex.domain import models


async def test_approval_reminder_after_one_hour() -> None:
    for outcome in (
        "waiting",
        "approved",
        "new attempt",
        "paused",
        "cancel requested",
        "target changed",
    ):
        async with service_fixture() as (svc, provider, bot, run):
            processed, err = await svc.process_one(None)
            assert processed and err is None and provider.sent == 1
            processed, err = await svc.process_one(None)
            assert not processed and err is None
            items = await svc.store.notifications.notification_deliveries("p")
            reminder = next(
                item for item in items if item.event_type == "waiting_reminder"
            )
            want_due = run.events[0].timestamp + dt.timedelta(hours=1)
            assert reminder.next_attempt_at == want_due
            assert reminder.attempts == 0

            if outcome == "approved":
                run.nodes["n"].status = "succeeded"
            elif outcome == "new attempt":
                run.nodes["n"].attempt += 1
            elif outcome == "paused":
                await svc.store.runs.request_run_pause(run.id)
            elif outcome == "cancel requested":
                await svc.store.runs.request_run_cancel(run.id)
            elif outcome == "target changed":
                bot.target = models.BotChat(
                    id="another-chat", name="新研发群", type="group"
                )
                await svc.store.notifications.save_notification_bot(bot, "")
            await svc.store.runs.put_run(run)
            await update_where(
                svc.store,
                "notification_deliveries",
                "id = :id",
                {"id": reminder.id},
                next_attempt_at=utcnow() - dt.timedelta(seconds=1),
            )
            processed, err = await svc.process_one(None)
            assert processed and err is None
            got = await svc.store.notifications.notification_delivery(reminder.id)
            if outcome == "waiting":
                assert got.status == "sent"
                assert provider.sent == 2
                assert "至少 1 小时" in provider.content
                assert "https://platform.example/#/runs/r" in provider.content
            elif outcome == "target changed":
                assert got.status == "target_unavailable"
                assert provider.sent == 1
            else:
                assert got.status == "expired", outcome
                assert provider.sent == 1


async def test_legacy_event_policy_waiting_reminder_marks_ended_wait() -> None:
    ended_note = "当前该次等待已结束"

    for resolve in (False, True):
        async with service_fixture() as (svc, provider, bot, run):
            await delete_deliveries_for_run(svc.store, run.id)
            if resolve:
                run.status = "succeeded"
                run.nodes["n"].status = "succeeded"
                await svc.store.runs.put_run(run)
                await delete_deliveries_for_run(svc.store, run.id)
            now = utcnow()
            legacy = models.NotificationDelivery(
                id="legacy-event",
                project_id=bot.project_id,
                bot_id=bot.id,
                run_id=run.id,
                node_id="n",
                source_type="run",
                source_id=run.id,
                event_type="waiting",
                waiting_policy="event",
                target_id="chat",
                target_type="group",
                target_name="研发群",
                content_source="template",
                content="节点进入等待",
                status="pending",
                attempt=1,
                created_at=now,
                next_attempt_at=now,
            )
            await svc.store.notifications.create_notification_delivery(legacy)
            _processed, err = await svc.process_one(None)
            assert err is None
            items = await svc.store.notifications.notification_deliveries(
                bot.project_id
            )
            assert provider.sent == 1
            assert len(items) == 1
            assert items[0].status == "sent"
            assert (ended_note in provider.content) is resolve