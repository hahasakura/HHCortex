"""Bot native CLI sessions.

``bot_native_sessions`` maps one Bot model turn to the native CLI session it
ran in. It is written before the CLI starts, so every Bot-originated native log
can later be located and cleaned without touching other sources that share the
user's CLI home. One Bot conversation maps to many rows: one per interaction
and per native session actually created.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ._db import time_ptr, utc_now
from ._rows import row_int, row_str, row_time
from .bot_interactions import random_hex

_NATIVE_SESSION_COLUMNS = (
    "id, config_id, project_id, user_id, conversation_id, bot_session_id, "
    "interaction_id, engine, requested_session_id, native_session_id, "
    "storage_scope, log_path, status, cleanup_status, cleanup_detail, "
    "created_at, finished_at, cleaned_at"
)


@dataclass
class BotNativeSession:
    """Native session input mapping."""

    config_id: str = ""
    project_id: str = ""
    conversation_id: str = ""
    bot_session_id: str = ""
    interaction_id: str = ""
    user_id: int = 0
    engine: str = ""
    requested_session_id: str = ""
    storage_scope: str = ""


def _row_mapping(row) -> Any:
    return getattr(row, "_mapping", row)


class BotNativeSessionsMixin:
    """Assistant repository methods for native sessions."""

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

    async def start_bot_native_session(self, in_: BotNativeSession) -> str:
        """Record the mapping before the CLI process starts.

        A failure must stop the turn: an unmapped Bot log could not be cleaned.
        """
        row_id = "bns-" + random_hex(12)
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "INSERT INTO bot_native_sessions (id, config_id, project_id, "
                    "user_id, conversation_id, bot_session_id, interaction_id, "
                    "engine, requested_session_id, native_session_id, storage_scope, "
                    "log_path, status, cleanup_status, cleanup_detail, created_at, "
                    "finished_at, cleaned_at) VALUES (:id, :config_id, :project_id, "
                    ":user_id, :conversation_id, :bot_session_id, :interaction_id, "
                    ":engine, :requested_session_id, '', :storage_scope, '', :status, "
                    "'', '', :created_at, NULL, NULL)"
                ),
                {
                    "id": row_id,
                    "config_id": in_.config_id,
                    "project_id": in_.project_id,
                    "user_id": in_.user_id,
                    "conversation_id": in_.conversation_id,
                    "bot_session_id": in_.bot_session_id,
                    "interaction_id": in_.interaction_id,
                    "engine": in_.engine,
                    "requested_session_id": in_.requested_session_id,
                    "storage_scope": in_.storage_scope,
                    "status": "started",
                    "created_at": time_ptr(utc_now()),
                },
            )
        return row_id

    async def finish_bot_native_session(
        self, id: str, native_session_id: str, status: str
    ) -> str:
        """Store the native session ID the CLI reported and the terminal state.

        When the CLI created a different session than the mapping already
        records, a new mapping row is added so both stay traceable; the ID
        actually written is returned.
        """
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_NATIVE_SESSION_COLUMNS} FROM bot_native_sessions "
                        "WHERE id = :id LIMIT 1" + self._lock_clause()
                    ),
                    {"id": id},
                )
            ).first()
            if row is None:
                raise LookupError("bot native session not found")
            m = _row_mapping(row)
            current_native = row_str(m, "native_session_id")
            now = utc_now()
            now_text = time_ptr(now)
            if (
                current_native != ""
                and native_session_id != ""
                and current_native != native_session_id
            ):
                extra_id = "bns-" + random_hex(12)
                await conn.execute(
                    text(
                        "INSERT INTO bot_native_sessions ("
                        + _NATIVE_SESSION_COLUMNS
                        + ") VALUES ("
                        + ", ".join(
                            f":{c.strip()}" for c in _NATIVE_SESSION_COLUMNS.split(",")
                        )
                        + ")"
                    ),
                    {
                        "id": extra_id,
                        "config_id": row_str(m, "config_id"),
                        "project_id": row_str(m, "project_id"),
                        "user_id": row_int(m, "user_id"),
                        "conversation_id": row_str(m, "conversation_id"),
                        "bot_session_id": row_str(m, "bot_session_id"),
                        "interaction_id": row_str(m, "interaction_id"),
                        "engine": row_str(m, "engine"),
                        "requested_session_id": row_str(m, "requested_session_id"),
                        "native_session_id": native_session_id,
                        "storage_scope": row_str(m, "storage_scope"),
                        "log_path": row_str(m, "log_path"),
                        "status": status,
                        "cleanup_status": row_str(m, "cleanup_status"),
                        "cleanup_detail": row_str(m, "cleanup_detail"),
                        "created_at": now_text,
                        "finished_at": now_text,
                        "cleaned_at": time_ptr(row_time(m, "cleaned_at")),
                    },
                )
                return extra_id
            if native_session_id != "":
                await conn.execute(
                    text(
                        "UPDATE bot_native_sessions SET status = :status, "
                        "native_session_id = :native, finished_at = :finished "
                        "WHERE id = :id"
                    ),
                    {
                        "status": status,
                        "native": native_session_id,
                        "finished": now_text,
                        "id": id,
                    },
                )
            else:
                await conn.execute(
                    text(
                        "UPDATE bot_native_sessions SET status = :status, "
                        "finished_at = :finished WHERE id = :id"
                    ),
                    {"status": status, "finished": now_text, "id": id},
                )
        return id

    async def bot_native_sessions(
        self, interaction_id: str
    ) -> tuple[list[BotNativeSession], list[str]]:
        """List mappings of one interaction (diagnostics, tests).

        Returns the mappings plus ``"<native_session_id>|<status>"`` strings
        for each row.
        """
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {_NATIVE_SESSION_COLUMNS} FROM bot_native_sessions "
                        "WHERE interaction_id = :interaction "
                        "ORDER BY created_at, id"
                    ),
                    {"interaction": interaction_id},
                )
            ).fetchall()
        out: list[BotNativeSession] = []
        native: list[str] = []
        for row in rows:
            m = _row_mapping(row)
            out.append(
                BotNativeSession(
                    config_id=row_str(m, "config_id"),
                    project_id=row_str(m, "project_id"),
                    conversation_id=row_str(m, "conversation_id"),
                    bot_session_id=row_str(m, "bot_session_id"),
                    interaction_id=row_str(m, "interaction_id"),
                    user_id=row_int(m, "user_id"),
                    engine=row_str(m, "engine"),
                    requested_session_id=row_str(m, "requested_session_id"),
                    storage_scope=row_str(m, "storage_scope"),
                )
            )
            native.append(
                row_str(m, "native_session_id") + "|" + row_str(m, "status")
            )
        return out, native


__all__ = [
    "BotNativeSession",
    "BotNativeSessionsMixin",
]