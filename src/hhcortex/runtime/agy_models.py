"""Antigravity model catalog helpers."""

from __future__ import annotations

from typing import Any

from ..domain import user as domain_user
from ..domain.models import CLIModel

AGENT_CLI_ANTIGRAVITY = "agy"


def split_agy_model_effort(model: str) -> tuple[str, str]:
    """Separate an Antigravity model ID's recognized effort suffix."""
    for level in domain_user.ExecutorEffortLevels[AGENT_CLI_ANTIGRAVITY]:
        suffix = "-" + level
        if model.endswith(suffix):
            return model[: -len(suffix)], level
    return model, ""


def _agy_claude_family(model: str) -> str:
    base, _ = split_agy_model_effort(model)
    if base in ("claude-opus-5-5", "claude-sonnet-5-5"):
        return base
    return ""


def _fallback_agy_model_efforts(model: str) -> list[str] | None:
    base, _ = split_agy_model_effort(model.strip())
    if base in ("gemini-4-neon", "gemini-4-hydrogen"):
        return ["low", "medium", "high", "xhigh"]
    if base in (
        "gemini-4-carbon",
        "gemini-4-argon",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
    ):
        return ["low", "medium", "high"]
    if base in ("gemini-3.1-pro", "gemini-3.1-pro-preview"):
        return ["low", "high"]
    if base.startswith("gemini-") and not base.startswith("gemini-pro-orchestrator"):
        return list(domain_user.ExecutorEffortLevels[AGENT_CLI_ANTIGRAVITY])
    return None


def agy_model_efforts(model: str) -> list[str] | None:
    try:
        from .provider_agentcli import agy_model_efforts as cross_lane
    except Exception:
        return _fallback_agy_model_efforts(model)
    return cross_lane(model)


def agy_account_model_efforts(model: str) -> list[str] | None:
    """AgyAccountModelEfforts includes the Claude variants exposed by login."""
    if _agy_claude_family(model) != "":
        return ["low", "medium", "high", "max"]
    return agy_model_efforts(model)


def fold_agy_account_models(models: list[Any]) -> list[Any]:
    """Keep an advertised model ID for the default and carry actual variants."""
    out: list[Any] = []
    groups: dict[str, int] = {}
    for model in models:
        model_id = str(getattr(model, "id", "") or "")
        base, effort = split_agy_model_effort(model_id)
        levels = agy_account_model_efforts(base)
        if levels is None or effort not in levels:
            out.append(model)
            continue
        index = groups.get(base)
        model_efforts = getattr(model, "efforts", None) or {}
        if index is None:
            index = len(out)
            groups[base] = index
            name = str(getattr(model, "name", "") or "")
            suffix = " (" + effort + ")"
            if name.lower().endswith(suffix):
                name = name[: len(name) - len(suffix)]
            if name == "":
                name = base
            reasoning = getattr(model, "reasoning_efforts", None)
            out.append(
                CLIModel(
                    id=model_id,
                    name=name,
                    default_effort=effort,
                    efforts={},
                    reasoning_efforts=list(reasoning) if reasoning is not None else None,
                )
            )
        group = out[index]
        if group.efforts is None:
            group.efforts = {}
        group.efforts[effort] = model_id
        for level in levels:
            variant = model_efforts.get(level)
            if variant == base + "-" + level and variant:
                group.efforts[level] = variant
        if _agy_claude_family(base) != "" and effort == "medium":
            reasoning = getattr(model, "reasoning_efforts", None)
            group.reasoning_efforts = list(reasoning) if reasoning is not None else None
    for base, index in groups.items():
        row = out[index]
        efforts = row.efforts or {}
        if _agy_claude_family(base) != "" and efforts.get("medium", "") != "":
            row.id, row.default_effort = efforts["medium"], "medium"
        found: list[str] = []
        for level in agy_account_model_efforts(base) or []:
            if efforts.get(level, "") != "":
                found.append(level)
        row.discovered_reasoning_efforts = found
    return out