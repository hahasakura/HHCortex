"""Per-model daily token attribution."""

from __future__ import annotations

from hhcortex.domain import models

TokenUsageKey = tuple[str, str, str]  # date, user_id, model


def accumulate_analytics_token_usage(
    values: dict[TokenUsageKey, int] | None,
    run: models.Run,
    user_id: str,
    day: str,
    external: list[models.InsightUsage] | None,
) -> None:
    if values is None or run.usage.total_tokens <= 0:
        return
    if user_id == "":
        user_id = "unassigned"
    model_tokens: dict[str, int] = {}
    if external is not None:
        for usage in external:
            model = (usage.model or "").strip()
            model_tokens[model] = (
                model_tokens.get(model, 0)
                + usage.input_tokens
                + usage.output_tokens
            )
    else:
        for node in (run.nodes or {}).values():
            if node is not None and node.usage.total_tokens > 0:
                model = (node.model or "").strip()
                model_tokens[model] = model_tokens.get(model, 0) + node.usage.total_tokens
    attributed = sum(model_tokens.values())
    if attributed > run.usage.total_tokens:
        model_tokens = {"": run.usage.total_tokens}
    else:
        model_tokens[""] = (
            model_tokens.get("", 0) + run.usage.total_tokens - attributed
        )
    for model, tokens in model_tokens.items():
        if tokens > 0:
            key = (day, user_id, model)
            values[key] = values.get(key, 0) + tokens


def finalize_analytics_token_usage(
    values: dict[TokenUsageKey, int] | None,
) -> list[models.AnalyticsTokenUsagePoint]:
    if values is None:
        return []
    out = [
        models.AnalyticsTokenUsagePoint(
            date=key[0], user_id=key[1], model=key[2], tokens=tokens
        )
        for key, tokens in values.items()
    ]
    out.sort(key=lambda item: (item.date, item.user_id, item.model))
    return out


__all__ = [
    "TokenUsageKey",
    "accumulate_analytics_token_usage",
    "finalize_analytics_token_usage",
]