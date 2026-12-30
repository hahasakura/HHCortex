"""Dashboard statistics and coding outcome analytics helpers."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from hhcortex.domain import models
from hhcortex.domain.constants import RunKindWorkspace
from hhcortex.domain.mr import (
    aggregate_delivery_mr_state,
    classify_mr_delivery_state,
    gongfeng_mr_url,
    issue_delivery_mr_list,
    same_gongfeng_mr,
)
from hhcortex.domain.project import run_project_id
from hhcortex.domain.run import run_historical_group, run_is_workspace

from ._db import execution_context_json_text, payload_value, time_ptr
from ._rows import row_int, row_str, row_time
from .analytics_common import (
    analytics_activity_in_window,
    analytics_is_requirement_issue,
    analytics_issue_matches_source,
    analytics_matches_project,
    analytics_run_execution_duration,
    analytics_run_in_window,
    analytics_run_matches_user,
    analytics_sop_cohort_run,
    analytics_trend_bucket,
    analytics_waits_for_approval,
    analytics_week_hour_location,
    is_zero,
    percentile,
    to_utc_aware,
    utc_naive,
)
from .runs import run_from_row

DASHBOARD_BATCH = 500


@dataclass
class RunSignals:
    tool_succeeded: int = 0
    tool_failed: int = 0
    interventions: int = 0
    by_node: dict[str, models.AnalyticsHumanCounts] = field(default_factory=dict)


@dataclass
class CodingState:
    with_mr: bool = False
    delivered: bool = False
    missing_merge_time: bool = False


def _snapshot_json_column(is_mysql: bool) -> str:
    if is_mysql:
        return (
            "JSON_OBJECT('collaborationMode', "
            "JSON_UNQUOTE(JSON_EXTRACT(snapshot, '$.collaborationMode'))) AS snapshot"
        )
    return (
        "json_object('collaborationMode', "
        "json_extract(snapshot, '$.collaborationMode')) AS snapshot"
    )


def _mapping(row: Any) -> Mapping[str, Any]:
    return row._mapping if hasattr(row, "_mapping") else row


def add_analytics_coding_outcome(
    out: models.AnalyticsCodingOutcome, state: CodingState
) -> None:
    out.issues += 1
    if state.with_mr:
        out.with_mr += 1
    if state.delivered:
        out.delivered += 1


def apply_analytics_sop_durations(
    out: models.AnalyticsSOPPerformance, durations: list[int]
) -> None:
    out.measured_runs = len(durations)
    total = sum(durations)
    if durations:
        out.average_execution_duration_ms = total // len(durations)
        out.p95_execution_duration_ms = percentile(durations, 95)


def analytics_dashboard_signal_ids(
    runs: list[models.Run],
    filter: models.AnalyticsFilter,
    issues: dict[str, models.Issue],
    ids: list[str],
) -> list[str]:
    out = list(ids)
    by_id: dict[str, models.Run] = {}
    eligible: dict[str, bool] = {}
    included: set[str] = set(ids)
    for run in runs:
        by_id[run.id] = run
        issue = issues.get((run.execution_context.issue_id or "").strip())
        eligible[run.id] = analytics_sop_cohort_run(
            run, filter, issue if issue is not None else models.Issue()
        )
    for run in runs:
        if (
            run.id in included
            or run_is_workspace(run)
            or run_historical_group(run)
        ):
            continue
        root = run
        seen: set[str] = set()
        while (
            root.execution_context.parent_run_id != ""
            and root.id not in seen
        ):
            seen.add(root.id)
            parent = by_id.get(root.execution_context.parent_run_id)
            if parent is None:
                break
            root = parent
        if eligible.get(root.id, False):
            out.append(run.id)
            included.add(run.id)
    return out


class DashboardQueries:
    """Mixin providing analytics dashboard repository methods."""

    engine: Any

    def _is_mysql(self) -> bool:  # pragma: no cover - provided by AnalyticsRepo
        raise NotImplementedError

    async def analytics_coding_states(
        self, ids: Iterable[str], issues: dict[str, models.Issue]
    ) -> dict[str, CodingState]:
        out: dict[str, CodingState] = {}
        keys: list[str] = []
        for id in ids:
            issue = issues.get(id)
            mrs = issue_delivery_mr_list(issue) if issue is not None else []
            delivered = False
            delivery_state = ""
            if issue is not None:
                delivery_state = issue.delivery_state or ""
                delivered = delivery_state == "merged" or (
                    delivery_state == ""
                    and aggregate_delivery_mr_state(mrs) == "merged"
                )
            out[id] = CodingState(
                with_mr=len(mrs) > 0 or delivered, delivered=delivered
            )
            keys.append(id)
        if not keys:
            return out
        repositories = {}
        for repository in await self.catalog.repositories():
            repositories[(repository.gongfeng_project_id or "").strip().lower()] = repository
        for start in range(0, len(keys), DASHBOARD_BATCH):
            batch = keys[start : start + DASHBOARD_BATCH]
            names = ", ".join(f":k{i}" for i in range(len(batch)))
            params = {f"k{i}": value for i, value in enumerate(batch)}
            async with self.engine.connect() as conn:
                rows = list(
                    (
                        await conn.execute(
                            text(
                                "SELECT issue_id, mr_project, mr_iid, mr_url, state, "
                                "target_branch, merged_at FROM mr_delivery_states "
                                f"WHERE issue_id IN ({names})"
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
            by_issue: dict[str, list[models.DeliveryMR]] = {}
            for row in rows:
                issue_id = row_str(row, "issue_id")
                state = out.get(issue_id)
                if state is None:
                    state = CodingState()
                    out[issue_id] = state
                state.with_mr = True
                project = row_str(row, "mr_project")
                iid = row_int(row, "mr_iid")
                repository = repositories.get((project or "").strip().lower())
                classified = classify_mr_delivery_state(
                    row_str(row, "state"),
                    row_str(row, "target_branch"),
                    repository.default_branch if repository is not None else "",
                    repository.integrate_branch if repository is not None else "",
                )
                merged_at = row_time(row, "merged_at")
                if classified == "merged" and is_zero(merged_at):
                    state.missing_merge_time = True
                url = row_str(row, "mr_url")
                if url == "":
                    url = gongfeng_mr_url(project, iid)
                by_issue.setdefault(issue_id, []).append(
                    models.DeliveryMR(
                        project=project,
                        iid=iid,
                        url=url,
                        state=classified,
                    )
                )
                out[issue_id] = state
            for issue_id, mrs in by_issue.items():
                state = out[issue_id]
                issue = issues.get(issue_id)
                own = issue_delivery_mr_list(issue) if issue is not None else []
                for mr in own:
                    found = False
                    for recorded in mrs:
                        if same_gongfeng_mr(mr.url, recorded.url) or (
                            mr.project != ""
                            and mr.project.lower() == recorded.project.lower()
                            and mr.iid == recorded.iid
                        ):
                            found = True
                            break
                    if not found:
                        mrs.append(mr)
                        state.missing_merge_time = (
                            state.missing_merge_time or mr.state != "closed"
                        )
                delivery_state = issue.delivery_state if issue is not None else ""
                if delivery_state == "":
                    state.delivered = (
                        aggregate_delivery_mr_state(mrs) == "merged"
                    )
                out[issue_id] = state
        return out

    async def mr_merge_analytics(
        self,
        filter: models.AnalyticsFilter,
        issues: dict[str, models.Issue],
        runs: list[models.Run] | None = None,
    ) -> tuple[list[models.AnalyticsMRMerge], int]:
        items: list[models.AnalyticsMRMerge] = []
        if filter.project_ids is not None and len(filter.project_ids) == 0:
            return items, 0
        matching_runs: set[str] = set()
        if filter.workflow_id != "" or filter.user_id != "":
            if runs is None:
                run_filter = dataclasses.replace(filter, from_=None, to=None)
                runs = await self.runs.run_summaries_for(run_filter, "") or []
            for run in runs:
                issue_id = run.execution_context.issue_id
                issue = issues.get(issue_id)
                if analytics_run_matches_user(
                    run,
                    filter.user_id,
                    issue if issue is not None else models.Issue(),
                ):
                    matching_runs.add(issue_id)
        where = ["state = :state", "issue_id <> ''", "issue_id <> :baseline"]
        params: dict[str, Any] = {
            "state": "merged",
            "baseline": "__baseline_promote__",
        }
        if not is_zero(filter.from_):
            where.append("(merged_at IS NULL OR merged_at >= :from_at)")
            params["from_at"] = time_ptr(filter.from_)
        if not is_zero(filter.to):
            where.append("(merged_at IS NULL OR merged_at <= :to_at)")
            params["to_at"] = time_ptr(filter.to)
        sql = (
            "SELECT issue_id, mr_project, mr_iid, mr_url, state, target_branch, "
            "merged_at FROM mr_delivery_states WHERE "
            + " AND ".join(where)
            + " ORDER BY merged_at DESC, mr_project ASC, mr_iid ASC"
        )
        async with self.engine.connect() as conn:
            rows = list((await conn.execute(text(sql), params)).mappings().all())
        missing_time = 0
        empty_run = models.Run()
        for row in rows:
            issue_id = row_str(row, "issue_id")
            issue = issues.get(issue_id)
            if (
                issue is None
                or not analytics_matches_project(filter, issue.project_id)
                or not analytics_issue_matches_source(issue, filter.issue_source)
                or (
                    filter.requirements_only
                    and not analytics_is_requirement_issue(issue)
                )
            ):
                continue
            if (filter.workflow_id != "" or filter.user_id != "") and (
                issue.id not in matching_runs
                and not (
                    filter.workflow_id == ""
                    and analytics_run_matches_user(empty_run, filter.user_id, issue)
                )
            ):
                continue
            merged_at = row_time(row, "merged_at")
            if is_zero(merged_at):
                missing_time += 1
                continue
            project = row_str(row, "mr_project")
            iid = row_int(row, "mr_iid")
            url = row_str(row, "mr_url")
            if url == "":
                url = gongfeng_mr_url(project, iid)
            items.append(
                models.AnalyticsMRMerge(
                    mr_project=project,
                    mriid=iid,
                    mrurl=url,
                    target_branch=row_str(row, "target_branch"),
                    issue_id=issue.id,
                    title=issue.title,
                    merged_at=utc_naive(merged_at),
                )
            )
        return items, missing_time

    async def analytics_dashboard_signal_runs(
        self,
        runs: list[models.Run],
        filter: models.AnalyticsFilter,
        issues: dict[str, models.Issue],
    ) -> list[models.Run]:
        if (
            filter.user_id == ""
            and filter.workflow_id == ""
            and is_zero(filter.from_)
            and is_zero(filter.to)
        ):
            return list(runs)
        known: set[str] = set()
        visited: set[str] = set()
        frontier: list[str] = []
        for run in runs:
            known.add(run.id)
            issue = issues.get(run.execution_context.issue_id)
            if analytics_sop_cohort_run(
                run, filter, issue if issue is not None else models.Issue()
            ):
                frontier.append(run.id)
                visited.add(run.id)
        out = list(runs)
        snapshot = _snapshot_json_column(self._is_mysql())
        parent_expr = execution_context_json_text(
            "parentRunId", is_mysql=self._is_mysql()
        )
        while frontier:
            next_frontier: list[str] = []
            for start in range(0, len(frontier), DASHBOARD_BATCH):
                batch = frontier[start : start + DASHBOARD_BATCH]
                names = ", ".join(f":p{i}" for i in range(len(batch)))
                params = {f"p{i}": value for i, value in enumerate(batch)}
                sql = (
                    "SELECT id, kind, workflow_id, execution_context, created_at, "
                    f"{snapshot} FROM runs WHERE {parent_expr} IN ({names})"
                )
                async with self.engine.connect() as conn:
                    rows = list(
                        (await conn.execute(text(sql), params)).mappings().all()
                    )
                for row in rows:
                    run = run_from_row(row)
                    if run.id in visited:
                        continue
                    issue = issues.get(run.execution_context.issue_id)
                    project_id = run_project_id(
                        run, issue.project_id if issue is not None else ""
                    )
                    if not analytics_matches_project(filter, project_id):
                        continue
                    visited.add(run.id)
                    next_frontier.append(run.id)
                    if run.id not in known:
                        out.append(run)
                        known.add(run.id)
            frontier = next_frontier
        return out

    async def analytics_dashboard_deliveries(
        self,
        filter: models.AnalyticsFilter,
        issues: dict[str, models.Issue],
        visit: Callable[[Any, bool], None],
        all_time_runs: list[models.Run] | None = None,
        all_time_merges: list[models.AnalyticsMRMerge] | None = None,
    ) -> None:
        all_time = dataclasses.replace(filter, from_=None, to=None)
        mrs = all_time_merges
        if mrs is None:
            mrs, _ = await self.mr_merge_analytics(all_time, issues, all_time_runs)
        repositories = {}
        for repository in await self.catalog.repositories():
            repositories[(repository.gongfeng_project_id or "").strip().lower()] = repository
        last_merge: dict[str, Any] = {}
        candidates: list[str] = []
        candidate_set: set[str] = set()
        for mr in mrs:
            repository = repositories.get((mr.mr_project or "").strip().lower())
            if (
                classify_mr_delivery_state(
                    "merged",
                    mr.target_branch,
                    repository.default_branch if repository is not None else "",
                    repository.integrate_branch if repository is not None else "",
                )
                != "merged"
            ):
                continue
            if mr.issue_id not in candidate_set:
                candidate_set.add(mr.issue_id)
                candidates.append(mr.issue_id)
            current = last_merge.get(mr.issue_id)
            if current is None or mr.merged_at > current:
                last_merge[mr.issue_id] = mr.merged_at
        states = await self.analytics_coding_states(candidates, issues)
        ids: list[str] = []
        for issue_id, at in last_merge.items():
            state = states.get(issue_id)
            if (
                state is not None
                and state.delivered
                and not state.missing_merge_time
                and analytics_activity_in_window(at, filter)
            ):
                ids.append(issue_id)
        issue_expr = execution_context_json_text(
            "issueId", is_mysql=self._is_mysql()
        )
        snapshot = _snapshot_json_column(self._is_mysql())
        for start in range(0, len(ids), DASHBOARD_BATCH):
            batch = ids[start : start + DASHBOARD_BATCH]
            names = ", ".join(f":i{i}" for i in range(len(batch)))
            params = {f"i{i}": value for i, value in enumerate(batch)}
            sql = (
                "SELECT id, kind, execution_context, "
                f"{snapshot}, created_at FROM runs WHERE {issue_expr} IN ({names})"
            )
            async with self.engine.connect() as conn:
                rows = list(
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            sop: set[str] = set()
            workspace: set[str] = set()
            for row in rows:
                raw_context = row.get("execution_context")
                if raw_context is None:
                    raise ValueError("invalid execution_context")
                context = models.TelemetryContext.from_wire(
                    payload_value(raw_context)
                )
                issue_id = context.issue_id
                issue = issues.get(issue_id)
                project_id = (context.project_id or "").strip()
                if project_id == "":
                    project_id = issue.project_id if issue is not None else ""
                if not analytics_matches_project(filter, project_id):
                    continue
                created = row_time(row, "created_at")
                merged_at = last_merge.get(issue_id)
                if (
                    context.parent_run_id != ""
                    or is_zero(created)
                    or (merged_at is not None and created > merged_at)
                ):
                    continue
                if row_str(row, "kind") == RunKindWorkspace:
                    workspace.add(issue_id)
                else:
                    workflow = models.WorkflowDefinition()
                    raw_snapshot = row.get("snapshot")
                    if raw_snapshot is not None:
                        workflow = models.WorkflowDefinition.from_wire(
                            payload_value(raw_snapshot)
                        )
                    if workflow.collaboration_mode != "group":
                        sop.add(issue_id)
            for issue_id in batch:
                if issue_id in sop or issue_id in workspace:
                    visit(last_merge[issue_id], issue_id in sop)

    async def analytics_dashboard(
        self,
        filter: models.AnalyticsFilter,
        runs: list[models.Run],
        issues: dict[str, models.Issue],
        workflows: dict[str, models.WorkflowDefinition],
        signals: dict[str, RunSignals],
        out: models.AnalyticsSnapshot,
        *,
        all_time_runs: list[models.Run] | None = None,
        all_time_merges: list[models.AnalyticsMRMerge] | None = None,
    ) -> None:
        d = out.dashboard
        if d is None:
            return
        d.trend = []
        d.human_trend = []
        d.human_nodes = []
        if filter.origin == "external":
            return
        zone = analytics_week_hour_location(filter.time_zone)
        if filter.scope != "dashboard":
            zone = dt.UTC

        def bucket(at: Any) -> str:
            if is_zero(at):
                return analytics_trend_bucket(at, filter.grain)
            aware = to_utc_aware(at)
            local = aware.astimezone(zone).replace(tzinfo=None)
            return analytics_trend_bucket(local, filter.grain)

        points: dict[str, models.AnalyticsDashboardPoint] = {}

        def point(date: str) -> models.AnalyticsDashboardPoint:
            item = points.get(date)
            if item is None:
                item = models.AnalyticsDashboardPoint(date=date)
                points[date] = item
            return item

        human: dict[str, models.AnalyticsInterventionPoint] = {}
        nodes: dict[str, str] = {}
        by_id: dict[str, models.Run] = {run.id: run for run in runs}
        eligible: set[str] = set()
        affected: set[str] = set()
        durations: list[int] = []
        period_durations: dict[str, list[int]] = {}
        coding: dict[str, set[str]] = {}
        coding_issues: set[str] = set()
        for run in runs:
            issue = issues.get((run.execution_context.issue_id or "").strip())
            if issue is None:
                issue = models.Issue()
            if (
                run_is_workspace(run)
                and issue.id != ""
                and analytics_run_in_window(run, filter)
                and analytics_run_matches_user(run, filter.user_id, issue)
                and analytics_issue_matches_source(issue, filter.issue_source)
                and (
                    not filter.requirements_only
                    or analytics_is_requirement_issue(issue)
                )
            ):
                date = bucket(run.created_at)
                coding.setdefault(date, set()).add(issue.id)
                coding_issues.add(issue.id)
            if not analytics_sop_cohort_run(run, filter, issue):
                continue
            d.sop_runs += 1
            eligible.add(run.id)
            date = bucket(run.created_at)
            point(date).sop_runs += 1
            if run.status == "waiting":
                if analytics_waits_for_approval(run):
                    d.awaiting_approval_runs += 1
                    point(date).awaiting_approval_runs += 1
            elif run.status == "succeeded":
                d.succeeded_runs += 1
                point(date).succeeded_runs += 1
            elif run.status == "failed":
                d.failed_runs += 1
                point(date).failed_runs += 1
            if run.status in ("succeeded", "failed", "cancelled"):
                d.performance.finished_runs += 1
                point(date).performance.finished_runs += 1
                elapsed = analytics_run_execution_duration(run)
                if elapsed > 0:
                    durations.append(elapsed)
                    period_durations.setdefault(date, []).append(elapsed)
        for run in runs:
            root = run
            seen: set[str] = set()
            while (
                root.execution_context.parent_run_id != ""
                and root.id not in seen
            ):
                seen.add(root.id)
                parent = by_id.get(root.execution_context.parent_run_id)
                if parent is None:
                    break
                root = parent
            if (
                root.id not in eligible
                or root.execution_context.parent_run_id != ""
                or run_is_workspace(run)
                or run_historical_group(run)
            ):
                continue
            date = bucket(root.created_at)
            signal = signals.get(run.id)
            if signal is None:
                signal = RunSignals()
            d.performance.tool_calls_succeeded += signal.tool_succeeded
            d.performance.tool_calls_failed += signal.tool_failed
            point(date).performance.tool_calls_succeeded += signal.tool_succeeded
            point(date).performance.tool_calls_failed += signal.tool_failed
            if signal.interventions > 0:
                affected.add(root.id)
            for node_id, counts in signal.by_node.items():
                key = run.workflow_id + "/" + node_id
                name = node_id
                if name == "":
                    name = "运行级决策"
                workflow = run.workflow_snapshot
                if not workflow.nodes:
                    workflow = workflows.get(run.workflow_id) or models.WorkflowDefinition()
                for node in workflow.nodes:
                    if node.id == node_id and node.name != "":
                        name = node.name
                        break
                if workflow.name != "":
                    name = workflow.name + " · " + name
                nodes[key] = name
                index = date + "\x00" + key
                point_item = human.get(index)
                if point_item is None:
                    point_item = models.AnalyticsInterventionPoint(
                        date=date, node=key
                    )
                    human[index] = point_item
                point_item.approvals += counts.approvals
                point_item.rejections += counts.rejections
                point_item.retries += counts.retries
        d.human_runs = len(affected)
        for issue_id in affected:
            point(bucket(by_id[issue_id].created_at)).human_runs += 1
        d.p95_execution_duration_ms = percentile(durations, 95)
        apply_analytics_sop_durations(d.performance, durations)
        for date, values in period_durations.items():
            apply_analytics_sop_durations(point(date).performance, values)
        coding_states = await self.analytics_coding_states(coding_issues, issues)
        for issue_id in coding_issues:
            state = coding_states.get(issue_id)
            if state is not None:
                add_analytics_coding_outcome(d.coding, state)
        for date, ids in coding.items():
            for issue_id in ids:
                state = coding_states.get(issue_id)
                if state is not None:
                    add_analytics_coding_outcome(point(date).coding, state)

        def visit_delivery(at: Any, sop: bool) -> None:
            d.delivered_issues += 1
            item = point(bucket(at))
            if sop:
                d.sop_delivered_issues += 1
                item.sop_delivered += 1
            else:
                d.vibe_delivered_issues += 1
                item.vibe_delivered += 1

        await self.analytics_dashboard_deliveries(
            filter,
            issues,
            visit_delivery,
            all_time_runs=all_time_runs,
            all_time_merges=all_time_merges,
        )
        d.trend = sorted(points.values(), key=lambda item: item.date)
        d.human_trend = sorted(
            human.values(), key=lambda item: (item.date, item.node)
        )
        d.human_nodes = sorted(
            (
                models.AnalyticsInterventionNode(key=key, name=name)
                for key, name in nodes.items()
            ),
            key=lambda item: (item.name, item.key),
        )


__all__ = [
    "CodingState",
    "DashboardQueries",
    "RunSignals",
    "add_analytics_coding_outcome",
    "analytics_dashboard_signal_ids",
    "apply_analytics_sop_durations",
]