"""Analytics dimension accumulators."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from hhcortex.domain import models
from hhcortex.domain.project import run_project_id

from .analytics_common import (
    add_analytics_trend_issue,
    analytics_issue_source,
    analytics_run_user_id,
    analytics_trend_bucket,
    analytics_trend_entry,
    conversation_usage_cost_known,
    percentile,
    usage_cost_known,
    utc_naive,
)


@dataclass
class AnalyticsAccumulator:
    item: models.AnalyticsBreakdown = field(default_factory=models.AnalyticsBreakdown)
    durations: list[int] = field(default_factory=list)
    duration: int = 0
    exec_durations: list[int] = field(default_factory=list)
    exec_duration: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    tool_calls: int = 0
    node_runs: int = 0
    retried_nodes: int = 0
    rework_nodes: int = 0
    models: dict[str, int] = field(default_factory=dict)
    node_types: dict[str, int] = field(default_factory=dict)
    node_count: int = 0
    issue_ids: set[str] = field(default_factory=set)


@dataclass
class AnalyticsVersionAccumulator:
    item: models.AnalyticsWorkflowVersion = field(
        default_factory=models.AnalyticsWorkflowVersion
    )
    durations: list[int] = field(default_factory=list)
    duration: int = 0
    exec_durations: list[int] = field(default_factory=list)
    exec_duration: int = 0


@dataclass
class AnalyticsUserAccumulator:
    item: models.AnalyticsUserUsage = field(default_factory=models.AnalyticsUserUsage)


@dataclass
class AnalyticsProjectAccumulator:
    item: models.AnalyticsProjectUsage = field(
        default_factory=models.AnalyticsProjectUsage
    )
    issues: set[str] = field(default_factory=set)


def accumulate_breakdown_usage(
    value: AnalyticsAccumulator, usage: models.TokenUsage
) -> None:
    if not usage_cost_known(usage):
        value.item.cost_unknown_runs += 1
    value.item.tokens += usage.total_tokens
    value.item.cost_usd += usage.cost_usd
    value.input_tokens += usage.input_tokens
    value.output_tokens += usage.output_tokens
    value.cache_read_tokens += usage.cache_read_tokens
    value.cache_write_tokens += usage.cache_write_tokens


def count_breakdown_status(
    item: models.AnalyticsBreakdown, status: str, active: bool
) -> None:
    if status == "succeeded":
        item.succeeded += 1
    elif status == "failed":
        item.failed += 1
    elif status == "cancelled":
        item.cancelled += 1
    if active:
        item.active += 1


def accumulate_breakdown_duration(
    value: AnalyticsAccumulator, duration: int, exec_duration: int
) -> None:
    value.duration += duration
    value.durations.append(duration)
    value.exec_duration += exec_duration
    value.exec_durations.append(exec_duration)


def accumulate_breakdown(
    values: dict[str, AnalyticsAccumulator],
    key: str,
    name: str,
    run: models.Run,
    reworks: int,
    duration: int,
    complete: bool,
    exec_duration: int,
) -> None:
    value = values.get(key)
    if value is None:
        value = AnalyticsAccumulator(
            item=models.AnalyticsBreakdown(key=key, name=name)
        )
        values[key] = value
    if name != "":
        value.item.name = name
    value.item.runs += 1
    value.item.reworks += reworks
    value.item.tool_calls += run.tool_calls
    accumulate_breakdown_usage(value, run.usage)
    count_breakdown_status(
        value.item,
        run.status,
        run.status == "running" or run.status == "waiting",
    )
    if complete:
        accumulate_breakdown_duration(value, duration, exec_duration)


def accumulate_node(
    values: dict[str, AnalyticsAccumulator],
    key: str,
    name: str,
    node: models.NodeRun,
    duration: int,
    complete: bool,
) -> None:
    value = values.get(key)
    if value is None:
        value = AnalyticsAccumulator(
            item=models.AnalyticsBreakdown(key=key, name=name)
        )
        values[key] = value
    if name != "":
        value.item.name = name
    value.item.runs += 1
    value.item.reworks += node.rework_count
    value.item.tool_calls += node.tool_calls
    accumulate_breakdown_usage(value, node.usage)
    value.node_runs += 1
    if node.attempt > 1:
        value.retried_nodes += 1
    if node.rework_count > 0:
        value.rework_nodes += 1
    if node.model != "":
        value.models[node.model] = value.models.get(node.model, 0) + 1
    count_breakdown_status(
        value.item,
        node.status,
        node.status in ("running", "waiting_approval"),
    )
    if node.status == "failed":
        value.item.failed_nodes += 1
    if complete:
        accumulate_breakdown_duration(value, duration, duration)


def accumulate_version(
    values: dict[str, AnalyticsVersionAccumulator],
    workflow_id: str,
    workflow_name: str,
    fallback_version: int,
    run: models.Run,
    duration: int,
    complete: bool,
    exec_duration: int,
) -> None:
    snapshot = run.workflow_snapshot
    if snapshot.published_revision == 0 and snapshot.status in ("draft", "archived"):
        return
    version = snapshot.version
    if version <= 0:
        version = fallback_version
    key = f"{workflow_id}#{version}"
    value = values.get(key)
    if value is None:
        value = AnalyticsVersionAccumulator(
            item=models.AnalyticsWorkflowVersion(
                workflow_id=workflow_id,
                name=workflow_name,
                version=version,
                insufficient_sample=True,
            )
        )
        values[key] = value
    if workflow_name != "":
        value.item.name = workflow_name
    value.item.runs += 1
    if not usage_cost_known(run.usage):
        value.item.cost_unknown_runs += 1
    value.item.tokens += run.usage.total_tokens
    value.item.cost_usd += run.usage.cost_usd
    if run.status == "succeeded":
        value.item.succeeded += 1
    if run.status == "failed":
        value.item.failed += 1
    if complete:
        value.duration += duration
        value.durations.append(duration)
        value.exec_duration += exec_duration
        value.exec_durations.append(exec_duration)


def analytics_user_entry(
    values: dict[str, AnalyticsUserAccumulator], user_id: str, day: str
) -> AnalyticsUserAccumulator:
    if user_id == "":
        user_id = "unassigned"
    key = f"{user_id}\x00{day}"
    value = values.get(key)
    if value is None:
        value = AnalyticsUserAccumulator(
            item=models.AnalyticsUserUsage(
                user_id=user_id, date=day, cost_known=True
            )
        )
        values[key] = value
    return value


def accumulate_user_usage(
    values: dict[str, AnalyticsUserAccumulator],
    user_id: str,
    day: str,
    run: models.Run,
    duration: int,
    complete: bool,
    exec_duration: int,
) -> None:
    value = analytics_user_entry(values, user_id, day)
    value.item.runs += 1
    value.item.tokens += run.usage.total_tokens
    value.item.input_tokens += run.usage.input_tokens
    value.item.output_tokens += run.usage.output_tokens
    value.item.cache_read_tokens += run.usage.cache_read_tokens
    value.item.cache_write_tokens += run.usage.cache_write_tokens
    value.item.cost_usd += run.usage.cost_usd
    value.item.execution_duration_ms += exec_duration
    if not usage_cost_known(run.usage):
        value.item.cost_known = False
    if run.status == "succeeded":
        value.item.success += 1
    if run.status == "failed":
        value.item.failed += 1
    if complete:
        value.item.duration_ms += duration


def analytics_project_entry(
    values: dict[str, AnalyticsProjectAccumulator], project_id: str
) -> AnalyticsProjectAccumulator:
    return _project_entry_impl(values, project_id)


def _project_entry_impl(
    values: dict[str, AnalyticsProjectAccumulator], project_id: str
) -> AnalyticsProjectAccumulator:
    if project_id == "":
        project_id = "unassigned"
    value = values.get(project_id)
    if value is None:
        value = AnalyticsProjectAccumulator(
            item=models.AnalyticsProjectUsage(
                project_id=project_id, cost_known=True
            ),
            issues=set(),
        )
        values[project_id] = value
    return value


def accumulate_project_usage(
    values: dict[str, AnalyticsProjectAccumulator],
    project_id: str,
    issue_id: str,
    run: models.Run,
) -> None:
    value = _project_entry_impl(values, project_id)
    value.item.runs += 1
    value.item.tokens += run.usage.total_tokens
    value.item.cost_usd += run.usage.cost_usd
    if not usage_cost_known(run.usage):
        value.item.cost_known = False
    if run.status == "succeeded":
        value.item.success += 1
    if run.status == "failed":
        value.item.failed += 1
    if issue_id != "":
        value.issues.add(issue_id)


def finalize_breakdowns(
    values: dict[str, AnalyticsAccumulator],
) -> list[models.AnalyticsBreakdown]:
    out: list[models.AnalyticsBreakdown] = []
    for value in values.values():
        item = value.item
        terminal = item.succeeded + item.failed
        if terminal > 0:
            item.success_rate = item.succeeded * 100 / terminal
        if (all_count := terminal + item.cancelled) > 0:
            item.cancel_rate = item.cancelled * 100 / all_count
            item.rework_rate = item.reworks * 100 / item.runs
        if value.durations:
            item.average_duration_ms = value.duration // len(value.durations)
            item.p95_duration_ms = percentile(value.durations, 95)
        if value.exec_durations:
            item.average_execution_duration_ms = value.exec_duration // len(
                value.exec_durations
            )
            item.p95_execution_duration_ms = percentile(value.exec_durations, 95)
        item.input_tokens = value.input_tokens
        item.output_tokens = value.output_tokens
        item.cache_read_tokens = value.cache_read_tokens
        item.cache_write_tokens = value.cache_write_tokens
        item.tool_calls = value.tool_calls
        item.node_runs = value.node_runs
        item.retried_nodes = value.retried_nodes
        item.rework_nodes = value.rework_nodes
        if value.node_runs > 0:
            item.retry_rate = value.retried_nodes * 100 / value.node_runs
        if value.models:
            item.model_mix = dict(value.models)
        if value.node_types:
            item.node_types = dict(value.node_types)
            item.node_count = value.node_count
        if value.issue_ids:
            item.completed_issues = len(value.issue_ids)
        out.append(item)
    out.sort(key=lambda item: (-item.runs, item.name))
    return out


def finalize_workflow_versions(
    values: dict[str, AnalyticsVersionAccumulator],
) -> list[models.AnalyticsWorkflowVersion]:
    out: list[models.AnalyticsWorkflowVersion] = []
    for value in values.values():
        item = value.item
        terminal = item.succeeded + item.failed
        if terminal > 0:
            item.success_rate = item.succeeded * 100 / terminal
        if value.durations:
            item.average_duration_ms = value.duration // len(value.durations)
        if value.exec_durations:
            item.average_execution_duration_ms = value.exec_duration // len(
                value.exec_durations
            )
        item.insufficient_sample = terminal < 5
        out.append(item)
    out.sort(key=lambda item: (item.workflow_id, -item.version))
    return out


def finalize_user_usage(
    values: dict[str, AnalyticsUserAccumulator],
) -> list[models.AnalyticsUserUsage]:
    out = [value.item for value in values.values()]
    out.sort(key=lambda item: item.date, reverse=False)
    # Sort by date descending, then tokens descending on equal date.
    out.sort(key=lambda item: (item.date, item.tokens), reverse=True)
    return out


def finalize_project_usage(
    values: dict[str, AnalyticsProjectAccumulator],
) -> list[models.AnalyticsProjectUsage]:
    out: list[models.AnalyticsProjectUsage] = []
    for value in values.values():
        value.item.unique_issues = len(value.issues)
        out.append(value.item)
    out.sort(key=lambda item: (-item.tokens, -item.runs))
    return out


def apply_breakdown_shares(
    items: list[models.AnalyticsBreakdown],
    total_tokens: int,
    total_cost_usd: float,
) -> None:
    for item in items:
        if total_tokens > 0:
            item.token_share_pct = item.tokens * 100 / total_tokens
        if total_cost_usd > 0:
            item.cost_share_pct = item.cost_usd * 100 / total_cost_usd


def analytics_source_entry(
    values: dict[str, AnalyticsAccumulator], source: str
) -> AnalyticsAccumulator:
    if source == "":
        source = "local"
    value = values.get(source)
    if value is None:
        value = AnalyticsAccumulator(
            item=models.AnalyticsBreakdown(key=source, name=source)
        )
        values[source] = value
    return value


def accumulate_issue_source(
    values: dict[str, AnalyticsAccumulator],
    source: str,
    run: models.Run,
    exec_duration: int,
) -> None:
    value = analytics_source_entry(values, source)
    value.item.runs += 1
    value.item.tokens += run.usage.total_tokens
    value.item.cost_usd += run.usage.cost_usd
    value.input_tokens += run.usage.input_tokens
    value.output_tokens += run.usage.output_tokens
    value.cache_read_tokens += run.usage.cache_read_tokens
    value.cache_write_tokens += run.usage.cache_write_tokens
    value.item.tool_calls += run.tool_calls
    if run.status == "succeeded":
        value.item.succeeded += 1
        value.issue_ids.add((run.execution_context.issue_id or "").strip())
    if run.status == "failed":
        value.item.failed += 1
    if run.status == "cancelled":
        value.item.cancelled += 1
    if exec_duration > 0:
        value.exec_duration += exec_duration
        value.exec_durations.append(exec_duration)


def accumulate_conversation_run(
    summary: models.AnalyticsSummary,
    issues: set[str],
    trends: dict[str, models.AnalyticsTrendPoint],
    trend_issues: dict[str, set[str]],
    users: dict[str, AnalyticsUserAccumulator],
    projects: dict[str, AnalyticsProjectAccumulator],
    sources: dict[str, AnalyticsAccumulator],
    run: models.Run,
    issue: models.Issue,
    grain: str,
) -> None:
    usage = run.usage
    known = conversation_usage_cost_known(usage)
    issue_id = (run.execution_context.issue_id or "").strip()
    summary.conversation_workspaces += 1
    summary.conversation_tokens += usage.total_tokens
    summary.conversation_cost_usd += usage.cost_usd
    if not known:
        summary.conversation_cost_unknown_workspaces += 1
    summary.total_tokens += usage.total_tokens
    summary.total_cost_usd += usage.cost_usd
    summary.cost_reported_usd += usage.cost_usd
    summary.input_tokens += usage.input_tokens
    summary.output_tokens += usage.output_tokens
    summary.cache_read_tokens += usage.cache_read_tokens
    summary.cache_write_tokens += usage.cache_write_tokens
    summary.reasoning_tokens += usage.reasoning_tokens
    if issue_id != "":
        issues.add(issue_id)
        summary.conversation_linked_workspaces += 1
    at = utc_naive(run.created_at) or dt.datetime.min
    bucket = analytics_trend_bucket(at, grain)
    point = analytics_trend_entry(trends, bucket)
    point.tokens += usage.total_tokens
    point.cost_usd += usage.cost_usd
    point.conversation_workspaces += 1
    point.conversation_tokens += usage.total_tokens
    point.conversation_cost_usd += usage.cost_usd
    if not known:
        point.conversation_cost_unknown_workspaces += 1
    point.input_tokens += usage.input_tokens
    point.output_tokens += usage.output_tokens
    point.cache_read_tokens += usage.cache_read_tokens
    point.cache_write_tokens += usage.cache_write_tokens
    add_analytics_trend_issue(trend_issues, bucket, issue_id)
    if known and usage.total_tokens == 0 and usage.cost_usd == 0 and issue_id == "":
        return
    day = at.strftime("%Y-%m-%d")
    user = analytics_user_entry(users, analytics_run_user_id(run, issue), day)
    user.item.tokens += usage.total_tokens
    user.item.input_tokens += usage.input_tokens
    user.item.output_tokens += usage.output_tokens
    user.item.cache_read_tokens += usage.cache_read_tokens
    user.item.cache_write_tokens += usage.cache_write_tokens
    user.item.cost_usd += usage.cost_usd
    user.item.cost_known = user.item.cost_known and known
    project = _project_entry_impl(
        projects, run_project_id(run, issue.project_id)
    )
    project.item.tokens += usage.total_tokens
    project.item.cost_usd += usage.cost_usd
    project.item.cost_known = project.item.cost_known and known
    if issue_id == "":
        return
    project.issues.add(issue_id)
    value = analytics_source_entry(sources, analytics_issue_source(issue))
    value.item.tokens += usage.total_tokens
    value.item.cost_usd += usage.cost_usd
    if not known:
        value.item.cost_unknown_runs += 1
    value.input_tokens += usage.input_tokens
    value.output_tokens += usage.output_tokens
    value.cache_read_tokens += usage.cache_read_tokens
    value.cache_write_tokens += usage.cache_write_tokens


__all__ = [
    "AnalyticsAccumulator",
    "AnalyticsProjectAccumulator",
    "AnalyticsUserAccumulator",
    "AnalyticsVersionAccumulator",
    "accumulate_breakdown",
    "accumulate_breakdown_duration",
    "accumulate_breakdown_usage",
    "accumulate_conversation_run",
    "accumulate_issue_source",
    "accumulate_node",
    "accumulate_project_usage",
    "accumulate_user_usage",
    "accumulate_version",
    "analytics_project_entry",
    "analytics_source_entry",
    "analytics_user_entry",
    "apply_breakdown_shares",
    "count_breakdown_status",
    "finalize_breakdowns",
    "finalize_project_usage",
    "finalize_user_usage",
    "finalize_workflow_versions",
]