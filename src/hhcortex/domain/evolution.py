"""Asset-evolution helpers: fingerprints, proposal state and policy defaults."""

from __future__ import annotations

import hashlib

from .constants import (
    EvoAssetAgent,
    EvoAssetRule,
    EvoCanaryPassed,
    EvoCanaryRunning,
    EvoLevelAuto,
    EvoLevelOff,
    EvoPrefTokens,
    EvoPrefTools,
    EvoProposalCanary,
    EvoProposalDrafting,
    EvoProposalPending,
    EvoProposalReleased,
    EvoProposalValidating,
    EvoWatchDegraded,
    EvoWatchWatching,
    RunPurposeEvolutionReplay,
)
from .models import (
    AgentDefinition,
    EvoAssetOverride,
    EvoAssetRef,
    EvoProposal,
    EvoSOPPolicy,
    EvoWatch,
    RuleDefinition,
    TelemetryContext,
)

EvoOpenProposalStatuses = [
    EvoProposalDrafting,
    EvoProposalValidating,
    EvoProposalPending,
    EvoProposalCanary,
]


def is_evolution_replay(ctx: TelemetryContext) -> bool:
    """Whether the run only validates an asset candidate."""
    return ctx.purpose == RunPurposeEvolutionReplay


def content_hash(content: str) -> str:
    """Stable fingerprint of an asset body (first 16 hex chars of SHA-256)."""
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()[:16]


def valid_evo_asset_kind(kind: str) -> bool:
    return kind in (EvoAssetAgent, EvoAssetRule)


def evo_asset_ref_key(ref: EvoAssetRef) -> str:
    return ref.kind + ":" + ref.id


def evo_asset_override_empty(override: EvoAssetOverride) -> bool:
    return len(override.agent_prompts) == 0 and len(override.rule_contents) == 0


def evo_proposal_asset(proposal: EvoProposal) -> EvoAssetRef:
    return EvoAssetRef(kind=proposal.asset_kind, id=proposal.asset_id)


def evo_proposal_open(proposal: EvoProposal) -> bool:
    """Whether the proposal still waits for validation, a trial or a decision."""
    return proposal.status in EvoOpenProposalStatuses


def evo_proposal_trial_active(proposal: EvoProposal) -> bool:
    """Whether new runs are still split onto the candidate."""
    return (
        proposal.status == EvoProposalCanary
        and proposal.canary is not None
        and proposal.canary.status in (EvoCanaryRunning, EvoCanaryPassed)
    )


def evo_watch_active(watch: EvoWatch | None) -> bool:
    """Whether the watch still follows new runs."""
    return watch is not None and watch.status in (EvoWatchWatching, EvoWatchDegraded)


def evo_proposal_occupies_asset(proposal: EvoProposal) -> bool:
    return evo_proposal_open(proposal) or (
        proposal.status == EvoProposalReleased and evo_watch_active(proposal.watch)
    )


def normalize_evo_level(level: int) -> int:
    """Clamp unknown levels into the supported range."""
    if level < EvoLevelOff:
        return EvoLevelOff
    if level > EvoLevelAuto:
        return EvoLevelAuto
    return level


def default_evo_sop_policy(project_id: str, workflow_id: str) -> EvoSOPPolicy:
    return EvoSOPPolicy(
        workflow_id=(workflow_id or "").strip(),
        project_id=(project_id or "").strip(),
        enabled=False,
        preferences=[EvoPrefTokens, EvoPrefTools],
        batch_size=10,
    )


def evo_agent_content(agent: AgentDefinition) -> str:
    return agent.prompt


def evo_rule_content(rule: RuleDefinition) -> str:
    return rule.content


def trim_evo_text(value: str, n: int) -> str:
    """Bound model-facing evidence by rune count."""
    value = (value or "").strip()
    runes = list(value)
    if len(runes) <= n:
        return value
    return "".join(runes[:n]) + "…"


__all__ = [
    "EvoOpenProposalStatuses",
    "content_hash",
    "default_evo_sop_policy",
    "evo_agent_content",
    "evo_asset_override_empty",
    "evo_asset_ref_key",
    "evo_proposal_asset",
    "evo_proposal_occupies_asset",
    "evo_proposal_open",
    "evo_proposal_trial_active",
    "evo_rule_content",
    "evo_watch_active",
    "is_evolution_replay",
    "normalize_evo_level",
    "trim_evo_text",
    "valid_evo_asset_kind",
]