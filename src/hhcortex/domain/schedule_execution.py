"""Schedule job execution usage, timeout, session and trace helpers."""

from __future__ import annotations

import datetime as dt
import secrets

from .constants import AnalyticsUSDToCNY
from .models import ScheduleJob, ScheduleJobExecution, TokenUsage
from .token_pricing import analytics_priced_usage, usage_input_includes_cache
from .user import DomainError, is_agent_cli_kind

DefaultScheduleTimeoutMinutes = 30
MaxScheduleTimeoutMinutes = 240
ScheduleSessionFixed = "fixed"
ScheduleSessionKeepDefault = 50
ScheduleSessionKeepUnlimited = -1
ScheduleSessionKeepChoices: list[int] = [10, 50, 100]


def _usage_total_tokens(usage: TokenUsage) -> int:
    if usage.total_tokens > 0:
        return usage.total_tokens
    return usage.input_tokens + usage.output_tokens


def usage_total_tokens(usage: TokenUsage) -> int:
    return _usage_total_tokens(usage)


def price_schedule_execution_usage(model: str, usage: TokenUsage) -> TokenUsage:
    raw = (model or "").strip().lower()
    engine = "codebuddy"
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        if prefix in ("codex", "claude-code", "codebuddy") or is_agent_cli_kind(prefix):
            engine, raw = prefix, rest.strip()
    return analytics_priced_usage(raw, usage, usage_input_includes_cache(engine, raw))


def record_execution_usage(execution: ScheduleJobExecution, model: str, usage: TokenUsage | None) -> None:
    if usage is None:
        return
    if (
        _usage_total_tokens(usage) == 0
        and usage.input_tokens == 0
        and usage.output_tokens == 0
        and usage.cache_read_tokens == 0
        and usage.cache_write_tokens == 0
        and usage.reasoning_tokens == 0
        and usage.cost_usd == 0
    ):
        return
    priced = price_schedule_execution_usage(model, usage)
    execution.model = (model or "").strip()
    execution.usage = priced
    execution.cost_cny = None
    if priced.cost_status in ("estimated", "reported"):
        execution.cost_cny = priced.cost_usd * AnalyticsUSDToCNY


def execution_total_tokens(execution: ScheduleJobExecution) -> int:
    if execution.usage is None:
        return 0
    return _usage_total_tokens(execution.usage)


def record_usage(execution: ScheduleJobExecution, model: str, usage: TokenUsage | None) -> None:
    """Compatibility alias for ``ScheduleJobExecution.RecordUsage``."""
    record_execution_usage(execution, model, usage)


def schedule_job_execution_id(trace_id: str) -> str:
    return "sjx-" + trace_id


def schedule_job_execution_finished(execution: ScheduleJobExecution) -> bool:
    return execution.status != "" and execution.status != "running"


def schedule_job_execution_matches_search(execution: ScheduleJobExecution, query: str) -> bool:
    if query == "":
        return True
    fields = [
        execution.job_name,
        execution.job_id,
        execution.trace_id,
        execution.error,
        execution.assistant_message,
    ]
    for item in execution.runs:
        fields.extend([item.issue_title, item.issue_id, item.run_id])
    return any(query in (field or "").lower() for field in fields)


def normalize_schedule_timeout_minutes(minutes: int) -> int:
    if minutes == 0:
        return DefaultScheduleTimeoutMinutes
    if minutes < 1 or minutes > MaxScheduleTimeoutMinutes:
        raise DomainError(f"执行超时必须为 1–{MaxScheduleTimeoutMinutes} 分钟")
    return minutes


def schedule_job_execution_timeout(job: ScheduleJob) -> dt.timedelta:
    try:
        minutes = normalize_schedule_timeout_minutes(job.timeout_minutes)
    except DomainError:
        minutes = DefaultScheduleTimeoutMinutes
    return dt.timedelta(minutes=minutes)


def schedule_job_uses_fixed_session(job: ScheduleJob) -> bool:
    return job.skip_dispatch and job.session_mode == ScheduleSessionFixed


def normalize_schedule_session_keep(value: int) -> int:
    if value == 0:
        return ScheduleSessionKeepDefault
    if value == ScheduleSessionKeepUnlimited:
        return value
    if value in ScheduleSessionKeepChoices:
        return value
    raise DomainError("保留会话数只能是 10、50、100 或不限")


def schedule_job_session_keep_limit(job: ScheduleJob) -> int:
    if (
        not job.skip_dispatch
        or schedule_job_uses_fixed_session(job)
        or job.session_keep == ScheduleSessionKeepUnlimited
    ):
        return 0
    if job.session_keep <= 0:
        return ScheduleSessionKeepDefault
    return job.session_keep


def schedule_job_kind(job: ScheduleJob) -> str:
    if job.skip_dispatch:
        return "assistant"
    return "trigger"


def new_trace_id() -> str:
    return secrets.token_hex(16)