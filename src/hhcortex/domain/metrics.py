"""Controlled metric category labels shared by analytics and workflows."""

from __future__ import annotations

MetricCategoryRequirement = "requirement"
MetricCategoryBugfix = "bugfix"
MetricCategoryOther = "other"


def normalize_metric_category(raw: str) -> str:
    value = (raw or "").strip().lower()
    if value in ("requirement", "需求开发", "feature", "需求"):
        return MetricCategoryRequirement
    if value in ("bugfix", "bug", "bug 修复", "bug修复", "缺陷修复"):
        return MetricCategoryBugfix
    return MetricCategoryOther


__all__ = [
    "MetricCategoryBugfix",
    "MetricCategoryOther",
    "MetricCategoryRequirement",
    "normalize_metric_category",
]