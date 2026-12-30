"""Operational analytics aggregation helpers."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models
from hhcortex.domain.issue import issue_requirement_tapd_id
from hhcortex.domain.mr import issue_delivery_mr_list, summarize_deliveries
from hhcortex.domain.project import run_project_id
from hhcortex.domain.run import run_is_workspace

from ._db import payload_value, utc_now
from ._rows import row_get, row_int, row_str, row_time
from .analytics_accumulators import (
    AnalyticsAccumulator,
    AnalyticsProjectAccumulator,
    AnalyticsUserAccumulator,
    AnalyticsVersionAccumulator,
    accumulate_breakdown,
    accumulate_conversation_run,
    accumulate_issue_source,
    accumulate_node,
    accumulate_project_usage,
    accumulate_user_usage,
    accumulate_version,
    apply_breakdown_shares,
    finalize_breakdowns,
    finalize_project_usage,
    finalize_user_usage,
    finalize_workflow_versions,
)
from .analytics_activity import ActivityQueries
from .analytics_business import BusinessQueries
from .analytics_common import (
    add_analytics_trend_issue,
    analytics_is_requirement_issue,
    analytics_issue_matches_source,
    analytics_issue_source,
    analytics_node_types,
    analytics_run_artifact_count,
    analytics_run_duration,
    analytics_run_error,
    analytics_run_execution_duration,
    analytics_run_in_window,
    analytics_run_matches_user,
    analytics_run_user_id,
    analytics_run_wait_duration,
    analytics_sop_cohort_run,
    analytics_trend_bucket,
    analytics_trend_entry,
    analytics_waits_for_approval,
    analytics_week_hour_location,
    analytics_workflow_category,
    apply_weekly_throughput,
    count_in_progress_issues,
    is_zero,
    ms_between,
    normalize_failure,
    percentile,
    run_reworks,
    sum_issue_counts,
    to_utc_aware,
    usage_cost_known,
    utc_naive,
)
from .analytics_dashboard import (
    DashboardQueries,
    RunSignals,
    analytics_dashboard_signal_ids,
)
from .analytics_delivery import DeliveryQueries, count_delivery_groups
from .analytics_pricing import (
    analytics_insight_priced_usage,
    analytics_priced_run,
    apply_analytics_cny,
)
from .analytics_token_usage import (
    accumulate_analytics_token_usage,
    finalize_analytics_token_usage,
)
from .runs import run_ended_at

ANALYTICS_HUMAN_EVENT_TYPES = (
    "gate.approved",
    "node.passed",
    "gate.rejected",
    "node.retry_requested",
    "agent.turns.declined",
)

_EMPTY_RUN_START = dt.datetime(1, 1, 1)


@dataclass
class InsightAnalyticsExecution:
    """External insight row paired with the workflow facts it implies."""

    execution: models.InsightExecution
    source_id: str


@dataclass
class CurrentFailure:
    code: str
    started_at: dt.datetime | None


def accumulate_insight_models(
    models_map: dict[str, AnalyticsAccumulator], v: models.InsightExecution
) -> None:
    for u in v.usage:
        usage = analytics_insight_priced_usage(u)
        # A workflow's terminal status does not establish individual model success.
        accumulate_node(
            models_map,
            u.model,
            u.model,
            models.NodeRun(model=u.model, usage=usage),
            0,
            False,
        )
        models_map[u.model].item.quality_unknown_runs += 1


def _empty_issue(issues_by_id: dict[str, models.Issue], issue_id: str) -> models.Issue:
    issue = issues_by_id.get(issue_id)
    return issue if issue is not None else models.Issue()


def _issue_source_for_id(
    issues_by_id: dict[str, models.Issue], issue_id: str
) -> str:
    issue = issues_by_id.get(issue_id)
    if issue is None:
        return "local"
    return analytics_issue_source(issue)


def _go_weekday_index(local: dt.datetime) -> int:
    # Python weekday() is Monday=0; convert Sunday=0 weekday inputs to
    # Monday-first form.
    return local.weekday()


def _go_day(at: dt.datetime) -> str:
    return f"{at.year:04d}-{at.month:02d}-{at.day:02d}"


def _node_ms(started: dt.datetime | None, finished: dt.datetime | None) -> int:
    return ms_between(utc_naive(started), utc_naive(finished))


def _agent_name(values: dict[str, models.AgentDefinition], id_value: str) -> str:
    value = values.get(id_value)
    if value is not None and value.name != "":
        return value.name
    return id_value


def _executor_name(
    values: dict[str, models.ExecutorDefinition], id_value: str
) -> str:
    value = values.get(id_value)
    if value is not None and value.name != "":
        return value.name
    return id_value


async def query_analytics_coverage(
    engine: AsyncEngine, run_ids: list[str]
) -> tuple[dict[str, int], dict[str, int]]:
    """Group telemetry adapters and log levels using MySQL generated columns."""
    adapters: dict[str, int] = {}
    levels: dict[str, int] = {}
    if not run_ids:
        return adapters, levels
    names = ", ".join(f":c{i}" for i in range(len(run_ids)))
    params = {f"c{i}": value for i, value in enumerate(run_ids)}
    sql = (
        "SELECT 'adapter' AS kind, adapter AS value, COUNT(*) AS count "
        f"FROM run_telemetry WHERE run_id IN ({names}) GROUP BY value "
        "UNION ALL "
        "SELECT 'level' AS kind, level AS value, COUNT(*) AS count "
        f"FROM run_logs WHERE run_id IN ({names}) GROUP BY value"
    )
    async with engine.connect() as conn:
        rows = (
            (await conn.execute(text(sql), params)).mappings().all()
        )
    for row in rows:
        if row_str(row, "kind") == "adapter":
            adapters[row_str(row, "value")] = row_int(row, "count")
        else:
            levels[row_str(row, "value")] = row_int(row, "count")
    return adapters, levels


class AnalyticsRepo(
    ActivityQueries,
    DashboardQueries,
    DeliveryQueries,
    BusinessQueries,
):
    """Read-only, vendor-neutral operational view across runs."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        runs: Any,
        catalog: Any,
        delivery: Any,
        issues: Any,
        tasks: Any,
        projects: Any,
        insights: Any,
    ) -> None:
        self.engine = engine
        self.runs = runs
        self.catalog = catalog
        self.delivery = delivery
        self.issues = issues
        self.tasks = tasks
        self.projects = projects
        self.insights = insights

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    async def analytics(
        self, filter: models.AnalyticsFilter
    ) -> models.AnalyticsSnapshot:
        return await self.analytics_with_runs(filter, None)

    async def analytics_with_runs(
        self,
        filter: models.AnalyticsFilter,
        prefetched: list[models.Run] | None = None,
    ) -> models.AnalyticsSnapshot:
        overview = filter.scope in ("overview", "dashboard")
        now = utc_now()
        out = models.AnalyticsSnapshot(
            filter=filter,
            summary=models.AnalyticsSummary(generated_at=now),
            coverage=models.AnalyticsCoverage(
                adapter_events={}, log_levels={}
            ),
        )
        if filter.scope == "dashboard" or filter.include_dashboard:
            out.dashboard = models.AnalyticsDashboard()
        try:
            trends: dict[str, models.AnalyticsTrendPoint] = {}
            trend_issues: dict[str, set[str]] = {}
            week_hour_zone = analytics_week_hour_location(filter.time_zone)
            week_hour: list[list[models.AnalyticsWeekHourCell]] = [
                [models.AnalyticsWeekHourCell() for _ in range(24)]
                for _ in range(7)
            ]
            workflows: dict[str, AnalyticsAccumulator] = {}
            agents: dict[str, AnalyticsAccumulator] = {}
            executors: dict[str, AnalyticsAccumulator] = {}
            models_map: dict[str, AnalyticsAccumulator] = {}
            nodes: dict[str, AnalyticsAccumulator] = {}
            categories: dict[str, AnalyticsAccumulator] = {}
            sources: dict[str, AnalyticsAccumulator] = {}
            versions: dict[str, AnalyticsVersionAccumulator] = {}
            users: dict[str, AnalyticsUserAccumulator] = {}
            token_usage: dict[Any, int] | None = None
            if filter.include_dashboard and filter.scope != "dashboard":
                token_usage = {}
            projects: dict[str, AnalyticsProjectAccumulator] = {}
            current_failures: dict[tuple[str, str], CurrentFailure] = {}
            terminal_durations: list[int] = []
            terminal_exec_durations: list[int] = []
            terminal_duration = 0
            terminal_exec_duration = 0
            terminal_wait_duration = 0
            terminal = 0
            first_pass_succeeded = 0
            issue_runs: dict[str, int] = {}
            issue_failures: dict[str, int] = {}
            issue_exec: dict[str, int] = {}
            cost_known_runs = 0
            cache_read_total = 0
            cache_denominator = 0
            included_run_ids: list[str] = []
            run_trace_index: dict[str, int] = {}
            agent_list: list[models.AgentDefinition] = []
            executor_list: list[models.ExecutorDefinition] = []
            workflow_list: list[models.WorkflowDefinition] = []
            issue_list: list[models.Issue] = []
            run_list: list[models.Run] = []
            if overview:
                run_list, issue_list, workflow_list = await asyncio.gather(
                    self.runs.run_summaries_for(filter, ""),
                    self.issues.issue_analytics_views(),
                    self.catalog.workflows(),
                )
                run_list = run_list or []
            else:
                agent_list = await self.catalog.agents()
                executor_list = await self.catalog.executors()
                workflow_list = await self.catalog.workflows()
                issue_list = await self.issues.issues()
                if prefetched is not None:
                    run_list = list(prefetched)
                else:
                    run_list = (
                        await self.runs.run_summaries_for(filter, "") or []
                    )

            agent_defs = {agent.id: agent for agent in agent_list}
            executor_defs = {executor.id: executor for executor in executor_list}
            workflow_defs = {workflow.id: workflow for workflow in workflow_list}
            issues_by_id = {issue.id: issue for issue in issue_list}

            if self.engine is not None and not overview:
                run_ids: list[str] = []
                for run in run_list:
                    if filter.workflow_id != "" and (
                        run.workflow_id != filter.workflow_id
                    ):
                        continue
                    issue_id = (run.execution_context.issue_id or "").strip()
                    issue = _empty_issue(issues_by_id, issue_id)
                    if not analytics_run_in_window(run, filter) or (
                        filter.user_id != ""
                        and not analytics_run_matches_user(
                            run, filter.user_id, issue
                        )
                    ):
                        continue
                    if filter.issue_source != "" and (
                        not analytics_issue_matches_source(
                            issue, filter.issue_source
                        )
                    ):
                        continue
                    if filter.requirements_only and (
                        not analytics_is_requirement_issue(issue)
                    ):
                        continue
                    run_ids.append(run.id)
                snapshots = await self._query_analytics_workflow_snapshots(
                    run_ids
                )
                if snapshots is not None:
                    for item in run_list:
                        if item.id in snapshots:
                            item.workflow_snapshot = snapshots[item.id]

            for index, run in enumerate(run_list):
                run_list[index] = analytics_priced_run(run)
            platform_runs = run_list
            # Delivery/MR statistics need the all-time run set. Load or reuse
            # it once here so mr_merge_analytics and the dashboard deliveries
            # do not rebuild the same run summaries twice more per request.
            all_time_runs: list[models.Run] | None = None
            if (
                overview
                and filter.origin != "external"
                and (filter.workflow_id != "" or filter.user_id != "")
            ):
                if is_zero(filter.from_) and is_zero(filter.to):
                    all_time_runs = platform_runs
                else:
                    all_time_runs = (
                        await self.runs.run_summaries_for(
                            dataclasses.replace(filter, from_=None, to=None), ""
                        )
                        or []
                    )
            try:
                await self.analytics_activity(
                    filter, issue_list, platform_runs, out
                )
            except Exception:
                out.data_errors = ["会话统计读取失败"]
                return out
            if filter.origin == "external":
                run_list = []
                platform_runs = []
                issue_list = []
            try:
                external_runs, external_metadata = (
                    await self.analytics_insight_runs(filter)
                )
            except Exception:
                out.data_errors = ["外部用量读取失败"]
                return out
            run_list = list(run_list) + list(external_runs)
            quality_terminal = 0
            execution_measured = 0
            conversation_issues: set[str] = set()
            conversation_trend_issues: dict[str, set[str]] = {}

            for run in run_list:
                external = external_metadata.get(run.id)
                is_external = external is not None
                if filter.workflow_id != "" and (
                    run.workflow_id != filter.workflow_id
                ):
                    continue
                if not is_external and not analytics_run_in_window(
                    run, filter
                ):
                    continue
                issue_id = (run.execution_context.issue_id or "").strip()
                issue = _empty_issue(issues_by_id, issue_id)
                if filter.user_id != "" and not analytics_run_matches_user(
                    run, filter.user_id, issue
                ):
                    continue
                if filter.issue_source != "" and (
                    not analytics_issue_matches_source(
                        issue, filter.issue_source
                    )
                ):
                    continue
                if filter.requirements_only and (
                    not analytics_is_requirement_issue(issue)
                ):
                    continue
                if not is_external and run_is_workspace(run):
                    accumulate_conversation_run(
                        out.summary,
                        conversation_issues,
                        trends,
                        conversation_trend_issues,
                        users,
                        projects,
                        sources,
                        run,
                        issue,
                        filter.grain,
                    )
                    created = utc_naive(run.created_at) or _EMPTY_RUN_START
                    accumulate_analytics_token_usage(
                        token_usage,
                        run,
                        analytics_run_user_id(run, issue),
                        _go_day(created),
                        None,
                    )
                    continue
                if not is_external:
                    included_run_ids.append(run.id)
                    out.summary.quality_runs += 1
                    out.demo.covered_runs += 1
                else:
                    out.summary.external_runs += 1

                out.summary.total_runs += 1
                out.summary.total_tokens += run.usage.total_tokens
                out.summary.total_cost_usd += run.usage.cost_usd
                out.summary.input_tokens += run.usage.input_tokens
                out.summary.output_tokens += run.usage.output_tokens
                out.summary.cache_read_tokens += run.usage.cache_read_tokens
                out.summary.cache_write_tokens += run.usage.cache_write_tokens
                out.summary.reasoning_tokens += run.usage.reasoning_tokens
                cache_read_total += run.usage.cache_read_tokens
                cache_denominator += run.usage.input_tokens
                if not is_external:
                    cache_denominator += run.usage.cache_read_tokens
                out.summary.cost_reported_usd += run.usage.cost_usd
                if usage_cost_known(run.usage):
                    cost_known_runs += 1
                else:
                    out.summary.cost_unknown_runs += 1
                out.summary.tool_calls += run.tool_calls
                out.summary.artifacts += analytics_run_artifact_count(run)
                telemetry_count = run.telemetry_sequence
                out.summary.telemetry_events += telemetry_count
                if len(run.telemetry or []) > telemetry_count:
                    out.summary.telemetry_events += (
                        len(run.telemetry or []) - telemetry_count
                    )
                out.summary.log_records += run.log_sequence
                if len(run.logs or []) > run.log_sequence:
                    out.summary.log_records += len(
                        run.logs or []
                    ) - run.log_sequence
                if run.telemetry_sequence > 0 or len(run.telemetry or []) > 0:
                    out.coverage.runs_with_telemetry += 1
                if run.log_sequence > 0 or len(run.logs or []) > 0:
                    out.coverage.runs_with_logs += 1

                reworks = run_reworks(run)
                out.summary.total_reworks += reworks
                if reworks > 0:
                    out.summary.reworked_runs += 1
                duration, complete = analytics_run_duration(run, now)
                # Execution duration is the sum of LOOP node durations,
                # excluding approval/queue/recovery waits.
                exec_duration = analytics_run_execution_duration(run)
                exec_known = (not is_external) or (
                    external.execution.execution_duration_ms is not None
                )
                if is_external:
                    assert external is not None
                    duration = ms_between(
                        utc_naive(external.execution.started_at),
                        utc_naive(external.execution.finished_at),
                    )
                    if exec_known:
                        exec_duration = (
                            external.execution.execution_duration_ms or 0
                        )
                if complete:
                    terminal += 1
                    terminal_duration += duration
                    terminal_durations.append(duration)
                    if exec_known:
                        execution_measured += 1
                        terminal_exec_duration += exec_duration
                        terminal_exec_durations.append(exec_duration)
                    if not is_external:
                        quality_terminal += 1
                        terminal_wait_duration += analytics_run_wait_duration(
                            run, now
                        )
                if run.status == "running":
                    out.summary.active_runs += 1
                elif run.status == "waiting":
                    out.summary.waiting_runs += 1
                elif run.status == "succeeded":
                    out.summary.succeeded_runs += 1
                    if not is_external:
                        out.demo.covered_succeeded_runs += 1
                    if not is_external and reworks == 0:
                        first_pass_succeeded += 1
                elif run.status == "failed":
                    out.summary.failed_runs += 1
                    if issue_id != "":
                        issue_failures[issue_id] = (
                            issue_failures.get(issue_id, 0) + 1
                        )
                elif run.status == "cancelled":
                    out.summary.cancelled_runs += 1

                trace_id = (
                    (run.execution_context.trace_id or "").strip() or run.id
                )
                project_id = run_project_id(run, issue.project_id)
                error_node_id, error_message = analytics_run_error(run)
                trace = models.AnalyticsRunTrace(
                    project_id=project_id,
                    issue_id=issue_id,
                    issue_source=analytics_issue_source(issue),
                    workflow_task_id=run.execution_context.task_id,
                    run_id=run.id,
                    trace_id=trace_id,
                    status=run.status,
                    duration_ms=duration,
                    awaiting_approval=(
                        not is_external
                        and analytics_waits_for_approval(run)
                        and analytics_sop_cohort_run(run, filter, issue)
                    ),
                    paused=run.status == "waiting" and run.pause_requested,
                    tokens=run.usage.total_tokens,
                    cost_usd=run.usage.cost_usd,
                    cost_known=usage_cost_known(run.usage),
                    tool_calls=run.tool_calls,
                    error_node_id=error_node_id,
                    error_message=error_message,
                    created_at=run.created_at,
                )
                if trace.awaiting_approval and not overview:
                    snapshot_nodes = (
                        run.workflow_snapshot.nodes
                        if run.workflow_snapshot is not None
                        else []
                    )
                    run_nodes = run.nodes or {}
                    for step in snapshot_nodes:
                        node = run_nodes.get(step.id)
                        if (
                            node is not None
                            and node.status == "waiting_approval"
                            and step.name != ""
                        ):
                            trace.approval_steps.append(step.name)
                tapd_id = issue_requirement_tapd_id(issue)
                if tapd_id != "":
                    trace.external_id = tapd_id
                if issue.external_ref is not None:
                    trace.external_url = issue.external_ref.external_url
                if complete:
                    trace.finished_at = run_ended_at(run, now)
                if is_external:
                    assert external is not None
                    trace.execution_duration_ms = (
                        external.execution.execution_duration_ms
                    )
                    trace.origin = "external"
                    trace.source_id = external.source_id
                    trace.workflow_name = external.execution.workflow.name
                    trace.external_id = external.execution.external_execution_id
                    trace.external_url = external.execution.url
                    trace.issue_source = ""
                    trace.finished_at = external.execution.finished_at
                run_trace_index[run.id] = len(out.run_traces)
                out.run_traces.append(trace)
                if issue_id != "":
                    issue_runs[issue_id] = issue_runs.get(issue_id, 0) + 1
                    issue_exec[issue_id] = (
                        issue_exec.get(issue_id, 0) + exec_duration
                    )
                    accumulate_issue_source(
                        sources,
                        _issue_source_for_id(issues_by_id, issue_id),
                        run,
                        exec_duration,
                    )

                workflow = run.workflow_snapshot
                if workflow is None or workflow.id == "":
                    workflow = workflow_defs.get(
                        run.workflow_id, models.WorkflowDefinition()
                    )
                workflow_name = workflow.name
                if workflow_name == "":
                    workflow_name = run.workflow_id
                category = analytics_workflow_category(
                    workflow,
                    workflow_defs.get(
                        run.workflow_id, models.WorkflowDefinition()
                    ),
                )
                accumulate_breakdown(
                    workflows,
                    run.workflow_id,
                    workflow_name,
                    run,
                    reworks,
                    duration,
                    complete,
                    exec_duration,
                )
                wf_acc = workflows.get(run.workflow_id)
                if wf_acc is not None:
                    wf_acc.item.category = category
                    wf_acc.node_count = len(workflow.nodes)
                    wf_acc.node_types = analytics_node_types(workflow.nodes)
                if not is_external:
                    accumulate_version(
                        versions,
                        run.workflow_id,
                        workflow_name,
                        workflow_defs.get(
                            run.workflow_id, models.WorkflowDefinition()
                        ).version,
                        run,
                        duration,
                        complete,
                        exec_duration,
                    )
                    accumulate_breakdown(
                        categories,
                        category,
                        "",
                        run,
                        reworks,
                        duration,
                        complete,
                        exec_duration,
                    )
                    cat_acc = categories.get(category)
                    if (
                        cat_acc is not None
                        and issue_id != ""
                        and run.status == "succeeded"
                    ):
                        cat_acc.issue_ids.add(issue_id)
                else:
                    wf_acc = workflows[run.workflow_id]
                    wf_acc.item.quality_unknown_runs += 1
                    if not exec_known and wf_acc.exec_durations:
                        wf_acc.exec_durations.pop()
                event_at = run.created_at
                if complete:
                    event_at = run_ended_at(run, now)
                if is_external:
                    assert external is not None
                    event_at = external.execution.finished_at
                event_at_naive = utc_naive(event_at) or _EMPTY_RUN_START
                day = _go_day(event_at_naive)
                bucket = analytics_trend_bucket(event_at_naive, filter.grain)
                point = analytics_trend_entry(trends, bucket)
                point.runs += 1
                if not usage_cost_known(run.usage):
                    point.cost_unknown_runs += 1
                point.reworks += reworks
                point.tokens += run.usage.total_tokens
                point.cost_usd += run.usage.cost_usd
                point.input_tokens += run.usage.input_tokens
                point.output_tokens += run.usage.output_tokens
                point.cache_read_tokens += run.usage.cache_read_tokens
                point.cache_write_tokens += run.usage.cache_write_tokens
                point.execution_duration_ms += exec_duration
                if complete:
                    point.duration_ms += duration
                if run.status == "succeeded":
                    point.succeeded += 1
                if run.status == "failed":
                    point.failed += 1
                aware = to_utc_aware(event_at_naive)
                assert aware is not None
                local = aware.astimezone(week_hour_zone).replace(tzinfo=None)
                cell = week_hour[_go_weekday_index(local)][local.hour]
                cell.runs += 1
                cell.tokens += run.usage.total_tokens
                cell.cost_usd += run.usage.cost_usd
                add_analytics_trend_issue(trend_issues, bucket, issue_id)
                user_id = analytics_run_user_id(run, issue)
                accumulate_user_usage(
                    users,
                    user_id,
                    day,
                    run,
                    duration,
                    complete,
                    exec_duration,
                )
                accumulate_analytics_token_usage(
                    token_usage,
                    run,
                    user_id,
                    day,
                    external.execution.usage
                    if is_external and external is not None
                    else None,
                )
                accumulate_project_usage(
                    projects,
                    run_project_id(
                        run,
                        _empty_issue(issues_by_id, issue_id).project_id,
                    ),
                    issue_id,
                    run,
                )
                if is_external:
                    assert external is not None
                    accumulate_insight_models(models_map, external.execution)
                    continue
                definition = {node.id: node for node in workflow.nodes}
                for node_id, node_run in (run.nodes or {}).items():
                    if node_run is None:
                        continue
                    node = definition.get(node_id, models.WorkflowNode())
                    node_duration = 0
                    node_complete = not is_zero(
                        node_run.started_at
                    ) and not is_zero(node_run.finished_at)
                    if node_complete:
                        node_duration = _node_ms(
                            node_run.started_at, node_run.finished_at
                        )
                    key = f"{run.workflow_id}/{node_id}"
                    name = node.name
                    if name == "":
                        name = node_id
                    accumulate_node(
                        nodes,
                        key,
                        name,
                        node_run,
                        node_duration,
                        node_complete,
                    )
                    breakdown = nodes[key].item
                    if breakdown.node_statuses is None:
                        breakdown.node_statuses = {}
                    breakdown.node_statuses[node_run.status] = (
                        breakdown.node_statuses.get(node_run.status, 0) + 1
                    )
                    if (
                        not is_zero(node_run.started_at)
                        or node_run.attempt > 0
                        or node_run.status in ("succeeded", "failed")
                    ):
                        breakdown.started_nodes += 1
                    model = node_run.model
                    if model == "" and node.executor_id != "":
                        model = executor_defs.get(
                            node.executor_id, models.ExecutorDefinition()
                        ).model
                    if model != "":
                        accumulate_node(
                            models_map,
                            model,
                            model,
                            node_run,
                            node_duration,
                            node_complete,
                        )
                    if node_run.status == "failed" and (
                        node_run.error or ""
                    ).strip() != "":
                        current_failures[(run.id, node_id)] = CurrentFailure(
                            code=normalize_failure(node_run.error),
                            started_at=node_run.started_at,
                        )
                    if not overview:
                        if node.agent_id != "":
                            accumulate_node(
                                agents,
                                node.agent_id,
                                _agent_name(agent_defs, node.agent_id),
                                node_run,
                                node_duration,
                                node_complete,
                            )
                        if node.executor_id != "":
                            accumulate_node(
                                executors,
                                node.executor_id,
                                _executor_name(
                                    executor_defs, node.executor_id
                                ),
                                node_run,
                                node_duration,
                                node_complete,
                            )

            signal_run_ids = list(included_run_ids)
            dashboard_runs = platform_runs
            if out.dashboard is not None:
                try:
                    dashboard_runs = (
                        await self.analytics_dashboard_signal_runs(
                            platform_runs, filter, issues_by_id
                        )
                    )
                except Exception:
                    out.data_errors.append("子流程统计读取失败")
                    return out
                signal_run_ids = analytics_dashboard_signal_ids(
                    dashboard_runs, filter, issues_by_id, signal_run_ids
                )
            try:
                signals = await self.analytics_run_signals(signal_run_ids)
            except Exception:
                out.data_errors.append("人工介入统计读取失败")
                return out
            for run_id, signal in signals.items():
                index = run_trace_index.get(run_id)
                if index is None:
                    continue
                trace = out.run_traces[index]
                trace.tool_calls_succeeded = signal.tool_succeeded
                trace.tool_calls_failed = signal.tool_failed
                trace.human_interventions = signal.interventions
                out.demo.tool_calls_succeeded += signal.tool_succeeded
                out.demo.tool_calls_failed += signal.tool_failed
                out.demo.human_interventions += signal.interventions
            out.demo.tool_calls_observed = (
                out.demo.tool_calls_succeeded + out.demo.tool_calls_failed
            )
            if out.demo.tool_calls_observed > 0:
                out.demo.tool_success_rate = (
                    float(out.demo.tool_calls_succeeded)
                    * 100
                    / float(out.demo.tool_calls_observed)
                )
            for trace in out.run_traces:
                if (
                    trace.origin != "external"
                    and trace.status == "succeeded"
                    and trace.human_interventions == 0
                ):
                    out.demo.automated_succeeded_runs += 1
            out.summary.conversation_issues = len(conversation_issues)
            for issue_id in conversation_issues:
                issue = _empty_issue(issues_by_id, issue_id)
                if len(issue_delivery_mr_list(issue)) > 0:
                    out.summary.conversation_issues_with_mr += 1
                if issue.delivery_state == "merged":
                    out.summary.conversation_issues_delivered += 1
            if out.summary.total_runs > 0:
                out.demo.average_tokens_per_run = (
                    float(
                        out.summary.total_tokens
                        - out.summary.conversation_tokens
                    )
                    / float(out.summary.total_runs)
                )
                if out.demo.covered_runs > 0:
                    out.demo.average_human_interventions = (
                        float(out.demo.human_interventions)
                        / float(out.demo.covered_runs)
                    )
            if out.demo.covered_succeeded_runs > 0:
                out.demo.automation_rate = (
                    float(out.demo.automated_succeeded_runs)
                    * 100
                    / float(out.demo.covered_succeeded_runs)
                )
            out.run_traces.sort(
                key=lambda t: (
                    utc_naive(t.created_at) or dt.datetime.min,
                    t.run_id,
                ),
                reverse=True,
            )
            if not overview and included_run_ids:
                if self._is_mysql():
                    try:
                        adapters, levels = await query_analytics_coverage(
                            self.engine, included_run_ids
                        )
                    except Exception:
                        pass
                    else:
                        out.coverage.adapter_events = adapters
                        out.coverage.log_levels = levels
                else:
                    await self.compute_analytics_coverage(
                        included_run_ids, out.coverage
                    )

            if terminal > 0:
                out.summary.completion_rate = (
                    float(out.summary.succeeded_runs) * 100 / float(terminal)
                )
                if quality_terminal > 0:
                    out.summary.first_pass_rate = (
                        float(first_pass_succeeded)
                        * 100
                        / float(quality_terminal)
                    )
                out.summary.average_duration_ms = (
                    terminal_duration // terminal
                )
                out.summary.cancel_rate = (
                    float(out.summary.cancelled_runs) * 100 / float(terminal)
                )
                if execution_measured > 0:
                    out.summary.execution_average_duration_ms = (
                        terminal_exec_duration // execution_measured
                    )
            attempts = out.summary.succeeded_runs + out.summary.failed_runs
            if attempts > 0:
                out.summary.success_rate = (
                    float(out.summary.succeeded_runs) * 100 / float(attempts)
                )
            if cache_denominator > 0:
                out.summary.cache_hit_rate = (
                    float(cache_read_total) * 100 / float(cache_denominator)
                )
            units = out.summary.total_runs + out.summary.conversation_workspaces
            if units > 0:
                known = (
                    cost_known_runs
                    + out.summary.conversation_workspaces
                    - out.summary.conversation_cost_unknown_workspaces
                )
                out.summary.cost_coverage_pct = (
                    float(known) * 100 / float(units)
                )
            if quality_terminal > 0:
                out.summary.wait_average_duration_ms = (
                    terminal_wait_duration // quality_terminal
                )
            issues_count = len(issue_runs)
            if issues_count > 0:
                out.summary.unique_issues = issues_count
                out.summary.runs_per_issue = (
                    float(sum_issue_counts(issue_runs)) / float(issues_count)
                )
                out.summary.failures_per_issue = (
                    float(sum_issue_counts(issue_failures))
                    / float(issues_count)
                )
            out.summary.p50_duration_ms = percentile(terminal_durations, 50)
            out.summary.p95_duration_ms = percentile(terminal_durations, 95)
            out.summary.p99_duration_ms = percentile(terminal_durations, 99)
            out.summary.execution_p50_duration_ms = percentile(
                terminal_exec_durations, 50
            )
            out.summary.execution_p95_duration_ms = percentile(
                terminal_exec_durations, 95
            )
            out.summary.execution_p99_duration_ms = percentile(
                terminal_exec_durations, 99
            )
            exec_values = list(issue_exec.values())
            if exec_values:
                out.summary.issue_p50_execution_duration_ms = percentile(
                    exec_values, 50
                )
                out.summary.issue_p95_execution_duration_ms = percentile(
                    exec_values, 95
                )
            out.workflows = finalize_breakdowns(workflows)
            out.categories = finalize_breakdowns(categories)
            out.workflow_versions = finalize_workflow_versions(versions)
            out.issue_sources = finalize_breakdowns(sources)
            out.user_usage = finalize_user_usage(users)
            out.token_usage = finalize_analytics_token_usage(token_usage)
            out.project_usage = finalize_project_usage(projects)
            out.models = finalize_breakdowns(models_map)
            out.nodes = finalize_breakdowns(nodes)
            apply_breakdown_shares(
                out.workflows,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            apply_breakdown_shares(
                out.categories,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            apply_breakdown_shares(
                out.issue_sources,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            apply_breakdown_shares(
                out.models,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            apply_breakdown_shares(
                out.nodes,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            failure_run_ids = [] if overview else list(included_run_ids)
            try:
                out.failures = await self.analytics_node_failures(
                    failure_run_ids, current_failures
                )
            except Exception:
                out.data_errors.append("节点失败历史读取失败")
                return out
            try:
                merged, missing_merge_time = await self.mr_merge_analytics(
                    filter, issues_by_id, all_time_runs
                )
            except Exception:
                out.data_errors.append("交付统计读取失败")
                return out
            out.mr_merges = merged
            out.summary.merged_mrs_missing_time = missing_merge_time
            out.summary.merged_mrs = len(out.mr_merges)
            if out.dashboard is not None:
                try:
                    await self.analytics_dashboard(
                        filter,
                        dashboard_runs,
                        issues_by_id,
                        workflow_defs,
                        signals,
                        out,
                        all_time_runs=all_time_runs,
                        all_time_merges=(
                            out.mr_merges
                            if is_zero(filter.from_) and is_zero(filter.to)
                            else None
                        ),
                    )
                except Exception:
                    out.data_errors.append("统计趋势读取失败")
                    return out
            for mr in out.mr_merges:
                analytics_trend_entry(
                    trends,
                    analytics_trend_bucket(mr.merged_at, filter.grain),
                ).merged_mrs += 1
            for point in trends.values():
                ids = trend_issues.get(point.date)
                if ids is not None:
                    point.issues = len(ids)
                point.conversation_issues = len(
                    conversation_trend_issues.get(point.date, set())
                )
                out.trend.append(point)
            out.trend.sort(key=lambda item: item.date)
            for weekday in range(7):
                for hour in range(24):
                    cell = week_hour[weekday][hour]
                    if cell.runs == 0:
                        continue
                    cell.weekday = weekday
                    cell.hour = hour
                    out.week_hour.append(cell)
            if overview:
                if filter.origin != "external":
                    out.delivery.issues = count_delivery_groups(
                        filter, platform_runs, issues_by_id
                    )
                out.summary.in_progress_issues = count_in_progress_issues(
                    issue_list, filter
                )
                if filter.scope == "dashboard":
                    # The compact page consumes aggregates, not trace IDs,
                    # MR links or per-person / per-model detail.
                    out.run_traces = []
                    out.mr_merges = []
                    out.trend = []
                    out.week_hour = []
                    out.user_usage = []
                    out.project_usage = []
                    out.workflows = []
                    out.models = []
                    out.nodes = []
                    out.failures = []
                    out.categories = []
                    out.workflow_versions = []
                    out.issue_sources = []
                return out
            out.agents = finalize_breakdowns(agents)
            out.executors = finalize_breakdowns(executors)
            apply_breakdown_shares(
                out.agents,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            apply_breakdown_shares(
                out.executors,
                out.summary.total_tokens,
                out.summary.total_cost_usd,
            )
            if filter.origin != "external":
                out.deliveries = await self.build_deliveries(
                    filter,
                    now,
                    platform_runs,
                    workflow_defs,
                    issues_by_id,
                )
            out.delivery = summarize_deliveries(out.deliveries)
            apply_weekly_throughput(out.summary, out.deliveries, now)
            out.summary.in_progress_issues = count_in_progress_issues(
                issue_list, filter
            )
            return out
        finally:
            apply_analytics_cny(out)

    async def requirement_snapshot(
        self, issue_id: str
    ) -> tuple[models.RequirementSnapshot, bool]:
        """Requirement progress view across issues, runs, tasks and bound workflows."""
        from .requirement import build_requirement_snapshot

        clean = (issue_id or "").strip()
        issue = await self.issues.issue(clean)
        if issue is None:
            return models.RequirementSnapshot(), False
        runs = await self.runs.run_summaries_for(models.AnalyticsFilter(), issue.id) or []
        if runs:
            snapshots = await self._query_analytics_workflow_snapshots(
                [run.id for run in runs]
            )
            if snapshots:
                for run in runs:
                    snapshot = snapshots.get(run.id)
                    if snapshot is not None:
                        run.workflow_snapshot = snapshot
        workflows = {
            workflow.id: workflow for workflow in await self.catalog.workflows()
        }
        tasks = [
            task for task in await self.tasks.tasks() if task.issue_id == issue.id
        ]
        project = await self.projects.project(issue.project_id)
        return (
            build_requirement_snapshot(
                issue, project, runs, tasks, workflows, utc_now()
            ),
            True,
        )

    async def _query_analytics_workflow_snapshots(
        self, run_ids: list[str]
    ) -> dict[str, models.WorkflowDefinition] | None:
        snapshots: dict[str, models.WorkflowDefinition] = {}
        for start in range(0, len(run_ids), 500):
            batch = run_ids[start : start + 500]
            names = ", ".join(f":s{i}" for i in range(len(batch)))
            params = {f"s{i}": value for i, value in enumerate(batch)}
            sql = f"SELECT id, snapshot FROM runs WHERE id IN ({names})"
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                raw = row_get(row, "snapshot")
                if raw is None:
                    return None
                try:
                    value = payload_value(raw)
                    if value is None:
                        snapshot = models.WorkflowDefinition()
                    else:
                        snapshot = models.WorkflowDefinition.from_wire(value)
                except Exception:
                    return None
                snapshots[row_str(row, "id")] = snapshot
        return snapshots

    async def analytics_insight_runs(
        self, filter: models.AnalyticsFilter
    ) -> tuple[list[models.Run], dict[str, InsightAnalyticsExecution]]:
        metadata: dict[str, InsightAnalyticsExecution] = {}
        if (
            filter.origin == "internal"
            or filter.requirements_only
            or filter.issue_source != ""
        ):
            return [], metadata
        rows = await self.insights.insight_executions(filter)
        runs: list[models.Run] = []
        for row in rows:
            v = row.execution
            workflow_id = f"external:{row.source_id}:{v.workflow.id}"
            if filter.workflow_id != "" and filter.workflow_id != workflow_id:
                continue
            run = models.Run(
                id=f"external:{row.id}",
                workflow_id=workflow_id,
                workflow_snapshot=models.WorkflowDefinition(
                    id=workflow_id, name=v.workflow.name
                ),
                status=v.status,
                created_at=v.started_at,
                updated_at=v.finished_at,
                execution_context=models.TelemetryContext(
                    project_id=row.project_id,
                    responsible_user_id=row.user_id,
                ),
                usage=models.TokenUsage(cost_status="reported"),
            )
            for u in v.usage:
                priced = analytics_insight_priced_usage(u)
                run.usage.input_tokens += u.input_tokens
                run.usage.output_tokens += u.output_tokens
                run.usage.cache_read_tokens += u.cache_read_tokens
                run.usage.cache_write_tokens += u.cache_write_tokens
                run.usage.reasoning_tokens += u.reasoning_tokens
                run.usage.cost_usd += priced.cost_usd
                if priced.cost_status == "unknown":
                    run.usage.cost_status = "unknown"
                elif (
                    priced.cost_status == "estimated"
                    and run.usage.cost_status != "unknown"
                ):
                    run.usage.cost_status = "estimated"
            run.usage.total_tokens = (
                run.usage.input_tokens + run.usage.output_tokens
            )
            metadata[run.id] = InsightAnalyticsExecution(
                execution=v, source_id=row.source_id
            )
            runs.append(run)
        return runs, metadata

    async def analytics_run_signals(
        self, run_ids: list[str]
    ) -> dict[str, RunSignals]:
        out: dict[str, RunSignals] = {}
        for start in range(0, len(run_ids), 500):
            batch = run_ids[start : start + 500]
            await self._accumulate_tool_signals(out, batch)
            if not batch:
                continue
            names = ", ".join(f":r{i}" for i in range(len(batch)))
            type_names = ", ".join(
                f":t{i}" for i in range(len(ANALYTICS_HUMAN_EVENT_TYPES))
            )
            params: dict[str, Any] = {
                f"r{i}": value for i, value in enumerate(batch)
            }
            for i, value in enumerate(ANALYTICS_HUMAN_EVENT_TYPES):
                params[f"t{i}"] = value
            sql = (
                "SELECT run_id, node_id, type FROM run_events "
                f"WHERE run_id IN ({names}) AND type IN ({type_names})"
            )
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                run_id = row_str(row, "run_id")
                signal = out.get(run_id)
                if signal is None:
                    signal = RunSignals()
                    out[run_id] = signal
                signal.interventions += 1
                if signal.by_node is None:
                    signal.by_node = {}
                node_id = row_str(row, "node_id")
                counts = signal.by_node.get(node_id)
                if counts is None:
                    counts = models.AnalyticsHumanCounts()
                    signal.by_node[node_id] = counts
                event_type = row_str(row, "type")
                if event_type in ("gate.approved", "node.passed"):
                    counts.approvals += 1
                elif event_type == "gate.rejected":
                    counts.rejections += 1
                else:
                    counts.retries += 1
        return out

    async def _accumulate_tool_signals(
        self, out: dict[str, RunSignals], batch: list[str]
    ) -> None:
        if not batch or self.engine is None:
            return
        is_mysql = self._is_mysql()
        if is_mysql:
            success_expr = (
                "CASE WHEN JSON_EXTRACT(payload, '$.tool.success') IS NOT NULL "
                "THEN JSON_EXTRACT(payload, '$.tool.success') ELSE "
                "(LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(payload, "
                "'$.level')), '')) <> 'error') END"
            )
            filter_expr = (
                "JSON_UNQUOTE(JSON_EXTRACT(payload, '$.category')) = :cat "
                "AND JSON_UNQUOTE(JSON_EXTRACT(payload, '$.name')) = :name "
                "AND JSON_UNQUOTE(JSON_EXTRACT(payload, '$.phase')) = :phase"
            )
        else:
            success_expr = (
                "CASE WHEN json_extract(payload, '$.tool.success') IS NOT NULL "
                "THEN json_extract(payload, '$.tool.success') ELSE "
                "(CASE WHEN lower(coalesce(json_extract(payload, '$.level'), "
                "'') ) = 'error' THEN 0 ELSE 1 END) END"
            )
            filter_expr = (
                "json_extract(payload, '$.category') = :cat "
                "AND json_extract(payload, '$.name') = :name "
                "AND json_extract(payload, '$.phase') = :phase"
            )
        names = ", ".join(f":r{i}" for i in range(len(batch)))
        params: dict[str, Any] = {
            f"r{i}": value for i, value in enumerate(batch)
        }
        params["cat"] = "tool"
        params["name"] = "tool.call"
        params["phase"] = "finish"
        sql = (
            f"SELECT run_id, SUM({success_expr}) AS succeeded, "
            f"SUM(1-({success_expr})) AS failed FROM run_telemetry "
            f"WHERE run_id IN ({names}) AND {filter_expr} GROUP BY run_id"
        )
        try:
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
        except Exception:
            return
        for row in rows:
            run_id = row_str(row, "run_id")
            signal = out.get(run_id)
            if signal is None:
                signal = RunSignals()
                out[run_id] = signal
            signal.tool_succeeded += row_int(row, "succeeded")
            signal.tool_failed += row_int(row, "failed")

    async def analytics_node_failures(
        self,
        run_ids: list[str],
        current: dict[tuple[str, str], CurrentFailure],
    ) -> list[models.AnalyticsFailure]:
        counts: dict[tuple[str, str], int] = {}
        retry_prefix = "执行失败，准备重试："
        for start in range(0, len(run_ids), 500):
            batch = run_ids[start : start + 500]
            names = ", ".join(f":r{i}" for i in range(len(batch)))
            params = {f"r{i}": value for i, value in enumerate(batch)}
            sql = (
                "SELECT run_id, node_id, type, message, ts FROM run_events "
                f"WHERE run_id IN ({names}) "
                "AND type IN ('node.failed', 'node.retry') "
                "AND node_id <> ''"
            )
            async with self.engine.connect() as conn:
                rows = (
                    (await conn.execute(text(sql), params)).mappings().all()
                )
            for row in rows:
                run_id = row_str(row, "run_id")
                node_id = row_str(row, "node_id")
                message = row_str(row, "message")
                message = message.removeprefix(retry_prefix)
                code = normalize_failure(message)
                key = (node_id, code)
                counts[key] = counts.get(key, 0) + 1
                if row_str(row, "type") == "node.failed":
                    run_key = (run_id, node_id)
                    latest = current.get(run_key)
                    if latest is not None and latest.code == code:
                        raw_ts = row_get(row, "ts")
                        if raw_ts is None:
                            del current[run_key]
                        else:
                            event_ts = utc_naive(
                                row_time(row, "ts")
                            ) or dt.datetime.min
                            started = utc_naive(latest.started_at)
                            if started is None:
                                truncated = dt.datetime.min
                            else:
                                truncated = started.replace(
                                    microsecond=(
                                        started.microsecond // 1000
                                    )
                                    * 1000
                                )
                            if not event_ts < truncated:
                                del current[run_key]
        for (_run_id, node_id), latest in current.items():
            key = (node_id, latest.code)
            counts[key] = counts.get(key, 0) + 1
        failures = [
            models.AnalyticsFailure(
                node_id=node_id, code=code, count=count
            )
            for (node_id, code), count in counts.items()
        ]
        failures.sort(key=lambda f: (-f.count, f.node_id, f.code))
        return failures

    async def compute_analytics_coverage(
        self, run_ids: list[str], coverage: models.AnalyticsCoverage
    ) -> None:
        async with self.engine.connect() as conn:
            for run_id in run_ids:
                try:
                    telemetry = await self.runs._load_run_telemetry_all(
                        conn, run_id
                    )
                except Exception:
                    continue
                for event in telemetry:
                    adapter = ""
                    if event.source is not None:
                        adapter = event.source.adapter or ""
                    if adapter == "":
                        adapter = "unknown"
                    coverage.adapter_events[adapter] = (
                        coverage.adapter_events.get(adapter, 0) + 1
                    )
                try:
                    logs = await self.runs._load_run_logs_all(conn, run_id)
                except Exception:
                    continue
                for record in logs:
                    level = record.level or ""
                    if level == "":
                        level = "info"
                    coverage.log_levels[level] = (
                        coverage.log_levels.get(level, 0) + 1
                    )

    Analytics = analytics
    BusinessDomainReport = BusinessQueries.business_domain_report


__all__ = [
    "ANALYTICS_HUMAN_EVENT_TYPES",
    "AnalyticsRepo",
    "CurrentFailure",
    "InsightAnalyticsExecution",
    "accumulate_insight_models",
    "analytics_run_error",
    "normalize_failure",
    "query_analytics_coverage",
]