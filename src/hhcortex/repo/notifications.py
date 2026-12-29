"""Notification configurations, deliveries and proactive pushes.

Retention (``PurgeBotNotifications``) reuses the
``BotRetentionPolicy``/``BotRetentionResult`` value objects of
``bot_interactions`` and the shared ``batched_retention`` runner.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import locale
from hhcortex.domain import constants, models
from hhcortex.domain.bot_mentions import bot_mentions_empty, normalize_bot_mentions
from hhcortex.domain.bot_node_question import node_answer_hint
from hhcortex.domain.evolution import is_evolution_replay
from hhcortex.domain.notification import (
    channel_kind,
    effective_write_approval,
    identity_scope,
    is_webhook,
    lease_key,
    receive_slot,
)
from hhcortex.domain.notification_template import (
    notification_text,
    notification_uses_ai,
    render_notification,
    validate_notification_binding,
)
from hhcortex.domain.notification_workflow import (
    build_workflow_notification_result,
    node_reminder_bindings,
    workflow_notifications,
)
from hhcortex.domain.run import node_run_question
from hhcortex.domain.run_eval import run_accepts_approval
from hhcortex.domain.workflow import localized_template
from hhcortex.gofmt import go_quote

from ._db import (
    insert_ignore,
    json_text,
    payload_value,
    time_ptr,
    upsert,
    utc_now,
)
from ._rows import row_get, row_int, row_str, row_time
from .bot_interactions import (
    BotRetentionPolicy,
    BotRetentionResult,
    db_now_us,
    is_zero_time,
    random_hex,
    truncate_bot_detail,
)
from .users import (
    BOT_USER_BINDING_COLUMNS,
    bot_identity_id,
    bot_user_binding_from_row,
    hex_sha256,
    mask_bot_sender,
)

_ZERO_UNIX_MILLI = -62135596800000

_NOTIFICATION_BOT_COLUMNS = (
    "id, project_id, payload, channel, external_app_id, tenant_key, "
    "receive_slot, enabled, interaction_enabled, config_version, "
    "credential_version"
)

_DELIVERY_COLUMNS = (
    "report_request, report_state, report_model, report_error, waiting_policy, "
    "source_type, source_id, source_name, content_source, id, project_id, "
    "bot_id, run_id, node_id, event_type, target_id, target_type, target_name, "
    "mentions, content, status, attempts, attempt, rework_count, "
    "next_attempt_at, lease_until, lease_token, last_error, created_at, "
    "sent_at, send_key, delivery_generation, send_started_at_us, "
    "platform_message_id, confirmed_by, confirmed_at, receipt_source, origin, "
    "origin_user_id"
)

_ORIGIN_COLUMNS = (
    "id, config_id, project_id, conversation_id, chat_type, chat_id, "
    "sender_id, user_id, issue_id, run_id, created_at"
)

# Templates of the messages sent back to the chat a run was started from.
_ORIGIN_TEMPLATES = {
    "waiting": (
        "### 需要人工处理\n需求：{{issue.title}}\nLOOP：{{workflow}}\n"
        "节点：{{node}}\n查看详情：{{url}}"
    ),
    "question": (
        "### 节点需要补充信息\n需求：{{issue.title}}\nLOOP：{{workflow}}\n"
        "节点：{{node}}\n查看详情：{{url}}"
    ),
    "failed": (
        "### 节点失败\n需求：{{issue.title}}\nLOOP：{{workflow}}\n"
        "节点：{{node}}\n原因：{{error}}\n查看详情：{{url}}"
    ),
    "run.succeeded": (
        "### LOOP 已完成\n需求：{{issue.title}}\nLOOP：{{workflow}}\n查看详情：{{url}}"
    ),
    "run.failed": (
        "### LOOP 失败\n需求：{{issue.title}}\nLOOP：{{workflow}}\n"
        "原因：{{error}}\n查看详情：{{url}}"
    ),
}

_ENGLISH_ORIGIN_TEMPLATES = {
    "waiting": (
        "### Human approval needed\nRequirement: {{issue.title}}\n"
        "LOOP: {{workflow}}\nNode: {{node}}\nView details: {{url}}"
    ),
    "question": (
        "### This node needs more information\nRequirement: {{issue.title}}\n"
        "LOOP: {{workflow}}\nNode: {{node}}\nView details: {{url}}"
    ),
    "failed": (
        "### Node failed\nRequirement: {{issue.title}}\nLOOP: {{workflow}}\n"
        "Node: {{node}}\nError: {{error}}\nView details: {{url}}"
    ),
    "run.succeeded": (
        "### LOOP completed\nRequirement: {{issue.title}}\nLOOP: {{workflow}}\n"
        "View details: {{url}}"
    ),
    "run.failed": (
        "### LOOP failed\nRequirement: {{issue.title}}\nLOOP: {{workflow}}\n"
        "Error: {{error}}\nView details: {{url}}"
    ),
}

NOTIFICATION_TERMINAL = [
    "sent",
    "failed",
    "cancelled",
    "expired",
    "target_unavailable",
]

_NOTIFICATION_PENDING_STATUSES = ["pending", "awaiting_authorization"]


# --- errors ----------------------------------------------------------------


class BotConfigChanged(Exception):
    """The expected configVersion no longer matches (``config_changed``)."""

    def __init__(self) -> None:
        super().__init__("config_changed")


class BotImmutableField(Exception):
    """Channel, project or app identity cannot change; create a new one."""

    def __init__(self) -> None:
        super().__init__(
            "机器人渠道、项目和应用标识创建后不可修改，请新建配置"
        )


class BotTenantCandidateMismatch(Exception):
    """Confirmation does not match the recorded candidate."""

    def __init__(self) -> None:
        super().__init__("tenant_candidate_mismatch")


class InteractiveBotAlreadyExists(Exception):
    """One enabled receiving configuration per application."""

    def __init__(self) -> None:
        super().__init__("同一企业微信 Bot 只能有一个启用的对话配置")


class NotificationTargetUnverified(Exception):
    """The sender is not bound to this configuration or not trial verified."""

    def __init__(self) -> None:
        super().__init__("接收成员未绑定或未完成试发验证")


class NotificationBotNotFoundError(LookupError):
    """Notification configuration was not found."""

    def __init__(self, bot_id: str) -> None:
        super().__init__(f"notification bot {bot_id} not found")


class NotificationDeliveryNotFoundError(LookupError):
    """Notification delivery was not found."""

    def __init__(self, delivery_id: str = "") -> None:
        super().__init__(f"notification delivery {delivery_id} not found".strip())


# --- small helpers ---------------------------------------------------------


def _is_duplicate_error(err: BaseException) -> bool:
    """Whether a driver error is a unique-constraint violation."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        orig = getattr(current, "orig", current)
        args = getattr(orig, "args", ()) or ()
        if args and isinstance(args[0], int) and args[0] in (1062, 1586):
            return True
        lowered = str(current).lower()
        if "duplicate" in lowered or "unique" in lowered:
            return True
        current = current.__cause__ or current.__context__
    return False


def _unix_milli(value: dt.datetime | None) -> int:
    if is_zero_time(value):
        return _ZERO_UNIX_MILLI
    assert value is not None
    moment = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
    return int(moment.timestamp() * 1000)


def _keyset(*values: str) -> str:
    return ":".join(values)


# --- notification bot rows -------------------------------------------------


def _row_mapping(row) -> Any:
    """Accept both SQLAlchemy ``Row`` and ``RowMapping``."""
    return getattr(row, "_mapping", row)


def _decode_bot_payload(raw: Any) -> models.NotificationBot:
    """Decode a stored notification payload into its record."""
    if raw is None:
        return models.NotificationBot()
    value = payload_value(raw)
    if value is None:
        return models.NotificationBot()
    return models.NotificationBot.from_wire(value)


def bot_row_values(bot: models.NotificationBot) -> dict[str, Any]:
    """The physical row of a configuration (``botRow``).

    Channel, app identity, tenant, receive slot, flags and versions are
    physical columns written in the same statement as the payload. The
    payload never carries the read-only credential format.
    """
    payload = copy.deepcopy(bot)
    payload.credential_format = ""
    slot: str | None = None
    if bot.enabled and bot.interaction_enabled:
        slot = receive_slot(bot)
    tenant = ""
    if bot.tenant_state == constants.BotTenantLocked:
        tenant = bot.tenant_key
    return {
        "id": bot.id,
        "project_id": bot.project_id,
        "payload": json_text(payload),
        "channel": channel_kind(bot),
        "external_app_id": bot.bot_id,
        "tenant_key": tenant,
        "receive_slot": slot,
        "enabled": bool(bot.enabled),
        "interaction_enabled": bool(bot.interaction_enabled),
        "config_version": bot.config_version,
        "credential_version": bot.credential_version,
    }


def bot_from_row(row) -> models.NotificationBot:
    """Decode one stored row; versions are authoritative in the columns."""
    m = _row_mapping(row)
    bot = _decode_bot_payload(row_get(m, "payload"))
    bot.config_version = row_int(m, "config_version")
    bot.credential_version = row_int(m, "credential_version")
    return bot


def bot_payload_json(bot: models.NotificationBot) -> str:
    """Payload JSON of ``bot`` without read-only derived fields."""
    out = copy.deepcopy(bot)
    out.credential_format = ""
    return json_text(out)


# --- delivery row mapping --------------------------------------------------


def delivery_from_row(row) -> models.NotificationDelivery:
    m = _row_mapping(row)
    return models.NotificationDelivery(
        report_request=row_str(m, "report_request"),
        report_state=row_str(m, "report_state"),
        report_model=row_str(m, "report_model"),
        report_error=row_str(m, "report_error"),
        waiting_policy=row_str(m, "waiting_policy"),
        source_type=row_str(m, "source_type"),
        source_id=row_str(m, "source_id"),
        source_name=row_str(m, "source_name"),
        content_source=row_str(m, "content_source"),
        id=row_str(m, "id"),
        project_id=row_str(m, "project_id"),
        bot_id=row_str(m, "bot_id"),
        run_id=row_str(m, "run_id"),
        node_id=row_str(m, "node_id"),
        event_type=row_str(m, "event_type"),
        target_id=row_str(m, "target_id"),
        target_type=row_str(m, "target_type"),
        target_name=row_str(m, "target_name"),
        mentions=row_str(m, "mentions"),
        content=row_str(m, "content"),
        status=row_str(m, "status"),
        attempts=row_int(m, "attempts"),
        attempt=row_int(m, "attempt"),
        rework_count=row_int(m, "rework_count"),
        next_attempt_at=row_time(m, "next_attempt_at"),
        lease_until=row_time(m, "lease_until"),
        lease_token=row_str(m, "lease_token"),
        last_error=row_str(m, "last_error"),
        created_at=row_time(m, "created_at"),
        sent_at=row_time(m, "sent_at"),
        send_key=row_str(m, "send_key"),
        delivery_generation=row_int(m, "delivery_generation"),
        send_started_at_us=row_int(m, "send_started_at_us"),
        platform_message_id=row_str(m, "platform_message_id"),
        confirmed_by=row_int(m, "confirmed_by"),
        confirmed_at=row_time(m, "confirmed_at"),
        receipt_source=row_str(m, "receipt_source"),
        origin=row_str(m, "origin"),
        origin_user_id=row_int(m, "origin_user_id"),
    )


def delivery_values(item: models.NotificationDelivery) -> dict[str, Any]:
    return {
        "report_request": item.report_request,
        "report_state": item.report_state,
        "report_model": item.report_model,
        "report_error": item.report_error,
        "waiting_policy": item.waiting_policy,
        "source_type": item.source_type,
        "source_id": item.source_id,
        "source_name": item.source_name,
        "content_source": item.content_source,
        "id": item.id,
        "project_id": item.project_id,
        "bot_id": item.bot_id,
        "run_id": item.run_id,
        "node_id": item.node_id,
        "event_type": item.event_type,
        "target_id": item.target_id,
        "target_type": item.target_type,
        "target_name": item.target_name,
        "mentions": item.mentions,
        "content": item.content,
        "status": item.status,
        "attempts": item.attempts,
        "attempt": item.attempt,
        "rework_count": item.rework_count,
        "next_attempt_at": time_ptr(item.next_attempt_at),
        "lease_until": time_ptr(item.lease_until),
        "lease_token": item.lease_token,
        "last_error": item.last_error,
        "created_at": time_ptr(item.created_at),
        "sent_at": time_ptr(item.sent_at),
        "send_key": item.send_key,
        "delivery_generation": item.delivery_generation,
        "send_started_at_us": item.send_started_at_us,
        "platform_message_id": item.platform_message_id,
        "confirmed_by": item.confirmed_by,
        "confirmed_at": time_ptr(item.confirmed_at),
        "receipt_source": item.receipt_source,
        "origin": item.origin,
        "origin_user_id": item.origin_user_id,
    }


def _set_sql(updates: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    columns = sorted(updates)
    params: dict[str, Any] = {}
    for name in columns:
        value = updates[name]
        params[f"u_{name}"] = (
            time_ptr(value) if isinstance(value, dt.datetime) else value
        )
    clause = ", ".join(f"{name} = :u_{name}" for name in columns)
    return clause, params


# --- pure notification helpers ---------------------------------------------


def notification_event_selected(binding: models.NotificationBinding, event: str) -> bool:
    return event in (binding.events or [])


def notification_status(trigger: str, scope: str, lang: str = "") -> str:
    if trigger == "succeeded":
        return scope + locale.text(lang, "已完成", " completed")
    if trigger == "failed":
        return scope + locale.text(lang, "失败", " failed")
    return locale.text(lang, "需要人工处理", "Human action needed")


def notification_trigger(event_type: str) -> str:
    if event_type in ("node.succeeded", "gate.approved"):
        return "succeeded"
    if event_type in ("node.failed", "agent.turns.declined"):
        return "failed"
    if event_type in (
        "approval.waiting",
        "gate.waiting",
        "agent.turns.exhausted",
        "agent.loop.exhausted",
        "node.paused",
    ):
        return "waiting"
    return ""


def notification_run_project(run: models.Run) -> str:
    if run.execution_context.project_id:
        return run.execution_context.project_id
    return run.workflow_snapshot.project_id


def run_has_node_failure_event(events: list[models.RunEvent]) -> bool:
    for event in events:
        if notification_trigger(event.type) == "failed" and event.node_id != "":
            return True
    return False


def approval_reminder_time(
    run: models.Run, event: models.RunEvent, trigger: str
) -> dt.datetime | None:
    node = run.nodes.get(event.node_id)
    if (
        trigger != "waiting"
        or event.node_id == ""
        or node is None
        or node.status != "waiting_approval"
        or not run_accepts_approval(run)
    ):
        return None
    start = event.timestamp
    if is_zero_time(start):
        start = utc_now()
    assert start is not None
    return start + dt.timedelta(hours=1)


def run_notification_bindings(
    run: models.Run, node: models.WorkflowNode, run_trigger: str
) -> list[models.NotificationBinding]:
    """Bindings evaluated for one node of a run.

    Workflow nodes use the LOOP reminder bindings; the synthetic LOOP-level
    node (empty ID) uses its own bindings, falling back to run-scoped "failed"
    reminders when the run failed without any node failure event.
    """
    lang = run.execution_context.language
    if node.id != "":
        bindings = node_reminder_bindings(
            workflow_notifications(run.workflow_snapshot), lang
        )
        if node.notification_mentions is not None and not bot_mentions_empty(
            node.notification_mentions
        ):
            for binding in bindings:
                binding.mentions = copy.deepcopy(node.notification_mentions)
        return bindings
    # Setup/runtime failures may end a LOOP without a node failure event.
    if run_trigger != "failed" or run_has_node_failure_event(run.events):
        return list(node.notifications)
    bindings = node_reminder_bindings(node.notifications, lang)
    for binding in bindings:
        binding.scope = "run"
        binding.events = ["failed"]
    return bindings


# --- run chat origins (read-only helpers) ----------------------------------


def _origin_from_row(row) -> models.BotChatOrigin:
    m = _row_mapping(row)
    return models.BotChatOrigin(
        id=row_str(m, "id"),
        config_id=row_str(m, "config_id"),
        project_id=row_str(m, "project_id"),
        conversation_id=row_str(m, "conversation_id"),
        chat_type=row_str(m, "chat_type"),
        chat_id=row_str(m, "chat_id"),
        sender_id=row_str(m, "sender_id"),
        user_id=row_int(m, "user_id"),
        issue_id=row_str(m, "issue_id"),
        run_id=row_str(m, "run_id"),
        created_at=row_time(m, "created_at"),
    )


async def bot_run_origin(conn, run_id: str) -> models.BotChatOrigin | None:
    """The chat a run was started from."""
    if run_id == "":
        return None
    row = (
        await conn.execute(
            text(
                f"SELECT {_ORIGIN_COLUMNS} FROM bot_chat_origins "
                "WHERE id = :id LIMIT 1"
            ),
            {"id": hex_sha256("run\x00" + run_id)},
        )
    ).mappings().first()
    return None if row is None else _origin_from_row(row)


async def bot_start_origin(
    conn, run: models.Run
) -> models.BotChatOrigin | None:
    """The chat a top-level run names as its start."""
    exec_ctx = run.execution_context
    if (
        exec_ctx.bot_origin_id == ""
        or exec_ctx.parent_run_id != ""
        or exec_ctx.issue_id == ""
    ):
        return None
    row = (
        await conn.execute(
            text(
                f"SELECT {_ORIGIN_COLUMNS} FROM bot_chat_origins "
                "WHERE id = :id AND issue_id = :issue_id LIMIT 1"
            ),
            {"id": exec_ctx.bot_origin_id, "issue_id": exec_ctx.issue_id},
        )
    ).mappings().first()
    return None if row is None else _origin_from_row(row)


class NotificationsRepo:
    """NotificationsRepo owns notification Bots, deliveries and pushes."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        users,
        projects,
        issues,
        interactions,
    ) -> None:
        self.engine = engine
        self.users = users
        self.projects = projects
        self.issues = issues
        self.interactions = interactions
        self._write_lock = asyncio.Lock()
        self._mysql_skip_locked: bool | None = None

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    async def _supports_skip_locked(self, conn: Any) -> bool:
        if not self._is_mysql():
            return False
        if self._mysql_skip_locked is None:
            raw = (await conn.execute(text("SELECT VERSION()"))).scalar()
            version = str(raw or "").strip().lower()
            major = minor = 0
            try:
                parts = version.split(".")
                major = int(parts[0])
                minor = int(parts[1]) if len(parts) > 1 else 0
            except (ValueError, IndexError):
                pass
            self._mysql_skip_locked = (major, minor) >= (8, 0) or (
                "mariadb" in version and (major, minor) >= (10, 6)
            )
        return self._mysql_skip_locked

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

    # --- configuration rows -------------------------------------------------

    async def _bot_row(self, conn, bot_id: str, *, locked: bool = False):
        sql = (
            f"SELECT {_NOTIFICATION_BOT_COLUMNS} FROM notification_bots "
            "WHERE id = :id LIMIT 1"
        )
        if locked:
            sql = (
                f"SELECT {_NOTIFICATION_BOT_COLUMNS} FROM notification_bots "
                "WHERE id = :id" + self._lock_clause()
            )
        return (await conn.execute(text(sql), {"id": bot_id})).mappings().first()

    async def _decode_bots(self, rows) -> list[models.NotificationBot]:
        ids = [row_str(_row_mapping(row), "id") for row in rows]
        formats = await self.users.bot_credential_formats(ids)
        out: list[models.NotificationBot] = []
        for row in rows:
            bot = bot_from_row(row)
            bot.credential_format = formats.get(bot.id, "")
            if (
                bot.target is not None
                and channel_kind(bot) != constants.BotChannelWeCom
                and not is_webhook(bot)
            ):
                # The verification lives on the target's binding: revocation
                # or re-binding clears it, so read it instead of the snapshot.
                target = copy.deepcopy(bot.target)
                target.verified_at = None
                try:
                    binding = await self.bot_push_target(bot, target.id)
                except NotificationTargetUnverified:
                    binding = None
                if binding is not None:
                    target.verified_at = binding.target_verified_at
                bot.target = target
            out.append(bot)
        return out

    async def notification_bots(
        self, project_id: str
    ) -> list[models.NotificationBot]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_NOTIFICATION_BOT_COLUMNS} FROM notification_bots "
                        "WHERE project_id = :project ORDER BY id"
                    ),
                    {"project": project_id},
                )
            ).mappings().fetchall()
        return await self._decode_bots(rows)

    async def notification_bot(self, bot_id: str) -> models.NotificationBot:
        async with self.engine.connect() as conn:
            row = await self._bot_row(conn, bot_id)
        if row is None:
            raise NotificationBotNotFoundError(bot_id)
        bots = await self._decode_bots([row])
        return bots[0]

    # --- saving configurations ---------------------------------------------

    async def save_notification_bot(
        self, bot: models.NotificationBot, secret: str
    ) -> None:
        """Save without an expected version (internal callers and tests)."""
        await self.save_notification_bot_checked(bot, secret, None)

    async def save_notification_bot_checked(
        self,
        bot: models.NotificationBot,
        secret: str,
        expected_version: int | None = None,
    ) -> models.NotificationBot:
        """Preserve creation metadata and tenant state, enforce immutable
        fields and the expected configVersion, bump versions, keep one
        receiving configuration per application, and atomically replace the
        sealed credential when a secret is provided.
        """
        out = copy.deepcopy(bot)
        await self._save_notification_bot(out, secret, expected_version)
        return out

    async def _save_notification_bot(
        self,
        b: models.NotificationBot,
        secret: str,
        expected_version: int | None,
    ) -> None:
        async with self._write_tx() as conn:
            old = await self._bot_row(conn, b.id, locked=True)
            if old is not None:
                prior = bot_from_row(old)
                old_version = row_int(_row_mapping(old), "config_version")
                if expected_version is not None and expected_version != old_version:
                    raise BotConfigChanged()
                if channel_kind(prior) != channel_kind(b) or (
                    channel_kind(prior) != constants.BotChannelWeCom
                    and prior.bot_id != b.bot_id
                ):
                    raise BotImmutableField()
                b.created_at = prior.created_at
                b.owner_id = prior.owner_id
                b.project_id = prior.project_id
                b.channel = prior.channel
                expected, expected_by = b.tenant_expected, b.tenant_expected_by
                b.tenant_key, b.tenant_name = prior.tenant_key, prior.tenant_name
                b.tenant_state, b.tenant_candidate = (
                    prior.tenant_state,
                    copy.deepcopy(prior.tenant_candidate),
                )
                b.tenant_confirmed_by, b.tenant_confirmed_at = (
                    prior.tenant_confirmed_by,
                    prior.tenant_confirmed_at,
                )
                b.tenant_expected, b.tenant_expected_by = (
                    prior.tenant_expected,
                    prior.tenant_expected_by,
                )
                # An administrator may correct the expected enterprise (for
                # example after a conflict) until the scope is locked; the
                # next trusted event is then checked afresh.
                if (
                    expected != ""
                    and expected != prior.tenant_expected
                    and prior.tenant_state != constants.BotTenantLocked
                ):
                    b.tenant_expected, b.tenant_expected_by = expected, expected_by
                    b.tenant_candidate = None
                    b.tenant_state = constants.BotTenantAwaiting
                b.config_version = old_version + 1
                b.credential_version = row_int(
                    _row_mapping(old), "credential_version"
                )
                if (
                    prior.enabled
                    and prior.interaction_enabled
                    and not (b.enabled and b.interaction_enabled)
                ):
                    await self.interactions.stop_bot_interactions(
                        conn, b.id, lease_key(prior), False
                    )
                if prior.enabled and not b.enabled:
                    await self.stop_notification_deliveries(conn, b.id, False)
                if not (b.enabled and b.interaction_enabled) or (
                    effective_write_approval(b) != constants.BotWriteConfirm
                ):
                    await self.users._cancel_bot_drafts_where(
                        conn,
                        "机器人已停用对话或不再使用网页确认",
                        "config_id = :config",
                        {"config": b.id},
                    )
            else:
                b.config_version = 1
                b.credential_version = 0
                if (
                    channel_kind(b) != constants.BotChannelWeCom
                    and not is_webhook(b)
                    and b.tenant_state == ""
                ):
                    b.tenant_state = constants.BotTenantAwaiting
            if secret != "":
                b.credential_version += 1
            if is_zero_time(b.created_at):
                b.created_at = utc_now()
            if b.enabled and b.interaction_enabled:
                # Serializes registering the same application; the receiver
                # later claims this connection row.
                await self.interactions.lock_bot_definition(conn, lease_key(b))
                taken = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM notification_bots "
                            "WHERE receive_slot = :slot AND id <> :id"
                        ),
                        {"slot": receive_slot(b), "id": b.id},
                    )
                ).scalar()
                if int(taken or 0) > 0 or await self._legacy_interactive_peer(conn, b):
                    raise InteractiveBotAlreadyExists()
            b.updated_at = utc_now()
            try:
                await upsert(
                    conn,
                    "notification_bots",
                    bot_row_values(b),
                    is_mysql=self._is_mysql(),
                )
            except RuntimeError as err:
                if _is_duplicate_error(err):
                    raise InteractiveBotAlreadyExists() from err
                raise
            if secret != "":
                await self.users.put_bot_credential(
                    conn, b.id, channel_kind(b), secret
                )

    async def _legacy_interactive_peer(
        self, conn, b: models.NotificationBot
    ) -> bool:
        """Rows not yet backfilled by migration 036 (receive_slot NULL,
        config_version 0) so the uniqueness rule holds during the upgrade."""
        rows = (
            await conn.execute(
                text(
                    f"SELECT {_NOTIFICATION_BOT_COLUMNS} FROM notification_bots "
                    "WHERE id <> :id AND config_version = 0"
                ),
                {"id": b.id},
            )
        ).mappings().fetchall()
        for row in rows:
            try:
                other = bot_from_row(row)
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            if (
                other.enabled
                and other.interaction_enabled
                and receive_slot(other) == receive_slot(b)
            ):
                return True
        return False

    # --- tenant scope -------------------------------------------------------

    async def record_bot_tenant_candidate(
        self, bot_id: str, tenant_key: str, event_id: str, credential_version: int
    ) -> str:
        """Store the enterprise scope seen on a trusted event of an unlocked
        configuration. It never changes config_version, so an administrator
        page holding the version stays valid and the receiver does not
        reconnect. A different second candidate moves the state to conflict.
        """
        async with self._write_tx() as conn:
            row = await self._bot_row(conn, bot_id, locked=True)
            if row is None:
                raise NotificationBotNotFoundError(bot_id)
            b = bot_from_row(row)
            if (
                b.tenant_state != constants.BotTenantLocked
                and b.tenant_expected != ""
            ):
                return await self._check_expected_tenant(
                    conn, row, b, tenant_key, event_id, credential_version
                )
            if b.tenant_state == constants.BotTenantLocked:
                return b.tenant_state
            if (
                b.tenant_candidate is None
                or b.tenant_candidate.credential_version != credential_version
            ):
                b.tenant_candidate = models.TenantCandidate(
                    tenant_key=tenant_key,
                    event_id=truncate_bot_detail(event_id),
                    received_at=utc_now(),
                    credential_version=credential_version,
                )
                b.tenant_state = constants.BotTenantAwaiting
            elif b.tenant_candidate.tenant_key == tenant_key:
                return b.tenant_state
            else:
                b.tenant_candidate.conflict = tenant_key
                b.tenant_state = constants.BotTenantConflict
            b.credential_format = ""
            await conn.execute(
                text(
                    "UPDATE notification_bots SET payload = :payload "
                    "WHERE id = :id"
                ),
                {"payload": json_text(b), "id": bot_id},
            )
            return b.tenant_state

    async def _check_expected_tenant(
        self,
        conn,
        row,
        b: models.NotificationBot,
        tenant_key: str,
        event_id: str,
        credential_version: int,
    ) -> str:
        """Lock the scope at once for an administrator-entered enterprise
        (DingTalk CorpId); a trusted event from another enterprise records a
        conflict and is not processed.
        """
        if b.tenant_state == constants.BotTenantConflict:
            # Two enterprises were seen; only an administrator correction or
            # rediscovery reopens the check.
            return b.tenant_state
        at = utc_now()
        b.credential_format = ""
        if tenant_key == b.tenant_expected:
            b.tenant_candidate = models.TenantCandidate(
                tenant_key=tenant_key,
                event_id=truncate_bot_detail(event_id),
                received_at=at,
                credential_version=credential_version,
            )
            b.tenant_key = tenant_key
            b.tenant_state = constants.BotTenantLocked
            b.tenant_confirmed_by = b.tenant_expected_by
            b.tenant_confirmed_at = at
            b.config_version = row_int(_row_mapping(row), "config_version") + 1
            await conn.execute(
                text(
                    "UPDATE notification_bots SET payload = :payload, "
                    "tenant_key = :tenant_key, config_version = :config_version "
                    "WHERE id = :id"
                ),
                {
                    "payload": json_text(b),
                    "tenant_key": tenant_key,
                    "config_version": b.config_version,
                    "id": row_str(_row_mapping(row), "id"),
                },
            )
            return constants.BotTenantLocked
        b.tenant_candidate = models.TenantCandidate(
            tenant_key=b.tenant_expected,
            event_id=truncate_bot_detail(event_id),
            received_at=at,
            credential_version=credential_version,
            conflict=tenant_key,
        )
        b.tenant_state = constants.BotTenantConflict
        await conn.execute(
            text(
                "UPDATE notification_bots SET payload = :payload WHERE id = :id"
            ),
            {"payload": json_text(b), "id": row_str(_row_mapping(row), "id")},
        )
        return constants.BotTenantConflict

    async def confirm_bot_tenant(
        self, bot_id: str, tenant_key: str, expected_version: int, actor: int
    ) -> models.NotificationBot:
        """Lock the candidate enterprise scope. The candidate must match the
        posted value and come from the current credential version; the
        expected configVersion guards concurrent edits. Locking bumps
        config_version but not the connection fingerprint.
        """
        async with self._write_tx() as conn:
            row = await self._bot_row(conn, bot_id, locked=True)
            if row is None:
                raise NotificationBotNotFoundError(bot_id)
            b = bot_from_row(row)
            if row_int(_row_mapping(row), "config_version") != expected_version:
                raise BotConfigChanged()
            candidate = b.tenant_candidate
            if (
                b.tenant_state != constants.BotTenantAwaiting
                or candidate is None
                or candidate.conflict != ""
                or candidate.tenant_key != tenant_key
                or candidate.credential_version
                != row_int(_row_mapping(row), "credential_version")
            ):
                raise BotTenantCandidateMismatch()
            at = utc_now()
            b.tenant_key = tenant_key
            b.tenant_state = constants.BotTenantLocked
            b.tenant_confirmed_by = actor
            b.tenant_confirmed_at = at
            b.config_version = row_int(_row_mapping(row), "config_version") + 1
            b.updated_at = at
            await conn.execute(
                text(
                    "UPDATE notification_bots SET payload = :payload, "
                    "tenant_key = :tenant_key, config_version = :config_version "
                    "WHERE id = :id"
                ),
                {
                    "payload": bot_payload_json(b),
                    "tenant_key": tenant_key,
                    "config_version": b.config_version,
                    "id": bot_id,
                },
            )
            return b

    async def set_bot_tenant_name(self, bot_id: str, name: str) -> None:
        """Store the display-only enterprise name."""
        async with self._write_tx() as conn:
            row = await self._bot_row(conn, bot_id, locked=True)
            if row is None:
                raise NotificationBotNotFoundError(bot_id)
            b = bot_from_row(row)
            b.tenant_name = truncate_bot_detail(name)
            await conn.execute(
                text(
                    "UPDATE notification_bots SET payload = :payload "
                    "WHERE id = :id"
                ),
                {"payload": bot_payload_json(b), "id": bot_id},
            )

    async def rediscover_bot_tenant(
        self, bot_id: str, expected_version: int
    ) -> models.NotificationBot:
        """Clear an unlocked candidate (for example after a conflict) so the
        next trusted event is recorded afresh."""
        async with self._write_tx() as conn:
            row = await self._bot_row(conn, bot_id, locked=True)
            if row is None:
                raise NotificationBotNotFoundError(bot_id)
            b = bot_from_row(row)
            if row_int(_row_mapping(row), "config_version") != expected_version:
                raise BotConfigChanged()
            if (
                b.tenant_state == constants.BotTenantLocked
                or channel_kind(b) == constants.BotChannelWeCom
            ):
                raise BotTenantCandidateMismatch()
            b.tenant_candidate = None
            b.tenant_state = constants.BotTenantAwaiting
            b.config_version = row_int(_row_mapping(row), "config_version") + 1
            await conn.execute(
                text(
                    "UPDATE notification_bots SET payload = :payload, "
                    "config_version = :config_version WHERE id = :id"
                ),
                {
                    "payload": bot_payload_json(b),
                    "config_version": b.config_version,
                    "id": bot_id,
                },
            )
            return b

    async def set_notification_bot_health(
        self, bot_id: str, health: str
    ) -> None:
        async with self._write_tx() as conn:
            row = await self._bot_row(conn, bot_id, locked=True)
            if row is None:
                raise NotificationBotNotFoundError(bot_id)
            b = _decode_bot_payload(row_get(_row_mapping(row), "payload"))
            now = utc_now()
            b.health = health
            b.last_checked_at = now
            b.credential_format = ""
            await conn.execute(
                text(
                    "UPDATE notification_bots SET payload = :payload "
                    "WHERE id = :id"
                ),
                {"payload": json_text(b), "id": bot_id},
            )

    # --- deleting configurations -------------------------------------------

    async def delete_notification_bot(self, bot_id: str) -> None:
        """Remove the configuration and its credential, and stop its work in
        the lock order configuration -> connection -> interactions/deliveries:
        unsent work is cancelled; anything in flight becomes reply_unknown /
        send_unknown for manual review.
        """
        async with self._write_tx() as conn:
            row = await self._bot_row(conn, bot_id, locked=True)
            if row is None:
                raise NotificationBotNotFoundError(bot_id)
            b = bot_from_row(row)
            await self.interactions.stop_bot_interactions(
                conn, bot_id, lease_key(b), True
            )
            await self.stop_notification_deliveries(conn, bot_id, True)
            await self.users.revoke_bot_config_identities(conn, b)
            await conn.execute(
                text("DELETE FROM notification_bots WHERE id = :id"),
                {"id": bot_id},
            )
            await self.users.delete_bot_credential(conn, bot_id)

    async def stop_notification_deliveries(
        self, conn, bot_id: str, deleted: bool
    ) -> None:
        """In-flight sends become send_unknown; on delete every other unsent
        delivery is cancelled. Disable leaves pending work for the worker,
        which cancels it when it sees the disabled Bot.
        """
        reason = "机器人在发送过程中被停用，送达结果待核对"
        if deleted:
            reason = "机器人在发送过程中被删除，送达结果待核对"
        await conn.execute(
            text(
                "UPDATE notification_deliveries SET status = 'send_unknown', "
                "last_error = :reason, lease_token = '', lease_until = NULL "
                "WHERE bot_id = :bot AND status = 'sending'"
            ),
            {"reason": reason, "bot": bot_id},
        )
        if not deleted:
            return
        await conn.execute(
            text(
                "UPDATE notification_deliveries SET status = 'cancelled', "
                "last_error = '机器人已删除', lease_token = '', "
                "lease_until = NULL WHERE bot_id = :bot AND status IN :statuses"
            ).bindparams(bindparam("statuses", expanding=True)),
            {
                "bot": bot_id,
                "statuses": [
                    "pending",
                    "failed",
                    "awaiting_authorization",
                    "target_unavailable",
                ],
            },
        )

    # --- deliveries ---------------------------------------------------------

    async def notification_deliveries(
        self, project_id: str
    ) -> list[models.NotificationDelivery]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_DELIVERY_COLUMNS} FROM notification_deliveries "
                        "WHERE project_id = :project "
                        "ORDER BY created_at DESC LIMIT 100"
                    ),
                    {"project": project_id},
                )
            ).mappings().fetchall()
        return [delivery_from_row(row) for row in rows]

    async def notification_delivery(
        self, delivery_id: str
    ) -> models.NotificationDelivery:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DELIVERY_COLUMNS} FROM notification_deliveries "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": delivery_id},
                )
            ).mappings().first()
        if row is None:
            raise NotificationDeliveryNotFoundError(delivery_id)
        return delivery_from_row(row)

    async def create_notification_delivery(
        self, item: models.NotificationDelivery
    ) -> None:
        item = copy.deepcopy(item)
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "INSERT INTO notification_deliveries ("
                    + _DELIVERY_COLUMNS
                    + ") VALUES ("
                    + ", ".join(f":{name.strip()}" for name in _DELIVERY_COLUMNS.split(","))
                    + ")"
                ),
                delivery_values(item),
            )

    async def claim_notification(
        self, now: dt.datetime, token: str
    ) -> models.NotificationDelivery | None:
        async with self._write_tx() as conn:
            if await self._supports_skip_locked(conn):
                lock = " FOR UPDATE SKIP LOCKED"
            else:
                lock = self._lock_clause()
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DELIVERY_COLUMNS} FROM notification_deliveries "
                        "WHERE (status = :pending AND next_attempt_at <= :now) OR "
                        "(status = :sending AND lease_until < :now) "
                        "ORDER BY created_at LIMIT 1" + lock
                    ),
                    {"pending": "pending", "sending": "sending", "now": time_ptr(now)},
                )
            ).mappings().first()
            if row is None:
                return None
            item = delivery_from_row(row)
            until = now + dt.timedelta(minutes=2)
            if item.report_state == "pending":
                until = now + dt.timedelta(minutes=5)
            result = await conn.execute(
                text(
                    "UPDATE notification_deliveries SET status = 'sending', "
                    "lease_until = :until, lease_token = :token, "
                    "attempts = :attempts WHERE id = :id AND status = :status "
                    "AND attempts = :old_attempts"
                ),
                {
                    "until": time_ptr(until),
                    "token": token,
                    "attempts": item.attempts + 1,
                    "id": item.id,
                    "status": item.status,
                    "old_attempts": item.attempts,
                },
            )
            if (result.rowcount or 0) != 1:
                return None
            item.status = "sending"
            item.lease_token = token
            item.lease_until = until
            item.attempts += 1
            return item

    async def finish_notification(
        self,
        item: models.NotificationDelivery,
        status: str,
        detail: str,
        next_attempt: dt.datetime | None,
    ) -> None:
        updates: dict[str, Any] = {
            "status": status,
            "last_error": detail,
            "next_attempt_at": next_attempt,
            "lease_until": None,
            "lease_token": "",
        }
        if status == "sent":
            updates["sent_at"] = utc_now()
        clause, params = _set_sql(updates)
        params.update(
            {
                "id": item.id,
                "sending": "sending",
                "token": item.lease_token,
            }
        )
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE notification_deliveries SET "
                    + clause
                    + " WHERE id = :id AND status = :sending "
                    "AND lease_token = :token"
                ),
                params,
            )

    async def retry_notification(self, project_id: str, delivery_id: str) -> None:
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE notification_deliveries SET status = 'pending', "
                    "attempts = 0, next_attempt_at = :now, last_error = '', "
                    "send_key = '', "
                    "delivery_generation = delivery_generation + 1, "
                    "send_started_at_us = 0 "
                    "WHERE id = :id AND project_id = :project AND "
                    "(content_source IS NULL OR content_source NOT IN ('invalid', 'purged')) "
                    "AND status IN :statuses"
                ).bindparams(bindparam("statuses", expanding=True)),
                {
                    "now": time_ptr(utc_now()),
                    "id": delivery_id,
                    "project": project_id,
                    "statuses": [
                        "failed",
                        "awaiting_authorization",
                        "target_unavailable",
                        "send_unknown",
                    ],
                },
            )
            if (result.rowcount or 0) == 0:
                raise NotificationDeliveryNotFoundError(delivery_id)

    async def chat_waiting_deliveries(
        self, bot_id: str, target_type: str, target_id: str, since: dt.datetime
    ) -> list[models.NotificationDelivery]:
        """Waiting-node messages a Bot sent to one conversation since a time,
        oldest first."""
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_DELIVERY_COLUMNS} FROM notification_deliveries "
                        "WHERE bot_id = :bot AND event_type = 'waiting' "
                        "AND node_id <> '' AND target_type = :target_type "
                        "AND target_id = :target_id AND created_at >= :since "
                        "AND status IN :statuses "
                        "ORDER BY created_at, id LIMIT 50"
                    ).bindparams(bindparam("statuses", expanding=True)),
                    {
                        "bot": bot_id,
                        "target_type": target_type,
                        "target_id": target_id,
                        "since": time_ptr(since),
                        "statuses": ["pending", "sending", "sent"],
                    },
                )
            ).mappings().fetchall()
        return [delivery_from_row(row) for row in rows]

    async def notification_delivery_by_platform_message(
        self, bot_id: str, platform_message_id: str
    ) -> models.NotificationDelivery | None:
        """The delivery a Bot sent as the given platform message."""
        if platform_message_id == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DELIVERY_COLUMNS} FROM notification_deliveries "
                        "WHERE bot_id = :bot AND platform_message_id = :message "
                        "LIMIT 1"
                    ),
                    {"bot": bot_id, "message": platform_message_id},
                )
            ).mappings().first()
        return None if row is None else delivery_from_row(row)

    async def interactive_notification_bots(
        self,
    ) -> list[models.NotificationBot]:
        """Receiving configurations by the physical columns that lease fencing
        also reads. Rows not yet backfilled by migration 036 are skipped; see
        :meth:`unmigrated_notification_bots`.
        """
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_NOTIFICATION_BOT_COLUMNS} FROM notification_bots "
                        "WHERE enabled = :enabled AND interaction_enabled = :interaction "
                        "AND config_version > 0 ORDER BY id"
                    ),
                    {"enabled": True, "interaction": True},
                )
            ).mappings().fetchall()
        return await self._decode_bots(rows)

    async def unmigrated_notification_bots(self) -> int:
        """Configurations whose physical columns were never backfilled
        (config_version = 0)."""
        async with self.engine.connect() as conn:
            value = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM notification_bots "
                        "WHERE config_version = 0"
                    )
                )
            ).scalar()
        return int(value or 0)

    # --- enqueueing ---------------------------------------------------------

    async def _notification_project_name(self, conn, project_id: str) -> str:
        project = await self.projects.project_in_tx(conn, project_id)
        if project is not None:
            return project.name
        return project_id

    async def _save_notification_delivery(
        self, conn, item: models.NotificationDelivery, reminder_at: dt.datetime | None
    ) -> None:
        await insert_ignore(
            conn,
            "notification_deliveries",
            delivery_values(item),
            is_mysql=self._is_mysql(),
        )
        if (
            is_zero_time(reminder_at)
            or item.status != "pending"
            or item.event_type != "waiting"
            or item.waiting_policy == "event"
        ):
            return
        # A workflow binding and its originating chat can address the same
        # recipient. Keep just one reminder per recipient and approval round.
        key = (
            f"waiting-reminder:{go_quote(item.run_id)}:{go_quote(item.node_id)}:"
            f"{item.attempt}:{item.rework_count}:{go_quote(item.bot_id)}:"
            f"{go_quote(item.target_type)}:{go_quote(item.target_id)}"
        )
        reminder = copy.deepcopy(item)
        reminder.id = hex_sha256(key)
        reminder.event_type = constants.NotificationEventWaitingReminder
        reminder.content = "该节点已等待人工处理至少 1 小时。\n\n" + item.content
        reminder.next_attempt_at = reminder_at
        await insert_ignore(
            conn,
            "notification_deliveries",
            delivery_values(reminder),
            is_mysql=self._is_mysql(),
        )

    async def enqueue_run_notifications(
        self,
        conn,
        run: models.Run,
        event: models.RunEvent,
        seq: int,
    ) -> None:
        """Shares the run write transaction and freezes rendered content."""
        # Evolution replays validate an asset candidate; nobody should be paged.
        if is_evolution_replay(run.execution_context):
            return
        project_id = notification_run_project(run)
        node_trigger = notification_trigger(event.type)
        run_trigger = {
            "run.succeeded": "succeeded",
            "run.failed": "failed",
        }.get(event.type, "")
        if node_trigger == "" and run_trigger == "":
            return
        reminder_at = approval_reminder_time(run, event, node_trigger)
        lang = run.execution_context.language or ""
        # Work on a value copy of the run; localizing the snapshot stays local.
        run = copy.deepcopy(run)
        run.workflow_snapshot = localized_template(run.workflow_snapshot, lang)
        nodes = list(run.workflow_snapshot.nodes)
        nodes.append(
            models.WorkflowNode(
                type="agent",
                notifications=workflow_notifications(run.workflow_snapshot),
            )
        )
        for node in nodes:
            for binding in run_notification_bindings(run, node, run_trigger):
                trigger = node_trigger
                node_id = node.id
                label_prefix = locale.text(lang, "节点", "Node")
                if binding.scope == "run":
                    trigger = run_trigger
                    node_id = ""
                    label_prefix = "LOOP"
                elif event.node_id != node.id:
                    continue
                if trigger == "" or not notification_event_selected(
                    binding, trigger
                ):
                    continue
                values: dict[str, str] = {
                    "project": await self._notification_project_name(
                        conn, project_id
                    ),
                    "workflow": run.workflow_snapshot.name,
                    "node": node.name,
                    "input": run.input,
                    "status": notification_status(trigger, label_prefix, lang),
                    "issue.title": locale.text(
                        lang, "未关联需求", "No linked requirement"
                    ),
                }
                if run.execution_context.issue_id != "":
                    issue = await self.issues.issue_in_tx(
                        conn, run.execution_context.issue_id
                    )
                    if issue is not None and issue.project_id == project_id:
                        values["issue.title"] = issue.title
                        values["issue.id"] = issue.id
                values["error"] = event.message
                result = ""
                attempt, rework = 0, 0
                nr = run.nodes.get(node.id)
                if nr is not None:
                    result = nr.output
                    if nr.error != "":
                        values["error"] = nr.error
                    attempt = nr.attempt
                    rework = nr.rework_count
                source_name = node.name
                if binding.scope == "run":
                    source_name = run.workflow_snapshot.name
                    result = build_workflow_notification_result(run)
                    values["node"] = locale.text(lang, "全部节点", "All nodes")
                item = models.NotificationDelivery(
                    project_id=project_id,
                    bot_id=binding.bot_id,
                    run_id=run.id,
                    node_id=node_id,
                    event_type=trigger,
                    attempt=attempt,
                    rework_count=rework,
                    source_type="run",
                    source_id=run.id,
                    source_name=source_name,
                )
                key = f"run:{run.id}:{seq}:{binding.bot_id}"
                context = models.NotificationContext(
                    language=lang,
                    values=values,
                    result=result,
                    fallback=(
                        source_name
                        + locale.text(lang, "：", ": ")
                        + values["status"]
                        + locale.text(
                            lang,
                            "。请在平台查看详情。",
                            ". View the run in HHCortex.",
                        )
                    ),
                    source_type="run",
                )
                await self.enqueue_notification(
                    conn, key, binding, context, item, reminder_at
                )
        await self.enqueue_origin_notification(
            conn, run, event, seq, node_trigger, run_trigger, reminder_at
        )
        return

    async def enqueue_origin_notification(
        self,
        conn,
        run: models.Run,
        event: models.RunEvent,
        seq: int,
        node_trigger: str,
        run_trigger: str,
        reminder_at: dt.datetime | None,
    ) -> None:
        """Sends the key events of a run started from a chat back to that
        conversation (group or private), whatever the LOOP's notification
        bindings are: a waiting or failed node (with an action card when the
        Bot receives messages) and the end of the run. A run failure already
        explained by a node failure is not repeated. When the LOOP itself
        notifies the same person through the same Bot the delivery key is
        shared, so only one message goes out.
        """
        kind = ""
        if event.node_id != "" and (node_trigger == "waiting" or node_trigger == "failed"):
            kind = node_trigger
        elif run_trigger == "succeeded":
            kind = "run.succeeded"
        elif run_trigger == "failed" and not run_has_node_failure_event(run.events):
            kind = "run.failed"
        else:
            return
        origin = await bot_run_origin(conn, run.id)
        if origin is None:
            origin = await bot_start_origin(conn, run)
        if origin is None:
            return
        row = (
            await conn.execute(
                text(
                    f"SELECT {_NOTIFICATION_BOT_COLUMNS} FROM notification_bots "
                    "WHERE id = :id LIMIT 1"
                ),
                {"id": origin.config_id},
            )
        ).mappings().first()
        if row is None:
            return
        bot = bot_from_row(row)
        project_id = notification_run_project(run)
        if not bot.enabled or bot.project_id != project_id:
            return
        target, target_type, target_name = (
            origin.sender_id,
            "single",
            "发起人（单聊）",
        )
        if channel_kind(bot) == constants.BotChannelWeCom:
            # WeCom conversations are addressed by their chat ID (the userid
            # of a private chat) over the live connection.
            target = origin.chat_id
        if origin.chat_type == "group":
            target, target_type, target_name = origin.chat_id, "group", "发起的群聊"
        if target == "":
            return
        node = models.WorkflowNode(name="全部节点")
        for candidate in run.workflow_snapshot.nodes:
            if candidate.id == event.node_id:
                node = candidate
        lang = run.execution_context.language or ""
        workflow_name = localized_template(run.workflow_snapshot, lang).name
        trigger = kind
        if kind in ("run.succeeded", "run.failed"):
            trigger = run_trigger
        values: dict[str, str] = {
            "project": await self._notification_project_name(conn, project_id),
            "workflow": workflow_name,
            "node": node.name,
            "input": run.input,
            "status": notification_status(
                trigger, locale.text(lang, "节点", "Node"), lang
            ),
            "issue.title": locale.text(lang, "未关联需求", "No linked requirement"),
            "error": event.message,
        }
        if run.execution_context.issue_id != "":
            issue = await self.issues.issue_in_tx(
                conn, run.execution_context.issue_id
            )
            if issue is not None and issue.project_id == project_id:
                values["issue.title"] = issue.title
                values["issue.id"] = issue.id
        item = models.NotificationDelivery(
            project_id=project_id,
            bot_id=bot.id,
            run_id=run.id,
            event_type=trigger,
            source_type="run",
            source_id=run.id,
            source_name=workflow_name,
            origin=constants.NotificationOriginChat,
            target_id=target,
            target_type=target_type,
            target_name=target_name,
            waiting_policy="actionable",
        )
        if target_type == "single":
            item.origin_user_id = origin.user_id
        template = locale.text(
            lang, _ORIGIN_TEMPLATES[kind], _ENGLISH_ORIGIN_TEMPLATES[kind]
        )
        question = ""
        if event.node_id != "":
            item.node_id, item.source_name = event.node_id, node.name
            nr = run.nodes.get(event.node_id)
            if nr is not None:
                item.attempt, item.rework_count = nr.attempt, nr.rework_count
                if nr.error != "":
                    values["error"] = nr.error
                if kind == "waiting" and event.type == "gate.waiting":
                    question = node_run_question(nr)
        if question != "":
            template = locale.text(
                lang,
                _ORIGIN_TEMPLATES["question"],
                _ENGLISH_ORIGIN_TEMPLATES["question"],
            )
        if values["error"].strip() == "":
            values["error"] = locale.text(
                lang, "请在平台查看运行详情", "View the run in HHCortex."
            )
        key = f"origin:{run.id}:{seq}:{bot.id}"
        if (
            bot.target is not None
            and bot.target.id == target
            and kind not in ("run.succeeded", "run.failed")
        ):
            # Same Bot and receiver as the LOOP's node reminders: share the key.
            key = f"run:{run.id}:{seq}:{bot.id}"
        content, source, render_err = render_notification(
            models.NotificationBinding(
                bot_id=bot.id, events=[trigger], template=template
            ),
            models.NotificationContext(
                language=lang, values=values, source_type="run"
            ),
        )
        if render_err is not None:
            return
        if question != "":
            # The question is free text: it is added after rendering, outside
            # the template variables.
            details = locale.text(lang, "\n查看详情：", "\nView details: ")
            answer = node_answer_hint(channel_kind(bot), origin.chat_type, lang)
            content = content.replace(
                details,
                locale.text(lang, "\n问题：", "\nQuestion: ")
                + notification_text(question, 1200)
                + "\n"
                + answer
                + details,
                1,
            )
        item.id = hex_sha256(key)
        item.content, item.content_source, item.status = content, source, "pending"
        item.created_at = utc_now()
        item.next_attempt_at = item.created_at
        await self._save_notification_delivery(conn, item, reminder_at)
        return

    async def enqueue_task_notifications(
        self,
        conn,
        source_type: str,
        source_id: str,
        project_id: str,
        name: str,
        trigger: str,
        at: dt.datetime | None,
        bindings: list[models.NotificationBinding],
        result: str,
        error_text: str,
        lang: str = "",
    ) -> None:
        for binding in bindings:
            if not notification_event_selected(binding, trigger):
                continue
            values: dict[str, str] = {
                "project": await self._notification_project_name(conn, project_id),
                "task.name": name,
                "status": notification_status(
                    trigger, locale.text(lang, "任务", "Task"), lang
                ),
                "error": error_text,
                "issue.title": locale.text(
                    lang, "未关联需求", "No linked requirement"
                ),
            }
            item = models.NotificationDelivery(
                project_id=project_id,
                bot_id=binding.bot_id,
                event_type=trigger,
                source_type=source_type,
                source_id=source_id,
                source_name=name,
            )
            key = (
                f"{source_type}:{source_id}:{_unix_milli(at)}:{trigger}:"
                f"{binding.bot_id}"
            )
            context = models.NotificationContext(
                language=lang,
                values=values,
                result=result,
                fallback=(
                    name
                    + locale.text(lang, "：", ": ")
                    + values["status"]
                    + locale.text(
                        lang,
                        "。请在平台查看详情。",
                        ". View the execution in HHCortex.",
                    )
                ),
                source_type=source_type,
            )
            await self.enqueue_notification(
                conn, key, binding, context, item, None
            )

    async def enqueue_notification(
        self,
        conn,
        key: str,
        binding: models.NotificationBinding,
        context: models.NotificationContext,
        item: models.NotificationDelivery,
        reminder_at: dt.datetime | None,
    ) -> None:
        item = copy.deepcopy(item)
        row = await self._bot_row(conn, binding.bot_id)
        if row is None:
            return
        bot = bot_from_row(row)
        if not bot.enabled or bot.target is None or bot.project_id != item.project_id:
            return
        item.id = hex_sha256(key)
        item.target_id = bot.target.id
        item.target_name = bot.target.name
        item.target_type = bot.target.type
        content, source, render_err = render_notification(binding, context)
        item.waiting_policy = binding.waiting_policy or "actionable"
        if binding.mentions is not None and is_webhook(bot):
            mentions = normalize_bot_mentions(binding.mentions)
            if mentions is not None:
                item.mentions = json_text(mentions)
        item.content = content
        item.content_source = source
        item.status = "pending"
        if render_err is not None:
            item.status = "failed"
            item.last_error = str(render_err)
            item.content_source = "invalid"
        if (
            item.status == "pending"
            and item.source_type == "run"
            and item.node_id == ""
            and item.event_type == "succeeded"
            and notification_uses_ai(binding)
        ):
            item.report_request = json_text(
                models.NotificationReportRequest(binding=binding, context=context)
            )
            item.report_state = "pending"
            item.report_model = (
                bot.model or constants.DefaultNotificationReportModel
            )
        item.created_at = utc_now()
        item.next_attempt_at = item.created_at
        await self._save_notification_delivery(conn, item, reminder_at)

    # --- validation ---------------------------------------------------------

    async def validate_notification_bindings(
        self,
        project_id: str,
        bindings: list[models.NotificationBinding],
        task: bool,
    ) -> None:
        async with self.engine.connect() as conn:
            await self._validate_notification_bindings_in_conn(
                conn, project_id, bindings, task
            )

    async def validate_notification_bindings_in_tx(
        self,
        conn,
        project_id: str,
        bindings: list[models.NotificationBinding],
        task: bool,
    ) -> None:
        """Validate notification bindings inside the caller's transaction."""
        await self._validate_notification_bindings_in_conn(
            conn, project_id, bindings, task
        )

    async def _validate_notification_bindings_in_conn(
        self,
        conn,
        project_id: str,
        bindings: list[models.NotificationBinding],
        task: bool,
    ) -> None:
        if len(bindings) > 3:
            raise ValueError("最多配置 3 个通知 Bot")
        seen: set[str] = set()
        for binding in bindings:
            if binding.bot_id == "" or binding.bot_id in seen:
                raise ValueError("通知 Bot 不能为空或重复")
            seen.add(binding.bot_id)
            validate_notification_binding(binding)
            if task and (
                binding.scope == "run"
                or notification_event_selected(binding, "waiting")
            ):
                raise ValueError("定时任务通知仅支持成功或失败")
            row = await self._bot_row(conn, binding.bot_id)
            bot = models.NotificationBot()
            found = False
            if row is not None:
                try:
                    bot = bot_from_row(row)
                    found = True
                except (TypeError, ValueError, KeyError, AttributeError):
                    found = False
            if not found or bot.project_id != project_id:
                raise ValueError("通知 Bot 不属于当前项目")
            if bot.target is None:
                raise ValueError("请先为通知 Bot 绑定接收会话")
            if (
                binding.mentions is not None
                and not bot_mentions_empty(binding.mentions)
                and not is_webhook(bot)
            ):
                raise ValueError(
                    "只有企业微信群机器人可以在通知里提醒成员"
                )

    # --- proactive push -----------------------------------------------------

    async def bot_push_targets(self, bot: models.NotificationBot) -> list[models.BotChat]:
        """Bound senders of a Feishu/DingTalk configuration as notification
        targets. Name shows the platform account plus the sender: the display
        name the channel reported for it when known, otherwise a masked ID.
        VerifiedAt is the last successful trial send.
        """
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {BOT_USER_BINDING_COLUMNS} FROM bot_user_bindings "
                        "WHERE bot_id = :scope AND config_id = :config "
                        "AND user_id > 0 ORDER BY updated_at DESC LIMIT 500"
                    ),
                    {"scope": identity_scope(bot), "config": bot.id},
                )
            ).mappings().fetchall()
        out: list[models.BotChat] = []
        for row in rows:
            binding = bot_user_binding_from_row(row)
            name = mask_bot_sender(binding.sender_id)
            reported = (binding.sender_name or "").strip()
            if reported != "":
                name = reported
            user = (
                await self.users.user(binding.user_id)
                if binding.user_id
                else None
            )
            if user is not None:
                label = user.chinese_name or ""
                if label == "":
                    label = user.login_name or ""
                elif user.login_name:
                    label += "（" + user.login_name + "）"
                name = label + " · " + name
            out.append(
                models.BotChat(
                    id=binding.sender_id,
                    name=name,
                    type="single",
                    verified_at=binding.target_verified_at,
                )
            )
        return out

    async def bot_push_target(
        self, bot: models.NotificationBot, sender: str
    ) -> models.BotUserBinding:
        """The active binding of a target sender of ``bot``."""
        binding = await self.users.bot_user_binding(
            identity_scope(bot), sender
        )
        if binding is None or binding.config_id != bot.id:
            raise NotificationTargetUnverified()
        return binding

    async def mark_bot_push_target_verified(
        self,
        bot: models.NotificationBot,
        sender: str,
        user_id: int,
        at: dt.datetime,
    ) -> None:
        """Records a successful trial send. The binding must still belong to
        the same platform user (revocation clears it)."""
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE bot_user_bindings SET target_verified_at = :at "
                    "WHERE id = :id AND config_id = :config AND user_id = :user"
                ),
                {
                    "at": time_ptr(at),
                    "id": bot_identity_id(identity_scope(bot), sender),
                    "config": bot.id,
                    "user": user_id,
                },
            )
            if (result.rowcount or 0) != 1:
                raise NotificationTargetUnverified()

    async def begin_notification_push(
        self, item: models.NotificationDelivery
    ) -> tuple[models.NotificationDelivery, int, bool]:
        """First phase of a proactive send. It gives the claimed delivery a
        send key (first generation) and stamps the start time once per
        generation. Returns the updated row, how long ago (database clock)
        the generation started, and whether an earlier attempt of this
        generation may already have reached the platform.
        """
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DELIVERY_COLUMNS} FROM notification_deliveries "
                        "WHERE id = :id AND status = 'sending' "
                        "AND lease_token = :token" + self._lock_clause()
                    ),
                    {"id": item.id, "token": item.lease_token},
                )
            ).mappings().first()
            if row is None:
                raise NotificationDeliveryNotFoundError(item.id)
            out = delivery_from_row(row)
            now = await db_now_us(conn, self._is_mysql())
            updates: dict[str, Any] = {}
            if out.send_key == "":
                out.send_key = random_hex(16)
                updates["send_key"] = out.send_key
            if out.delivery_generation == 0:
                out.delivery_generation = 1
                updates["delivery_generation"] = 1
            resumed = out.send_started_at_us > 0
            if not resumed:
                out.send_started_at_us = now
                updates["send_started_at_us"] = now
            elapsed_us = now - out.send_started_at_us
            if updates:
                clause, params = _set_sql(updates)
                params.update({"id": out.id, "token": out.lease_token})
                await conn.execute(
                    text(
                        "UPDATE notification_deliveries SET "
                        + clause
                        + " WHERE id = :id AND lease_token = :token"
                    ),
                    params,
                )
            return out, elapsed_us, resumed

    async def finish_notification_push(
        self, item: models.NotificationDelivery, result
    ) -> None:
        updates: dict[str, Any] = {
            "status": result.status,
            "last_error": truncate_bot_detail(result.detail),
            "next_attempt_at": result.next,
            "lease_until": None,
            "lease_token": "",
        }
        if result.status == "sent":
            updates["sent_at"] = utc_now()
            updates["receipt_source"] = "platform"
            updates["platform_message_id"] = result.platform_message_id
        if result.status == "pending" and not result.keep_started:
            updates["send_started_at_us"] = 0
        clause, params = _set_sql(updates)
        params.update(
            {"id": item.id, "sending": "sending", "token": item.lease_token}
        )
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE notification_deliveries SET "
                    + clause
                    + " WHERE id = :id AND status = :sending "
                    "AND lease_token = :token"
                ),
                params,
            )

    async def confirm_notification_received(
        self, project_id: str, delivery_id: str, actor: int
    ) -> None:
        """Records an administrator's check that a delivery with an unknown
        outcome was in fact received."""
        now = utc_now()
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE notification_deliveries SET status = 'sent', "
                    "sent_at = :now, receipt_source = 'manual', "
                    "confirmed_by = :actor, confirmed_at = :now, "
                    "last_error = '管理员已确认收到' "
                    "WHERE id = :id AND project_id = :project "
                    "AND status = 'send_unknown'"
                ),
                {
                    "now": time_ptr(now),
                    "actor": actor,
                    "id": delivery_id,
                    "project": project_id,
                },
            )
            if (result.rowcount or 0) == 0:
                raise NotificationDeliveryNotFoundError(delivery_id)

    _QUEUED_FOR_OTHER_TARGETS_WHERE = (
        " WHERE bot_id = :bot "
        "AND status IN :statuses AND target_id <> :target "
        "AND (origin IS NULL OR origin <> :chat)"
    )

    async def pending_notifications_for_other_targets(
        self, bot_id: str, target: str
    ) -> int:
        """Queued deliveries of ``bot`` whose frozen target differs from
        ``target``."""
        async with self.engine.connect() as conn:
            value = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM notification_deliveries"
                        + self._QUEUED_FOR_OTHER_TARGETS_WHERE
                    ).bindparams(bindparam("statuses", expanding=True)),
                    {
                        "bot": bot_id,
                        "statuses": _NOTIFICATION_PENDING_STATUSES,
                        "target": target,
                        "chat": constants.NotificationOriginChat,
                    },
                )
            ).scalar()
        return int(value or 0)

    async def switch_notification_target(
        self, bot_id: str, target: models.BotChat, action: str
    ) -> int:
        """Applies the administrator's explicit choice for queued deliveries
        of an old target: ``cancel`` stops them, ``migrate`` re-targets them
        (a new generation and key, nothing was sent to the new target yet).
        Rows being sent right now are left alone.
        """
        params: dict[str, Any] = {
            "bot": bot_id,
            "statuses": _NOTIFICATION_PENDING_STATUSES,
            "target": target.id,
            "chat": constants.NotificationOriginChat,
        }
        if action == "cancel":
            statement = text(
                "UPDATE notification_deliveries SET status = 'cancelled', "
                "last_error = '接收目标已切换，管理员取消了旧目标的待发通知'"
                + self._QUEUED_FOR_OTHER_TARGETS_WHERE
            ).bindparams(bindparam("statuses", expanding=True))
        elif action == "migrate":
            statement = text(
                "UPDATE notification_deliveries SET target_id = :new_target, "
                "target_name = :new_name, target_type = :new_type, "
                "send_key = '', "
                "delivery_generation = delivery_generation + 1, "
                "send_started_at_us = 0, "
                "last_error = '接收目标已切换，管理员选择改发到新目标'"
                + self._QUEUED_FOR_OTHER_TARGETS_WHERE
            ).bindparams(bindparam("statuses", expanding=True))
            params.update(
                {
                    "new_target": target.id,
                    "new_name": target.name,
                    "new_type": target.type,
                }
            )
        else:
            raise ValueError("unknown target switch action")
        async with self._write_tx() as conn:
            result = await conn.execute(statement, params)
            return int(result.rowcount or 0)

    # --- reports ------------------------------------------------------------

    async def freeze_notification_report(
        self, item: models.NotificationDelivery
    ) -> bool:
        """Fences stale workers and persists content before any send."""
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE notification_deliveries SET content = :content, "
                    "content_source = :content_source, "
                    "report_state = :report_state, "
                    "report_error = :report_error, report_request = '' "
                    "WHERE id = :id AND status = 'sending' "
                    "AND lease_token = :token AND report_state = 'pending'"
                ),
                {
                    "content": item.content,
                    "content_source": item.content_source,
                    "report_state": item.report_state,
                    "report_error": item.report_error,
                    "id": item.id,
                    "token": item.lease_token,
                },
            )
            return (result.rowcount or 0) == 1

    # --- retention ----------------------------------------------------------

    async def purge_bot_notifications(
        self, now: dt.datetime, policy: BotRetentionPolicy
    ) -> BotRetentionResult:
        """Applies the retention policy once to finished deliveries."""
        from .bot_interactions import _RetentionRun

        run = _RetentionRun(policy)
        out = BotRetentionResult()
        p = run.policy
        if p.body > dt.timedelta(0):
            cut = now - p.body

            async def pick_bodies(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM notification_deliveries WHERE "
                        + _finished_before_sql()
                        + " AND (content_source IS NULL OR content_source <> 'purged')"
                        " ORDER BY created_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": NOTIFICATION_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                    return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_bodies(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "UPDATE notification_deliveries SET content = '', "
                        "report_request = '', content_source = 'purged' WHERE "
                        + _finished_before_sql()
                        + " AND id IN :ids AND (content_source IS NULL OR "
                        "content_source <> 'purged')"
                    ).bindparams(
                        bindparam("statuses", expanding=True),
                        bindparam("ids", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "statuses": NOTIFICATION_TERMINAL,
                            "cut": time_ptr(cut),
                            "ids": ids,
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(out, "delivery_bodies", pick_bodies, apply_bodies)
        if p.record > dt.timedelta(0):
            cut = now - p.record

            async def pick_records(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM notification_deliveries WHERE "
                        + _finished_before_sql()
                        + " ORDER BY created_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": NOTIFICATION_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                    return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_records(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "DELETE FROM notification_deliveries WHERE "
                        + _finished_before_sql()
                        + " AND id IN :ids"
                    ).bindparams(
                        bindparam("statuses", expanding=True),
                        bindparam("ids", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "statuses": NOTIFICATION_TERMINAL,
                            "cut": time_ptr(cut),
                            "ids": ids,
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(out, "deliveries", pick_records, apply_records)
        if run.err is not None:
            raise run.err
        return out


def _finished_before_sql() -> str:
    """Terminal deliveries whose creation, last attempt and send time are all
    before ``cut``. Deliveries have no completion column; the last attempt
    time is written when they finish.
    """
    return (
        "status IN :statuses AND created_at < :cut AND "
        "next_attempt_at < :cut AND (sent_at IS NULL OR sent_at < :cut)"
    )


class NotificationPushResult:
    """Second phase of a proactive send: status, next attempt and evidence.

    ``keep_started`` keeps the generation's start time (unknown outcome
    retried with the same key); otherwise a retry starts clean because the
    platform reported nothing was sent.
    """

    def __init__(
        self,
        status: str = "",
        detail: str = "",
        next: dt.datetime | None = None,
        platform_message_id: str = "",
        keep_started: bool = False,
    ) -> None:
        self.status = status
        self.detail = detail
        self.next = next
        self.platform_message_id = platform_message_id
        self.keep_started = keep_started


__all__ = [
    "NOTIFICATION_TERMINAL",
    "BotConfigChanged",
    "BotImmutableField",
    "BotTenantCandidateMismatch",
    "InteractiveBotAlreadyExists",
    "NotificationBotNotFoundError",
    "NotificationDeliveryNotFoundError",
    "NotificationPushResult",
    "NotificationTargetUnverified",
    "NotificationsRepo",
    "approval_reminder_time",
    "bot_from_row",
    "bot_payload_json",
    "bot_row_values",
    "bot_run_origin",
    "bot_start_origin",
    "delivery_from_row",
    "delivery_values",
    "notification_event_selected",
    "notification_run_project",
    "notification_status",
    "notification_trigger",
    "run_has_node_failure_event",
    "run_notification_bindings",
]