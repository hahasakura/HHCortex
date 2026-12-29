"""Shared helpers for the analytics repository.

All datetimes are naive UTC unless a helper explicitly converts to a display time zone; zero time is represented as ``None``.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hhcortex.domain import models
from hhcortex.domain.analytics import (
    matches_project,
    run_in_window,
    run_matches_user,
)
from hhcortex.domain.project import run_project_id
from hhcortex.domain.run import run_historical_group, run_is_workspace
from hhcortex.domain.workflow import is_requirement_work_item

from .runs import run_artifact_count, run_duration, run_execution_duration, run_wait_duration

UTC = dt.UTC
DELIVERY_RETRY_PREFIX = "执行失败，准备重试："


# ---------------------------------------------------------------------------
# Time helpers


def is_zero(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def utc_naive(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize to naive UTC; return None for zero time."""
    if value is None or value.year <= 1:
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def to_utc_aware(value: dt.datetime | None) -> dt.datetime | None:
    normalized = utc_naive(value)
    if normalized is None:
        return None
    return normalized.replace(tzinfo=UTC)


def in_zone(value: dt.datetime | None, zone: dt.tzinfo) -> dt.datetime | None:
    aware = to_utc_aware(value)
    if aware is None:
        return None
    return aware.astimezone(zone)


def ms_between(start: dt.datetime | None, end: dt.datetime | None) -> int:
    if start is None or end is None:
        return 0
    delta = end - start
    return delta.days * 86_400_000 + delta.seconds * 1_000 + delta.microseconds // 1_000


def after(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    """Compare timestamps with zero times treated as missing."""
    lv = utc_naive(left)
    rv = utc_naive(right)
    if lv is None:
        return False
    if rv is None:
        return True
    return lv > rv


def before(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    lv = utc_naive(left)
    rv = utc_naive(right)
    if lv is None:
        return False
    if rv is None:
        return False
    return lv < rv


def analytics_week_hour_location(name: str) -> dt.tzinfo:
    name = (name or "").strip()
    if name == "" or name == "Local":
        name = "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        pass
    try:
        return ZoneInfo("Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return dt.timezone(dt.timedelta(hours=8), name="Asia/Shanghai")


def analytics_trend_bucket(at: dt.datetime, grain: str) -> str:
    """Analytics trend time bucket using the datetime's own fields."""
    key = (grain or "").strip().lower()
    if key == "week":
        cal = at.isocalendar()
        return f"{cal[0]}-W{cal[1]:02d}"
    if key in ("month", "all"):
        return at.strftime("%Y-%m")
    return at.strftime("%Y-%m-%d")


def analytics_activity_in_window(at: dt.datetime | None, filter: models.AnalyticsFilter) -> bool:
    if is_zero(at):
        return False
    moment = utc_naive(at)
    start = utc_naive(filter.from_)
    end = utc_naive(filter.to)
    if start is not None and moment < start:
        return False
    return not (end is not None and moment > end)


def business_time_in_window(at: dt.datetime | None, filter: models.AnalyticsFilter) -> bool:
    return analytics_activity_in_window(at, filter)


# ---------------------------------------------------------------------------
# Filter predicates


def analytics_run_in_window(run: models.Run, filter: models.AnalyticsFilter) -> bool:
    return run_in_window(filter, run)


def analytics_run_matches_user(
    run: models.Run, user_id: str, issue: models.Issue
) -> bool:
    return run_matches_user(run, user_id, issue.assignee_user_id)


def analytics_run_user_id(run: models.Run, issue: models.Issue) -> str:
    if run.execution_context.responsible_user_id != 0:
        return str(run.execution_context.responsible_user_id)
    if issue.assignee_user_id != 0:
        return str(issue.assignee_user_id)
    return ""


def analytics_issue_matches_source(issue: models.Issue, source: str) -> bool:
    want = (source or "").strip().lower()
    if want == "":
        return True
    got = (issue.source or "").strip().lower()
    if got == "":
        got = "local"
    return got == want


def analytics_is_requirement_issue(issue: models.Issue) -> bool:
    return issue.id != "" and is_requirement_work_item(issue)


def analytics_issue_source(issue: models.Issue) -> str:
    source = (issue.source or "").strip().lower()
    if source == "":
        return "local"
    return source


def analytics_matches_project(filter: models.AnalyticsFilter, project_id: str) -> bool:
    return matches_project(filter, project_id)


def analytics_project_for_run(run: models.Run, issue_project_id: str) -> str:
    return run_project_id(run, issue_project_id)


def analytics_workflow_category(
    snapshot: models.WorkflowDefinition, fallback: models.WorkflowDefinition
) -> str:
    category = (snapshot.metric_category or "").strip()
    if category != "":
        return category
    return (fallback.metric_category or "").strip()


def analytics_node_types(nodes: list[models.WorkflowNode]) -> dict[str, int]:
    out: dict[str, int] = {}
    for node in nodes or []:
        kind = (node.type or "").strip()
        if kind == "":
            kind = "unknown"
        out[kind] = out.get(kind, 0) + 1
    return out


def usage_cost_known(usage: models.TokenUsage) -> bool:
    status = (usage.cost_status or "").strip().lower()
    if status in ("reported", "estimated"):
        return True
    if status == "unknown":
        return False
    return usage.cost_usd > 0


def conversation_usage_cost_known(usage: models.TokenUsage) -> bool:
    if usage_cost_known(usage):
        return True
    return (
        usage.cost_status == ""
        and usage.input_tokens == 0
        and usage.output_tokens == 0
        and usage.total_tokens == 0
        and usage.cache_read_tokens == 0
        and usage.cache_write_tokens == 0
        and usage.reasoning_tokens == 0
        and usage.cost_usd == 0
    )


def analytics_waits_for_approval(run: models.Run) -> bool:
    return (
        run.status == "waiting"
        and not run.pause_requested
        and not run_is_workspace(run)
        and not run_historical_group(run)
        and run.workflow_id != "scheduled-baseline-align"
        and run.workflow_snapshot.id != "scheduled-baseline-align"
    )


def analytics_sop_cohort_run(
    run: models.Run, filter: models.AnalyticsFilter, issue: models.Issue
) -> bool:
    return (
        not run_is_workspace(run)
        and not run_historical_group(run)
        and run.execution_context.parent_run_id == ""
        and (filter.workflow_id == "" or run.workflow_id == filter.workflow_id)
        and matches_project(filter, run_project_id(run, issue.project_id))
        and analytics_run_in_window(run, filter)
        and analytics_run_matches_user(run, filter.user_id, issue)
        and analytics_issue_matches_source(issue, filter.issue_source)
        and (not filter.requirements_only or analytics_is_requirement_issue(issue))
    )


# ---------------------------------------------------------------------------
# Run metrics and aggregation helpers


def run_reworks(run: models.Run) -> int:
    total = 0
    for node in (run.nodes or {}).values():
        if node is not None:
            total += node.rework_count
    return total


def analytics_run_duration(
    run: models.Run, now: dt.datetime
) -> tuple[int, bool]:
    complete = run.status in ("succeeded", "failed", "cancelled")
    return run_duration(run, now), complete


def analytics_run_execution_duration(run: models.Run) -> int:
    return run_execution_duration(run)


def analytics_run_wait_duration(run: models.Run, now: dt.datetime) -> int:
    return run_wait_duration(run, now)


def analytics_run_artifact_count(run: models.Run) -> int:
    return run_artifact_count(run)


def analytics_run_error(run: models.Run) -> tuple[str, str]:
    ids = [
        node_id
        for node_id, node in (run.nodes or {}).items()
        if node is not None
        and node.status == "failed"
        and (node.error or "").strip() != ""
    ]
    if not ids:
        return "", ""
    ids.sort()
    node = run.nodes[ids[0]]
    return ids[0], normalize_failure(node.error)


# ---------------------------------------------------------------------------
# Trend helpers


def analytics_trend_entry(
    trends: dict[str, models.AnalyticsTrendPoint], bucket: str
) -> models.AnalyticsTrendPoint:
    point = trends.get(bucket)
    if point is None:
        point = models.AnalyticsTrendPoint(date=bucket)
        trends[bucket] = point
    return point


def add_analytics_trend_issue(
    trend_issues: dict[str, set[str]], bucket: str, issue_id: str
) -> None:
    if issue_id == "":
        return
    bucket_set = trend_issues.get(bucket)
    if bucket_set is None:
        bucket_set = set()
        trend_issues[bucket] = bucket_set
    bucket_set.add(issue_id)


# ---------------------------------------------------------------------------
# Failure normalization (ports gitwork.Redact + normalizeFailure)


_URL_USERINFO = re.compile(r"(?i)\b(https?|git|ssh|git\+ssh|ssh\+git)://([^\s/@]+)@")


def _redact_url_userinfo(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        scheme, info = match.group(1), match.group(2)
        lower = scheme.lower()
        if lower.startswith("ssh") or lower.endswith("+ssh"):
            if ":" in info:
                user = info.split(":", 1)[0]
                return f"{scheme}://{user}:***@"
            return match.group(0)
        return f"{scheme}://***@"

    return _URL_USERINFO.sub(replace, text)


def _split_token_candidates(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if raw == "":
        return []
    out = [raw]
    lower = raw.lower()
    for prefix in ("oauth2:", "private:"):
        if lower.startswith(prefix):
            token = raw[len(prefix) :].strip()
            if token:
                out.append(token)
            break
    return out


def redact_git_output(text: str, tokens: list[str] | None = None) -> str:
    text = _redact_url_userinfo(text)
    seen: set[str] = set()
    env_token = (os.environ.get("AGENTFLOW_GIT_TOKEN") or "").strip()
    for raw in list(tokens or []) + ([env_token] if env_token else []):
        for candidate in _split_token_candidates(raw):
            if candidate == "" or candidate in seen:
                continue
            seen.add(candidate)
            text = text.replace(candidate, "***")
    return text


def normalize_failure(message: str) -> str:
    first_line = (message or "").split("\n", 1)[0]
    message = redact_git_output((first_line or "").strip())
    if len(message) > 160:
        message = message[:160]
    if message == "":
        return "unknown failure"
    return message


# ---------------------------------------------------------------------------
# Statistics helpers


def percentile(values: list[int], pct: int) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = (len(ordered) * pct + 99) // 100 - 1
    index = max(index, 0)
    if index >= len(ordered):
        index = len(ordered) - 1
    return ordered[index]


def sum_issue_counts(values: dict[str, int]) -> int:
    return sum(values.values())


def issue_in_progress(issue: models.Issue) -> bool:
    if (issue.delivery_state or "").strip().lower() == "merged":
        return False
    status = (issue.status or "").strip().lower()
    return status not in ("done", "closed", "cancelled", "canceled")


def count_in_progress_issues(
    issues: list[models.Issue], filter: models.AnalyticsFilter
) -> int:
    total = 0
    for issue in issues:
        if not matches_project(filter, issue.project_id):
            continue
        if filter.workflow_id != "" and issue.workflow_id != filter.workflow_id:
            continue
        if filter.issue_source != "" and not analytics_issue_matches_source(
            issue, filter.issue_source
        ):
            continue
        if filter.requirements_only and not analytics_is_requirement_issue(issue):
            continue
        if (
            filter.user_id != ""
            and str(issue.assignee_user_id) != filter.user_id
        ):
            continue
        if not issue_in_progress(issue):
            continue
        total += 1
    return total


def apply_weekly_throughput(
    summary: models.AnalyticsSummary,
    deliveries: list[models.AnalyticsDelivery],
    now: dt.datetime,
) -> None:
    since = now - dt.timedelta(days=7)
    latest = now + dt.timedelta(minutes=1)
    issues: set[str] = set()
    contributors: set[str] = set()
    for item in deliveries:
        if not item.delivered or is_zero(item.last_run_at):
            continue
        last = utc_naive(item.last_run_at)
        if last is not None and (last < since or last > latest):
            continue
        issues.add(item.issue_id)
        if item.user_id != "":
            contributors.add(item.user_id)
    summary.weekly_delivered_issues = len(issues)
    summary.weekly_active_contributors = len(contributors)
    if contributors:
        summary.weekly_throughput_per_user = len(issues) / len(contributors)


def analytics_usage_message_times(
    created_at: dt.datetime | None, started_at: dt.datetime | None
) -> dt.datetime | None:
    """Zero time is None; message time falls back to started_at."""
    if not is_zero(created_at):
        return utc_naive(created_at)
    if not is_zero(started_at):
        return utc_naive(started_at)
    return None


__all__ = [
    "DELIVERY_RETRY_PREFIX",
    "UTC",
    "add_analytics_trend_issue",
    "after",
    "analytics_activity_in_window",
    "analytics_is_requirement_issue",
    "analytics_issue_matches_source",
    "analytics_issue_source",
    "analytics_node_types",
    "analytics_run_artifact_count",
    "analytics_run_duration",
    "analytics_run_error",
    "analytics_run_execution_duration",
    "analytics_run_in_window",
    "analytics_run_matches_user",
    "analytics_run_user_id",
    "analytics_run_wait_duration",
    "analytics_sop_cohort_run",
    "analytics_trend_bucket",
    "analytics_trend_entry",
    "analytics_waits_for_approval",
    "analytics_week_hour_location",
    "analytics_workflow_category",
    "apply_weekly_throughput",
    "before",
    "business_time_in_window",
    "conversation_usage_cost_known",
    "count_in_progress_issues",
    "in_zone",
    "is_zero",
    "issue_in_progress",
    "ms_between",
    "normalize_failure",
    "percentile",
    "redact_git_output",
    "run_reworks",
    "sum_issue_counts",
    "to_utc_aware",
    "usage_cost_known",
    "utc_naive",
]