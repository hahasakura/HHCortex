"""Run headers, reads, writes, leases, metrics.

The run header and its append-only children stay in one entity. Admission decisions live in ``run_admission`` and the remaining run helpers (conversation workspaces, SOP detection, artifact blobs, evals, issue assets) live in ``runs_extra``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import observability
from hhcortex.domain import analytics, constants, models, project, run_timing
from hhcortex.domain import run as run_rules
from hhcortex.domain import run_eval as run_eval_rules

from ._db import (
    as_datetime,
    execution_context_json_text,
    json_text,
    payload_json_text,
    payload_value,
    time_ptr,
    upsert,
    upsert_columns,
    utc_now,
)
from ._rows import (
    decode_list,
    decode_struct,
    row_bool,
    row_get,
    row_int,
    row_str,
    row_time,
)
from .errors import (
    RunDecisionStaleError,
    RunLeaseHeldError,
    RunLeaseLostError,
    RunWorkspaceBoundError,
)
from .run_admission import RunAdmissionMixin
from .run_auto_admission import RunAutoAdmissionMixin
from .runs_extra import RunsExtrasMixin
from .workspace_checkpoints import WorkspaceCheckpointMixin

RunColumns = (
    "kind, id, workflow_id, status, quota_bucket, quota_project_id, "
    "quota_parent_run_id, quota_exempt, admission_state, queue_entered_at, "
    "revision, input, human_context, cancel_requested, pause_requested, "
    "sandbox_id, repositories, repository, snapshot, execution_context, "
    "usage_json, tool_calls, telemetry_sequence, log_sequence, "
    "owner_instance_id, lease_until, execution_generation, workspace_host, "
    "workspace_root, workspace_editor_id, workspace_edit_until, "
    "workspace_cleaned_at, workspace_cleanup_not_before, created_at, updated_at"
)

DEFAULT_LOG_PAGE_SIZE = 100
MAX_LOG_PAGE_SIZE = 200
MAX_LOG_DUMP = 20000
BATCH_SIZE = 500


# ---------------------------------------------------------------------------
# Row mapping


_row_get = row_get
_row_str = row_str
_row_int = row_int
_row_bool = row_bool
_row_time = row_time
_decode_struct = decode_struct
_decode_list = decode_list


def repositories_json_value(repositories: list[models.RepositoryContext]) -> str | None:
    """Empty collections write SQL NULL, matching master's repositoriesJSON."""
    if not repositories:
        return None
    return json_text(repositories)


def run_from_row(row: Mapping[str, Any]) -> models.Run:
    """Build a Run from a database row."""
    run = models.Run(
        id=_row_str(row, "id"),
        kind=_row_str(row, "kind"),
        workflow_id=_row_str(row, "workflow_id"),
        status=_row_str(row, "status"),
        revision=_row_int(row, "revision"),
        input=_row_str(row, "input"),
        tool_calls=_row_int(row, "tool_calls"),
        telemetry_sequence=_row_int(row, "telemetry_sequence"),
        log_sequence=_row_int(row, "log_sequence"),
        owner_instance_id=_row_str(row, "owner_instance_id"),
        generation=_row_int(row, "execution_generation"),
        workspace_host=_row_str(row, "workspace_host"),
        workspace_root=_row_str(row, "workspace_root"),
        workspace_editor_id=_row_int(row, "workspace_editor_id"),
        human_context=_row_str(row, "human_context"),
        cancel_requested=_row_bool(row, "cancel_requested"),
        pause_requested=_row_bool(row, "pause_requested"),
        sandbox_id=_row_str(row, "sandbox_id"),
        admission_state=_row_str(row, "admission_state"),
        concurrency_exempt=_row_bool(row, "quota_exempt"),
        queue_entered_at=_row_time(row, "queue_entered_at"),
        created_at=_row_time(row, "created_at"),
        updated_at=_row_time(row, "updated_at"),
        lease_until=_row_time(row, "lease_until"),
        workspace_edit_until=_row_time(row, "workspace_edit_until"),
        workspace_cleaned_at=_row_time(row, "workspace_cleaned_at"),
        workspace_cleanup_not_before=_row_time(row, "workspace_cleanup_not_before"),
    )
    run.repository = _decode_struct(row, "repository", models.RepositoryContext)
    run.repositories = _decode_list(row, "repositories", models.RepositoryContext)
    run.workflow_snapshot = _decode_struct(row, "snapshot", models.WorkflowDefinition)
    run.execution_context = _decode_struct(
        row, "execution_context", models.TelemetryContext
    )
    run.usage = _decode_struct(row, "usage_json", models.TokenUsage)
    return run


def run_row_values(run: models.Run) -> dict[str, Any]:
    """Build the run row values for persistence."""
    from .run_admission import run_admission_bucket_key

    return {
        "id": run.id,
        "kind": run.kind,
        "workflow_id": run.workflow_id,
        "status": run.status,
        "revision": run.revision,
        "input": run.input,
        "human_context": run.human_context,
        "quota_project_id": (run.execution_context.project_id or "").strip(),
        "quota_parent_run_id": (run.execution_context.parent_run_id or "").strip(),
        "quota_exempt": run.concurrency_exempt,
        "admission_state": run.admission_state,
        "queue_entered_at": time_ptr(run.queue_entered_at),
        "quota_bucket": run_admission_bucket_key(run),
        "cancel_requested": run.cancel_requested,
        "pause_requested": run.pause_requested,
        "sandbox_id": run.sandbox_id,
        "repository": json_text(run.repository),
        "repositories": repositories_json_value(run.repositories),
        "snapshot": json_text(run.workflow_snapshot),
        "execution_context": json_text(run.execution_context),
        "usage_json": json_text(run.usage),
        "tool_calls": run.tool_calls,
        "telemetry_sequence": run.telemetry_sequence,
        "log_sequence": run.log_sequence,
        "owner_instance_id": run.owner_instance_id,
        "lease_until": time_ptr(run.lease_until),
        "execution_generation": run.generation,
        "workspace_host": run.workspace_host,
        "workspace_root": run.workspace_root,
        "workspace_cleaned_at": time_ptr(run.workspace_cleaned_at),
        "workspace_cleanup_not_before": time_ptr(run.workspace_cleanup_not_before),
        "workspace_editor_id": run.workspace_editor_id,
        "workspace_edit_until": time_ptr(run.workspace_edit_until),
        "created_at": time_ptr(run.created_at),
        "updated_at": time_ptr(run.updated_at),
    }


def artifact_from_row(row: Mapping[str, Any], with_content: bool) -> models.Artifact:
    art = models.Artifact(
        id=_row_str(row, "id"),
        run_id=_row_str(row, "run_id"),
        node_id=_row_str(row, "node_id"),
        attempt=_row_int(row, "attempt"),
        name=_row_str(row, "name"),
        path=_row_str(row, "path"),
        media_type=_row_str(row, "media_type"),
        size=_row_int(row, "size_bytes"),
        sha256=_row_str(row, "sha256"),
        repository_dir=_row_str(row, "repository_dir"),
        blob_id=_row_str(row, "blob_id"),
        created_at=_row_time(row, "created_at"),
    )
    if with_content:
        content = _row_get(row, "content")
        if content is None:
            art.content = ""
        elif isinstance(content, bytes | bytearray | memoryview):
            art.content = bytes(content).decode("utf-8", "replace")
        else:
            art.content = str(content)
    return art


def clip_utf8_column(value: str, max_bytes: int) -> str:
    data = value.encode("utf-8")
    if len(data) <= max_bytes:
        return value
    cut = max_bytes
    while cut > 0 and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return data[:cut].decode("utf-8", "strict")


def normalize_artifact_id(
    artifact_id: str, run_id: str, node_id: str, attempt: int, name: str
) -> str:
    artifact_id = (artifact_id or "").strip()
    if not artifact_id:
        artifact_id = f"{run_id}-{node_id}-{attempt}-{name}"
    if len(artifact_id) <= 64:
        return artifact_id
    digest = hashlib.sha256(artifact_id.encode()).hexdigest()
    return "art-" + digest[:40]


def run_artifact_count(run: models.Run) -> int:
    return run.artifact_count if run.artifact_count > 0 else len(run.artifacts)


def run_ended_at(run: models.Run, now: dt.datetime) -> dt.datetime:
    if run.status not in ("succeeded", "failed", "cancelled"):
        return now
    end: dt.datetime | None = None
    for node in (run.nodes or {}).values():
        if node is None or node.finished_at is None:
            continue
        if end is None or node.finished_at > end:
            end = node.finished_at
    if end is None:
        end = run.updated_at
    return end or now


def run_duration(run: models.Run, now: dt.datetime) -> int:
    end = run_ended_at(run, now)
    if run.created_at is None or end < run.created_at:
        return 0
    return int((end - run.created_at).total_seconds() * 1000)


def run_execution_duration(run: models.Run) -> int:
    if run.timing is not None:
        return run.timing.execution_ms
    total = 0
    for node in (run.nodes or {}).values():
        if node is None or node.started_at is None or node.finished_at is None:
            continue
        elapsed = int((node.finished_at - node.started_at).total_seconds() * 1000)
        if elapsed <= 0:
            continue
        total += elapsed
    return total


def run_active_duration(run: models.Run, now: dt.datetime) -> int:
    wall_start, wall_end = run.created_at, run_ended_at(run, now)
    if wall_start is None or wall_end <= wall_start:
        return 0
    intervals: list[tuple[dt.datetime, dt.datetime]] = []
    for node in (run.nodes or {}).values():
        if (
            node is None
            or node.started_at is None
            or node.finished_at is None
            or node.finished_at <= node.started_at
        ):
            continue
        start, end = node.started_at, node.finished_at
        start = max(start, wall_start)
        end = min(end, wall_end)
        if end > start:
            intervals.append((start, end))
    if not intervals:
        return 0
    intervals.sort(key=lambda item: item[0])
    current_start, current_end = intervals[0]
    total = dt.timedelta()
    for start, end in intervals[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
            continue
        total += current_end - current_start
        current_start, current_end = start, end
    total += current_end - current_start
    return int(total.total_seconds() * 1000)


def run_wait_duration(run: models.Run, now: dt.datetime) -> int:
    if run.timing is not None:
        return run.timing.waiting_ms
    wait = run_duration(run, now) - run_active_duration(run, now)
    return max(wait, 0)


def is_top_level_sop(run: models.Run) -> bool:
    """Check whether a run is a top-level SOP run."""
    return (
        (run.execution_context.parent_run_id or "") == ""
        and not run_rules.run_is_workspace(run)
        and run.workflow_id != constants.FreeCollaborationWorkflowID
    )


def summarize_node(
    node: models.NodeRun, node_id: str, status: str, attempt: int
) -> models.NodeRun:
    return models.NodeRun(
        node_id=node_id,
        status=status,
        attempt=attempt,
        rework_count=node.rework_count,
        provider=node.provider,
        model=node.model,
        recovery_state=node.recovery_state,
        child_run_id=node.child_run_id,
        usage=node.usage,
        tool_calls=node.tool_calls,
        started_at=node.started_at,
        finished_at=node.finished_at,
        error=node.error[:160],
    )


@dataclass
class LogPage:
    logs: list[models.LogRecord] = field(default_factory=list)
    sequence: int = 0
    next_after: int = 0
    next_before: int = 0
    has_more: bool = False

    def to_wire(self) -> dict[str, Any]:
        return {
            "logs": [item.to_wire() for item in self.logs],
            "sequence": self.sequence,
            "nextAfter": self.next_after,
            "nextBefore": self.next_before,
            "hasMore": self.has_more,
        }


@dataclass
class TelemetryPage:
    events: list[models.TelemetryEvent] = field(default_factory=list)
    sequence: int = 0
    next_after: int = 0
    next_before: int = 0
    has_more: bool = False

    def to_wire(self) -> dict[str, Any]:
        return {
            "events": [item.to_wire() for item in self.events],
            "sequence": self.sequence,
            "nextAfter": self.next_after,
            "nextBefore": self.next_before,
            "hasMore": self.has_more,
        }


def clamp_page_limit(limit: int) -> int:
    if limit <= 0:
        return DEFAULT_LOG_PAGE_SIZE
    if limit > MAX_LOG_PAGE_SIZE:
        return MAX_LOG_PAGE_SIZE
    return limit


class RunsRepo(
    RunAdmissionMixin,
    RunAutoAdmissionMixin,
    RunsExtrasMixin,
    WorkspaceCheckpointMixin,
):
    """Run repository: run headers, children, leases, metrics and pages."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        projects: object | None = None,
        issues: object | None = None,
        catalog: object | None = None,
        runners: object | None = None,
        notifications: object | None = None,
        workspace_checkpoints: object | None = None,
        assistant: object | None = None,
    ) -> None:
        self.engine = engine
        self.projects = projects
        self.issues = issues
        self.catalog = catalog
        self.runners = runners
        self.notifications = notifications
        self.workspace_checkpoints = workspace_checkpoints
        self.assistant = assistant

    # --- dialect helpers ----------------------------------------------------

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    def _project_expr(self) -> str:
        return execution_context_json_text("projectId", is_mysql=self._is_mysql())

    def _issue_expr(self) -> str:
        return execution_context_json_text("issueId", is_mysql=self._is_mysql())

    def _workspace_run_expr(self) -> str:
        return execution_context_json_text("workspaceRunId", is_mysql=self._is_mysql())

    def _parent_run_expr(self) -> str:
        return execution_context_json_text("parentRunId", is_mysql=self._is_mysql())

    async def _take_run(self, conn: Any, run_id: str) -> Mapping[str, Any] | None:
        return (
            await conn.execute(
                text(f"SELECT {RunColumns} FROM runs WHERE id = :id"), {"id": run_id}
            )
        ).mappings().first()

    async def _take_run_for_update(
        self, conn: Any, run_id: str
    ) -> Mapping[str, Any] | None:
        return (
            await conn.execute(
                text(f"SELECT {RunColumns} FROM runs WHERE id = :id{self._lock()}"),
                {"id": run_id},
            )
        ).mappings().first()

    # --- reads --------------------------------------------------------------

    async def runs(self) -> list[models.Run]:
        out: list[models.Run] = []
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(f"SELECT {RunColumns} FROM runs"))).mappings()
            for row in rows:
                run = run_from_row(row)
                try:
                    await self._load_run_nodes(conn, run)
                    await self._load_artifact_meta(conn, run)
                except Exception:
                    continue
                out.append(run)
        out.sort(
            key=lambda run: run.created_at or dt.datetime.min,
            reverse=True,
        )
        return out

    async def run_summaries(self) -> list[models.Run] | None:
        return await self.run_summaries_for(models.AnalyticsFilter(), "")

    async def run_summaries_for(
        self, filter: models.AnalyticsFilter, issue_id: str
    ) -> list[models.Run] | None:
        runs, _, _ = await self._run_summaries_for(
            filter, issue_id, with_events=False
        )
        return runs

    async def run_summaries_with_events_for(
        self, filter: models.AnalyticsFilter, issue_id: str
    ) -> tuple[list[models.Run] | None, dict[str, list[models.RunEvent]] | None]:
        runs, events, _ = await self._run_summaries_for(
            filter, issue_id, with_events=True
        )
        return runs, events

    async def _run_summaries_for(
        self,
        filter: models.AnalyticsFilter,
        issue_id: str,
        *,
        with_events: bool = True,
    ) -> tuple[list[models.Run] | None, dict[str, list[models.RunEvent]] | None, None]:
        if (
            filter.project_ids is not None
            and len(filter.project_ids) == 0
            and filter.personal_owner_id <= 0
        ):
            return [], None, None

        is_mysql = self._is_mysql()
        where: list[str] = []
        params: dict[str, Any] = {}
        if filter.project_ids is not None:
            expr = self._project_expr()
            if len(filter.project_ids) == 0:
                where.append(f"({expr} IS NULL OR {expr} = '')")
            else:
                names: list[str] = []
                for index, value in enumerate(filter.project_ids):
                    key = f"pid{index}"
                    params[key] = value
                    names.append(f":{key}")
                where.append(
                    f"({expr} IN ({', '.join(names)}) OR {expr} IS NULL OR {expr} = '')"
                )
        if filter.workflow_id:
            where.append("workflow_id = :workflow")
            params["workflow"] = filter.workflow_id
        project_id = (filter.project_id or "").strip()
        if project_id:
            expr = self._project_expr()
            where.append(f"({expr} = :project OR {expr} IS NULL OR {expr} = '')")
            params["project"] = project_id
        start = run_timing._utc(filter.from_)
        if start is not None:
            where.append("created_at >= :from_time")
            params["from_time"] = time_ptr(start)
        end = run_timing._utc(filter.to)
        if end is not None:
            where.append("(created_at <= :to_time OR created_at IS NULL)")
            params["to_time"] = time_ptr(end)
        if issue_id != "":
            expr = self._issue_expr()
            where.append(f"{expr} = :issue")
            params["issue"] = issue_id

        if is_mysql:
            snapshot_expr = (
                "JSON_OBJECT('id', JSON_UNQUOTE(JSON_EXTRACT(snapshot, '$.id')), "
                "'name', JSON_UNQUOTE(JSON_EXTRACT(snapshot, '$.name')), "
                "'collaborationMode', JSON_UNQUOTE(JSON_EXTRACT(snapshot, "
                "'$.collaborationMode')), 'status', JSON_UNQUOTE(JSON_EXTRACT(snapshot, "
                "'$.status')), 'version', JSON_EXTRACT(snapshot, '$.version'), "
                "'publishedRevision', JSON_EXTRACT(snapshot, '$.publishedRevision')) "
                "AS snapshot"
            )
        else:
            snapshot_expr = (
                "json_object('id', json_extract(snapshot, '$.id'), "
                "'name', json_extract(snapshot, '$.name'), "
                "'collaborationMode', json_extract(snapshot, '$.collaborationMode'), "
                "'status', json_extract(snapshot, '$.status'), "
                "'version', json_extract(snapshot, '$.version'), "
                "'publishedRevision', json_extract(snapshot, '$.publishedRevision')) "
                "AS snapshot"
            )

        columns = (
            "id, kind, workflow_id, status, admission_state, queue_entered_at, "
            "quota_exempt, cancel_requested, pause_requested, human_context, revision, "
            "SUBSTR(input, 1, 500) AS input, repository, repositories, "
            f"{snapshot_expr}, execution_context, usage_json, tool_calls, "
            "telemetry_sequence, log_sequence, owner_instance_id, lease_until, "
            "execution_generation, workspace_host, workspace_root, "
            "workspace_cleaned_at, created_at, updated_at"
        )
        statement = f"SELECT {columns} FROM runs"
        if where:
            statement += " WHERE " + " AND ".join(where)
        statement += " ORDER BY created_at DESC, id DESC"

        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(text(statement), params)
            ).mappings().all()

            candidates: list[models.Run] = []
            for row in rows:
                run = run_from_row(row)
                from hhcortex.domain.evolution import is_evolution_replay

                if is_evolution_replay(run.execution_context) and not (
                    filter.include_evolution_replays
                ):
                    continue
                if issue_id != "" and run.execution_context.issue_id != issue_id:
                    continue
                if filter.workflow_id and run.workflow_id != filter.workflow_id:
                    continue
                if not analytics.run_in_window(filter, run):
                    continue
                candidates.append(run)

            candidates = await self._filter_runs_by_project(
                conn, candidates, project_id
            )
            if filter.project_ids is not None or filter.personal_owner_id != 0:
                candidates = await self._filter_runs_by_scope(conn, candidates, filter)
            if (filter.user_id or "").strip():
                candidates = await self._filter_runs_by_responsible_user(
                    conn, candidates, filter.user_id
                )

            ids = [run.id for run in candidates]
            if not ids:
                return [], None, None

            nodes = await self._run_node_summaries(conn, ids)
            artifact_counts = await self._artifact_counts(conn, ids)
            timing_events: dict[str, list[models.RunEvent]] | None = None
            timing_rows: dict[str, list[tuple[dt.datetime, str, str]]] = {}
            if with_events:
                timing_events = await self._run_timing_events(conn, ids)
            else:
                # Timing only reads timestamp/node/type; skip building the
                # full RunEvent objects unless a caller asked for them.
                timing_rows = await self._run_timing_rows(conn, ids)
            await self._attach_waiting_approvers(conn, nodes)

        now = utc_now()
        out: list[models.Run] = []
        for run in candidates:
            merged = nodes.get(run.id) or {}
            run.nodes = dict(merged)
            run.artifact_count = artifact_counts.get(run.id, 0)
            if with_events and timing_events is not None:
                events = timing_events.get(run.id)
            else:
                events = timing_rows.get(run.id)
            run.timing = run_timing.compute_run_timing(
                run, events, now
            )
            out.append(run)
        out.sort(
            key=lambda item: (
                item.created_at or dt.datetime.min,
                item.id,
            ),
            reverse=True,
        )
        if not out:
            return None, None, None
        return out, timing_events, None

    async def run_statuses(self) -> dict[str, str]:
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text("SELECT id, status FROM runs"))).all()
        return {str(row[0]): str(row[1] or "") for row in rows}

    async def read_run_status(self, run_id: str) -> tuple[str, bool]:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT status FROM runs WHERE id = :id"), {"id": run_id}
                )
            ).first()
        if row is None:
            return "", False
        return str(row[0] or ""), True

    async def runs_with_active_nodes(self) -> dict[str, bool]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT DISTINCT run_id FROM run_nodes "
                        "WHERE status IN ('running', 'pending_input')"
                    )
                )
            ).all()
        return {str(row[0]): True for row in rows}

    async def run(self, run_id: str) -> models.Run | None:
        async with self.engine.connect() as conn:
            row = await self._take_run(conn, run_id)
            if row is None:
                return None
            run = run_from_row(row)
            try:
                await self._load_run_nodes(conn, run)
                await self._load_run_heavy(conn, run)
            except Exception:
                return None
        return run

    async def run_header(self, run_id: str) -> models.Run:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, kind, workflow_id, execution_context, "
                        "workspace_host, workspace_root, workspace_cleaned_at "
                        "FROM runs WHERE id = :id"
                    ),
                    {"id": run_id},
                )
            ).mappings().first()
        if row is None:
            return models.Run()
        return run_from_row(row)

    async def run_workflow_project_id(self, run_id: str) -> str:
        expr = "JSON_EXTRACT(snapshot, '$.projectId')"
        if self._is_mysql():
            expr = "JSON_UNQUOTE(" + expr + ")"
        async with self.engine.connect() as conn:
            value = (
                await conn.execute(
                    text(f"SELECT {expr} AS project_id FROM runs WHERE id = :id"),
                    {"id": run_id},
                )
            ).first()
        return (str(value[0]) if value is not None and value[0] is not None else "").strip()

    async def run_with_nodes(self, run_id: str) -> models.Run:
        async with self.engine.connect() as conn:
            row = await self._take_run(conn, run_id)
            if row is None:
                return models.Run()
            run = run_from_row(row)
            await self._load_run_nodes(conn, run)
        return run

    async def run_state(self, run_id: str) -> models.Run | None:
        return await self._run_state(run_id, with_artifact_contents=True)

    async def run_progress(self, run_id: str) -> models.Run | None:
        return await self._run_state(run_id, with_artifact_contents=False)

    async def _run_state(
        self, run_id: str, *, with_artifact_contents: bool
    ) -> models.Run | None:
        try:
            run = await self.run_with_nodes(run_id)
            if not run.id:
                return None
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT run_id, seq, event_id, node_id, type, message, "
                            "payload, ts FROM run_events WHERE run_id = :id ORDER BY seq"
                        ),
                        {"id": run.id},
                    )
                ).mappings()
                for row in rows:
                    raw = _row_get(row, "payload")
                    try:
                        run.events.append(
                            models.RunEvent.from_wire(payload_value(raw))
                        )
                    except (TypeError, ValueError, KeyError):
                        continue
                if with_artifact_contents:
                    await self._load_artifact_contents(conn, run)
                else:
                    await self._load_artifact_meta(conn, run)
        except Exception:
            return None
        return run

    async def run_view(self, run_id: str) -> models.Run | None:
        async with self.engine.connect() as conn:
            row = await self._take_run(conn, run_id)
            if row is None:
                return None
            run = run_from_row(row)
            try:
                await self._load_run_nodes(conn, run, view=True)
                await self._load_artifact_meta(conn, run)
            except Exception:
                return None
            run_rules.run_mark_stale_artifacts(run)
            events = await self._run_timing_events(conn, [run.id])
            run.timing = run_timing.compute_run_timing(
                run, events.get(run.id), utc_now()
            )
            if run.workflow_snapshot.collaboration_mode == "group":
                rows = (
                    await conn.execute(
                        text(
                            "SELECT payload FROM run_events WHERE run_id = :id "
                            "ORDER BY seq DESC LIMIT 80"
                        ),
                        {"id": run.id},
                    )
                ).all()
                for row_item in reversed(rows):
                    try:
                        run.events.append(
                            models.RunEvent.from_wire(payload_value(row_item[0]))
                        )
                    except (TypeError, ValueError, KeyError):
                        continue
            else:
                if run.workflow_snapshot.auto_select_sandbox:
                    await self._load_run_view_event(
                        conn, run, constants.RunEventSandboxSelected, "ASC"
                    )
                if run_rules.run_failed_before_auto_assignment(run):
                    await self._load_run_view_event(
                        conn, run, constants.RunEventFailed, "DESC"
                    )
                if run.status == "succeeded":
                    try:
                        await self._load_run_view_event(
                            conn, run, constants.RunEventUndeliveredChanges, "DESC"
                        )
                    except Exception:
                        pass
        return run

    async def _load_run_view_event(
        self, conn: Any, run: models.Run, kind: str, order: str
    ) -> None:
        row = (
            await conn.execute(
                text(
                    "SELECT payload FROM run_events WHERE run_id = :id AND type = :type "
                    f"ORDER BY seq {order} LIMIT 1"
                ),
                {"id": run.id, "type": kind},
            )
        ).first()
        if row is None:
            return
        try:
            run.events.append(models.RunEvent.from_wire(payload_value(row[0])))
        except (TypeError, ValueError, KeyError):
            return

    async def run_stream_view(self, run_id: str) -> models.Run | None:
        run = await self.run_view(run_id)
        if run is None:
            return None
        async with self.engine.connect() as conn:
            logs = (
                await conn.execute(
                    text(
                        "SELECT payload FROM run_logs WHERE run_id = :id "
                        "ORDER BY seq DESC LIMIT 80"
                    ),
                    {"id": run_id},
                )
            ).all()
            for row in reversed(logs):
                try:
                    run.logs.append(models.LogRecord.from_wire(payload_value(row[0])))
                except (TypeError, ValueError, KeyError):
                    continue
            events = (
                await conn.execute(
                    text(
                        "SELECT payload FROM run_telemetry WHERE run_id = :id "
                        "ORDER BY seq DESC LIMIT 80"
                    ),
                    {"id": run_id},
                )
            ).all()
            for row in reversed(events):
                try:
                    run.telemetry.append(
                        models.TelemetryEvent.from_wire(payload_value(row[0]))
                    )
                except (TypeError, ValueError, KeyError):
                    continue
        return run

    async def run_revisions(self, ids: list[str]) -> dict[str, int] | None:
        out: dict[str, int] = {}
        if not ids:
            return out
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT id, revision FROM runs WHERE id IN :ids").bindparams(
                            bindparam_ids(ids)
                        ),
                        {"ids": ids},
                    )
                ).all()
        except Exception:
            return None
        for row in rows:
            out[str(row[0])] = int(row[1] or 0)
        return out

    async def run_revision(self, run_id: str) -> tuple[int, bool]:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT revision FROM runs WHERE id = :id"), {"id": run_id}
                )
            ).first()
        if row is None:
            return 0, False
        return int(row[0] or 0), True

    async def superseded_issue_run_ids(
        self, issue_id: str, keep_run_id: str
    ) -> list[str] | None:
        issue_id = (issue_id or "").strip()
        if not issue_id:
            return None
        expr = self._issue_expr()
        statement = (
            f"SELECT id FROM runs WHERE {expr} = :issue "
            "AND status IN ('failed', 'cancelled') "
            "AND workspace_cleaned_at IS NULL"
        )
        params: dict[str, Any] = {"issue": issue_id}
        keep = (keep_run_id or "").strip()
        if keep:
            statement += " AND id <> :keep"
            params["keep"] = keep
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(statement), params)).all()
        except Exception:
            return None
        return [str(row[0]) for row in rows]

    async def live_sandbox_run_ids(self) -> list[str] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(self._live_sandbox_runs_sql()),
                        {"now": time_ptr(utc_now())},
                    )
                ).all()
        except Exception:
            return None
        return [str(row[0]) for row in rows]

    def _live_sandbox_runs_sql(self) -> str:
        lease = (
            "SELECT run_id FROM run_workspace_checkpoints "
            "WHERE lease_until > :now"
        )
        return (
            f"SELECT id FROM runs WHERE (workspace_cleaned_at IS NULL OR id IN ({lease}))"
        )

    async def _live_sandbox_runs(
        self, conn: Any, *, select: str = "id"
    ) -> list[Mapping[str, Any]]:
        statement = self._live_sandbox_runs_sql()
        statement = statement.replace("SELECT id FROM", f"SELECT {select} FROM", 1)
        return (
            await conn.execute(text(statement), {"now": time_ptr(utc_now())})
        ).mappings().all()

    async def live_sandbox_dockerfiles(self) -> list[models.DockerfileDefinition] | None:
        from sqlalchemy.exc import SQLAlchemyError

        if self._is_mysql():
            expr = "JSON_EXTRACT(snapshot, '$.sandboxSnapshot.dockerfile')"
        else:
            expr = "snapshot -> '$.sandboxSnapshot.dockerfile'"
        try:
            async with self.engine.connect() as conn:
                rows = await self._live_sandbox_runs(
                    conn, select=f"id, {expr} AS dockerfile"
                )
        except SQLAlchemyError:
            # A failed read must block image reclamation, not free the images.
            return None
        out: list[models.DockerfileDefinition] = []
        for row in rows:
            raw = _row_get(row, "dockerfile")
            if raw is None:
                continue
            try:
                dockerfile = models.SandboxDockerfile.from_wire(payload_value(raw))
            except (TypeError, ValueError, KeyError) as err:
                raise ValueError(
                    f"decode frozen Dockerfile for run {_row_str(row, 'id')!r}: {err}"
                ) from err
            if (dockerfile.content or "").strip():
                out.append(
                    models.DockerfileDefinition(
                        content=dockerfile.content, files=dockerfile.files
                    )
                )
        return out

    async def idle_sandbox_run_ids(
        self, terminal_before: dt.datetime, waiting_before: dt.datetime
    ) -> list[str] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id FROM runs WHERE workspace_cleaned_at IS NULL "
                            "AND ((status IN ('failed', 'succeeded', 'cancelled') "
                            "AND updated_at <= :terminal) OR (status = 'waiting' "
                            "AND updated_at <= :waiting))"
                        ),
                        {
                            "terminal": time_ptr(terminal_before),
                            "waiting": time_ptr(waiting_before),
                        },
                    )
                ).all()
        except Exception:
            return None
        return [str(row[0]) for row in rows]

    async def terminal_workspace_cleanup_runs(self) -> list[models.Run] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {RunColumns} FROM runs "
                            "WHERE status IN ('succeeded', 'cancelled')"
                        )
                    )
                ).mappings()
                return [run_from_row(row) for row in rows]
        except Exception:
            return None

    async def idle_reclaimable_sop_runs(
        self, idle_before: dt.datetime
    ) -> list[models.Run] | None:
        return await self._top_level_sop_cleanup_runs(
            "status IN ('failed', 'waiting') AND workspace_cleaned_at IS NULL "
            "AND updated_at <= :idle AND (workspace_cleanup_not_before IS NULL "
            "OR workspace_cleanup_not_before <= :now)",
            {"idle": time_ptr(idle_before), "now": time_ptr(utc_now())},
        )

    async def cleaned_sop_runs_holding_admission(self) -> list[models.Run] | None:
        return await self._top_level_sop_cleanup_runs(
            "status NOT IN ('running', 'queued') AND workspace_cleaned_at IS NOT NULL "
            "AND (admission_state IS NULL OR admission_state NOT IN ('released', 'unstarted'))",
            {},
        )

    async def _top_level_sop_cleanup_runs(
        self, condition: str, params: dict[str, Any]
    ) -> list[models.Run] | None:
        statement = (
            f"SELECT {RunColumns} FROM runs WHERE {condition} "
            "AND (kind IS NULL OR kind <> :workspace_kind) "
            "AND (workflow_id IS NULL OR workflow_id <> :free_workflow) "
            "AND (quota_parent_run_id IS NULL OR quota_parent_run_id = '')"
        )
        merged = dict(params)
        merged["workspace_kind"] = constants.RunKindWorkspace
        merged["free_workflow"] = constants.FreeCollaborationWorkflowID
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(statement), merged)).mappings()
                out: list[models.Run] = []
                for row in rows:
                    run = run_from_row(row)
                    if is_top_level_sop(run):
                        out.append(run)
                return out
        except Exception:
            return None

    async def runs_awaiting_built_preview(self) -> list[str] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT DISTINCT runs.id FROM runs "
                            "JOIN run_nodes ON run_nodes.run_id = runs.id "
                            "AND run_nodes.node_id = :node AND run_nodes.status = 'succeeded' "
                            "LEFT JOIN run_previews ON run_previews.run_id = runs.id "
                            "WHERE runs.workspace_cleaned_at IS NULL "
                            "AND runs.status <> 'cancelled' AND run_previews.id IS NULL"
                        ),
                        {"node": constants.PreviewBuildNodeID},
                    )
                ).all()
        except Exception:
            return None
        return [str(row[0]) for row in rows]

    async def claim_run_workspace_cleanup(self, run_id: str, now: dt.datetime) -> bool:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = :now, sandbox_id = '' "
                    "WHERE id = :id AND status IN ('succeeded', 'cancelled') "
                    "AND workspace_cleaned_at IS NULL "
                    "AND (workspace_cleanup_not_before IS NULL "
                    "OR workspace_cleanup_not_before <= :now)"
                ),
                {"id": run_id, "now": time_ptr(now)},
            )
            return (result.rowcount or 0) == 1

    async def reset_run_workspace_cleanup(self, run_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET workspace_cleaned_at = NULL WHERE id = :id"),
                {"id": run_id},
            )

    async def reset_settled_run_workspace_cleanup(
        self, run_id: str, cleaned_at: dt.datetime, now: dt.datetime
    ) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = NULL "
                    "WHERE id = :id AND status NOT IN ('running', 'queued') "
                    "AND workspace_cleaned_at = :cleaned "
                    "AND NOT EXISTS (SELECT 1 FROM run_workspace_checkpoints "
                    "WHERE run_id = :id AND lease_until > :now)"
                ),
                {
                    "id": run_id,
                    "cleaned": time_ptr(cleaned_at),
                    "now": time_ptr(now),
                },
            )

    # --- loading children ---------------------------------------------------

    async def _load_run_nodes(
        self, conn: Any, run: models.Run, *, view: bool = False
    ) -> None:
        rows = (
            await conn.execute(
                text(
                    "SELECT run_id, node_id, status, attempt, payload FROM run_nodes "
                    "WHERE run_id = :id"
                ),
                {"id": run.id},
            )
        ).mappings()
        run.nodes = {}
        for row in rows:
            if view:
                node = _node_view(_row_get(row, "payload"), _row_str(row, "status"))
            else:
                node = _node_payload(_row_get(row, "payload"))
            if node is None:
                continue
            run.nodes[_row_str(row, "node_id")] = node

    async def _run_node_summaries(
        self, conn: Any, ids: list[str]
    ) -> dict[str, dict[str, models.NodeRun]]:
        by_run: dict[str, dict[str, models.NodeRun]] = {}
        for start in range(0, len(ids), BATCH_SIZE):
            batch = ids[start : start + BATCH_SIZE]
            rows = (
                await conn.execute(
                    text(
                        "SELECT run_id, node_id, status, attempt, payload FROM run_nodes "
                        f"WHERE run_id IN ({_placeholders('r', len(batch))})"
                    ),
                    _batch_params("r", batch),
                )
            ).mappings()
            for row in rows:
                node = _node_payload(_row_get(row, "payload"))
                if node is None:
                    continue
                run_id = _row_str(row, "run_id")
                node_id = _row_str(row, "node_id")
                by_run.setdefault(run_id, {})[node_id] = summarize_node(
                    node, node_id, _row_str(row, "status"), _row_int(row, "attempt")
                )
        return by_run

    async def _attach_waiting_approvers(
        self, conn: Any, by_run: dict[str, dict[str, models.NodeRun]]
    ) -> None:
        waiting: list[str] = []
        for run_id, nodes in by_run.items():
            for node in nodes.values():
                if node is not None and node.status == "waiting_approval":
                    waiting.append(run_id)
                    break
        for start in range(0, len(waiting), BATCH_SIZE):
            batch = waiting[start : start + BATCH_SIZE]
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, snapshot FROM runs "
                        f"WHERE id IN ({_placeholders('w', len(batch))})"
                    ),
                    _batch_params("w", batch),
                )
            ).mappings()
            for row in rows:
                raw = _row_get(row, "snapshot")
                try:
                    data = payload_value(raw)
                except (TypeError, ValueError):
                    continue
                nodes = data.get("nodes") if isinstance(data, dict) else None
                if not isinstance(nodes, list):
                    continue
                try:
                    definition = models.WorkflowDefinition.from_wire({"nodes": nodes})
                except (TypeError, ValueError, KeyError):
                    continue
                target = by_run.get(_row_str(row, "id"))
                if target is not None:
                    project.attach_waiting_approvers(target, definition)

    async def _load_run_heavy(self, conn: Any, run: models.Run) -> None:
        run.events = []
        run.telemetry = []
        run.logs = []
        run.artifacts = []
        rows = (
            await conn.execute(
                text(
                    "SELECT payload FROM run_events WHERE run_id = :id ORDER BY seq"
                ),
                {"id": run.id},
            )
        ).all()
        for row in rows:
            try:
                run.events.append(models.RunEvent.from_wire(payload_value(row[0])))
            except (TypeError, ValueError, KeyError):
                continue
        rows = (
            await conn.execute(
                text(
                    "SELECT payload FROM run_telemetry WHERE run_id = :id ORDER BY seq"
                ),
                {"id": run.id},
            )
        ).all()
        for row in rows:
            try:
                run.telemetry.append(
                    models.TelemetryEvent.from_wire(payload_value(row[0]))
                )
            except (TypeError, ValueError, KeyError):
                continue
        rows = (
            await conn.execute(
                text("SELECT payload FROM run_logs WHERE run_id = :id ORDER BY seq"),
                {"id": run.id},
            )
        ).all()
        for row in rows:
            try:
                run.logs.append(models.LogRecord.from_wire(payload_value(row[0])))
            except (TypeError, ValueError, KeyError):
                continue
        await self._load_artifact_contents(conn, run)

    async def _load_artifact_meta(self, conn: Any, run: models.Run) -> None:
        rows = (
            await conn.execute(
                text(
                    "SELECT id, run_id, node_id, attempt, name, path, media_type, "
                    "size_bytes, sha256, repository_dir, blob_id, created_at "
                    "FROM run_artifacts WHERE run_id = :id"
                ),
                {"id": run.id},
            )
        ).mappings()
        for row in rows:
            run.artifacts.append(artifact_from_row(row, False))
        run.artifact_count = len(run.artifacts)

    async def _load_artifact_contents(self, conn: Any, run: models.Run) -> None:
        rows = (
            await conn.execute(
                text("SELECT * FROM run_artifacts WHERE run_id = :id"), {"id": run.id}
            )
        ).mappings()
        for row in rows:
            art = artifact_from_row(row, True)
            await self._hydrate_artifact(conn, art)
            run.artifacts.append(art)

    async def _hydrate_artifact(self, conn: Any, art: models.Artifact) -> None:
        if not art.blob_id:
            return
        blob, data = await self.open_artifact_blob(conn, art.run_id, art.blob_id)
        art.size = blob.size
        art.content = data.decode("utf-8", "replace")
        art.blob_id = ""

    async def _artifact_counts(self, conn: Any, ids: list[str]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for start in range(0, len(ids), BATCH_SIZE):
            batch = ids[start : start + BATCH_SIZE]
            rows = (
                await conn.execute(
                    text(
                        "SELECT run_id, COUNT(*) AS count FROM run_artifacts "
                        f"WHERE run_id IN ({_placeholders('c', len(batch))}) "
                        "GROUP BY run_id"
                    ),
                    _batch_params("c", batch),
                )
            ).all()
            for row in rows:
                counts[str(row[0])] = int(row[1] or 0)
        return counts

    async def _run_timing_rows(
        self, conn: Any, ids: list[str]
    ) -> dict[str, list[tuple[dt.datetime, str, str]]]:
        """Timing-only event rows as ``(ts, node_id, type)`` tuples."""
        out: dict[str, list[tuple[dt.datetime, str, str]]] = {}
        type_count = len(constants.RunTimingEventTypes)
        names = ", ".join(f":type{i}" for i in range(type_count))
        for start in range(0, len(ids), BATCH_SIZE):
            batch = ids[start : start + BATCH_SIZE]
            params = _batch_params("t", batch)
            for index, value in enumerate(constants.RunTimingEventTypes):
                params[f"type{index}"] = value
            rows = (
                await conn.execute(
                    text(
                        "SELECT run_id, node_id, type, ts FROM run_events "
                        f"WHERE run_id IN ({_placeholders('t', len(batch))}) "
                        f"AND type IN ({names}) ORDER BY run_id, seq"
                    ),
                    params,
                )
            ).all()
            for row in rows:
                ts = row[3]
                if not isinstance(ts, dt.datetime):
                    ts = as_datetime(ts)
                if ts is None:
                    continue
                out.setdefault(str(row[0]), []).append(
                    (ts, str(row[1] or ""), str(row[2] or ""))
                )
        return out

    async def _run_timing_events(
        self, conn: Any, ids: list[str]
    ) -> dict[str, list[models.RunEvent]]:
        out: dict[str, list[models.RunEvent]] = {}
        rows_by_run = await self._run_timing_rows(conn, ids)
        for run_id, rows in rows_by_run.items():
            out[run_id] = [
                models.RunEvent(
                    run_id=run_id,
                    node_id=node_id,
                    type=event_type,
                    timestamp=ts,
                )
                for ts, node_id, event_type in rows
            ]
        return out

    # --- filtering ----------------------------------------------------------

    async def _filter_runs_by_project(
        self, conn: Any, runs: list[models.Run], project_id: str
    ) -> list[models.Run]:
        project_id = (project_id or "").strip()
        if not project_id:
            return runs
        return await self._filter_runs_by_scope(
            conn, runs, models.AnalyticsFilter(project_ids=[project_id])
        )

    async def _filter_runs_by_scope(
        self, conn: Any, runs: list[models.Run], filter: models.AnalyticsFilter
    ) -> list[models.Run]:
        issue_ids = {
            run.execution_context.issue_id
            for run in runs
            if (run.execution_context.project_id or "").strip() == ""
            and run.execution_context.issue_id != ""
        }
        ordered = sorted(issue_ids)
        issue_project: dict[str, str] = {}
        for start in range(0, len(ordered), BATCH_SIZE):
            batch = ordered[start : start + BATCH_SIZE]
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, project_id FROM issues "
                        f"WHERE id IN ({_placeholders('i', len(batch))})"
                    ),
                    _batch_params("i", batch),
                )
            ).all()
            for row in rows:
                issue_project[str(row[0])] = str(row[1] or "")
        out: list[models.Run] = []
        for run in runs:
            resolved = project.run_project_id(
                run, issue_project.get(run.execution_context.issue_id, "")
            )
            if analytics.matches_personal_run(
                filter,
                resolved,
                run_rules.run_is_workspace(run),
                run.execution_context.responsible_user_id,
            ):
                out.append(run)
        return out

    async def _filter_runs_by_responsible_user(
        self, conn: Any, runs: list[models.Run], user_id: str
    ) -> list[models.Run]:
        want = (user_id or "").strip()
        if not want:
            return runs
        issue_ids: list[str] = []
        seen: set[str] = set()
        for run in runs:
            identifier = (run.execution_context.issue_id or "").strip()
            if not identifier or identifier in seen:
                continue
            seen.add(identifier)
            issue_ids.append(identifier)
        assignees: dict[str, int] = {}
        for start in range(0, len(issue_ids), BATCH_SIZE):
            batch = issue_ids[start : start + BATCH_SIZE]
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, assignee_user_id FROM issues "
                        f"WHERE id IN ({_placeholders('a', len(batch))})"
                    ),
                    _batch_params("a", batch),
                )
            ).all()
            for row in rows:
                if row[1] is not None:
                    assignees[str(row[0])] = int(row[1])
        out: list[models.Run] = []
        for run in runs:
            assignee = assignees.get((run.execution_context.issue_id or "").strip(), 0)
            if analytics.run_matches_user(run, want, assignee):
                out.append(run)
        return out

    # --- writes -------------------------------------------------------------

    async def put_run(self, run: models.Run) -> None:
        run.updated_at = utc_now()
        run.revision += 1
        await self._write_run(run)

    async def put_run_at_revision(self, run: models.Run, revision: int) -> None:
        await self._put_guarded_run(run, revision=revision, clear_controls=True)

    async def put_run_settlement(self, run: models.Run) -> None:
        await self._put_guarded_run(
            run, revision=run.revision, clear_controls=False
        )

    async def _put_guarded_run(
        self, run: models.Run, *, revision: int, clear_controls: bool
    ) -> None:
        run.updated_at = utc_now()
        run.revision += 1
        await self._write_run(
            run, revision=revision, clear_controls=clear_controls
        )

    async def _write_run(
        self,
        run: models.Run,
        *,
        revision: int | None = None,
        clear_controls: bool = False,
    ) -> None:
        from .run_admission import AdmissionLockRequired

        lock_key = ""
        for attempt in range(4):
            try:
                await self._write_run_once(
                    run,
                    lock_key,
                    revision=revision,
                    clear_controls=clear_controls,
                )
                return
            except AdmissionLockRequired as need:
                if attempt >= 3:
                    raise
                lock_key = need.key

    async def _write_run_once(
        self,
        run: models.Run,
        lock_key: str,
        *,
        revision: int | None,
        clear_controls: bool,
    ) -> None:
        from .run_admission import admission_transaction

        workspace_admission = (
            run_rules.run_uses_conversation_workspace(run)
            and (run.execution_context.parent_run_id or "") == ""
            and run.status in ("running", "queued")
        )
        async with admission_transaction(
            self.engine, lock_key, read_committed=bool(lock_key) or workspace_admission
        ) as conn:
            if lock_key:
                await self._lock_admission_gate(conn, lock_key)
            current = await self._take_run_for_update(conn, run.id)
            exists = current is not None
            if exists:
                if revision is not None and _row_int(current, "revision") != revision:
                    raise RunDecisionStaleError()
                if run.generation != _row_int(current, "execution_generation"):
                    raise RunLeaseLostError()
                lease_expired = _row_str(current, "owner_instance_id") != "" and (
                    _row_time(current, "lease_until") is None
                    or _row_time(current, "lease_until") <= utc_now()
                )
                if lease_expired and not run_eval_rules.terminal_run_status(run.status):
                    raise RunLeaseLostError()
                if (
                    run.workspace_cleaned_at is None
                    and _row_time(current, "workspace_cleaned_at") is not None
                ):
                    run.workspace_cleaned_at = _row_time(current, "workspace_cleaned_at")
                if (
                    run.workspace_cleanup_not_before is None
                    and _row_time(current, "workspace_cleanup_not_before") is not None
                ):
                    run.workspace_cleanup_not_before = _row_time(
                        current, "workspace_cleanup_not_before"
                    )
                if run_rules.run_is_workspace(run):
                    keep_conversation_run_fields(run, current)
            if workspace_admission and (
                current is None
                or _row_str(current, "status") not in ("running", "queued")
            ):
                await self._check_conversation_workspace_for_sop(
                    conn, run, not exists
                )
            if revision is not None:
                if not exists:
                    raise RunDecisionStaleError()
                if clear_controls and (
                    run.status == "running"
                    or (not run.pause_requested and not run.cancel_requested)
                ):
                    await conn.execute(
                        text(
                            "UPDATE runs SET cancel_requested = 0, pause_requested = 0, "
                            "workspace_editor_id = 0, workspace_edit_until = NULL "
                            "WHERE id = :id"
                        ),
                        {"id": run.id},
                    )
            await self._prepare_run_admission(
                conn, run, current, exists=exists, locked_key=lock_key
            )
            if run.status == "queued":
                await conn.execute(
                    text(
                        "UPDATE runs SET owner_instance_id = '', lease_until = NULL, "
                        "cancel_requested = 0, pause_requested = 0 WHERE id = :id"
                    ),
                    {"id": run.id},
                )
            await self._persist_run(conn, run, current)

    async def _persist_run(
        self,
        conn: Any,
        run: models.Run,
        current: Mapping[str, Any] | None,
    ) -> None:
        from .run_admission import (
            append_admission_run_event,
            queued_message,
            run_admission_bucket_key,
        )

        existing = current is not None and _row_str(current, "id") != ""
        max_logs = max_telemetry = 0
        max_event = 0
        if existing:
            row = (
                await conn.execute(
                    text(
                        "SELECT "
                        "COALESCE((SELECT MAX(seq) FROM run_logs WHERE run_id = :id), 0) "
                        "AS logs, "
                        "COALESCE((SELECT MAX(seq) FROM run_telemetry WHERE run_id = :id), 0) "
                        "AS telemetry, "
                        "COALESCE((SELECT MAX(seq) FROM run_events WHERE run_id = :id), -1) + 1 "
                        "AS events"
                    ),
                    {"id": run.id},
                )
            ).first()
            if row is not None:
                max_logs = int(row[0] or 0)
                max_telemetry = int(row[1] or 0)
                max_event = int(row[2] or 0)

        values = run_row_values(run)
        try:
            if not existing:
                await conn.execute(
                    text(
                        "INSERT INTO runs (" + ", ".join(sorted(values)) + ") VALUES ("
                        + ", ".join(f":{name}" for name in sorted(values))
                        + ")"
                    ),
                    values,
                )
            else:
                await upsert_columns(
                    conn,
                    "runs",
                    values,
                    [
                        "kind",
                        "workflow_id",
                        "status",
                        "revision",
                        "input",
                        "human_context",
                        "sandbox_id",
                        "repository",
                        "repositories",
                        "snapshot",
                        "execution_context",
                        "usage_json",
                        "tool_calls",
                        "telemetry_sequence",
                        "log_sequence",
                        "workspace_cleaned_at",
                        "updated_at",
                        "admission_state",
                        "queue_entered_at",
                        "quota_project_id",
                        "quota_parent_run_id",
                        "quota_exempt",
                        "quota_bucket",
                    ],
                    is_mysql=self._is_mysql(),
                )
        except Exception as err:
            raise RuntimeError(f"write run {run.id}: {err}") from err

        if not existing:
            try:
                await self._freeze_run_issue_assets(conn, run)
            except Exception as err:
                raise RuntimeError(
                    f"freeze run {run.id} issue attachments: {err}"
                ) from err

        for node_id, node in (run.nodes or {}).items():
            if node is None:
                continue
            await upsert(
                conn,
                "run_nodes",
                {
                    "run_id": run.id,
                    "node_id": node_id,
                    "status": node.status,
                    "attempt": node.attempt,
                    "payload": json_text(node),
                },
                is_mysql=self._is_mysql(),
            )

        if len(run.events) > max_event:
            for index in range(max_event, len(run.events)):
                event = run.events[index]
                if self.notifications is not None:
                    await self.notifications.enqueue_run_notifications(
                        conn, run, event, index
                    )
                await upsert(
                    conn,
                    "run_events",
                    {
                        "run_id": run.id,
                        "seq": index,
                        "event_id": event.id,
                        "node_id": event.node_id,
                        "type": event.type,
                        "message": event.message,
                        "payload": json_text(event),
                        "ts": time_ptr(event.timestamp),
                    },
                    is_mysql=self._is_mysql(),
                )

        if (
            existing
            and _row_str(current, "status") != "queued"
            and run.status == "queued"
            and run.admission_state == "queued"
        ):
            await append_admission_run_event(
                conn,
                run.id,
                "run.queued",
                queued_message(run_admission_bucket_key(run)),
                run.queue_entered_at or utc_now(),
                is_mysql=self._is_mysql(),
            )

        for event in run.telemetry:
            if event.sequence == 0 or event.sequence <= max_telemetry:
                continue
            await upsert(
                conn,
                "run_telemetry",
                {"run_id": run.id, "seq": event.sequence, "payload": json_text(event)},
                is_mysql=self._is_mysql(),
            )

        for record in run.logs:
            if record.sequence == 0 or record.sequence <= max_logs:
                continue
            await upsert(
                conn,
                "run_logs",
                {"run_id": run.id, "seq": record.sequence, "payload": json_text(record)},
                is_mysql=self._is_mysql(),
            )

        await self._write_run_artifacts(conn, run)

    async def delete_run(self, run_id: str) -> None:
        from .errors import WorkspaceInUseError

        async with self.engine.begin() as conn:
            row = await self._take_run_for_update(conn, run_id)
            if row is None:
                raise LookupError("run not found")
            status = _row_str(row, "status")
            if status in ("running", "waiting", "queued"):
                raise ValueError(
                    f"run {run_id} is {status}: cancel it before deleting"
                )
            if _row_str(row, "kind") == constants.RunKindWorkspace:
                in_use = await self._workspace_sop_run_exists(
                    conn, run_id, statuses=None
                )
                if in_use:
                    raise WorkspaceInUseError(
                        "工作区仍有关联的 LOOP 运行：工作区正在使用或保存，请稍后重试"
                    )
            for table in (
                "run_nodes",
                "run_events",
                "run_telemetry",
                "run_logs",
                "run_artifacts",
                "run_artifact_blob_chunks",
                "run_artifact_blobs",
                "run_evals",
                "run_workspace_checkpoint_chunks",
                "run_workspace_checkpoints",
                "run_issue_assets",
            ):
                try:
                    await conn.execute(
                        text(f"DELETE FROM {table} WHERE run_id = :id"), {"id": run_id}
                    )
                except Exception as err:
                    raise RuntimeError(f"runs delete {run_id}: {err}") from err
            await conn.execute(text("DELETE FROM runs WHERE id = :id"), {"id": run_id})

    # --- leases -------------------------------------------------------------

    async def try_acquire_run_lease(
        self,
        run_id: str,
        instance_id: str,
        generation: int,
        ttl: dt.timedelta,
    ) -> None:
        if (instance_id or "").strip() == "" or ttl <= dt.timedelta(0):
            raise RunLeaseLostError()
        async with self.engine.begin() as conn:
            current = await self._take_run_for_update(conn, run_id)
            if current is None:
                raise LookupError("run not found")
            status = _row_str(current, "status")
            if status not in (
                "running",
                "waiting",
                "failed",
                "cancelled",
                "succeeded",
            ):
                raise ValueError("run cannot be leased")
            now = utc_now()
            owner = _row_str(current, "owner_instance_id")
            lease_until = _row_time(current, "lease_until")
            if owner and owner != instance_id and lease_until is not None and lease_until > now:
                raise RunLeaseHeldError()
            current_generation = _row_int(current, "execution_generation")
            if generation != current_generation and not (
                current_generation == 0 and generation == 1
            ):
                raise RunLeaseLostError()
            new_generation = current_generation
            if owner == instance_id:
                if generation != current_generation:
                    raise RunLeaseLostError()
                if status != "running":
                    new_generation += 1
            elif current_generation == 0:
                new_generation = 1
            else:
                new_generation += 1
            await conn.execute(
                text(
                    "UPDATE runs SET owner_instance_id = :owner, lease_until = :lease, "
                    "execution_generation = :generation WHERE id = :id"
                ),
                {
                    "id": run_id,
                    "owner": instance_id,
                    "lease": time_ptr(now + ttl),
                    "generation": new_generation,
                },
            )

    async def renew_run_lease(
        self, run_id: str, instance_id: str, generation: int, ttl: dt.timedelta
    ) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runs SET lease_until = :lease WHERE id = :id "
                    "AND owner_instance_id = :owner AND execution_generation = :generation"
                ),
                {
                    "id": run_id,
                    "owner": instance_id,
                    "generation": generation,
                    "lease": time_ptr(utc_now() + ttl),
                },
            )
            if (result.rowcount or 0) != 1:
                raise RunLeaseLostError()

    async def release_run_lease(
        self, run_id: str, instance_id: str, generation: int
    ) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runs SET owner_instance_id = '', lease_until = NULL "
                    "WHERE id = :id AND owner_instance_id = :owner "
                    "AND execution_generation = :generation"
                ),
                {"id": run_id, "owner": instance_id, "generation": generation},
            )
            if (result.rowcount or 0) != 1:
                raise RunLeaseLostError()

    async def park_run_for_approval(
        self, run: models.Run, clear_pause: bool
    ) -> bool:
        now = utc_now()
        statement = (
            "UPDATE runs SET status = 'waiting', revision = revision + 1, "
            "updated_at = :now"
        )
        params: dict[str, Any] = {
            "id": run.id,
            "revision": run.revision,
            "generation": run.generation,
            "owner": run.owner_instance_id,
            "now": time_ptr(now),
        }
        if clear_pause:
            statement += ", pause_requested = 0"
        statement += (
            " WHERE id = :id AND status = 'running' AND revision = :revision "
            "AND execution_generation = :generation AND owner_instance_id = :owner "
            "AND lease_until > :now"
        )
        async with self.engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return (result.rowcount or 0) == 1

    async def bind_run_workspace(
        self,
        run_id: str,
        instance_id: str,
        generation: int,
        host: str,
        root: str,
    ) -> bool:
        async with self.engine.begin() as conn:
            current = await self._take_run_for_update(conn, run_id)
            if current is None:
                raise RunLeaseLostError()
            if (
                _row_str(current, "owner_instance_id") != instance_id
                or _row_int(current, "execution_generation") != generation
            ):
                raise RunLeaseLostError()
            if ("" if _row_str(current, "workspace_root") is None else _row_str(current, "workspace_root")).strip():
                if (
                    _row_str(current, "workspace_host") == host
                    and _row_str(current, "workspace_root") == root
                ):
                    return False
                raise RunWorkspaceBoundError()
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_host = :host, workspace_root = :root "
                    "WHERE id = :id"
                ),
                {"id": run_id, "host": host, "root": root},
            )
            return True

    async def rebind_run_workspace(
        self,
        run_id: str,
        instance_id: str,
        generation: int,
        host: str,
        root: str,
    ) -> None:
        async with self.engine.begin() as conn:
            current = await self._take_run_for_update(conn, run_id)
            if current is None:
                raise RunLeaseLostError()
            if (
                _row_str(current, "owner_instance_id") != instance_id
                or _row_int(current, "execution_generation") != generation
            ):
                raise RunLeaseLostError()
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_host = :host, workspace_root = :root "
                    "WHERE id = :id"
                ),
                {"id": run_id, "host": host, "root": root},
            )

    # --- metrics ------------------------------------------------------------

    async def workflow_metrics(self) -> list[models.WorkflowMetrics]:
        return await self.workflow_metrics_for("")

    async def workflow_metrics_for(self, project_id: str) -> list[models.WorkflowMetrics]:
        metrics: dict[str, models.WorkflowMetrics] = {}
        node_durations: dict[str, dict[str, int]] = {}
        definitions: dict[str, models.WorkflowDefinition] = {}
        workflows = []
        if self.catalog is not None:
            workflows = await self.catalog.workflows()
        for workflow in workflows:
            definitions[workflow.id] = workflow
            metrics[workflow.id] = models.WorkflowMetrics(workflow_id=workflow.id)
            node_durations[workflow.id] = {}

        runs = (
            await self.run_summaries_for(
                models.AnalyticsFilter(project_id=project_id), ""
            )
            or []
        )
        runs.sort(key=lambda run: run.created_at or dt.datetime.min, reverse=True)
        durations: dict[str, int] = {}
        terminal: dict[str, int] = {}
        now = utc_now()
        for run in runs:
            metric = metrics.get(run.workflow_id)
            if metric is None:
                metric = models.WorkflowMetrics(workflow_id=run.workflow_id)
                metrics[run.workflow_id] = metric
                node_durations[run.workflow_id] = {}
            metric.total_runs += 1
            metric.total_tokens += run.usage.total_tokens
            metric.total_tool_calls += run.tool_calls
            metric.total_artifacts += run_artifact_count(run)
            if run.status == "running":
                if run.updated_at is None or (now - run.updated_at) > dt.timedelta(minutes=4):
                    pass
                else:
                    metric.active_runs += 1
            elif run.status == "waiting":
                metric.waiting_runs += 1
            elif run.status == "succeeded":
                metric.succeeded_runs += 1
                terminal[run.workflow_id] = terminal.get(run.workflow_id, 0) + 1
            elif run.status == "failed":
                metric.failed_runs += 1
                terminal[run.workflow_id] = terminal.get(run.workflow_id, 0) + 1
            elif run.status == "cancelled":
                metric.cancelled_runs += 1
            reworks = 0
            for node in (run.nodes or {}).values():
                if node is not None:
                    reworks += node.rework_count
            if reworks > 0:
                metric.reworked_runs += 1
            duration = run_duration(run, now)
            if duration > 0 and run.status in ("succeeded", "failed"):
                durations[run.workflow_id] = durations.get(run.workflow_id, 0) + duration
            if len(metric.recent_runs) < 5:
                metric.recent_runs.append(
                    models.RunSummary(
                        id=run.id,
                        status=run.status,
                        created_at=run.created_at,
                        updated_at=run.updated_at,
                        duration_ms=duration,
                        rework_count=reworks,
                        total_tokens=run.usage.total_tokens,
                        tool_calls=run.tool_calls,
                        artifacts=run_artifact_count(run),
                    )
                )
            if metric.last_run_at is None:
                metric.last_run_at = run.created_at
                metric.last_run_status = run.status
            _accumulate_node_metrics(
                metric,
                run,
                definitions.get(run.workflow_id),
                node_durations[run.workflow_id],
            )

        out: list[models.WorkflowMetrics] = []
        for workflow_id, metric in metrics.items():
            if metric.total_runs > 0:
                metric.closure_rate = metric.succeeded_runs * 100 / metric.total_runs
                metric.rework_rate = metric.reworked_runs * 100 / metric.total_runs
            completed_terminal = terminal.get(workflow_id, 0)
            if completed_terminal > 0:
                metric.success_rate = metric.succeeded_runs * 100 / completed_terminal
                metric.average_duration = (
                    durations.get(workflow_id, 0) // completed_terminal
                )
            for node_metric in metric.node_metrics:
                completed = node_metric.succeeded + node_metric.failed
                if completed > 0:
                    node_metric.success_rate = node_metric.succeeded * 100 / completed
                    node_metric.average_duration = (
                        node_durations[workflow_id].get(node_metric.node_id, 0)
                        // completed
                    )
            if metric.total_runs == 0:
                metric.last_run_at = None
                metric.last_run_status = ""
            out.append(metric)
        out.sort(
            key=lambda item: item.last_run_at or dt.datetime.min, reverse=True
        )
        return out

    # --- log and telemetry pages -------------------------------------------

    async def query_run_logs(
        self,
        run_id: str,
        node_id: str,
        after: int,
        before: int,
        *,
        after_set: bool,
        before_set: bool,
        limit: int,
    ) -> LogPage:
        limit = clamp_page_limit(limit)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT log_sequence FROM runs WHERE id = :id"), {"id": run_id}
                )
            ).first()
            if row is None:
                raise LookupError("run not found")
            sequence = int(row[0] or 0)
            if self._is_mysql():
                raws, has_more = await self._query_json_seq_page(
                    conn,
                    "run_logs",
                    run_id,
                    node_id,
                    "$.context.nodeId",
                    None,
                    after,
                    before,
                    after_set=after_set,
                    before_set=before_set,
                    limit=limit,
                )
                logs: list[models.LogRecord] = []
                for raw in raws:
                    try:
                        logs.append(models.LogRecord.from_wire(payload_value(raw)))
                    except (TypeError, ValueError, KeyError):
                        continue
                return _finish_log_page(logs, sequence, has_more)
            logs = await self._load_run_logs_all(conn, run_id)
        return _build_log_page(
            logs,
            sequence,
            node_id,
            after,
            before,
            after_set=after_set,
            before_set=before_set,
            limit=limit,
        )

    async def dump_run_logs(
        self, run_id: str, node_id: str
    ) -> list[models.LogRecord]:
        collected: list[models.LogRecord] = []
        after = 0
        while True:
            page = await self.query_run_logs(
                run_id,
                node_id,
                after,
                0,
                after_set=True,
                before_set=False,
                limit=MAX_LOG_PAGE_SIZE,
            )
            collected.extend(page.logs)
            if (
                not page.has_more
                or not page.logs
                or len(collected) >= MAX_LOG_DUMP
                or page.next_after <= after
            ):
                break
            after = page.next_after
        return collected[:MAX_LOG_DUMP]

    async def query_run_telemetry(
        self,
        run_id: str,
        node_id: str,
        adapter: str,
        after: int,
        before: int,
        *,
        after_set: bool,
        before_set: bool,
        limit: int,
    ) -> TelemetryPage:
        limit = clamp_page_limit(limit)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT telemetry_sequence FROM runs WHERE id = :id"),
                    {"id": run_id},
                )
            ).first()
            if row is None:
                raise LookupError("run not found")
            sequence = int(row[0] or 0)
            if self._is_mysql():
                raws, has_more = await self._query_json_seq_page(
                    conn,
                    "run_telemetry",
                    run_id,
                    node_id,
                    "$.nodeId",
                    adapter,
                    after,
                    before,
                    after_set=after_set,
                    before_set=before_set,
                    limit=limit,
                )
                events: list[models.TelemetryEvent] = []
                for raw in raws:
                    try:
                        events.append(
                            models.TelemetryEvent.from_wire(payload_value(raw))
                        )
                    except (TypeError, ValueError, KeyError):
                        continue
                return _finish_telemetry_page(events, sequence, has_more)
            events_all = await self._load_run_telemetry_all(conn, run_id)
        return _build_telemetry_page(
            events_all,
            sequence,
            node_id,
            adapter,
            after,
            before,
            after_set=after_set,
            before_set=before_set,
            limit=limit,
        )

    async def _query_json_seq_page(
        self,
        conn: Any,
        table: str,
        run_id: str,
        node_id: str,
        node_path: str,
        adapter: str | None,
        after: int,
        before: int,
        *,
        after_set: bool,
        before_set: bool,
        limit: int,
    ) -> tuple[list[Any], bool]:
        statement = f"SELECT payload FROM {table} WHERE run_id = :run_id"
        params: dict[str, Any] = {"run_id": run_id}
        if node_id:
            expr = payload_json_text(node_path[2:], is_mysql=True)
            statement += f" AND {expr} = :node_id"
            params["node_id"] = node_id
        if adapter is not None:
            clause, adapter_args = _adapter_sql_filter(adapter)
            if clause:
                statement += clause
                params.update(adapter_args)
        order = "ASC"
        if after_set:
            statement += " AND seq > :after"
            params["after"] = after
        else:
            if before_set and before > 0:
                statement += " AND seq < :before"
                params["before"] = before
            order = "DESC"
        statement += f" ORDER BY seq {order} LIMIT :limit"
        params["limit"] = limit + 1
        raws = [row[0] for row in (await conn.execute(text(statement), params)).all()]
        has_more = len(raws) > limit
        if has_more:
            raws = raws[:limit]
        if order == "DESC":
            raws.reverse()
        return raws, has_more

    async def _load_run_logs_all(
        self, conn: Any, run_id: str
    ) -> list[models.LogRecord]:
        rows = (
            await conn.execute(
                text("SELECT payload FROM run_logs WHERE run_id = :id ORDER BY seq"),
                {"id": run_id},
            )
        ).all()
        out: list[models.LogRecord] = []
        for row in rows:
            try:
                out.append(models.LogRecord.from_wire(payload_value(row[0])))
            except (TypeError, ValueError, KeyError):
                continue
        return out

    async def _load_run_telemetry_all(
        self, conn: Any, run_id: str
    ) -> list[models.TelemetryEvent]:
        rows = (
            await conn.execute(
                text("SELECT payload FROM run_telemetry WHERE run_id = :id ORDER BY seq"),
                {"id": run_id},
            )
        ).all()
        out: list[models.TelemetryEvent] = []
        for row in rows:
            try:
                out.append(models.TelemetryEvent.from_wire(payload_value(row[0])))
            except (TypeError, ValueError, KeyError):
                continue
        return out

    # --- control ------------------------------------------------------------

    async def request_run_cancel(self, run_id: str) -> models.Run:
        return await self._request_run_control(run_id, True, False)

    async def request_run_pause(self, run_id: str) -> models.Run:
        return await self._request_run_control(run_id, False, True)

    async def run_control_requested(self, run_id: str) -> bool:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT cancel_requested, pause_requested FROM runs "
                        "WHERE id = :id"
                    ),
                    {"id": run_id},
                )
            ).first()
        if row is None:
            return False
        return _row_bool({"cancel_requested": row[0], "pause_requested": row[1]}, "cancel_requested") or _row_bool(
            {"cancel_requested": row[0], "pause_requested": row[1]}, "pause_requested"
        )

    async def clear_run_control(self, run_id: str) -> None:
        async with self.engine.begin() as conn:
            if await self._take_run_for_update(conn, run_id) is None:
                raise LookupError("run not found")
            await conn.execute(
                text(
                    "UPDATE runs SET cancel_requested = 0, pause_requested = 0, "
                    "workspace_editor_id = 0, workspace_edit_until = NULL "
                    "WHERE id = :id"
                ),
                {"id": run_id},
            )

    async def settle_run_pause_at_gate(self, run: models.Run) -> bool:
        now = utc_now()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runs SET status = 'waiting', pause_requested = 0, "
                    "revision = revision + 1, updated_at = :now "
                    "WHERE id = :id AND status IN ('running', 'waiting') "
                    "AND execution_generation = :generation AND revision = :revision "
                    "AND pause_requested = 1 AND cancel_requested = 0 "
                    "AND COALESCE(owner_instance_id, '') = :owner "
                    "AND (COALESCE(owner_instance_id, '') = '' OR lease_until > :now)"
                ),
                {
                    "id": run.id,
                    "generation": run.generation,
                    "revision": run.revision,
                    "owner": run.owner_instance_id,
                    "now": time_ptr(now),
                },
            )
            return (result.rowcount or 0) == 1

    async def _request_run_control(
        self, run_id: str, cancel_requested: bool, pause_requested: bool
    ) -> models.Run:
        now = utc_now()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runs SET cancel_requested = :cancel, "
                    "pause_requested = :pause, revision = revision + 1, "
                    "updated_at = :now WHERE id = :id "
                    "AND status IN ('running', 'waiting')"
                ),
                {
                    "id": run_id,
                    "cancel": cancel_requested,
                    "pause": pause_requested,
                    "now": time_ptr(now),
                },
            )
            if (result.rowcount or 0) == 0:
                if await self._take_run(conn, run_id) is None:
                    raise LookupError("run not found")
                raise ValueError("run is not active")
            row = await self._take_run(conn, run_id)
        if row is None:
            raise LookupError("run not found")
        return run_from_row(row)


# ---------------------------------------------------------------------------
# Shared helpers


def bindparam_ids(ids: Iterable[str]) -> Any:
    from sqlalchemy import bindparam

    return bindparam("ids", expanding=True)


def _placeholders(prefix: str, count: int) -> str:
    return ", ".join(f":{prefix}{index}" for index in range(count))


def _batch_params(prefix: str, values: list[str]) -> dict[str, str]:
    return {f"{prefix}{index}": value for index, value in enumerate(values)}


def _node_payload(raw: Any) -> models.NodeRun | None:
    try:
        return models.NodeRun.from_wire(payload_value(raw))
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _node_view(raw: Any, status: str) -> models.NodeRun | None:
    """Clip node view payloads without the SQL projection.

    The database path clips the JSON in SQL so the payload never crosses the
    connection; this helper clips the decoded node instead, which keeps the
    same wire shape (clipped strings plus ``outputTail`` for failed nodes).
    """
    try:
        data = payload_value(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    original = data.get("output")
    for name, limit in (
        ("output", constants.RunOutputPreviewChars + 1),
        ("error", 1201),
        ("feedback", 801),
        ("activity", 301),
    ):
        value = data.get(name)
        if isinstance(value, str) and len(value) > limit:
            data[name] = value[:limit]
    if (
        status == "failed"
        and isinstance(original, str)
        and len(original) >= constants.RunOutputPreviewChars + 1
    ):
        data["outputTail"] = original[-constants.RunFailureTailChars :]
    try:
        return models.NodeRun.from_wire(data)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _adapter_sql_filter(adapter: str) -> tuple[str, dict[str, Any]]:
    value = (adapter or "").strip()
    if value in ("", "all"):
        return "", {}
    if value == "hooks":
        return (
            " AND adapter IN (:adapter_a, :adapter_b)",
            {"adapter_a": observability.AdapterHooks, "adapter_b": observability.AdapterLegacyHooks},
        )
    if value == "otel":
        return (
            " AND adapter IN (:adapter_a, :adapter_b)",
            {"adapter_a": observability.AdapterOTEL, "adapter_b": observability.AdapterLegacyOTEL},
        )
    if value == "live":
        return (
            " AND adapter NOT IN (:adapter_a, :adapter_b, :adapter_c, :adapter_d)",
            {
                "adapter_a": observability.AdapterHooks,
                "adapter_b": observability.AdapterLegacyHooks,
                "adapter_c": observability.AdapterOTEL,
                "adapter_d": observability.AdapterLegacyOTEL,
            },
        )
    return " AND adapter = :adapter", {"adapter": value}


def _page_by_cursor(
    count: int,
    after: int,
    before: int,
    *,
    after_set: bool,
    before_set: bool,
    limit: int,
    seq_at: Any,
) -> tuple[list[int], bool]:
    if count == 0:
        return [], False
    if after_set:
        index: list[int] = []
        for position in range(count):
            if seq_at(position) <= after:
                continue
            index.append(position)
            if len(index) == limit + 1:
                break
        has_more = len(index) > limit
        return index[:limit], has_more
    index = []
    for position in range(count - 1, -1, -1):
        if before_set and before > 0 and seq_at(position) >= before:
            continue
        index.append(position)
        if len(index) == limit + 1:
            break
    has_more = len(index) > limit
    index = index[:limit]
    index.reverse()
    return index, has_more


def _build_log_page(
    logs: list[models.LogRecord],
    sequence: int,
    node_id: str,
    after: int,
    before: int,
    *,
    after_set: bool,
    before_set: bool,
    limit: int,
) -> LogPage:
    filtered = [
        record
        for record in logs
        if node_id == "" or record.context.node_id == node_id
    ]
    filtered.sort(key=lambda record: record.sequence)
    index, has_more = _page_by_cursor(
        len(filtered),
        after,
        before,
        after_set=after_set,
        before_set=before_set,
        limit=limit,
        seq_at=lambda position: filtered[position].sequence,
    )
    return _finish_log_page([filtered[position] for position in index], sequence, has_more)


def _build_telemetry_page(
    events: list[models.TelemetryEvent],
    sequence: int,
    node_id: str,
    adapter: str,
    after: int,
    before: int,
    *,
    after_set: bool,
    before_set: bool,
    limit: int,
) -> TelemetryPage:
    filtered = [
        event
        for event in events
        if (node_id == "" or event.node_id == node_id)
        and observability.match_adapter(event, adapter)
    ]
    filtered.sort(key=lambda event: event.sequence)
    index, has_more = _page_by_cursor(
        len(filtered),
        after,
        before,
        after_set=after_set,
        before_set=before_set,
        limit=limit,
        seq_at=lambda position: filtered[position].sequence,
    )
    return _finish_telemetry_page(
        [filtered[position] for position in index], sequence, has_more
    )


def _finish_log_page(
    logs: list[models.LogRecord], sequence: int, has_more: bool
) -> LogPage:
    page = LogPage(logs=logs, sequence=sequence, has_more=has_more)
    if logs:
        page.next_after = logs[-1].sequence
        page.next_before = logs[0].sequence
    return page


def _finish_telemetry_page(
    events: list[models.TelemetryEvent], sequence: int, has_more: bool
) -> TelemetryPage:
    page = TelemetryPage(events=events, sequence=sequence, has_more=has_more)
    if events:
        page.next_after = events[-1].sequence
        page.next_before = events[0].sequence
    return page


def _accumulate_node_metrics(
    metric: models.WorkflowMetrics,
    run: models.Run,
    definition: models.WorkflowDefinition | None,
    durations: dict[str, int],
) -> None:
    index: dict[str, int] = {}
    for position, node_metric in enumerate(metric.node_metrics):
        index[node_metric.node_id] = position + 1
    names: dict[str, str] = {}
    if definition is not None:
        for node in definition.nodes or []:
            names[node.id] = node.name
    for node_id, node in (run.nodes or {}).items():
        if node is None:
            continue
        position = index.get(node_id, 0) - 1
        if position < 0:
            metric.node_metrics.append(
                models.WorkflowNodeMetric(
                    node_id=node_id, name=names.get(node_id, node_id)
                )
            )
            position = len(metric.node_metrics) - 1
            index[node_id] = position + 1
        node_metric = metric.node_metrics[position]
        if node.attempt > 0:
            node_metric.executions += node.attempt
        if node.status == "succeeded":
            node_metric.succeeded += 1
        elif node.status == "failed":
            node_metric.failed += 1
        elif node.status == "waiting_approval":
            node_metric.waiting += 1
        node_metric.reworks += node.rework_count
        if node.started_at is not None and node.finished_at is not None:
            durations[node_id] = durations.get(node_id, 0) + int(
                (node.finished_at - node.started_at).total_seconds() * 1000
            )


def keep_conversation_run_fields(
    run: models.Run, current: Mapping[str, Any]
) -> None:
    """Keep conversation-specific fields when copying a run."""
    stored = _decode_struct(current, "usage_json", models.TokenUsage)
    usage, total = run.usage, stored
    if (
        total.total_tokens > usage.total_tokens
        or total.input_tokens > usage.input_tokens
        or total.output_tokens > usage.output_tokens
        or total.cache_read_tokens > usage.cache_read_tokens
        or total.cache_write_tokens > usage.cache_write_tokens
        or total.reasoning_tokens > usage.reasoning_tokens
        or total.cost_usd > usage.cost_usd
    ):
        run.usage = total
    if (run.execution_context.issue_id or "").strip():
        return
    context = _decode_struct(current, "execution_context", models.TelemetryContext)
    run.execution_context.issue_id = context.issue_id


__all__ = [
    "DEFAULT_LOG_PAGE_SIZE",
    "MAX_LOG_DUMP",
    "MAX_LOG_PAGE_SIZE",
    "LogPage",
    "RunsRepo",
    "TelemetryPage",
    "artifact_from_row",
    "clamp_page_limit",
    "clip_utf8_column",
    "is_top_level_sop",
    "keep_conversation_run_fields",
    "normalize_artifact_id",
    "repositories_json_value",
    "run_active_duration",
    "run_artifact_count",
    "run_duration",
    "run_ended_at",
    "run_execution_duration",
    "run_from_row",
    "run_row_values",
    "run_wait_duration",
    "summarize_node",
]