"""Scheduled jobs, their execution history and hourly statistics."""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models
from hhcortex.domain.constants import AnalyticsUSDToCNY
from hhcortex.domain.notification_template import clone_notification_bindings
from hhcortex.domain.schedule_execution import (
    execution_total_tokens,
    schedule_job_execution_finished,
    schedule_job_execution_id,
    schedule_job_execution_matches_search,
    schedule_job_uses_fixed_session,
)

from ._db import insert_ignore, payload_one, time_ptr, upsert, utc_now
from ._rows import row_get, row_int, row_str, row_time

MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB = 200
SCHEDULE_EXECUTION_STATS_RETENTION = dt.timedelta(days=30)
ERR_SCHEDULE_JOB_CHANGED = "任务已被其他人修改或移动，请刷新后重试"

# Store zero time as Unix milliseconds so a missing stamp compares as zero.
_ZERO_UNIX_MILLI = -62135596800000


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _unix_milli(value: dt.datetime | None) -> int:
    if _is_zero_time(value):
        return _ZERO_UNIX_MILLI
    moment = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
    return int(moment.timestamp() * 1000)


def _must_json(value: Any) -> str:
    return json.dumps(value.to_wire(), ensure_ascii=False, separators=(",", ":"))


def _load_payload(raw: Any, cls: Any) -> Any | None:
    if raw is None:
        return None
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", "replace")
    try:
        return cls.from_wire(json.loads(raw))
    except (ValueError, TypeError):
        return None


def payload_verbatim_parts(value: str) -> list[str]:
    """Runs that survive JSON string escaping inside the stored payload."""
    parts: list[str] = []
    current: list[str] = []
    for char in value:
        if char in '"\\<>&\u2028\u2029' or ord(char) < 0x20:
            if current:
                parts.append("".join(current))
                current = []
            continue
        current.append(char)
    if current:
        parts.append("".join(current))
    return parts


@dataclass
class ScheduleJobExecutionQuery:
    """Filters the execution history; an empty JobIDs list matches nothing."""

    job_ids: list[str] | None = None
    project_id: str = ""
    status: str = ""
    trace_id: str = ""
    limit: int = 0


@dataclass
class ScheduleJobExecutionPageQuery:
    job_ids: list[str] = field(default_factory=list)
    status: str = ""
    since: dt.datetime | None = None
    search: str = ""
    offset: int = 0
    limit: int = 0


class ScheduleJobsMixin:
    engine: AsyncEngine

    def _is_mysql(self) -> bool:  # pragma: no cover - supplied by CatalogRepo
        raise NotImplementedError

    def _lock_clause(self) -> str:  # pragma: no cover - supplied by CatalogRepo
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    async def schedule_jobs(self) -> list[models.ScheduleJob]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(text("SELECT payload FROM schedule_jobs"))
            ).fetchall()
        out: list[models.ScheduleJob] = []
        for row in rows:
            job = _load_payload(row_get(row._mapping, "payload"), models.ScheduleJob)
            if job is not None:
                out.append(job)
        out.sort(key=lambda job: job.name)
        return out

    async def schedule_job(self, job_id: str) -> models.ScheduleJob | None:
        async with self.engine.connect() as conn:
            return await payload_one(
                conn, "schedule_jobs", job_id, models.ScheduleJob.from_wire
            )

    async def put_schedule_job(self, job: models.ScheduleJob) -> None:
        async with self.engine.begin() as conn:
            await self._put_schedule_job_in_conn(conn, job)

    async def _put_schedule_job_in_conn(self, conn, job: models.ScheduleJob) -> None:
        """Write one job inside a caller-owned transaction."""
        job = copy.deepcopy(job)
        row = (
            await conn.execute(
                text(
                    "SELECT payload FROM schedule_jobs WHERE id = :id"
                    + self._lock_clause()
                ),
                {"id": job.id},
            )
        ).first()
        old = models.ScheduleJob()
        if row is not None:
            loaded = _load_payload(row_get(row._mapping, "payload"), models.ScheduleJob)
            if loaded is None:
                raise ValueError("schedule job payload is invalid")
            old = loaded
        notifications = getattr(self, "_notifications", None)
        became_finished = not (
            old.last_status == "running" and job.last_status != "running"
        )
        if became_finished and notifications is not None:
            validate_in_tx = getattr(
                notifications, "validate_notification_bindings_in_tx", None
            )
            if validate_in_tx is not None:
                await validate_in_tx(
                    conn, job.project_id, job.notifications, True
                )
            else:
                await notifications.validate_notification_bindings(
                    job.project_id, job.notifications, True
                )
        now = utc_now()
        job.created_at = old.created_at if old.id != "" else now
        job.updated_at = now
        job.next_run_at = None
        if job.enabled and (old.id == "" or not old.enabled):
            job.enabled_at = now
        else:
            job.enabled_at = old.enabled_at
        if (job.cron or "").strip() == "" and job.interval_sec < 30:
            job.interval_sec = 30
        job.notification_snapshot = clone_notification_bindings(
            old.notification_snapshot
        )
        if job.last_status == "running" and (
            old.last_status != "running"
            or _unix_milli(old.last_run_at) != _unix_milli(job.last_run_at)
        ):
            job.notification_snapshot = clone_notification_bindings(
                job.notifications
            )
        await upsert(
            conn,
            "schedule_jobs",
            {
                "id": job.id,
                "name": job.name,
                "enabled": 1 if job.enabled else 0,
                "payload": _must_json(job),
                "updated_at": time_ptr(job.updated_at),
            },
            is_mysql=self._is_mysql(),
        )
        trigger = {"success": "succeeded", "failed": "failed"}.get(
            job.last_status, ""
        )
        if (
            old.id != ""
            and old.last_status == "running"
            and trigger != ""
            and _unix_milli(job.last_run_at) != _ZERO_UNIX_MILLI
            and notifications is not None
        ):
            content = job.notification_result or job.last_assistant_message
            await notifications.enqueue_task_notifications(
                conn,
                "schedule_job",
                job.id,
                job.project_id,
                job.name,
                trigger,
                job.last_run_at,
                old.notification_snapshot,
                content,
                job.last_error,
                job.language,
            )

    async def set_schedule_job_enabled(
        self, job_id: str, enabled: bool
    ) -> models.ScheduleJob:
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM schedule_jobs WHERE id = :id"
                        + self._lock_clause()
                    ),
                    {"id": job_id},
                )
            ).first()
            if row is None:
                raise LookupError("schedule job not found")
            job = _load_payload(row_get(row._mapping, "payload"), models.ScheduleJob)
            if job is None:
                raise ValueError("schedule job payload is invalid")
            now = utc_now()
            if enabled and not job.enabled:
                job.enabled_at = now
            job.enabled = enabled
            job.updated_at = now
            job.next_run_at = None
            await conn.execute(
                text(
                    "UPDATE schedule_jobs SET enabled = :enabled, payload = :payload, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "enabled": 1 if enabled else 0,
                    "payload": _must_json(job),
                    "updated_at": time_ptr(job.updated_at),
                    "id": job_id,
                },
            )
            return job

    async def disable_schedule_job(
        self, job_id: str, unchanged: Any
    ) -> models.ScheduleJob:
        """Turn the job off only if unchanged accepts the stored row."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM schedule_jobs WHERE id = :id"
                        + self._lock_clause()
                    ),
                    {"id": job_id},
                )
            ).first()
            if row is None:
                raise ValueError(ERR_SCHEDULE_JOB_CHANGED)
            current = _load_payload(
                row_get(row._mapping, "payload"), models.ScheduleJob
            )
            if current is None:
                raise ValueError(ERR_SCHEDULE_JOB_CHANGED)
            if not unchanged(current):
                raise ValueError(ERR_SCHEDULE_JOB_CHANGED)
            current.enabled = False
            current.updated_at = utc_now()
            await conn.execute(
                text(
                    "UPDATE schedule_jobs SET enabled = 0, payload = :payload, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "payload": _must_json(current),
                    "updated_at": time_ptr(current.updated_at),
                    "id": job_id,
                },
            )
            return current

    async def delete_schedule_job(self, job_id: str) -> None:
        if await self.schedule_job(job_id) is None:
            raise LookupError("schedule job not found")
        async with self.engine.begin() as conn:
            for table in (
                "schedule_job_executions",
                "schedule_job_execution_stats",
            ):
                await conn.execute(
                    text(f"DELETE FROM {table} WHERE job_id = :id"), {"id": job_id}
                )
            await conn.execute(
                text("DELETE FROM schedule_jobs WHERE id = :id"), {"id": job_id}
            )

    # ------------------------------------------------------------------
    # Results written back by a running scheduler
    # ------------------------------------------------------------------
    async def save_schedule_job_run_session(
        self, job_id: str, last_run_at: dt.datetime | None, session_id: str
    ) -> None:
        """Record the session a running occurrence opened; nothing else."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM schedule_jobs WHERE id = :id"
                        + self._lock_clause()
                    ),
                    {"id": job_id},
                )
            ).first()
            if row is None:
                return
            current = _load_payload(
                row_get(row._mapping, "payload"), models.ScheduleJob
            )
            if current is None:
                raise ValueError("schedule job payload is invalid")
            if (
                _unix_milli(current.last_run_at) != _unix_milli(last_run_at)
                or current.last_status != "running"
            ):
                return
            current.last_session_id = session_id
            if schedule_job_uses_fixed_session(current):
                current.fixed_session_id = session_id
            await conn.execute(
                text("UPDATE schedule_jobs SET payload = :payload WHERE id = :id"),
                {"payload": _must_json(current), "id": job_id},
            )

    async def save_schedule_job_result(self, result: models.ScheduleJob) -> None:
        """Preserve config edits and fence deleted or newer occurrences."""
        result = copy.deepcopy(result)
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM schedule_jobs WHERE id = :id"
                        + self._lock_clause()
                    ),
                    {"id": result.id},
                )
            ).first()
            if row is None:
                return
            current = _load_payload(
                row_get(row._mapping, "payload"), models.ScheduleJob
            )
            if current is None:
                raise ValueError("schedule job payload is invalid")
            if _unix_milli(current.last_run_at) != _unix_milli(result.last_run_at):
                return
            prior_status = current.last_status
            current.last_status = result.last_status
            current.last_error = result.last_error
            current.last_pulled = result.last_pulled
            current.last_dispatched = result.last_dispatched
            current.last_assistant_message = result.last_assistant_message
            current.notification_result = result.notification_result
            current.blockers = result.blockers
            current.last_session_id = result.last_session_id
            # A config save meanwhile may have left fixed mode; do not re-pin.
            if result.fixed_session_id != "" and schedule_job_uses_fixed_session(
                current
            ):
                current.fixed_session_id = result.fixed_session_id
            current.updated_at = utc_now()
            await conn.execute(
                text(
                    "UPDATE schedule_jobs SET payload = :payload, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "payload": _must_json(current),
                    "updated_at": time_ptr(current.updated_at),
                    "id": result.id,
                },
            )
            trigger = {"success": "succeeded", "failed": "failed"}.get(
                result.last_status, ""
            )
            notifications = getattr(self, "_notifications", None)
            if prior_status == "running" and trigger != "" and notifications is not None:
                content = current.notification_result or current.last_assistant_message
                await notifications.enqueue_task_notifications(
                    conn,
                    "schedule_job",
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

    # ------------------------------------------------------------------
    # Execution history
    # ------------------------------------------------------------------
    async def put_schedule_job_execution(
        self, execution: models.ScheduleJobExecution
    ) -> None:
        """Insert or replace one execution and count its first outcome."""
        execution = copy.deepcopy(execution)
        if not (execution.id or "").strip():
            execution.id = schedule_job_execution_id(execution.trace_id)
        now = utc_now()
        async with self.engine.begin() as conn:
            prior = (
                await conn.execute(
                    text("SELECT status FROM schedule_job_executions WHERE id = :id"),
                    {"id": execution.id},
                )
            ).scalar()
            existing = prior is not None
            await upsert(
                conn,
                "schedule_job_executions",
                {
                    "id": execution.id,
                    "job_id": execution.job_id,
                    "project_id": execution.project_id,
                    "trace_id": execution.trace_id,
                    "status": execution.status,
                    "payload": _must_json(execution),
                    "started_at": time_ptr(execution.started_at),
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )
            if schedule_job_execution_finished(execution) and not (
                existing
                and schedule_job_execution_finished(
                    models.ScheduleJobExecution(status=prior or "")
                )
            ):
                await self._count_schedule_job_execution(conn, execution)
            if existing:
                return
            await conn.execute(
                text(
                    "DELETE FROM schedule_job_execution_stats WHERE job_id = :job "
                    "AND bucket_hour < :cutoff"
                ),
                {
                    "job": execution.job_id,
                    "cutoff": time_ptr(now - SCHEDULE_EXECUTION_STATS_RETENTION),
                },
            )
            # Pruning on every insert keeps a job at most one row over the cap.
            ids = [
                row_str(row, "id")
                for row in (
                    await conn.execute(
                        text(
                            "SELECT id FROM schedule_job_executions "
                            "WHERE job_id = :job ORDER BY started_at DESC, id DESC"
                        ),
                        {"job": execution.job_id},
                    )
                ).mappings()
            ]
            if len(ids) <= MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB:
                return
            stale = ids[MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB:]
            statement = text(
                "DELETE FROM schedule_job_executions WHERE id IN :ids"
            ).bindparams(bindparam("ids", expanding=True))
            await conn.execute(statement, {"ids": stale})

    async def _count_schedule_job_execution(self, conn, execution: models.ScheduleJobExecution) -> None:
        started = execution.started_at
        if _is_zero_time(started):
            started = utc_now()
        if started.tzinfo is not None:
            started = started.astimezone(dt.UTC).replace(tzinfo=None)
        hour = started.replace(minute=0, second=0, microsecond=0)
        await insert_ignore(
            conn,
            "schedule_job_execution_stats",
            {
                "job_id": execution.job_id,
                "bucket_hour": time_ptr(hour),
                "project_id": execution.project_id,
                "finished": 0,
                "success": 0,
                "failed": 0,
                "timed": 0,
                "duration_ms": 0,
                "metered": 0,
                "tokens_total": 0,
                "tokens_input": 0,
                "tokens_output": 0,
                "tokens_cache_read": 0,
                "tokens_cache_write": 0,
                "priced": 0,
                "cost_usd": 0,
            },
            is_mysql=self._is_mysql(),
        )
        updates = {
            "finished": 1,
            "success": 1 if execution.status == "success" else 0,
            "failed": 1 if execution.status == "failed" else 0,
            "timed": 1 if execution.duration_ms > 0 else 0,
            "duration_ms": max(0, execution.duration_ms),
            "metered": 0,
            "tokens_total": 0,
            "tokens_input": 0,
            "tokens_output": 0,
            "tokens_cache_read": 0,
            "tokens_cache_write": 0,
            "priced": 0,
            "cost_usd": 0.0,
        }
        usage = execution.usage
        if usage is not None:
            updates["metered"] = 1
            updates["tokens_total"] = execution_total_tokens(execution)
            updates["tokens_input"] = usage.input_tokens
            updates["tokens_output"] = usage.output_tokens
            updates["tokens_cache_read"] = usage.cache_read_tokens
            updates["tokens_cache_write"] = usage.cache_write_tokens
            if execution.cost_cny is not None:
                updates["priced"] = 1
                updates["cost_usd"] = usage.cost_usd
        assignments = ", ".join(
            f"{name} = {name} + :{name}" for name in updates
        )
        await conn.execute(
            text(
                f"UPDATE schedule_job_execution_stats SET {assignments} "
                "WHERE job_id = :job_id AND bucket_hour = :bucket_hour"
            ),
            {**updates, "job_id": execution.job_id, "bucket_hour": time_ptr(hour)},
        )

    async def schedule_job_execution(
        self, execution_id: str
    ) -> models.ScheduleJobExecution | None:
        async with self.engine.connect() as conn:
            return await payload_one(
                conn,
                "schedule_job_executions",
                execution_id,
                models.ScheduleJobExecution.from_wire,
            )

    async def schedule_job_execution_overview(
        self, job_ids: list[str], now: dt.datetime
    ) -> tuple[models.ScheduleExecutionWindow, models.ScheduleExecutionWindow]:
        """Finished counts from hourly stats; running ones from the history."""
        current = models.ScheduleExecutionWindow()
        previous = models.ScheduleExecutionWindow()
        if not job_ids:
            return current, previous
        moment = now if now.tzinfo is not None else now.replace(tzinfo=dt.UTC)
        moment = moment.astimezone(dt.UTC)
        current_from = moment.replace(minute=0, second=0, microsecond=0) - dt.timedelta(
            hours=167
        )
        previous_from = current_from - dt.timedelta(hours=168)

        def pick(value: dt.datetime | None) -> models.ScheduleExecutionWindow | None:
            if value is None:
                return None
            if value.tzinfo is None:
                value = value.replace(tzinfo=dt.UTC)
            if value < previous_from:
                return None
            if value < current_from:
                return previous
            return current

        durations: dict[int, list[int]] = {}
        costs: dict[int, float] = {}
        statement = text(
            "SELECT bucket_hour, finished, success, failed, duration_ms, timed, "
            "metered, tokens_total, tokens_input, tokens_output, "
            "tokens_cache_read, tokens_cache_write, priced, cost_usd "
            "FROM schedule_job_execution_stats "
            "WHERE job_id IN :job_ids AND bucket_hour >= :from_hour"
        ).bindparams(bindparam("job_ids", expanding=True))
        async with self.engine.connect() as conn:
            try:
                stats = list(
                    (
                        await conn.execute(
                            statement,
                            {
                                "job_ids": job_ids,
                                "from_hour": time_ptr(previous_from),
                            },
                        )
                    ).mappings()
                )
            except Exception:
                stats = []
            for row in stats:
                window = pick(row_time(row, "bucket_hour"))
                if window is None:
                    continue
                window.finished += row_int(row, "finished")
                window.success += row_int(row, "success")
                window.failed += row_int(row, "failed")
                key = id(window)
                totals = durations.setdefault(key, [0, 0])
                totals[0] += row_int(row, "duration_ms")
                totals[1] += row_int(row, "timed")
                window.metered += row_int(row, "metered")
                window.tokens.total += row_int(row, "tokens_total")
                window.tokens.input += row_int(row, "tokens_input")
                window.tokens.output += row_int(row, "tokens_output")
                window.tokens.cache_read += row_int(row, "tokens_cache_read")
                window.tokens.cache_write += row_int(row, "tokens_cache_write")
                window.priced += row_int(row, "priced")
                costs[key] = costs.get(key, 0.0) + float(row_get(row, "cost_usd") or 0)

            running_statement = text(
                "SELECT started_at FROM schedule_job_executions "
                "WHERE job_id IN :job_ids AND status = :running "
                "AND started_at >= :from_hour"
            ).bindparams(bindparam("job_ids", expanding=True))
            try:
                running = list(
                    (
                        await conn.execute(
                            running_statement,
                            {
                                "job_ids": job_ids,
                                "running": "running",
                                "from_hour": time_ptr(previous_from),
                            },
                        )
                    ).mappings()
                )
            except Exception:
                running = []
        for row in running:
            window = pick(row_time(row, "started_at"))
            if window is not None:
                window.running += 1

        for window in (current, previous):
            window.total = window.finished + window.running
            total = durations.get(id(window))
            if total is not None and total[1] > 0:
                window.avg_ms = total[0] // total[1]
            if window.metered > 0:
                window.avg_tokens = window.tokens.total // window.metered
            window.cost_cny = (
                math.floor(costs.get(id(window), 0.0) * AnalyticsUSDToCNY * 100 + 0.5)
                / 100
            )
        return current, previous

    async def schedule_job_execution_page(
        self, query: ScheduleJobExecutionPageQuery
    ) -> tuple[list[models.ScheduleJobExecution], int]:
        """One page of the dashboard, newest first, plus the total count."""
        if not query.job_ids:
            return [], 0
        limit = query.limit
        if limit <= 0 or limit > 100:
            limit = 20
        offset = max(query.offset, 0)
        where = ["job_id IN :job_ids"]
        params: dict[str, Any] = {"job_ids": list(query.job_ids)}
        if query.status != "":
            where.append("status = :status")
            params["status"] = query.status
        if not _is_zero_time(query.since):
            where.append("started_at >= :since")
            params["since"] = time_ptr(query.since)
        where_sql = " AND ".join(where)

        def decode(rows: list[Any]) -> list[models.ScheduleJobExecution]:
            items: list[models.ScheduleJobExecution] = []
            for row in rows:
                execution = _load_payload(
                    row_get(row, "payload"), models.ScheduleJobExecution
                )
                if execution is not None:
                    items.append(execution)
            return items

        search = (query.search or "").strip().lower()
        async with self.engine.connect() as conn:
            if search == "":
                count_statement = text(
                    f"SELECT COUNT(*) FROM schedule_job_executions WHERE {where_sql}"
                ).bindparams(bindparam("job_ids", expanding=True))
                try:
                    total = int(
                        (await conn.execute(count_statement, params)).scalar() or 0
                    )
                except Exception:
                    return [], 0
                rows_statement = text(
                    "SELECT payload FROM schedule_job_executions "
                    f"WHERE {where_sql} ORDER BY started_at DESC, id DESC "
                    "LIMIT :limit OFFSET :offset"
                ).bindparams(bindparam("job_ids", expanding=True))
                try:
                    rows = list(
                        (
                            await conn.execute(
                                rows_statement,
                                {**params, "limit": limit, "offset": offset},
                            )
                        ).mappings()
                    )
                except Exception:
                    return [], total
                return decode(rows), total

            # The payload text narrows candidates in SQL; the fields decide.
            cast = (
                "LOWER(CAST(payload AS CHAR))"
                if self._is_mysql()
                else "LOWER(CAST(payload AS TEXT))"
            )
            clauses = [where_sql]
            for index, part in enumerate(payload_verbatim_parts(search)):
                name = f"part{index}"
                clauses.append(f"INSTR({cast}, :{name}) > 0")
                params[name] = part
            rows_statement = text(
                "SELECT payload FROM schedule_job_executions "
                f"WHERE {' AND '.join(clauses)} ORDER BY started_at DESC, id DESC"
            ).bindparams(bindparam("job_ids", expanding=True))
            try:
                rows = list(
                    (await conn.execute(rows_statement, params)).mappings()
                )
            except Exception:
                return [], 0
        matched = [
            execution
            for execution in decode(rows)
            if schedule_job_execution_matches_search(execution, search)
        ]
        total = len(matched)
        if offset >= total:
            return [], total
        return matched[offset : min(offset + limit, total)], total

    async def count_schedule_job_executions(self, job_ids: list[str]) -> int:
        if not job_ids:
            return 0
        statement = text(
            "SELECT COUNT(*) FROM schedule_job_executions WHERE job_id IN :job_ids"
        ).bindparams(bindparam("job_ids", expanding=True))
        try:
            async with self.engine.connect() as conn:
                total = (await conn.execute(statement, {"job_ids": job_ids})).scalar()
        except Exception:
            return 0
        return int(total or 0)

    async def schedule_job_executions(
        self, query: ScheduleJobExecutionQuery
    ) -> list[models.ScheduleJobExecution]:
        if query.job_ids is not None and not query.job_ids:
            return []
        where: list[str] = []
        params: dict[str, Any] = {}
        if query.job_ids is not None:
            where.append("job_id IN :job_ids")
            params["job_ids"] = list(query.job_ids)
        if query.project_id != "":
            where.append("project_id = :project_id")
            params["project_id"] = query.project_id
        if query.status != "":
            where.append("status = :status")
            params["status"] = query.status
        if query.trace_id != "":
            where.append("trace_id = :trace_id")
            params["trace_id"] = query.trace_id
        limit = query.limit
        if limit <= 0 or limit > 500:
            limit = 100
        sql = "SELECT payload FROM schedule_job_executions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_at DESC, id DESC LIMIT :limit"
        statement = text(sql)
        if "job_ids" in params:
            statement = statement.bindparams(bindparam("job_ids", expanding=True))
        try:
            async with self.engine.connect() as conn:
                rows = list(
                    (
                        await conn.execute(statement, {**params, "limit": limit})
                    ).mappings()
                )
        except Exception:
            return []
        out: list[models.ScheduleJobExecution] = []
        for row in rows:
            execution = _load_payload(
                row_get(row, "payload"), models.ScheduleJobExecution
            )
            if execution is not None:
                out.append(execution)
        return out

    async def fail_running_schedule_job_executions(
        self, cutoff: dt.datetime, reason: str
    ) -> None:
        """Mark executions left running by a stopped process as failed."""
        cutoff = cutoff if cutoff.tzinfo is not None else cutoff.replace(tzinfo=dt.UTC)
        cutoff = cutoff.astimezone(dt.UTC).replace(tzinfo=None)
        async with self.engine.connect() as conn:
            rows = list(
                (
                    await conn.execute(
                        text(
                            "SELECT payload FROM schedule_job_executions "
                            "WHERE status = :running AND started_at < :cutoff"
                        ),
                        {"running": "running", "cutoff": time_ptr(cutoff)},
                    )
                ).mappings()
            )
        for row in rows:
            execution = _load_payload(
                row_get(row, "payload"), models.ScheduleJobExecution
            )
            if execution is None:
                continue
            execution.status = "failed"
            if execution.error == "":
                execution.error = reason
            execution.finished_at = cutoff
            if not _is_zero_time(execution.started_at):
                started = execution.started_at
                if started.tzinfo is not None:
                    started = started.astimezone(dt.UTC).replace(tzinfo=None)
                execution.duration_ms = int((cutoff - started).total_seconds() * 1000)
            await self.put_schedule_job_execution(execution)


__all__ = [
    "ERR_SCHEDULE_JOB_CHANGED",
    "MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB",
    "SCHEDULE_EXECUTION_STATS_RETENTION",
    "ScheduleJobExecutionPageQuery",
    "ScheduleJobExecutionQuery",
    "ScheduleJobsMixin",
    "payload_verbatim_parts",
]