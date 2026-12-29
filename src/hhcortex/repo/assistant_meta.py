"""Assistant metadata helpers: context, sandbox, search, cleanup, notices, refs."""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sqlalchemy import bindparam, text

from hhcortex.domain import models

from ._db import (
    as_datetime,
    json_text,
    payload_mentions,
    payload_value,
    time_ptr,
    utc_now,
)
from ._rows import row_get, row_int, row_str, row_time
from .assistant import (
    ASSISTANT_SESSION_COLUMNS,
    ASSISTANT_TASK_COLUMNS,
    AssistantProjectCredentialUnavailableError,
    assistant_record_id,
    assistant_title_from_messages,
    derive_assistant_participants,
    encode_assistant_session,
    is_zero_time,
    unix_milli,
)
from .issue_sidebar import (
    SIDEBAR_BATCH_SIZE,
    IssueSidebarMixin,
    SidebarIssue,
    issue_sidebar_identities,
)
from .project_credentials import ProjectCredentialUnavailableError

logger = logging.getLogger(__name__)

ASSISTANT_SEARCH_CHUNK = 64
ASSISTANT_SESSION_ID_CHUNK = 500
ASSISTANT_MESSAGE_COUNT_CHUNK = 500
ASSISTANT_TITLE_BACKFILL_CHUNK = 50
ASSISTANT_DEFAULT_TITLE = "新对话"
ASSISTANT_PARTICIPANT_SUMMARY_EXCLUDED_CONTENT = (
    "已确认并执行 ",
    "请核对这条草稿的保存回执，继续完成原始请求",
)


def _normalize_time(value: dt.datetime | None) -> dt.datetime | None:
    """Compare UTC instants."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _summary_sort_time(row: Mapping[str, Any]) -> dt.datetime:
    value = as_datetime(row.get("updated_at"))
    value = _normalize_time(value)
    return value if value is not None else dt.datetime.min


def _same_instant(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    """Compare timestamps, handling zero times and naive/aware pairs."""
    if is_zero_time(left) and is_zero_time(right):
        return True
    if is_zero_time(left) or is_zero_time(right):
        return False
    return _normalize_time(left) == _normalize_time(right)


class _AssistantSessionProjectCredentialUnavailableError(
    AssistantProjectCredentialUnavailableError,
    ProjectCredentialUnavailableError,
):
    """Both spellings of the project credential unavailable error."""


def _now_ms() -> dt.datetime:
    """Current UTC timestamp truncated to milliseconds."""
    now = utc_now()
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def _parse_payload_dict(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _participant_summary_messages(
    messages: list[models.AssistantMessage],
) -> list[dict[str, Any]]:
    """Project only the author metadata of user turns."""
    excluded_prefix, excluded_substring = ASSISTANT_PARTICIPANT_SUMMARY_EXCLUDED_CONTENT
    out: list[dict[str, Any]] = []
    for message in messages:
        if message.role != "user" or (message.trigger or "") != "":
            continue
        content = message.content or ""
        if content.startswith(excluded_prefix) and excluded_substring in content:
            continue
        out.append(
            {
                "role": "user",
                "authorId": message.author_id,
                "authorName": message.author_name,
            }
        )
    return out


class AssistantMetaMixin:
    """Assistant repository methods for metadata queries."""

    engine: Any
    users: Any
    notifications: Any

    def _is_mysql(self) -> bool:  # pragma: no cover - overridden by AssistantRepo
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:  # pragma: no cover - overridden by AssistantRepo
        return " FOR UPDATE" if self._is_mysql() else ""

    # --- Context ---

    async def set_assistant_session_issue(
        self,
        user_id: int,
        id: str,
        issue_id: str,
        expected: dt.datetime | None,
    ) -> models.AssistantSession:
        clean = assistant_record_id(id)
        saved = models.AssistantSession()
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": clean, "uid": user_id},
                )
            ).first()
            if row is None:
                raise ValueError("会话不存在")
            session = self._decode_session_row(row)
            if session.shared:
                raise ValueError("共享运行会话的需求由运行决定")
            if not _same_instant(session.updated_at, expected):
                raise ValueError("会话已更新，请重新打开后关联需求")
            active = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM assistant_generations "
                        "WHERE session_id = :sid AND status = 'running'"
                    ),
                    {"sid": id},
                )
            ).scalar()
            if int(active or 0) > 0:
                raise ValueError("请等待回复结束或停止生成，再关联需求")
            session.issue_id = (issue_id or "").strip()
            session.history_revision += 1
            next_updated = _now_ms()
            row_updated = _normalize_time(row_time(row._mapping, "updated_at"))
            if row_updated is not None and not next_updated > row_updated:
                next_updated = row_updated + dt.timedelta(milliseconds=1)
            session.updated_at = next_updated
            derive_assistant_participants(session, session.messages)
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload, "
                    "updated_at = :updated WHERE id = :id AND user_id = :user"
                ),
                {
                    "payload": encode_assistant_session(session),
                    "updated": time_ptr(session.updated_at),
                    "id": session.id,
                    "user": user_id,
                },
            )
            saved = session
        return saved

    async def link_assistant_session_issue(
        self, user_id: int, id: str, issue_id: str
    ) -> bool:
        clean = assistant_record_id(id)
        linked = False
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": clean, "uid": user_id},
                )
            ).first()
            if row is None:
                raise ValueError("会话不存在")
            session = self._decode_session_row(row)
            if session.shared or session.run_id != "" or session.issue_id != "":
                return False
            session.issue_id = (issue_id or "").strip()
            linked = True
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :user"
                ),
                {
                    "payload": encode_assistant_session(session),
                    "id": row_str(row._mapping, "id"),
                    "user": user_id,
                },
            )
        return linked

    async def _find_assistant_session_summaries(
        self, where: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Return metadata rows whose payload omits message bodies.

        The participant summary and execution count are stripped from the
        decoded transcript in Python rather than projected in SQL. This keeps
        the same returned row shape (``payload`` carrying
        ``participantSummaryMessages`` and ``executionMessageCount``) across
        sqlite and MySQL. The participant backfill write is not persisted here
        either.
        """
        rows: list[dict[str, Any]] = []
        async with self.engine.connect() as conn:
            result = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, project_id, title, model, source, "
                        "task_id, payload, created_at, updated_at "
                        f"FROM assistant_sessions WHERE {where}"
                    ),
                    dict(params or {}),
                )
            ).fetchall()
        for row in result:
            mapping = row._mapping
            data = _parse_payload_dict(row_get(mapping, "payload"))
            raw_messages = data.pop("messages", None)
            messages_raw = raw_messages if isinstance(raw_messages, list) else []
            data["executionMessageCount"] = len(messages_raw)
            if data.get("participantsVersion") == 1:
                data["participantSummaryMessages"] = []
            else:
                messages: list[models.AssistantMessage] = []
                for raw_message in messages_raw:
                    try:
                        messages.append(models.AssistantMessage.from_wire(raw_message))
                    except (TypeError, ValueError, KeyError, AttributeError):
                        continue
                data["participantSummaryMessages"] = _participant_summary_messages(
                    messages
                )
            rows.append(
                {
                    "id": row_str(mapping, "id"),
                    "user_id": row_int(mapping, "user_id"),
                    "project_id": row_str(mapping, "project_id"),
                    "title": row_str(mapping, "title"),
                    "model": row_str(mapping, "model"),
                    "source": row_str(mapping, "source"),
                    "task_id": row_str(mapping, "task_id"),
                    "payload": json.dumps(
                        data, ensure_ascii=False, separators=(",", ":")
                    ),
                    "created_at": row_get(mapping, "created_at"),
                    "updated_at": row_get(mapping, "updated_at"),
                }
            )
        rows.sort(key=_summary_sort_time, reverse=True)
        await self._backfill_assistant_titles(rows)
        return rows

    async def _backfill_assistant_titles(self, rows: list[dict[str, Any]]) -> None:
        index: dict[str, int] = {}
        ids: list[str] = []
        for position, row in enumerate(rows):
            if (row.get("title") or "").strip() == "" and not str(
                row.get("id") or ""
            ).startswith("sop-"):
                index[str(row.get("id") or "")] = position
                ids.append(str(row.get("id") or ""))
        for start in range(0, len(ids), ASSISTANT_TITLE_BACKFILL_CHUNK):
            chunk = ids[start : start + ASSISTANT_TITLE_BACKFILL_CHUNK]
            try:
                async with self.engine.connect() as conn:
                    full_rows = (
                        await conn.execute(
                            text(
                                f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                                "WHERE id IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"ids": chunk},
                        )
                    ).fetchall()
            except Exception as err:
                logger.warning("assistant title backfill read failed: %s", err)
                return
            for full in full_rows:
                item = self._decode_session_row(full)
                title = (item.title or "").strip()
                if title == "":
                    title = assistant_title_from_messages(item.messages)
                if title == "":
                    title = ASSISTANT_DEFAULT_TITLE
                try:
                    async with self._write_tx() as conn:
                        await conn.execute(
                            text(
                                "UPDATE assistant_sessions SET title = :title "
                                "WHERE id = :id AND (title = '' OR title IS NULL)"
                            ),
                            {"title": title, "id": row_str(full._mapping, "id")},
                        )
                except Exception as err:
                    logger.warning(
                        "assistant title backfill write failed id=%s: %s",
                        row_str(full._mapping, "id"),
                        err,
                    )
                    continue
                position = index.get(row_str(full._mapping, "id"))
                if position is not None:
                    rows[position]["title"] = title

    # --- Sandbox and workspace settings ---

    async def set_assistant_session_sandbox(
        self, user_id: int, id: str, sandbox_id: str
    ) -> None:
        def update(session: models.AssistantSession) -> None:
            session.sandbox_profile_id = (sandbox_id or "").strip()

        await self._update_assistant_workspace_settings(user_id, id, update)

    async def set_assistant_session_project_credentials(
        self, user_id: int, id: str, project_id: str, ids: Sequence[str]
    ) -> None:
        def update(session: models.AssistantSession) -> None:
            if session.project_id != project_id:
                raise _AssistantSessionProjectCredentialUnavailableError()
            session.project_credential_ids = list(ids)
            for credential_id in list(session.project_credential_observations):
                if credential_id not in ids:
                    session.project_credential_observations.pop(credential_id, None)

        await self._update_assistant_workspace_settings(user_id, id, update)

    async def _update_assistant_workspace_settings(
        self,
        user_id: int,
        id: str,
        update: Callable[[models.AssistantSession], None],
    ) -> None:
        clean = assistant_record_id(id)
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": clean, "uid": user_id},
                )
            ).first()
            if row is None:
                raise ValueError("会话不存在")
            session = self._decode_session_row(row)
            if session.shared or session.run_id != "":
                raise ValueError("任务会话使用任务的运行环境，不能切换")
            generation = (
                await conn.execute(
                    text(
                        "SELECT session_id, status FROM assistant_generations "
                        "WHERE session_id = :sid" + self._lock_clause()
                    ),
                    {"sid": row_str(row._mapping, "id")},
                )
            ).first()
            if generation is not None and row_str(generation._mapping, "status") == "running":
                raise ValueError("生成期间不能切换运行环境")
            update(session)
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :uid"
                ),
                {
                    "payload": encode_assistant_session(session),
                    "id": row_str(row._mapping, "id"),
                    "uid": user_id,
                },
            )

    # --- Transcript search ---

    async def match_assistant_messages(
        self, sessions: list[models.AssistantSession], query: str
    ) -> dict[str, bool]:
        needle = (query or "").strip().lower()
        matches: dict[str, bool] = {}
        if needle == "":
            return matches
        for start in range(0, len(sessions), ASSISTANT_SEARCH_CHUNK):
            chunk = sessions[start : start + ASSISTANT_SEARCH_CHUNK]
            owners = {session.id: session for session in chunk}
            ids = [session.id for session in chunk]
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, user_id, project_id, "
                            "JSON_EXTRACT(payload, '$.messages') AS messages "
                            "FROM assistant_sessions WHERE id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": ids},
                    )
                ).fetchall()
            for row in rows:
                mapping = row._mapping
                session = owners.get(row_str(mapping, "id"))
                if session is None:
                    continue
                if (
                    session.user_id == row_int(mapping, "user_id")
                    and session.project_id == row_str(mapping, "project_id")
                    and assistant_messages_contain(row_get(mapping, "messages"), needle)
                ):
                    matches[session.id] = True
        return matches

    # --- Cleanup and source listing ---

    async def list_assistant_sessions_by_source(
        self, source: str
    ) -> list[models.AssistantSession]:
        source = (source or "").strip()
        if source == "":
            return []
        return await self._assistant_sessions_by(
            "source = :source", {"source": source}
        )

    async def list_assistant_sessions_by_task(
        self, source: str, task_id: str
    ) -> list[models.AssistantSession]:
        source = (source or "").strip()
        task_id = (task_id or "").strip()
        if source == "" or task_id == "":
            return []
        return await self._assistant_sessions_by(
            "source = :source AND task_id = :task",
            {"source": source, "task": task_id},
        )

    async def _assistant_sessions_by(
        self, where: str, params: Mapping[str, Any]
    ) -> list[models.AssistantSession]:
        try:
            rows = await self._find_assistant_session_summaries(where, params)
        except Exception as err:
            logger.warning("assistant session query failed (%s): %s", where, err)
            return []
        out: list[models.AssistantSession] = []
        for row in rows:
            item = self._decode_session_row(row)
            item.messages = []
            out.append(item)
        return out

    async def assistant_session_ids(self) -> list[str]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(text("SELECT id FROM assistant_sessions"))
            ).scalars().all()
        return [str(value) for value in rows]

    # --- CLI failure notices ---

    async def replace_installed_cli_failure(
        self, engine: str, missing: str, generic: str, next: str
    ) -> None:
        engine = (engine or "").strip()
        missing = (missing or "").strip()
        next = (next or "").strip()
        if engine == "" or missing == "" or next == "":
            return
        await self._replace_generation_cli_failure(engine, missing, generic, next)
        await self._replace_session_cli_failure(engine, missing, generic, next)

    def _payload_has_clause(
        self, missing: str, generic: str
    ) -> tuple[str, dict[str, Any]]:
        if self._is_mysql():
            expr = "INSTR(CAST(payload AS CHAR), :{name}) > 0"
        else:
            expr = "instr(CAST(payload AS TEXT), :{name}) > 0"
        if (generic or "").strip() == "":
            return expr.format(name="missing"), {"missing": missing}
        return (
            expr.format(name="missing") + " OR " + expr.format(name="generic"),
            {"missing": missing, "generic": generic},
        )

    async def _replace_generation_cli_failure(
        self, engine: str, missing: str, generic: str, next: str
    ) -> None:
        clause, params = self._payload_has_clause(missing, generic)
        async with self.engine.connect() as conn:
            candidates = (
                await conn.execute(
                    text(
                        "SELECT session_id, generation_id FROM assistant_generations "
                        f"WHERE status <> 'running' AND ({clause})"
                    ),
                    params,
                )
            ).fetchall()
        for candidate in candidates:
            session_id = row_str(candidate._mapping, "session_id")
            generation_id = row_str(candidate._mapping, "generation_id")
            same_engine = await self._session_uses_engine(session_id, engine)
            async with self._write_tx() as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT session_id, user_id, generation_id, status, "
                            "cancel_requested, payload, updated_at, finished_at, "
                            "workspace_run_id, workspace_lease "
                            "FROM assistant_generations "
                            "WHERE session_id = :sid AND generation_id = :gid "
                            "AND status <> 'running'" + self._lock_clause()
                        ),
                        {"sid": session_id, "gid": generation_id},
                    )
                ).first()
                if row is None:
                    continue
                generation = _decode_generation_row(row)
                message = generation.error
                if message == "" and generation.failure is not None:
                    message = generation.failure.message
                if not cli_failure_matches(
                    message, missing, generic, same_engine
                ) and not (
                    same_engine
                    and generation.failure is not None
                    and generation.failure.code == "GENERATION_FAILED"
                ):
                    continue
                generation.error = next
                generation.failure = None
                await conn.execute(
                    text(
                        "UPDATE assistant_generations SET payload = :payload "
                        "WHERE session_id = :sid AND generation_id = :gid"
                    ),
                    {
                        "payload": json_text(generation),
                        "sid": row_str(row._mapping, "session_id"),
                        "gid": row_str(row._mapping, "generation_id"),
                    },
                )

    async def _session_uses_engine(self, session_id: str, engine: str) -> bool:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": session_id},
                )
            ).first()
        if row is None:
            return False
        return session_uses_engine(self._decode_session_row(row), engine)

    async def _replace_session_cli_failure(
        self, engine: str, missing: str, generic: str, next: str
    ) -> None:
        clause, params = self._payload_has_clause(missing, generic)
        async with self.engine.connect() as conn:
            candidates = (
                await conn.execute(
                    text(f"SELECT id FROM assistant_sessions WHERE ({clause})"),
                    params,
                )
            ).fetchall()
        for candidate in candidates:
            session_id = row_str(candidate._mapping, "id")
            async with self._write_tx() as conn:
                row = (
                    await conn.execute(
                        text(
                            f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                            "WHERE id = :id" + self._lock_clause()
                        ),
                        {"id": session_id},
                    )
                ).first()
                if row is None:
                    continue
                item = self._decode_session_row(row)
                if not rewrite_cli_failure_messages(
                    item, missing, generic, next, session_uses_engine(item, engine)
                ):
                    continue
                await conn.execute(
                    text(
                        "UPDATE assistant_sessions SET payload = :payload "
                        "WHERE id = :id AND user_id = :uid"
                    ),
                    {
                        "payload": encode_assistant_session(item),
                        "id": row_str(row._mapping, "id"),
                        "uid": row_int(row._mapping, "user_id"),
                    },
                )

    # --- Attachment references ---

    async def assistant_attachments_in_use(self, ids: Sequence[str]) -> dict[str, bool]:
        values = list(ids)
        if not values:
            return {}
        is_mysql = self._is_mysql()
        async with self.engine.connect() as conn:
            in_use = await payload_mentions(
                conn, "assistant_sessions", values, is_mysql=is_mysql
            )
            pending = await payload_mentions(
                conn, "assistant_generations", values, is_mysql=is_mysql
            )
        for key in pending:
            in_use[key] = True
        return in_use

    async def existing_assistant_session_ids(
        self, ids: Sequence[str]
    ) -> dict[str, bool]:
        out: dict[str, bool] = {}
        clean: list[str] = []
        for raw in ids:
            value = (raw or "").strip()
            if value != "" and value not in out:
                out[value] = False
                clean.append(value)
        for start in range(0, len(clean), ASSISTANT_SESSION_ID_CHUNK):
            chunk = clean[start : start + ASSISTANT_SESSION_ID_CHUNK]
            try:
                async with self.engine.connect() as conn:
                    found = (
                        await conn.execute(
                            text(
                                "SELECT id FROM assistant_sessions WHERE id IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"ids": chunk},
                        )
                    ).scalars().all()
            except Exception:
                # Unknown is not gone: keep offering the link.
                for value in chunk:
                    out[value] = True
                continue
            for value in found:
                out[str(value)] = True
        return out

    # --- Sidebar and run metadata ---

    async def assistant_session_message_counts(
        self, ids: Sequence[str]
    ) -> dict[str, int]:
        values = list(ids)
        out: dict[str, int] = {}
        if not values:
            return out
        if self._is_mysql():
            expr = "COALESCE(JSON_LENGTH(JSON_EXTRACT(payload, '$.messages')), 0)"
        else:
            expr = "COALESCE(json_array_length(payload, '$.messages'), 0)"
        for start in range(0, len(values), ASSISTANT_MESSAGE_COUNT_CHUNK):
            chunk = values[start : start + ASSISTANT_MESSAGE_COUNT_CHUNK]
            try:
                async with self.engine.connect() as conn:
                    rows = (
                        await conn.execute(
                            text(
                                f"SELECT id, {expr} AS total FROM assistant_sessions "
                                "WHERE id IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"ids": chunk},
                        )
                    ).fetchall()
            except Exception as err:
                logger.warning("assistant message count read failed: %s", err)
                return out
            for row in rows:
                out[row_str(row._mapping, "id")] = row_int(row._mapping, "total")
        return out

    # --- Task results ---

    async def save_assistant_task_result(
        self, user_id: int, result: models.AssistantTask
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_TASK_COLUMNS} FROM assistant_tasks "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": result.id, "uid": user_id},
                )
            ).first()
            if row is None:
                return
            current = self._decode_task_row(row)
            if unix_milli(current.last_run_at) != unix_milli(result.last_run_at):
                return
            prior_status = current.last_status
            current.last_status = result.last_status
            current.last_error = result.last_error
            current.last_message = result.last_message
            current.notification_result = result.notification_result
            current.session_id = result.session_id
            current.updated_at = utc_now()
            await conn.execute(
                text(
                    "UPDATE assistant_tasks SET payload = :payload, "
                    "updated_at = :updated WHERE id = :id"
                ),
                {
                    "payload": json_text(current),
                    "updated": time_ptr(current.updated_at),
                    "id": row_str(row._mapping, "id"),
                },
            )
            trigger = {"ok": "succeeded", "error": "failed"}.get(
                result.last_status, ""
            )
            if (
                prior_status == "running"
                and trigger != ""
                and self.notifications is not None
            ):
                content = current.notification_result or current.last_message
                await self.notifications.enqueue_task_notifications(
                    conn,
                    "assistant_task",
                    current.id,
                    current.project_id,
                    current.name,
                    trigger,
                    current.last_run_at,
                    current.notification_snapshot,
                    content,
                    current.last_error,
                    current.language,
                )


# ---------------------------------------------------------------------------
# module helpers


def _decode_generation_row(row) -> models.AssistantGeneration:
    """Decode a generation payload plus runtime row columns."""
    mapping = row._mapping if hasattr(row, "_mapping") else row
    raw = row_get(mapping, "payload")
    try:
        if raw is None:
            generation = models.AssistantGeneration()
        elif isinstance(raw, dict):
            generation = models.AssistantGeneration.from_wire(raw)
        else:
            if isinstance(raw, bytes | bytearray):
                raw = bytes(raw).decode("utf-8", "replace")
            generation = models.AssistantGeneration.from_wire(json.loads(raw))
    except (TypeError, ValueError):
        generation = models.AssistantGeneration()
    generation.user_id = row_int(mapping, "user_id")
    generation.status = row_str(mapping, "status")
    generation.cancel_requested = bool(row_get(mapping, "cancel_requested"))
    updated = row_time(mapping, "updated_at")
    if updated is not None:
        generation.updated_at = updated
    return generation


def session_uses_engine(item: models.AssistantSession, engine: str) -> bool:
    """Check whether a session uses an engine by explicit executor or model prefix."""
    if (item.executor or "").strip() == engine:
        return True
    model = (item.model or "").strip()
    return model == engine or model.startswith(engine + ":")


def cli_failure_matches(
    text: str, missing: str, generic: str, same_engine: bool
) -> bool:
    """Match a CLI failure notice."""
    clean = (text or "").strip()
    if clean == "":
        return False
    if clean == missing:
        return True
    return same_engine and generic != "" and clean == generic


def rewrite_cli_failure_messages(
    item: models.AssistantSession,
    missing: str,
    generic: str,
    next: str,
    same_engine: bool,
) -> bool:
    """Rewrite stored CLI failure sentences."""
    changed = False
    for message in item.messages:
        matched = cli_failure_matches(
            message.unfinished, missing, generic, same_engine
        ) or (
            message.failure is not None
            and (
                cli_failure_matches(
                    message.failure.message, missing, generic, same_engine
                )
                or (same_engine and message.failure.code == "GENERATION_FAILED")
            )
        )
        if not matched:
            continue
        message.unfinished = next
        message.failure = None
        changed = True
    return changed


def _decode_search_messages(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    try:
        data = payload_value(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def assistant_messages_contain(raw: Any, needle: str) -> bool:
    """Search user text and assistant replies.

    ``needle`` is expected to be lower-cased by the caller.
    """
    for message in _decode_search_messages(raw):
        role = message.get("role")
        content = message.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        if role == "assistant":
            try:
                reply = json.loads(content)
            except (TypeError, ValueError):
                reply = None
            if isinstance(reply, dict):
                inner = reply.get("Message") if "Message" in reply else reply.get("message")
                if inner is not None and isinstance(inner, str):
                    content = inner
        elif role == "user":
            pass
        else:
            continue
        if needle in content.lower():
            return True
    return False


__all__ = [
    "ASSISTANT_DEFAULT_TITLE",
    "ASSISTANT_MESSAGE_COUNT_CHUNK",
    "ASSISTANT_PARTICIPANT_SUMMARY_EXCLUDED_CONTENT",
    "ASSISTANT_SEARCH_CHUNK",
    "ASSISTANT_SESSION_ID_CHUNK",
    "ASSISTANT_TITLE_BACKFILL_CHUNK",
    "SIDEBAR_BATCH_SIZE",
    "AssistantMetaMixin",
    "IssueSidebarMixin",
    "SidebarIssue",
    "assistant_messages_contain",
    "cli_failure_matches",
    "issue_sidebar_identities",
    "rewrite_cli_failure_messages",
    "session_uses_engine",
]