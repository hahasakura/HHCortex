"""Notification repository, task and event-selection tests."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo import bot_interactions as bi
from hhcortex.repo import notifications as nt
from hhcortex.repo._db import time_ptr, utc_now
from hhcortex.repo.opentest import test_credential_keyring as _test_credential_keyring


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


def _ensure_keyring(store: repo.MysqlStore) -> None:
    if getattr(store, "credential_keyring", None) is None:
        store.set_credential_keyring(_test_credential_keyring())


@pytest.fixture
async def sqlite_store() -> repo.MysqlStore:
    st = await repo.open_test()
    try:
        yield st
    finally:
        await st.close()


@pytest.fixture
async def mysql_store() -> repo.MysqlStore:
    st = await repo.open_store(_dsn())
    _ensure_keyring(st)
    try:
        yield st
    finally:
        await st.close()


def _build(store: repo.MysqlStore) -> nt.NotificationsRepo:
    interactions = bi.BotInteractionsRepo(store.engine)
    return nt.NotificationsRepo(
        store.engine,
        users=store.users,
        projects=store.projects,
        issues=store.issues,
        interactions=interactions,
    )


async def _exec(store: repo.MysqlStore, sql: str, **params: object) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text(sql), params)


async def _cleanup(store: repo.MysqlStore, project_id: str, bot_id: str) -> None:
    async with store.engine.begin() as conn:
        for table, column, value in (
            ("notification_deliveries", "project_id", project_id),
            ("bot_chat_origins", "project_id", project_id),
            ("bot_interactions", "project_id", project_id),
            ("bot_user_bindings", "config_id", bot_id),
            ("bot_binding_challenges", "config_id", bot_id),
            ("user_bot_credentials", "bot_id", bot_id),
            ("notification_bots", "id", bot_id),
        ):
            await conn.execute(
                text(f"DELETE FROM {table} WHERE {column} = :value"),
                {"value": value},
            )


async def notification_fixture(
    store: repo.MysqlStore, notifications: nt.NotificationsRepo, suffix: str
) -> tuple[models.NotificationBot, models.Run]:
    _ensure_keyring(store)
    bot = models.NotificationBot(
        id=f"bot-{suffix}",
        project_id=f"project-{suffix}",
        name="通知 Bot",
        bot_id=f"wecom-test-{suffix}",
        enabled=True,
        secret_configured=True,
        target=models.BotChat(id="chat-test", name="研发群", type="group"),
    )
    await store.projects.put_project(
        models.Project(id=bot.project_id, name="研发项目")
    )
    await notifications.save_notification_bot(bot, "ciphertext-not-a-real-secret")
    node = models.WorkflowNode(
        id="agent",
        name="工程师",
        type="agent",
        notifications=[
            models.NotificationBinding(
                bot_id=bot.id, events=["succeeded", "failed", "waiting"]
            )
        ],
    )
    run = models.Run(
        id=f"run-{suffix}",
        workflow_id=f"wf-{suffix}",
        status="running",
        execution_context=models.TelemetryContext(project_id=bot.project_id),
        workflow_snapshot=models.WorkflowDefinition(
            id=f"wf-{suffix}",
            project_id=bot.project_id,
            name="交付流程",
            nodes=[node],
        ),
        nodes={
            "agent": models.NodeRun(node_id="agent", status="succeeded", attempt=1)
        },
        events=[
            models.RunEvent(
                id=f"event-{suffix}",
                node_id="agent",
                type="node.failed",
                timestamp=utc_now(),
            )
        ],
    )
    return bot, run


async def _enqueue(
    store: repo.MysqlStore,
    notifications: nt.NotificationsRepo,
    run: models.Run,
    event: models.RunEvent | None = None,
    seq: int = 0,
) -> None:
    event = event if event is not None else run.events[0]
    async with store.engine.begin() as conn:
        await notifications.enqueue_run_notifications(conn, run, event, seq)


async def test_notification_outbox_atomic_and_idempotent(sqlite_store: repo.MysqlStore) -> None:
    notifications = _build(sqlite_store)
    bot, run = await notification_fixture(sqlite_store, notifications, "atomic")
    # An invalid persisted Bot forces enqueue failure, rolling back the write.
    await _exec(
        sqlite_store,
        "UPDATE notification_bots SET payload = :payload WHERE id = :id",
        payload="not-json",
        id=bot.id,
    )
    with pytest.raises(ValueError):
        await _enqueue(sqlite_store, notifications, run)
    assert await notifications.notification_deliveries(bot.project_id) == []
    with pytest.raises(ValueError):
        await notifications.save_notification_bot(bot, "")
    await _exec(sqlite_store, "DELETE FROM notification_bots WHERE id = :id", id=bot.id)
    await notifications.save_notification_bot(bot, "")
    for _ in range(2):
        await _enqueue(sqlite_store, notifications, run)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1
    # Cross-project references in a snapshot must never enqueue messages.
    other = copy.deepcopy(run)
    other.id = f"other-run-{repo.rand_text()}"
    other.execution_context.project_id = "another-project"
    await _enqueue(sqlite_store, notifications, other)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1
    # A stale lease owner cannot complete a reclaimed job.
    first = await notifications.claim_notification(
        utc_now() + dt.timedelta(seconds=1), "owner-1"
    )
    assert first is not None
    blocked = await notifications.claim_notification(
        utc_now() + dt.timedelta(seconds=1), "owner-2"
    )
    assert blocked is None
    await _exec(
        sqlite_store,
        "UPDATE notification_deliveries SET lease_until = :until WHERE id = :id",
        until=time_ptr(utc_now() - dt.timedelta(minutes=1)),
        id=first.id,
    )
    second = await notifications.claim_notification(utc_now(), "owner-2")
    assert second is not None
    await notifications.finish_notification(first, "sent", "", utc_now())
    items = await notifications.notification_deliveries(bot.project_id)
    assert items[0].status == "sending"
    await notifications.finish_notification(second, "sent", "", utc_now())
    items = await notifications.notification_deliveries(bot.project_id)
    assert items[0].status == "sent"


async def test_approval_reminder_deduplicates_origin_matching_workflow_binding(
    sqlite_store: repo.MysqlStore,
) -> None:
    notifications = _build(sqlite_store)
    bot, run = await notification_fixture(sqlite_store, notifications, "shared-recipient")
    run.status = "waiting"
    run.nodes["agent"].status = "waiting_approval"
    run.events[0].type = "gate.waiting"
    origin_id = nt.hex_sha256("run\x00" + run.id)
    async with sqlite_store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_chat_origins (id, config_id, project_id, conversation_id, "
                "chat_type, chat_id, sender_id, user_id, issue_id, run_id, created_at) "
                "VALUES (:id, :config, :project, 'conv', :chat_type, :chat_id, 'sender', "
                "0, '', :run_id, :now)"
            ),
            {
                "id": origin_id,
                "config": bot.id,
                "project": bot.project_id,
                "chat_type": bot.target.type,
                "chat_id": bot.target.id,
                "run_id": run.id,
                "now": time_ptr(utc_now()),
            },
        )
    await _enqueue(sqlite_store, notifications, run, run.events[0], 0)
    follow_up = models.RunEvent(
        id="again",
        node_id="agent",
        type="approval.waiting",
        timestamp=run.events[0].timestamp + dt.timedelta(seconds=1),
    )
    run.events.append(follow_up)
    await _enqueue(sqlite_store, notifications, run, follow_up, 1)
    items = await notifications.notification_deliveries(bot.project_id)
    immediate = [item for item in items if item.event_type == "waiting"]
    reminders = [
        item
        for item in items
        if item.event_type == constants.NotificationEventWaitingReminder
    ]
    assert len(immediate) == 2 and len(reminders) == 1


async def test_notification_enqueue_rollback(sqlite_store: repo.MysqlStore) -> None:
    notifications = _build(sqlite_store)
    bot, run = await notification_fixture(sqlite_store, notifications, "rollback")
    with pytest.raises(RuntimeError):
        async with sqlite_store.engine.begin() as conn:
            await notifications.enqueue_run_notifications(conn, run, run.events[0], 0)
            raise RuntimeError("abort")
    assert await notifications.notification_deliveries(bot.project_id) == []


@pytest.mark.parametrize(
    ("kind", "trigger"),
    [
        ("agent.turns.declined", "failed"),
        ("agent.turns.exhausted", "waiting"),
        ("agent.loop.exhausted", "waiting"),
        ("node.paused", "waiting"),
    ],
)
async def test_notification_human_decision_events(
    sqlite_store: repo.MysqlStore, kind: str, trigger: str
) -> None:
    notifications = _build(sqlite_store)
    bot, run = await notification_fixture(sqlite_store, notifications, repo.rand_text())
    run.events[0].type = kind
    await _enqueue(sqlite_store, notifications, run)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1 and items[0].event_type == trigger


async def test_disabled_bot_does_not_prevent_editing_its_workflow(
    sqlite_store: repo.MysqlStore,
) -> None:
    notifications = _build(sqlite_store)
    bot, run = await notification_fixture(sqlite_store, notifications, "disabled-flow")
    bot.enabled = False
    await notifications.save_notification_bot(bot, "")
    bindings = run.workflow_snapshot.nodes[0].notifications
    await notifications.validate_notification_bindings(bot.project_id, bindings, False)
    await _enqueue(sqlite_store, notifications, run)
    assert await notifications.notification_deliveries(bot.project_id) == []


def test_node_reminders_use_the_node_members_or_the_loop_members() -> None:
    loop = [
        models.NotificationBinding(
            bot_id="bot-sop",
            events=["succeeded"],
            scope="run",
            mentions=models.BotMentions(user_ids=["zhangsan"]),
        )
    ]
    review = models.WorkflowNode(
        id="review",
        type="agent",
        notification_mentions=models.BotMentions(
            user_ids=["lisi"], mobiles=["13800000000"]
        ),
    )
    build = models.WorkflowNode(id="build", type="agent")
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            notifications=loop, nodes=[review, build]
        )
    )

    got = nt.run_notification_bindings(run, review, "")
    assert len(got) == 1 and got[0].mentions is not None
    assert got[0].mentions.user_ids == ["lisi"]
    assert got[0].mentions.mobiles == ["13800000000"]
    got = nt.run_notification_bindings(run, build, "")
    assert len(got) == 1 and got[0].mentions is not None
    assert got[0].mentions.user_ids == ["zhangsan"]
    synthetic = models.WorkflowNode(
        type="agent", notifications=nt.workflow_notifications(run.workflow_snapshot)
    )
    got = nt.run_notification_bindings(run, synthetic, "succeeded")
    assert len(got) == 1 and got[0].mentions is not None
    assert got[0].mentions.user_ids == ["zhangsan"]
    assert loop[0].mentions.user_ids == ["zhangsan"]


def test_run_notification_bindings() -> None:
    sop_bindings = [
        models.NotificationBinding(
            bot_id="bot-sop", events=["succeeded", "failed"], scope="run"
        )
    ]
    run = models.Run(
        workflow_snapshot=models.WorkflowDefinition(
            notifications=sop_bindings,
            nodes=[models.WorkflowNode(id="agent", type="agent")],
        )
    )
    sop_node = models.WorkflowNode(type="agent", notifications=sop_bindings)
    node_failed = [models.RunEvent(node_id="agent", type="node.failed")]

    got = nt.run_notification_bindings(
        run, models.WorkflowNode(id="agent"), "failed"
    )
    assert len(got) == 1
    assert got[0].bot_id == "bot-sop" and got[0].scope == "node"
    assert got[0].events == ["waiting", "failed"]
    got = nt.run_notification_bindings(run, sop_node, "succeeded")
    assert got == sop_bindings
    run.events = node_failed
    got = nt.run_notification_bindings(run, sop_node, "failed")
    assert got == sop_bindings
    run.events = []
    got = nt.run_notification_bindings(run, sop_node, "failed")
    assert len(got) == 1
    assert got[0].bot_id == "bot-sop" and got[0].scope == "run"
    assert got[0].events == ["failed"]
    assert got[0].waiting_policy == "actionable"
    assert sop_bindings[0].events == ["succeeded", "failed"]


def test_run_has_node_failure_event() -> None:
    cases = [
        ("empty", [], False),
        ("run-level failure", [models.RunEvent(type="node.failed")], False),
        ("node success", [models.RunEvent(node_id="agent", type="node.succeeded")], False),
        (
            "node failure",
            [
                models.RunEvent(node_id="agent", type="node.succeeded"),
                models.RunEvent(node_id="agent", type="node.failed"),
            ],
            True,
        ),
        ("declined turns", [models.RunEvent(node_id="agent", type="agent.turns.declined")], True),
    ]
    for name, events, want in cases:
        assert nt.run_has_node_failure_event(events) == want, name


@pytest.mark.parametrize(
    ("events", "event", "want"),
    [
        (["succeeded", "failed"], "failed", True),
        (["succeeded"], "waiting", False),
        ([], "succeeded", False),
        (["succeeded"], "", False),
        (["Succeeded"], "succeeded", False),
    ],
)
def test_notification_event_selected(events: list[str], event: str, want: bool) -> None:
    binding = models.NotificationBinding(events=events)
    assert nt.notification_event_selected(binding, event) == want


async def test_scheduled_ai_notifications_freeze_content_and_config(
    sqlite_store: repo.MysqlStore,
) -> None:
    notifications = _build(sqlite_store)
    bot, _ = await notification_fixture(
        sqlite_store, notifications, "job-" + repo.rand_text()
    )
    bindings = [
        models.NotificationBinding(
            bot_id=bot.id,
            events=["succeeded", "failed"],
            template="{{task.name}}：{{ai.summary}}",
            ai_instruction="总结结果",
        )
    ]
    frozen = copy.deepcopy(bindings)
    at = utc_now().replace(microsecond=0)
    report = (
        '报告\n```notification\n'
        '{"summary":"今天交付了三项需求","body":"日报正文"}\n```'
    )

    async def put(trigger: str, message: str, timestamp: dt.datetime, current: list) -> None:
        async with sqlite_store.engine.begin() as conn:
            await notifications.enqueue_task_notifications(
                conn,
                "schedule_job",
                "job-sqlite",
                bot.project_id,
                "每日汇总",
                trigger,
                timestamp,
                current,
                message,
                "",
                "zh",
            )

    # Editing the task while it runs must not rewrite this occurrence.
    bindings[0].template = "下次运行的模板"
    await put("succeeded", report, at, frozen)
    await put("succeeded", report, at, frozen)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1
    item = items[0]
    assert item.source_type == "schedule_job"
    assert item.content == "每日汇总：今天交付了三项需求"
    assert item.content_source == "ai"
    # The edited template for the next run does not produce a new content.
    await put("succeeded", report, at, bindings)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1 and items[0].content == "每日汇总：今天交付了三项需求"
    # Deleting a bound Bot mid-run does not prevent recording completion.
    await notifications.delete_notification_bot(bot.id)
    await put("failed", "测试失败", at + dt.timedelta(minutes=1), bindings)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1


async def test_private_assistant_task_notification_results(
    sqlite_store: repo.MysqlStore,
) -> None:
    notifications = _build(sqlite_store)
    bot, _ = await notification_fixture(
        sqlite_store, notifications, "private-task-" + repo.rand_text()
    )
    bindings = [
        models.NotificationBinding(
            bot_id=bot.id,
            events=["succeeded", "failed"],
            template="{{task.name}} · {{ai.summary}}",
        )
    ]
    at = utc_now().replace(microsecond=0)

    async def put(result: str) -> None:
        async with sqlite_store.engine.begin() as conn:
            await notifications.enqueue_task_notifications(
                conn,
                "assistant_task",
                "personal-summary",
                bot.project_id,
                "巡检",
                "succeeded",
                at,
                bindings,
                result,
                "",
                "zh",
            )

    await put("完整的执行结果，比列表摘要更长")
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1
    assert items[0].source_type == "assistant_task"
    assert items[0].content == "巡检 · 完整的执行结果，比列表摘要更长"
    await put("完整的执行结果，比列表摘要更长")
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1


async def test_workflow_scope_and_issue_title(sqlite_store: repo.MysqlStore) -> None:
    notifications = _build(sqlite_store)
    suffix = repo.rand_text()
    bot, run = await notification_fixture(sqlite_store, notifications, "scope-" + suffix)
    issue_id = f"demand-{suffix}"
    await sqlite_store.issues.put_issue(
        models.Issue(
            id=issue_id,
            project_id=bot.project_id,
            title="登录优化",
            status="in_progress",
        )
    )
    run.execution_context.issue_id = issue_id
    run.events[0].type = "node.succeeded"
    binding = run.workflow_snapshot.nodes[0].notifications[0]
    binding.scope = "run"
    binding.events = ["succeeded"]
    binding.template = "需求 {{issue.title}} 的流程已完成"
    await _enqueue(sqlite_store, notifications, run, run.events[0], 0)
    items = await notifications.notification_deliveries(bot.project_id)
    assert items == []
    run.status = "succeeded"
    finish = models.RunEvent(id="finish", type="run.succeeded", timestamp=utc_now())
    run.events.append(finish)
    await _enqueue(sqlite_store, notifications, run, finish, 1)
    items = await notifications.notification_deliveries(bot.project_id)
    assert len(items) == 1
    assert items[0].node_id == "" and items[0].content == "需求 登录优化 的流程已完成"


async def test_validate_notification_bindings(sqlite_store: repo.MysqlStore) -> None:
    notifications = _build(sqlite_store)
    suffix = repo.rand_text()
    bot, _ = await notification_fixture(
        sqlite_store, notifications, "validate-" + suffix
    )
    ok_binding = models.NotificationBinding(
        bot_id=bot.id, events=["succeeded", "failed"]
    )
    await notifications.validate_notification_bindings(bot.project_id, [ok_binding], False)
    await notifications.validate_notification_bindings(bot.project_id, [ok_binding], True)
    too_many = [
        models.NotificationBinding(bot_id=bot.id, events=["succeeded"]) for _ in range(4)
    ]
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, too_many, False)
    assert str(exc.value) == "最多配置 3 个通知 Bot"
    empty = models.NotificationBinding(bot_id="", events=["succeeded"])
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, [empty], False)
    assert str(exc.value) == "通知 Bot 不能为空或重复"
    dup = models.NotificationBinding(bot_id=bot.id, events=["succeeded"])
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, [dup, dup], False)
    assert str(exc.value) == "通知 Bot 不能为空或重复"
    run_scope = models.NotificationBinding(
        bot_id=bot.id, events=["succeeded"], scope="run"
    )
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, [run_scope], True)
    assert str(exc.value) == "定时任务通知仅支持成功或失败"
    waiting = models.NotificationBinding(bot_id=bot.id, events=["waiting"])
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, [waiting], True)
    assert str(exc.value) == "定时任务通知仅支持成功或失败"
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings("foreign-project", [ok_binding], False)
    assert str(exc.value) == "通知 Bot 不属于当前项目"
    missing = models.NotificationBinding(
        bot_id=f"missing-{suffix}", events=["succeeded"]
    )
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, [missing], False)
    assert str(exc.value) == "通知 Bot 不属于当前项目"
    no_target = models.NotificationBot(
        id=f"no-target-{suffix}",
        project_id=bot.project_id,
        name="无目标",
        bot_id=f"wecom-no-target-{suffix}",
        enabled=True,
    )
    await notifications.save_notification_bot(no_target, "")
    no_target_binding = models.NotificationBinding(
        bot_id=no_target.id, events=["succeeded"]
    )
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(
            bot.project_id, [no_target_binding], False
        )
    assert str(exc.value) == "请先为通知 Bot 绑定接收会话"
    mentioned = models.NotificationBinding(
        bot_id=bot.id,
        events=["succeeded"],
        mentions=models.BotMentions(user_ids=["zhangsan"]),
    )
    with pytest.raises(ValueError) as exc:
        await notifications.validate_notification_bindings(bot.project_id, [mentioned], False)
    assert str(exc.value) == "只有企业微信群机器人可以在通知里提醒成员"


def test_validate_notification_binding_rejects_unknown_template_variable() -> None:
    binding = models.NotificationBinding(
        bot_id="b", events=["succeeded"], template="{{secret}}"
    )
    with pytest.raises(Exception) as exc:
        nt.validate_notification_binding(binding)
    assert "通知模板包含不支持的变量" in str(exc.value)


async def _stage_g_push_and_targets(
    store: repo.MysqlStore, suffix: str
) -> None:
    notifications = _build(store)
    interactions = bi.BotInteractionsRepo(store.engine)
    project_id = f"p-{suffix}"
    try:
        bot = models.NotificationBot(
            id=f"g-{suffix}",
            channel=constants.BotChannelDingTalk,
            bot_id=f"ding-{suffix}",
            project_id=project_id,
            owner_id=1,
            enabled=True,
            interaction_enabled=True,
            tenant_key="corp",
            tenant_state=constants.BotTenantLocked,
        )
        await notifications.save_notification_bot_checked(bot, "secret", None)
        bot = await notifications.notification_bot(bot.id)
        now = utc_now()
        token = await store.users.new_bot_binding_challenge(bot, "staff", now, True)
        code = await store.users.claim_bot_binding_challenge(token, 1, now)
        await store.users.confirm_bot_user_binding(bot, "staff", code, now)
        await notifications.mark_bot_push_target_verified(bot, "staff", 1, now)
        with pytest.raises(nt.NotificationTargetUnverified):
            await notifications.mark_bot_push_target_verified(bot, "staff", 2, now)
        targets = await notifications.bot_push_targets(bot)
        assert len(targets) == 1 and targets[0].verified_at is not None

        # Two-phase push with database time.
        d = models.NotificationDelivery(
            id=f"gd-{suffix}",
            project_id=project_id,
            bot_id=bot.id,
            event_type="failed",
            target_id="staff",
            content="x",
            status="pending",
            created_at=now,
            next_attempt_at=now - dt.timedelta(seconds=1),
        )
        await notifications.create_notification_delivery(d)
        await _exec(
            store,
            "UPDATE notification_deliveries SET status = 'sending', lease_token = 'lt' "
            "WHERE id = :id",
            id=d.id,
        )
        d.status, d.lease_token = "sending", "lt"
        begun, elapsed, resumed = await notifications.begin_notification_push(d)
        assert not resumed
        assert begun.send_key != "" and begun.send_started_at_us != 0 and elapsed == 0
        again, _, resumed = await notifications.begin_notification_push(d)
        assert resumed and again.send_key == begun.send_key
        await notifications.finish_notification_push(
            d, nt.NotificationPushResult(status="send_unknown", detail="未知", next=now)
        )
        await notifications.confirm_notification_received(bot.project_id, d.id, 1)
        got = await notifications.notification_delivery(d.id)
        assert got.status == "sent" and got.receipt_source == "manual"

        q = models.NotificationDelivery(
            id=f"gq-{suffix}",
            project_id=project_id,
            bot_id=bot.id,
            event_type="failed",
            target_id="staff",
            content="x",
            status="pending",
            created_at=now,
            next_attempt_at=now + dt.timedelta(hours=1),
        )
        await notifications.create_notification_delivery(q)
        moved = await notifications.switch_notification_target(
            bot.id,
            models.BotChat(id="other", name="o", type="single"),
            "migrate",
        )
        assert moved == 1
        migrated = await notifications.notification_delivery(q.id)
        assert migrated.target_id == "other" and migrated.delivery_generation == 1

        # Expired reply switched to a push.
        item_id = f"gi-{suffix}"
        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO bot_interactions (id, bot_id, project_id, sender_id, reply, "
                    "status, terminal_reason, delivery_generation, send_key, created_at, "
                    "updated_at) VALUES (:id, :bot, :project, 'staff', '答复', 'reply_failed', "
                    "'route_expired', 1, 'old', :now, :now)"
                ),
                {
                    "id": item_id,
                    "bot": bot.id,
                    "project": project_id,
                    "now": time_ptr(now),
                },
            )
        out = await interactions.push_resend_bot_interaction(item_id, 1, 1, "k", "过期")
        assert out.send_route == bi.BotSendRoutePush
        assert out.delivery_generation == 2
        await notifications.delete_notification_bot(bot.id)
    finally:
        await _cleanup(store, project_id, f"g-{suffix}")


async def test_stage_g_push_and_targets(sqlite_store: repo.MysqlStore) -> None:
    await _stage_g_push_and_targets(sqlite_store, "sqlite-" + repo.rand_text())


async def test_mysql_stage_g_push_and_targets(mysql_store: repo.MysqlStore) -> None:
    await _stage_g_push_and_targets(mysql_store, "mysql-" + repo.rand_text())


async def test_mysql_notification_concurrent_claims(mysql_store: repo.MysqlStore) -> None:
    async with mysql_store.engine.connect() as conn:
        version = str((await conn.execute(text("SELECT VERSION()"))).scalar() or "")
    try:
        major = int(version.split(".", 1)[0])
    except ValueError:
        major = 0
    if major < 8:
        pytest.skip("ClaimNotification uses FOR UPDATE SKIP LOCKED (requires MySQL 8.0+)")
    notifications = _build(mysql_store)
    suffix = repo.rand_text()
    bot, run = await notification_fixture(mysql_store, notifications, suffix)
    try:
        await _enqueue(mysql_store, notifications, run)

        async def claim(i: int):
            return await notifications.claim_notification(utc_now(), str(i))

        rows = await asyncio.gather(*(claim(i) for i in range(8)))
        assert sum(1 for row in rows if row is not None) == 1
    finally:
        await _cleanup(mysql_store, bot.project_id, bot.id)


async def _retention_deliveries(store: repo.MysqlStore) -> tuple[str, str]:
    notifications = _build(store)
    suffix = repo.rand_text()
    now = utc_now().replace(microsecond=0)
    day = dt.timedelta(days=1)
    project_id = f"p-{suffix}"
    bot_id = f"cfg-{suffix}"

    def did(name: str) -> str:
        return f"{name}-{suffix}"

    rows = [
        ("d-fresh", "sent", 10),
        ("d-body", "failed", 100),
        ("d-old", "sent", 200),
        ("d-unknown", "send_unknown", 400),
        ("d-pending", "pending", 400),
        ("d-retried", "failed", 200),
    ]
    async with store.engine.begin() as conn:
        for name, status, age in rows:
            at = now - age * day
            await conn.execute(
                text(
                    "INSERT INTO notification_deliveries (id, project_id, bot_id, event_type, "
                    "content, report_request, status, created_at, next_attempt_at, sent_at) "
                    "VALUES (:id, :project, :bot, 'failed', :content, '{}', :status, :at, "
                    ":at, :sent)"
                ),
                {
                    "id": did(name),
                    "project": project_id,
                    "bot": bot_id,
                    "content": f"通知 {name}",
                    "status": status,
                    "at": time_ptr(at),
                    "sent": time_ptr(at) if status == "sent" else None,
                },
            )
        await conn.execute(
            text(
                "UPDATE notification_deliveries SET next_attempt_at = :at WHERE id = :id"
            ),
            {"at": time_ptr(now - day), "id": did("d-retried")},
        )
    policy = bi.BotRetentionPolicy(
        body=dt.timedelta(days=90),
        record=dt.timedelta(days=180),
        batch=2,
        batches=5,
    )
    res = await notifications.purge_bot_notifications(now, policy)
    assert res.delivery_bodies >= 1
    assert res.deliveries >= 1
    fresh = await notifications.notification_delivery(did("d-fresh"))
    assert fresh.content != ""
    body = await notifications.notification_delivery(did("d-body"))
    assert body.content == "" and body.content_source == "purged"
    with pytest.raises(nt.NotificationDeliveryNotFoundError):
        await notifications.retry_notification(project_id, did("d-body"))
    with pytest.raises(nt.NotificationDeliveryNotFoundError):
        await notifications.notification_delivery(did("d-old"))
    for name in ("d-unknown", "d-pending", "d-retried"):
        delivery = await notifications.notification_delivery(did(name))
        assert delivery.content != ""
    return project_id, bot_id


async def test_bot_retention_purge_deliveries(sqlite_store: repo.MysqlStore) -> None:
    await _retention_deliveries(sqlite_store)


async def test_mysql_bot_retention_purge_deliveries(mysql_store: repo.MysqlStore) -> None:
    project_id, bot_id = await _retention_deliveries(mysql_store)
    try:
        await _exec(
            mysql_store,
            "DELETE FROM notification_deliveries WHERE project_id = :project",
            project=project_id,
        )
    finally:
        await _cleanup(mysql_store, project_id, bot_id)