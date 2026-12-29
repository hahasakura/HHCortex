"""Evolution replay validation, seeding, and asset overrides."""

from __future__ import annotations

import copy
import dataclasses
import inspect
import logging
from datetime import UTC, datetime

from hhcortex.domain.assets import sandbox_supports_isolated_command_gate
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoAssetRule,
    ExecutionModeRunner,
    RunPurposeEvolutionReplay,
    VerificationModeMR,
)
from hhcortex.domain.evolution import content_hash, is_evolution_replay
from hhcortex.domain.models import (
    AgentAssetBundle,
    EvoAssetOverride,
    NodeRun,
    RunAssetPin,
)
from hhcortex.domain.preview import is_preview_build_agent
from hhcortex.domain.run import run_repository_contexts
from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID

from .assets import rule_targets_workflow, workflow_agent
from .evolution_canary import run_asset_overrides

_LOG = logging.getLogger(__name__)


async def _await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def normalize_repositories(repositories) -> list:
    seen: set[str] = set()
    out = []
    for rc in repositories or []:
        if (rc.repository_id or "").strip() == "" or rc.repository_id in seen:
            continue
        seen.add(rc.repository_id)
        out.append(rc)
    return out


def descendants(wf, start: str) -> set[str]:
    out: set[str] = set()
    changed = True
    edges = wf.edges or []
    while changed:
        changed = False
        for edge in edges:
            if (edge.source == start or edge.source in out) and edge.target not in out:
                out.add(edge.target)
                changed = True
    return out


def is_command_verification_gate(gate) -> bool:
    mode = (gate.mode or "").strip().lower()
    if mode == "command":
        return True
    if mode == "":
        for command in gate.commands or []:
            if (command or "").strip() != "":
                return True
    return False


def first_non_empty_string(*values: str) -> str:
    for value in values:
        if (value or "").strip() != "":
            return value
    return ""


def sorted_keys(values: set[str]) -> list[str]:
    return sorted(values)


def replay_reusable_nodes(wf, source, start_nodes: dict[str, bool] | None, has_repositories: bool):
    affected: set[str] = set()
    for node in wf.nodes or []:
        if (start_nodes or {}).get(node.id):
            affected.add(node.id)
            affected.update(descendants(wf, node.id))
    if not affected:
        return None
    reuse: dict[str, bool] = {}
    for node in wf.nodes or []:
        if node.id in affected:
            continue
        src = (source.nodes or {}).get(node.id)
        if src is not None and src.status == "succeeded":
            reuse[node.id] = True
    if not reuse:
        return None
    if has_repositories:
        for artifact in source.artifacts or []:
            if (
                reuse.get(artifact.node_id)
                and artifact.name == "repository-patch"
                and (artifact.content or "").strip() != ""
            ):
                return None
    return reuse


def _artifact_content_bytes(artifact) -> bytes:
    content = artifact.content
    if isinstance(content, bytes):
        return content
    return (content or "").encode("utf-8")


def seed_replay_from_source(r, source, reuse: dict[str, bool]) -> list[str]:
    from .artifacts import new_artifact

    now = datetime.now(UTC)
    names: list[str] = []
    snapshot = r.workflow_snapshot
    for node in snapshot.nodes or []:
        src = (source.nodes or {}).get(node.id)
        if not reuse.get(node.id) or src is None or (r.nodes or {}).get(node.id) is None:
            continue
        seeded = NodeRun(
            node_id=node.id,
            status="succeeded",
            attempt=max(src.attempt, 1),
            output=src.output,
            provider=src.provider,
            model=src.model,
            activity="沿用原运行 " + source.id + " 的产出",
            started_at=now,
            finished_at=now,
        )
        if src.gate_result is not None:
            seeded.gate_result = copy.deepcopy(src.gate_result)
        r.nodes[node.id] = seeded
        names.append(first_non_empty_string(node.name, node.id))
    for artifact in source.artifacts or []:
        node_run = (r.nodes or {}).get(artifact.node_id)
        if not reuse.get(artifact.node_id) or node_run is None or node_run.status != "succeeded":
            continue
        cloned = new_artifact(
            r.id,
            artifact.node_id,
            max(artifact.attempt, 1),
            artifact.name,
            artifact.path,
            artifact.media_type,
            _artifact_content_bytes(artifact),
        )
        cloned.repository_dir = artifact.repository_dir
        r.artifacts.append(cloned)
    if (r.human_context or "").strip() == "":
        r.human_context = source.human_context
    return names


async def replay_overrides(store, run) -> tuple[EvoAssetOverride, bool]:
    if (
        store is None
        or getattr(store, "evolution", None) is None
        or not is_evolution_replay(run.execution_context)
    ):
        return EvoAssetOverride(), False
    override = await store.evolution.evo_replay_overrides(
        run.execution_context.evolution_replay_id
    )
    if override is None:
        return EvoAssetOverride(), False
    return override, True


async def apply_replay_agent(store, agent, run):
    agent = dataclasses.replace(agent)
    if is_evolution_replay(run.execution_context):
        agent.platform_mcp = False
        agent.knowledge_base = False
        agent.mcp_servers = []
    override, ok = await run_asset_overrides(store, run)
    if not ok:
        return agent
    if agent.id in (override.agent_prompts or {}):
        agent.prompt = override.agent_prompts[agent.id]
    return agent


async def apply_replay_assets(store, bundle, run) -> None:
    if bundle is None:
        return
    if is_evolution_replay(run.execution_context):
        bundle.mcp_servers = []
        bundle.mcp_files = {}
    override, ok = await run_asset_overrides(store, run)
    if not ok:
        return
    for index, rule in enumerate(bundle.rules or []):
        if rule.id in (override.rule_contents or {}):
            content = override.rule_contents[rule.id]
            rule.content = content
            bundle.rules[index] = rule


class EvolutionReplayMixin:
    async def validate_evolution_replay(self, source) -> None:
        if len(normalize_repositories(run_repository_contexts(source))) > 0:
            raise ValueError("当前仅支持未绑定代码仓库的历史回放，Git / MR 流程暂不支持")
        wf = await self.repo.catalog.workflow(source.workflow_id)
        if wf is None:
            raise ValueError("workflow not found")
        await self.validate_evolution_replay_definition(wf, [], source.execution_context)

    async def validate_evolution_replay_definition(self, wf, repositories, exec_ctx=None) -> None:
        if len(normalize_repositories(repositories)) > 0:
            raise ValueError("当前仅支持未绑定代码仓库的历史回放，Git / MR 流程暂不支持")
        is_remote_runner = (
            exec_ctx is not None
            and (exec_ctx.execution_mode or "").strip().lower() == ExecutionModeRunner.lower()
        )
        for node in wf.nodes or []:
            if node.credential_env:
                raise ValueError(f"进化回放不允许节点「{node.id}」使用外部凭据")
            if node.type == "approval":
                continue
            if node.type not in ("agent", ""):
                raise ValueError(
                    f"进化回放暂不支持节点「{node.id}」的 {node.type} 类型"
                    "（脚本、命令和子 LOOP 不在首版范围内）"
                )
            agent = await workflow_agent(self.repo, wf, node.agent_id)
            if agent is None:
                raise ValueError(f'agent "{node.agent_id}" not found')
            if agent.hooks:
                raise ValueError(f"进化回放暂不支持角色「{agent.id}」的生命周期脚本")
            for gate in agent.verification or []:
                if (gate.mode or "").strip().lower() == VerificationModeMR.lower():
                    raise ValueError(f"进化回放暂不支持角色「{agent.id}」的 MR 验证")
                if is_command_verification_gate(gate) and (
                    is_remote_runner or not await self.workflow_supports_isolated_command_gate(wf)
                ):
                        raise ValueError(
                            f"进化回放仅允许在云端非特权 Docker 沙箱中执行角色「{agent.id}」的命令验收门禁"
                            "（回放时门禁命令会在 --network none 断网容器内隔离执行）"
                        )

    async def workflow_supports_isolated_command_gate(self, wf) -> bool:
        if wf.sandbox_snapshot is not None:
            return sandbox_supports_isolated_command_gate(wf.sandbox_snapshot.profile)
        sandbox_id = (wf.sandbox_profile_id or "").strip()
        if sandbox_id == "":
            sandbox_id = DEFAULT_SANDBOX_PROFILE_ID
        if self is None or getattr(self, "repo", None) is None:
            return False
        profile = await self.repo.catalog.workflow_sandbox(sandbox_id)
        if profile is None:
            return False
        return sandbox_supports_isolated_command_gate(profile)

    async def start_evolution_replay(self, source, repositories, exec_ctx, start_nodes: dict[str, bool]):
        await self.validate_evolution_replay(source)
        exec_ctx.purpose = RunPurposeEvolutionReplay
        if (exec_ctx.language or "") == "":
            exec_ctx.language = source.execution_context.language
        wf = await self.repo.catalog.workflow(source.workflow_id)
        if wf is None:
            raise ValueError("workflow not found")
        reuse = replay_reusable_nodes(wf, source, start_nodes, len(repositories) > 0)
        seed = None
        if reuse:
            def seed(run):
                names = seed_replay_from_source(run, source, reuse)
                if names:
                    message = (
                        "进化回放沿用原运行 "
                        + source.id
                        + " 中「"
                        + "、".join(names)
                        + "」的产出，从受影响的节点开始执行"
                    )
                    event_fn = getattr(self, "event", None)
                    if event_fn is None:
                        event_fn = getattr(self, "Event", None)
                    if event_fn is not None:
                        result = event_fn(run, "", "evolution.replay.reused", message)
                        if inspect.isawaitable(result):
                            result.close()
        starter = getattr(self, "start_workflow_definition_seeded", None)
        if starter is None:
            raise RuntimeError("start_workflow_definition_seeded is not available in this build")
        result = starter(None, wf, source.input, repositories, exec_ctx, False, seed)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, tuple) and len(result) == 2:
            run, error = result
            if error is not None:
                raise error if isinstance(error, BaseException) else RuntimeError(str(error))
        else:
            run = result
        return run, sorted_keys(reuse or {})

    async def resolve_run_script_mcp_assets(self, run) -> AgentAssetBundle:
        if is_evolution_replay(run.execution_context):
            return AgentAssetBundle()
        return await self.resolve_script_mcp_assets(
            run.execution_context.project_id,
            run.execution_context.responsible_user_id,
        )

    async def record_run_asset_pins(self, run) -> None:
        if self is None or getattr(self, "repo", None) is None or getattr(self.repo, "evolution", None) is None:
            return
        now = datetime.now(UTC)
        seen: set[str] = set()
        pins: list[RunAssetPin] = []

        async def add(kind: str, asset_id: str, content: str):
            key = kind + ":" + asset_id
            if asset_id == "" or key in seen:
                return
            seen.add(key)
            digest = content_hash(content)
            pin = RunAssetPin(
                run_id=run.id,
                asset_kind=kind,
                asset_id=asset_id,
                hash=digest,
                created_at=now,
            )
            version = await self.repo.evolution.asset_version_by_hash(kind, asset_id, digest)
            if version is not None:
                pin.version = version.version
            pins.append(pin)

        wf = run.workflow_snapshot
        override, _ = await run_asset_overrides(self.repo, run)

        def rule_content(rule) -> str:
            candidate = (override.rule_contents or {}).get(rule.id)
            if candidate is not None:
                return candidate
            return rule.content

        for node in wf.nodes or []:
            if (node.agent_id or "").strip() == "" or node.type in (
                "script",
                "command",
                "approval",
                "sop",
            ):
                continue
            nr = (run.nodes or {}).get(node.id)
            if is_evolution_replay(run.execution_context) and nr is not None and nr.status == "succeeded":
                continue
            agent = await workflow_agent(self.repo, wf, node.agent_id)
            if agent is None or is_preview_build_agent(agent.id):
                continue
            agent = await apply_replay_agent(self.repo, agent, run)
            await add(EvoAssetAgent, agent.id, agent.prompt)
            for rule_id in agent.rules or []:
                rule = await self.repo.catalog.rule(rule_id)
                if rule is not None:
                    await add(EvoAssetRule, rule.id, rule_content(rule))
        rules = await self.repo.catalog.rules() or []
        for rule in rules:
            if (
                rule.global_
                and rule_targets_workflow(rule, run.workflow_id)
                and (rule.project_id == run.execution_context.project_id or rule.shared)
            ):
                await add(EvoAssetRule, rule.id, rule_content(rule))
        try:
            await self.repo.evolution.put_run_asset_pins(pins)
        except Exception as exc:
            _LOG.warning("run asset pins %s: %s", run.id, exc)


__all__ = [
    "EvolutionReplayMixin",
    "apply_replay_agent",
    "apply_replay_assets",
    "descendants",
    "first_non_empty_string",
    "is_command_verification_gate",
    "normalize_repositories",
    "replay_overrides",
    "replay_reusable_nodes",
    "seed_replay_from_source",
    "sorted_keys",
]
