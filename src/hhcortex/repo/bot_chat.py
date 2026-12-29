"""Chat origins of runs and chat clarification sessions.

The repository methods live in ``BotChatMixin``, which is composed into ``AssistantRepo``.
"""

from __future__ import annotations

import copy
import inspect
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models
from hhcortex.domain.constants import (
    BotClarifyAnalyzing,
    BotClarifyAsking,
    BotClarifyConcluded,
    BotClarifyPaused,
    BotClarifySaving,
)

from ._db import insert_ignore, payload_value, time_ptr, upsert_columns, utc_now
from ._rows import row_int, row_str, row_time
from .bot_interactions import _INTERACTION_COLUMNS, interaction_from_row, random_hex
from .notifications import bot_run_origin as _notifications_bot_run_origin
from .users import hex_sha256

_BOT_CLARIFY_ACTIVE_STATUSES = [
    BotClarifyAnalyzing,
    BotClarifyAsking,
    BotClarifyPaused,
    BotClarifyConcluded,
    BotClarifySaving,
]

_BOT_CLARIFY_OPEN_STATUSES = [BotClarifyAnalyzing, BotClarifyAsking]

_CLARIFY_COLUMNS = (
    "id, config_id, project_id, conversation_id, issue_id, chat_type, chat_id, "
    "starter_sender, starter_user_id, status, round, payload, last_answer_at, "
    "last_activity_at, version, created_at, updated_at"
)


class BotClarifyActiveError(Exception):
    """The conversation or requirement already has a clarification in progress.

    ``session`` carries the existing session.
    """

    def __init__(self, session: models.BotClarifySession | None = None) -> None:
        super().__init__("bot_clarify_active")
        self.session = session


class BotClarifyUnchangedError(Exception):
    """Unchanged clarification error; lets an update callback leave the row unchanged."""

    def __init__(self) -> None:
        super().__init__("bot_clarify_unchanged")


def _row_mapping(row) -> Any:
    return getattr(row, "_mapping", row)


def bot_issue_origin_id(conversation_id: str, issue_id: str) -> str:
    """The ID of the origin row of a requirement in a conversation."""
    return hex_sha256("issue\x00" + conversation_id + "\x00" + issue_id)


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


def _clarify_payload(session: models.BotClarifySession) -> str:
    """Marshal the clarification payload object, omitting empty fields."""
    out: dict[str, Any] = {}
    if session.language != "":
        out["language"] = session.language
    if session.round_message != "":
        out["roundMessage"] = session.round_message
    if session.questions:
        out["questions"] = [q.to_wire() for q in session.questions]
    if session.general:
        out["general"] = [a.to_wire() for a in session.general]
    if session.pending:
        out["pending"] = [p.to_wire() for p in session.pending]
    if session.summary != "":
        out["summary"] = session.summary
    if session.error != "":
        out["error"] = session.error
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _clarify_from_row(row) -> models.BotClarifySession:
    m = _row_mapping(row)
    session = models.BotClarifySession(
        id=row_str(m, "id"),
        config_id=row_str(m, "config_id"),
        project_id=row_str(m, "project_id"),
        conversation_id=row_str(m, "conversation_id"),
        chat_type=row_str(m, "chat_type"),
        chat_id=row_str(m, "chat_id"),
        issue_id=row_str(m, "issue_id"),
        starter_sender=row_str(m, "starter_sender"),
        starter_user_id=row_int(m, "starter_user_id"),
        status=row_str(m, "status"),
        round=row_int(m, "round"),
        last_answer_at=row_time(m, "last_answer_at"),
        last_activity_at=row_time(m, "last_activity_at"),
        version=row_int(m, "version"),
        created_at=row_time(m, "created_at"),
        updated_at=row_time(m, "updated_at"),
    )
    raw = row_str(m, "payload")
    if raw == "":
        return session
    try:
        data = payload_value(raw)
        if not isinstance(data, dict):
            raise TypeError("payload is not an object")

        def _text(name: str) -> str:
            value = data.get(name)
            if value is None:
                return ""
            if not isinstance(value, str):
                raise TypeError(f"payload field {name} is not a string")
            return value

        language = _text("language")
        round_message = _text("roundMessage")
        summary = _text("summary")
        error = _text("error")
        questions_raw = data.get("questions")
        if questions_raw is None:
            questions_raw = []
        general_raw = data.get("general")
        if general_raw is None:
            general_raw = []
        pending_raw = data.get("pending")
        if pending_raw is None:
            pending_raw = []
        if not (
            isinstance(questions_raw, list)
            and isinstance(general_raw, list)
            and isinstance(pending_raw, list)
        ):
            raise TypeError("payload lists are malformed")
        questions = [
            models.BotClarifyQuestion.from_wire(item) for item in questions_raw
        ]
        general = [models.BotClarifyAnswer.from_wire(item) for item in general_raw]
        pending = [models.BotClarifyPending.from_wire(item) for item in pending_raw]
    except (TypeError, ValueError, KeyError, AttributeError):
        return session
    session.language = language
    session.round_message = round_message
    session.questions = questions
    session.general = general
    session.pending = pending
    session.summary = summary
    session.error = error
    return session


def _clarify_insert_values(session: models.BotClarifySession) -> dict[str, Any]:
    return {
        "id": session.id,
        "config_id": session.config_id,
        "project_id": session.project_id,
        "conversation_id": session.conversation_id,
        "issue_id": session.issue_id,
        "chat_type": session.chat_type,
        "chat_id": session.chat_id,
        "starter_sender": session.starter_sender,
        "starter_user_id": session.starter_user_id,
        "status": session.status,
        "round": session.round,
        "payload": _clarify_payload(session),
        "last_answer_at": time_ptr(session.last_answer_at),
        "last_activity_at": time_ptr(session.last_activity_at),
        "version": session.version,
        "created_at": time_ptr(session.created_at),
        "updated_at": time_ptr(session.updated_at),
    }


class BotChatMixin:
    """Assistant repository methods for bot chat."""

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

    # --- chat origins ------------------------------------------------------

    async def record_bot_chat_origin(self, o: models.BotChatOrigin) -> None:
        """Store where a run or a requirement came from.

        The first origin of a run wins (a later approval elsewhere does not
        move its notifications); a requirement row is refreshed so the latest
        one of the conversation is found.
        """
        if (
            o.config_id == ""
            or o.conversation_id == ""
            or (o.run_id == "" and o.issue_id == "")
        ):
            return
        values: dict[str, Any] = {
            "config_id": o.config_id,
            "project_id": o.project_id,
            "conversation_id": o.conversation_id,
            "chat_type": o.chat_type,
            "chat_id": o.chat_id,
            "sender_id": o.sender_id,
            "user_id": o.user_id,
            "issue_id": o.issue_id,
            "run_id": o.run_id,
            "created_at": time_ptr(utc_now()),
        }
        async with self._write_tx() as conn:
            if o.run_id != "":
                values["id"] = hex_sha256("run\x00" + o.run_id)
                await insert_ignore(
                    conn, "bot_chat_origins", values, is_mysql=self._is_mysql()
                )
                return
            values["id"] = bot_issue_origin_id(o.conversation_id, o.issue_id)
            await upsert_columns(
                conn,
                "bot_chat_origins",
                values,
                ["created_at", "sender_id", "user_id"],
                is_mysql=self._is_mysql(),
            )

    async def bot_run_origin(self, run_id: str) -> models.BotChatOrigin | None:
        """The chat a run was started from, or ``None``."""
        if run_id == "":
            return None
        async with self.engine.connect() as conn:
            return await _notifications_bot_run_origin(conn, run_id)

    async def latest_bot_chat_issue(self, conversation_id: str) -> str | None:
        """The requirement most recently created or started from a conversation."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT issue_id FROM bot_chat_origins "
                        "WHERE conversation_id = :conversation "
                        "AND issue_id <> '' "
                        "ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"conversation": conversation_id},
                )
            ).first()
        if row is None:
            return None
        issue_id = row_str(_row_mapping(row), "issue_id")
        return issue_id if issue_id != "" else None

    # --- clarification sessions --------------------------------------------

    async def create_bot_clarify_session(
        self, s: models.BotClarifySession
    ) -> models.BotClarifySession:
        """Open a session unless the conversation or the requirement already
        has an active one, which is returned with ``BotClarifyActiveError``."""
        out = copy.deepcopy(s)
        statement = text(
            f"SELECT {_CLARIFY_COLUMNS} FROM bot_clarify_sessions "
            "WHERE (conversation_id = :conversation OR issue_id = :issue) "
            "AND status IN :statuses LIMIT 1"
            + self._lock_clause()
        ).bindparams(bindparam("statuses", expanding=True))
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    statement,
                    {
                        "conversation": s.conversation_id,
                        "issue": s.issue_id,
                        "statuses": _BOT_CLARIFY_ACTIVE_STATUSES,
                    },
                )
            ).first()
            if row is not None:
                # Raises inside the transaction so no row is inserted; the
                # existing session travels on the exception.
                raise BotClarifyActiveError(_clarify_from_row(row))
            now = utc_now()
            if out.id == "":
                out.id = "clarify-" + random_hex(12)
            out.version = 1
            out.created_at = now
            out.updated_at = now
            out.last_activity_at = now
            await conn.execute(
                text(
                    "INSERT INTO bot_clarify_sessions ("
                    + _CLARIFY_COLUMNS
                    + ") VALUES ("
                    + ", ".join(f":{c.strip()}" for c in _CLARIFY_COLUMNS.split(","))
                    + ")"
                ),
                _clarify_insert_values(out),
            )
        return out

    async def bot_clarify_session(self, id: str) -> models.BotClarifySession:
        """Read one session; raises ``LookupError`` when absent."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_CLARIFY_COLUMNS} FROM bot_clarify_sessions "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": id},
                )
            ).first()
        if row is None:
            raise LookupError("bot clarify session not found")
        return _clarify_from_row(row)

    async def active_bot_clarify_session(
        self, conversation_id: str
    ) -> models.BotClarifySession | None:
        """The session in progress in a conversation."""
        async with self.engine.connect() as conn:
            statement = text(
                f"SELECT {_CLARIFY_COLUMNS} FROM bot_clarify_sessions "
                "WHERE conversation_id = :conversation AND status IN :statuses "
                "ORDER BY created_at DESC LIMIT 1"
            ).bindparams(bindparam("statuses", expanding=True))
            row = (
                await conn.execute(
                    statement,
                    {
                        "conversation": conversation_id,
                        "statuses": _BOT_CLARIFY_ACTIVE_STATUSES,
                    },
                )
            ).first()
        if row is None:
            return None
        session = _clarify_from_row(row)
        return session if session.id != "" else None

    async def active_bot_clarify_issue(self, issue_id: str) -> bool:
        """Whether a requirement is being clarified in a chat."""
        async with self.engine.connect() as conn:
            statement = text(
                "SELECT COUNT(*) FROM bot_clarify_sessions "
                "WHERE issue_id = :issue AND status IN :statuses"
            ).bindparams(bindparam("statuses", expanding=True))
            count = (
                await conn.execute(
                    statement,
                    {"issue": issue_id, "statuses": _BOT_CLARIFY_ACTIVE_STATUSES},
                )
            ).scalar()
        return int(count or 0) > 0

    async def update_bot_clarify_session(self, id: str, fn) -> models.BotClarifySession:
        """Apply ``fn`` to the current session and write it back if nobody
        changed it meanwhile (optimistic version check, retried).

        ``fn`` may raise :class:`BotClarifyUnchangedError` to skip the write;
        any other error is re-raised as is with the current session reachable
        through that exception's ``session`` attribute.
        """
        for _ in range(8):
            current = await self.bot_clarify_session(id)
            next_session = copy.deepcopy(current)
            try:
                result = fn(next_session)
                if inspect.isawaitable(result):
                    await result
            except BotClarifyUnchangedError:
                return current
            except Exception as err:
                try:
                    err.session = current  # type: ignore[attr-defined]
                except (AttributeError, TypeError):
                    pass
                raise
            next_session.version = current.version + 1
            next_session.updated_at = utc_now()
            async with self._write_tx() as conn:
                result = await conn.execute(
                    text(
                        "UPDATE bot_clarify_sessions SET status = :status, "
                        "round = :round, payload = :payload, "
                        "last_answer_at = :last_answer_at, "
                        "last_activity_at = :last_activity_at, "
                        "version = :version, updated_at = :updated_at "
                        "WHERE id = :id AND version = :expected"
                    ),
                    {
                        "status": next_session.status,
                        "round": next_session.round,
                        "payload": _clarify_payload(next_session),
                        "last_answer_at": time_ptr(next_session.last_answer_at),
                        "last_activity_at": time_ptr(next_session.last_activity_at),
                        "version": next_session.version,
                        "updated_at": time_ptr(next_session.updated_at),
                        "id": id,
                        "expected": current.version,
                    },
                )
                if (result.rowcount or 0) == 1:
                    return next_session
        raise ValueError("澄清状态频繁变化，请稍后重试")

    async def open_bot_clarify_sessions(self, limit: int) -> list[models.BotClarifySession]:
        """Sessions that are analyzing or collecting answers, for the timers."""
        async with self.engine.connect() as conn:
            statement = text(
                f"SELECT {_CLARIFY_COLUMNS} FROM bot_clarify_sessions "
                "WHERE status IN :statuses ORDER BY updated_at LIMIT :limit"
            ).bindparams(bindparam("statuses", expanding=True))
            rows = (
                await conn.execute(
                    statement,
                    {"statuses": _BOT_CLARIFY_OPEN_STATUSES, "limit": limit},
                )
            ).fetchall()
        return [_clarify_from_row(row) for row in rows]

    async def bot_interaction_by_platform_message(
        self, bot_id: str, platform_message_id: str
    ) -> models.BotInteraction | None:
        """Find the message a Bot sent with the given platform message ID."""
        if platform_message_id == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_INTERACTION_COLUMNS} FROM bot_interactions "
                        "WHERE bot_id = :bot AND platform_message_id = :platform "
                        "LIMIT 1"
                    ),
                    {"bot": bot_id, "platform": platform_message_id},
                )
            ).first()
        if row is None:
            return None
        item = interaction_from_row(row)
        return item if item.id != "" else None


__all__ = [
    "BotChatMixin",
    "BotClarifyActiveError",
    "BotClarifyUnchangedError",
    "bot_issue_origin_id",
]