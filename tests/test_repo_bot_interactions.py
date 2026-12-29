"""Bot interactions, delivery and retention repository tests."""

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

DAY = dt.timedelta(days=1)
US = 1_000_000
CLOCK_START = 1_800_000_000_000_000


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


@pytest.fixture(autouse=True)
async def _reset_db_clock():
    yield
    bi.set_db_clock_override(0)


def _build(store: repo.MysqlStore) -> tuple[nt.NotificationsRepo, bi.BotInteractionsRepo]:
    interactions = bi.BotInteractionsRepo(store.engine)
    notifications = nt.NotificationsRepo(
        store.engine,
        users=store.users,
        projects=store.projects,
        issues=store.issues,
        interactions=interactions,
    )
    return notifications, interactions


async def _exec(store: repo.MysqlStore, sql: str, **params: object) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text(sql), params)


async def test_bot_connection_lease_and_interrupted_turn(sqlite_store: repo.MysqlStore) -> None:
    notifications, interactions = _build(sqlite_store)
    suffix = repo.rand_text()
    bot_id = f"b-{suffix}"
    external = f"external-{suffix}"
    bot = models.NotificationBot(
        id=bot_id,
        bot_id=external,
        project_id="p",
        owner_id=1,
        enabled=True,
        interaction_enabled=True,
    )
    await notifications.save_notification_bot(bot, "s")
    bi.set_db_clock_override(1_000_000_000_000)
    a, ok = await interactions.claim_bot_connection(external, "owner-a")
    assert ok
    _, ok = await interactions.claim_bot_connection(external, "owner-b")
    assert not ok
    bi.set_db_clock_override(1_000_000_000_000 + bi.BotConnectionLeaseUS + 1)
    b, ok = await interactions.claim_bot_connection(external, "owner-b")
    assert ok and b.epoch == a.epoch + 1
    assert not await interactions.renew_bot_connection(a, "connected", "")
    item = models.BotInteraction(
        id=bi.bot_message_id(bot_id, "m1"),
        bot_id=bot_id,
        sender_id="u",
        content="重试",
    )
    assert await interactions.enqueue_bot_interaction(item, "group", "g") is True
    assert await interactions.enqueue_bot_interaction(item, "group", "g") is False
    with pytest.raises(bi.BotLeaseLost):
        await interactions.claim_bot_interaction(bot_id, a, bi.BotSendPolicy())
    claimed = await interactions.claim_bot_interaction(bot_id, b, bi.BotSendPolicy())
    assert claimed is not None
    assert claimed.status == "running" and claimed.lease_epoch == b.epoch
    # owner-b stops renewing; owner-c takes over and recovers the turn.
    bi.set_db_clock_override(1_000_000_000_000 + 2 * (bi.BotConnectionLeaseUS + 1))
    c, ok = await interactions.claim_bot_connection(external, "owner-c")
    assert ok
    await interactions.recover_bot_interactions(bot_id, c, bi.BotSendPolicy())
    recovered = await interactions.claim_bot_interaction(bot_id, c, bi.BotSendPolicy())
    assert recovered is not None
    assert recovered.status == "ready" and recovered.reply != ""
    with pytest.raises(bi.BotLeaseLost):
        await interactions.save_bot_reply(claimed, b, "late reply", "")
    row = await interactions.bot_interaction(item.id)
    assert row.reply != "late reply"


async def test_bot_definition_cannot_enable_same_external_bot_twice(sqlite_store: repo.MysqlStore) -> None:
    notifications, _ = _build(sqlite_store)
    suffix = repo.rand_text()
    shared = f"external-shared-{suffix}"
    first = models.NotificationBot(
        id=f"first-{suffix}",
        bot_id=shared,
        project_id="p1",
        owner_id=42,
        name="first",
        enabled=True,
        interaction_enabled=True,
    )
    second = models.NotificationBot(
        id=f"second-{suffix}",
        bot_id=shared,
        project_id="p2",
        owner_id=43,
        name="second",
        enabled=True,
        interaction_enabled=True,
    )
    try:
        await notifications.save_notification_bot(first, "secret-first")
        with pytest.raises(nt.InteractiveBotAlreadyExists):
            await notifications.save_notification_bot(second, "secret-second")
        preserved = await notifications.notification_bot(first.id)
        assert preserved.project_id == "p1" and preserved.name == "first"
        first.enabled = False
        await notifications.save_notification_bot(first, "")
        await notifications.save_notification_bot(second, "secret-second")
    finally:
        for bot_id in (first.id, second.id):
            try:
                await notifications.delete_notification_bot(bot_id)
            except nt.NotificationBotNotFoundError:
                pass


async def test_bot_interaction_mysql_lease_competition(mysql_store: repo.MysqlStore) -> None:
    _, interactions = _build(mysql_store)
    key = f"qa-{repo.rand_text()}"
    try:
        async def claim(i: int) -> bool:
            _, ok = await interactions.claim_bot_connection(key, f"owner-{i}")
            return ok

        results = await asyncio.gather(*(claim(i) for i in range(12)))
        assert sum(1 for ok in results if ok) == 1
        item = models.BotInteraction(
            id=bi.bot_message_id(key, "message"),
            bot_id=key,
            sender_id="u",
            content="消息",
        )
        try:
            assert await interactions.enqueue_bot_interaction(item, "group", "g") is True
            assert await interactions.enqueue_bot_interaction(item, "group", "g") is False
        finally:
            await _exec(mysql_store, "DELETE FROM bot_interactions WHERE bot_id = :id", id=key)
            await _exec(mysql_store, "DELETE FROM bot_conversations WHERE bot_id = :id", id=key)
    finally:
        await _exec(mysql_store, "DELETE FROM bot_connections WHERE bot_id = :key", key=key)


class DeliveryFixture:
    def __init__(
        self,
        store: repo.MysqlStore,
        notifications: nt.NotificationsRepo,
        interactions: bi.BotInteractionsRepo,
        bot: models.NotificationBot,
        lease: bi.BotLease,
        project: str,
    ) -> None:
        self.store = store
        self.notifications = notifications
        self.interactions = interactions
        self.bot = bot
        self.lease = lease
        self.project = project

    def policy(self) -> bi.BotSendPolicy:
        return bi.BotSendPolicy(
            idempotent=nt.channel_kind(self.bot) == constants.BotChannelFeishu
        )

    async def advance(self, micros: int) -> None:
        left = micros
        while True:
            step = min(left, 30 * US)
            bi.set_db_clock_override(bi.db_clock_override_us() + step)
            left -= step
            ok = await self.interactions.renew_bot_connection(self.lease, "", "")
            assert ok, f"renew while advancing {micros}"
            if left == 0:
                return

    async def ready(self, msg: str) -> models.BotInteraction:
        item = models.BotInteraction(
            id=bi.bot_message_id(nt.identity_scope(self.bot), msg),
            bot_id=self.bot.id,
            project_id=self.project,
            sender_id="u",
            content=msg,
        )
        await self.interactions.enqueue_bot_interaction(item, "single", "u")
        # Older ready items are claimed first; keep claiming until ours runs.
        claimed: models.BotInteraction | None = None
        for _ in range(10):
            got = await self.interactions.claim_bot_interaction(
                self.bot.id, self.lease, self.policy()
            )
            if got is not None and got.id == item.id:
                claimed = got
                break
            if got is not None:
                # Park the older ready item so the queue moves on.
                await _exec(
                    self.store,
                    "UPDATE bot_interactions SET next_send_at_us = :t WHERE id = :id",
                    t=CLOCK_START + 86_400 * US,
                    id=got.id,
                )
        assert claimed is not None and claimed.status == "running"
        await self.interactions.save_bot_reply(claimed, self.lease, "reply:" + msg, "")
        saved = await self.interactions.bot_interaction(item.id)
        assert saved.status == "ready"
        assert saved.send_key != "" and saved.delivery_generation == 1
        return saved

    async def send(self, item_id: str, outcome: str) -> models.BotInteraction:
        await self.interactions.claim_bot_interaction(
            self.bot.id, self.lease, self.policy()
        )
        sending = await self.interactions.begin_bot_send(
            item_id, self.lease, self.policy()
        )
        await self.interactions.finish_bot_send(
            item_id,
            self.lease,
            self.policy(),
            bi.BotSendOutcome(
                outcome=outcome, detail=outcome, platform_message_id="pm"
            ),
        )
        stored = await self.interactions.bot_interaction(item_id)
        assert stored.send_key == sending.send_key
        return stored


async def _delivery_fixture(store: repo.MysqlStore, channel: str) -> DeliveryFixture:
    _ensure_keyring(store)
    notifications, interactions = _build(store)
    suffix = repo.rand_text()
    project = f"p-{suffix}"
    bot = models.NotificationBot(
        id=f"cfg-{channel}-{suffix}",
        channel=channel,
        bot_id=f"app-{channel}-{suffix}",
        project_id=project,
        owner_id=1,
        enabled=True,
        interaction_enabled=True,
    )
    await notifications.save_notification_bot(bot, "secret")
    bot = await notifications.notification_bot(bot.id)
    bi.set_db_clock_override(CLOCK_START)
    lease, ok = await interactions.claim_bot_connection(nt.lease_key(bot), "owner-1")
    assert ok
    return DeliveryFixture(store, notifications, interactions, bot, lease, project)


async def test_bot_delivery_undelivered_retries_then_fails(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    item = await f.ready("m")
    waits = [5 * US, 30 * US, 2 * 60 * US]
    for i, wait in enumerate(waits):
        got = await f.send(item.id, "not_delivered")
        assert got.status == constants.BotReady and got.undelivered_retries == i + 1
        # Not due before the backoff ends.
        claimed = await f.interactions.claim_bot_interaction(
            f.bot.id, f.lease, bi.BotSendPolicy()
        )
        assert claimed is None, f"retry {i} claimed before backoff"
        await f.advance(wait)
    got = await f.send(item.id, "not_delivered")
    assert got.status == constants.BotReplyFailed
    assert got.terminal_reason == "undelivered_exhausted"
    assert got.send_attempts == 4


async def test_bot_delivery_rejected_and_delivered(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    r = await f.ready("r")
    rejected = await f.send(r.id, "rejected")
    assert rejected.status == constants.BotReplyFailed
    assert rejected.terminal_reason == "rejected"
    d = await f.ready("d")
    delivered = await f.send(d.id, "delivered")
    assert delivered.status == constants.BotReplied
    assert delivered.platform_message_id == "pm"
    assert delivered.receipt_source == "platform"


async def test_bot_delivery_unknown_without_idempotency_needs_review(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    u = await f.ready("u")
    got = await f.send(u.id, "unknown")
    assert got.status == constants.BotReplyUnknown
    assert got.terminal_reason == "delivery_unknown"
    await f.interactions.confirm_bot_interaction(got.id, 9, "confirm-1")
    confirmed = await f.interactions.bot_interaction(got.id)
    assert confirmed.status == constants.BotReplied
    assert confirmed.receipt_source == "manual"
    assert confirmed.confirmed_by == 9 and confirmed.confirmed_at is not None
    await f.interactions.confirm_bot_interaction(got.id, 9, "confirm-1")
    with pytest.raises(bi.BotStateConflict):
        await f.interactions.resend_bot_interaction(got.id, 9, "resend-x", "")


async def test_bot_delivery_idempotent_window_on_database_clock(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelFeishu)
    item = await f.ready("w")
    first = await f.send(item.id, "unknown")
    assert first.status == constants.BotReady
    assert first.send_started_at_us == CLOCK_START
    # Owner changes: the old owner stops, a new one recovers after expiry.
    bi.set_db_clock_override(bi.db_clock_override_us() + bi.BotConnectionLeaseUS + 1)
    lease, ok = await f.interactions.claim_bot_connection(nt.lease_key(f.bot), "owner-2")
    assert ok and lease.epoch == f.lease.epoch + 1
    with pytest.raises(bi.BotLeaseLost):
        await f.interactions.begin_bot_send(
            item.id, f.lease, bi.BotSendPolicy(idempotent=True)
        )
    f.lease = lease
    await f.interactions.recover_bot_interactions(
        f.bot.id, lease, bi.BotSendPolicy(idempotent=True)
    )
    # 54:59 after the first send there is no room for a 10s call: closed.
    target_us = 54 * 60 * US + 59 * US
    elapsed_us = bi.db_clock_override_us() - CLOCK_START
    await f.advance(target_us - elapsed_us)
    await _exec(
        sqlite_store,
        "UPDATE bot_interactions SET next_send_at_us = 0 WHERE id = :id",
        id=item.id,
    )
    await f.interactions.claim_bot_interaction(
        f.bot.id, lease, bi.BotSendPolicy(idempotent=True)
    )
    with pytest.raises(bi.BotStateConflict):
        await f.interactions.begin_bot_send(
            item.id, lease, bi.BotSendPolicy(idempotent=True)
        )
    final = await f.interactions.bot_interaction(item.id)
    assert final.status == constants.BotReplyUnknown
    assert final.terminal_reason == "window_expired"
    assert final.send_started_at_us == CLOCK_START


async def test_bot_delivery_idempotent_retry_inside_window_keeps_key(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelFeishu)
    item = await f.ready("k")
    first = await f.send(item.id, "unknown")
    await f.advance(5 * US)
    second = await f.send(item.id, "delivered")
    assert second.status == constants.BotReplied
    assert second.send_key == first.send_key
    assert second.send_started_at_us == CLOCK_START
    assert second.send_attempts == 2


async def test_feishu_reply_rejected_retry_keeps_unknown(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelFeishu)
    item = await f.ready("first reply")
    got = await f.send(item.id, "unknown")
    assert got.status == constants.BotReady
    await f.advance(10 * US)
    got = await f.send(item.id, "rejected")
    assert got.status == constants.BotReplyUnknown
    await f.interactions.confirm_bot_interaction(item.id, 42, "confirm")


async def test_bot_delivery_crash_during_send_recovers_after_send_lease(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    item = await f.ready("c")
    await f.interactions.claim_bot_interaction(f.bot.id, f.lease, bi.BotSendPolicy())
    await f.interactions.begin_bot_send(item.id, f.lease, bi.BotSendPolicy())
    # Same owner, send lease not over: nothing to resolve.
    claimed = await f.interactions.claim_bot_interaction(
        f.bot.id, f.lease, bi.BotSendPolicy()
    )
    assert claimed is None, "in-flight send claimed"
    await f.advance(bi.BotSendLeaseUS)
    claimed = await f.interactions.claim_bot_interaction(
        f.bot.id, f.lease, bi.BotSendPolicy()
    )
    assert claimed is None, "interrupted send returned as work"
    got = await f.interactions.bot_interaction(item.id)
    assert got.status == constants.BotReplyUnknown
    # The late result of the stopped sender cannot overwrite it.
    with pytest.raises(bi.BotLeaseLost):
        await f.interactions.finish_bot_send(
            item.id, f.lease, bi.BotSendPolicy(), bi.BotSendOutcome(outcome="delivered")
        )


async def test_bot_send_needs_lease_headroom_and_valid_route(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    item = await f.ready("h")
    bi.set_db_clock_override(
        bi.db_clock_override_us() + bi.BotConnectionLeaseUS - bi.BotSendMinLeaseUS + 1
    )
    with pytest.raises(bi.BotLeaseLow):
        await f.interactions.begin_bot_send(item.id, f.lease, bi.BotSendPolicy())
    await f.advance(0)
    routed = await f.ready("route")
    await _exec(
        sqlite_store,
        "UPDATE bot_interactions SET route_expires_at_us = :t WHERE id = :id",
        t=CLOCK_START + 35 * US,
        id=routed.id,
    )
    with pytest.raises(bi.BotStateConflict):
        await f.interactions.begin_bot_send(routed.id, f.lease, bi.BotSendPolicy())
    expired = await f.interactions.bot_interaction(routed.id)
    assert expired.status == constants.BotReplyFailed
    assert expired.terminal_reason == "route_expired"
    with pytest.raises(bi.BotRouteExpired):
        await f.interactions.resend_bot_interaction(routed.id, 1, "k", "")


async def test_bot_disable_keeps_ready_and_delete_stops_work(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    ready = await f.ready("ready")
    queued = models.BotInteraction(
        id=bi.bot_message_id(nt.identity_scope(f.bot), "queued"),
        bot_id=f.bot.id,
        sender_id="u",
        content="q",
    )
    await f.interactions.enqueue_bot_interaction(queued, "single", "u")
    sending_item = await f.ready("sending")
    await f.interactions.claim_bot_interaction(f.bot.id, f.lease, bi.BotSendPolicy())
    await _exec(
        sqlite_store,
        "UPDATE bot_interactions SET lease_owner = :owner, lease_epoch = :epoch WHERE id = :id",
        owner=f.lease.owner,
        epoch=f.lease.epoch,
        id=sending_item.id,
    )
    await f.interactions.begin_bot_send(sending_item.id, f.lease, bi.BotSendPolicy())

    disabled = copy.deepcopy(f.bot)
    disabled.interaction_enabled = False
    await f.notifications.save_notification_bot(disabled, "")

    async def status(item_id: str) -> tuple[str, str]:
        item = await f.interactions.bot_interaction(item_id)
        return item.status, item.terminal_reason

    st, _ = await status(ready.id)
    assert st == constants.BotReady
    st, reason = await status(queued.id)
    assert st == constants.BotCancelled and reason == "bot_disabled"
    st, reason = await status(sending_item.id)
    assert st == constants.BotReplyUnknown
    assert reason == "bot_disabled_during_send"
    with pytest.raises(bi.BotLeaseLost):
        await f.interactions.finish_bot_send(
            sending_item.id,
            f.lease,
            bi.BotSendPolicy(),
            bi.BotSendOutcome(outcome="delivered"),
        )

    await f.notifications.delete_notification_bot(f.bot.id)
    st, reason = await status(ready.id)
    assert st == constants.BotCancelled and reason == "bot_deleted"
    with pytest.raises(bi.BotDeleted):
        await f.interactions.resend_bot_interaction(sending_item.id, 1, "k2", "")
    await f.interactions.confirm_bot_interaction(sending_item.id, 1, "c2")
    kept = await f.interactions.bot_interaction(ready.id)
    assert kept.project_id == f.project and kept.reply != ""


async def test_bot_delete_marks_in_flight_notifications_unknown(sqlite_store: repo.MysqlStore) -> None:
    f = await _delivery_fixture(sqlite_store, constants.BotChannelWeCom)
    now = utc_now()
    suffix = repo.rand_text()
    ids = {
        "sending": f"d-sending-{suffix}",
        "pending": f"d-pending-{suffix}",
        "sent": f"d-sent-{suffix}",
    }
    async with sqlite_store.engine.begin() as conn:
        for name, delivery_id in ids.items():
            await conn.execute(
                text(
                    "INSERT INTO notification_deliveries (id, bot_id, project_id, status, "
                    "created_at, next_attempt_at) VALUES (:id, :bot, :project, :status, "
                    ":now, :now)"
                ),
                {
                    "id": delivery_id,
                    "bot": f.bot.id,
                    "project": f.project,
                    "status": name,
                    "now": time_ptr(now),
                },
            )
    await f.notifications.delete_notification_bot(f.bot.id)
    want = {"sending": "send_unknown", "pending": "cancelled", "sent": "sent"}
    for name, delivery_id in ids.items():
        delivery = await f.notifications.notification_delivery(delivery_id)
        assert delivery.status == want[name]


async def test_bot_retention_purge_interactions(sqlite_store: repo.MysqlStore) -> None:
    _, interactions = _build(sqlite_store)
    suffix = repo.rand_text()
    now = utc_now().replace(microsecond=0)
    rows = [
        ("i-fresh", constants.BotReplied, 10),
        ("i-body", constants.BotReplied, 100),
        ("i-failed-body", constants.BotReplyFailed, 100),
        ("i-old", constants.BotCancelled, 200),
        ("i-unknown", constants.BotReplyUnknown, 400),
        ("i-ready", constants.BotReady, 400),
        ("i-running", constants.BotRunning, 400),
    ]

    def iid(name: str) -> str:
        return f"{name}-{suffix}"

    async with sqlite_store.engine.begin() as conn:
        for name, status, age in rows:
            at = now - age * DAY
            await conn.execute(
                text(
                    "INSERT INTO bot_interactions (id, bot_id, content, reply, reply_route, "
                    "status, created_at, updated_at) VALUES (:id, :bot, :content, :reply, "
                    ":route, :status, :at, :at)"
                ),
                {
                    "id": iid(name),
                    "bot": f"cfg-{suffix}",
                    "content": f"问题 {name}",
                    "reply": f"答复 {name}",
                    "route": "sealed",
                    "status": status,
                    "at": time_ptr(at),
                },
            )
    policy = bi.BotRetentionPolicy(
        body=dt.timedelta(days=90), record=dt.timedelta(days=180), batch=2, batches=5
    )
    res = await interactions.purge_bot_interactions(now, policy)
    assert res.interaction_bodies >= 2
    assert res.interactions >= 1
    fresh = await interactions.bot_interaction(iid("i-fresh"))
    assert fresh.content != "" and fresh.body_purged_at is None
    for name in ("i-body", "i-failed-body"):
        item = await interactions.bot_interaction(iid(name))
        assert item.content == "" and item.reply == "" and item.reply_route == ""
        assert item.body_purged_at is not None and item.status != ""
        assert item.updated_at is not None and item.updated_at < now - 99 * DAY
    with pytest.raises(bi.BotInteractionNotFoundError):
        await interactions.bot_interaction(iid("i-old"))
    for name in ("i-unknown", "i-ready", "i-running"):
        item = await interactions.bot_interaction(iid(name))
        assert item.content != ""
    # A purged failed reply cannot be sent again.
    with pytest.raises((bi.BotStateConflict, bi.BotDeleted)):
        await interactions.resend_bot_interaction(iid("i-failed-body"), 1, "k-" + suffix, "x")