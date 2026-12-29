"""Shared assistant sessions, run origins and forks."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import logging
from typing import Any

from sqlalchemy import bindparam, text

from hhcortex.domain import assistant as assistant_rules
from hhcortex.domain import models
from hhcortex.domain.constants import (
    AssistantSourceSOP,
    AssistantSourceSOPDesigner,
)

from ._db import (
    insert_ignore,
    payload_json_text,
    payload_value,
    time_ptr,
    utc_now,
)
from ._rows import row_get, row_str
from .assistant import (
    ASSISTANT_SESSION_COLUMNS,
    assistant_message_wire_for_compare,
    assistant_record_id,
    derive_assistant_participants,
    encode_assistant_session,
    is_zero_time,
)

logger = logging.getLogger(__name__)

ASSISTANT_SHARED_PREFIX = "sop-"
ASSISTANT_SHARED_ID_LIKE = ASSISTANT_SHARED_PREFIX + "%"
ASSISTANT_SHARED_BRANCH_PREFIX = "sop-branch-"


class AssistantSharedSessionNotFoundError(LookupError, ValueError):
    """Return the raw record-not-found error from the shared-session compare-and-swap."""


def run_assistant_session_id(run_id: str) -> str:
    """Build a run assistant session id from ``sop-`` plus the first 20 hash bytes."""
    digest = hashlib.sha256((run_id or "").encode("utf-8")).hexdigest()
    return "sop-" + digest[:40]


def valid_shared_assistant_session(session: models.AssistantSession) -> bool:
    """Check that a session is a run root or one of its branches."""
    root = run_assistant_session_id(session.run_id)
    return (
        session.shared
        and session.run_id != ""
        and (
            session.id == root
            or (
                session.parent_session_id != ""
                and session.root_session_id == root
                and session.id.startswith(ASSISTANT_SHARED_BRANCH_PREFIX)
            )
        )
    )


def project_shared_assistant_session(session: models.AssistantSession) -> bool:
    """Project a shared assistant session for an ordinary project chat."""
    return (
        not session.shared
        and session.run_id == ""
        and (session.project_id or "").strip() != ""
        and not session.id.startswith(ASSISTANT_SHARED_PREFIX)
        and session.source != AssistantSourceSOPDesigner
    )


def _same_instant(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    """Compare zero and naive/aware UTC timestamps."""
    if is_zero_time(left) and is_zero_time(right):
        return True
    if is_zero_time(left) or is_zero_time(right):
        return False
    left_n = left.astimezone(dt.UTC).replace(tzinfo=None) if left.tzinfo else left
    right_n = (
        right.astimezone(dt.UTC).replace(tzinfo=None) if right.tzinfo else right
    )
    return left_n == right_n


def _strip_messages_payload(row_row: Any) -> Any:
    """Rebuild a row mapping with its payload transcript removed."""
    mapping = row_row._mapping
    data = payload_value(row_get(mapping, "payload"))
    if isinstance(data, dict):
        data.pop("messages", None)
    out = dict(mapping)
    out["payload"] = data if isinstance(data, dict) else {}
    return out


class AssistantSharedMixin:
    """Shared sessions, cross-user listings and transcript forks on ``AssistantRepo``."""

    engine: Any
    users: Any

    def _is_mysql(self) -> bool:  # pragma: no cover - overridden by AssistantRepo
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:  # pragma: no cover - overridden by AssistantRepo
        return " FOR UPDATE" if self._is_mysql() else ""

    async def shared_assistant_session(
        self, id: str
    ) -> tuple[models.AssistantSession | None, bool]:
        """Shared assistant session view including the valid flag."""
        if not (id or "").startswith(ASSISTANT_SHARED_PREFIX):
            return None, False
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": id},
                )
            ).first()
        if row is None:
            return None, False
        item = self._decode_session_row(row)
        return item, valid_shared_assistant_session(item)

    async def ensure_run_assistant_session(
        self,
        run_id: str,
        project_id: str,
        title: str,
        user_id: int,
        execution: models.AssistantExecutionTarget | None = None,
    ) -> models.AssistantSession:
        """Create or reuse a LOOP run conversation."""
        id = run_assistant_session_id(run_id)
        existing, ok = await self.shared_assistant_session(id)
        if ok and existing is not None:
            return existing
        now = utc_now()
        item = models.AssistantSession(
            id=id,
            run_id=run_id,
            project_id=project_id,
            title=title,
            user_id=user_id,
            shared=True,
            source=AssistantSourceSOP,
            created_at=now,
            updated_at=now,
        )
        # Existing task discussions become the initial shared transcript,
        # preserving their authors.
        run_expr = payload_json_text("runId", is_mysql=self._is_mysql())
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        f"WHERE project_id = :pid AND {run_expr} = :run "
                        "ORDER BY created_at ASC"
                    ),
                    {"pid": project_id, "run": run_id},
                )
            ).fetchall()
        for row in rows:
            old = self._decode_session_row(row)
            if old.run_id != run_id or old.shared:
                continue
            for message in old.messages:
                if message.role == "user" and message.author_id == 0:
                    message.author_id = old.user_id
                    message.author_name = f"用户 {old.user_id}"
                    if self.users is not None:
                        user = await self.users.user(old.user_id)
                        if user is not None:
                            message.author_name = user.login_name
                item.messages.append(message)
        # Legacy transcripts keep the cloud binding. Only a newly opened run
        # conversation inherits the already frozen execution target of its run.
        if not rows and execution is not None:
            item.execution_target = copy.deepcopy(execution)
        derive_assistant_participants(item, item.messages)
        async with self._write_tx() as conn:
            await insert_ignore(
                conn,
                "assistant_sessions",
                {
                    "id": id,
                    "user_id": user_id,
                    "project_id": project_id,
                    "title": title,
                    "source": item.source,
                    "task_id": item.task_id,
                    "payload": encode_assistant_session(item),
                    "created_at": time_ptr(now),
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )
        saved, ok = await self.shared_assistant_session(id)
        if not ok or saved is None:
            raise ValueError("shared session unavailable")
        return saved

    async def list_shared_assistant_sessions(self) -> list[models.AssistantSession]:
        """List metadata for valid ``sop-`` sessions."""
        try:
            rows = await self._find_assistant_session_summaries(
                "id LIKE :pattern", {"pattern": ASSISTANT_SHARED_ID_LIKE}
            )
        except Exception as err:
            logger.warning("shared assistant session list failed: %s", err)
            return []
        out: list[models.AssistantSession] = []
        for row in rows:
            item = self._decode_session_row(row)
            if valid_shared_assistant_session(item):
                item.messages = []
                out.append(item)
        return out

    async def list_cross_user_assistant_sessions(
        self, exclude_user_id: int
    ) -> tuple[list[models.AssistantSession], list[models.AssistantSession]]:
        """List shared LOOP and project assistant sessions."""
        try:
            rows = await self._find_assistant_session_summaries(
                "id LIKE :pattern OR (user_id <> :uid AND project_id <> :empty)",
                {
                    "pattern": ASSISTANT_SHARED_ID_LIKE,
                    "uid": exclude_user_id,
                    "empty": "",
                },
            )
        except Exception as err:
            logger.warning("cross-user assistant session list failed: %s", err)
            return [], []
        shared: list[models.AssistantSession] = []
        project: list[models.AssistantSession] = []
        for row in rows:
            item = self._decode_session_row(row)
            item.messages = []
            if item.id.startswith(ASSISTANT_SHARED_PREFIX):
                if valid_shared_assistant_session(item):
                    shared.append(item)
            elif item.user_id != exclude_user_id and project_shared_assistant_session(
                item
            ):
                project.append(item)
        return shared, project

    async def put_shared_assistant_receipt(
        self,
        user_id: int,
        next: models.AssistantSession,
        expected: models.AssistantSession,
    ) -> None:
        """Compare-and-swap a shared assistant transcript."""
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": next.id, "uid": user_id},
                )
            ).first()
            if row is None:
                raise AssistantSharedSessionNotFoundError("assistant session not found")
            old = self._decode_session_row(row)
            messages_match = assistant_message_wire_for_compare(
                old.messages
            ) == assistant_message_wire_for_compare(expected.messages)
            if (
                not (
                    old.shared
                    or project_shared_assistant_session(old)
                )
                or not _same_instant(old.updated_at, expected.updated_at)
                or not messages_match
            ):
                raise ValueError("共享会话已更新，请重新打开")
            active = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM assistant_generations "
                        "WHERE session_id = :sid AND status = 'running'"
                    ),
                    {"sid": next.id},
                )
            ).scalar()
            if int(active or 0) > 0:
                raise ValueError("生成期间不能改写会话")
            next = copy.deepcopy(next)
            next.updated_at = None
            await self._put_assistant_session_in_tx(conn, user_id, next)

    async def assistant_session_metadata(
        self, id: str
    ) -> models.AssistantSession | None:
        """Conversation lookup without transcript.

        Returns ``None`` when the conversation does not exist. Callers authorize
        access using the returned owner and project.
        """
        clean = assistant_record_id(id)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": clean},
                )
            ).first()
        if row is None:
            return None
        return self._decode_session_row(_strip_messages_payload(row))

    async def project_assistant_session(
        self, id: str
    ) -> models.AssistantSession | None:
        """Project project-shared chat metadata regardless of author."""
        clean = assistant_record_id(id)
        if clean == "" or clean.startswith(ASSISTANT_SHARED_PREFIX):
            return None
        item = await self.assistant_session_metadata(clean)
        if item is not None and project_shared_assistant_session(item):
            return item
        return None

    async def create_assistant_session_branch(
        self,
        source: models.AssistantSession,
        branch: models.AssistantSession,
    ) -> None:
        """Freeze the source branch under its generation lock."""
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": source.id, "uid": source.user_id},
                )
            ).first()
            if row is None:
                raise AssistantSharedSessionNotFoundError("assistant session not found")
            old = self._decode_session_row(row)
            if not _same_instant(old.updated_at, source.updated_at):
                raise ValueError("原会话已更新，请重新打开后编辑")
            active = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM assistant_generations "
                        "WHERE session_id = :sid AND status = 'running'"
                    ),
                    {"sid": source.id},
                )
            ).scalar()
            if int(active or 0) > 0:
                raise ValueError("请先停止原会话的生成，再创建分支")
            target = assistant_rules.assistant_session_execution(old)
            branch.execution_target = copy.deepcopy(target)
            await self._copy_assistant_activity_for_branch(
                conn, source.id, branch.id, branch.messages
            )
            await self._put_assistant_session_in_tx(conn, branch.user_id, branch)

    async def _copy_assistant_activity_for_branch(
        self,
        conn,
        source_id: str,
        target_id: str,
        target_messages: list[models.AssistantMessage],
    ) -> None:
        """Copy referenced activity pages for a fork prefix."""
        copier = getattr(self, "_copy_assistant_activity_in_tx", None)
        if copier is not None:
            await copier(conn, source_id, target_id, target_messages)
            return
        refs = {
            message.activity_ref
            for message in target_messages
            if message.activity_ref != ""
        }
        if source_id == target_id or not refs:
            return
        existing = (
            await conn.execute(
                text(
                    "SELECT DISTINCT trace_ref FROM assistant_activity_chunks "
                    "WHERE session_id = :sid AND trace_ref IN :refs"
                ).bindparams(bindparam("refs", expanding=True)),
                {"sid": target_id, "refs": sorted(refs)},
            )
        ).fetchall()
        for row in existing:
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

    async def replace_assistant_turn(
        self,
        source: models.AssistantSession,
        index: int,
        edited: models.AssistantMessage,
        target: models.AssistantSession | None = None,
    ) -> None:
        """Edit a user turn under the generation lock."""
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                        "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                    ),
                    {"id": source.id, "uid": source.user_id},
                )
            ).first()
            if row is None:
                raise AssistantSharedSessionNotFoundError("assistant session not found")
            old = self._decode_session_row(row)
            if not _same_instant(old.updated_at, source.updated_at):
                raise ValueError("会话已更新，请重新打开后编辑")
            if index < 0 or index >= len(old.messages) or old.messages[index].role != "user":
                raise ValueError("请选择用户消息")
            active = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM assistant_generations "
                        "WHERE session_id = :sid AND status = 'running'"
                    ),
                    {"sid": source.id},
                )
            ).scalar()
            if int(active or 0) > 0:
                raise ValueError("请先停止生成再编辑消息")
            if old.parent_session_id != "" and old.executor == "":
                old.executor = source.executor
            prefix = list(old.messages[:index])
            if target is not None:
                if (
                    not source.shared
                    or source.run_id != target.run_id
                    or source.root_session_id != target.id
                ):
                    raise ValueError("无权覆盖主会话")
                main = (
                    await conn.execute(
                        text(
                            f"SELECT {ASSISTANT_SESSION_COLUMNS} FROM assistant_sessions "
                            "WHERE id = :id AND user_id = :uid" + self._lock_clause()
                        ),
                        {"id": target.id, "uid": target.user_id},
                    )
                ).first()
                if main is None:
                    raise AssistantSharedSessionNotFoundError("assistant session not found")
                old = self._decode_session_row(main)
                if not _same_instant(old.updated_at, target.updated_at):
                    raise ValueError("主会话已更新，请重新打开")
                active = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM assistant_generations "
                            "WHERE session_id = :sid AND status = 'running'"
                        ),
                        {"sid": old.id},
                    )
                ).scalar()
                if int(active or 0) > 0:
                    raise ValueError("请先停止主会话生成")
            old.messages = prefix + [copy.deepcopy(edited)]
            old.updated_at = None
            await self._copy_assistant_activity_for_branch(
                conn, source.id, old.id, old.messages
            )
            await self._put_assistant_session_in_tx(conn, old.user_id, old)
            saved = await self._assistant_session_in_conn(conn, old.user_id, old.id)
            if saved is None:
                raise ValueError("无法读取更新后的会话")
            saved.history_revision += 1
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :uid"
                ),
                {
                    "payload": encode_assistant_session(saved),
                    "id": saved.id,
                    "uid": saved.user_id,
                },
            )


__all__ = [
    "ASSISTANT_SHARED_BRANCH_PREFIX",
    "ASSISTANT_SHARED_ID_LIKE",
    "ASSISTANT_SHARED_PREFIX",
    "AssistantSharedMixin",
    "AssistantSharedSessionNotFoundError",
    "project_shared_assistant_session",
    "run_assistant_session_id",
    "valid_shared_assistant_session",
]