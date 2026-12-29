"""Evolution canary trial assignment and override merging."""

from __future__ import annotations

from hhcortex.domain.constants import EvoAssetAgent, EvoAssetRule
from hhcortex.domain.evolution import evo_asset_override_empty, is_evolution_replay
from hhcortex.domain.models import EvoAssetOverride
from hhcortex.evolution.trial import canary_bucket

from .assets import rule_targets_workflow


def first_non_empty_string(*values: str) -> str:
    for value in values:
        if (value or "").strip() != "":
            return value
    return ""


def _evolution_repo(store):
    if store is None:
        return None
    return getattr(store, "evolution", None)


async def workflow_uses_evo_asset(store, wf, project_id: str, kind: str, asset_id: str) -> bool:
    catalog = store.catalog
    for node in wf.nodes or []:
        if (node.agent_id or "").strip() == "" or node.type in ("script", "command", "approval", "sop"):
            continue
        stored = await catalog.agent(node.agent_id)
        if stored is None or await catalog.agent_shadows_template_outside(stored, wf.project_id):
            continue
        if kind == EvoAssetAgent and stored.id == asset_id:
            return True
        if kind == EvoAssetRule and asset_id in (stored.rules or []):
            return True
    if kind == EvoAssetRule:
        rule = await catalog.rule(asset_id)
        if (
            rule is not None
            and getattr(rule, "global_", False)
            and rule_targets_workflow(rule, wf.id)
            and (rule.project_id == project_id or rule.shared)
        ):
            return True
    return False


async def canary_overrides(store, run) -> tuple[EvoAssetOverride, bool]:
    evolution_repo = _evolution_repo(store)
    ctx = run.execution_context
    if (
        store is None
        or evolution_repo is None
        or not ctx.evolution_canary_ids
        or is_evolution_replay(ctx)
    ):
        return EvoAssetOverride(), False
    out = EvoAssetOverride()
    for proposal_id in ctx.evolution_canary_ids:
        override = await evolution_repo.evo_canary_override(proposal_id)
        if override is None:
            continue
        for key, value in (override.agent_prompts or {}).items():
            out.agent_prompts[key] = value
        for key, value in (override.rule_contents or {}).items():
            out.rule_contents[key] = value
    return out, not evo_asset_override_empty(out)


async def run_asset_overrides(store, run) -> tuple[EvoAssetOverride, bool]:
    from .evolution_replay import replay_overrides

    override, ok = await replay_overrides(store, run)
    if ok:
        return override, True
    return await canary_overrides(store, run)


class EvolutionCanaryMixin:
    async def assign_evolution_canaries(self, run_id: str, wf, ctx) -> tuple[list[str], list[str]]:
        if self is None or getattr(self, "repo", None) is None or _evolution_repo(self.repo) is None:
            return [], []
        if is_evolution_replay(ctx):
            return [], []
        if (ctx.parent_run_id or "").strip() != "":
            return list(ctx.evolution_canary_ids or []), []
        ids: list[str] = []
        names: list[str] = []
        proposals = await self.repo.evolution.active_evo_canaries() or []
        for proposal in proposals:
            if proposal.project_id == "" or proposal.project_id != ctx.project_id:
                continue
            if proposal.asset_kind == EvoAssetAgent:
                asset = await self.repo.catalog.agent(proposal.asset_id)
                if asset is None or asset.shared or asset.project_id != ctx.project_id:
                    continue
            else:
                asset = await self.repo.catalog.rule(proposal.asset_id)
                if asset is None or asset.shared or asset.project_id != ctx.project_id:
                    continue
            if not await workflow_uses_evo_asset(
                self.repo, wf, ctx.project_id, proposal.asset_kind, proposal.asset_id
            ):
                continue
            percent = proposal.canary.percent if proposal.canary is not None else 0
            if canary_bucket(run_id, proposal.id) < percent:
                ids.append(proposal.id)
                names.append(first_non_empty_string(proposal.asset_name, proposal.asset_id))
        return ids, names


__all__ = [
    "EvolutionCanaryMixin",
    "canary_overrides",
    "first_non_empty_string",
    "run_asset_overrides",
    "workflow_uses_evo_asset",
]