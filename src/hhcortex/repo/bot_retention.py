"""Retention of chat Bot data (stage H).

Two horizons apply to records in a
terminal state, measured from the time they actually finished:

- Body: message and reply text, rendered notification content, frozen write
  drafts and the native CLI logs of Bot turns are removed. The row stays for
  audit and can no longer be sent or executed again.
- Record: the row itself is deleted.

Only terminal states are touched. Interactions in queued, running, ready,
sending or reply_unknown, notifications that are pending, sending, awaiting
authorization or send_unknown, and drafts that are executing or need review
stay until someone handles them. Every statement re-checks its conditions on
the selected IDs, so concurrent cleanups on several replicas are harmless.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain.constants import BotClarifyEnded, BotClarifySaved

from ._db import time_ptr
from ._rows import row_int, row_str, row_time
from .bot_interactions import (
    BotRetentionPolicy,
    BotRetentionResult,
    _RetentionRun,
    truncate_bot_detail,
)
from .bot_pending_drafts import (
    BOT_DRAFT_CANCELLED,
    BOT_DRAFT_EXECUTED,
    BOT_DRAFT_EXPIRED,
    BOT_DRAFT_FAILED,
    BOT_DRAFT_PENDING,
)

BOT_NATIVE_CLEANUP_REMOVED = "removed"
BOT_NATIVE_CLEANUP_MISSING = "missing"
BOT_NATIVE_CLEANUP_ERROR = "error"
BOT_NATIVE_CLEANUP_UNSUPPORTED = "unsupported"

_BOT_DRAFT_TERMINAL = [
    BOT_DRAFT_EXECUTED,
    BOT_DRAFT_FAILED,
    BOT_DRAFT_EXPIRED,
    BOT_DRAFT_CANCELLED,
]
_BOT_NATIVE_FINISHED = ["completed", "failed", "interrupted"]
_BOT_CLARIFY_TERMINAL = [BotClarifySaved, BotClarifyEnded]
_BOT_NATIVE_CLEANUP_SETTLED = [
    BOT_NATIVE_CLEANUP_REMOVED,
    BOT_NATIVE_CLEANUP_MISSING,
]

_NATIVE_SESSION_COLUMNS = (
    "id, config_id, project_id, user_id, conversation_id, bot_session_id, "
    "interaction_id, engine, requested_session_id, native_session_id, "
    "storage_scope, log_path, status, cleanup_status, cleanup_detail, "
    "created_at, finished_at, cleaned_at"
)


@dataclass
class BotNativeCleanup:
    """One finished Bot turn whose native CLI log is due."""

    id: str = ""
    engine: str = ""
    storage_scope: str = ""
    user_id: int = 0
    requested_session_id: str = ""
    native_id: str = ""
    finished_at: dt.datetime | None = None


@dataclass
class BotNativeCleanupResult:
    """The outcome for one mapping. Paths are relative to the CLI home the log
    was resolved in."""

    id: str = ""
    status: str = ""
    paths: list[str] = field(default_factory=list)
    detail: str = ""


def _row_mapping(row) -> Any:
    return getattr(row, "_mapping", row)


def _naive_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


class BotRetentionMixin:
    """Assistant repository methods for bot retention."""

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

    # --- retention ---------------------------------------------------------

    async def purge_bot_chat_records(
        self, now: dt.datetime, policy: BotRetentionPolicy
    ) -> BotRetentionResult:
        """Applies the retention policy once to write drafts, chat
        clarifications, chat origins of runs and native session mappings."""
        now = _naive_utc(now)
        run = _RetentionRun(policy)
        out = BotRetentionResult()
        p = run.policy

        # Drafts that expired without anyone opening them.
        async def pick_expired(limit: int) -> list[str]:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id FROM bot_pending_drafts WHERE status = :pending "
                            "AND expires_at <= :now ORDER BY expires_at LIMIT :limit"
                        ),
                        {
                            "pending": BOT_DRAFT_PENDING,
                            "now": time_ptr(now),
                            "limit": limit,
                        },
                    )
                ).fetchall()
            return [row_str(_row_mapping(row), "id") for row in rows]

        async def apply_expired(ids: list[str]) -> int:
            async with self._write_tx() as conn:
                statement = text(
                    "UPDATE bot_pending_drafts SET status = :expired, "
                    "reason = :reason, updated_at = :now WHERE id IN :ids "
                    "AND status = :pending AND expires_at <= :now"
                ).bindparams(bindparam("ids", expanding=True))
                result = await conn.execute(
                    statement,
                    {
                        "expired": BOT_DRAFT_EXPIRED,
                        "reason": "草稿已过期",
                        "now": time_ptr(now),
                        "ids": ids,
                        "pending": BOT_DRAFT_PENDING,
                    },
                )
                return int(result.rowcount or 0)

        await run.step(out, "drafts_expired", pick_expired, apply_expired)

        if p.body > dt.timedelta(0):
            cut = now - p.body

            async def pick_draft_bodies(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_pending_drafts WHERE status IN :statuses "
                        "AND updated_at < :cut AND body_purged_at IS NULL "
                        "ORDER BY updated_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_DRAFT_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_draft_bodies(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "UPDATE bot_pending_drafts SET drafts = '', summary = '', "
                        "result = '', sop_options = '', body_purged_at = :now "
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
                            "statuses": _BOT_DRAFT_TERMINAL,
                            "cut": time_ptr(cut),
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(out, "draft_bodies", pick_draft_bodies, apply_draft_bodies)

            # Finished chat clarifications keep their state, not the answers.
            async def pick_clarify_bodies(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_clarify_sessions WHERE status IN :statuses "
                        "AND updated_at < :cut AND payload <> '' "
                        "ORDER BY updated_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_CLARIFY_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_clarify_bodies(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "UPDATE bot_clarify_sessions SET payload = '' "
                        "WHERE id IN :ids AND status IN :statuses "
                        "AND updated_at < :cut AND payload <> ''"
                    ).bindparams(
                        bindparam("ids", expanding=True),
                        bindparam("statuses", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "ids": ids,
                            "statuses": _BOT_CLARIFY_TERMINAL,
                            "cut": time_ptr(cut),
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(
                out, "clarify_bodies", pick_clarify_bodies, apply_clarify_bodies
            )

        if p.record > dt.timedelta(0):
            cut = now - p.record

            async def pick_drafts(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_pending_drafts WHERE status IN :statuses "
                        "AND updated_at < :cut ORDER BY updated_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_DRAFT_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_drafts(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "DELETE FROM bot_pending_drafts WHERE id IN :ids "
                        "AND status IN :statuses AND updated_at < :cut"
                    ).bindparams(
                        bindparam("ids", expanding=True),
                        bindparam("statuses", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "ids": ids,
                            "statuses": _BOT_DRAFT_TERMINAL,
                            "cut": time_ptr(cut),
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(out, "drafts", pick_drafts, apply_drafts)

            async def pick_clarify_sessions(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_clarify_sessions WHERE status IN :statuses "
                        "AND updated_at < :cut ORDER BY updated_at LIMIT :limit"
                    ).bindparams(bindparam("statuses", expanding=True))
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_CLARIFY_TERMINAL,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_clarify_sessions(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "DELETE FROM bot_clarify_sessions WHERE id IN :ids "
                        "AND status IN :statuses AND updated_at < :cut"
                    ).bindparams(
                        bindparam("ids", expanding=True),
                        bindparam("statuses", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "ids": ids,
                            "statuses": _BOT_CLARIFY_TERMINAL,
                            "cut": time_ptr(cut),
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(
                out, "clarify_sessions", pick_clarify_sessions, apply_clarify_sessions
            )

            async def pick_chat_origins(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    rows = (
                        await conn.execute(
                            text(
                                "SELECT id FROM bot_chat_origins WHERE created_at < :cut "
                                "ORDER BY created_at LIMIT :limit"
                            ),
                            {"cut": time_ptr(cut), "limit": limit},
                        )
                    ).fetchall()
                return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_chat_origins(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "DELETE FROM bot_chat_origins WHERE id IN :ids "
                        "AND created_at < :cut"
                    ).bindparams(bindparam("ids", expanding=True))
                    result = await conn.execute(
                        statement, {"ids": ids, "cut": time_ptr(cut)}
                    )
                    return int(result.rowcount or 0)

            await run.step(out, "chat_origins", pick_chat_origins, apply_chat_origins)

            # A mapping goes only after its native log is settled (removed or
            # confirmed missing); errors and unsupported engines stay listed.
            async def pick_native_mappings(limit: int) -> list[str]:
                async with self.engine.connect() as conn:
                    statement = text(
                        "SELECT id FROM bot_native_sessions WHERE status IN :statuses "
                        "AND cleanup_status IN :settled AND finished_at < :cut "
                        "ORDER BY finished_at LIMIT :limit"
                    ).bindparams(
                        bindparam("statuses", expanding=True),
                        bindparam("settled", expanding=True),
                    )
                    rows = (
                        await conn.execute(
                            statement,
                            {
                                "statuses": _BOT_NATIVE_FINISHED,
                                "settled": _BOT_NATIVE_CLEANUP_SETTLED,
                                "cut": time_ptr(cut),
                                "limit": limit,
                            },
                        )
                    ).fetchall()
                return [row_str(_row_mapping(row), "id") for row in rows]

            async def apply_native_mappings(ids: list[str]) -> int:
                async with self._write_tx() as conn:
                    statement = text(
                        "DELETE FROM bot_native_sessions WHERE id IN :ids "
                        "AND status IN :statuses AND cleanup_status IN :settled "
                        "AND finished_at < :cut"
                    ).bindparams(
                        bindparam("ids", expanding=True),
                        bindparam("statuses", expanding=True),
                        bindparam("settled", expanding=True),
                    )
                    result = await conn.execute(
                        statement,
                        {
                            "ids": ids,
                            "statuses": _BOT_NATIVE_FINISHED,
                            "settled": _BOT_NATIVE_CLEANUP_SETTLED,
                            "cut": time_ptr(cut),
                        },
                    )
                    return int(result.rowcount or 0)

            await run.step(
                out, "native_mappings", pick_native_mappings, apply_native_mappings
            )

        if run.err is not None:
            raise run.err
        return out

    # --- native log cleanup ------------------------------------------------

    async def due_bot_native_cleanups(
        self, cut: dt.datetime, limit: int
    ) -> list[BotNativeCleanup]:
        """List finished mappings older than ``cut`` whose log was not cleaned
        yet (or failed last time).

        A mapping is skipped while another mapping of the same native session
        is still running or not yet due, so a shared native log is only
        removed when every turn using it has expired.
        """
        async with self.engine.connect() as conn:
            statement = text(
                f"SELECT {_NATIVE_SESSION_COLUMNS} FROM bot_native_sessions "
                "WHERE status IN :statuses AND finished_at < :cut "
                "AND (cleanup_status = '' OR cleanup_status IS NULL "
                "OR cleanup_status = :error) "
                "ORDER BY finished_at LIMIT :limit"
            ).bindparams(bindparam("statuses", expanding=True))
            rows = (
                await conn.execute(
                    statement,
                    {
                        "statuses": _BOT_NATIVE_FINISHED,
                        "cut": time_ptr(cut),
                        "error": BOT_NATIVE_CLEANUP_ERROR,
                        "limit": limit,
                    },
                )
            ).fetchall()
        out: list[BotNativeCleanup] = []
        for row in rows:
            m = _row_mapping(row)
            row_id = row_str(m, "id")
            user_id = row_int(m, "user_id")
            shared = _shared_native_ids(
                row_str(m, "native_session_id"),
                row_str(m, "requested_session_id"),
            )
            if shared:
                async with self.engine.connect() as conn:
                    busy_statement = text(
                        "SELECT COUNT(*) FROM bot_native_sessions "
                        "WHERE id <> :id AND user_id = :user "
                        "AND (native_session_id IN :shared "
                        "OR requested_session_id IN :shared) "
                        "AND (status NOT IN :statuses OR finished_at IS NULL "
                        "OR finished_at >= :cut)"
                    ).bindparams(
                        bindparam("shared", expanding=True),
                        bindparam("statuses", expanding=True),
                    )
                    busy = (
                        await conn.execute(
                            busy_statement,
                            {
                                "id": row_id,
                                "user": user_id,
                                "shared": shared,
                                "statuses": _BOT_NATIVE_FINISHED,
                                "cut": time_ptr(cut),
                            },
                        )
                    ).scalar()
                if int(busy or 0) > 0:
                    continue
            out.append(
                BotNativeCleanup(
                    id=row_id,
                    engine=row_str(m, "engine"),
                    storage_scope=row_str(m, "storage_scope"),
                    user_id=user_id,
                    requested_session_id=row_str(m, "requested_session_id"),
                    native_id=row_str(m, "native_session_id"),
                    finished_at=row_time(m, "finished_at"),
                )
            )
        return out

    async def record_bot_native_cleanup(
        self, res: BotNativeCleanupResult, now: dt.datetime
    ) -> None:
        """Store the outcome of one mapping."""
        paths = "\n".join(res.paths)
        if len(paths) > 512:
            paths = paths[:509] + "..."
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE bot_native_sessions SET cleanup_status = :status, "
                    "cleanup_detail = :detail, log_path = :paths, "
                    "cleaned_at = :now WHERE id = :id "
                    "AND (cleanup_status = '' OR cleanup_status IS NULL "
                    "OR cleanup_status = :error)"
                ),
                {
                    "status": res.status,
                    "detail": truncate_bot_detail(res.detail),
                    "paths": paths,
                    "now": time_ptr(now),
                    "id": res.id,
                    "error": BOT_NATIVE_CLEANUP_ERROR,
                },
            )

    async def bot_native_cleanup_state(self, id: str) -> tuple[str, str, str]:
        """The stored cleanup outcome of a mapping ``(status, paths, detail)``."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT cleanup_status, log_path, cleanup_detail "
                        "FROM bot_native_sessions WHERE id = :id LIMIT 1"
                    ),
                    {"id": id},
                )
            ).first()
        if row is None:
            raise LookupError("bot native session not found")
        m = _row_mapping(row)
        return (
            row_str(m, "cleanup_status"),
            row_str(m, "log_path"),
            row_str(m, "cleanup_detail"),
        )


def _shared_native_ids(native_session_id: str, requested_session_id: str) -> list[str]:
    out: list[str] = []
    for value in (native_session_id, requested_session_id):
        if value.strip() != "":
            out.append(value)
    return out


__all__ = [
    "BOT_NATIVE_CLEANUP_ERROR",
    "BOT_NATIVE_CLEANUP_MISSING",
    "BOT_NATIVE_CLEANUP_REMOVED",
    "BOT_NATIVE_CLEANUP_UNSUPPORTED",
    "BotNativeCleanup",
    "BotNativeCleanupResult",
    "BotRetentionMixin",
]