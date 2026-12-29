"""Workspace checkpoint rows, leases, archives and idle rules.

The run row lock plus a lease token make "who may use or save this checkout"
one atomic decision across API replicas.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from hhcortex.domain import constants, models
from hhcortex.domain import run as run_rules

from ._db import insert_ignore, time_ptr, utc_now
from ._rows import row_bool, row_get, row_int, row_str, row_time
from .errors import WorkspaceCheckpointBackoffError, WorkspaceInUseError

WORKSPACE_USE_TERM = dt.timedelta(minutes=15)
WORKSPACE_CHECKPOINT_CHUNK_BYTES = 4 << 20
WORKSPACE_CHECKPOINT_ARCHIVE_BYTES = 512 << 20
WORKSPACE_CHECKPOINT_INLINE_BYTES = 12 << 20
ASSISTANT_HEARTBEAT_TIMEOUT = dt.timedelta(seconds=45)
WORKSPACE_BACKGROUND_SAVE_PREFIX = "save:"
WORKSPACE_RESTORE_INTERRUPTED = "工作区恢复已中断，请重新发起重跑"
WORKSPACE_CHECKPOINT_SAVE_BACKOFF_MAX = dt.timedelta(hours=6)
WORKSPACE_CHECKPOINT_SAVE_FAILURES_MAX = 12


def _naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize engine UTC-aware values to the naive DATETIME form rows use."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value

_CHECKPOINT_COLUMNS = (
    "run_id, archive_id, archive_bytes, archive_chunks, save_failures, "
    "save_retry_at, sha256, last_used_at, saved_at, follow_up, error, "
    "lease_handoff_id, lease_token, lease_until, lease_renewed_at, "
    "restore_status, restore_started, restore_error, released_at"
)


@dataclass
class WorkspaceCheckpoint:
    run_id: str = ""
    archive_id: str = ""
    archive_bytes: int = 0
    archive_chunks: int = 0
    save_failures: int = 0
    save_retry_at: dt.datetime | None = None
    sha256: str = ""
    last_used_at: dt.datetime | None = None
    saved_at: dt.datetime | None = None
    follow_up: bool = False
    error: str = ""
    lease_handoff_id: str = ""
    lease_token: str = ""
    lease_until: dt.datetime | None = None
    lease_renewed_at: dt.datetime | None = None
    restore_status: str = ""
    restore_started: dt.datetime | None = None
    restore_error: str = ""
    released_at: dt.datetime | None = None

    def released(self) -> bool:
        """Whether the workspace was released after its last use."""
        if self.released_at is None:
            return False
        if self.last_used_at is None:
            return True
        return not self.last_used_at > self.released_at


def checkpoint_from_row(row: Mapping[str, Any]) -> WorkspaceCheckpoint:
    return WorkspaceCheckpoint(
        run_id=row_str(row, "run_id"),
        archive_id=row_str(row, "archive_id"),
        archive_bytes=int(row_get(row, "archive_bytes") or 0),
        archive_chunks=int(row_get(row, "archive_chunks") or 0),
        save_failures=int(row_get(row, "save_failures") or 0),
        save_retry_at=row_time(row, "save_retry_at"),
        sha256=row_str(row, "sha256"),
        last_used_at=row_time(row, "last_used_at"),
        saved_at=row_time(row, "saved_at"),
        follow_up=row_bool(row, "follow_up"),
        error=row_str(row, "error"),
        lease_handoff_id=row_str(row, "lease_handoff_id"),
        lease_token=row_str(row, "lease_token"),
        lease_until=row_time(row, "lease_until"),
        lease_renewed_at=row_time(row, "lease_renewed_at"),
        restore_status=row_str(row, "restore_status"),
        restore_started=row_time(row, "restore_started"),
        restore_error=row_str(row, "restore_error"),
        released_at=row_time(row, "released_at"),
    )


async def read_workspace_checkpoint(
    conn: AsyncConnection, run_id: str
) -> WorkspaceCheckpoint | None:
    row = (
        await conn.execute(
            text(
                f"SELECT {_CHECKPOINT_COLUMNS} FROM run_workspace_checkpoints "
                "WHERE run_id = :id"
            ),
            {"id": run_id},
        )
    ).mappings().first()
    return None if row is None else checkpoint_from_row(row)


def sop_workspace_idle_at(
    run: models.Run, checkpoint: WorkspaceCheckpoint, now: dt.datetime
) -> bool:
    """Idle timestamp for an SOP workspace."""
    now = _naive_utc(now)
    idle_since = _naive_utc(run.updated_at)
    last_used_at = _naive_utc(checkpoint.last_used_at)
    if last_used_at is not None and (idle_since is None or last_used_at > idle_since):
        idle_since = last_used_at
    if idle_since is None or idle_since.year <= 1:
        return False
    return now >= idle_since + dt.timedelta(hours=1)


async def has_active_sop_tree(
    conn: AsyncConnection, root: models.Run, *, is_mysql: bool
) -> bool:
    """Recheck the node tree under the top-level row lock."""
    pending: list[models.Run] = [root]
    seen = {root.id: True}
    while pending:
        run = pending.pop()
        rows = (
            await conn.execute(
                text(
                    "SELECT node_id, payload FROM run_nodes WHERE run_id = :id"
                ),
                {"id": run.id},
            )
        ).mappings().all()
        run.nodes = {}
        for row in rows:
            from ._db import payload_value

            try:
                node = models.NodeRun.from_wire(payload_value(row_get(row, "payload")))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            run.nodes[row_str(row, "node_id")] = node
        if (
            run.status in ("running", "queued")
            or run_rules.run_has_active_node(run)
        ):
            return True
        for node in run.nodes.values():
            if node is None or not node.child_run_id or seen.get(node.child_run_id):
                continue
            seen[node.child_run_id] = True
            child = (
                await conn.execute(
                    text("SELECT id, status FROM runs WHERE id = :id"),
                    {"id": node.child_run_id},
                )
            ).mappings().first()
            if child is None:
                continue
            pending.append(
                models.Run(
                    id=row_str(child, "id"), status=row_str(child, "status")
                )
            )
    return False


# ---------------------------------------------------------------------------
# Archive bodies


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return str(value).encode()


def _source(data: Any) -> Any:
    if isinstance(data, memoryview):
        return io.BytesIO(data.tobytes())
    if isinstance(data, (bytes, bytearray)):
        return io.BytesIO(bytes(data))
    return data


def _read_full(source: Any, size: int) -> bytes:
    """Read up to ``size`` bytes, short only at end of stream (io.ReadFull)."""
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        part = source.read(remaining)
        if not part:
            break
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)


async def read_workspace_checkpoint_archive(
    conn: AsyncConnection, run_id: str
) -> bytes:
    """Open a workspace checkpoint archive as a verified blob."""
    row = (
        await conn.execute(
            text(
                "SELECT run_id, archive_id, archive_bytes, archive_chunks, sha256, "
                "archive FROM run_workspace_checkpoints WHERE run_id = :id"
            ),
            {"id": run_id},
        )
    ).mappings().first()
    if row is None:
        raise LookupError("workspace checkpoint not found")
    archive = _as_bytes(row_get(row, "archive"))
    archive_id = row_str(row, "archive_id")
    if archive_id == "":
        if not archive:
            raise ValueError("该任务尚无可恢复的工作区快照；未保存的历史文件无法恢复")
        if hashlib.sha256(archive).hexdigest() != row_str(row, "sha256"):
            raise ValueError("工作区快照校验失败")
        return archive
    total = row_int(row, "archive_bytes")
    chunks = row_int(row, "archive_chunks")
    expected_chunks = (
        total + WORKSPACE_CHECKPOINT_CHUNK_BYTES - 1
    ) // WORKSPACE_CHECKPOINT_CHUNK_BYTES
    if (
        total <= 0
        or total > WORKSPACE_CHECKPOINT_ARCHIVE_BYTES
        or chunks != expected_chunks
        or len(row_str(row, "sha256")) != 64
    ):
        raise ValueError("工作区快照校验失败：invalid manifest")
    rows = (
        await conn.execute(
            text(
                "SELECT sequence, data FROM run_workspace_checkpoint_chunks "
                "WHERE run_id = :id AND archive_id = :archive ORDER BY sequence"
            ),
            {"id": run_id, "archive": archive_id},
        )
    ).mappings().all()
    digest = hashlib.sha256()
    read = 0
    for index, chunk in enumerate(rows):
        data = _as_bytes(row_get(chunk, "data"))
        if row_int(chunk, "sequence") != index:
            raise ValueError("工作区快照校验失败：invalid manifest")
        expected = min(WORKSPACE_CHECKPOINT_CHUNK_BYTES, total - read)
        if len(data) != expected:
            raise ValueError("invalid checkpoint chunk size")
        digest.update(data)
        read += len(data)
    if read != total or digest.hexdigest() != row_str(row, "sha256"):
        raise ValueError("工作区快照校验失败")
    return b"".join(_as_bytes(row_get(chunk, "data")) for chunk in rows)


# ---------------------------------------------------------------------------
# Lease lifecycle


def is_top_level_sop(run: models.Run) -> bool:
    """Check whether a run is a top-level SOP run."""
    return (
        (run.execution_context.parent_run_id or "") == ""
        and not run_rules.run_is_workspace(run)
        and run.workflow_id != constants.FreeCollaborationWorkflowID
    )


def _lease_renewal_clock(now: dt.datetime, *, is_mysql: bool) -> tuple[str, dict[str, Any]]:
    """Stamp ``lease_renewed_at`` on the committing replica's clock."""
    if is_mysql:
        return "UTC_TIMESTAMP(3)", {}
    return ":lease_renewed_at", {"lease_renewed_at": time_ptr(now)}


class WorkspaceCheckpointMixin:
    """Checkpoint leases; mixed into ``RunsRepo`` so ``self`` is the run repo."""

    async def workspace_checkpoint(self, run_id: str) -> WorkspaceCheckpoint | None:
        async with self.engine.connect() as conn:
            return await read_workspace_checkpoint(conn, run_id)

    async def workspace_checkpoint_archive(self, run_id: str) -> bytes:
        async with self.engine.connect() as conn:
            return await read_workspace_checkpoint_archive(conn, run_id)

    async def open_workspace_checkpoint_archive(self, run_id: str) -> bytes:
        """Alternative method name for :meth:`workspace_checkpoint_archive`."""
        return await self.workspace_checkpoint_archive(run_id)

    async def begin_workspace_use(self, run_id: str, now: dt.datetime) -> str:
        token, _ = await self.begin_workspace_use_preempting_save(run_id, now)
        return token

    async def begin_workspace_use_preempting_save(
        self, run_id: str, now: dt.datetime
    ) -> tuple[str, str]:
        """Foreground use may replace a background archive lease."""
        return await self._begin_workspace_lease(
            run_id, now, touch=True, restoring=False, sop_preparation=False
        )

    async def begin_sop_workspace_preparation(
        self, run_id: str, now: dt.datetime
    ) -> tuple[str, str]:
        """Lease a conversation checkout for the LOOP admitted to execute there."""
        return await self._begin_workspace_lease(
            run_id, now, touch=True, restoring=False, sop_preparation=True
        )

    async def handoff_workspace_use_to_save(
        self, run_id: str, token: str, now: dt.datetime
    ) -> str:
        if token == "" or token.startswith(WORKSPACE_BACKGROUND_SAVE_PREFIX):
            raise WorkspaceInUseError()
        save_token = WORKSPACE_BACKGROUND_SAVE_PREFIX + token
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                raise LookupError("run not found")
            result = await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET lease_token = :save, "
                    "lease_handoff_id = '', last_used_at = :now, save_retry_at = :now "
                    "WHERE run_id = :run AND lease_token = :token AND lease_until > :now"
                ),
                {
                    "save": save_token,
                    "run": run_id,
                    "token": token,
                    "now": time_ptr(now),
                },
            )
            if (result.rowcount or 0) != 1:
                raise WorkspaceInUseError()
        return save_token

    async def begin_workspace_checkpoint_save(
        self, run_id: str, now: dt.datetime
    ) -> str:
        token, _ = await self._begin_workspace_lease(
            run_id, now, touch=False, restoring=False, sop_preparation=False
        )
        return token

    async def begin_workspace_restore(self, run_id: str, now: dt.datetime) -> str:
        """Publish a restore and take its lease; "" when none is needed."""
        token, _ = await self._begin_workspace_lease(
            run_id, now, touch=True, restoring=True, sop_preparation=False
        )
        return token

    async def finish_workspace_restore(
        self, run_id: str, token: str, now: dt.datetime, restore_error: str
    ) -> None:
        """Release only this restoration's lease; the snapshot is immutable."""
        async with self.engine.begin() as conn:
            run_row = await self._take_run_for_update(conn, run_id)
            if run_row is None:
                raise LookupError("run not found")
            if restore_error == "" and row_time(
                run_row, "workspace_cleaned_at"
            ) is not None:
                restore_error = "工作区恢复尚未完成，请重试"
            status = "failed" if restore_error else "ready"
            result = await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET restore_status = :status, "
                    "restore_error = :error, lease_token = '', lease_until = NULL, "
                    "lease_handoff_id = '', last_used_at = :now "
                    "WHERE run_id = :run AND lease_token = :token "
                    "AND restore_status = 'restoring'"
                ),
                {
                    "status": status,
                    "error": restore_error,
                    "now": time_ptr(now),
                    "run": run_id,
                    "token": token,
                },
            )
            if (result.rowcount or 0) != 1:
                raise WorkspaceInUseError()

    async def _begin_workspace_lease(
        self,
        run_id: str,
        now: dt.datetime,
        *,
        touch: bool,
        restoring: bool,
        sop_preparation: bool,
    ) -> tuple[str, str]:
        """Take the lease; returns ``(token, preempted_background_token)``."""
        now = _naive_utc(now)
        is_mysql = self._is_mysql()
        token = secrets.token_hex(24)
        preempted = ""
        clock_sql, clock_params = _lease_renewal_clock(now, is_mysql=is_mysql)
        async with self.engine.begin() as conn:
            run_row = await self._take_run_for_update(conn, run_id)
            if run_row is None:
                raise LookupError("run not found")
            if (
                row_str(run_row, "kind") == constants.RunKindWorkspace
                and not sop_preparation
                and await self._workspace_sop_run_exists(conn, run_id, ["running"])
            ):
                raise WorkspaceInUseError()
            checkpoint = await read_workspace_checkpoint(conn, run_id)
            # An unfinished outcome on a bound workspace is retried, never assumed.
            unfinished = checkpoint is not None and checkpoint.restore_status in (
                "failed",
                "restoring",
            )
            if (
                restoring
                and row_time(run_row, "workspace_cleaned_at") is None
                and not unfinished
            ):
                return "", preempted
            if (
                not touch
                and checkpoint is not None
                and checkpoint.save_retry_at is not None
                and now < checkpoint.save_retry_at
            ):
                raise WorkspaceCheckpointBackoffError()
            last_used = now
            if not touch:
                updated = row_time(run_row, "updated_at")
                if updated is not None:
                    last_used = updated
            await insert_ignore(
                conn,
                "run_workspace_checkpoints",
                {"run_id": run_id, "last_used_at": time_ptr(last_used)},
                is_mysql=is_mysql,
            )
            params: dict[str, Any] = {
                "token": token,
                "until": time_ptr(now + WORKSPACE_USE_TERM),
                "run": run_id,
                "now": time_ptr(now),
            }
            params.update(clock_params)
            assignments = [
                "lease_token = :token",
                "lease_until = :until",
                f"lease_renewed_at = {clock_sql}",
                "lease_handoff_id = ''",
            ]
            if touch:
                assignments.append("last_used_at = :now")
            if restoring:
                assignments.append("restore_status = 'restoring'")
                assignments.append("restore_started = :now")
                assignments.append("restore_error = ''")
            elif checkpoint is not None and checkpoint.restore_status == "restoring":
                # Taking over an expired restore lease fences that restore out.
                assignments.append("restore_status = 'failed'")
                params["restore_error"] = WORKSPACE_RESTORE_INTERRUPTED
                assignments.append("restore_error = :restore_error")
            conditions = "run_id = :run AND (lease_until IS NULL OR lease_until < :now"
            if touch and not restoring:
                current = await read_workspace_checkpoint(conn, run_id)
                if current is not None and current.lease_token.startswith(
                    WORKSPACE_BACKGROUND_SAVE_PREFIX
                ):
                    preempted = current.lease_token
                params["save_like"] = WORKSPACE_BACKGROUND_SAVE_PREFIX + "%"
                conditions += " OR lease_token LIKE :save_like"
            conditions += ")"
            result = await conn.execute(
                text(
                    f"UPDATE run_workspace_checkpoints SET {', '.join(assignments)} "
                    f"WHERE {conditions}"
                ),
                params,
            )
            if (result.rowcount or 0) != 1:
                raise WorkspaceInUseError()
        return token, preempted

    async def renew_workspace_use(
        self, run_id: str, token: str, now: dt.datetime
    ) -> None:
        is_mysql = self._is_mysql()
        clock_sql, clock_params = _lease_renewal_clock(now, is_mysql=is_mysql)
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                raise LookupError("run not found")
            checkpoint = await read_workspace_checkpoint(conn, run_id)
            if checkpoint is None or checkpoint.lease_token != token:
                raise WorkspaceInUseError()
            params: dict[str, Any] = {
                "run": run_id,
                "token": token,
                "until": time_ptr(now + WORKSPACE_USE_TERM),
            }
            params.update(clock_params)
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET lease_until = :until, "
                    f"lease_renewed_at = {clock_sql} "
                    "WHERE run_id = :run AND lease_token = :token"
                ),
                params,
            )

    async def finish_workspace_use(
        self,
        run_id: str,
        token: str,
        now: dt.datetime,
        archive: bytes | None,
        save_error: str,
    ) -> None:
        now = _naive_utc(now)
        attempted_at = utc_now()
        attempted_at = max(attempted_at, now)
        await self._finish_workspace_use(
            run_id, token, now, attempted_at, archive, save_error
        )

    async def finish_workspace_checkpoint_save(
        self,
        run_id: str,
        token: str,
        idle_since: dt.datetime,
        attempted_at: dt.datetime,
        save_error: str,
    ) -> None:
        await self._finish_workspace_use(
            run_id, token, idle_since, attempted_at, None, save_error
        )

    async def _finish_workspace_use(
        self,
        run_id: str,
        token: str,
        now: dt.datetime,
        attempted_at: dt.datetime,
        archive: bytes | None,
        save_error: str,
    ) -> None:
        now = _naive_utc(now)
        attempted_at = _naive_utc(attempted_at)
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                raise LookupError("run not found")
            item = await read_workspace_checkpoint(conn, run_id)
            if item is None or item.lease_token != token:
                raise WorkspaceInUseError()
            last_used = _naive_utc(item.last_used_at)
            if last_used is not None and last_used > now:
                now = last_used
            params: dict[str, Any] = {
                "run": run_id,
                "token": token,
                "now": time_ptr(now),
            }
            assignments = [
                "lease_token = ''",
                "lease_until = NULL",
                "lease_handoff_id = ''",
                "last_used_at = :now",
            ]
            if archive is not None:
                params["archive"] = archive
                params["archive_bytes"] = len(archive)
                params["sha256"] = hashlib.sha256(archive).hexdigest()
                params["saved_at"] = time_ptr(now)
                assignments.extend(
                    [
                        "archive = :archive",
                        "archive_id = ''",
                        "archive_bytes = :archive_bytes",
                        "archive_chunks = 0",
                        "sha256 = :sha256",
                        "saved_at = :saved_at",
                        "error = ''",
                        "save_failures = 0",
                        "save_retry_at = NULL",
                    ]
                )
            elif save_error:
                failures = min(
                    item.save_failures + 1, WORKSPACE_CHECKPOINT_SAVE_FAILURES_MAX
                )
                delay = min(
                    dt.timedelta(minutes=5) * (1 << (failures - 1)),
                    WORKSPACE_CHECKPOINT_SAVE_BACKOFF_MAX,
                )
                params["error"] = save_error
                params["save_failures"] = failures
                params["save_retry_at"] = time_ptr(attempted_at + delay)
                assignments.extend(
                    [
                        "error = :error",
                        "save_failures = :save_failures",
                        "save_retry_at = :save_retry_at",
                    ]
                )
            result = await conn.execute(
                text(
                    f"UPDATE run_workspace_checkpoints SET {', '.join(assignments)} "
                    "WHERE run_id = :run AND lease_token = :token"
                ),
                params,
            )
            if (result.rowcount or 0) != 1:
                raise WorkspaceInUseError()
            if archive is not None:
                await conn.execute(
                    text(
                        "DELETE FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :run"
                    ),
                    {"run": run_id},
                )

    async def clear_verified_workspace_checkpoint_error(
        self, run_id: str, token: str, sha: str, now: dt.datetime
    ) -> None:
        """Preserve the published archive and its save time."""
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET error = '', "
                    "save_retry_at = NULL, save_failures = 0 "
                    "WHERE run_id = :run AND lease_token = :token "
                    "AND lease_until > :now AND sha256 = :sha"
                ),
                {
                    "run": run_id,
                    "token": token,
                    "now": time_ptr(now),
                    "sha": sha,
                },
            )
            if (result.rowcount or 0) != 1:
                raise WorkspaceInUseError()

    async def claim_checkpoint_workspace_cleanup(
        self, run_id: str, token: str, revision: int, now: dt.datetime
    ) -> bool:
        """Mark a saved, idle workspace directory reclaimable."""
        from .run_admission import admission_transaction
        from .runs import run_from_row

        now = _naive_utc(now)
        claimed = False
        async with admission_transaction(
            self.engine, "", read_committed=True
        ) as conn:
            row = await self._take_run_for_update(conn, run_id)
            if row is None:
                raise LookupError("run not found")
            cleanup_not_before = _naive_utc(
                row_time(row, "workspace_cleanup_not_before")
            )
            if (
                row_int(row, "revision") != revision
                or row_str(row, "status") in ("running", "queued")
                or row_time(row, "workspace_cleaned_at") is not None
                or (cleanup_not_before is not None and now < cleanup_not_before)
            ):
                return False
            if row_str(row, "kind") == constants.RunKindWorkspace:
                busy = await self._workspace_sop_run_exists(
                    conn,
                    run_id,
                    ["running", "queued", "waiting"],
                    holding_checkout=True,
                )
                if busy:
                    return False
            checkpoint = await read_workspace_checkpoint(conn, run_id)
            lease_until = _naive_utc(
                checkpoint.lease_until if checkpoint is not None else None
            )
            if (
                checkpoint is None
                or checkpoint.lease_token != token
                or lease_until is None
                or not lease_until > now
            ):
                raise LookupError("workspace checkpoint lease not found")
            if (
                checkpoint.saved_at is None
                or checkpoint.sha256 == ""
                or checkpoint.error != ""
            ):
                raise ValueError("工作区未成功保存，暂缓回收")
            if row_str(row, "kind") != constants.RunKindWorkspace and row_str(
                row, "status"
            ) in ("failed", "waiting"):
                run = run_from_row(row)
                workspace_run_id = run.execution_context.workspace_run_id or ""
                if (
                    not is_top_level_sop(run)
                    or (workspace_run_id != "" and workspace_run_id != run.id)
                    or not sop_workspace_idle_at(run, checkpoint, now)
                ):
                    return False
                if await has_active_sop_tree(
                    conn, run, is_mysql=self._is_mysql()
                ):
                    return False
            else:
                if (
                    checkpoint.follow_up
                    and not checkpoint.released()
                    and checkpoint.last_used_at is not None
                    and now < checkpoint.last_used_at + dt.timedelta(hours=1)
                ):
                    return False
                active_nodes = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM run_nodes WHERE run_id = :run "
                            "AND status IN ('running', 'pending_input')"
                        ),
                        {"run": run_id},
                    )
                ).scalar()
                if int(active_nodes or 0) != 0:
                    return False
            result = await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = :now, sandbox_id = '' "
                    "WHERE id = :run AND revision = :revision"
                ),
                {
                    "now": time_ptr(now),
                    "run": run_id,
                    "revision": revision,
                },
            )
            claimed = (result.rowcount or 0) == 1
        return claimed

    async def restore_checkpoint_workspace_binding(
        self,
        run_id: str,
        token: str,
        host: str,
        root: str,
        now: dt.datetime,
    ) -> None:
        """Publish a restored checkout and its binding."""
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                raise LookupError("run not found")
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_workspace_checkpoints "
                        "WHERE run_id = :run AND lease_token = :token "
                        "AND lease_until > :now"
                    ),
                    {"run": run_id, "token": token, "now": time_ptr(now)},
                )
            ).scalar()
            if int(count or 0) != 1:
                raise WorkspaceInUseError()
            # Any lease that binds the workspace supersedes an earlier failed
            # or interrupted restore.
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET restore_status = 'ready', "
                    "restore_error = '' WHERE run_id = :run AND lease_token = :token "
                    "AND restore_status = 'failed'"
                ),
                {"run": run_id, "token": token},
            )
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = NULL, "
                    "revision = revision + 1, workspace_host = :host, "
                    "workspace_root = :root WHERE id = :run"
                ),
                {"host": host, "root": root, "run": run_id},
            )

    async def checkpoint_workspace_run_ids(self) -> list[str]:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT run_id FROM run_workspace_checkpoints")
                    )
                ).all()
        except Exception:
            return []
        return [str(row[0]) for row in rows]

    async def save_workspace_checkpoint(
        self, run_id: str, token: str, now: dt.datetime, archive: bytes
    ) -> None:
        if not archive or len(archive) > WORKSPACE_CHECKPOINT_INLINE_BYTES:
            raise ValueError("invalid inline workspace checkpoint size")
        digest = hashlib.sha256(archive).hexdigest()
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                raise LookupError("run not found")
            result = await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET archive = :archive, "
                    "archive_id = '', archive_bytes = :size, archive_chunks = 0, "
                    "sha256 = :sha, saved_at = :now, error = '', "
                    "save_failures = 0, save_retry_at = NULL "
                    "WHERE run_id = :run AND lease_token = :token "
                    "AND lease_until > :clock"
                ),
                {
                    "archive": archive,
                    "size": len(archive),
                    "sha": digest,
                    "now": time_ptr(now),
                    "run": run_id,
                    "token": token,
                    "clock": time_ptr(utc_now()),
                },
            )
            if (result.rowcount or 0) != 1:
                raise WorkspaceInUseError()
            await conn.execute(
                text(
                    "DELETE FROM run_workspace_checkpoint_chunks WHERE run_id = :run"
                ),
                {"run": run_id},
            )

    async def save_workspace_checkpoint_stream(
        self, run_id: str, token: str, now: dt.datetime, source: Any
    ) -> None:
        """Stage <=4 MiB chunk rows, then publish the manifest by lease CAS."""
        archive_id = secrets.token_hex(24)
        published = False
        try:
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        "DELETE FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :run AND created_at < :cut "
                        "AND archive_id NOT IN (SELECT COALESCE(archive_id, '') "
                        "FROM run_workspace_checkpoints WHERE run_id = :run)"
                    ),
                    {"run": run_id, "cut": time_ptr(utc_now() - dt.timedelta(hours=1))},
                )
            digest = hashlib.sha256()
            size = 0
            count = 0
            stream = _source(source)
            while True:
                chunk = _read_full(stream, WORKSPACE_CHECKPOINT_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > WORKSPACE_CHECKPOINT_ARCHIVE_BYTES:
                    raise ValueError(
                        "workspace checkpoint exceeds archive size limit"
                    )
                async with self.engine.begin() as conn:
                    active = (
                        await conn.execute(
                            text(
                                "SELECT COUNT(*) FROM run_workspace_checkpoints "
                                "WHERE run_id = :run AND lease_token = :token "
                                "AND lease_until > :clock"
                            ),
                            {
                                "run": run_id,
                                "token": token,
                                "clock": time_ptr(utc_now()),
                            },
                        )
                    ).scalar()
                    if int(active or 0) != 1:
                        raise WorkspaceInUseError()
                    await conn.execute(
                        text(
                            "INSERT INTO run_workspace_checkpoint_chunks "
                            "(run_id, archive_id, sequence, data, created_at) "
                            "VALUES (:run, :archive, :seq, :data, :now)"
                        ),
                        {
                            "run": run_id,
                            "archive": archive_id,
                            "seq": count,
                            "data": chunk,
                            "now": time_ptr(utc_now()),
                        },
                    )
                digest.update(chunk)
                count += 1
                if len(chunk) < WORKSPACE_CHECKPOINT_CHUNK_BYTES:
                    break
            if size == 0:
                raise ValueError("empty workspace checkpoint")
            async with self.engine.begin() as conn:
                if await self._take_run_for_update(conn, run_id) is None:
                    raise LookupError("run not found")
                result = await conn.execute(
                    text(
                        "UPDATE run_workspace_checkpoints SET archive = NULL, "
                        "archive_id = :archive, archive_bytes = :size, "
                        "archive_chunks = :count, sha256 = :sha, saved_at = :now, "
                        "error = '', save_failures = 0, save_retry_at = NULL "
                        "WHERE run_id = :run AND lease_token = :token "
                        "AND lease_until > :clock"
                    ),
                    {
                        "archive": archive_id,
                        "size": size,
                        "count": count,
                        "sha": digest.hexdigest(),
                        "now": time_ptr(now),
                        "run": run_id,
                        "token": token,
                        "clock": time_ptr(utc_now()),
                    },
                )
                if (result.rowcount or 0) != 1:
                    raise WorkspaceInUseError()
                await conn.execute(
                    text(
                        "DELETE FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :run AND archive_id <> :archive"
                    ),
                    {"run": run_id, "archive": archive_id},
                )
                # A lost commit reply does not prove the manifest rolled back.
                published = True
        finally:
            if not published:
                async with self.engine.begin() as conn:
                    await conn.execute(
                        text(
                            "DELETE FROM run_workspace_checkpoint_chunks "
                            "WHERE run_id = :run AND archive_id = :archive"
                        ),
                        {"run": run_id, "archive": archive_id},
                    )

    async def mark_workspace_follow_up(
        self, run_id: str, token: str, now: dt.datetime
    ) -> None:
        """Validate the lease by a read: MySQL reports changed rows only."""
        async with self.engine.begin() as conn:
            await _holds_workspace_lease(conn, run_id, token)
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET follow_up = :on, "
                    "last_used_at = :now WHERE run_id = :run AND lease_token = :token"
                ),
                {
                    "on": True,
                    "now": time_ptr(now),
                    "run": run_id,
                    "token": token,
                },
            )

    async def release_abandoned_workspace_use(
        self, run_id: str, token: str, now: dt.datetime
    ) -> bool:
        """Drop the foreground lease a reaped turn held."""
        run_id, token = (run_id or "").strip(), (token or "").strip()
        if (
            run_id == ""
            or token == ""
            or token.startswith(WORKSPACE_BACKGROUND_SAVE_PREFIX)
        ):
            return False
        released = False
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                return False
            params: dict[str, Any] = {
                "run": run_id,
                "token": token,
                "now": time_ptr(now),
                "until": time_ptr(now + WORKSPACE_USE_TERM - ASSISTANT_HEARTBEAT_TIMEOUT),
            }
            if self._is_mysql():
                silent = (
                    "(lease_renewed_at IS NULL AND lease_until <= :until)"
                    " OR lease_renewed_at <= UTC_TIMESTAMP(3) - INTERVAL :stale MICROSECOND"
                )
                params["stale"] = int(ASSISTANT_HEARTBEAT_TIMEOUT.total_seconds() * 1e6)
            else:
                silent = (
                    "(lease_renewed_at IS NULL AND lease_until <= :until)"
                    " OR lease_renewed_at <= :renewed_before"
                )
                params["renewed_before"] = time_ptr(now - ASSISTANT_HEARTBEAT_TIMEOUT)
            result = await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET lease_token = '', "
                    "lease_until = NULL, lease_handoff_id = '' "
                    "WHERE run_id = :run AND lease_token = :token "
                    "AND lease_until > :now AND (" + silent + ")"
                ),
                params,
            )
            released = (result.rowcount or 0) == 1
        return released

    async def release_workspace(self, run_id: str, now: dt.datetime) -> None:
        """Mark a workspace no conversation is bound to any more."""
        async with self.engine.begin() as conn:
            await insert_ignore(
                conn,
                "run_workspace_checkpoints",
                {"run_id": run_id, "last_used_at": time_ptr(now)},
                is_mysql=self._is_mysql(),
            )
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET released_at = :now "
                    "WHERE run_id = :run"
                ),
                {"now": time_ptr(now), "run": run_id},
            )

    async def touch_workspace_use(self, run_id: str, now: dt.datetime) -> None:
        async with self.engine.begin() as conn:
            run_row = await self._take_run_for_update(conn, run_id)
            if run_row is None:
                raise LookupError("run not found")
            if row_time(run_row, "workspace_cleaned_at") is not None:
                raise WorkspaceInUseError()
            await insert_ignore(
                conn,
                "run_workspace_checkpoints",
                {
                    "run_id": run_id,
                    "last_used_at": time_ptr(now),
                    "follow_up": True,
                },
                is_mysql=self._is_mysql(),
            )
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET last_used_at = :now, "
                    "follow_up = :on WHERE run_id = :run"
                ),
                {"now": time_ptr(now), "on": True, "run": run_id},
            )

    async def claim_workspace_deletion(
        self,
        run_id: str,
        token: str,
        revision: int,
        generation: int,
        now: dt.datetime,
    ) -> None:
        """Mark the directory unavailable before filesystem removal."""
        async with self.engine.begin() as conn:
            run_row = await self._take_run_for_update(conn, run_id)
            if run_row is None:
                raise LookupError("run not found")
            if (
                row_int(run_row, "revision") != revision
                or row_int(run_row, "execution_generation") != generation
                or row_str(run_row, "status") in ("running", "waiting", "queued")
            ):
                raise WorkspaceInUseError()
            if row_str(run_row, "kind") == constants.RunKindWorkspace:
                in_use = await self._workspace_sop_run_exists(conn, run_id, None)
                if in_use:
                    raise WorkspaceInUseError(
                        "工作区仍有关联的 LOOP 运行：工作区正在使用或保存，请稍后重试"
                    )
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_workspace_checkpoints "
                        "WHERE run_id = :run AND lease_token = :token "
                        "AND lease_until > :now"
                    ),
                    {"run": run_id, "token": token, "now": time_ptr(now)},
                )
            ).scalar()
            if int(count or 0) != 1:
                raise WorkspaceInUseError()
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = :now WHERE id = :run"
                ),
                {"now": time_ptr(now), "run": run_id},
            )


async def _holds_workspace_lease(
    conn: AsyncConnection, run_id: str, token: str
) -> None:
    if token == "":
        raise WorkspaceInUseError()
    count = (
        await conn.execute(
            text(
                "SELECT COUNT(*) FROM run_workspace_checkpoints "
                "WHERE run_id = :run AND lease_token = :token"
            ),
            {"run": run_id, "token": token},
        )
    ).scalar()
    if int(count or 0) != 1:
        raise WorkspaceInUseError()


__all__ = [
    "ASSISTANT_HEARTBEAT_TIMEOUT",
    "WORKSPACE_BACKGROUND_SAVE_PREFIX",
    "WORKSPACE_CHECKPOINT_ARCHIVE_BYTES",
    "WORKSPACE_CHECKPOINT_CHUNK_BYTES",
    "WORKSPACE_CHECKPOINT_INLINE_BYTES",
    "WORKSPACE_CHECKPOINT_SAVE_BACKOFF_MAX",
    "WORKSPACE_CHECKPOINT_SAVE_FAILURES_MAX",
    "WORKSPACE_RESTORE_INTERRUPTED",
    "WORKSPACE_USE_TERM",
    "WorkspaceCheckpoint",
    "WorkspaceCheckpointMixin",
    "checkpoint_from_row",
    "has_active_sop_tree",
    "is_top_level_sop",
    "read_workspace_checkpoint",
    "read_workspace_checkpoint_archive",
    "sop_workspace_idle_at",
]