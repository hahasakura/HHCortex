"""Run admission buckets and slot accounting.

Slot accounting uses one platform bucket
across all projects and one bucket per personal machine. Elastic queues do not
hold slots or locks.

Lock rule: a transaction that takes a bucket lock takes it FIRST, before any run
row lock, and holds at most one bucket. Only transactions that claim a slot
(insert a running run, restart a released/unstarted run, promote the queue) or
change a machine limit take it. Writes that keep or release a slot never do.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from hhcortex.domain import constants, models
from hhcortex.domain import run as run_rules

from ._db import insert_ignore, json_text, time_ptr, utc_now
from ._rows import row_bool, row_get, row_int, row_str, row_time

ProjectRunLimit = constants.DefaultRunnerRunLimit
PlatformAdmissionBucketKey = "platform"
PROJECT_AUTO_BUCKET_PREFIX = "project-auto:"
RUNNER_BUCKET_PREFIX = "runner:"
LEGACY_PROJECT_BUCKET_PREFIX = "project:"
PLATFORM_RUNNER_SETTINGS_ID = 1


class AdmissionLockRequired(Exception):
    """Aborts a write that claims a slot without holding its bucket lock."""

    def __init__(self, key: str) -> None:
        super().__init__("admission lock required for " + key)
        self.key = key


def runner_admission_bucket_key(runner_id: str) -> str:
    return RUNNER_BUCKET_PREFIX + (runner_id or "").strip()


def admission_bucket_key(runner_id: str, exempt: bool) -> str:
    if exempt:
        return runner_admission_bucket_key(runner_id)
    return PlatformAdmissionBucketKey


def unbound_project_auto_run(run: models.Run) -> bool:
    ec = run.execution_context
    return (
        ec.execution_pool == constants.ExecutionPoolProjectAuto
        and ec.execution_mode == ""
        and (ec.execution_runner_id or "").strip() == ""
    )


def canonical_admission_bucket_key(key: str) -> str:
    if (key or "").startswith(LEGACY_PROJECT_BUCKET_PREFIX):
        return PlatformAdmissionBucketKey
    return key


def run_admission_bucket_key(run: models.Run) -> str:
    if unbound_project_auto_run(run):
        return PROJECT_AUTO_BUCKET_PREFIX + (run.execution_context.project_id or "").strip()
    return admission_bucket_key(
        run.execution_context.execution_runner_id, run.concurrency_exempt
    )


def admission_buckets(keys: Sequence[str]) -> tuple[str, dict[str, Any]]:
    """Matches the fixed queues for the given machines.

    Older platform runs used a project-prefixed bucket and now share the
    platform gate.
    """
    values = list(keys)
    if PlatformAdmissionBucketKey in values:
        return (
            "(quota_bucket IN :bucket_keys OR quota_bucket LIKE :legacy_like)",
            {
                "bucket_keys": values,
                "legacy_like": LEGACY_PROJECT_BUCKET_PREFIX + "%",
            },
        )
    return "quota_bucket IN :bucket_keys", {"bucket_keys": values}


def _bucket_bind() -> Any:
    return bindparam("bucket_keys", expanding=True)


def queued_message(key: str) -> str:
    if (key or "").startswith(RUNNER_BUCKET_PREFIX):
        return "等待执行机器可用运行名额"
    if (key or "").startswith(PROJECT_AUTO_BUCKET_PREFIX):
        return "等待项目内可用执行机器名额"
    return "等待平台执行机器可用运行名额"


def mark_run_queued(run: models.Run, now: dt.datetime) -> None:
    run.status, run.admission_state = "queued", "queued"
    run.queue_entered_at = now
    run.owner_instance_id, run.lease_until = "", None
    run.cancel_requested, run.pause_requested = False, False


async def append_admission_run_event(
    conn: AsyncConnection,
    run_id: str,
    event_type: str,
    message: str,
    now: dt.datetime,
    *,
    is_mysql: bool,
) -> None:
    row = (
        await conn.execute(
            text(
                "SELECT COALESCE(MAX(seq), -1) + 1 AS next FROM run_events "
                "WHERE run_id = :id"
            ),
            {"id": run_id},
        )
    ).first()
    seq = int((row[0] if row is not None else 0) or 0)
    event = models.RunEvent(
        id=f"adm-{int(now.timestamp() * 1_000_000_000)}-{seq}",
        run_id=run_id,
        type=event_type,
        message=message,
        timestamp=now,
    )
    from ._db import upsert

    await upsert(
        conn,
        "run_events",
        {
            "run_id": run_id,
            "seq": seq,
            "event_id": event.id,
            "node_id": event.node_id,
            "type": event.type,
            "message": event.message,
            "payload": json_text(event),
            "ts": time_ptr(now),
        },
        is_mysql=is_mysql,
    )


async def release_run_admission(
    conn: AsyncConnection, run_id: str, event_message: str, *, is_mysql: bool
) -> None:
    await conn.execute(
        text(
            "UPDATE runs SET admission_state = 'released', revision = revision + 1 "
            "WHERE id = :id"
        ),
        {"id": run_id},
    )
    if event_message:
        await append_admission_run_event(
            conn, run_id, "workspace.reclaimed", event_message, utc_now(), is_mysql=is_mysql
        )


async def lock_admission_gate(conn: AsyncConnection, key: str, *, is_mysql: bool) -> None:
    """Lock one bucket; the row is runtime bookkeeping created on first use."""
    if is_mysql:
        # INSERT IGNORE + SELECT ... FOR UPDATE takes a shared lock on the
        # duplicate and upgrades it, so two concurrent gates deadlock at once.
        # A no-op ON DUPLICATE KEY UPDATE takes the exclusive row lock directly.
        await conn.execute(
            text(
                "INSERT INTO run_admission_locks (id) VALUES (:id) "
                "ON DUPLICATE KEY UPDATE id = id"
            ),
            {"id": key},
        )
        return
    await insert_ignore(conn, "run_admission_locks", {"id": key}, is_mysql=is_mysql)
    await conn.execute(
        text("SELECT id FROM run_admission_locks WHERE id = :id"), {"id": key}
    )


@asynccontextmanager
async def admission_transaction(
    engine: AsyncEngine, key: str, *, read_committed: bool = False
) -> AsyncIterator[AsyncConnection]:
    """Open a locked admission transaction for one bucket.

    MySQL uses READ COMMITTED so plain reads after the lock see every committed
    decision, and so missing run IDs take no gap locks.
    """
    is_mysql = engine.dialect.name == "mysql"
    if is_mysql:
        async with engine.connect() as conn:
            if read_committed or key:
                await conn.execution_options(isolation_level="READ COMMITTED")
            async with conn.begin():
                if key:
                    await lock_admission_gate(conn, key, is_mysql=True)
                yield conn
        return
    async with engine.begin() as conn:
        if key:
            await lock_admission_gate(conn, key, is_mysql=False)
        yield conn


@dataclass
class RunnerAdmissionInfo:
    personal: bool = False
    limit: int = 0


class AdmissionScope:
    """Per-transaction lookups for legacy rows without quota metadata."""

    def __init__(self, conn: AsyncConnection, *, is_mysql: bool) -> None:
        self.conn = conn
        self.is_mysql = is_mysql
        self.runners: dict[str, RunnerAdmissionInfo] = {}
        self.issues: dict[str, str] = {}

    async def runner(self, runner_id: str) -> RunnerAdmissionInfo:
        runner_id = (runner_id or "").strip()
        if not runner_id:
            return RunnerAdmissionInfo()
        cached = self.runners.get(runner_id)
        if cached is not None:
            return cached
        row = (
            await self.conn.execute(
                text(
                    "SELECT id, owner_user_id, run_limit FROM runners WHERE id = :id"
                ),
                {"id": runner_id},
            )
        ).mappings().first()
        info = RunnerAdmissionInfo()
        if row is not None:
            owner = row_get(row, "owner_user_id")
            info.personal = owner is not None and int(owner) > 0
            limit = row_get(row, "run_limit")
            if limit is not None and int(limit) > 0:
                info.limit = int(limit)
        self.runners[runner_id] = info
        return info

    async def project(self, run: models.Run) -> str:
        project_id = (run.execution_context.project_id or "").strip()
        if project_id:
            return project_id
        issue_id = (run.execution_context.issue_id or "").strip()
        if not issue_id:
            return ""
        cached = self.issues.get(issue_id)
        if cached is not None:
            return cached
        row = (
            await self.conn.execute(
                text("SELECT id, project_id FROM issues WHERE id = :id"),
                {"id": issue_id},
            )
        ).mappings().first()
        project = "" if row is None else row_str(row, "project_id")
        self.issues[issue_id] = project
        return project

    async def exempt(self, run: models.Run) -> bool:
        info = await self.runner(run.execution_context.execution_runner_id)
        return info.personal

    async def limit(self, key: str) -> int:
        if (key or "").startswith(RUNNER_BUCKET_PREFIX):
            info = await self.runner(key[len(RUNNER_BUCKET_PREFIX) :])
            return info.limit
        return await self.platform_runner_run_limit()

    async def platform_runner_run_limit(self) -> int:
        row = (
            await self.conn.execute(
                text(
                    "SELECT run_limit FROM platform_runner_settings "
                    "WHERE id = :id LIMIT 1"
                ),
                {"id": PLATFORM_RUNNER_SETTINGS_ID},
            )
        ).first()
        if row is None:
            return constants.DefaultRunnerRunLimit
        return int(row[0] or 0)

    async def row_bucket_key(self, row: Mapping[str, Any]) -> str:
        """Read the persisted bucket, falling back for legacy rows."""
        from .runs import run_from_row

        stored = row_str(row, "quota_bucket")
        if stored:
            return canonical_admission_bucket_key(stored)
        run = run_from_row(row)
        quota_exempt = row_get(row, "quota_exempt")
        if quota_exempt is not None:
            run.concurrency_exempt = row_bool(row, "quota_exempt")
        else:
            run.concurrency_exempt = await self.exempt(run)
        return run_admission_bucket_key(run)

    async def load_snapshots(
        self, keys: Sequence[str], exclude: str
    ) -> dict[str, models.RunnerLoad]:
        from .runs import run_from_row

        loads: dict[str, models.RunnerLoad] = {key: models.RunnerLoad() for key in keys}
        if not keys:
            return loads
        clause, params = admission_buckets(keys)
        statement = (
            "SELECT status, quota_bucket, quota_parent_run_id, quota_exempt, "
            "CASE WHEN quota_bucket IS NULL OR quota_bucket = '' "
            "OR quota_parent_run_id IS NULL THEN execution_context END "
            "AS execution_context FROM runs "
            f"WHERE ({clause} OR quota_bucket IS NULL OR quota_bucket = '') "
            "AND status <> 'succeeded' "
            "AND (status = 'queued' OR admission_state IS NULL "
            "OR admission_state NOT IN ('unstarted', 'released')) "
            "AND (kind IS NULL OR kind <> :workspace_kind) "
            "AND (workflow_id IS NULL OR workflow_id <> :free_workflow) "
            "AND (quota_parent_run_id IS NULL OR quota_parent_run_id = '')"
        )
        query_params = dict(params)
        query_params["workspace_kind"] = constants.RunKindWorkspace
        query_params["free_workflow"] = constants.FreeCollaborationWorkflowID
        if exclude:
            statement += " AND id <> :exclude"
            query_params["exclude"] = exclude
        rows = (
            await self.conn.execute(
                text(statement).bindparams(_bucket_bind()), query_params
            )
        ).mappings().all()
        for row in rows:
            if row_get(row, "quota_parent_run_id") is None and (
                run_from_row(row).execution_context.parent_run_id or ""
            ).strip():
                continue
            bucket = await self.row_bucket_key(row)
            load = loads.get(bucket)
            if load is None:
                continue
            if row_str(row, "status") == "queued":
                load.queued_runs += 1
            else:
                load.occupied_runs += 1
                if row_str(row, "status") == "running":
                    load.running_runs += 1
            loads[bucket] = load
        return loads

    async def occupied(self, key: str, exclude: str) -> int:
        key = canonical_admission_bucket_key(key)
        loads = await self.load_snapshots([key], exclude)
        return loads[key].occupied_runs

    async def has_queued(self, key: str, exclude: str) -> bool:
        clause, params = admission_buckets([canonical_admission_bucket_key(key)])
        statement = (
            f"SELECT id FROM runs WHERE {clause} AND status = 'queued' "
            "AND id <> :exclude LIMIT 1"
        )
        query_params = dict(params)
        query_params["exclude"] = exclude
        row = (
            await self.conn.execute(
                text(statement).bindparams(_bucket_bind()), query_params
            )
        ).first()
        return row is not None

    async def would_queue(self, key: str, exclude: str, limit: int) -> bool:
        occupied = await self.occupied(key, exclude)
        if occupied >= limit:
            return True
        return await self.has_queued(key, exclude)


class RunAdmissionMixin:
    """Admission decisions of ``RunsRepo``."""

    engine: AsyncEngine

    def _is_mysql(self) -> bool:  # pragma: no cover - overridden by RunsRepo
        return self.engine.dialect.name == "mysql"

    def _scope(self, conn: AsyncConnection) -> AdmissionScope:
        return AdmissionScope(conn, is_mysql=self._is_mysql())

    async def _lock_admission_gate(self, conn: AsyncConnection, key: str) -> None:
        await lock_admission_gate(conn, key, is_mysql=self._is_mysql())

    async def load_snapshots(
        self, runner_ids: Sequence[str]
    ) -> dict[str, models.RunnerLoad]:
        keys = [PlatformAdmissionBucketKey]
        for runner_id in runner_ids:
            keys.append(runner_admission_bucket_key(runner_id))
        async with self.engine.connect() as conn:
            return await self._scope(conn).load_snapshots(keys, "")

    async def runner_load_snapshots(
        self, ids: Sequence[str]
    ) -> dict[str, models.RunnerLoad]:
        keys = [runner_admission_bucket_key(runner_id) for runner_id in ids]
        async with self.engine.connect() as conn:
            loads = await self._scope(conn).load_snapshots(keys, "")
        return {runner_id: loads[runner_admission_bucket_key(runner_id)] for runner_id in ids}

    async def run_would_queue_on_admission(self, run: models.Run) -> bool:
        """Preflight for workspace restoration; the locked write decides."""
        from .runs import is_top_level_sop

        if not is_top_level_sop(run) or (
            run.admission_state not in ("released", "unstarted")
            and run.status != "succeeded"
        ):
            return False
        async with self.engine.connect() as conn:
            scope = self._scope(conn)
            row = (
                await conn.execute(
                    text(
                        "SELECT quota_bucket, quota_project_id, quota_exempt, "
                        "execution_context FROM runs WHERE id = :id"
                    ),
                    {"id": run.id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            key = await scope.row_bucket_key(row)
            if unbound_project_auto_run(run):
                return True
            limit = await scope.limit(key)
            if limit <= 0:
                return False
            return await scope.would_queue(key, run.id, limit)

    async def _prepare_run_admission(
        self,
        conn: AsyncConnection,
        run: models.Run,
        current: Mapping[str, Any] | None,
        *,
        exists: bool,
        locked_key: str,
    ) -> None:
        """Freeze the quota identity and decide whether a running write claims a slot."""
        from .runs import run_from_row

        scope = self._scope(conn)
        if exists and current is not None:
            cur = run_from_row(current)
            if cur.execution_context.execution_pool == constants.ExecutionPoolProjectAuto:
                # Promotion is the only write that may bind a project-auto run.
                run.execution_context.execution_pool = (
                    cur.execution_context.execution_pool
                )
                run.execution_context.execution_runner_id = (
                    cur.execution_context.execution_runner_id
                )
                run.execution_context.execution_mode = cur.execution_context.execution_mode
                run.execution_context.runner_workspace_layout = (
                    cur.execution_context.runner_workspace_layout
                )
            run.admission_state = row_str(current, "admission_state")
            queue_entered = row_time(current, "queue_entered_at")
            if queue_entered is not None:
                run.queue_entered_at = queue_entered
            run.execution_context.parent_run_id = cur.execution_context.parent_run_id
            quota_project = row_get(current, "quota_project_id")
            if quota_project is not None:
                run.execution_context.project_id = str(quota_project)
            else:
                run.execution_context.project_id = await scope.project(cur)
            quota_exempt = row_get(current, "quota_exempt")
            if quota_exempt is not None:
                run.concurrency_exempt = row_bool(current, "quota_exempt")
            else:
                run.concurrency_exempt = await scope.exempt(cur)
            # A running write based on an earlier snapshot must not bypass a queue.
            if row_str(current, "status") == "queued" and run.status == "running":
                raise ValueError("run is queued")
        else:
            run.execution_context.project_id = await scope.project(run)
            run.concurrency_exempt = await scope.exempt(run)

        if run.status == "succeeded":
            run.admission_state = "released"
            return
        if run.status != "running":
            if exists and current is not None and row_str(current, "status") == "queued":
                if run.status not in ("cancelled", "queued"):
                    raise ValueError("run is queued")
                if run.status == "cancelled":
                    run.admission_state = "unstarted"
            return
        if run_rules.run_is_workspace(run) or (
            run.workflow_id == constants.FreeCollaborationWorkflowID
        ):
            return
        if unbound_project_auto_run(run):
            mark_run_queued(run, utc_now())
            return
        if (
            exists
            and current is not None
            and row_str(current, "status") != "succeeded"
            and row_str(current, "admission_state") not in ("unstarted", "released")
        ):
            run.admission_state = "held"
            await self._check_parent_admission(conn, run)
            return
        run.admission_state = "held"
        if (run.execution_context.parent_run_id or "").strip():
            await self._check_parent_admission(conn, run)
            return
        key = run_admission_bucket_key(run)
        if key != locked_key:
            raise AdmissionLockRequired(key)
        limit = await scope.limit(key)
        if limit <= 0:
            return
        queued = await scope.would_queue(key, run.id, limit)
        if queued:
            mark_run_queued(run, utc_now())
            for index, event in enumerate(run.events):
                if event.type == "run.started" and not exists:
                    run.events[index].type = "run.queued"
                    run.events[index].message = queued_message(key)

    async def _check_parent_admission(
        self, conn: AsyncConnection, run: models.Run
    ) -> None:
        from .runs import run_from_row

        parent_id = (run.execution_context.parent_run_id or "").strip()
        seen = {run.id: True}
        while parent_id:
            if seen.get(parent_id):
                raise ValueError("cyclic parent run")
            seen[parent_id] = True
            # Idle cleanup and slot release lock the ancestor row to fence child
            # activation against the final activity check.
            parent = (
                await conn.execute(
                    text(
                        _RUN_HEADER_COLUMNS + " FROM runs WHERE id = :id"
                        + (" FOR UPDATE" if self._is_mysql() else "")
                    ),
                    {"id": parent_id},
                )
            ).mappings().first()
            if parent is None:
                raise ValueError("parent run unavailable: run not found")
            if (
                row_str(parent, "status") in ("succeeded", "queued")
                or row_get(parent, "workspace_cleaned_at") is not None
                or row_str(parent, "admission_state") in ("unstarted", "released")
            ):
                raise ValueError("请从顶层 LOOP 重新运行，父流程尚未获得运行名额")
            if (
                parent_id == run.execution_context.parent_run_id
                and run.execution_context.execution_pool
                == constants.ExecutionPoolProjectAuto
            ):
                quota_exempt = row_get(parent, "quota_exempt")
                run.concurrency_exempt = quota_exempt is not None and row_bool(
                    parent, "quota_exempt"
                )
            parent_id = (
                run_from_row(parent).execution_context.parent_run_id or ""
            ).strip()

    async def release_cleaned_run_admission(
        self, run_id: str, event_message: str
    ) -> bool:
        """Free a slot after workspace cleanup succeeded (run row lock only)."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        _RUN_HEADER_COLUMNS + " FROM runs WHERE id = :id"
                        + (" FOR UPDATE" if self._is_mysql() else "")
                    ),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            if (
                row_str(row, "status") in ("running", "queued")
                or row_get(row, "workspace_cleaned_at") is None
                or row_str(row, "admission_state") in ("unstarted", "released")
            ):
                return False
            await release_run_admission(
                conn, run_id, event_message, is_mysql=self._is_mysql()
            )
        return True

    async def release_idle_borrowed_sop_admission(
        self, run_id: str, revision: int, now: dt.datetime
    ) -> bool:
        """Free a slot while leaving the conversation checkout to its owner."""
        from .runs import is_top_level_sop, run_from_row
        from .workspace_checkpoints import (
            has_active_sop_tree,
            read_workspace_checkpoint,
            sop_workspace_idle_at,
        )

        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        _RUN_HEADER_COLUMNS + " FROM runs WHERE id = :id"
                        + (" FOR UPDATE" if self._is_mysql() else "")
                    ),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            run = run_from_row(row)
            cleanup_not_before = row_time(row, "workspace_cleanup_not_before")
            if (
                row_int(row, "revision") != revision
                or not is_top_level_sop(run)
                or not run_rules.run_uses_conversation_workspace(run)
                or row_str(row, "status") not in ("failed", "waiting")
                or row_str(row, "admission_state") in ("unstarted", "released")
                or (
                    cleanup_not_before is not None
                    and now < cleanup_not_before
                )
            ):
                return False
            checkpoint = await read_workspace_checkpoint(conn, run_id)
            if checkpoint is None:
                checkpoint = _empty_checkpoint(run_id)
            if not sop_workspace_idle_at(run, checkpoint, now):
                return False
            if await has_active_sop_tree(conn, run, is_mysql=self._is_mysql()):
                return False
            await release_run_admission(conn, run_id, "", is_mysql=self._is_mysql())
        return True

    async def cancel_queued_run(self, run_id: str) -> bool:
        """Settle a queued run as cancelled-before-start (run row lock only)."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        _RUN_HEADER_COLUMNS + " FROM runs WHERE id = :id"
                        + (" FOR UPDATE" if self._is_mysql() else "")
                    ),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            if row_str(row, "status") != "queued":
                return False
            await conn.execute(
                text(
                    "UPDATE runs SET status = 'cancelled', admission_state = 'unstarted', "
                    "revision = revision + 1, updated_at = :now WHERE id = :id"
                ),
                {"id": run_id, "now": time_ptr(utc_now())},
            )
        return True


_RUN_HEADER_COLUMNS = (
    "SELECT id, kind, workflow_id, status, revision, admission_state, "
    "quota_bucket, quota_project_id, quota_parent_run_id, quota_exempt, "
    "queue_entered_at, execution_context, workspace_cleaned_at, "
    "workspace_cleanup_not_before, execution_generation, updated_at, "
    "owner_instance_id, lease_until"
)


def _empty_checkpoint(run_id: str) -> Any:
    from .workspace_checkpoints import WorkspaceCheckpoint

    return WorkspaceCheckpoint(run_id=run_id)


__all__ = [
    "LEGACY_PROJECT_BUCKET_PREFIX",
    "PLATFORM_RUNNER_SETTINGS_ID",
    "PROJECT_AUTO_BUCKET_PREFIX",
    "RUNNER_BUCKET_PREFIX",
    "AdmissionLockRequired",
    "AdmissionScope",
    "PlatformAdmissionBucketKey",
    "ProjectRunLimit",
    "RunAdmissionMixin",
    "RunnerAdmissionInfo",
    "admission_bucket_key",
    "admission_buckets",
    "admission_transaction",
    "append_admission_run_event",
    "canonical_admission_bucket_key",
    "lock_admission_gate",
    "mark_run_queued",
    "queued_message",
    "release_run_admission",
    "run_admission_bucket_key",
    "runner_admission_bucket_key",
    "unbound_project_auto_run",
]