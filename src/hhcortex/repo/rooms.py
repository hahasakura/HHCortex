"""Project group chats and their messages.

A room row carries the room columns plus the
marshalled ``ChatRoom`` payload; a message row carries the routing columns
(room, author, kind, issue, thread) plus the marshalled ``ChatMessage``. Reads
decode the payload and backfill the columns the payload may omit, and a row
whose payload does not decode is skipped rather than failing the page.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import constants, models

from ._db import (
    json_text,
    payload_mentions,
    payload_one,
    payload_value,
    time_ptr,
    upsert,
    utc_now,
)
from ._rows import row_get, row_int, row_str

DEFAULT_MESSAGE_LIMIT = 200
ATTACHMENT_SCAN_LIMIT = 20


@dataclass
class RoomSignal:
    """Attention signals for one room."""

    pending_approvals: int = 0
    live_runs: int = 0
    lanes: int = 0

    def to_wire(self) -> dict[str, int]:
        return {
            "pendingApprovals": self.pending_approvals,
            "liveRuns": self.live_runs,
            "lanes": self.lanes,
        }


def _message_from_payload(raw: Any) -> models.ChatMessage | None:
    """Decode one stored message payload; ``None`` when it does not decode."""
    try:
        value = payload_value(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    try:
        return models.ChatMessage.from_wire(value)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def decode_chat_message(
    row_id: str, room_id: str, raw: Any
) -> models.ChatMessage | None:
    """Decode a stored message, backfilling ID and RoomID from the row.

    The payload normally carries both ids, but a legacy row may omit them, so
    the columns fill the gap.
    """
    item = _message_from_payload(raw)
    if item is None:
        return None
    if item.id == "":
        item.id = row_id
    if item.room_id == "":
        item.room_id = room_id
    return item


def decode_chat_messages_reversed(
    rows: Sequence[Mapping[str, Any]],
) -> list[models.ChatMessage]:
    """Decode a newest-first page into oldest-first order.

    Rows whose payload does not decode are skipped. A ``None`` page reads as an
    empty page, never ``None``.
    """
    out: list[models.ChatMessage] = []
    for row in reversed(list(rows or [])):
        item = decode_chat_message(
            row_str(row, "id"), row_str(row, "room_id"), row_get(row, "payload")
        )
        if item is not None:
            out.append(item)
    return out


def _decode_room(row: Mapping[str, Any]) -> models.ChatRoom | None:
    """Decode one room row and backfill id/projectId/name from its columns."""
    try:
        value = payload_value(row_get(row, "payload"))
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    try:
        item = models.ChatRoom.from_wire(value)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    if item.id == "":
        item.id = row_str(row, "id")
    if item.project_id == "":
        item.project_id = row_str(row, "project_id")
    if item.name == "":
        item.name = row_str(row, "name")
    return item


def _clamp_limit(limit: int) -> int:
    """Clamp limits outside the page range to the full page of 200."""
    if limit <= 0 or limit > DEFAULT_MESSAGE_LIMIT:
        return DEFAULT_MESSAGE_LIMIT
    return limit


class RoomsRepo:
    """RoomsRepo owns chat_rooms and chat_messages."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    async def rooms(self, project_id: str = "") -> list[models.ChatRoom]:
        """Every room, newest activity first, optionally of one project."""
        project_id = (project_id or "").strip()
        sql = "SELECT id, project_id, name, payload FROM chat_rooms"
        params: dict[str, Any] = {}
        if project_id != "":
            sql += " WHERE project_id = :project"
            params["project"] = project_id
        sql += " ORDER BY updated_at DESC"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).mappings().all()
        except Exception:
            return []
        out: list[models.ChatRoom] = []
        for row in rows:
            item = _decode_room(row)
            if item is not None:
                out.append(item)
        return out

    async def room(self, room_id: str) -> models.ChatRoom | None:
        async with self.engine.connect() as conn:
            try:
                return await payload_one(
                    conn,
                    "chat_rooms",
                    (room_id or "").strip(),
                    models.ChatRoom.from_wire,
                )
            except (TypeError, ValueError):
                # Malformed payloads are reported as not found.
                return None

    async def put_room(self, value: models.ChatRoom) -> None:
        """Store a room, keeping its creation time and old ownership defaults."""
        value = copy.deepcopy(value)
        now = utc_now()
        old = await self.room(value.id)
        if old is not None:
            value.created_at = old.created_at
            if value.created_by == 0:
                value.created_by = old.created_by
            if value.project_id == "":
                value.project_id = old.project_id
        elif value.created_at is None or value.created_at.year <= 1:
            value.created_at = now
        value.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "chat_rooms",
                {
                    "id": value.id,
                    "project_id": value.project_id,
                    "name": value.name,
                    "created_by": value.created_by,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def messages(self, room_id: str, limit: int = 0) -> list[models.ChatMessage]:
        """The newest page of a room, returned oldest first."""
        room_id = (room_id or "").strip()
        if room_id == "":
            return []
        limit = _clamp_limit(limit)
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, room_id, payload FROM chat_messages "
                                "WHERE room_id = :room "
                                "ORDER BY created_at DESC, id DESC LIMIT :limit"
                            ),
                            {"room": room_id, "limit": limit},
                        )
                    )
                    .mappings()
                    .all()
                )
        except Exception:
            return []
        return decode_chat_messages_reversed(rows)

    async def dispatch_message(
        self, room_id: str, run_id: str
    ) -> models.ChatMessage | None:
        """Find the dispatch card of roomID that started runID.

        The card may have scrolled out of the latest ``messages`` page, so the
        lookup scans every dispatch card of the room, newest first.
        """
        room_id, run_id = (room_id or "").strip(), (run_id or "").strip()
        if room_id == "" or run_id == "":
            return None
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, room_id, payload FROM chat_messages "
                                "WHERE room_id = :room AND kind = :kind "
                                "ORDER BY created_at DESC"
                            ),
                            {"room": room_id, "kind": constants.ChatKindDispatch},
                        )
                    )
                    .mappings()
                    .all()
                )
        except Exception:
            return None
        for row in rows:
            item = decode_chat_message(
                row_str(row, "id"), row_str(row, "room_id"), row_get(row, "payload")
            )
            if item is not None and item.run_id == run_id:
                return item
        return None

    async def message_with_attachment(
        self, room_id: str, attachment_id: str
    ) -> models.ChatMessage | None:
        """Find the room message that carries an attachment.

        The payload is scanned with LIKE because attachments live only in the
        JSON; an id containing a wildcard would match unrelated rows, so such
        an id is rejected before the query.
        """
        if (
            room_id == ""
            or attachment_id == ""
            or any(ch in attachment_id for ch in "%_\\")
        ):
            return None
        cast = "CAST(payload AS CHAR)" if self._is_mysql() else "CAST(payload AS TEXT)"
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, room_id, payload FROM chat_messages "
                                f"WHERE room_id = :room AND {cast} LIKE :pattern "
                                f"LIMIT {ATTACHMENT_SCAN_LIMIT}"
                            ),
                            {"room": room_id, "pattern": "%" + attachment_id + "%"},
                        )
                    )
                    .mappings()
                    .all()
                )
        except Exception:
            return None
        for row in rows:
            item = _message_from_payload(row_get(row, "payload"))
            if item is None:
                continue
            if any(a.id == attachment_id for a in item.attachments):
                return item
        return None

    async def room_attachments_in_use(self, ids: list[str]) -> dict[str, bool]:
        """Which attachment ids a chat message still carries.

        The AI reply to a room message reuses the poster's attachments; a scan
        failure propagates because a caller that deletes unreferenced files
        must then keep everything.
        """
        async with self.engine.connect() as conn:
            return await payload_mentions(
                conn, "chat_messages", ids, is_mysql=self._is_mysql()
            )

    async def timeline_messages(
        self, room_id: str, thread_id: str = "", limit: int = 0
    ) -> list[models.ChatMessage]:
        """The newest page of one timeline: main when threadID is empty."""
        room_id, thread_id = (room_id or "").strip(), (thread_id or "").strip()
        if room_id == "":
            return []
        limit = _clamp_limit(limit)
        sql = "SELECT id, room_id, payload FROM chat_messages WHERE room_id = :room"
        params: dict[str, Any] = {"room": room_id}
        if thread_id == "":
            sql += " AND (thread_id = '' OR thread_id IS NULL)"
        else:
            sql += " AND thread_id = :thread"
            params["thread"] = thread_id
        sql += " ORDER BY created_at DESC, id DESC LIMIT :limit"
        params["limit"] = limit
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).mappings().all()
        except Exception:
            return []
        return decode_chat_messages_reversed(rows)

    async def thread_message_counts(self, room_id: str) -> dict[str, int]:
        """How many messages each thread of roomID holds."""
        out: dict[str, int] = {}
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT thread_id, COUNT(*) AS n FROM chat_messages "
                                "WHERE room_id = :room AND thread_id <> '' "
                                "GROUP BY thread_id"
                            ),
                            {"room": (room_id or "").strip()},
                        )
                    )
                    .mappings()
                    .all()
                )
        except Exception:
            return out
        for row in rows:
            out[row_str(row, "thread_id")] = row_int(row, "n")
        return out

    async def dispatch_messages(self, room_id: str) -> list[models.ChatMessage]:
        """Every dispatch card of roomID, oldest first."""
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, room_id, payload FROM chat_messages "
                                "WHERE room_id = :room AND kind = :kind "
                                "ORDER BY created_at, id"
                            ),
                            {
                                "room": (room_id or "").strip(),
                                "kind": constants.ChatKindDispatch,
                            },
                        )
                    )
                    .mappings()
                    .all()
                )
        except Exception:
            return []
        out: list[models.ChatMessage] = []
        for row in rows:
            item = _message_from_payload(row_get(row, "payload"))
            if item is None:
                continue
            if item.id == "":
                item.id = row_str(row, "id")
            out.append(item)
        return out

    async def room_signals(self, room_ids: list[str]) -> dict[str, RoomSignal]:
        """Unresolved approvals and unfinished dispatched runs per room."""
        out: dict[str, RoomSignal] = {}
        if not room_ids:
            return out
        statement = text(
            "SELECT room_id, payload FROM chat_messages "
            "WHERE room_id IN :rooms AND kind IN :kinds"
        ).bindparams(
            bindparam("rooms", expanding=True), bindparam("kinds", expanding=True)
        )
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            statement,
                            {
                                "rooms": list(room_ids),
                                "kinds": [
                                    constants.ChatKindApproval,
                                    constants.ChatKindDispatch,
                                ],
                            },
                        )
                    )
                    .mappings()
                    .all()
                )
        except Exception:
            return out
        for row in rows:
            item = _message_from_payload(row_get(row, "payload"))
            if item is None:
                continue
            room_id = row_str(row, "room_id")
            signal = out.get(room_id)
            if signal is None:
                signal = out[room_id] = RoomSignal()
            if item.kind == constants.ChatKindDispatch:
                signal.lanes += 1
            if item.kind == constants.ChatKindApproval and not item.resolved:
                signal.pending_approvals += 1
            elif (
                item.kind == constants.ChatKindDispatch
                and item.run_id != ""
                and item.run_final == ""
            ):
                signal.live_runs += 1
        return out

    async def message(
        self, room_id: str, message_id: str
    ) -> models.ChatMessage | None:
        """One message of roomID; a message of another room is not found."""
        try:
            async with self.engine.connect() as conn:
                row = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, room_id, payload FROM chat_messages "
                                "WHERE id = :id AND room_id = :room LIMIT 1"
                            ),
                            {
                                "id": (message_id or "").strip(),
                                "room": (room_id or "").strip(),
                            },
                        )
                    )
                    .mappings()
                    .first()
                )
        except Exception:
            return None
        if row is None:
            return None
        return decode_chat_message(
            row_str(row, "id"), row_str(row, "room_id"), row_get(row, "payload")
        )

    async def put_message(self, value: models.ChatMessage) -> None:
        """Store a message; a zero creation time means now."""
        value = copy.deepcopy(value)
        if value.created_at is None or value.created_at.year <= 1:
            value.created_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "chat_messages",
                {
                    "id": value.id,
                    "room_id": value.room_id,
                    "user_id": value.user_id,
                    "kind": value.kind,
                    "issue_id": value.issue_id,
                    "thread_id": value.thread_id,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                },
                is_mysql=self._is_mysql(),
            )


__all__ = [
    "ATTACHMENT_SCAN_LIMIT",
    "DEFAULT_MESSAGE_LIMIT",
    "RoomSignal",
    "RoomsRepo",
    "decode_chat_message",
    "decode_chat_messages_reversed",
]