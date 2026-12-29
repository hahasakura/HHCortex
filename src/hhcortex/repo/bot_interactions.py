"""Bot receiving connections, interactions and delivery leases.

Leases, send windows, retry times and route expiry are stored as epoch microseconds and compared with the database clock inside SQL (``db_now_us_sql``); the test-only override mirrors the clock override used by tests.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import credcrypt
from hhcortex.domain import constants, models

from ._db import insert_ignore, time_ptr, utc_now
from ._rows import row_bool, row_int, row_str, row_time
from .users import bot_identity_id, hex_sha256

BotConnectionLeaseUS = 45 * 1_000_000
BotSendMinLeaseUS = 15 * 1_000_000
BotSendTimeoutUS = 10 * 1_000_000
BotSendLeaseUS = 20 * 1_000_000
BotIdempotentWindowUS = 55 * 60 * 1_000_000
BotUndeliveredMaxRetries = 3

_BOT_RETRY_BACKOFF_US = [5 * 1_000_000, 30 * 1_000_000, 2 * 60 * 1_000_000]

BotSendRoutePush = "push"
BotSendRoutePushChat = "push_chat"

_INTERACTION_COLUMNS = (
    "id, bot_id, conversation_id, session_id, sender_id, sender_name, request_id, "
    "content, quote, action, card_task_id, delivery_id, status, reply, last_error, "
    "created_at, updated_at, project_id, lease_owner, lease_epoch, config_version, "
    "platform_event_id, platform_message_id, msg_type, content_length, reply_route, "
    "route_expires_at_us, send_key, delivery_generation, send_started_at_us, "
    "send_attempts, undelivered_retries, next_send_at_us, send_lease_until_us, "
    "resent_by, confirmed_by, confirmed_at, receipt_source, terminal_reason, "
    "send_route, reply_to, last_action_key, body_purged_at"
)

_CONNECTION_COLUMNS = (
    "bot_id, owner, lease_until, lease_until_us, epoch, owner_changes, "
    "last_event_at, auth_failures, ignored_group_messages, state, last_error, "
    "updated_at"
)

_BOT_INTERACTION_TERMINAL = [
    constants.BotReplied,
    constants.BotReplyFailed,
    constants.BotCancelled,
]


class BotLeaseLost(Exception):
    """The caller no longer owns the connection lease or the interaction."""

    def __init__(self) -> None:
        super().__init__("bot_lease_lost")


class BotLeaseLow(Exception):
    """The lease is valid but too short to start a send."""

    def __init__(self) -> None:
        super().__init__("bot_lease_low")


class BotStateConflict(Exception):
    """The interaction is not in the expected state."""

    def __init__(self, item: models.BotInteraction | None = None) -> None:
        super().__init__("bot_state_conflict")
        self.item = item


class BotDeleted(Exception):
    """The configuration no longer exists; manual resend is impossible."""

    def __init__(self) -> None:
        super().__init__("bot_deleted")


class BotRouteExpired(Exception):
    """The conversation reply authorization expired."""

    def __init__(self) -> None:
        super().__init__("route_expired")


class BotPushTargetUnverified(Exception):
    """The original sender is not a verified proactive target."""

    def __init__(self) -> None:
        super().__init__("push_target_unverified")


class BotInteractionNotFoundError(LookupError):
    """No interaction row with that ID."""

    def __init__(self, interaction_id: str) -> None:
        super().__init__(f"bot interaction {interaction_id} not found")


class BotConversationNotFoundError(LookupError):
    """No conversation row with that ID."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(f"bot conversation {conversation_id} not found")


class BotConnectionNotFoundError(LookupError):
    """No connection row for that key."""

    def __init__(self, key: str) -> None:
        super().__init__(f"bot connection {key} not found")


# --- database clock --------------------------------------------------------

_db_clock_override_us = 0


def set_db_clock_override(us: int) -> None:
    """Pin the database clock for tests; 0 restores the real clock."""
    global _db_clock_override_us
    _db_clock_override_us = int(us)


def db_clock_override_us() -> int:
    return _db_clock_override_us


def db_now_us_sql(is_mysql: bool) -> str:
    """The SQL expression for "now" in epoch microseconds."""
    if _db_clock_override_us:
        return str(_db_clock_override_us)
    if is_mysql:
        return "CAST(UNIX_TIMESTAMP(NOW(6)) * 1000000 AS SIGNED)"
    return "CAST(ROUND((julianday('now') - 2440587.5) * 86400000000.0) AS INTEGER)"


async def db_now_us(conn, is_mysql: bool) -> int:
    value = (await conn.execute(text("SELECT " + db_now_us_sql(is_mysql)))).scalar()
    return int(value or 0)


# --- ids and small helpers -------------------------------------------------


def random_hex(n: int) -> str:
    """Generate a cryptographically random lowercase hex string."""
    return secrets.token_hex(n)


def bot_conversation_id(bot_id: str, kind: str, chat_id: str) -> str:
    return hex_sha256(bot_id + "\x00" + kind + "\x00" + chat_id)


def bot_message_id(bot_id: str, msg_id: str) -> str:
    return hex_sha256(bot_id + "\x00" + msg_id)


def new_bot_session_id() -> str:
    return "bot-" + random_hex(16)


def bot_backoff_us(attempt: int) -> int:
    attempt = max(attempt, 0)
    if attempt >= len(_BOT_RETRY_BACKOFF_US):
        return _BOT_RETRY_BACKOFF_US[-1]
    return _BOT_RETRY_BACKOFF_US[attempt]


def truncate_bot_detail(value: str) -> str:
    runes = list(value)
    if len(runes) > 120:
        return "".join(runes[:120])
    return value


def cleared_route(route: str) -> str:
    """Drop an authorization-bearing route once it can no longer be used."""
    if credcrypt.is_sealed(route):
        return ""
    return route


def is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _bind(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return time_ptr(value)
    return value


def _set_sql(updates: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    columns = sorted(updates)
    params = {f"u_{name}": _bind(updates[name]) for name in columns}
    clause = ", ".join(f"{name} = :u_{name}" for name in columns)
    return clause, params


# --- value objects ---------------------------------------------------------


@dataclass
class BotLease:
    key: str = ""
    owner: str = ""
    epoch: int = 0


@dataclass
class BotSendPolicy:
    """The channel's delivery guarantees."""

    idempotent: bool = False


@dataclass
class BotSendOutcome:
    """The classified result of one send attempt."""

    outcome: str = ""
    platform_message_id: str = ""
    code: str = ""
    detail: str = ""


@dataclass
class BotFenceConfig:
    id: str = ""
    enabled: bool = False
    interaction_enabled: bool = False
    config_version: int = 0


@dataclass
class BotRetentionPolicy:
    """A zero duration disables that horizon."""

    body: dt.timedelta = dt.timedelta(0)
    record: dt.timedelta = dt.timedelta(0)
    batch: int = 0
    batches: int = 0

    def normalized(self) -> BotRetentionPolicy:
        return BotRetentionPolicy(
            body=self.body,
            record=self.record,
            batch=self.batch if self.batch > 0 else 1000,
            batches=self.batches if self.batches > 0 else 10,
        )


@dataclass
class BotRetentionResult:
    interaction_bodies: int = 0
    interactions: int = 0
    delivery_bodies: int = 0
    deliveries: int = 0
    drafts_expired: int = 0
    draft_bodies: int = 0
    drafts: int = 0
    native_mappings: int = 0
    clarify_bodies: int = 0
    clarify_sessions: int = 0
    chat_origins: int = 0

    def total(self) -> int:
        return (
            self.interaction_bodies
            + self.interactions
            + self.delivery_bodies
            + self.deliveries
            + self.drafts_expired
            + self.draft_bodies
            + self.drafts
            + self.native_mappings
            + self.clarify_bodies
            + self.clarify_sessions
            + self.chat_origins
        )

    def add(self, other: BotRetentionResult) -> None:
        self.interaction_bodies += other.interaction_bodies
        self.interactions += other.interactions
        self.delivery_bodies += other.delivery_bodies
        self.deliveries += other.deliveries
        self.drafts_expired += other.drafts_expired
        self.draft_bodies += other.draft_bodies
        self.drafts += other.drafts
        self.native_mappings += other.native_mappings
        self.clarify_bodies += other.clarify_bodies
        self.clarify_sessions += other.clarify_sessions
        self.chat_origins += other.chat_origins


# --- row decoding ----------------------------------------------------------


def _row_mapping(row) -> Any:
    return getattr(row, "_mapping", row)


def interaction_from_row(row) -> models.BotInteraction:
    m = _row_mapping(row)
    return models.BotInteraction(
        id=row_str(m, "id"),
        bot_id=row_str(m, "bot_id"),
        conversation_id=row_str(m, "conversation_id"),
        session_id=row_str(m, "session_id"),
        sender_id=row_str(m, "sender_id"),
        sender_name=row_str(m, "sender_name"),
        request_id=row_str(m, "request_id"),
        content=row_str(m, "content"),
        quote=row_str(m, "quote"),
        action=row_str(m, "action"),
        card_task_id=row_str(m, "card_task_id"),
        delivery_id=row_str(m, "delivery_id"),
        status=row_str(m, "status"),
        reply=row_str(m, "reply"),
        last_error=row_str(m, "last_error"),
        created_at=row_time(m, "created_at"),
        updated_at=row_time(m, "updated_at"),
        project_id=row_str(m, "project_id"),
        lease_owner=row_str(m, "lease_owner"),
        lease_epoch=row_int(m, "lease_epoch"),
        config_version=row_int(m, "config_version"),
        platform_event_id=row_str(m, "platform_event_id"),
        platform_message_id=row_str(m, "platform_message_id"),
        msg_type=row_str(m, "msg_type"),
        content_length=row_int(m, "content_length"),
        reply_route=row_str(m, "reply_route"),
        route_expires_at_us=row_int(m, "route_expires_at_us"),
        send_key=row_str(m, "send_key"),
        delivery_generation=row_int(m, "delivery_generation"),
        send_started_at_us=row_int(m, "send_started_at_us"),
        send_attempts=row_int(m, "send_attempts"),
        undelivered_retries=row_int(m, "undelivered_retries"),
        next_send_at_us=row_int(m, "next_send_at_us"),
        send_lease_until_us=row_int(m, "send_lease_until_us"),
        resent_by=row_int(m, "resent_by"),
        confirmed_by=row_int(m, "confirmed_by"),
        confirmed_at=row_time(m, "confirmed_at"),
        receipt_source=row_str(m, "receipt_source"),
        terminal_reason=row_str(m, "terminal_reason"),
        send_route=row_str(m, "send_route"),
        reply_to=row_str(m, "reply_to"),
        last_action_key=row_str(m, "last_action_key"),
        body_purged_at=row_time(m, "body_purged_at"),
    )


def connection_from_row(row) -> models.BotConnection:
    m = _row_mapping(row)
    return models.BotConnection(
        bot_id=row_str(m, "bot_id"),
        owner=row_str(m, "owner"),
        lease_until=row_time(m, "lease_until"),
        lease_until_us=row_int(m, "lease_until_us"),
        epoch=row_int(m, "epoch"),
        owner_changes=row_int(m, "owner_changes"),
        last_event_at=row_time(m, "last_event_at"),
        auth_failures=row_int(m, "auth_failures"),
        ignored_group_messages=row_int(m, "ignored_group_messages"),
        state=row_str(m, "state"),
        last_error=row_str(m, "last_error"),
        updated_at=row_time(m, "updated_at"),
    )


def _interaction_values(item: models.BotInteraction) -> dict[str, Any]:
    return {
        "id": item.id,
        "bot_id": item.bot_id,
        "conversation_id": item.conversation_id,
        "session_id": item.session_id,
        "sender_id": item.sender_id,
        "sender_name": item.sender_name,
        "request_id": item.request_id,
        "content": item.content,
        "quote": item.quote,
        "action": item.action,
        "card_task_id": item.card_task_id,
        "delivery_id": item.delivery_id,
        "status": item.status,
        "reply": item.reply,
        "last_error": item.last_error,
        "created_at": time_ptr(item.created_at),
        "updated_at": time_ptr(item.updated_at),
        "project_id": item.project_id,
        "lease_owner": item.lease_owner,
        "lease_epoch": item.lease_epoch,
        "config_version": item.config_version,
        "platform_event_id": item.platform_event_id,
        "platform_message_id": item.platform_message_id,
        "msg_type": item.msg_type,
        "content_length": item.content_length,
        "reply_route": item.reply_route,
        "route_expires_at_us": item.route_expires_at_us,
        "send_key": item.send_key,
        "delivery_generation": item.delivery_generation,
        "send_started_at_us": item.send_started_at_us,
        "send_attempts": item.send_attempts,
        "undelivered_retries": item.undelivered_retries,
        "next_send_at_us": item.next_send_at_us,
        "send_lease_until_us": item.send_lease_until_us,
        "resent_by": item.resent_by,
        "confirmed_by": item.confirmed_by,
        "confirmed_at": time_ptr(item.confirmed_at),
        "receipt_source": item.receipt_source,
        "terminal_reason": item.terminal_reason,
        "send_route": item.send_route,
        "reply_to": item.reply_to,
        "last_action_key": item.last_action_key,
        "body_purged_at": time_ptr(item.body_purged_at),
    }


class BotInteractionsRepo:
    """BotInteractionsRepo owns bot connections, conversations and interactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self._write_lock = asyncio.Lock()

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    @asynccontextmanager
    async def _write_tx(self) -> AsyncIterator[Any]:
        if self._is_mysql():
            async with self.engine.begin() as conn:
                yield conn
            return
        async with self._write_lock, self.engine.begin() as conn:
            yield conn

    # --- connection leases ------------------------------------------------

    async def claim_bot_connection(self, key: str, owner: str) -> tuple[BotLease, bool]:
        async def insert_connection(conn: Any) -> None:
            now = utc_now()
            await insert_ignore(
                conn,
                "bot_connections",
                {
                    "bot_id": key,
                    "owner": "",
                    "lease_until": time_ptr(now - dt.timedelta(seconds=1)),
                    "lease_until_us": 0,
                    "epoch": 0,
                    "owner_changes": 0,
                    "last_event_at": None,
                    "auth_failures": 0,
                    "ignored_group_messages": 0,
                    "state": "connecting",
                    "last_error": "",
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )

        async def claim_update(conn: Any) -> tuple[BotLease, bool]:
            now = utc_now()
            now_sql = db_now_us_sql(self._is_mysql())
            result = await conn.execute(
                text(
                    "UPDATE bot_connections SET "
                    "epoch = CASE WHEN owner = :owner AND lease_until_us > "
                    f"{now_sql} THEN epoch ELSE epoch + 1 END, "
                    "owner_changes = CASE WHEN owner = :owner THEN owner_changes "
                    "ELSE owner_changes + 1 END, "
                    f"owner = :owner, lease_until_us = {now_sql} + :lease_us, "
                    "lease_until = :lease_until, updated_at = :updated_at "
                    "WHERE bot_id = :key AND (owner = :owner OR "
                    f"lease_until_us <= {now_sql})"
                ),
                {
                    "owner": owner,
                    "lease_us": BotConnectionLeaseUS,
                    "lease_until": time_ptr(now + dt.timedelta(seconds=45)),
                    "updated_at": time_ptr(now),
                    "key": key,
                },
            )
            if (result.rowcount or 0) != 1:
                return BotLease(), False
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_CONNECTION_COLUMNS} FROM bot_connections "
                        "WHERE bot_id = :key"
                    ),
                    {"key": key},
                )
            ).mappings().first()
            if row is None or row_str(row, "owner") != owner:
                return BotLease(), False
            return BotLease(key=key, owner=owner, epoch=row_int(row, "epoch")), True

        if self._is_mysql():
            # Create and Exec run as separate autocommit statements. Keeping
            # the INSERT IGNORE gap lock out of the UPDATE transaction avoids
            # lock-upgrade deadlocks when many owners race for a new key.
            async with self.engine.begin() as conn:
                await insert_connection(conn)
            async with self._write_tx() as conn:
                return await claim_update(conn)
        async with self._write_tx() as conn:
            await insert_connection(conn)
            return await claim_update(conn)

    async def renew_bot_connection(
        self, lease: BotLease, state: str, detail: str
    ) -> bool:
        now = utc_now()
        updates: dict[str, Any] = {
            "lease_until_us": None,
            "lease_until": time_ptr(now + dt.timedelta(seconds=45)),
            "updated_at": time_ptr(now),
        }
        if state != "":
            updates["state"] = state
            updates["last_error"] = detail
        async with self._write_tx() as conn:
            now_sql = db_now_us_sql(self._is_mysql())
            columns = []
            params: dict[str, Any] = {
                "key": lease.key,
                "owner": lease.owner,
                "epoch": lease.epoch,
                "lease_us": BotConnectionLeaseUS,
            }
            for name, value in updates.items():
                if name == "lease_until_us":
                    columns.append(f"{name} = {now_sql} + :lease_us")
                    continue
                columns.append(f"{name} = :u_{name}")
                params[f"u_{name}"] = _bind(value)
            result = await conn.execute(
                text(
                    "UPDATE bot_connections SET "
                    + ", ".join(columns)
                    + " WHERE bot_id = :key AND owner = :owner AND epoch = :epoch "
                    f"AND lease_until_us > {now_sql}"
                ),
                params,
            )
            return (result.rowcount or 0) == 1

    async def release_bot_connection(self, lease: BotLease) -> None:
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE bot_connections SET owner = '', lease_until_us = 0, "
                    "lease_until = :lease_until, state = 'offline' "
                    "WHERE bot_id = :key AND owner = :owner AND epoch = :epoch"
                ),
                {
                    "lease_until": time_ptr(utc_now() - dt.timedelta(seconds=1)),
                    "key": lease.key,
                    "owner": lease.owner,
                    "epoch": lease.epoch,
                },
            )

    async def bot_connection_state(self, key: str) -> models.BotConnection:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_CONNECTION_COLUMNS} FROM bot_connections "
                        "WHERE bot_id = :key"
                    ),
                    {"key": key},
                )
            ).mappings().first()
            if row is None:
                raise BotConnectionNotFoundError(key)
            out = connection_from_row(row)
            try:
                now = await db_now_us(conn, self._is_mysql())
            except Exception:
                return out
            if out.lease_until_us <= now:
                out.state = "offline"
            return out

    async def note_bot_connection_event(
        self, key: str, ignored_group: bool
    ) -> None:
        try:
            async with self._write_tx() as conn:
                if ignored_group:
                    await conn.execute(
                        text(
                            "UPDATE bot_connections SET last_event_at = :at, "
                            "ignored_group_messages = ignored_group_messages + 1 "
                            "WHERE bot_id = :key"
                        ),
                        {"at": time_ptr(utc_now()), "key": key},
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE bot_connections SET last_event_at = :at "
                            "WHERE bot_id = :key"
                        ),
                        {"at": time_ptr(utc_now()), "key": key},
                    )
        except Exception:
            return

    # --- configuration fence ---------------------------------------------

    async def _lock_bot_config(self, conn, config_id: str) -> BotFenceConfig | None:
        row = (
            await conn.execute(
                text(
                    "SELECT id, enabled, interaction_enabled, config_version "
                    "FROM notification_bots WHERE id = :id" + self._lock_clause()
                ),
                {"id": config_id},
            )
        ).mappings().first()
        if row is None:
            return None
        return BotFenceConfig(
            id=row_str(row, "id"),
            enabled=row_bool(row, "enabled"),
            interaction_enabled=row_bool(row, "interaction_enabled"),
            config_version=row_int(row, "config_version"),
        )

    async def _lock_connection(self, conn, key: str) -> models.BotConnection | None:
        row = (
            await conn.execute(
                text(
                    f"SELECT {_CONNECTION_COLUMNS} FROM bot_connections "
                    "WHERE bot_id = :key" + self._lock_clause()
                ),
                {"key": key},
            )
        ).mappings().first()
        if row is None:
            return None
        return connection_from_row(row)

    async def _fence(
        self, conn, config_id: str, lease: BotLease, min_remain_us: int
    ) -> tuple[int, BotFenceConfig]:
        cfg = await self._lock_bot_config(conn, config_id)
        if cfg is None or not cfg.enabled or not cfg.interaction_enabled:
            raise BotLeaseLost()
        connection = await self._lock_connection(conn, lease.key)
        if connection is None:
            raise BotLeaseLost()
        now = await db_now_us(conn, self._is_mysql())
        if (
            connection.owner != lease.owner
            or connection.epoch != lease.epoch
            or connection.lease_until_us <= now
        ):
            raise BotLeaseLost()
        if connection.lease_until_us - now < min_remain_us:
            raise BotLeaseLow()
        return now, cfg

    async def _fenced_update(
        self,
        conn,
        item_id: str,
        lease: BotLease,
        from_statuses: list[str],
        updates: dict[str, Any],
    ) -> None:
        updates = dict(updates)
        updates["updated_at"] = utc_now()
        clause, params = _set_sql(updates)
        params.update(
            {
                "id": item_id,
                "owner": lease.owner,
                "epoch": lease.epoch,
                "from_statuses": list(from_statuses),
            }
        )
        statement = text(
            "UPDATE bot_interactions SET "
            + clause
            + " WHERE id = :id AND status IN :from_statuses "
            "AND lease_owner = :owner AND lease_epoch = :epoch"
        ).bindparams(bindparam("from_statuses", expanding=True))
        result = await conn.execute(statement, params)
        if (result.rowcount or 0) != 1:
            raise BotLeaseLost()

    # --- enqueue and claim -------------------------------------------------

    async def enqueue_bot_interaction(
        self, item: models.BotInteraction, kind: str, chat: str
    ) -> bool:
        item = copy.deepcopy(item)
        async with self._write_tx() as conn:
            now = utc_now()
            conversation_id = bot_conversation_id(item.bot_id, kind, chat)
            await insert_ignore(
                conn,
                "bot_conversations",
                {
                    "id": conversation_id,
                    "bot_id": item.bot_id,
                    "chat_id": chat,
                    "chat_type": kind,
                    "session_id": new_bot_session_id(),
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )
            item.conversation_id = conversation_id
            item.status = constants.BotQueued
            item.created_at = now
            item.updated_at = now
            inserted = await insert_ignore(
                conn,
                "bot_interactions",
                _interaction_values(item),
                is_mysql=self._is_mysql(),
            )
            if inserted:
                await conn.execute(
                    text(
                        "UPDATE bot_conversations SET updated_at = :updated_at "
                        "WHERE id = :id"
                    ),
                    {"updated_at": time_ptr(item.created_at), "id": conversation_id},
                )
            return inserted

    async def claim_bot_interaction(
        self, config_id: str, lease: BotLease, policy: BotSendPolicy
    ) -> models.BotInteraction | None:
        async with self._write_tx() as conn:
            now, cfg = await self._fence(conn, config_id, lease, 0)
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE bot_id = :config AND (status = :queued OR "
                        "(status = :ready AND next_send_at_us <= :now) OR "
                        "(status = :sending AND send_lease_until_us <= :now)) "
                        "ORDER BY created_at, id LIMIT 1" + self._lock_clause()
                    ),
                    {
                        "config": config_id,
                        "queued": constants.BotQueued,
                        "ready": constants.BotReady,
                        "sending": constants.BotSending,
                        "now": now,
                    },
                )
            ).mappings().first()
            if row is None:
                return None
            item = interaction_from_row(row)
            if item.status == constants.BotSending:
                await self._resolve_unknown(
                    conn, item, now, policy, "发送过程中断，平台未返回结果"
                )
                return None
            if item.status == constants.BotReady:
                item.lease_owner, item.lease_epoch = lease.owner, lease.epoch
                await conn.execute(
                    text(
                        "UPDATE bot_interactions SET lease_owner = :owner, "
                        "lease_epoch = :epoch, updated_at = :updated_at "
                        "WHERE id = :id"
                    ),
                    {
                        "owner": lease.owner,
                        "epoch": lease.epoch,
                        "updated_at": time_ptr(utc_now()),
                        "id": item.id,
                    },
                )
                return item
            conversation = (
                await conn.execute(
                    text("SELECT session_id FROM bot_conversations WHERE id = :id"),
                    {"id": item.conversation_id},
                )
            ).mappings().first()
            if conversation is None:
                # Return a not-found result so the caller polls again instead of surfacing
                # a fetch failure.
                return None
            item.session_id = row_str(conversation, "session_id")
            item.status = constants.BotRunning
            item.lease_owner, item.lease_epoch = lease.owner, lease.epoch
            item.config_version = cfg.config_version
            await conn.execute(
                text(
                    "UPDATE bot_interactions SET session_id = :session_id, "
                    "status = :status, lease_owner = :owner, lease_epoch = :epoch, "
                    "config_version = :config_version, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "session_id": item.session_id,
                    "status": constants.BotRunning,
                    "owner": lease.owner,
                    "epoch": lease.epoch,
                    "config_version": cfg.config_version,
                    "updated_at": time_ptr(utc_now()),
                    "id": item.id,
                },
            )
            return item

    async def _resolve_unknown(
        self,
        conn,
        item: models.BotInteraction,
        now: int,
        policy: BotSendPolicy,
        detail: str,
    ) -> None:
        updates: dict[str, Any] = {
            "send_lease_until_us": 0,
            "updated_at": utc_now(),
        }
        if (
            policy.idempotent
            and item.send_started_at_us > 0
            and now + BotSendTimeoutUS
            < item.send_started_at_us + BotIdempotentWindowUS
        ):
            retries = item.send_attempts - item.undelivered_retries - 1
            updates["status"] = constants.BotReady
            updates["next_send_at_us"] = now + bot_backoff_us(retries)
            updates["last_error"] = truncate_bot_detail(
                detail + "，将使用同一请求标识重试"
            )
        else:
            updates["status"] = constants.BotReplyUnknown
            updates["terminal_reason"] = "delivery_unknown"
            updates["last_error"] = truncate_bot_detail(detail + "，送达结果待核对")
        item.status = updates["status"]
        clause, params = _set_sql(updates)
        params.update(
            {
                "id": item.id,
                "sending": constants.BotSending,
            }
        )
        await conn.execute(
            text(
                "UPDATE bot_interactions SET "
                + clause
                + " WHERE id = :id AND status = :sending"
            ),
            params,
        )

    async def recover_bot_interactions(
        self, config_id: str, lease: BotLease, policy: BotSendPolicy
    ) -> None:
        async with self._write_tx() as conn:
            now, _ = await self._fence(conn, config_id, lease, 0)
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE bot_id = :config AND status = :running "
                        "ORDER BY id" + self._lock_clause()
                    ),
                    {"config": config_id, "running": constants.BotRunning},
                )
            ).mappings().fetchall()
            for row in rows:
                item = interaction_from_row(row)
                updates: dict[str, Any] = {
                    "status": constants.BotReady,
                    "reply": (
                        "上一轮处理已中断，执行结果可能已保存。请先查询状态，"
                        "再决定是否继续操作。"
                    ),
                    "last_error": "执行中断",
                    "next_send_at_us": 0,
                    "updated_at": utc_now(),
                }
                if item.send_key == "":
                    updates["send_key"] = random_hex(16)
                    updates["delivery_generation"] = 1
                clause, params = _set_sql(updates)
                params.update({"id": item.id, "running": constants.BotRunning})
                await conn.execute(
                    text(
                        "UPDATE bot_interactions SET "
                        + clause
                        + " WHERE id = :id AND status = :running"
                    ),
                    params,
                )
            sending_rows = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE bot_id = :config AND status = :sending "
                        "AND send_lease_until_us <= :now ORDER BY id"
                        + self._lock_clause()
                    ),
                    {
                        "config": config_id,
                        "sending": constants.BotSending,
                        "now": now,
                    },
                )
            ).mappings().fetchall()
            for row in sending_rows:
                item = interaction_from_row(row)
                await self._resolve_unknown(
                    conn, item, now, policy, "发送过程中断，平台未返回结果"
                )

    # --- interaction lifecycle --------------------------------------------

    async def save_bot_reply(
        self, item: models.BotInteraction, lease: BotLease, reply: str, detail: str
    ) -> None:
        async with self._write_tx() as conn:
            await self._fence(conn, item.bot_id, lease, 0)
            await self._fenced_update(
                conn,
                item.id,
                lease,
                [constants.BotRunning],
                {
                    "status": constants.BotReady,
                    "reply": reply,
                    "last_error": detail,
                    "send_key": random_hex(16),
                    "delivery_generation": 1,
                    "next_send_at_us": 0,
                    "send_started_at_us": 0,
                    "send_attempts": 0,
                    "undelivered_retries": 0,
                },
            )

    async def begin_bot_send(
        self, item_id: str, lease: BotLease, policy: BotSendPolicy
    ) -> models.BotInteraction:
        item: models.BotInteraction | None = None
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            now, _ = await self._fence(
                conn, item.bot_id, lease, BotSendMinLeaseUS
            )
            if (
                item.status != constants.BotReady
                or item.lease_owner != lease.owner
                or item.lease_epoch != lease.epoch
            ):
                raise BotLeaseLost()
            if (
                item.route_expires_at_us > 0
                and now + BotSendTimeoutUS >= item.route_expires_at_us
            ):
                item.status = constants.BotReplyFailed
                await self._fenced_update(
                    conn,
                    item_id,
                    lease,
                    [constants.BotReady],
                    {
                        "status": constants.BotReplyFailed,
                        "terminal_reason": "route_expired",
                        "last_error": "会话回复授权已过期，结果可在记录页查看",
                        "reply_route": cleared_route(item.reply_route),
                    },
                )
            elif (
                policy.idempotent
                and item.send_started_at_us > 0
                and now + BotSendTimeoutUS
                >= item.send_started_at_us + BotIdempotentWindowUS
            ):
                item.status = constants.BotReplyUnknown
                await self._fenced_update(
                    conn,
                    item_id,
                    lease,
                    [constants.BotReady],
                    {
                        "status": constants.BotReplyUnknown,
                        "terminal_reason": "window_expired",
                        "last_error": "已超过平台去重窗口，送达结果待核对",
                    },
                )
            else:
                if item.send_key == "":
                    item.send_key = random_hex(16)
                if item.delivery_generation == 0:
                    item.delivery_generation = 1
                if item.send_started_at_us == 0:
                    item.send_started_at_us = now
                item.send_attempts += 1
                item.status = constants.BotSending
                item.send_lease_until_us = now + BotSendLeaseUS
                await self._fenced_update(
                    conn,
                    item_id,
                    lease,
                    [constants.BotReady],
                    {
                        "status": constants.BotSending,
                        "send_key": item.send_key,
                        "delivery_generation": item.delivery_generation,
                        "send_started_at_us": item.send_started_at_us,
                        "send_attempts": item.send_attempts,
                        "send_lease_until_us": item.send_lease_until_us,
                    },
                )
        if item.status != constants.BotSending:
            raise BotStateConflict(item)
        return item

    async def finish_bot_send(
        self,
        item_id: str,
        lease: BotLease,
        policy: BotSendPolicy,
        outcome: BotSendOutcome,
    ) -> models.BotInteraction:
        item: models.BotInteraction | None = None
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            now, _ = await self._fence(conn, item.bot_id, lease, 0)
            if (
                item.status != constants.BotSending
                or item.lease_owner != lease.owner
                or item.lease_epoch != lease.epoch
            ):
                raise BotLeaseLost()
            updates: dict[str, Any] = {"send_lease_until_us": 0}
            prior_unknown = item.send_attempts > item.undelivered_retries + 1
            if outcome.outcome == "delivered":
                updates["status"] = constants.BotReplied
                updates["platform_message_id"] = outcome.platform_message_id
                updates["receipt_source"] = "platform"
                updates["terminal_reason"] = ""
                updates["reply_route"] = cleared_route(item.reply_route)
            elif outcome.outcome == "rejected":
                if prior_unknown:
                    await self._resolve_unknown(
                        conn,
                        item,
                        now,
                        BotSendPolicy(),
                        outcome.detail + "，此前发送结果待核对",
                    )
                    return item
                reason = "rejected"
                if outcome.code in (
                    constants.BotTerminalTargetUnavailable,
                    constants.BotTerminalNotificationExpired,
                ):
                    reason = outcome.code
                updates["status"] = constants.BotReplyFailed
                updates["terminal_reason"] = reason
                updates["last_error"] = truncate_bot_detail(outcome.detail)
            elif outcome.outcome == "not_delivered":
                if item.undelivered_retries < BotUndeliveredMaxRetries:
                    updates["status"] = constants.BotReady
                    updates["next_send_at_us"] = now + bot_backoff_us(
                        item.undelivered_retries
                    )
                    updates["undelivered_retries"] = item.undelivered_retries + 1
                    updates["last_error"] = truncate_bot_detail(outcome.detail)
                elif prior_unknown:
                    await self._resolve_unknown(
                        conn,
                        item,
                        now,
                        BotSendPolicy(),
                        outcome.detail + "，此前发送结果待核对",
                    )
                    return item
                else:
                    updates["status"] = constants.BotReplyFailed
                    updates["terminal_reason"] = "undelivered_exhausted"
                    updates["last_error"] = truncate_bot_detail(
                        "多次发送未成功：" + outcome.detail
                    )
            else:
                item.status = constants.BotSending
                await self._resolve_unknown(conn, item, now, policy, outcome.detail)
                return item
            item.status = updates["status"]
            await self._fenced_update(
                conn, item_id, lease, [constants.BotSending], updates
            )
        return item

    async def new_bot_conversation(
        self, item: models.BotInteraction, lease: BotLease
    ) -> None:
        async with self._write_tx() as conn:
            await self._fence(conn, item.bot_id, lease, 0)
            session = new_bot_session_id()
            await self._fenced_update(
                conn,
                item.id,
                lease,
                [constants.BotRunning],
                {"session_id": session, "action": "new"},
            )
            await conn.execute(
                text(
                    "UPDATE bot_conversations SET session_id = :session_id, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "session_id": session,
                    "updated_at": time_ptr(utc_now()),
                    "id": item.conversation_id,
                },
            )

    async def bot_conversation(self, conversation_id: str) -> models.BotConversation:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, bot_id, chat_id, chat_type, session_id, "
                        "updated_at FROM bot_conversations WHERE id = :id"
                    ),
                    {"id": conversation_id},
                )
            ).mappings().first()
            if row is None:
                raise BotConversationNotFoundError(conversation_id)
            return models.BotConversation(
                id=row_str(row, "id"),
                bot_id=row_str(row, "bot_id"),
                chat_id=row_str(row, "chat_id"),
                chat_type=row_str(row, "chat_type"),
                session_id=row_str(row, "session_id"),
                updated_at=row_time(row, "updated_at"),
            )

    async def bot_history(self, session_id: str) -> list[models.BotInteraction]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE session_id = :session_id AND status = :status "
                        "AND action = :action ORDER BY created_at DESC, id DESC "
                        "LIMIT 20"
                    ),
                    {
                        "session_id": session_id,
                        "status": constants.BotReplied,
                        "action": "",
                    },
                )
            ).mappings().fetchall()
            out = [interaction_from_row(row) for row in rows]
            out.reverse()
            return out

    async def bot_interaction_records(
        self, bot_id: str
    ) -> list[models.BotInteraction]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE bot_id = :bot_id ORDER BY created_at DESC, id DESC "
                        "LIMIT 50"
                    ),
                    {"bot_id": bot_id},
                )
            ).mappings().fetchall()
            return [interaction_from_row(row) for row in rows]

    async def bot_interactions_awaiting_review(
        self, project_id: str
    ) -> list[models.BotInteraction]:
        async with self.engine.connect() as conn:
            statement = text(
                f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                "WHERE project_id = :project_id AND status IN :statuses "
                "ORDER BY updated_at DESC, id DESC LIMIT 50"
            ).bindparams(bindparam("statuses", expanding=True))
            rows = (
                await conn.execute(
                    statement,
                    {
                        "project_id": project_id,
                        "statuses": [
                            constants.BotReplyUnknown,
                            constants.BotReplyFailed,
                        ],
                    },
                )
            ).mappings().fetchall()
            return [interaction_from_row(row) for row in rows]

    async def bot_conversations(self, bot_id: str) -> list[models.BotConversation]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, bot_id, chat_id, chat_type, session_id, "
                        "updated_at FROM bot_conversations WHERE bot_id = :bot_id "
                        "ORDER BY updated_at DESC LIMIT 50"
                    ),
                    {"bot_id": bot_id},
                )
            ).mappings().fetchall()
            return [
                models.BotConversation(
                    id=row_str(row, "id"),
                    bot_id=row_str(row, "bot_id"),
                    chat_id=row_str(row, "chat_id"),
                    chat_type=row_str(row, "chat_type"),
                    session_id=row_str(row, "session_id"),
                    updated_at=row_time(row, "updated_at"),
                )
                for row in rows
            ]

    async def bot_interaction(self, item_id: str) -> models.BotInteraction:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id"
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            return interaction_from_row(row)

    async def expire_bot_card(self, item_id: str) -> None:
        async with self._write_tx() as conn:
            statement = text(
                "UPDATE bot_interactions SET status = :status, "
                "last_error = :last_error, updated_at = :updated_at "
                "WHERE id = :id AND action = :action AND status IN :statuses"
            ).bindparams(bindparam("statuses", expanding=True))
            await conn.execute(
                statement,
                {
                    "status": constants.BotReplied,
                    "last_error": "该节点已不再等待本次操作",
                    "updated_at": time_ptr(utc_now()),
                    "id": item_id,
                    "action": "notification",
                    "statuses": [
                        constants.BotQueued,
                        constants.BotRunning,
                        constants.BotReady,
                    ],
                },
            )

    async def fail_bot_reply(
        self, item_id: str, lease: BotLease, detail: str
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id"
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            await self._fence(conn, item.bot_id, lease, 0)
            await self._fenced_update(
                conn,
                item_id,
                lease,
                [constants.BotReady],
                {
                    "status": constants.BotReplyFailed,
                    "terminal_reason": "unsupported",
                    "last_error": truncate_bot_detail(detail),
                },
            )

    async def requeue_bot_card(self, item_id: str) -> None:
        async with self._write_tx() as conn:
            statement = text(
                "UPDATE bot_interactions SET status = :status, last_error = '', "
                "terminal_reason = '', send_key = :send_key, "
                "delivery_generation = delivery_generation + 1, "
                "send_started_at_us = 0, send_attempts = 0, "
                "undelivered_retries = 0, next_send_at_us = 0, "
                "updated_at = :updated_at "
                "WHERE id = :id AND action IN :actions AND status = :failed"
            ).bindparams(bindparam("actions", expanding=True))
            await conn.execute(
                statement,
                {
                    "status": constants.BotReady,
                    "send_key": random_hex(16),
                    "updated_at": time_ptr(utc_now()),
                    "id": item_id,
                    "actions": ["notification", "chat_post"],
                    "failed": constants.BotReplyFailed,
                },
            )

    async def lock_bot_definition(self, conn, key: str) -> None:
        now = utc_now()
        await insert_ignore(
            conn,
            "bot_connections",
            {
                "bot_id": key,
                "owner": "",
                "lease_until": time_ptr(now - dt.timedelta(seconds=1)),
                "lease_until_us": 0,
                "epoch": 0,
                "owner_changes": 0,
                "last_event_at": None,
                "auth_failures": 0,
                "ignored_group_messages": 0,
                "state": "offline",
                "last_error": "",
                "updated_at": time_ptr(now),
            },
            is_mysql=self._is_mysql(),
        )
        await conn.execute(
            text(
                f"SELECT {_CONNECTION_COLUMNS} FROM bot_connections "
                "WHERE bot_id = :key" + self._lock_clause()
            ),
            {"key": key},
        )

    async def set_bot_card_task_id(
        self, item_id: str, lease: BotLease, task_id: str
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id"
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            await self._fence(conn, item.bot_id, lease, 0)
            await self._fenced_update(
                conn,
                item_id,
                lease,
                [constants.BotReady],
                {"card_task_id": task_id},
            )

    async def resend_bot_interaction(
        self, item_id: str, actor: int, action_key: str, reason: str
    ) -> models.BotInteraction:
        item: models.BotInteraction | None = None
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id"
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            cfg = await self._lock_bot_config(conn, item.bot_id)
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            if action_key != "" and item.last_action_key == action_key:
                return item
            if cfg is None:
                raise BotDeleted()
            if not cfg.enabled or not cfg.interaction_enabled:
                raise BotStateConflict(item)
            if item.status not in (
                constants.BotReplyUnknown,
                constants.BotReplyFailed,
            ):
                raise BotStateConflict(item)
            if item.body_purged_at is not None:
                raise BotStateConflict(item)
            now = await db_now_us(conn, self._is_mysql())
            if item.terminal_reason == "route_expired" or (
                item.route_expires_at_us > 0
                and now + BotSendTimeoutUS >= item.route_expires_at_us
            ):
                raise BotRouteExpired()
            item.status = constants.BotReady
            item.delivery_generation += 1
            item.send_key = random_hex(16)
            statement = text(
                "UPDATE bot_interactions SET status = :status, "
                "delivery_generation = :generation, send_key = :send_key, "
                "send_started_at_us = 0, send_attempts = 0, "
                "undelivered_retries = 0, next_send_at_us = 0, "
                "send_lease_until_us = 0, lease_owner = '', lease_epoch = 0, "
                "terminal_reason = '', resent_by = :resent_by, "
                "last_action_key = :action_key, last_error = :last_error, "
                "updated_at = :updated_at "
                "WHERE id = :id AND status IN :statuses"
            ).bindparams(bindparam("statuses", expanding=True))
            result = await conn.execute(
                statement,
                {
                    "status": constants.BotReady,
                    "generation": item.delivery_generation,
                    "send_key": item.send_key,
                    "resent_by": actor,
                    "action_key": action_key,
                    "last_error": truncate_bot_detail("人工再次发送：" + reason),
                    "updated_at": time_ptr(utc_now()),
                    "id": item_id,
                    "statuses": [
                        constants.BotReplyUnknown,
                        constants.BotReplyFailed,
                    ],
                },
            )
            if (result.rowcount or 0) != 1:
                raise BotStateConflict(item)
        return item

    async def confirm_bot_interaction(
        self, item_id: str, actor: int, action_key: str
    ) -> models.BotInteraction:
        item: models.BotInteraction | None = None
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id"
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            await self._lock_bot_config(conn, item.bot_id)
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            if action_key != "" and item.last_action_key == action_key:
                return item
            if item.status != constants.BotReplyUnknown:
                raise BotStateConflict(item)
            at = utc_now()
            item.status = constants.BotReplied
            item.confirmed_by = actor
            item.confirmed_at = at
            item.receipt_source = "manual"
            await conn.execute(
                text(
                    "UPDATE bot_interactions SET status = :status, "
                    "confirmed_by = :confirmed_by, confirmed_at = :confirmed_at, "
                    "receipt_source = :receipt_source, "
                    "last_action_key = :action_key, updated_at = :updated_at "
                    "WHERE id = :id AND status = :unknown"
                ),
                {
                    "status": constants.BotReplied,
                    "confirmed_by": actor,
                    "confirmed_at": time_ptr(at),
                    "receipt_source": "manual",
                    "action_key": action_key,
                    "updated_at": time_ptr(at),
                    "id": item_id,
                    "unknown": constants.BotReplyUnknown,
                },
            )
        return item

    async def stop_bot_interactions(
        self, conn, config_id: str, lease_key: str, deleted: bool
    ) -> None:
        if lease_key != "":
            await self._lock_connection(conn, lease_key)
        reason, sending_reason = "bot_disabled", "bot_disabled_during_send"
        cancel = [constants.BotQueued, constants.BotRunning]
        if deleted:
            reason, sending_reason = "bot_deleted", "bot_deleted_during_send"
            cancel.append(constants.BotReady)
        now = utc_now()
        cancelled: dict[str, Any] = {
            "status": constants.BotCancelled,
            "terminal_reason": reason,
            "lease_owner": "",
            "send_lease_until_us": 0,
            "updated_at": now,
        }
        if deleted:
            cancelled["reply_route"] = ""
        clause, params = _set_sql(cancelled)
        params.update({"bot_id": config_id, "statuses": list(cancel)})
        statement = text(
            "UPDATE bot_interactions SET "
            + clause
            + " WHERE bot_id = :bot_id AND status IN :statuses"
        ).bindparams(bindparam("statuses", expanding=True))
        await conn.execute(statement, params)
        updates: dict[str, Any] = {
            "status": constants.BotReplyUnknown,
            "terminal_reason": sending_reason,
            "last_error": "发送过程中机器人被停用或删除，送达结果待核对",
            "lease_owner": "",
            "send_lease_until_us": 0,
            "updated_at": now,
        }
        if deleted:
            updates["reply_route"] = ""
        clause, params = _set_sql(updates)
        params.update({"bot_id": config_id, "sending": constants.BotSending})
        await conn.execute(
            text(
                "UPDATE bot_interactions SET "
                + clause
                + " WHERE bot_id = :bot_id AND status = :sending"
            ),
            params,
        )

    async def push_resend_bot_interaction(
        self,
        item_id: str,
        actor: int,
        expected_user: int,
        action_key: str,
        reason: str,
    ) -> models.BotInteraction:
        item: models.BotInteraction | None = None
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id"
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            cfg = await self._lock_bot_config(conn, item.bot_id)
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": item_id},
                )
            ).mappings().first()
            if row is None:
                raise BotInteractionNotFoundError(item_id)
            item = interaction_from_row(row)
            if action_key != "" and item.last_action_key == action_key:
                return item
            if cfg is None:
                raise BotDeleted()
            if not cfg.enabled or not cfg.interaction_enabled:
                raise BotStateConflict(item)
            if (
                item.status != constants.BotReplyFailed
                or item.terminal_reason != "route_expired"
                or item.body_purged_at is not None
            ):
                raise BotStateConflict(item)
            binding = (
                await conn.execute(
                    text(
                        "SELECT id FROM bot_user_bindings WHERE id = :id "
                        "AND config_id = :config_id AND user_id = :user_id "
                        "AND user_id > 0 AND target_verified_at IS NOT NULL"
                        + self._lock_clause()
                    ),
                    {
                        "id": bot_identity_id(item.bot_id, item.sender_id),
                        "config_id": item.bot_id,
                        "user_id": expected_user,
                    },
                )
            ).mappings().first()
            if binding is None:
                raise BotPushTargetUnverified()
            item.status = constants.BotReady
            item.delivery_generation += 1
            item.send_key = random_hex(16)
            item.send_route = BotSendRoutePush
            result = await conn.execute(
                text(
                    "UPDATE bot_interactions SET status = :status, "
                    "delivery_generation = :generation, send_key = :send_key, "
                    "send_route = :send_route, reply_route = '', "
                    "route_expires_at_us = 0, send_started_at_us = 0, "
                    "send_attempts = 0, undelivered_retries = 0, "
                    "next_send_at_us = 0, send_lease_until_us = 0, "
                    "lease_owner = '', lease_epoch = 0, terminal_reason = '', "
                    "resent_by = :resent_by, last_action_key = :action_key, "
                    "last_error = :last_error, updated_at = :updated_at "
                    "WHERE id = :id AND status = :failed"
                ),
                {
                    "status": constants.BotReady,
                    "generation": item.delivery_generation,
                    "send_key": item.send_key,
                    "send_route": BotSendRoutePush,
                    "resent_by": actor,
                    "action_key": action_key,
                    "last_error": truncate_bot_detail("人工改用主动单聊发送：" + reason),
                    "updated_at": time_ptr(utc_now()),
                    "id": item_id,
                    "failed": constants.BotReplyFailed,
                },
            )
            if (result.rowcount or 0) != 1:
                raise BotStateConflict(item)
        return item

    # --- retention ---------------------------------------------------------

    async def purge_bot_interactions(
        self, now: dt.datetime, policy: BotRetentionPolicy
    ) -> BotRetentionResult:
        run = _RetentionRun(policy)
        out = BotRetentionResult()
        p = run.policy
        if p.body > dt.timedelta(0):
            cut = now - p.body

            async def pick_body(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_interactions WHERE status IN :statuses "
                        "AND updated_at < :cut AND body_purged_at IS NULL "
                        "ORDER BY updated_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_INTERACTION_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                    return [row_str(row._mapping, "id") for row in rows]

            async def apply_body(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "UPDATE bot_interactions SET content = '', quote = '', "
                        "reply = '', reply_route = '', body_purged_at = :now "
                        "WHERE id IN :ids AND status IN :statuses "
                        "AND updated_at < :cut AND body_purged_at IS NULL"
                    ).bindparams(
                        bindparam("ids", expanding=True),
                        bindparam("statuses", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "now": time_ptr(now),
                            "ids": ids,
                            "statuses": _BOT_INTERACTION_TERMINAL,
                            "cut": time_ptr(cut),
                        },
                    )
                    return result.rowcount or 0

            await run.step(out, "interaction_bodies", pick_body, apply_body)
        if p.record > dt.timedelta(0):
            cut = now - p.record

            async def pick_records(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_interactions WHERE status IN :statuses "
                        "AND updated_at < :cut ORDER BY updated_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_INTERACTION_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                    return [row_str(row._mapping, "id") for row in rows]

            async def apply_records(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "DELETE FROM bot_interactions WHERE id IN :ids "
                        "AND status IN :statuses AND updated_at < :cut"
                    ).bindparams(
                        bindparam("ids", expanding=True),
                        bindparam("statuses", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "ids": ids,
                            "statuses": _BOT_INTERACTION_TERMINAL,
                            "cut": time_ptr(cut),
                        },
                    )
                    return result.rowcount or 0

            await run.step(out, "interactions", pick_records, apply_records)
        if run.err is not None:
            raise run.err
        return out


async def batched_retention(
    policy: BotRetentionPolicy, pick, apply
) -> tuple[int, Exception | None]:
    """Run one retention category: select a batch, apply, repeat while full.

    A short batch (or a failed pick/apply) ends the category, and the counts
    collected so far stay.
    """
    total = 0
    for _ in range(policy.batches):
        try:
            ids = await pick(policy.batch)
        except Exception as err:
            return total, err
        if not ids:
            return total, None
        try:
            total += await apply(ids)
        except Exception as err:
            return total, err
        if len(ids) < policy.batch:
            return total, None
    return total, None


class _RetentionRun:
    """One retention run; the first failure stops the remaining categories."""

    def __init__(self, policy: BotRetentionPolicy) -> None:
        self.policy = policy.normalized()
        self.err: Exception | None = None

    async def step(
        self, out: BotRetentionResult, field: str, pick, apply
    ) -> None:
        if self.err is not None:
            return
        total, err = await batched_retention(self.policy, pick, apply)
        setattr(out, field, total)
        if err is not None:
            self.err = err


__all__ = [
    "BotConnectionLeaseUS",
    "BotConnectionNotFoundError",
    "BotConversationNotFoundError",
    "BotDeleted",
    "BotFenceConfig",
    "BotIdempotentWindowUS",
    "BotInteractionNotFoundError",
    "BotInteractionsRepo",
    "BotLease",
    "BotLeaseLost",
    "BotLeaseLow",
    "BotPushTargetUnverified",
    "BotRetentionPolicy",
    "BotRetentionResult",
    "BotRouteExpired",
    "BotSendLeaseUS",
    "BotSendMinLeaseUS",
    "BotSendOutcome",
    "BotSendPolicy",
    "BotSendRoutePush",
    "BotSendRoutePushChat",
    "BotSendTimeoutUS",
    "BotStateConflict",
    "BotUndeliveredMaxRetries",
    "bot_backoff_us",
    "bot_conversation_id",
    "bot_message_id",
    "cleared_route",
    "connection_from_row",
    "db_clock_override_us",
    "db_now_us",
    "db_now_us_sql",
    "interaction_from_row",
    "is_zero_time",
    "new_bot_session_id",
    "random_hex",
    "set_db_clock_override",
    "truncate_bot_detail",
]