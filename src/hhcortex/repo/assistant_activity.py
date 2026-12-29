"""Assistant activity chunks and paging."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import bindparam, text

from hhcortex.domain import models
from hhcortex.domain.assistant import (
    AssistantUnfinishedToolLimit,
    activity_belongs_to_dispatch,
    activity_is_dispatch,
    compact_assistant_activity,
)

from ._db import insert_ignore
from ._rows import row_get, row_str

ASSISTANT_ACTIVITY_CHUNK_BYTES = 128 << 10


def _event_wire(event: models.AssistantActivityEvent) -> dict[str, Any]:
    return event.to_wire()


def split_assistant_activity(
    events: list[models.AssistantActivityEvent],
) -> tuple[list[dict[str, Any]], str]:
    """Keep page boundaries between events.

    Returns ``([], "")`` when the trace fits in a single inline page.
    """
    dispatches: set[str] = set()
    for event in events:
        if event.parent != "":
            dispatches.add(event.parent)
        if activity_is_dispatch(event) and event.id != "":
            dispatches.add(event.id)
    chunks: list[dict[str, Any]] = []
    payload = b"["
    ids: set[str] = set()

    def flush() -> None:
        nonlocal payload, ids
        chunks.append(
            {
                "chunk_no": len(chunks),
                "payload": payload + b"]",
                "dispatch_ids": json.dumps(sorted(ids), ensure_ascii=False),
            }
        )
        payload = b"["
        ids = set()

    for event in events:
        data = json.dumps(
            _event_wire(event), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if (
            len(payload) > 1
            and len(payload) + len(data) + 2 > ASSISTANT_ACTIVITY_CHUNK_BYTES
        ):
            flush()
        if len(payload) > 1:
            payload += b","
        payload += data
        if event.parent != "":
            ids.add(event.parent)
        if event.id in dispatches and event.kind in ("tool", "toolDone"):
            ids.add(event.id)
    flush()
    if len(chunks) == 1 and len(chunks[0]["payload"]) <= ASSISTANT_ACTIVITY_CHUNK_BYTES:
        return [], ""
    # Use the same revision hash as an equivalent legacy inline trace.
    digest = hashlib.sha256()
    digest.update(b"[")
    for index, chunk in enumerate(chunks):
        if index > 0:
            digest.update(b",")
        digest.update(chunk["payload"][1:-1])
    digest.update(b"]")
    return chunks, digest.hexdigest()


def assistant_activity_refs(
    messages: list[models.AssistantMessage],
) -> set[str]:
    return {message.activity_ref for message in messages if message.activity_ref != ""}


class AssistantActivityMixin:
    """Assistant repository methods for activity tracing."""

    async def assistant_activity_message(
        self, owner_id: int, session_id: str, index: int
    ) -> models.AssistantMessage | None:
        path = f"$.messages[{int(index)}]"
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT JSON_EXTRACT(payload, :path) AS message "
                        "FROM assistant_sessions WHERE id = :id AND user_id = :uid "
                        "LIMIT 1"
                    ),
                    {"path": path, "id": session_id, "uid": owner_id},
                )
            ).mappings().first()
        if row is None:
            return None
        raw = row_get(row, "message")
        if raw is None:
            return None
        if isinstance(raw, bytes | bytearray):
            raw = bytes(raw).decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            message = models.AssistantMessage.from_wire(data)
        except (TypeError, ValueError, KeyError, AttributeError):
            return None
        if message.role != "assistant":
            # A valid message index can now point to a user message after the
            # history changes. The empty trace has a different revision.
            return models.AssistantMessage(role=message.role)
        return message

    async def _save_assistant_activity_in_tx(
        self,
        conn,
        next_session: models.AssistantSession,
        old: list[models.AssistantMessage],
    ) -> None:
        """Archive new inline traces and prune unreferenced pages."""
        if len(next_session.messages) > len(old):
            next_session.messages = list(next_session.messages)
        for index in range(len(old), len(next_session.messages)):
            message = next_session.messages[index]
            if (
                message.role != "assistant"
                or message.activity_ref != ""
                or len(message.activity) == 0
            ):
                continue
            chunks, ref = split_assistant_activity(message.activity)
            if not chunks:
                continue
            for chunk in chunks:
                await insert_ignore(
                    conn,
                    "assistant_activity_chunks",
                    {
                        "session_id": next_session.id,
                        "trace_ref": ref,
                        "chunk_no": chunk["chunk_no"],
                        "payload": chunk["payload"],
                        "dispatch_ids": chunk["dispatch_ids"],
                    },
                    is_mysql=self._is_mysql(),
                )
            message.activity_ref = ref
            recent_tools = (
                AssistantUnfinishedToolLimit if message.unfinished != "" else 0
            )
            message.activity = compact_assistant_activity(
                message.activity, recent_tools
            )
        previous = assistant_activity_refs(old)
        previous -= assistant_activity_refs(next_session.messages)
        if not previous:
            return
        await conn.execute(
            text(
                "DELETE FROM assistant_activity_chunks "
                "WHERE session_id = :sid AND trace_ref IN :refs"
            ).bindparams(bindparam("refs", expanding=True)),
            {"sid": next_session.id, "refs": sorted(previous)},
        )

    async def _save_assistant_activity(
        self,
        next_session: models.AssistantSession,
        old: list[models.AssistantMessage],
    ) -> None:
        """Standalone wrapper around the transactional save helper."""
        async with self.engine.begin() as conn:
            await self._save_assistant_activity_in_tx(conn, next_session, old)

    async def _save_assistant_activity_in_conn(
        self,
        conn,
        next_session: models.AssistantSession,
        old: list[models.AssistantMessage],
    ) -> None:
        await self._save_assistant_activity_in_tx(conn, next_session, old)

    async def _copy_assistant_activity_in_tx(
        self,
        conn,
        source_id: str,
        target_id: str,
        target_messages: list[models.AssistantMessage],
    ) -> None:
        refs = assistant_activity_refs(target_messages)
        if source_id == target_id or not refs:
            return
        rows = (
            await conn.execute(
                text(
                    "SELECT DISTINCT trace_ref FROM assistant_activity_chunks "
                    "WHERE session_id = :sid AND trace_ref IN :refs"
                ).bindparams(bindparam("refs", expanding=True)),
                {"sid": target_id, "refs": sorted(refs)},
            )
        ).fetchall()
        for row in rows:
            refs.discard(row_str(row._mapping, "trace_ref"))
        if not refs:
            return
        await conn.execute(
            text(
                "INSERT INTO assistant_activity_chunks "
                "(session_id, trace_ref, chunk_no, payload, dispatch_ids) "
                "SELECT :target, trace_ref, chunk_no, payload, dispatch_ids "
                "FROM assistant_activity_chunks "
                "WHERE session_id = :source AND trace_ref IN :refs"
            ).bindparams(bindparam("refs", expanding=True)),
            {"target": target_id, "source": source_id, "refs": sorted(refs)},
        )

    async def copy_assistant_activity(
        self, source_id: str, target: models.AssistantSession
    ) -> None:
        """Copy referenced pages of a branch prefix without reading their bodies."""
        async with self.engine.begin() as conn:
            await self._copy_assistant_activity_in_tx(
                conn, source_id, target.id, target.messages
            )

    async def _copy_assistant_activity_in_conn(
        self, conn, source_id: str, target: models.AssistantSession
    ) -> None:
        await self._copy_assistant_activity_in_tx(
            conn, source_id, target.id, target.messages
        )

    async def assistant_activity_page(
        self, session_id: str, ref: str, start: int, dispatch: str
    ) -> models.AssistantActivityPage:
        """Read one page of a trace already resolved from an authorized transcript."""
        page = models.AssistantActivityPage(events=[])
        dispatch_clause = ""
        params: dict[str, Any] = {
            "sid": session_id,
            "ref": ref,
            "start": int(start),
        }
        if dispatch != "":
            if self._is_mysql():
                dispatch_clause = " AND JSON_CONTAINS(dispatch_ids, JSON_QUOTE(:dispatch))"
            else:
                dispatch_clause = (
                    " AND EXISTS (SELECT 1 FROM json_each(dispatch_ids) "
                    "WHERE value = :dispatch)"
                )
            params["dispatch"] = dispatch
        async with self.engine.connect() as conn:
            numbers = (
                await conn.execute(
                    text(
                        "SELECT chunk_no FROM assistant_activity_chunks "
                        "WHERE session_id = :sid AND trace_ref = :ref "
                        "AND chunk_no >= :start" + dispatch_clause + " "
                        "ORDER BY chunk_no LIMIT 2"
                    ),
                    params,
                )
            ).scalars().all()
            if not numbers:
                return page
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM assistant_activity_chunks "
                        "WHERE session_id = :sid AND trace_ref = :ref "
                        "AND chunk_no = :chunk LIMIT 1"
                    ),
                    {"sid": session_id, "ref": ref, "chunk": int(numbers[0])},
                )
            ).mappings().first()
        if row is None:
            return page
        raw = row_get(row, "payload")
        if isinstance(raw, bytes | bytearray):
            raw = bytes(raw).decode("utf-8", "replace")
        data = json.loads(raw) if raw else []
        if not isinstance(data, list):
            raise TypeError("assistant activity chunk is not an array")
        events = [
            event
            if isinstance(event, models.AssistantActivityEvent)
            else models.AssistantActivityEvent.from_wire(event)
            for event in data
        ]
        if dispatch != "":
            events = [
                event for event in events if activity_belongs_to_dispatch(event, dispatch)
            ]
        page.events = events
        if len(numbers) > 1:
            page.next = int(numbers[1])
        return page


__all__ = [
    "ASSISTANT_ACTIVITY_CHUNK_BYTES",
    "AssistantActivityMixin",
    "assistant_activity_refs",
    "split_assistant_activity",
]