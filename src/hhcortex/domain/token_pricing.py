"""Model token pricing and usage analytics projection."""

from __future__ import annotations

import math
import re
from dataclasses import replace

from .constants import AnalyticsPricingVersion, AnalyticsUSDToCNY
from .models import TokenPrice, TokenUsage

publicTokenPrices: dict[str, TokenPrice] = {
    "gpt-5.5": TokenPrice("USD", 5, 30, 0.5, 5),
    "claude-haiku-5-5": TokenPrice("USD", 0.1, 0.5, 0.01, 0.125),
    "gpt-6-astra": TokenPrice("USD", 10, 50, 1, 12.5),
    "gpt-6.1-sol": TokenPrice("USD", 2, 10, 0.1, 2.5),
    "gpt-6.1-terra": TokenPrice("USD", 1, 5, 0.05, 1.25),
    "gpt-6-sol": TokenPrice("USD", 2, 10, 0.2, 2.5),
    "gpt-6-luna": TokenPrice("USD", 0.1, 0.5, 0.01, 0.125),
    "gpt-5.6-sol": TokenPrice("USD", 4, 20, 0.4, 5),
    "gpt-5.6-terra": TokenPrice("USD", 2, 12, 0.2, 2.5),
    "gpt-5.6-luna": TokenPrice("USD", 0.2, 1.2, 0.02, 0.25),
    "gpt-5.4": TokenPrice("USD", 2.5, 15, 0.25, 2.5),
    "gpt-5.3-codex": TokenPrice("USD", 1.75, 14, 0.175, 1.75),
    "gpt-5.2": TokenPrice("USD", 1.75, 14, 0.175, 1.75),
    "claude-fable-5-1": TokenPrice("USD", 10, 50, 0.25, 12.5),
    "claude-fable-5": TokenPrice("USD", 10, 50, 1, 12.5),
    "claude-opus-5-5": TokenPrice("USD", 4, 20, 0.2, 5),
    "claude-opus-5": TokenPrice("USD", 5, 25, 0.5, 6.25),
    "claude-opus-4-8": TokenPrice("USD", 5, 25, 0.5, 6.25),
    "claude-opus-4-7": TokenPrice("USD", 5, 25, 0.5, 6.25),
    "claude-opus-4-6": TokenPrice("USD", 5, 25, 0.5, 6.25),
    "claude-opus-4-5": TokenPrice("USD", 5, 25, 0.5, 6.25),
    "claude-opus-4-1": TokenPrice("USD", 15, 75, 1.5, 18.75),
    "claude-opus-4": TokenPrice("USD", 15, 75, 1.5, 18.75),
    "claude-sonnet-5-5": TokenPrice("USD", 2, 10, 0.1, 2.5),
    "claude-sonnet-5": TokenPrice("USD", 2, 10, 0.2, 2.5),
    "claude-sonnet-4-6": TokenPrice("USD", 3, 15, 0.3, 3.75),
    "claude-sonnet-4-5": TokenPrice("USD", 3, 15, 0.3, 3.75),
    "claude-sonnet-4": TokenPrice("USD", 3, 15, 0.3, 3.75),
    "claude-haiku-4-5": TokenPrice("USD", 1, 5, 0.1, 1.25),
    "claude-haiku-3-5": TokenPrice("USD", 0.8, 4, 0.08, 1),
    "deepseek-flash": TokenPrice("CNY", 2, 8, 0.04, 2),
    "deepseek-v4-pro": TokenPrice("CNY", 9, 27, 0.3, 9),
    "glm-5.3": TokenPrice("CNY", 8, 28, 2, 8),
    "glm-5.2": TokenPrice("CNY", 8, 28, 2, 8),
    "glm-5.3-flash": TokenPrice("CNY", 0.8, 2.8, 0.23, 0.8),
    "glm-5.3-flashx": TokenPrice("CNY", 2, 7, 0.57, 2),
    "glm-5v-turbo": TokenPrice("CNY", 5, 22, 1.2, 5),
    "kimi-k3.1-pro": TokenPrice("CNY", 13, 68, 1.3, 13),
    "kimi-k3": TokenPrice("CNY", 20, 100, 2, 20),
    "kimi-k2.8-preview": TokenPrice("CNY", 6.5, 27, 1.7, 6.5),
    "kimi-k2.7-code": TokenPrice("CNY", 6.5, 27, 1.3, 6.5),
    "kimi-k2.6": TokenPrice("CNY", 6.5, 27, 1.1, 6.5),
    "minimax-m3": TokenPrice("CNY", 2.1, 8.4, 0.42, 2.1),
    "minimax-m2.7": TokenPrice("CNY", 2.1, 8.4, 0.42, 2.1),
    "minimax-m3.1-flash": TokenPrice("CNY", 1, 4, 0.1, 1),
    "mimo-v2.6-pro": TokenPrice("CNY", 3, 6, 0.025, 3),
    "qwen3-coder-plus": TokenPrice("CNY", 4, 16, 0.4, 5),
    "qwen3-coder-flash": TokenPrice("CNY", 1, 4, 0.1, 1.25),
    "qwen3.8-max": TokenPrice("CNY", 12, 36, 1.2, 15),
    "gemini-3.1-pro-preview": TokenPrice("USD", 2, 12, 0.2, 2),
    "gemini-4-argon": TokenPrice("USD", 2, 10, 0.1, 2),
}

_pricingSnapshotSuffix = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")
_claudeVersionDots = re.compile(r"(claude-(?:opus|sonnet|haiku|fable)-\d+)\.(\d+)")
_hyVersionedModel = re.compile(r"^hy\d")


def pricing_model(model: str) -> str:
    model = (model or "").strip().lower()
    model = model.removeprefix("custom-local:")
    model = model.removesuffix("-ioa").removesuffix("-internal-ioa")
    model = model.removesuffix("-1m")
    model = _claudeVersionDots.sub(r"\1-\2", model)
    model = _pricingSnapshotSuffix.sub("", model)
    if model in (
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-1017",
    ):
        return "deepseek-flash"
    if model == "kimi-k2.7":
        return "kimi-k2.7-code"
    if model == "gemini-3.1-pro":
        return "gemini-3.1-pro-preview"
    return model


def usage_input_includes_cache(engine: str, model: str) -> bool:
    value = (engine or "").strip().lower()
    if value in ("codex", "openai", "codebuddy"):
        return True
    if value == "claude-code":
        return False
    return pricing_model(model).startswith("gpt-")


def is_hy_model(model: str) -> bool:
    value = (model or "").strip().lower()
    return (
        value == "hy"
        or value.startswith(("hy-", "hy.", "hunyuan"))
        or bool(_hyVersionedModel.match(value))
    )


def analytics_priced_usage(model: str, usage: TokenUsage, inclusive_input: bool) -> TokenUsage:
    out = replace(usage)
    out.cost_pricing_version = AnalyticsPricingVersion
    status = (usage.cost_status or "").strip().lower()
    valid_cost = usage.cost_usd >= 0 and not math.isnan(usage.cost_usd) and not math.isinf(usage.cost_usd)
    if status == "reported" and valid_cost:
        out.cost_status = "reported"
        return out
    if (
        usage.cost_pricing_version == AnalyticsPricingVersion
        and valid_cost
        and status in ("estimated", "unknown")
    ):
        return out
    out.cost_usd, out.cost_status = 0, "unknown"
    if is_hy_model(model):
        out.cost_usd, out.cost_status = 0, "estimated"
        return out
    if (
        usage.input_tokens < 0
        or usage.output_tokens < 0
        or usage.cache_read_tokens < 0
        or usage.cache_write_tokens < 0
        or usage.reasoning_tokens < 0
    ):
        return out
    if (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
        == 0
    ):
        if usage.total_tokens == 0 and usage.reasoning_tokens == 0 and usage.cost_usd == 0:
            out.cost_status = "estimated"
        return out
    price = publicTokenPrices.get(pricing_model(model))
    if price is None:
        return out
    input_tokens = usage.input_tokens
    if inclusive_input and input_tokens > 0:
        input_tokens -= usage.cache_read_tokens + usage.cache_write_tokens
        if input_tokens < 0:
            return out
    cost = (
        input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_tokens * price.cache_read
        + usage.cache_write_tokens * price.cache_write
    ) / 1e6
    if price.currency == "CNY":
        cost /= AnalyticsUSDToCNY
    out.cost_usd, out.cost_status = cost, "estimated"
    return out