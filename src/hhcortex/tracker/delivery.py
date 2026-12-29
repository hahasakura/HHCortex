"""Delivery MR state helpers."""

from __future__ import annotations

from hhcortex.domain import mr


def enrich_delivery_mr_states(items) -> None:
    """Finalize AnalyticsDelivery MR states in place (deprecated compat helper)."""
    for item in items or []:
        mr.finalize_analytics_delivery(item)


__all__ = ["enrich_delivery_mr_states"]