"""Business domain usage and delivery reports."""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text

from hhcortex.domain import constants, models
from hhcortex.domain.issue import issue_completed
from hhcortex.domain.mr import resolve_run_delivery_mrs
from hhcortex.domain.project import run_project_id
from hhcortex.domain.run_timing import RunExecutionInterval, run_execution_intervals

from ._db import payload_json_text
from ._rows import row_int, row_str, row_time
from .analytics_common import (
    analytics_matches_project,
    analytics_trend_bucket,
    business_time_in_window,
    percentile,
    utc_naive,
)
from .runs import run_ended_at

_BUSINESS_BATCH = 500


def _parse_json_time(value: str) -> dt.datetime | None:
    raw = (value or "").strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = raw[1:-1]
    if raw == "" or raw == "null":
        return None
    try:
        return utc_naive(dt.datetime.fromisoformat(raw))
    except ValueError:
        return None


def _time_key(value: dt.datetime | None) -> dt.datetime:
    return utc_naive(value) or dt.datetime.min


def _delta_ms(start: dt.datetime, end: dt.datetime) -> int:
    delta = end - start
    return (
        delta.days * 86_400_000
        + delta.seconds * 1000
        + delta.microseconds // 1000
    )


@dataclass
class BusinessDeliveryAccumulator:
    metrics: models.BusinessDeliveryMetrics = field(
        default_factory=models.BusinessDeliveryMetrics
    )
    cycles: list[int] = field(default_factory=list)
    executions: list[int] = field(default_factory=list)
    merge_latencies: list[int] = field(default_factory=list)

    def complete(
        self,
        at: dt.datetime,
        estimated: bool,
        cycle: int | None,
        execution: int | None,
        tokens: int,
    ) -> None:
        self.metrics.completed_issues += 1
        if estimated:
            self.metrics.estimated_completion_issues += 1
        self.metrics.completed_tokens += tokens
        if self.metrics.latest_completed_at is None or at > self.metrics.latest_completed_at:
            self.metrics.latest_completed_at = at
        if cycle is not None:
            self.cycles.append(cycle)
        if execution is not None:
            self.executions.append(execution)

    def result(self) -> models.BusinessDeliveryMetrics:
        out = dataclasses.replace(self.metrics)
        out.cycle_samples = len(self.cycles)
        if out.cycle_samples > 0:
            out.average_cycle_duration_ms = sum(self.cycles) // out.cycle_samples
            out.p50_cycle_duration_ms = percentile(self.cycles, 50)
            out.p95_cycle_duration_ms = percentile(self.cycles, 95)
        if out.completed_issues > 0:
            out.average_tokens_per_completed_issue = (
                out.completed_tokens // out.completed_issues
            )
        out.execution_samples = len(self.executions)
        out.completion_to_merge_samples = len(self.merge_latencies)
        if self.merge_latencies:
            out.average_completion_to_merge_ms = (
                sum(self.merge_latencies) // len(self.merge_latencies)
            )
        if out.execution_samples > 0:
            out.average_execution_duration_ms = (
                sum(self.executions) // out.execution_samples
            )
        return out


@dataclass
class BusinessIssueTiming:
    issue: models.Issue = field(default_factory=models.Issue)
    start: dt.datetime | None = None
    latest: models.Run = field(default_factory=models.Run)
    runs: list[models.Run] = field(default_factory=list)


@dataclass
class BusinessMergeLatency:
    merged_at: dt.datetime | None = None
    completed_at: dt.datetime | None = None
    duration: int = 0
    missing: bool = False
    before_completion: bool = False


# business_issue_completion never uses UpdatedAt or DeliveryUpdatedAt: both can
# move on edits / MR polling. The last successful top-level Run is an explicitly
# estimated fallback for older completed issues, never for open or failed work.
def business_issue_completion(
    item: BusinessIssueTiming,
) -> tuple[dt.datetime | None, bool]:
    if not issue_completed(item.issue):
        return None, False
    if not is_missing_time(item.issue.completed_at):
        return utc_naive(item.issue.completed_at), False
    completed_at: dt.datetime | None = None
    reopened_at: dt.datetime | None = None
    for op in item.issue.operations or []:
        at = utc_naive(op.at)
        if at is None:
            continue
        if op.action in ("complete", "close"):
            if completed_at is None or at > completed_at:
                completed_at = at
        elif op.action == "reopen" and (reopened_at is None or at > reopened_at):
            reopened_at = at
    if completed_at is not None and (
        reopened_at is None or completed_at >= reopened_at
    ):
        return completed_at, False
    run = item.latest
    created = utc_naive(run.created_at)
    updated = utc_naive(run.updated_at)
    if (
        run.id == ""
        or run.status != "succeeded"
        or created is None
        or updated is None
    ):
        return None, False
    end = utc_naive(run_ended_at(run, updated))
    if run.timing is not None:
        end = created + dt.timedelta(milliseconds=run.timing.wall_ms)
    if end is None or end < created or (reopened_at is not None and end < reopened_at):
        return None, False
    return end, True


def is_missing_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def union_duration(intervals: list[RunExecutionInterval]) -> dt.timedelta:
    ordered = sorted(intervals, key=lambda iv: iv.started_at)
    total = dt.timedelta()
    index = 0
    while index < len(ordered):
        span = RunExecutionInterval(
            ordered[index].started_at, ordered[index].finished_at
        )
        index += 1
        while (
            index < len(ordered)
            and ordered[index].started_at <= span.finished_at
        ):
            span.finished_at = max(span.finished_at, ordered[index].finished_at)
            index += 1
        total += span.finished_at - span.started_at
    return total


def business_execution_duration(
    item: BusinessIssueTiming,
    completed_at: dt.datetime,
    events: dict[str, list[models.RunEvent]] | None,
) -> int | None:
    completed = utc_naive(completed_at)
    start = utc_naive(item.start)
    if start is None or completed is None or completed < start:
        return None
    event_map = events or {}
    eligible: set[str] = set()
    for run in item.runs:
        created = utc_naive(run.created_at)
        if created is None or created <= completed:
            eligible.add(run.id)
    intervals: list[RunExecutionInterval] = []
    observed = False
    for original in item.runs:
        if original.id not in eligible:
            continue
        wrappers: set[str] = set()
        nodes: dict[str, models.NodeRun] = {}
        for node_id, node in (original.nodes or {}).items():
            if node is not None and node.child_run_id != "":
                if node.child_run_id not in eligible:
                    return None
                wrappers.add(node_id)
            else:
                nodes[node_id] = node
        run = copy.copy(original)
        run.nodes = nodes
        filtered: list[models.RunEvent] = []
        has_execution_events = False
        for event in event_map.get(run.id, []):
            if event.node_id in wrappers:
                continue
            filtered.append(event)
            if (
                event.type == "node.started"
                and event.node_id != ""
                and not is_missing_time(event.timestamp)
            ):
                has_execution_events = True
        if not has_execution_events:
            if wrappers and not nodes:
                continue
            # Legacy node rows retain only their last attempt and can include
            # approval waits. They cannot establish a wait-free duration.
            return None
        spans, known = run_execution_intervals(run, filtered, completed)
        if not known:
            if wrappers and not nodes:
                continue
            return None
        observed = True
        for span in spans:
            span_start = utc_naive(span.started_at)
            span_end = utc_naive(span.finished_at)
            if span_start is None or span_end is None:
                continue
            span_start = max(span_start, start)
            span_end = min(span_end, completed)
            if span_end > span_start:
                intervals.append(RunExecutionInterval(span_start, span_end))
    if not observed:
        return None
    total = union_duration(intervals)
    return (
        total.days * 86_400_000
        + total.seconds * 1000
        + total.microseconds // 1000
    )


def completion_for_mr(
    events: list[models.RunEvent] | None, merged_at: dt.datetime
) -> dt.datetime | None:
    merged = utc_naive(merged_at)
    if merged is None:
        return None
    before: dt.datetime | None = None
    after: dt.datetime | None = None
    for event in events or []:
        if event.type != "run.succeeded":
            continue
        at = utc_naive(event.timestamp)
        if at is None:
            continue
        if at <= merged and (before is None or at > before):
            before = at
        if at > merged and (after is None or at < after):
            after = at
    if before is not None:
        return before
    return after


def business_completion_to_merge(
    item: BusinessIssueTiming,
    refs: dict[str, list[models.DeliveryMR]],
    states: dict[Any, models.MRDeliveryState],
    events: dict[str, list[models.RunEvent]] | None,
    filter: models.AnalyticsFilter,
) -> list[BusinessMergeLatency]:
    out: list[BusinessMergeLatency] = []
    event_map = events or {}
    for key, state in states.items():
        if isinstance(key, tuple):
            project, iid = key
        else:
            project, iid = key.project, key.iid
        merged_at = utc_naive(state.merged_at)
        if (
            state.issue_id != item.issue.id
            or merged_at is None
            or not business_time_in_window(merged_at, filter)
        ):
            continue
        completed: dt.datetime | None = None
        unknown = False
        for run in item.runs:
            created = utc_naive(run.created_at)
            if run.execution_context.parent_run_id != "":
                continue
            if created is not None and created > merged_at:
                continue
            matched = any(
                mr.project == project and mr.iid == iid
                for mr in refs.get(run.id, [])
            )
            if not matched:
                continue
            at = completion_for_mr(event_map.get(run.id, []), merged_at)
            if at is None or (created is not None and at < created):
                unknown = unknown or run.status == "succeeded"
                continue
            if completed is None or at > completed:
                completed = at
        latency = BusinessMergeLatency(
            merged_at=merged_at,
            completed_at=completed,
            missing=unknown or completed is None,
        )
        if not latency.missing and completed is not None:
            latency.before_completion = merged_at < completed
            if not latency.before_completion:
                latency.duration = _delta_ms(completed, merged_at)
        out.append(latency)
    return out


def new_business_domain_groups(
    domains: list[models.BusinessDomain] | None,
) -> tuple[dict[str, models.BusinessDomainUsage], list[str]]:
    groups: dict[str, models.BusinessDomainUsage] = {}
    order: list[str] = []
    for domain in domains or []:
        groups[domain.id] = models.BusinessDomainUsage(
            id=domain.id,
            name=domain.name,
            active=domain.active,
            cost_known=True,
        )
        order.append(domain.id)
    groups[""] = models.BusinessDomainUsage(
        id="",
        name="未分类",
        active=True,
        cost_known=True,
    )
    order.append("")
    return groups, order


def add_business_domain_project_usage(
    g: models.BusinessDomainUsage, u: models.AnalyticsProjectUsage
) -> None:
    g.project_count += 1
    g.runs += u.runs
    g.success += u.success
    g.failed += u.failed
    g.tokens += u.tokens
    g.cost_usd += u.cost_usd
    g.cost_cny += u.cost_cny
    g.unique_issues += u.unique_issues
    g.cost_known = g.cost_known and u.cost_known


class BusinessQueries:
    async def business_delivery_issues(
        self, project_ids: list[str]
    ) -> list[models.Issue]:
        if not project_ids:
            return []
        mysql = self._is_mysql()
        completed_at = payload_json_text("completedAt", is_mysql=mysql)
        clarification_started = payload_json_text(
            "clarification.startedAt", is_mysql=mysql
        )
        operations = payload_json_text("operations", is_mysql=mysql)
        issues: list[models.Issue] = []
        for start in range(0, len(project_ids), _BUSINESS_BATCH):
            batch = project_ids[start : start + _BUSINESS_BATCH]
            names = ", ".join(f":p{i}" for i in range(len(batch)))
            params: dict[str, Any] = {
                f"p{i}": value for i, value in enumerate(batch)
            }
            sql = (
                "SELECT id, project_id, status, kind, source, "
                f"{completed_at} AS completed_at, "
                f"{clarification_started} AS clarification_started_at, "
                f"{operations} AS operations "
                f"FROM issues WHERE project_id IN ({names})"
            )
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                issue = models.Issue(
                    id=row_str(row, "id"),
                    project_id=row_str(row, "project_id"),
                    status=row_str(row, "status"),
                    kind=row_str(row, "kind"),
                    source=row_str(row, "source"),
                )
                issue.completed_at = _parse_json_time(
                    row_str(row, "completed_at")
                )
                issue.clarification.started_at = _parse_json_time(
                    row_str(row, "clarification_started_at")
                )
                raw_operations = row_str(row, "operations")
                if raw_operations != "" and raw_operations != "null":
                    try:
                        decoded = json.loads(raw_operations)
                    except json.JSONDecodeError as exc:
                        raise ValueError(str(exc)) from exc
                    if not isinstance(decoded, list):
                        raise TypeError(
                            "cannot unmarshal operations into []IssueOperation"
                        )
                    issue.operations = [
                        models.IssueOperation.from_wire(item)
                        for item in decoded
                    ]
                issues.append(issue)
        return issues

    async def add_business_delivery_counts(
        self,
        deliveries: list[models.AnalyticsDelivery],
        project_domains: dict[str, str],
        groups: dict[str, models.BusinessDomainUsage],
    ) -> None:
        ids: list[str] = []
        seen: set[str] = set()
        for delivery in deliveries:
            if (
                delivery.delivered
                and delivery.issue_id != ""
                and delivery.issue_id not in seen
            ):
                seen.add(delivery.issue_id)
                ids.append(delivery.issue_id)
        by_issue: dict[str, str] = {}
        for start in range(0, len(ids), _BUSINESS_BATCH):
            batch = ids[start : start + _BUSINESS_BATCH]
            names = ", ".join(f":id{i}" for i in range(len(batch)))
            params: dict[str, Any] = {
                f"id{i}": value for i, value in enumerate(batch)
            }
            sql = (
                "SELECT id, project_id FROM issues "
                f"WHERE id IN ({names})"
            )
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                by_issue[row_str(row, "id")] = row_str(row, "project_id")
        for delivery in deliveries:
            if not delivery.delivered:
                continue
            project_id = by_issue.get(delivery.issue_id)
            if project_id is None:
                continue
            if project_id not in project_domains:
                continue
            group = groups.get(project_domains[project_id])
            if group is not None:
                group.delivered += 1

    async def business_delivery_mrs(
        self, runs: list[models.Run]
    ) -> dict[str, list[models.DeliveryMR]]:
        ids: list[str] = []
        by_id: dict[str, models.Run] = {}
        for original in runs:
            if original.execution_context.parent_run_id == "":
                run = copy.copy(original)
                run.artifacts = list(original.artifacts or [])
                ids.append(run.id)
                by_id[run.id] = run
        for start in range(0, len(ids), _BUSINESS_BATCH):
            batch = ids[start : start + _BUSINESS_BATCH]
            names = ", ".join(f":r{i}" for i in range(len(batch)))
            params: dict[str, Any] = {
                f"r{i}": value for i, value in enumerate(batch)
            }
            params["like"] = "%merge_requests/%"
            params["patch"] = "%patch%"
            params["diff"] = "%diff%"
            sql = (
                "SELECT id, run_id, node_id, name, path, content, created_at "
                "FROM run_artifacts "
                f"WHERE run_id IN ({names}) AND content LIKE :like "
                "AND name NOT LIKE :patch AND name NOT LIKE :diff "
                "ORDER BY created_at, id"
            )
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                run_id = row_str(row, "run_id")
                run = by_id.get(run_id)
                if run is None:
                    continue
                run.artifacts.append(
                    models.Artifact(
                        id=row_str(row, "id"),
                        node_id=row_str(row, "node_id"),
                        name=row_str(row, "name"),
                        path=row_str(row, "path"),
                        content=row_str(row, "content"),
                    )
                )
        return {
            run_id: resolve_run_delivery_mrs(run, None)
            for run_id, run in by_id.items()
        }

    async def populate_business_delivery_metrics(
        self,
        out: models.BusinessDomainReport,
        filter: models.AnalyticsFilter,
        prefetched_runs: list[models.Run] | None = None,
        prefetched_events: dict[str, list[models.RunEvent]] | None = None,
    ) -> None:
        try:
            if filter.time_zone == "":
                location: dt.tzinfo = dt.UTC
                out.time_zone = "UTC"
            else:
                zone = ZoneInfo(filter.time_zone)
                location = zone
                out.time_zone = zone.key
        except ZoneInfoNotFoundError as exc:
            raise ValueError(
                f"unknown time zone {filter.time_zone}"
            ) from exc
        out.grain = filter.grain or "day"
        out.delivery_trend = []
        project_ids: list[str] = []
        projects: dict[str, BusinessDeliveryAccumulator] = {}
        groups: dict[str, BusinessDeliveryAccumulator] = {}
        for project in out.projects:
            project_ids.append(project.project_id)
            projects[project.project_id] = BusinessDeliveryAccumulator()
            groups[project.business_domain_id] = BusinessDeliveryAccumulator()
        if not project_ids:
            return
        issues = await self.business_delivery_issues(project_ids)
        items: dict[str, BusinessIssueTiming] = {}
        for issue in issues:
            items[issue.id] = BusinessIssueTiming(
                issue=issue, start=utc_naive(issue.clarification.started_at)
            )
        # The completion window must not truncate earlier attempts or their
        # tokens. RunSummariesFor omits heavy outputs/logs and retains legacy
        # issue -> project fallback. It also supplies terminal event timing for
        # the historical fallback.
        runs = prefetched_runs
        if runs is None:
            queried = await self.runs.run_summaries_for(
                models.AnalyticsFilter(project_ids=project_ids), ""
            )
            runs = queried or []
        timing_events = prefetched_events
        if timing_events is None:
            run_ids = [run.id for run in runs]
            async with self.engine.connect() as conn:
                timing_events = await self.runs._run_timing_events(
                    conn, run_ids
                )
        for run in runs:
            item = items.get(run.execution_context.issue_id)
            if item is None or (
                run_project_id(run, item.issue.project_id) != item.issue.project_id
            ):
                continue
            item.runs.append(run)
            if run.execution_context.parent_run_id != "":
                continue
            created = utc_naive(run.created_at)
            if created is not None and (
                item.start is None or created < item.start
            ):
                item.start = created
            latest_created = _time_key(item.latest.created_at)
            created_key = _time_key(created)
            if (
                item.latest.id == ""
                or created_key > latest_created
                or (created_key == latest_created and run.id > item.latest.id)
            ):
                item.latest = run
        project_domains = {
            project.project_id: project.business_domain_id
            for project in out.projects
        }
        total = BusinessDeliveryAccumulator()
        trends: dict[str, BusinessDeliveryAccumulator] = {}

        def trend_at(at: dt.datetime) -> BusinessDeliveryAccumulator:
            moment = utc_naive(at)
            assert moment is not None
            aware = moment.replace(tzinfo=dt.UTC)
            key = analytics_trend_bucket(aware.astimezone(location), filter.grain)
            acc = trends.get(key)
            if acc is None:
                acc = BusinessDeliveryAccumulator()
                trends[key] = acc
            return acc

        for item in items.values():
            p = projects[item.issue.project_id]
            g = groups[project_domains[item.issue.project_id]]
            if not issue_completed(item.issue):
                continue
            at, estimated = business_issue_completion(item)
            if at is None:
                for acc in (total, p, g):
                    acc.metrics.completion_time_missing_issues += 1
                continue
            if not business_time_in_window(at, filter):
                continue
            cycle: int | None = None
            if item.start is not None and at >= item.start:
                cycle = _delta_ms(item.start, at)
            tokens = 0
            for run in item.runs:
                created = utc_naive(run.created_at)
                if created is None or created <= at:
                    tokens += run.usage.total_tokens
            execution = business_execution_duration(item, at, timing_events)
            for acc in (total, p, g, trend_at(at)):
                acc.complete(at, estimated, cycle, execution, tokens)
        mrs: list[models.MRDeliveryState] = []
        for start in range(0, len(project_ids), _BUSINESS_BATCH):
            batch = project_ids[start : start + _BUSINESS_BATCH]
            names = ", ".join(f":p{i}" for i in range(len(batch)))
            params: dict[str, Any] = {
                f"p{i}": value for i, value in enumerate(batch)
            }
            params["state"] = "merged"
            params["baseline"] = constants.BaselinePromoteIssueID
            sql = (
                "SELECT mr.* FROM mr_delivery_states AS mr "
                "JOIN issues AS issue ON issue.id = mr.issue_id "
                f"WHERE issue.project_id IN ({names}) "
                "AND mr.state = :state AND mr.issue_id <> :baseline"
            )
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                mrs.append(
                    models.MRDeliveryState(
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
                )
        for mr in mrs:
            item = items.get(mr.issue_id)
            if item is None:
                continue
            accs = (
                total,
                projects[item.issue.project_id],
                groups[project_domains[item.issue.project_id]],
            )
            if is_missing_time(mr.merged_at):
                for acc in accs:
                    acc.metrics.merged_mrs_missing_time += 1
                continue
            merged_at = utc_naive(mr.merged_at)
            assert merged_at is not None
            if business_time_in_window(merged_at, filter):
                for acc in (*accs, trend_at(merged_at)):
                    acc.metrics.merged_mrs += 1
        states_by_issue: dict[str, dict[tuple[str, int], models.MRDeliveryState]] = {}
        candidates: dict[str, bool] = {}
        for mr in mrs:
            states = states_by_issue.setdefault(mr.issue_id, {})
            states[(mr.mr_project, mr.mriid)] = mr
            if not is_missing_time(mr.merged_at) and business_time_in_window(
                mr.merged_at, filter
            ):
                candidates[mr.issue_id] = True
        candidate_runs = [
            run
            for run in runs
            if candidates.get(run.execution_context.issue_id)
        ]
        refs = await self.business_delivery_mrs(candidate_runs)
        for item in items.values():
            if not candidates.get(item.issue.id):
                continue
            latencies = business_completion_to_merge(
                item,
                refs,
                states_by_issue.get(item.issue.id, {}),
                timing_events,
                filter,
            )
            accs = (
                total,
                projects[item.issue.project_id],
                groups[project_domains[item.issue.project_id]],
            )
            for acc in accs:
                missing = False
                before = False
                for latency in latencies:
                    if latency.missing:
                        acc.metrics.completion_to_merge_missing_mrs += 1
                        missing = True
                    elif latency.before_completion:
                        acc.metrics.merged_before_completion_mrs += 1
                        before = True
                    else:
                        acc.merge_latencies.append(latency.duration)
                if missing:
                    acc.metrics.completion_to_merge_missing_issues += 1
                if before:
                    acc.metrics.merged_before_completion_issues += 1
        out.delivery_metrics = total.result()
        for i, project in enumerate(out.projects):
            out.projects[i].delivery_metrics = projects[project.project_id].result()
        for i, domain in enumerate(out.business_domains):
            out.business_domains[i].delivery_metrics = groups[domain.id].result()
        for date, acc in trends.items():
            metrics = acc.result()
            out.delivery_trend.append(
                models.BusinessDeliveryTrendPoint(
                    date=date,
                    completed_issues=metrics.completed_issues,
                    merged_mrs=metrics.merged_mrs,
                    cycle_samples=metrics.cycle_samples,
                    average_cycle_duration_ms=metrics.average_cycle_duration_ms,
                    execution_samples=metrics.execution_samples,
                    average_execution_duration_ms=metrics.average_execution_duration_ms,
                )
            )
        out.delivery_trend.sort(key=lambda point: point.date)

    async def business_domain_report(
        self,
        filter: models.AnalyticsFilter,
        projects: list[models.Project],
        domains: list[models.BusinessDomain] | None,
    ) -> models.BusinessDomainReport:
        prefetched_runs: list[models.Run] | None = None
        prefetched_events: dict[str, list[models.RunEvent]] | None = None
        if (
            filter.project_ids
            and filter.project_id == ""
            and filter.workflow_id == ""
        ):
            runs, events = await self.runs.run_summaries_with_events_for(
                models.AnalyticsFilter(project_ids=filter.project_ids), ""
            )
            prefetched_runs = runs
            prefetched_events = events
        snap = await self.analytics_with_runs(filter, prefetched_runs)
        if snap.data_errors:
            raise RuntimeError(snap.data_errors[0])
        out = models.BusinessDomainReport(
            attribution="current",
            generated_at=snap.summary.generated_at,
            from_=filter.from_,
            to=filter.to,
            summary=snap.summary,
            delivery=snap.delivery,
            trend=snap.trend,
            projects=[],
            business_domains=[],
        )
        groups, order = new_business_domain_groups(domains)
        usage = {item.project_id: item for item in snap.project_usage}
        project_domains: dict[str, str] = {}
        for project in projects:
            if not analytics_matches_project(filter, project.id):
                continue
            project_domains[project.id] = project.business_domain_id
            u = usage.get(project.id)
            if u is None:
                u = models.AnalyticsProjectUsage(
                    project_id=project.id, cost_known=True
                )
            out.projects.append(
                models.BusinessDomainProjectUsage(
                    project_id=u.project_id,
                    runs=u.runs,
                    success=u.success,
                    failed=u.failed,
                    tokens=u.tokens,
                    unique_issues=u.unique_issues,
                    cost_usd=u.cost_usd,
                    cost_cny=u.cost_cny,
                    cost_known=u.cost_known,
                    name=project.name,
                    business_domain_id=project.business_domain_id,
                )
            )
            g = groups.get(project.business_domain_id)
            if g is None:
                continue
            add_business_domain_project_usage(g, u)
        await self.add_business_delivery_counts(
            snap.deliveries, project_domains, groups
        )
        for domain_id in order:
            g = groups[domain_id]
            if g.project_count > 0:
                out.business_domains.append(g)
        await self.populate_business_delivery_metrics(
            out, filter, prefetched_runs, prefetched_events
        )
        return out