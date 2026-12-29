"""MR delivery state machine and integration lock.

The projects repo is injected explicitly as ``projects`` because ``CatalogRepo`` owns no ``projects`` attribute. The delivery state machine uses the projects repo to resolve delivery rows; analytics projections live in the analytics repository.

Every method talks raw SQL through the shared async engine, keeps MySQL-only ``FOR UPDATE`` row locks and falls back to an ``asyncio`` lock on sqlite, and deep-copies a model before mutating it.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import json
import threading
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models
from hhcortex.domain.issue import (
    issue_delivery_locked,
    issue_manually_closed,
    issue_tracker_closed,
)
from hhcortex.domain.mr import (
    BaselinePromoteIssueID,
    analytics_mr_rank,
    classify_mr_delivery_state,
    effective_analytics_mr_state,
    finalize_analytics_delivery,
    is_baseline_promote_issue_id,
    issue_delivery_mr_list,
    issue_has_delivery_mr,
    keep_mainline_delivery_label,
    mr_artifact_priority,
    normalize_branch_name,
    parse_delivery_mr_url,
    parse_gongfeng_mrs,
    resolve_run_delivery_mrs,
    same_gongfeng_mr,
    set_issue_delivery_mr_state,
    set_issue_delivery_mrs,
    work_landed_with_promote,
)
from hhcortex.domain.workflow import (
    DefaultIntegrateBranch,
    SOPLaneDesign,
    SOPLaneProduct,
    infer_sop_lane,
)

from ._db import insert_ignore, time_ptr, upsert, utc_now
from ._rows import row_int, row_str, row_time

MR_DELIVERY_COLUMNS = (
    "mr_project, mr_iid, mr_url, state, target_branch, issue_id, registered_by, "
    "merged_at, checked_at, created_at, updated_at"
)


class DeliveryError(RuntimeError):
    """Delivery workflow error values."""


# ---------------------------------------------------------------------------
# Time and duration helpers


def _utc_naive(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize a timestamp to naive UTC; zero time becomes None."""
    if value is None or value.year <= 1:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _after(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    left_value = _utc_naive(left)
    right_value = _utc_naive(right)
    if left_value is None:
        return False
    if right_value is None:
        return True
    return left_value > right_value


def _fmt_float(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.9f}".rstrip("0").rstrip(".")


def _go_duration(value: dt.timedelta) -> str:
    """Format a duration for lock timeout messages."""
    total_ns = round(value.total_seconds() * 1_000_000_000)
    if total_ns == 0:
        return "0s"
    sign = "-" if total_ns < 0 else ""
    ns = abs(total_ns)
    if ns < 1_000:
        return f"{sign}{ns}ns"
    if ns < 1_000_000:
        return f"{sign}{_fmt_float(ns / 1_000)}µs"
    if ns < 1_000_000_000:
        return f"{sign}{_fmt_float(ns / 1_000_000)}ms"
    hours, rem = divmod(ns, 3_600_000_000_000)
    minutes, rem = divmod(rem, 60_000_000_000)
    seconds = rem / 1_000_000_000
    out = sign
    if hours:
        out += f"{hours}h"
    if minutes:
        out += f"{minutes}m"
    out += f"{_fmt_float(seconds)}s"
    return out


def _valid_collation_name(name: str) -> bool:
    if name == "" or len(name) > 64:
        return False
    return all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in name)


# ---------------------------------------------------------------------------
# MR delivery row mapping and small helpers


def mr_delivery_row(row) -> models.MRDeliveryState:
    """Map one ``mr_delivery_states`` row (``row._mapping``) to the domain model."""
    return models.MRDeliveryState(
        mr_project=row_str(row, "mr_project"),
        mriid=row_int(row, "mr_iid"),
        mrurl=row_str(row, "mr_url"),
        state=row_str(row, "state"),
        target_branch=row_str(row, "target_branch"),
        issue_id=row_str(row, "issue_id"),
        registered_by=row_int(row, "registered_by"),
        merged_at=row_time(row, "merged_at"),
        checked_at=row_time(row, "checked_at"),
        created_at=row_time(row, "created_at"),
        updated_at=row_time(row, "updated_at"),
    )


def mr_delivery_row_values(item: models.MRDeliveryState, now: dt.datetime) -> dict[str, Any]:
    """Columns written by insert/upsert; ``registered_by`` is never overwritten."""
    return {
        "mr_project": item.mr_project,
        "mr_iid": item.mriid,
        "mr_url": item.mrurl,
        "state": item.state,
        "target_branch": normalize_branch_name(item.target_branch),
        "issue_id": item.issue_id,
        "merged_at": time_ptr(item.merged_at),
        "checked_at": time_ptr(item.checked_at),
        "created_at": time_ptr(item.created_at),
        "updated_at": time_ptr(now),
    }


def single_delivery_mr(mr_url: str) -> list[models.DeliveryMR]:
    mr_url = (mr_url or "").strip()
    if mr_url == "":
        return []
    mr = models.DeliveryMR(url=mr_url)
    project, iid, _, ok = parse_delivery_mr_url(mr_url)
    if ok:
        mr.project, mr.iid = project, iid
    return [mr]


def issue_delivery_skipped(
    issue: models.Issue,
    mrs: list[models.DeliveryMR],
    delivered_at: dt.datetime | None,
    from_sop: bool,
) -> bool:
    """Report whether a delivery signal must leave the work item untouched."""
    if issue_manually_closed(issue):
        return True
    if (issue.delivery_state or "").casefold() == "reopened" and not from_sop:
        return True
    if not from_sop:
        own = issue_delivery_mr_list(issue)
        for mr in mrs or []:
            if own and not issue_has_delivery_mr(issue, mr.url):
                return True
    return issue.delivery_state == "merged" and not _after(delivered_at, issue.delivery_updated_at)


def delivery_mr_fields_equal(a: models.Issue, b: models.Issue) -> bool:
    if (
        a.delivery_mrurl != b.delivery_mrurl
        or a.delivery_mr_state != b.delivery_mr_state
        or len(a.delivery_mrs) != len(b.delivery_mrs)
    ):
        return False
    return all(left == right for left, right in zip(a.delivery_mrs, b.delivery_mrs))


def overlay_issue_mr_state(state: str, url: str, own: list[models.DeliveryMR]) -> str:
    """Merge the issue-recorded MR state over a looked-up state."""
    for mr in own or []:
        if not same_gongfeng_mr(mr.url, url):
            continue
        if state == "" or state == "unknown":
            if mr.state != "":
                return mr.state
            return state
        return effective_analytics_mr_state(state, mr.state)
    return state


@dataclass
class MRRef:
    """One merge request linked to a requirement."""

    project: str = ""
    iid: int = 0
    url: str = ""
    created_at: dt.datetime | None = None
    source_rank: int = 0


def better_analytics_mr(
    prefer_project: str,
    prefer_iid: int,
    best: MRRef,
    best_state: str,
    nxt: MRRef,
    next_state: str,
) -> bool:
    best_rank = analytics_mr_rank(best_state)
    next_rank = analytics_mr_rank(next_state)
    if next_rank != best_rank:
        return next_rank > best_rank
    best_pref = prefer_iid > 0 and best.project.casefold() == prefer_project.casefold() and best.iid == prefer_iid
    next_pref = prefer_iid > 0 and nxt.project.casefold() == prefer_project.casefold() and nxt.iid == prefer_iid
    if next_pref != best_pref:
        return next_pref
    if nxt.source_rank != best.source_rank:
        return nxt.source_rank > best.source_rank
    return _after(nxt.created_at, best.created_at)


# ---------------------------------------------------------------------------
# Requirement phase measurements


@dataclass
class PhaseMeasurements:
    clarification: int = 0
    development: int = 0
    test: int = 0
    clarification_start: dt.datetime | None = None
    clarification_start_source: str = ""
    development_start: dt.datetime | None = None
    development_start_source: str = ""
    samples: models.AnalyticsPhaseSamples = field(default_factory=models.AnalyticsPhaseSamples)
    evidence: list[models.AnalyticsPhaseEvidence] = field(default_factory=list)
    unclassified: int = 0


def _milliseconds(started: dt.datetime, finished: dt.datetime) -> int:
    delta = finished - started
    return delta.days * 86_400_000 + delta.seconds * 1_000 + delta.microseconds // 1_000


def requirement_phase_durations(
    run: models.Run, fallback: models.WorkflowDefinition
) -> tuple[int, int, int]:
    measured = requirement_phase_measurements(run, fallback)
    return measured.clarification, measured.development, measured.test


def requirement_phase_measurements(
    run: models.Run, fallback: models.WorkflowDefinition
) -> PhaseMeasurements:
    result = PhaseMeasurements()
    workflow = run.workflow_snapshot
    frozen_definition = workflow.id != ""
    if workflow.id == "":
        workflow = fallback
    definitions = {node.id: node for node in workflow.nodes}
    lane = infer_sop_lane(workflow)
    for node_id, node_run in (run.nodes or {}).items():
        if node_run is None or node_run.started_at is None:
            continue
        definition = definitions.get(node_id, models.WorkflowNode())
        # A composed LOOP node encloses its child Run; counting both would
        # duplicate the same wall-clock time in requirement phase totals.
        if definition.type == "sop":
            continue
        stage, source = node_metric_stage(node_id, definition, lane, frozen_definition)
        started = _utc_naive(node_run.started_at)
        if started is None:
            continue
        if stage == "clarification" and (
            result.clarification_start is None or started < result.clarification_start
        ):
            result.clarification_start, result.clarification_start_source = started, source
        if stage == "development" and (
            result.development_start is None or started < result.development_start
        ):
            result.development_start, result.development_start_source = started, source
        finished = _utc_naive(node_run.finished_at)
        if finished is None or finished < started:
            continue
        duration = _milliseconds(started, finished)
        if stage == "clarification":
            result.clarification += duration
            result.samples.clarification += 1
        elif stage == "development":
            result.development += duration
            result.samples.development += 1
        elif stage == "testing":
            result.test += duration
            result.samples.testing += 1
        else:
            if stage != "none":
                result.unclassified += 1
            continue
        if source == "inferred":
            result.samples.inferred += 1
        result.evidence.append(
            models.AnalyticsPhaseEvidence(
                run_id=run.id,
                node_id=node_id,
                stage=stage,
                source=source,
                duration_ms=duration,
            )
        )
    result.evidence.sort(key=lambda item: (item.run_id, item.node_id))
    return result


def node_metric_stage(
    node_id: str, definition: models.WorkflowNode, lane: str, frozen_definition: bool
) -> tuple[str, str]:
    stage = (definition.metric_stage or "").strip()
    if stage == "":
        return infer_legacy_metric_stage(node_id, definition.name, lane), "inferred"
    if not frozen_definition:
        return stage, "inferred"
    return stage, "explicit"


def infer_legacy_metric_stage(node_id: str, name: str, lane: str) -> str:
    text_value = (f"{node_id} {name}").strip().lower()
    if (
        "澄清" in text_value
        or "需求确认" in text_value
        or "clarif" in text_value
        or "requirement-shaping" in text_value
    ):
        return "clarification"
    if (
        "测试" in text_value
        or "验证" in text_value
        or "验收" in text_value
        or "test" in text_value
        or "verify" in text_value
        or " qa" in text_value
    ):
        return "testing"
    if (
        "研发" in text_value
        or "开发" in text_value
        or "前端" in text_value
        or "后端" in text_value
        or "implement" in text_value
        or "coding" in text_value
        or "frontend" in text_value
        or "backend" in text_value
    ):
        return "development"
    if lane in (SOPLaneProduct, SOPLaneDesign):
        return "clarification"
    return ""


# ---------------------------------------------------------------------------
# Execution context and integration lock helpers


def issue_id_from_execution_context(raw: str) -> str:
    text_value = (raw or "").strip()
    if text_value == "":
        return ""
    try:
        payload = json.loads(text_value)
    except (TypeError, ValueError):
        return ""
    try:
        ctx = models.TelemetryContext.from_wire(payload)
    except (TypeError, ValueError, KeyError, AttributeError):
        return ""
    return (ctx.issue_id or "").strip()


def integration_lock_name(repository_id: str) -> str:
    """Fit MySQL's 64-character lock name limit."""
    identifier = (repository_id or "").strip()
    if identifier == "":
        identifier = "_"
    name = "agentflow:integrate:" + identifier
    if len(name.encode("utf-8")) <= 64:
        return name
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:40]
    return "agentflow:integrate:" + digest


_local_integration_locks: dict[str, asyncio.Lock] = {}
_local_integration_guard = threading.Lock()


class DeliveryRepo:
    """Delivery state machine over ``mr_delivery_states`` and issue MR links."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        issues,
        tasks,
        catalog,
        runs,
        projects,
    ) -> None:
        self.engine = engine
        self.issues = issues
        self.tasks = tasks
        self.catalog = catalog
        self.runs = runs
        # The projects domain is reached through ``r.catalog.projects``;
        # :class:`CatalogRepo` has no projects repo, so it is injected explicitly.
        self.projects = projects

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    async def _mr_delivery_state_conn(
        self, conn, project: str, iid: int, *, for_update: bool = False
    ) -> models.MRDeliveryState | None:
        sql = (
            f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states "
            "WHERE mr_project = :project AND mr_iid = :iid"
        )
        if for_update:
            sql += self._lock()
        row = (
            await conn.execute(text(sql), {"project": project, "iid": iid})
        ).first()
        if row is None:
            return None
        return mr_delivery_row(row._mapping)

    async def mr_delivery_state(
        self, project: str, iid: int
    ) -> models.MRDeliveryState | None:
        async with self.engine.connect() as conn:
            return await self._mr_delivery_state_conn(conn, project, iid)

    # ------------------------------------------------------------------
    # State CRUD

    async def ensure_mr_delivery_state(
        self, project: str, iid: int, url: str, issue_id: str
    ) -> None:
        """Register or refresh the link between an MR and an issue."""
        if project == "" or iid <= 0:
            return
        url = (url or "").strip()
        issue_id = (issue_id or "").strip()
        now = utc_now()
        async with self.engine.begin() as conn:
            existing = await self._mr_delivery_state_conn(
                conn, project, iid, for_update=True
            )
            if existing is None:
                await insert_ignore(
                    conn,
                    "mr_delivery_states",
                    mr_delivery_row_values(
                        models.MRDeliveryState(
                            mr_project=project,
                            mriid=iid,
                            mrurl=url,
                            state="unknown",
                            issue_id=issue_id,
                        ),
                        now,
                    ),
                    is_mysql=self._is_mysql(),
                )
                return
            original_url, original_issue_id = existing.mrurl, existing.issue_id
            if url != "":
                existing.mrurl = url
            if (
                existing.issue_id == issue_id
                or is_baseline_promote_issue_id(issue_id)
                or is_baseline_promote_issue_id(existing.issue_id)
            ):
                # Keep the stored issue and never demote the baseline marker.
                pass
            elif issue_id != "":
                existing.issue_id = issue_id
            if existing.mrurl == original_url and existing.issue_id == original_issue_id:
                return
            await upsert(
                conn,
                "mr_delivery_states",
                mr_delivery_row_values(existing, now),
                is_mysql=self._is_mysql(),
            )

    async def set_mr_delivery_registered_by(
        self, project: str, iid: int, user_id: int
    ) -> None:
        if project == "" or iid <= 0 or user_id <= 0:
            return
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE mr_delivery_states SET registered_by = :user_id "
                    "WHERE mr_project = :project AND mr_iid = :iid "
                    "AND registered_by IS NULL"
                ),
                {"user_id": user_id, "project": project, "iid": iid},
            )

    async def update_mr_delivery_state(
        self,
        project: str,
        iid: int,
        state: str,
        target_branch: str,
        merged_at: dt.datetime | None,
        checked_at: dt.datetime | None,
    ) -> None:
        if project == "" or iid <= 0:
            return
        state = (state or "").strip()
        if state == "":
            state = "unknown"
        target_branch = normalize_branch_name(target_branch)
        if _utc_naive(checked_at) is None:
            checked_at = utc_now()
        await self.record_mr_state(project, iid, state, target_branch, merged_at, checked_at)
        classified = await self.classify_mr_delivery(
            models.MRDeliveryState(
                mr_project=project, state=state, target_branch=target_branch
            )
        )
        existing = await self.mr_delivery_state(project, iid)
        if existing is None:
            return
        if is_baseline_promote_issue_id(existing.issue_id):
            if classified == "merged":
                return await self.promote_integrated_issues_if_baseline_landed(
                    project, checked_at
                )
            return
        if existing.issue_id != "":
            if not await self.should_write_issue_delivery_from_mr(
                existing.issue_id, existing.mrurl
            ):
                return
            if classified == "merged":
                return await self.mark_issue_delivered(
                    existing.issue_id, existing.mrurl, checked_at
                )
            return await self.sync_issue_mr_state(
                existing.issue_id, existing.mrurl, classified
            )

    async def record_mr_state(
        self,
        project: str,
        iid: int,
        state: str,
        target_branch: str,
        merged_at: dt.datetime | None,
        checked_at: dt.datetime | None,
    ) -> None:
        """Store a looked-up Gongfeng state without touching issues."""
        values: dict[str, Any] = {
            "state": state,
            "target_branch": normalize_branch_name(target_branch),
            "checked_at": time_ptr(_utc_naive(checked_at)),
            "updated_at": time_ptr(utc_now()),
        }
        if state != "merged":
            values["merged_at"] = None
        elif _utc_naive(merged_at) is not None:
            # A response without a timestamp must not erase an authoritative time.
            values["merged_at"] = time_ptr(merged_at)
        params: dict[str, Any] = dict(values)
        params["mr_project"] = project
        params["mr_iid"] = iid
        sets = ", ".join(f"{name} = :{name}" for name in values)
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    f"UPDATE mr_delivery_states SET {sets} "
                    "WHERE mr_project = :mr_project AND mr_iid = :mr_iid"
                ),
                params,
            )

    # ------------------------------------------------------------------
    # Mark / reopen

    async def mark_issue_delivered(
        self, issue_id: str, mr_url: str, delivered_at: dt.datetime | None
    ) -> None:
        return await self._mark_issue_delivered(
            issue_id, single_delivery_mr(mr_url), delivered_at, False
        )

    async def mark_issue_delivered_from_sop(
        self, issue_id: str, mr_url: str, delivered_at: dt.datetime | None
    ) -> None:
        return await self.mark_issue_delivered_from_sop_mrs(
            issue_id, single_delivery_mr(mr_url), delivered_at
        )

    async def mark_issue_delivered_from_sop_mrs(
        self,
        issue_id: str,
        mrs: list[models.DeliveryMR],
        delivered_at: dt.datetime | None,
    ) -> None:
        return await self._mark_issue_delivered(issue_id, mrs, delivered_at, True)

    async def _mark_issue_delivered(
        self,
        issue_id: str,
        mrs: list[models.DeliveryMR],
        delivered_at: dt.datetime | None,
        from_sop: bool,
    ) -> None:
        issue_id = (issue_id or "").strip()
        if issue_id == "":
            return
        loaded = await self.issues.issue(issue_id)
        if loaded is None:
            return
        issue = copy.deepcopy(loaded)
        if _utc_naive(delivered_at) is None:
            delivered_at = utc_now()
        if issue_delivery_skipped(issue, mrs, delivered_at, from_sop):
            return
        issue.delivery_state = "merged"
        if mrs and (from_sop or len(issue_delivery_mr_list(issue)) == 0):
            registered: list[models.DeliveryMR] = []
            for mr in mrs:
                state = await self.register_delivery_mr(issue.id, mr, delivered_at)
                registered.append(replace(mr, state=state))
            set_issue_delivery_mrs(issue, registered)
        else:
            for mr in mrs:
                set_issue_delivery_mr_state(
                    issue, mr.url, await self.lookup_mr_delivery_state(mr.url)
                )
            if from_sop:
                current = issue_delivery_mr_list(issue)
                refreshed = [
                    replace(mr, state=await self.lookup_mr_delivery_state(mr.url))
                    for mr in current
                ]
                set_issue_delivery_mrs(issue, refreshed)
        issue.delivery_updated_at = _utc_naive(delivered_at)
        if issue.status != "closed":
            issue.status = "done"
        issue.automation_state = "ignored"
        await self.issues.put_issue(issue)

    async def register_delivery_mr(
        self, issue_id: str, mr: models.DeliveryMR, at: dt.datetime | None
    ) -> str:
        project, iid = mr.project, mr.iid
        if project == "" or iid <= 0:
            parsed_project, parsed_iid, _, ok = parse_delivery_mr_url(mr.url)
            if ok:
                project, iid = parsed_project, parsed_iid
        if project == "" or iid <= 0:
            return "unknown"
        await self.ensure_mr_delivery_state(project, iid, mr.url, issue_id)
        state = (mr.gongfeng_state or "").strip()
        if state != "":
            await self.record_mr_state(project, iid, state, mr.target_branch, None, at)
        return await self.lookup_mr_delivery_state(mr.url)

    async def reopen_delivered_issue(self, issue_id: str) -> models.Issue:
        loaded = await self.issues.issue((issue_id or "").strip())
        if loaded is None:
            raise DeliveryError("issue not found")
        issue = copy.deepcopy(loaded)
        if (issue.status or "").casefold() != "closed" and not issue_delivery_locked(issue):
            raise DeliveryError("工作项尚未完成交付，无需重新打开")
        if issue_tracker_closed(issue):
            raise DeliveryError("外部工作项仍处于关闭状态，请先在外部系统重新打开")
        if issue_delivery_locked(issue):
            issue.delivery_state = "reopened"
        issue.delivery_updated_at = utc_now()
        issue.status = "todo"
        issue.close_source = ""
        issue.automation_state = "eligible"
        await self.issues.put_issue(issue)
        stored = await self.issues.issue(issue.id)
        return stored if stored is not None else models.Issue()

    # ------------------------------------------------------------------
    # Reconcile / promote

    async def reconcile_merged_mr_deliveries(self) -> None:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states "
                        "WHERE state = 'merged' AND issue_id <> '' "
                        "AND issue_id <> :baseline"
                    ),
                    {"baseline": BaselinePromoteIssueID},
                )
            ).fetchall()
        items: list[tuple[str, str, dt.datetime | None]] = []
        for row in rows:
            item = mr_delivery_row(row._mapping)
            if await self.classify_mr_delivery(item) != "merged":
                continue
            at = item.updated_at
            if item.checked_at is not None:
                at = item.checked_at
            items.append((item.issue_id, item.mrurl, at))
        for issue_id, mr_url, at in items:
            await self.mark_issue_delivered(issue_id, mr_url, at)

    async def reconcile_unlinked_delivery_mrs(self) -> None:
        now = utc_now()
        for issue in await self.issues.issues():
            if not issue_delivery_locked(issue) or len(issue_delivery_mr_list(issue)) > 0:
                continue
            recovered = await self.recover_unlinked_delivery_mrs(issue)
            if not recovered:
                continue
            refreshed = [
                replace(mr, state=await self.register_delivery_mr(issue.id, mr, now))
                for mr in recovered
            ]
            set_issue_delivery_mrs(issue, refreshed)
            await self.issues.put_issue(issue)

    async def reconcile_completed_deliveries(self) -> None:
        for issue in await self.issues.issues():
            if issue_delivery_locked(issue) or (issue.delivery_state or "").casefold() == "reopened":
                continue
            task_id = (issue.latest_task_id or "").strip()
            if task_id == "":
                continue
            task = await self.tasks.task(task_id)
            if task is None or task.status != "completed" or (task.run_id or "").strip() == "":
                continue
            run = await self.runs.run(task.run_id)
            if run is None or run.status != "succeeded":
                continue
            at = run.updated_at
            if _utc_naive(at) is None:
                at = utc_now()
            await self._mark_issue_delivered(
                issue.id, resolve_run_delivery_mrs(run, None), at, False
            )

    async def reconcile_delivery_mr_states(self) -> None:
        for issue in await self.issues.issues():
            if not issue_delivery_locked(issue):
                continue
            current = issue_delivery_mr_list(issue)
            if not current:
                if issue.delivery_mr_state != "":
                    issue.delivery_mr_state = ""
                    await self.issues.put_issue(issue)
                continue
            for index, mr in enumerate(current):
                state = await self.lookup_mr_delivery_state(mr.url)
                # Keep a mainline label after the baseline → default MR landed.
                if state == "" or keep_mainline_delivery_label(mr.state, state):
                    continue
                current[index] = replace(mr, state=state)
            before = copy.deepcopy(issue)
            set_issue_delivery_mrs(issue, current)
            if delivery_mr_fields_equal(before, issue):
                continue
            await self.issues.put_issue(issue)
        return await self.reconcile_baseline_promote_deliveries()

    async def promote_issue_to_mainline(
        self, issue_id: str, mr_url: str, at: dt.datetime | None
    ) -> None:
        issue_id = (issue_id or "").strip()
        if issue_id == "":
            return
        loaded = await self.issues.issue(issue_id)
        if loaded is None:
            return
        issue = copy.deepcopy(loaded)
        if (issue.delivery_state or "").casefold() == "reopened":
            return
        if _utc_naive(at) is None:
            at = utc_now()
        changed = False
        if issue.delivery_state != "merged":
            issue.delivery_state = "merged"
            if issue.status != "closed":
                issue.status = "done"
            issue.automation_state = "ignored"
            changed = True
        before = copy.deepcopy(issue)
        trimmed = (mr_url or "").strip()
        if trimmed != "":
            set_issue_delivery_mr_state(issue, trimmed, "merged")
        elif len(issue_delivery_mr_list(issue)) == 0:
            issue.delivery_mr_state = "merged"
        if not delivery_mr_fields_equal(before, issue):
            changed = True
        if _after(at, issue.delivery_updated_at):
            issue.delivery_updated_at = _utc_naive(at)
            changed = True
        if not changed:
            return
        await self.issues.put_issue(issue)

    async def promote_integrated_issues_if_baseline_landed(
        self, project: str, checked_at: dt.datetime | None
    ) -> None:
        return None

    async def reconcile_baseline_promote_deliveries(self) -> None:
        return None

    async def promote_integrated_issues(
        self, project: str, promote_at: dt.datetime
    ) -> None:
        seen: set[str] = set()
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states "
                        "WHERE mr_project = :project AND issue_id <> '' "
                        "AND issue_id <> :baseline"
                    ),
                    {"project": project, "baseline": BaselinePromoteIssueID},
                )
            ).fetchall()
        for row in rows:
            item = mr_delivery_row(row._mapping)
            if is_baseline_promote_issue_id(item.issue_id):
                continue
            at = item.updated_at
            if item.checked_at is not None:
                at = item.checked_at
            if (
                await self.classify_mr_delivery(
                    models.MRDeliveryState(
                        mr_project=project,
                        state=item.state,
                        target_branch=item.target_branch,
                    )
                )
                != "integrated"
            ):
                continue
            if not work_landed_with_promote(at, promote_at):
                continue
            await self.promote_issue_to_mainline(item.issue_id, item.mrurl, promote_at)
            seen.add(item.issue_id)
        for issue in await self.issues.issues():
            if issue.id in seen:
                continue
            if not work_landed_with_promote(issue.delivery_updated_at, promote_at):
                continue
            for mr in issue_delivery_mr_list(issue):
                if (mr.state or "").casefold() != "integrated":
                    continue
                issued_project, _, _, ok = parse_delivery_mr_url(mr.url)
                if not ok or issued_project.strip().casefold() != project.strip().casefold():
                    continue
                await self.promote_issue_to_mainline(issue.id, mr.url, promote_at)

    async def recover_unlinked_delivery_mrs(
        self, issue: models.Issue
    ) -> list[models.DeliveryMR]:
        if self.tasks is None or self.runs is None:
            return []
        task_id = (issue.latest_task_id or "").strip()
        if task_id == "":
            return []
        task = await self.tasks.task(task_id)
        if task is None or (task.run_id or "").strip() == "":
            return []
        run = await self.runs.run(task.run_id)
        if run is None or run.status != "succeeded":
            return []
        return resolve_run_delivery_mrs(run, None)

    async def merged_work_mrs(
        self, project: str
    ) -> list[models.MRDeliveryState] | None:
        project = (project or "").strip()
        if project == "":
            return None
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states "
                        "WHERE mr_project = :project AND state = 'merged' "
                        "AND issue_id <> '' AND issue_id <> :baseline"
                    ),
                    {"project": project, "baseline": BaselinePromoteIssueID},
                )
            ).fetchall()
        return [mr_delivery_row(row._mapping) for row in rows]

    async def apply_default_branch_landing(
        self, issue_id: str, mr_url: str, on_default: bool
    ) -> None:
        if on_default:
            return await self.promote_issue_to_mainline(issue_id, mr_url, utc_now())
        return await self.demote_issue_to_baseline(issue_id, mr_url)

    async def demote_issue_to_baseline(self, issue_id: str, mr_url: str) -> None:
        loaded = await self.issues.issue((issue_id or "").strip())
        if loaded is None or (loaded.delivery_state or "").casefold() == "reopened":
            return
        issue = copy.deepcopy(loaded)
        mr_url = (mr_url or "").strip()
        if mr_url == "" or (issue.delivery_mr_state or "").casefold() != "merged":
            return
        before = copy.deepcopy(issue)
        if not set_issue_delivery_mr_state(issue, mr_url, "integrated"):
            return
        if delivery_mr_fields_equal(before, issue):
            return
        await self.issues.put_issue(issue)

    # ------------------------------------------------------------------
    # MR lookup / classification

    async def lookup_mr_delivery_state(self, mr_url: str) -> str:
        project, iid, _, ok = parse_delivery_mr_url(mr_url)
        if not ok:
            return ""
        states = await self.mr_delivery_states_map(
            [models.MRDeliveryKey(project=project, iid=iid)]
        )
        state = states.get((project, iid))
        if state is not None:
            classified = await self.classify_mr_delivery(state)
            if classified != "":
                return classified
        return "unknown"

    async def classify_mr_delivery(self, state: models.MRDeliveryState) -> str:
        default_branch, integrate = await self.branch_context_for_mr_project(
            state.mr_project
        )
        return classify_mr_delivery_state(
            state.state, state.target_branch, default_branch, integrate
        )

    async def branch_context_for_mr_project(
        self, project: str
    ) -> tuple[str, str]:
        integrate = DefaultIntegrateBranch
        project = (project or "").strip()
        if project == "":
            return "", integrate
        for repository in await self.catalog.repositories():
            if (repository.gongfeng_project_id or "").strip().casefold() == project.casefold():
                return (
                    (repository.default_branch or "").strip(),
                    (repository.integrate_branch or "").strip(),
                )
        return "", integrate

    async def should_write_issue_delivery_from_mr(
        self, issue_id: str, mr_url: str
    ) -> bool:
        issue = await self.issues.issue((issue_id or "").strip())
        if issue is None:
            return False
        if len(issue_delivery_mr_list(issue)) == 0:
            return True
        return issue_has_delivery_mr(issue, mr_url)

    async def sync_issue_mr_state(self, issue_id: str, mr_url: str, state: str) -> None:
        loaded = await self.issues.issue((issue_id or "").strip())
        if loaded is None:
            return
        if not await self.should_write_issue_delivery_from_mr(loaded.id, mr_url):
            return
        state = (state or "").strip()
        if (mr_url or "").strip() == "" or state == "":
            return
        issue = copy.deepcopy(loaded)
        before = copy.deepcopy(issue)
        set_issue_delivery_mr_state(issue, mr_url, state)
        if delivery_mr_fields_equal(before, issue):
            return
        await self.issues.put_issue(issue)

    # ------------------------------------------------------------------
    # Batch reads

    async def mr_delivery_states_map(
        self, keys: list[models.MRDeliveryKey]
    ) -> dict[tuple[str, int], models.MRDeliveryState]:
        out: dict[tuple[str, int], models.MRDeliveryState] = {}
        if not keys:
            return out
        conditions: list[str] = []
        params: dict[str, Any] = {}
        for index, key in enumerate(keys):
            if key.project == "" or key.iid <= 0:
                continue
            conditions.append(f"(mr_project = :project{index} AND mr_iid = :iid{index})")
            params[f"project{index}"] = key.project
            params[f"iid{index}"] = key.iid
        if not conditions:
            return out
        sql = (
            f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states WHERE "
            + " OR ".join(conditions)
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(sql), params)).fetchall()
        for row in rows:
            item = mr_delivery_row(row._mapping)
            out[(item.mr_project, item.mriid)] = item
        return out

    async def mr_delivery_states_needing_refresh(
        self, stale_before: dt.datetime
    ) -> list[models.MRDeliveryState]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states "
                        "WHERE (state NOT IN ('merged', 'closed') "
                        "OR (state = 'merged' AND (target_branch = '' OR merged_at IS NULL))) "
                        "AND (checked_at IS NULL OR checked_at < :stale) "
                        "ORDER BY checked_at IS NULL DESC, checked_at ASC"
                    ),
                    {"stale": time_ptr(_utc_naive(stale_before))},
                )
            ).fetchall()
        return [mr_delivery_row(row._mapping) for row in rows]

    async def list_mr_delivery_states(self) -> list[models.MRDeliveryState]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {MR_DELIVERY_COLUMNS} FROM mr_delivery_states "
                        "ORDER BY updated_at DESC"
                    )
                )
            ).fetchall()
        return [mr_delivery_row(row._mapping) for row in rows]

    # ------------------------------------------------------------------
    # Artifact discovery

    async def mr_artifact_run_id_expression(self) -> str:
        const_artifact_run_id = "run_artifacts.run_id"
        if not self._is_mysql():
            return const_artifact_run_id
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT r.character_set_name AS run_charset, "
                        "r.collation_name AS run_collation, "
                        "a.character_set_name AS artifact_charset, "
                        "a.collation_name AS artifact_collation "
                        "FROM information_schema.columns AS r "
                        "JOIN information_schema.columns AS a "
                        "ON a.table_schema = r.table_schema "
                        "WHERE r.table_schema = DATABASE() "
                        "AND r.table_name = 'runs' AND r.column_name = 'id' "
                        "AND a.table_name = 'run_artifacts' AND a.column_name = 'run_id'"
                    )
                )
            ).first()
        if row is None:
            raise DeliveryError("read MR delivery join collations: no columns")
        mapping = row._mapping
        run_charset = row_str(mapping, "run_charset")
        run_collation = row_str(mapping, "run_collation")
        artifact_charset = row_str(mapping, "artifact_charset")
        artifact_collation = row_str(mapping, "artifact_collation")
        if run_collation == artifact_collation:
            return const_artifact_run_id
        collation = "utf8mb4_unicode_ci"
        if run_charset == artifact_charset or run_charset == "utf8mb4":
            if not _valid_collation_name(run_collation):
                raise DeliveryError(
                    f'invalid MR delivery run ID collation "{run_collation}"'
                )
            collation = run_collation
        expression = const_artifact_run_id
        if run_charset != artifact_charset and artifact_charset != "utf8mb4":
            expression = "CONVERT(" + const_artifact_run_id + " USING utf8mb4)"
        return expression + " COLLATE " + collation

    async def discover_mr_delivery_states_from_artifacts(self) -> None:
        run_id_join = await self.mr_artifact_run_id_expression()
        sql = (
            "SELECT r.execution_context AS execution_context, "
            "run_artifacts.name AS name, run_artifacts.node_id AS node_id, "
            "run_artifacts.content AS content "
            "FROM run_artifacts JOIN runs r ON r.id = " + run_id_join + " "
            "WHERE run_artifacts.content LIKE :like "
            "AND (run_artifacts.name IN ('mr-body', 'e2e-report', 'closeout') "
            "OR run_artifacts.node_id = 'mr' OR run_artifacts.name LIKE '%mr%') "
            "AND run_artifacts.name NOT LIKE '%patch%' "
            "AND run_artifacts.name NOT LIKE '%diff%'"
        )
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(text(sql), {"like": "%merge_requests/%"})
            ).fetchall()
        seen: dict[str, dict[str, Any]] = {}
        for row in rows:
            mapping = row._mapping
            name = row_str(mapping, "name")
            node_id = row_str(mapping, "node_id")
            priority = mr_artifact_priority(name, "", node_id)
            if priority <= 0:
                continue
            issue_id = issue_id_from_execution_context(
                row_str(mapping, "execution_context")
            )
            for ref in parse_gongfeng_mrs(row_str(mapping, "content")):
                key = f"{ref.project}#{ref.iid}"
                current = seen.get(key)
                if current is not None and (
                    current["priority"] > priority
                    or (current["priority"] == priority and len(current["url"]) >= len(ref.url))
                ):
                    continue
                seen[key] = {
                    "project": ref.project,
                    "iid": ref.iid,
                    "url": ref.url,
                    "issue_id": issue_id,
                    "priority": priority,
                }
        for item in seen.values():
            await self.ensure_mr_delivery_state(
                item["project"], item["iid"], item["url"], item["issue_id"]
            )

    # ------------------------------------------------------------------
    # Analytics overlay

    async def apply_mr_delivery_states(
        self,
        items: list[models.AnalyticsDelivery],
        mrs_by_issue: dict[str, list[MRRef]],
        issues: dict[str, models.Issue],
    ) -> None:
        if not items:
            return
        key_set: set[tuple[str, int]] = set()
        ensured: set[str] = set()

        async def ensure(project: str, iid: int, url: str, issue_id: str) -> None:
            if project == "" or iid <= 0:
                return
            ensure_key = f"{project}\x00{iid}\x00{url}\x00{issue_id}"
            if ensure_key not in ensured:
                await self.ensure_mr_delivery_state(project, iid, url, issue_id)
                ensured.add(ensure_key)
            key_set.add((project, iid))

        for item in items:
            for ref in mrs_by_issue.get(item.issue_id, []):
                await ensure(ref.project, ref.iid, ref.url, item.issue_id)
            await ensure(item.mr_project, item.mriid, item.mrurl, item.issue_id)
        if not key_set:
            for item in items:
                issue = issues.get(item.issue_id)
                if issue is not None:
                    item.mr_state = effective_analytics_mr_state(
                        item.mr_state, issue.delivery_mr_state
                    )
                finalize_analytics_delivery(item)
            return
        keys = [
            models.MRDeliveryKey(project=project, iid=iid)
            for project, iid in key_set
        ]
        states = await self.mr_delivery_states_map(keys)
        repositories = await self.catalog.repositories()

        def classify(state: models.MRDeliveryState) -> str:
            default_branch, integrate = "", DefaultIntegrateBranch
            for repository in repositories:
                if (
                    (repository.gongfeng_project_id or "").strip().casefold()
                    == (state.mr_project or "").strip().casefold()
                ):
                    default_branch = (repository.default_branch or "").strip()
                    integrate = (repository.integrate_branch or "").strip()
                    break
            return classify_mr_delivery_state(
                state.state, state.target_branch, default_branch, integrate
            )

        for item in items:
            prefer_project, prefer_iid = "", 0
            issue = issues.get(item.issue_id)
            if issue is not None:
                project, iid, _, ok = parse_delivery_mr_url(issue.delivery_mrurl)
                if ok:
                    prefer_project, prefer_iid = project, iid
            own = issue_delivery_mr_list(issue) if issue is not None else []
            best: MRRef | None = None
            best_state = ""
            item.mrs = []
            seen: set[tuple[str, int]] = set()
            for ref in mrs_by_issue.get(item.issue_id, []):
                if ref.project == "" or ref.iid <= 0:
                    continue
                state = states.get((ref.project, ref.iid))
                mr = models.DeliveryMR(
                    project=ref.project,
                    iid=ref.iid,
                    url=ref.url,
                    state="unknown",
                    target_branch=state.target_branch if state is not None else "",
                )
                if state is not None:
                    mr.state = classify(state)
                mr.state = overlay_issue_mr_state(mr.state, mr.url, own)
                dedupe_key = (ref.project.lower(), ref.iid)
                if dedupe_key not in seen:
                    item.mrs.append(mr)
                    seen.add(dedupe_key)
                if state is None:
                    continue
                classified = classify(state)
                if classified == "":
                    continue
                if best is None or better_analytics_mr(
                    prefer_project, prefer_iid, best, best_state, ref, classified
                ):
                    best = ref
                    best_state = classified
            if best is not None and analytics_mr_rank(best_state) > 0:
                item.mr_project = best.project
                item.mriid = best.iid
                if best.url != "":
                    item.mrurl = best.url
                item.mr_state = best_state
            elif item.mr_project != "" and item.mriid > 0:
                state = states.get((item.mr_project, item.mriid))
                if state is not None:
                    # An unknown lookup must not downgrade an existing label.
                    classified = classify(state)
                    if classified != "" and classified != "unknown":
                        item.mr_state = classified
            if issue is not None:
                item.mr_state = effective_analytics_mr_state(
                    item.mr_state, issue.delivery_mr_state
                )
            finalize_analytics_delivery(item)

    # ------------------------------------------------------------------
    # Integration lock

    async def lock_integration(
        self, repository_id: str, wait: dt.timedelta
    ):
        """Serialize merges into a repository's integration branch."""
        name = integration_lock_name(repository_id)
        if not self._is_mysql():
            with _local_integration_guard:
                lock = _local_integration_locks.get(name)
                if lock is None:
                    lock = asyncio.Lock()
                    _local_integration_locks[name] = lock
            await lock.acquire()

            async def release_local() -> None:
                lock.release()

            return release_local
        conn = await self.engine.connect()
        try:
            got = (
                await conn.execute(
                    text("SELECT GET_LOCK(:name, :wait)"),
                    {"name": name, "wait": int(wait.total_seconds())},
                )
            ).scalar()
        except Exception:
            await conn.close()
            raise
        if got != 1:
            await conn.close()
            raise DeliveryError(
                f"等待仓库 {repository_id} 的合入锁超时（{_go_duration(wait)}）"
            )

        async def release() -> None:
            try:
                await conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
            finally:
                await conn.close()

        return release


__all__ = [
    "DeliveryError",
    "DeliveryRepo",
    "MRRef",
    "PhaseMeasurements",
    "better_analytics_mr",
    "delivery_mr_fields_equal",
    "infer_legacy_metric_stage",
    "integration_lock_name",
    "issue_delivery_skipped",
    "issue_id_from_execution_context",
    "mr_delivery_row",
    "mr_delivery_row_values",
    "node_metric_stage",
    "overlay_issue_mr_state",
    "requirement_phase_durations",
    "requirement_phase_measurements",
    "single_delivery_mr",
]