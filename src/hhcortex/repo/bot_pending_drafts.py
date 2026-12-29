"""Pending write drafts of WeCom Bots in the "confirm" write mode (stage G).

The assistant's drafts are frozen
when the reply is produced; the bound user confirms them on the platform page.
Confirmation atomically moves a draft from pending to executing, so a repeated
click or a second tab can never execute it twice. A draft stuck in executing
(process ended during the business writes) is reported as needs_review and
never re-executed.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models
from hhcortex.domain.bot_identity import (
    draft_sop_allows,
    draft_sop_allows_repository,
)

from ._db import payload_value, time_ptr, utc_now, wire
from ._rows import row_int, row_str, row_time
from .bot_interactions import random_hex, truncate_bot_detail
from .users import hex_sha256

BOT_DRAFT_PENDING = "pending"
BOT_DRAFT_EXECUTING = "executing"
BOT_DRAFT_EXECUTED = "executed"
BOT_DRAFT_FAILED = "failed"
BOT_DRAFT_NEEDS_REVIEW = "needs_review"
BOT_DRAFT_EXPIRED = "expired"
BOT_DRAFT_CANCELLED = "cancelled"

# BOT_DRAFT_TTL is how long a draft can be confirmed.
BOT_DRAFT_TTL = dt.timedelta(minutes=30)
# BOT_DRAFT_EXECUTING_STALE: an executing draft older than this is
# considered interrupted.
BOT_DRAFT_EXECUTING_STALE = dt.timedelta(minutes=10)

_DRAFT_EXPIRED_REASON = "草稿已过期"
_DRAFT_INTERRUPTED_REASON = "执行过程中断，结果待核对；平台不会自动重新执行"
_DRAFT_TAMPERED_REASON = "草稿参数校验失败，已停止执行"

_DRAFT_COLUMNS = (
    "id, config_id, identity_scope, sender_id, project_id, user_id, "
    "interaction_id, summary, drafts, params_hash, status, exec_key, result, "
    "reason, expires_at, created_at, updated_at, executed_at, body_purged_at, "
    "sop_options, sop_choice, repo_choice"
)


class BotDraftNotPendingError(Exception):
    """The draft is not pending any more.

    ``draft`` carries the current draft when the repository had one.
    """

    def __init__(self, draft: models.BotPendingDraft | None = None) -> None:
        super().__init__("bot_draft_not_pending")
        self.draft = draft


class BotDraftTamperedError(Exception):
    """Frozen draft parameters do not match their hash."""

    def __init__(self) -> None:
        super().__init__(_DRAFT_TAMPERED_REASON)


def bot_draft_hash(drafts: str) -> str:
    """SHA-256 hex digest of the frozen draft text."""
    return hex_sha256(drafts)


def _row_mapping(row) -> Any:
    return getattr(row, "_mapping", row)


def _naive_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _draft_from_row(row) -> models.BotPendingDraft:
    m = _row_mapping(row)
    draft = models.BotPendingDraft(
        id=row_str(m, "id"),
        config_id=row_str(m, "config_id"),
        identity_scope=row_str(m, "identity_scope"),
        sender_id=row_str(m, "sender_id"),
        project_id=row_str(m, "project_id"),
        user_id=row_int(m, "user_id"),
        interaction_id=row_str(m, "interaction_id"),
        summary=row_str(m, "summary"),
        drafts=row_str(m, "drafts"),
        status=row_str(m, "status"),
        exec_key=row_str(m, "exec_key"),
        result=row_str(m, "result"),
        reason=row_str(m, "reason"),
        expires_at=row_time(m, "expires_at"),
        created_at=row_time(m, "created_at"),
        updated_at=row_time(m, "updated_at"),
        executed_at=row_time(m, "executed_at"),
        choice=row_str(m, "sop_choice"),
        repo_choice=row_str(m, "repo_choice"),
    )
    raw_options = row_str(m, "sop_options")
    if raw_options != "":
        try:
            sop = models.BotDraftSOP.from_wire(payload_value(raw_options))
        except (TypeError, ValueError, KeyError, AttributeError):
            sop = None
        if sop is not None:
            draft.sop = sop
    return draft


class BotPendingDraftsMixin:
    """Assistant repository methods for pending drafts."""

    engine: AsyncEngine

    def _is_mysql(self) -> bool:  # pragma: no cover - supplied by AssistantCoreMixin
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:  # pragma: no cover - supplied by AssistantCoreMixin
        return " FOR UPDATE" if self._is_mysql() else ""

    @asynccontextmanager
    async def _write_tx(self) -> AsyncIterator[Any]:
        if self._is_mysql():
            async with self.engine.begin() as conn:
                yield conn
            return
        async with self._write_lock, self.engine.begin() as conn:
            yield conn

    async def set_bot_pending_draft_choice(
        self, id: str, config_id: str, sender: str, choice: str, now: dt.datetime
    ) -> models.BotPendingDraft:
        """Record the LOOP the requester picked on the chat card.

        Only a pending draft of that sender and configuration, and only an
        offered LOOP, is accepted.
        """
        now = _naive_utc(now)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DRAFT_COLUMNS} FROM bot_pending_drafts "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": id},
                )
            ).first()
        if row is None:
            raise LookupError("bot pending draft not found")
        draft = _draft_from_row(row)
        if (
            draft.config_id != config_id
            or draft.sender_id != sender
            or draft.status != BOT_DRAFT_PENDING
            or draft.expires_at is None
            or not now < draft.expires_at
            or not draft_sop_allows(draft.sop, choice)
        ):
            raise BotDraftNotPendingError(draft)
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE bot_pending_drafts SET sop_choice = :choice, "
                    "updated_at = :updated_at "
                    "WHERE id = :id AND status = :pending"
                ),
                {
                    "choice": choice,
                    "updated_at": time_ptr(utc_now()),
                    "id": id,
                    "pending": BOT_DRAFT_PENDING,
                },
            )
        draft.choice = choice
        return draft

    async def set_bot_pending_draft_repository(
        self, id: str, config_id: str, sender: str, choice: str, now: dt.datetime
    ) -> models.BotPendingDraft:
        """Record the repository the requester picked on the chat card; only
        an offered repository is accepted."""
        now = _naive_utc(now)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DRAFT_COLUMNS} FROM bot_pending_drafts "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": id},
                )
            ).first()
        if row is None:
            raise LookupError("bot pending draft not found")
        draft = _draft_from_row(row)
        if (
            draft.config_id != config_id
            or draft.sender_id != sender
            or draft.status != BOT_DRAFT_PENDING
            or draft.expires_at is None
            or not now < draft.expires_at
            or not draft_sop_allows_repository(draft.sop, choice)
        ):
            raise BotDraftNotPendingError(draft)
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE bot_pending_drafts SET repo_choice = :choice, "
                    "updated_at = :updated_at "
                    "WHERE id = :id AND status = :pending"
                ),
                {
                    "choice": choice,
                    "updated_at": time_ptr(utc_now()),
                    "id": id,
                    "pending": BOT_DRAFT_PENDING,
                },
            )
        draft.repo_choice = choice
        return draft

    async def create_bot_pending_draft(
        self, d: models.BotPendingDraft, now: dt.datetime
    ) -> models.BotPendingDraft:
        """Freeze drafts for confirmation and return the created draft."""
        now = _naive_utc(now)
        options = ""
        if d.sop is not None:
            options = json.dumps(
                wire(d.sop), ensure_ascii=False, separators=(",", ":")
            )
        row_id = random_hex(16)
        values = {
            "id": row_id,
            "config_id": d.config_id,
            "identity_scope": d.identity_scope,
            "sender_id": d.sender_id,
            "project_id": d.project_id,
            "user_id": d.user_id,
            "interaction_id": d.interaction_id,
            "summary": d.summary,
            "drafts": d.drafts,
            "params_hash": bot_draft_hash(d.drafts),
            "status": BOT_DRAFT_PENDING,
            "exec_key": random_hex(16),
            "result": "",
            "reason": "",
            "expires_at": time_ptr(now + BOT_DRAFT_TTL),
            "created_at": time_ptr(now),
            "updated_at": time_ptr(now),
            "executed_at": None,
            "body_purged_at": None,
            "sop_options": options,
            "sop_choice": "",
            "repo_choice": "",
        }
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "INSERT INTO bot_pending_drafts (" + _DRAFT_COLUMNS + ") VALUES ("
                    + ", ".join(f":{c.strip()}" for c in _DRAFT_COLUMNS.split(","))
                    + ")"
                ),
                values,
            )
            inserted = (
                await conn.execute(
                    text(
                        f"SELECT {_DRAFT_COLUMNS} FROM bot_pending_drafts "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": row_id},
                )
            ).first()
        if inserted is None:
            raise LookupError("bot pending draft not found")
        return _draft_from_row(inserted)

    async def bot_pending_draft(
        self, id: str, now: dt.datetime
    ) -> models.BotPendingDraft:
        """Read a draft, settling lazy transitions.

        An expired pending draft becomes expired; an executing draft past the
        stale window becomes needs_review.
        """
        now = _naive_utc(now)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DRAFT_COLUMNS} FROM bot_pending_drafts "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": id},
                )
            ).first()
        if row is None:
            raise LookupError("bot pending draft not found")
        draft = _draft_from_row(row)
        status = draft.status
        if status == BOT_DRAFT_PENDING and (
            draft.expires_at is None or not now < draft.expires_at
        ):
            async with self._write_tx() as conn:
                await conn.execute(
                    text(
                        "UPDATE bot_pending_drafts SET status = :expired, "
                        "reason = :reason, updated_at = :now "
                        "WHERE id = :id AND status = :pending"
                    ),
                    {
                        "expired": BOT_DRAFT_EXPIRED,
                        "reason": _DRAFT_EXPIRED_REASON,
                        "now": time_ptr(now),
                        "id": id,
                        "pending": BOT_DRAFT_PENDING,
                    },
                )
            draft.status = BOT_DRAFT_EXPIRED
            draft.reason = _DRAFT_EXPIRED_REASON
        elif status == BOT_DRAFT_EXECUTING and (
            draft.updated_at is None
            or now - draft.updated_at > BOT_DRAFT_EXECUTING_STALE
        ):
            async with self._write_tx() as conn:
                await conn.execute(
                    text(
                        "UPDATE bot_pending_drafts SET status = :review, "
                        "reason = :reason, updated_at = :now "
                        "WHERE id = :id AND status = :executing"
                    ),
                    {
                        "review": BOT_DRAFT_NEEDS_REVIEW,
                        "reason": _DRAFT_INTERRUPTED_REASON,
                        "now": time_ptr(now),
                        "id": id,
                        "executing": BOT_DRAFT_EXECUTING,
                    },
                )
            draft.status = BOT_DRAFT_NEEDS_REVIEW
            draft.reason = _DRAFT_INTERRUPTED_REASON
        return draft

    async def bot_pending_draft_for_interaction(
        self, interaction_id: str
    ) -> models.BotPendingDraft | None:
        """Return the pending draft a chat turn produced, if any."""
        if interaction_id == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DRAFT_COLUMNS} FROM bot_pending_drafts "
                        "WHERE interaction_id = :interaction AND status = :pending "
                        "ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"interaction": interaction_id, "pending": BOT_DRAFT_PENDING},
                )
            ).first()
        if row is None:
            return None
        draft = _draft_from_row(row)
        return draft if draft.id != "" else None

    async def begin_bot_pending_draft(
        self, id: str, user_id: int, now: dt.datetime
    ) -> models.BotPendingDraft:
        """Move a pending, unexpired draft of ``user_id`` to executing and
        verify the frozen parameters.

        Any other state raises :class:`BotDraftNotPendingError` carrying the
        current draft.
        """
        now = _naive_utc(now)
        out: models.BotPendingDraft | None = None
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_DRAFT_COLUMNS} FROM bot_pending_drafts "
                        "WHERE id = :id LIMIT 1" + self._lock_clause()
                    ),
                    {"id": id},
                )
            ).first()
            if row is None:
                raise LookupError("bot pending draft not found")
            out = _draft_from_row(row)
            if out.user_id != user_id:
                raise LookupError("bot pending draft not found")
            if out.status != BOT_DRAFT_PENDING:
                raise BotDraftNotPendingError(out)
            if out.expires_at is None or not now < out.expires_at:
                out.status = BOT_DRAFT_EXPIRED
                out.reason = _DRAFT_EXPIRED_REASON
                await conn.execute(
                    text(
                        "UPDATE bot_pending_drafts SET status = :expired, "
                        "reason = :reason, updated_at = :now WHERE id = :id"
                    ),
                    {
                        "expired": BOT_DRAFT_EXPIRED,
                        "reason": out.reason,
                        "now": time_ptr(now),
                        "id": id,
                    },
                )
                raise BotDraftNotPendingError(out)
            if bot_draft_hash(out.drafts) != row_str(_row_mapping(row), "params_hash"):
                out.status = BOT_DRAFT_CANCELLED
                out.reason = _DRAFT_TAMPERED_REASON
                await conn.execute(
                    text(
                        "UPDATE bot_pending_drafts SET status = :cancelled, "
                        "reason = :reason, updated_at = :now WHERE id = :id"
                    ),
                    {
                        "cancelled": BOT_DRAFT_CANCELLED,
                        "reason": out.reason,
                        "now": time_ptr(now),
                        "id": id,
                    },
                )
                raise BotDraftNotPendingError(out)
            result = await conn.execute(
                text(
                    "UPDATE bot_pending_drafts SET status = :executing, "
                    "updated_at = :now WHERE id = :id AND status = :pending"
                ),
                {
                    "executing": BOT_DRAFT_EXECUTING,
                    "now": time_ptr(now),
                    "id": id,
                    "pending": BOT_DRAFT_PENDING,
                },
            )
            if (result.rowcount or 0) != 1:
                raise BotDraftNotPendingError(out)
            out.status = BOT_DRAFT_EXECUTING
            out.updated_at = now
        return out

    async def finish_bot_pending_draft(
        self, id: str, status: str, result: str, now: dt.datetime
    ) -> None:
        """Record the outcome of an executing draft."""
        now = _naive_utc(now)
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE bot_pending_drafts SET status = :status, "
                    "result = :result, executed_at = :now, updated_at = :now "
                    "WHERE id = :id AND status = :executing"
                ),
                {
                    "status": status,
                    "result": result,
                    "now": time_ptr(now),
                    "id": id,
                    "executing": BOT_DRAFT_EXECUTING,
                },
            )

    async def cancel_bot_pending_draft(
        self, id: str, user_id: int, reason: str, now: dt.datetime
    ) -> None:
        """Let the bound user reject a pending draft, or the server invalidate
        it after a failed re-check."""
        now = _naive_utc(now)
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE bot_pending_drafts SET status = :cancelled, "
                    "reason = :reason, updated_at = :now "
                    "WHERE id = :id AND user_id = :user AND status = :pending"
                ),
                {
                    "cancelled": BOT_DRAFT_CANCELLED,
                    "reason": truncate_bot_detail(reason),
                    "now": time_ptr(now),
                    "id": id,
                    "user": user_id,
                    "pending": BOT_DRAFT_PENDING,
                },
            )
            if (result.rowcount or 0) == 0:
                raise BotDraftNotPendingError()


async def cancel_bot_drafts_where(
    conn, reason: str, where: str, params: dict[str, object] | None = None
) -> None:
    """Invalidate pending drafts (unbinding, Bot disabled, deleted or no
    longer in confirm mode). Executing drafts are left alone.

    ``where`` uses named binds supplied in ``params``; the caller owns the
    transaction (``conn`` is an open connection).
    """
    await conn.execute(
        text(
            "UPDATE bot_pending_drafts SET status = 'cancelled', reason = :reason, "
            f"updated_at = :now WHERE status = 'pending' AND {where}"
        ),
        {"reason": reason, "now": time_ptr(utc_now()), **(params or {})},
    )


__all__ = [
    "BOT_DRAFT_CANCELLED",
    "BOT_DRAFT_EXECUTED",
    "BOT_DRAFT_EXECUTING",
    "BOT_DRAFT_EXECUTING_STALE",
    "BOT_DRAFT_EXPIRED",
    "BOT_DRAFT_FAILED",
    "BOT_DRAFT_NEEDS_REVIEW",
    "BOT_DRAFT_PENDING",
    "BOT_DRAFT_TTL",
    "BotDraftNotPendingError",
    "BotDraftTamperedError",
    "BotPendingDraftsMixin",
    "bot_draft_hash",
    "cancel_bot_drafts_where",
]