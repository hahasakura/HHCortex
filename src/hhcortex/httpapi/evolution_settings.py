"""Evolution settings helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from .business_permissions import repo_call

_TRUE_VALUES = frozenset({"1", "t", "T", "TRUE", "true", "True"})
_FALSE_VALUES = frozenset({"0", "f", "F", "FALSE", "false", "False"})

_EVO_CONFLICT_MESSAGE = "当前仅支持当前项目的私有角色和规则；共享或平台资产仅供诊断，请先复制为项目私有资产"


@dataclass
class EvoAsset:
    """Handler view of an evolvable catalog asset."""

    kind: str = ""
    id: str = ""
    name: str = ""
    project_id: str = ""
    global_: bool = False
    content: str = ""
    agent: Any = None
    rule: Any = None

    def __post_init__(self) -> None:
        if self.agent is not None and not self.content:
            self.content = str(getattr(self.agent, "prompt", "") or "")
        if self.rule is not None and not self.content:
            self.content = str(getattr(self.rule, "content", "") or "")


def parse_go_bool(raw: str) -> bool:
    value = (raw or "").strip()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f'strconv.ParseBool: parsing "{raw}": invalid syntax')


def evolution_auto_enabled() -> bool:
    try:
        return parse_go_bool(os.environ.get("AGENTFLOW_EVOLUTION_AUTO_ENABLED", ""))
    except ValueError:
        return False


def private_evolution_asset(asset: EvoAsset, project_id: str) -> Any:
    if asset.global_ or asset.project_id == "" or asset.project_id != project_id:
        from .evolution_jobs import EvoFlowError

        return EvoFlowError(409, _EVO_CONFLICT_MESSAGE)
    return None


class EvolutionSettingsMixin:
    """Settings helpers attached to EvolutionHandlers."""

    async def auto_evolution(self, asset: EvoAsset) -> bool:
        if not evolution_auto_enabled():
            return False
        if private_evolution_asset(asset, asset.project_id) is not None:
            return False
        from hhcortex.domain.constants import EvoLevelAuto

        level = await repo_call(self, "evolution", ("evo_level", "EvoLevel"), asset.kind, asset.id, default=0)
        return int(level or 0) >= EvoLevelAuto

    autoEvolution = auto_evolution


__all__ = [
    "EvoAsset",
    "EvolutionSettingsMixin",
    "evolution_auto_enabled",
    "parse_go_bool",
    "private_evolution_asset",
]