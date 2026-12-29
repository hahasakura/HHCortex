"""Analytics repricing and CNY reporting."""

from __future__ import annotations

import copy

from hhcortex.domain import models
from hhcortex.domain.run import run_is_workspace
from hhcortex.domain.token_pricing import (
    AnalyticsPricingVersion,
    AnalyticsUSDToCNY,
    analytics_priced_usage,
    usage_input_includes_cache,
)

from .analytics_common import usage_cost_known


def analytics_priced_run(run: models.Run) -> models.Run:
    """Reprice a copy for analytics; raw persisted rows stay intact."""
    if run_is_workspace(run):
        return copy.copy(run)
    nodes: dict[str, models.NodeRun] = {}
    input_tokens = output_tokens = read_tokens = write_tokens = total_tokens = 0
    cost = 0.0
    known, reported = True, True
    for node_id, original in (run.nodes or {}).items():
        if original is None:
            continue
        node = copy.copy(original)
        usage = copy.copy(node.usage)
        if (
            node.provider == "codebuddy"
            and usage.cost_status == "reported"
            and usage.cost_usd == 0
        ):
            usage.cost_status = ""
        usage = analytics_priced_usage(
            node.model,
            usage,
            usage_input_includes_cache(node.provider, node.model),
        )
        node.usage = usage
        nodes[node_id] = node
        input_tokens += usage.input_tokens
        output_tokens += usage.output_tokens
        read_tokens += usage.cache_read_tokens
        write_tokens += usage.cache_write_tokens
        total_tokens += usage.total_tokens
        cost += usage.cost_usd
        known = known and usage_cost_known(usage)
        reported = reported and usage.cost_status == "reported"
    u = run.usage
    if not nodes:
        priced = analytics_priced_usage("", u, False)
        if priced.cost_status == "reported":
            out = copy.copy(run)
            out.nodes = nodes
            out.usage = priced
            return out
    if (
        input_tokens != u.input_tokens
        or output_tokens != u.output_tokens
        or read_tokens != u.cache_read_tokens
        or write_tokens != u.cache_write_tokens
        or total_tokens != u.total_tokens
    ):
        known = False
    if not nodes and (u.cost_usd != 0 or u.reasoning_tokens != 0):
        known = False
    out = copy.copy(run)
    out.nodes = nodes
    out.usage = copy.copy(u)
    out.usage.cost_usd = cost
    out.usage.cost_status = "unknown"
    out.usage.cost_pricing_version = AnalyticsPricingVersion
    if known:
        out.usage.cost_status = "estimated"
        if reported and nodes:
            out.usage.cost_status = "reported"
    return out


def analytics_insight_priced_usage(usage: models.InsightUsage) -> models.TokenUsage:
    token_usage = models.TokenUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        total_tokens=usage.input_tokens + usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        cost_status=usage.cost_status,
    )
    if usage.cost_usd is not None:
        token_usage.cost_usd = usage.cost_usd
    return analytics_priced_usage(usage.model, token_usage, True)


def apply_analytics_cny(out: models.AnalyticsSnapshot) -> None:
    fx = AnalyticsUSDToCNY
    summary = out.summary
    summary.cost_currency = "CNY"
    summary.usd_to_cny = fx
    summary.cost_pricing_version = AnalyticsPricingVersion
    summary.total_cost_cny = summary.total_cost_usd * fx
    summary.cost_reported_cny = summary.cost_reported_usd * fx
    summary.conversation_cost_cny = summary.conversation_cost_usd * fx
    out.delivery.total_cost_cny = out.delivery.total_cost_usd * fx
    for point in out.trend:
        point.cost_cny = point.cost_usd * fx
        point.conversation_cost_cny = point.conversation_cost_usd * fx
    for cell in out.week_hour:
        cell.cost_cny = cell.cost_usd * fx
    for bucket in (
        out.workflows,
        out.agents,
        out.executors,
        out.models,
        out.nodes,
        out.issue_sources,
        out.categories,
    ):
        for item in bucket:
            item.cost_cny = item.cost_usd * fx
    for item in out.deliveries:
        item.cost_cny = item.cost_usd * fx
    for item in out.workflow_versions:
        item.cost_cny = item.cost_usd * fx
    for item in out.user_usage:
        item.cost_cny = item.cost_usd * fx
    for item in out.project_usage:
        item.cost_cny = item.cost_usd * fx
    for item in out.run_traces:
        item.cost_cny = item.cost_usd * fx


__all__ = [
    "analytics_insight_priced_usage",
    "analytics_priced_run",
    "apply_analytics_cny",
]