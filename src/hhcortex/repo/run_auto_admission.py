"""Elastic project queues and FIFO promotion.

Queue evaluation happens without
admission locks; only the promotion transaction locks one machine bucket.
"""

from __future__ import annotations

import copy
import datetime as dt
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection

from hhcortex.domain import constants, models
from hhcortex.domain import runner as runner_rules

from ._db import json_text, time_ptr, utc_now
from ._rows import row_int, row_str, row_time
from .run_admission import (
    PROJECT_AUTO_BUCKET_PREFIX,
    RUNNER_BUCKET_PREFIX,
    PlatformAdmissionBucketKey,
    admission_buckets,
    admission_transaction,
    append_admission_run_event,
    canonical_admission_bucket_key,
    mark_run_queued,
    queued_message,
    run_admission_bucket_key,
    runner_admission_bucket_key,
    unbound_project_auto_run,
)

AUTO_QUEUE_PAGE_SIZE = 20


@dataclass
class AutoAssignPlan:
    execution_context: models.TelemetryContext = field(
        default_factory=models.TelemetryContext
    )
    executor_defaults: dict[str, models.AssistantDefaults] = field(default_factory=dict)
    event_message: str = ""


# An evaluator checks execution compatibility without holding admission locks.
# A ``None`` runner denotes the platform bucket.
AutoRunEvaluator = Callable[
    [models.Run, str, models.Runner | None],
    "tuple[AutoAssignPlan, bool] | Awaitable[tuple[AutoAssignPlan, bool]]",
]
ReachabilityCheck = Callable[[models.Run, dt.datetime], "str | Awaitable[str]"]


@dataclass
class AutoAssignEvaluator:
    evaluate_auto_run: AutoRunEvaluator | None = None
    check_auto_run_reachable: ReachabilityCheck | None = None
    on_auto_run_failed: Callable[[str], Any] | None = None


@dataclass
class _QueuedAutoPlan:
    run: models.Run
    plan: AutoAssignPlan


@dataclass
class _QueuedAutoPlans:
    by_id: dict[str, _QueuedAutoPlan] = field(default_factory=dict)
    next_row: Mapping[str, Any] | None = None


def valid_project_auto_run(run: models.Run) -> bool:
    from .runs import is_top_level_sop

    context = run.execution_context
    return (
        is_top_level_sop(run)
        and (context.project_id or "") != ""
        and (context.workspace_run_id or "") == ""
        and not context.execution_pinned
        and context.execution_pool == constants.ExecutionPoolProjectAuto
    )


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


def _split_prefix(key: str, prefix: str) -> tuple[str, bool]:
    if key.startswith(prefix):
        return key[len(prefix) :], True
    return key, False


class RunAutoAdmissionMixin:
    """Elastic queue helpers of ``RunsRepo``."""

    async def try_admit_run_on_candidate(self, run: models.Run, key: str) -> bool:
        # Work on a copy of the run; the caller's copy must not change.
        run = copy.deepcopy(run)
        runner_id, shared = _split_prefix(key, RUNNER_BUCKET_PREFIX)
        run.concurrency_exempt = shared
        if (
            not valid_project_auto_run(run)
            or unbound_project_auto_run(run)
            or key != run_admission_bucket_key(run)
        ):
            raise ValueError(f"invalid project auto-assignment target {key!r}")
        admitted = False
        async with admission_transaction(
            self.engine, key, read_committed=self._is_mysql()
        ) as conn:
            await self._lock_admission_gate(conn, key)
            runner: models.Runner | None = None
            message = "已自动分配至" + constants.PlatformRunnerName
            if shared:
                runner = await self._lock_online_runner(conn, runner_id)
                if runner is None:
                    return False
                message = "已自动分配至执行机器 " + (runner.name or runner.id)
            allowed = await self.runners.can_assign_project_run(
                conn, run.execution_context, runner
            )
            if not allowed:
                return False
            scope = self._scope(conn)
            limit = await scope.limit(key)
            if limit > 0 and await scope.would_queue(key, "", limit):
                return False
            run.status, run.admission_state = "running", "held"
            run.updated_at = utc_now()
            run.revision += 1
            await self._persist_run(conn, run, None)
            await append_admission_run_event(
                conn,
                run.id,
                "execution.bound",
                message,
                run.updated_at,
                is_mysql=self._is_mysql(),
            )
            admitted = True
        return admitted

    async def enqueue_project_auto_run(self, run: models.Run) -> None:
        run = copy.deepcopy(run)
        if not valid_project_auto_run(run) or not unbound_project_auto_run(run):
            raise ValueError("invalid unbound project auto-assignment run")
        now = utc_now()
        mark_run_queued(run, now)
        run.concurrency_exempt = False
        run.generation = 0
        run.updated_at = now
        run.revision += 1
        if run.created_at is None:
            run.created_at = now
        async with admission_transaction(
            self.engine, run_admission_bucket_key(run), read_committed=self._is_mysql()
        ) as conn:
            await self._persist_run(conn, run, None)
            await append_admission_run_event(
                conn,
                run.id,
                "run.queued",
                queued_message(run_admission_bucket_key(run)),
                now,
                is_mysql=self._is_mysql(),
            )

    async def _lock_online_runner(
        self, conn: AsyncConnection, runner_id: str
    ) -> models.Runner | None:
        from .runners import runner_from_row

        row = await self.runners._lock_runner(conn, runner_id)
        if row is None:
            return None
        runner = runner_from_row(row)
        if runner_rules.runner_default_selection_blocker(runner) != "":
            return None
        return runner

    async def promote_queued_runs(self) -> list[str]:
        return await self.promote_queued_runs_with_auto(None)

    async def promote_queued_runs_with_auto(
        self, evaluator: AutoAssignEvaluator | None = None
    ) -> list[str]:
        """Promote the FIFO head of every bucket; elastic queues need an evaluator."""
        async with self.engine.connect() as conn:
            raw = (
                await conn.execute(
                    text(
                        "SELECT DISTINCT quota_bucket FROM runs WHERE status = 'queued'"
                    )
                )
            ).all()
        targets: dict[str, list[str]] = {}
        elastic: list[str] = []
        for row in raw:
            key = row[0]
            if key is None or str(key) == "":
                continue
            key = str(key)
            if key.startswith(PROJECT_AUTO_BUCKET_PREFIX):
                elastic.append(key)
                continue
            targets[canonical_admission_bucket_key(key)] = []
        available: dict[str, models.Runner] = {}
        if elastic and evaluator is not None and evaluator.evaluate_auto_run is not None:
            targets[PlatformAdmissionBucketKey] = elastic
            for runner in await self.runners.runners():
                if (
                    runner.owner_user_id <= 0
                    or runner.status != constants.RunnerStatusOnline
                ):
                    continue
                key = runner_admission_bucket_key(runner.id)
                for project_id in runner.shared_project_ids or []:
                    queue = PROJECT_AUTO_BUCKET_PREFIX + project_id
                    if queue in elastic:
                        targets.setdefault(key, []).append(queue)
                        available[key] = runner
        promoted: list[str] = []
        errors: list[Exception] = []
        for key in sorted(targets):
            plans = await self._plan_auto_runs(
                targets[key], key, available.get(key), evaluator
            )
            try:
                promoted.extend(await self._promote_bucket(key, plans))
            except Exception as promote_err:
                errors.append(_wrap_error(f"promote {key}: {promote_err}", promote_err))
        if evaluator is not None and evaluator.check_auto_run_reachable is not None:
            errors.extend(await self._fail_unreachable_auto_runs(elastic, evaluator))
        if errors:
            raise _joined(errors)
        return promoted

    async def _visit_queued_auto_runs(
        self,
        keys: Sequence[str],
        visit: Callable[[Mapping[str, Any]], Awaitable[bool]],
    ) -> None:
        """Walk a FIFO page at a time until the visitor asks to stop."""
        if not keys:
            return
        last: Mapping[str, Any] | None = None
        while True:
            statement = (
                "SELECT * FROM runs WHERE status = 'queued' AND quota_bucket IN :keys"
            )
            params: dict[str, Any] = {"keys": list(keys)}
            if last is not None:
                statement += (
                    " AND (queue_entered_at, created_at, id) > "
                    "(:last_q, :last_c, :last_id)"
                )
                params["last_q"] = time_ptr(row_time(last, "queue_entered_at"))
                params["last_c"] = time_ptr(row_time(last, "created_at"))
                params["last_id"] = row_str(last, "id")
            statement += " ORDER BY queue_entered_at, created_at, id LIMIT :limit"
            params["limit"] = AUTO_QUEUE_PAGE_SIZE
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(statement).bindparams(bindparam("keys", expanding=True)),
                        params,
                    )
                ).mappings().all()
            for row in rows:
                if not await visit(row):
                    return
                last = row
            if len(rows) < AUTO_QUEUE_PAGE_SIZE:
                return

    async def _plan_auto_runs(
        self,
        keys: Sequence[str],
        target: str,
        runner: models.Runner | None,
        evaluator: AutoAssignEvaluator | None,
    ) -> _QueuedAutoPlans:
        from .runs import run_from_row

        plans = _QueuedAutoPlans()
        if not keys or evaluator is None or evaluator.evaluate_auto_run is None:
            return plans

        async def visit(row: Mapping[str, Any]) -> bool:
            run = run_from_row(row)
            # Pass the run by value to the evaluator so a plan may mutate its own copy
            # without disturbing the queued snapshot.
            snapshot = copy.deepcopy(run)
            plan, compatible = await _maybe_await(
                evaluator.evaluate_auto_run(run, target, runner)  # type: ignore[misc]
            )
            if compatible:
                if len(plans.by_id) == AUTO_QUEUE_PAGE_SIZE:
                    # A newer fixed run must wait for the first compatible run
                    # beyond the evaluated batch, even if this machine is unlimited.
                    plans.next_row = row
                    return False
                plans.by_id[run.id] = _QueuedAutoPlan(
                    run=snapshot, plan=copy.deepcopy(plan)
                )
            return True

        await self._visit_queued_auto_runs(keys, visit)
        return plans

    async def _promote_bucket(self, key: str, plans: _QueuedAutoPlans) -> list[str]:
        promoted: list[str] = []
        async with admission_transaction(
            self.engine, key, read_committed=self._is_mysql()
        ) as conn:
            await self._lock_admission_gate(conn, key)
            scope = self._scope(conn)
            limit = await scope.limit(key)
            occupied = 0
            if limit > 0:
                occupied = await scope.occupied(key, "")
                if occupied >= limit:
                    return promoted
            runner: models.Runner | None = None
            runner_id, shared = _split_prefix(key, RUNNER_BUCKET_PREFIX)
            if shared and plans.by_id:
                runner = await self._lock_online_runner(conn, runner_id)
                if runner is None:
                    plans = _QueuedAutoPlans()
            buckets, args = admission_buckets([key])
            params: dict[str, Any] = dict(args)
            binds = [bindparam("bucket_keys", expanding=True)]
            if plans.by_id:
                buckets = (
                    "("
                    + buckets
                    + " OR (quota_bucket LIKE :auto_prefix AND id IN :plan_ids))"
                )
                params["auto_prefix"] = PROJECT_AUTO_BUCKET_PREFIX + "%"
                params["plan_ids"] = list(plans.by_id)
                binds.append(bindparam("plan_ids", expanding=True))
            statement = (
                "SELECT id, quota_bucket, revision FROM runs WHERE "
                + buckets
                + " AND status = 'queued'"
            )
            if plans.next_row is not None:
                statement += (
                    " AND (queue_entered_at IS NULL OR queue_entered_at < :next_q "
                    "OR (queue_entered_at = :next_q AND created_at IS NULL) "
                    "OR (queue_entered_at, created_at, id) < (:next_q, :next_c, :next_id))"
                )
                params["next_q"] = time_ptr(row_time(plans.next_row, "queue_entered_at"))
                params["next_c"] = time_ptr(row_time(plans.next_row, "created_at"))
                params["next_id"] = row_str(plans.next_row, "id")
            statement += " ORDER BY queue_entered_at, created_at, id"
            queued = (
                await conn.execute(text(statement).bindparams(*binds), params)
            ).mappings().all()
            for row in queued:
                if limit > 0 and occupied >= limit:
                    break
                claimed = await self._promote_queued_run(
                    conn, row, key, runner, plans.by_id.get(row_str(row, "id"))
                )
                if claimed:
                    occupied += 1
                    promoted.append(row_str(row, "id"))
        return promoted

    async def _promote_queued_run(
        self,
        conn: AsyncConnection,
        row: Mapping[str, Any],
        key: str,
        runner: models.Runner | None,
        candidate: _QueuedAutoPlan | None,
    ) -> bool:
        now = utc_now()
        bucket = row_str(row, "quota_bucket")
        conditions = "id = :id AND status = 'queued' AND quota_bucket = :bucket"
        params: dict[str, Any] = {
            "id": row_str(row, "id"),
            "bucket": bucket,
            "status": "running",
            "admission_state": "held",
            "quota_bucket": key,
            "now": time_ptr(now),
            "cancel_requested": False,
            "pause_requested": False,
            "owner_instance_id": "",
            "lease_until": None,
        }
        assignments = [
            "status = :status",
            "admission_state = :admission_state",
            "quota_bucket = :quota_bucket",
            "revision = revision + 1",
            "updated_at = :now",
            "cancel_requested = :cancel_requested",
            "pause_requested = :pause_requested",
            "owner_instance_id = :owner_instance_id",
            "lease_until = :lease_until",
        ]
        automatic = bucket.startswith(PROJECT_AUTO_BUCKET_PREFIX)
        if automatic:
            if candidate is None:
                return False
            if row_int(row, "revision") != candidate.run.revision or (
                bucket != run_admission_bucket_key(candidate.run)
            ):
                return False
            bound = copy.deepcopy(candidate.run)
            bound.execution_context = copy.deepcopy(candidate.plan.execution_context)
            bound.concurrency_exempt = key != PlatformAdmissionBucketKey
            if (
                not valid_project_auto_run(bound)
                or unbound_project_auto_run(bound)
                or run_admission_bucket_key(bound) != key
                or bound.execution_context.project_id
                != candidate.run.execution_context.project_id
                or bound.execution_context.responsible_user_id
                != candidate.run.execution_context.responsible_user_id
            ):
                raise ValueError(
                    f"invalid project auto-assignment plan for run {row_str(row, 'id')}"
                )
            allowed = await self.runners.can_assign_project_run(
                conn, bound.execution_context, runner
            )
            if not allowed:
                return False
            snapshot = copy.deepcopy(candidate.run.workflow_snapshot)
            snapshot.executor_defaults = copy.deepcopy(candidate.plan.executor_defaults)
            assignments.append("quota_exempt = :quota_exempt")
            assignments.append("execution_context = :execution_context")
            assignments.append("snapshot = :snapshot")
            params["quota_exempt"] = key != PlatformAdmissionBucketKey
            params["execution_context"] = json_text(candidate.plan.execution_context)
            params["snapshot"] = json_text(snapshot)
            conditions += " AND revision = :revision"
            params["revision"] = row_int(row, "revision")
        result = await conn.execute(
            text(f"UPDATE runs SET {', '.join(assignments)} WHERE {conditions}"),
            params,
        )
        if (result.rowcount or 0) == 0:
            return False
        if automatic and candidate is not None:
            await append_admission_run_event(
                conn,
                row_str(row, "id"),
                "execution.bound",
                candidate.plan.event_message,
                now,
                is_mysql=self._is_mysql(),
            )
        await append_admission_run_event(
            conn,
            row_str(row, "id"),
            "run.started",
            "获得运行名额，开始执行",
            now,
            is_mysql=self._is_mysql(),
        )
        return True

    async def _fail_unreachable_auto_runs(
        self, keys: Sequence[str], evaluator: AutoAssignEvaluator
    ) -> list[Exception]:
        from .runs import run_from_row

        errors: list[Exception] = []
        now = utc_now()

        async def visit(row: Mapping[str, Any]) -> bool:
            reason = await _maybe_await(
                evaluator.check_auto_run_reachable(  # type: ignore[misc]
                    run_from_row(row), now
                )
            )
            if reason == "":
                return True
            failed = False
            try:
                async with self.engine.begin() as conn:
                    result = await conn.execute(
                        text(
                            "UPDATE runs SET status = 'failed', "
                            "admission_state = 'unstarted', revision = revision + 1, "
                            "updated_at = :now WHERE id = :id AND status = 'queued' "
                            "AND quota_bucket = :bucket AND revision = :revision"
                        ),
                        {
                            "id": row_str(row, "id"),
                            "bucket": row_str(row, "quota_bucket"),
                            "revision": row_int(row, "revision"),
                            "now": time_ptr(now),
                        },
                    )
                    if (result.rowcount or 0) == 0:
                        return True
                    failed = True
                    await append_admission_run_event(
                        conn,
                        row_str(row, "id"),
                        constants.RunEventFailed,
                        reason,
                        now,
                        is_mysql=self._is_mysql(),
                    )
            except Exception as err:
                errors.append(err)
                return True
            if failed and evaluator.on_auto_run_failed is not None:
                await _maybe_await(evaluator.on_auto_run_failed(row_str(row, "id")))
            return True

        await self._visit_queued_auto_runs(keys, visit)
        return errors


def _joined(errors: list[Exception]) -> Exception:
    if len(errors) == 1:
        return errors[0]
    return ExceptionGroup("promotion failed", errors)


def _wrap_error(message: str, err: BaseException) -> ValueError:
    """Keep the wrapped cause so error-number checks still see the driver error."""
    wrapped = ValueError(message)
    wrapped.__cause__ = err
    return wrapped


__all__ = [
    "AUTO_QUEUE_PAGE_SIZE",
    "AutoAssignEvaluator",
    "AutoAssignPlan",
    "RunAutoAdmissionMixin",
    "valid_project_auto_run",
]