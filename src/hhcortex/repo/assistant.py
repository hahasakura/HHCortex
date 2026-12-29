"""AssistantRepo: assistant conversations, tasks, generations and shared runs.

The remaining behaviours live in sibling mixins (``assistant_activity``, ``assistant_runtime``, ``assistant_meta`` and ``assistant_shared``) which are all mixed into :class:`AssistantRepo` so every method is reachable from one object.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import posixpath
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import assistant as assistant_rules
from hhcortex.domain import models
from hhcortex.domain.constants import (
    AssistantModePlatform,
    AssistantSourceChat,
    AssistantSourceSOP,
    ExecutionModeCloud,
)
from hhcortex.domain.notification_template import clone_notification_bindings

from ._db import json_text, time_ptr, upsert, utc_now
from ._rows import row_get, row_int, row_str, row_time
from .errors import _mysql_error_number

logger = logging.getLogger(__name__)

ASSISTANT_SESSION_COLUMNS = (
    "id, user_id, project_id, title, model, source, task_id, payload, "
    "created_at, updated_at"
)
ASSISTANT_TASK_COLUMNS = (
    "id, user_id, project_id, name, enabled, interval_sec, last_run_at, payload, "
    "created_at, updated_at"
)
ASSISTANT_ACTIVITY_CHUNK_BYTES = 128 << 10
ASSISTANT_MAX_RECEIPTS = 32
ASSISTANT_DEADLOCK_ATTEMPTS = 6

_SCHEDULED_TITLE_PREFIX = "定时 · "


class AssistantPersonalWorkspaceProjectError(Exception):
    def __init__(self) -> None:
        super().__init__("此会话已有个人工作区，请在项目中新建对话")


class AssistantSessionNotFoundError(Exception):
    def __init__(self) -> None:
        super().__init__("会话不存在")


class AssistantSessionTitleLockedError(Exception):
    def __init__(self) -> None:
        super().__init__("共享流程运行会话不能重命名")


class AssistantSessionProjectChangedError(Exception):
    def __init__(self) -> None:
        super().__init__("会话项目已变更，请重新打开会话")


class AssistantExecutionLockedError(Exception):
    def __init__(self) -> None:
        super().__init__("会话执行机器已固定，不能更换；请新建对话")


class AssistantProjectCredentialUnavailableError(Exception):
    def __init__(
        self, message: str = "项目凭据不存在、已停用或不属于当前项目"
    ) -> None:
        super().__init__(message)


def assistant_record_id(value: str) -> str:
    """Resolve an assistant record id as the trimmed basename."""
    clean = (value or "").strip()
    if clean == "":
        return ""
    # filepath.Base collapses trailing separators and resolves "."/".."
    joined = posixpath.basename(clean.replace("\\", "/"))
    if joined in ("", ".", ".."):
        return ""
    return joined


def assistant_json_argument(dialector: str, arg: str) -> str:
    if dialector == "sqlite":
        return "json(" + arg + ")"
    return "JSON_EXTRACT(" + arg + ", '$')"


def is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def unix_milli(value: dt.datetime | None) -> int:
    if is_zero_time(value):
        return -62135596800000
    moment = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
    return int(moment.timestamp() * 1000)


def assistant_title_from_messages(messages: list[models.AssistantMessage]) -> str:
    """Name a conversation after its first user message, truncating by rune count."""
    for message in messages:
        if message.role != "user":
            continue
        title = (message.content or "").strip()
        if title:
            if len(title) > 36:
                return title[:36] + "…"
            return title
    return ""


def assistant_message_wire_for_compare(messages: list[models.AssistantMessage]) -> str:
    """JSON used to compare stored and expected transcripts."""
    return json.dumps(
        [message.to_wire() for message in messages],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def tail_json_array(raw: Any, limit: int) -> tuple[list[Any], int]:
    """Decode the last *limit* items of a JSON array."""
    if raw is None:
        return [], 0
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    if isinstance(raw, str):
        if raw.strip() in ("", "null"):
            return [], 0
        data = json.loads(raw)
    else:
        data = raw
    if not isinstance(data, list):
        raise TypeError("messages are not an array")
    total = len(data)
    if limit <= 0:
        return [], total
    return list(data[-limit:]), total


def inferred_assistant_session_source(item: models.AssistantSession) -> str:
    source = (item.source or "").strip()
    if source:
        return source
    if item.shared and (item.run_id or "").strip():
        return AssistantSourceSOP
    if not item.title_edited and (item.title or "").strip().startswith(
        _SCHEDULED_TITLE_PREFIX
    ):
        return "scheduled"
    return AssistantSourceChat


def derive_assistant_participants(
    session: models.AssistantSession, messages: list[models.AssistantMessage]
) -> None:
    session.participants = []
    session.participants_version = 1
    session.unknown_participants = False
    seen: set[int] = set()
    for message in messages:
        if message.role != "user" or (message.trigger or "") != "":
            continue
        content = message.content or ""
        if content.startswith("已确认并执行 ") and (
            "请核对这条草稿的保存回执，继续完成原始请求" in content
        ):
            continue
        author = int(message.author_id or 0)
        if author == 0 and not session.shared:
            author = int(session.user_id or 0)
        if author <= 0:
            session.unknown_participants = True
            continue
        if author not in seen:
            session.participants.append(
                models.AssistantParticipant(id=author, name=message.author_name)
            )
            seen.add(author)


def merge_assistant_credential_observations(
    stored: models.AssistantSession, incoming: models.AssistantSession
) -> dict[str, models.AssistantProjectCredentialObservation]:
    observations = stored.project_credential_observations
    if observations is None:
        observations = {}
    if stored.project_id != incoming.project_id or list(
        stored.project_credential_ids
    ) != list(incoming.project_credential_ids):
        return observations
    for cred_id in stored.project_credential_ids:
        state = incoming.project_credential_observations.get(cred_id)
        if state is None:
            continue
        observed = state.observed_at or dt.datetime.min
        previous = observations.get(cred_id)
        earlier = (
            previous.observed_at
            if previous is not None and previous.observed_at is not None
            else dt.datetime.min
        )
        if not observed > earlier:
            continue
        observations[cred_id] = state
    return observations


def encode_assistant_session(item: models.AssistantSession) -> str:
    """Custom payload: inline session fields plus top-level credential observations."""
    payload = item.to_wire()
    payload.pop("projectCredentialObservations", None)
    observations = item.project_credential_observations
    if observations:
        payload["projectCredentialObservations"] = {
            key: value.to_wire() for key, value in observations.items()
        }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def decode_assistant_session_payload(raw: Any) -> tuple[models.AssistantSession, int]:
    """Decode a stored payload into the session plus its cached message count."""
    if raw is None:
        data: dict[str, Any] = {}
    elif isinstance(raw, dict):
        data = raw
    else:
        if isinstance(raw, bytes | bytearray):
            raw = bytes(raw).decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
    item = models.AssistantSession.from_wire(data)
    raw_obs = data.get("projectCredentialObservations")
    if isinstance(raw_obs, dict):
        item.project_credential_observations = {}
        for key, value in raw_obs.items():
            try:
                item.project_credential_observations[str(key)] = (
                    models.AssistantProjectCredentialObservation.from_wire(value)
                )
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
    else:
        item.project_credential_observations = {}
    summary = data.get("executionMessageCount")
    count = int(summary) if isinstance(summary, int | float) else 0
    return item, count


class AssistantCoreMixin:
    """Assistant repository methods for assistant sessions."""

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

    def _decode_session_row(self, row) -> models.AssistantSession:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        item, count = decode_assistant_session_payload(row_get(mapping, "payload"))
        return self._apply_session_row(item, mapping, count, True)

    def _apply_session_row(
        self,
        item: models.AssistantSession,
        row,
        execution_count: int,
        derive_participants: bool,
    ) -> models.AssistantSession:
        item.execution_target_locked = (
            assistant_rules.assistant_session_execution_locked(item)
            or execution_count > 0
        )
        item.id = row_str(row, "id")
        item.user_id = row_int(row, "user_id")
        if item.execution_target is None:
            item.execution_target = models.AssistantExecutionTarget(
                pool=ExecutionModeCloud
            )
        if item.runtime_mode == "":
            item.runtime_mode = AssistantModePlatform
        if item.project_id == "":
            item.project_id = row_str(row, "project_id")
        if item.title == "":
            item.title = row_str(row, "title")
        if item.model == "":
            item.model = row_str(row, "model")
        if item.source == "":
            item.source = row_str(row, "source")
        if item.task_id == "":
            item.task_id = row_str(row, "task_id")
        created = row_time(row, "created_at")
        if is_zero_time(item.created_at) and created is not None:
            item.created_at = created
        updated = row_time(row, "updated_at")
        if updated is not None:
            item.updated_at = updated
        if derive_participants and item.messages:
            derive_assistant_participants(item, item.messages)
        elif derive_participants and item.participants_version != 1:
            raw = row_get(row, "payload")
            data: Any = None
            if raw is not None:
                if isinstance(raw, dict):
                    data = raw
                else:
                    if isinstance(raw, bytes | bytearray):
                        raw = bytes(raw).decode("utf-8", "replace")
                    try:
                        data = json.loads(raw)
                    except (TypeError, ValueError):
                        data = None
            summary = data.get("participantSummaryMessages") if isinstance(data, dict) else None
            messages: list[models.AssistantMessage] = []
            if isinstance(summary, list):
                for raw_message in summary:
                    try:
                        messages.append(models.AssistantMessage.from_wire(raw_message))
                    except (TypeError, ValueError, KeyError, AttributeError):
                        continue
            derive_assistant_participants(item, messages)
        return item

    def _decode_task_row(self, row) -> models.AssistantTask:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        raw = row_get(mapping, "payload")
        try:
            if raw is None:
                item = models.AssistantTask()
            elif isinstance(raw, dict):
                item = models.AssistantTask.from_wire(raw)
            else:
                if isinstance(raw, bytes | bytearray):
                    raw = bytes(raw).decode("utf-8", "replace")
                item = models.AssistantTask.from_wire(json.loads(raw))
        except (TypeError, ValueError):
            item = models.AssistantTask()
        item.id = row_str(mapping, "id")
        item.user_id = row_int(mapping, "user_id")
        if item.project_id == "":
            item.project_id = row_str(mapping, "project_id")
        if item.name == "":
            item.name = row_str(mapping, "name")
        if item.interval_sec == 0:
            item.interval_sec = row_int(mapping, "interval_sec")
        item.enabled = row_int(mapping, "enabled") == 1
        last_run = row_time(mapping, "last_run_at")
        if is_zero_time(item.last_run_at) and last_run is not None:
            item.last_run_at = last_run
        created = row_time(mapping, "created_at")
        if is_zero_time(item.created_at) and created is not None:
            item.created_at = created
        updated = row_time(mapping, "updated_at")
        if updated is not None:
            item.updated_at = updated
        return item

    # --- reads ----------------------------------------------------------

    async def assistant_session(
        self, user_id: int, session_id: str
    ) -> models.AssistantSession | None:
        clean = assistant_record_id(session_id)
        if user_id <= 0 or clean == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid LIMIT 1"
                    ),
                    {"id": clean, "uid": user_id},
                )
            ).first()
        if row is None:
            return None
        return self._decode_session_row(row)

    async def list_assistant_sessions(self, user_id: int) -> list[models.AssistantSession]:
        if user_id <= 0:
            return []
        rows = await self._find_assistant_session_summaries("user_id = :uid", {"uid": user_id})
        out = []
        for row in rows:
            item = self._decode_session_row(row)
            item.messages = []
            out.append(item)
        return out

    async def set_assistant_session_media(
        self,
        user_id: int,
        session_id: str,
        expected: dt.datetime | None,
        messages: list[models.AssistantMessage],
    ) -> bool:
        now = utc_now()
        updated = now.replace(microsecond=(now.microsecond // 1000) * 1000)
        expected_at = expected or dt.datetime.min
        if not updated > expected_at:
            updated = expected_at + dt.timedelta(milliseconds=1)
        arg = assistant_json_argument(self.engine.dialect.name, ":messages")
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = JSON_SET(payload, "
                    f"'$.messages', {arg}), updated_at = :updated "
                    "WHERE id = :id AND user_id = :uid AND updated_at = :expected "
                    "AND NOT EXISTS (SELECT 1 FROM assistant_generations "
                    "WHERE session_id = :id AND status = 'running')"
                ),
                {
                    "id": session_id,
                    "uid": user_id,
                    "expected": time_ptr(expected),
                    "updated": time_ptr(updated),
                    "messages": json_text(
                        [message.to_wire() for message in messages]
                    ),
                },
            )
            return (result.rowcount or 0) == 1

    async def _session_by_id(self, session_id: str) -> models.AssistantSession | None:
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
            return None
        return self._decode_session_row(row)

    async def _task_by_id(self, task_id: str) -> models.AssistantTask | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_TASK_COLUMNS} FROM assistant_tasks "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": task_id},
                )
            ).first()
        if row is None:
            return None
        return self._decode_task_row(row)

    # --- session writes -------------------------------------------------

    async def put_assistant_session(
        self,
        user_id: int,
        value: models.AssistantSession,
        accepted_request: str = "",
    ) -> None:
        async def attempt() -> None:
            async with self._write_tx() as conn:
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": assistant_record_id(value.id)},
                )
                await self._put_assistant_session_in_tx(
                    conn, user_id, value, accepted_request
                )

        await self._retry_assistant_deadlock(attempt)

    async def _retry_assistant_deadlock(self, transaction) -> None:
        for attempt in range(ASSISTANT_DEADLOCK_ATTEMPTS):
            try:
                return await transaction()
            except Exception as err:
                if _mysql_error_number(err) != 1213 or attempt == ASSISTANT_DEADLOCK_ATTEMPTS - 1:
                    raise
                await asyncio.sleep((1 << attempt) * 0.005)
        raise AssertionError("unreachable")

    async def _put_assistant_session_in_tx(
        self,
        conn,
        user_id: int,
        value: models.AssistantSession,
        accepted_request: str = "",
    ) -> None:
        """Merge a session update against the stored session, then upsert."""
        value = copy.deepcopy(value)
        if user_id <= 0:
            raise ValueError("assistant session user is required")
        value.id = assistant_record_id(value.id)
        if value.id == "":
            raise ValueError("assistant session id is required")
        existing = await self._session_by_id(value.id)
        if existing is not None and existing.user_id != user_id:
            raise ValueError("assistant session belongs to another user")
        old = await self._assistant_session_in_conn(conn, user_id, value.id)
        exists = old is not None
        if exists and old is not None:
            if (
                old.project_id == ""
                and (value.project_id or "").strip() != ""
                and (old.workspace_run_id != "" or len(old.own_workspace_run_ids) != 0)
            ):
                raise AssistantPersonalWorkspaceProjectError()
            target = assistant_rules.assistant_session_execution(old)
            locked = assistant_rules.assistant_session_execution_locked(old)
            if locked and value.execution_target is not None and value.execution_target != target:
                raise AssistantExecutionLockedError()
            if locked or value.execution_target is None:
                value.execution_target = copy.deepcopy(target)
            value.execution_target_locked = locked or value.execution_target_locked
            value.runtime_mode = assistant_rules.assistant_session_mode(old)
        else:
            if value.execution_target is None:
                value.execution_target = models.AssistantExecutionTarget(
                    pool=ExecutionModeCloud
                )
            value.runtime_mode = AssistantModePlatform

        now_raw = utc_now()
        now = now_raw.replace(microsecond=(now_raw.microsecond // 1000) * 1000)
        old = await self._assistant_session_in_conn(conn, user_id, value.id)
        if old is not None and not is_zero_time(old.created_at):
            value.created_at = old.created_at
            old_updated = old.updated_at or dt.datetime.min
            if not now > old_updated:
                now = old_updated + dt.timedelta(milliseconds=1)
            if (old.title_edited and not value.title_edited) or (
                value.title or ""
            ).strip() == "":
                value.title = old.title
            if old.title_generated and not value.title_generated and not value.title_edited:
                value.title = old.title
            value.title_edited = old.title_edited or value.title_edited
            if value.title_edited:
                value.title_generated = False
            else:
                value.title_generated = old.title_generated or value.title_generated
            value.history_revision = old.history_revision
            value.parent_session_id = old.parent_session_id
            value.root_session_id = old.root_session_id
            value.fork_message_index = old.fork_message_index
            if old.parent_session_id != "" and not value.title_edited:
                value.title = old.title
            value.issue_id = old.issue_id
            value.archived = old.archived
            value.shared = old.shared
            value.knowledge_restricted = old.knowledge_restricted or len(
                old.knowledge_refs
            ) > 0
            value.knowledge_refs = copy.deepcopy(old.knowledge_refs)
            value.sandbox_profile_id = old.sandbox_profile_id
            value.project_credential_observations = merge_assistant_credential_observations(
                old, value
            )
            value.project_credential_ids = list(old.project_credential_ids)
            if value.workspace_run_id == "":
                value.workspace_run_id = old.workspace_run_id
            value.own_workspace_run_ids = list(old.own_workspace_run_ids)
            if value.source == "":
                value.source = old.source
                if value.source == "":
                    value.source = inferred_assistant_session_source(old)
            if value.task_id == "":
                value.task_id = old.task_id
            if value.workflow_id == "":
                value.workflow_id = old.workflow_id
            if old.shared:
                value.run_id = old.run_id
                value.project_id = old.project_id
                if not (
                    value.title_generated
                    and not old.title_generated
                    and not old.title_edited
                ):
                    value.title = old.title
        else:
            value.own_workspace_run_ids = []
            if is_zero_time(value.created_at):
                value.created_at = now
        if is_zero_time(value.updated_at):
            value.updated_at = now
        if value.source == "":
            if value.shared and value.run_id != "":
                value.source = AssistantSourceSOP
            else:
                value.source = AssistantSourceChat
        value.recent_client_request_ids = list(old.recent_client_request_ids) if old is not None else []
        if accepted_request:
            receipts = list(value.recent_client_request_ids)
            if len(receipts) >= ASSISTANT_MAX_RECEIPTS:
                receipts = receipts[len(receipts) - ASSISTANT_MAX_RECEIPTS + 1 :]
            receipts.append(accepted_request)
            value.recent_client_request_ids = receipts
        value.user_id = user_id
        value.generation_id = ""
        value.unread = False
        value.execution_target_locked = assistant_rules.assistant_session_execution_locked(
            value
        )
        derive_assistant_participants(value, value.messages)
        await self._save_assistant_activity_in_tx(
            conn, value, old.messages if old is not None else []
        )
        await upsert(
            conn,
            "assistant_sessions",
            {
                "id": value.id,
                "user_id": user_id,
                "project_id": (value.project_id or "").strip(),
                "title": (value.title or "").strip(),
                "model": (value.model or "").strip(),
                "source": (value.source or "").strip(),
                "task_id": (value.task_id or "").strip(),
                "payload": encode_assistant_session(value),
                "created_at": time_ptr(value.created_at),
                "updated_at": time_ptr(value.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def _assistant_session_in_conn(
        self, conn, user_id: int, session_id: str
    ) -> models.AssistantSession | None:
        if user_id <= 0 or session_id == "":
            return None
        row = (
            await conn.execute(
                text(
                    f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                    "WHERE id = :id AND user_id = :uid LIMIT 1"
                ),
                {"id": session_id, "uid": user_id},
            )
        ).first()
        if row is None:
            return None
        return self._decode_session_row(row)

    async def _assistant_session_from_conn(
        self, conn, user_id: int, session_id: str
    ) -> models.AssistantSession | None:
        """Exact ``AssistantSession`` semantics: one snapshot read on *conn*."""
        return await self._assistant_session_in_conn(conn, user_id, session_id)

    async def set_assistant_session_generated_title(
        self, user_id: int, session_id: str, title: str
    ) -> None:
        title = (title or "").strip()
        clean = assistant_record_id(session_id)
        if user_id <= 0 or clean == "":
            raise ValueError("assistant session id is required")
        if len(title) == 0 or len(title) > 36:
            raise ValueError("assistant title is invalid")
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": clean},
                )
            ).first()
            if row is None:
                raise LookupError("assistant session not found")
            if row_int(row._mapping, "user_id") != user_id:
                raise ValueError("assistant session belongs to another user")
            item = self._decode_session_row(row)
            if item.title_edited or item.title_generated or item.parent_session_id != "":
                return
            item.title = title
            item.title_generated = True
            item.updated_at = None
            await self._put_assistant_session_in_tx(conn, user_id, item)

    async def set_assistant_session_title(
        self, user_id: int, session_id: str, project_id: str, title: str
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, project_id, title, model, source, task_id, "
                        "payload, created_at, updated_at FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": assistant_record_id(session_id), "uid": user_id},
                )
            ).first()
            if row is None:
                raise AssistantSessionNotFoundError()
            session = self._decode_session_row(row)
            if session.shared:
                raise AssistantSessionTitleLockedError()
            if session.project_id != project_id:
                raise AssistantSessionProjectChangedError()
            edited = assistant_json_argument(conn.dialect.name, "'true'")
            payload = (
                "JSON_SET(JSON_REMOVE(payload, '$.titleGenerated'), '$.title', :title, "
                "'$.titleEdited', " + edited + ")"
            )
            params: dict[str, Any] = {
                "title": title,
                "id": session.id,
                "uid": user_id,
            }
            if session.source == "":
                # Legacy scheduled conversations identify their source by the old title.
                source = inferred_assistant_session_source(session)
                payload = "JSON_SET(" + payload + ", '$.source', :source)"
                params["source"] = source
                sql = (
                    f"UPDATE assistant_sessions SET title = :title, payload = {payload}, "
                    "source = :source WHERE id = :id AND user_id = :uid"
                )
            else:
                sql = (
                    f"UPDATE assistant_sessions SET title = :title, payload = {payload} "
                    "WHERE id = :id AND user_id = :uid"
                )
            await conn.execute(text(sql), params)

    async def set_assistant_session_archived(
        self, user_id: int, session_id: str, archived: bool
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": assistant_record_id(session_id), "uid": user_id},
                )
            ).first()
            if row is None:
                raise ValueError("会话不存在")
            item = self._decode_session_row(row)
            item.archived = archived
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :uid"
                ),
                {
                    "payload": encode_assistant_session(item),
                    "id": item.id,
                    "uid": user_id,
                },
            )

    async def set_assistant_session_workspace_run(
        self, user_id: int, session_id: str, project_id: str, run_id: str, own: bool
    ) -> None:
        def update(item: models.AssistantSession) -> None:
            item.workspace_run_id = (run_id or "").strip()
            if (
                own
                and item.workspace_run_id != ""
                and item.workspace_run_id not in item.own_workspace_run_ids
            ):
                item.own_workspace_run_ids.append(item.workspace_run_id)

        await self._update_assistant_session_workspace(
            user_id, session_id, project_id, update
        )

    async def rollback_assistant_session_workspace_run(
        self,
        user_id: int,
        session_id: str,
        project_id: str,
        failed_run_id: str,
        previous_run_id: str,
        discard_failed_run: bool,
    ) -> str:
        active_run_id = ""

        def update(item: models.AssistantSession) -> None:
            nonlocal active_run_id
            if item.workspace_run_id == failed_run_id:
                item.workspace_run_id = previous_run_id
            if discard_failed_run:
                item.own_workspace_run_ids = [
                    rid for rid in item.own_workspace_run_ids if rid != failed_run_id
                ]
            active_run_id = item.workspace_run_id

        await self._update_assistant_session_workspace(
            user_id, session_id, project_id, update
        )
        return active_run_id

    async def _update_assistant_session_workspace(
        self, user_id: int, session_id: str, project_id: str, update
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": assistant_record_id(session_id), "uid": user_id},
                )
            ).first()
            if row is None:
                raise ValueError("会话不存在")
            item = self._decode_session_row(row)
            if item.project_id != project_id:
                raise AssistantSessionProjectChangedError()
            if item.run_id != "":
                raise ValueError("任务会话直接使用任务工作区")
            update(item)
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :uid"
                ),
                {
                    "payload": encode_assistant_session(item),
                    "id": item.id,
                    "uid": user_id,
                },
            )

    async def delete_assistant_session(self, user_id: int, session_id: str) -> None:
        clean = assistant_record_id(session_id)
        if user_id <= 0 or clean == "":
            raise ValueError("assistant session not found")
        async with self._write_tx() as conn:
            job = (
                await conn.execute(
                    text(
                        "SELECT session_id, user_id, generation_id, status, "
                        "cancel_requested, updated_at, finished_at, workspace_run_id, "
                        "workspace_lease, payload FROM assistant_generations "
                        "WHERE session_id = :sid AND user_id = :uid"
                        + self._lock_clause()
                    ),
                    {"sid": clean, "uid": user_id},
                )
            ).first()
            if job is not None and row_str(job._mapping, "status") == "running":
                raise ValueError("请先停止生成再删除会话")
            result = await conn.execute(
                text(
                    "DELETE FROM assistant_sessions WHERE id = :id AND user_id = :uid"
                ),
                {"id": clean, "uid": user_id},
            )
            if (result.rowcount or 0) == 0:
                raise ValueError("assistant session not found")
            await conn.execute(
                text("DELETE FROM assistant_session_reads WHERE session_id = :sid"),
                {"sid": clean},
            )
            await conn.execute(
                text("DELETE FROM assistant_activity_chunks WHERE session_id = :sid"),
                {"sid": clean},
            )
            await conn.execute(
                text(
                    "DELETE FROM assistant_diagnostics WHERE session_id = :sid "
                    "AND user_id = :uid"
                ),
                {"sid": clean, "uid": user_id},
            )
            await conn.execute(
                text(
                    "DELETE FROM assistant_generations WHERE session_id = :sid "
                    "AND user_id = :uid"
                ),
                {"sid": clean, "uid": user_id},
            )

    # --- recent transcript ----------------------------------------------

    async def assistant_session_recent(
        self, user_id: int, session_id: str, limit: int
    ) -> tuple[models.AssistantSession | None, int]:
        clean = assistant_record_id(session_id)
        if user_id <= 0 or clean == "":
            return None, 0
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid LIMIT 1"
                    ),
                    {"id": clean, "uid": user_id},
                )
            ).first()
        if row is None:
            return None, 0
        limit = max(limit, 0)
        try:
            item, total = self._decode_session_tail(row, limit)
            return item, total
        except (TypeError, ValueError, KeyError, AttributeError):
            full = self._decode_session_row(row)
            return full, len(full.messages)

    def _decode_session_tail(self, row, limit: int) -> tuple[models.AssistantSession, int]:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        raw = row_get(mapping, "payload")
        if raw is None:
            data: dict[str, Any] = {}
        elif isinstance(raw, dict):
            data = dict(raw)
        else:
            if isinstance(raw, bytes | bytearray):
                raw = bytes(raw).decode("utf-8", "replace")
            parsed_payload = json.loads(raw)
            if parsed_payload is None:
                data = {}
            elif isinstance(parsed_payload, dict):
                data = dict(parsed_payload)
            else:
                raise ValueError("payload is not an object")
        messages_raw = data.pop("messages", None)
        messages, total = tail_json_array(messages_raw, limit)
        parsed = [models.AssistantMessage.from_wire(message) for message in messages]
        item = models.AssistantSession.from_wire(data)
        raw_obs = data.get("projectCredentialObservations")
        if isinstance(raw_obs, dict):
            item.project_credential_observations = {
                str(key): models.AssistantProjectCredentialObservation.from_wire(value)
                for key, value in raw_obs.items()
            }
        else:
            item.project_credential_observations = {}
        item.messages = parsed
        # A cached participant list already covers turns outside this tail.
        return (
            self._apply_session_row(
                item, mapping, total, item.participants_version != 1
            ),
            total,
        )

    # --- tasks ----------------------------------------------------------

    async def assistant_task(
        self, user_id: int, task_id: str
    ) -> models.AssistantTask | None:
        clean = assistant_record_id(task_id)
        if user_id <= 0 or clean == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_TASK_COLUMNS} FROM assistant_tasks "
                        "WHERE id = :id AND user_id = :uid LIMIT 1"
                    ),
                    {"id": clean, "uid": user_id},
                )
            ).first()
        if row is None:
            return None
        return self._decode_task_row(row)

    async def list_assistant_tasks(self, user_id: int) -> list[models.AssistantTask]:
        if user_id <= 0:
            return []
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_TASK_COLUMNS} FROM assistant_tasks "
                        "WHERE user_id = :uid"
                    ),
                    {"uid": user_id},
                )
            ).fetchall()
        out = [self._decode_task_row(row) for row in rows]
        out.sort(key=lambda task: task.updated_at or dt.datetime.min, reverse=True)
        return out

    async def enabled_assistant_tasks(self) -> list[models.AssistantTask]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_TASK_COLUMNS} FROM assistant_tasks "
                        "WHERE enabled = 1"
                    )
                )
            ).fetchall()
        return [self._decode_task_row(row) for row in rows]

    async def put_assistant_task(
        self, user_id: int, value: models.AssistantTask
    ) -> None:
        value = copy.deepcopy(value)
        if user_id <= 0:
            raise ValueError("assistant task user is required")
        value.id = assistant_record_id(value.id)
        if value.id == "":
            raise ValueError("assistant task id is required")
        existing = await self._task_by_id(value.id)
        if existing is not None and existing.user_id != user_id:
            raise ValueError("assistant task belongs to another user")
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_TASK_COLUMNS} FROM assistant_tasks "
                        "WHERE id = :id" + self._lock_clause()
                    ),
                    {"id": value.id},
                )
            ).first()
            prior = models.AssistantTask()
            if row is not None:
                prior = self._decode_task_row(row)
                if prior.user_id != user_id:
                    raise ValueError("assistant task belongs to another user")
            if (
                not (prior.last_status == "running" and value.last_status != "running")
                and self.notifications is not None
            ):
                await self.notifications.validate_notification_bindings_in_tx(
                    conn, value.project_id, value.notifications, True
                )
            stamped = stamp_assistant_task(value, prior, user_id, utc_now())
            enabled = 1 if stamped.enabled else 0
            await upsert(
                conn,
                "assistant_tasks",
                {
                    "id": stamped.id,
                    "user_id": user_id,
                    "project_id": (stamped.project_id or "").strip(),
                    "name": (stamped.name or "").strip(),
                    "enabled": enabled,
                    "interval_sec": stamped.interval_sec,
                    "last_run_at": time_ptr(stamped.last_run_at),
                    "payload": json_text(stamped),
                    "created_at": time_ptr(stamped.created_at),
                    "updated_at": time_ptr(stamped.updated_at),
                },
                is_mysql=self._is_mysql(),
            )
            completion = assistant_task_completion(prior, stamped)
            if completion is not None and self.notifications is not None:
                trigger, result = completion
                await self.notifications.enqueue_task_notifications(
                    conn,
                    "assistant_task",
                    stamped.id,
                    stamped.project_id,
                    stamped.name,
                    trigger,
                    stamped.last_run_at,
                    prior.notification_snapshot,
                    result,
                    stamped.last_error,
                    stamped.language,
                )

    async def delete_assistant_task(self, user_id: int, task_id: str) -> None:
        clean = assistant_record_id(task_id)
        if user_id <= 0 or clean == "":
            raise ValueError("assistant task not found")
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text("DELETE FROM assistant_tasks WHERE id = :id AND user_id = :uid"),
                {"id": clean, "uid": user_id},
            )
            if (result.rowcount or 0) == 0:
                raise ValueError("assistant task not found")

    async def assistant_task_exists(self, project_id: str, task_id: str) -> bool:
        async with self.engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM assistant_tasks "
                        "WHERE id = :id AND project_id = :pid"
                    ),
                    {"id": task_id, "pid": project_id},
                )
            ).scalar()
        return int(count or 0) > 0

    # --- knowledge ------------------------------------------------------

    async def set_assistant_session_knowledge(
        self, user_id: int, session_id: str, refs: list[models.KnowledgeRef]
    ) -> None:
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": assistant_record_id(session_id), "uid": user_id},
                )
            ).first()
            if row is None:
                raise ValueError("会话不存在")
            item = self._decode_session_row(row)
            item.knowledge_restricted = (
                item.knowledge_restricted or len(item.knowledge_refs) > 0 or len(refs) > 0
            )
            item.knowledge_refs = copy.deepcopy(refs)
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :uid"
                ),
                {
                    "payload": json_text(item),
                    "id": item.id,
                    "uid": user_id,
                },
            )


def stamp_assistant_task(
    value: models.AssistantTask,
    prior: models.AssistantTask,
    user_id: int,
    now: dt.datetime,
) -> models.AssistantTask:
    """Fill the server-owned fields of a task about to be written."""
    if prior.id != "":
        value.created_at = prior.created_at
    elif is_zero_time(value.created_at):
        value.created_at = now
    value.notification_snapshot = clone_notification_bindings(prior.notification_snapshot)
    if value.last_status == "running" and (
        prior.last_status != "running"
        or unix_milli(prior.last_run_at) != unix_milli(value.last_run_at)
    ):
        value.notification_snapshot = clone_notification_bindings(value.notifications)
    if is_zero_time(value.updated_at):
        value.updated_at = now
    value.user_id = user_id
    return value


def assistant_task_completion(
    prior: models.AssistantTask, value: models.AssistantTask
) -> tuple[str, str] | None:
    trigger = {"ok": "succeeded", "error": "failed"}.get(value.last_status, "")
    if prior.id == "" or prior.last_status != "running" or trigger == "" or is_zero_time(value.last_run_at):
        return None
    result = value.notification_result or value.last_message
    return trigger, result


from .assistant_activity import AssistantActivityMixin
from .assistant_meta import AssistantMetaMixin
from .assistant_runtime import AssistantRuntimeMixin
from .assistant_shared import AssistantSharedMixin
from .bot_chat import BotChatMixin
from .bot_native_sessions import BotNativeSessionsMixin
from .bot_pending_drafts import BotPendingDraftsMixin
from .bot_retention import BotRetentionMixin


class AssistantRepo(
    AssistantCoreMixin,
    AssistantActivityMixin,
    AssistantMetaMixin,
    AssistantSharedMixin,
    AssistantRuntimeMixin,
    BotChatMixin,
    BotNativeSessionsMixin,
    BotPendingDraftsMixin,
    BotRetentionMixin,
):
    """Composite repository exposing every assistant helper."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        users: Any | None = None,
        notifications: Any | None = None,
    ) -> None:
        self.engine = engine
        self.users = users
        self.notifications = notifications
        self._write_lock = asyncio.Lock()

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"


__all__ = [
    "ASSISTANT_ACTIVITY_CHUNK_BYTES",
    "ASSISTANT_DEADLOCK_ATTEMPTS",
    "ASSISTANT_MAX_RECEIPTS",
    "ASSISTANT_SESSION_COLUMNS",
    "ASSISTANT_TASK_COLUMNS",
    "AssistantCoreMixin",
    "AssistantExecutionLockedError",
    "AssistantPersonalWorkspaceProjectError",
    "AssistantProjectCredentialUnavailableError",
    "AssistantRepo",
    "AssistantSessionNotFoundError",
    "AssistantSessionProjectChangedError",
    "AssistantSessionTitleLockedError",
    "assistant_json_argument",
    "assistant_message_wire_for_compare",
    "assistant_record_id",
    "assistant_task_completion",
    "assistant_title_from_messages",
    "decode_assistant_session_payload",
    "derive_assistant_participants",
    "encode_assistant_session",
    "inferred_assistant_session_source",
    "is_zero_time",
    "merge_assistant_credential_observations",
    "stamp_assistant_task",
    "unix_milli",
]