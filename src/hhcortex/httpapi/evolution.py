"""RSI workbench handlers.

``EvolutionHandlers`` composes the evolution mixins and owns the shared
access/asset/diagnosis helpers. Only this module exports ``register_routes``.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from .business_permissions import now_utc, repo_call
from .evolution_assertions import EvolutionAssertionsMixin
from .evolution_detection import EvolutionDetectionMixin
from .evolution_feedback import EvolutionFeedbackMixin
from .evolution_findings import EvolutionFindingsMixin, _is_zero
from .evolution_jobs import EvolutionJobsMixin, first_non_empty, respond_evo_error
from .evolution_measurements import EvolutionMeasurementsMixin
from .evolution_release_eval import EvolutionReleaseEvalMixin
from .evolution_replay_view import EvolutionReplayViewMixin
from .evolution_settings import (
    EvoAsset,
    EvolutionSettingsMixin,
    evolution_auto_enabled,
    private_evolution_asset,
)
from .evolution_sop import EvolutionSOPMixin
from .evolution_traffic import (
    EvolutionTrafficMixin,
    bool_field,
    decode_body,
    decode_optional_body,
    int_field,
    str_field,
)
from .evolution_trial import EvolutionTrialMixin
from .feature_model import resolve_feature_model
from .runs_helpers import (
    path_param,
    run_is_workspace,
    sorted_map,
    terminal_run_status,
)
from .server import HandlerBase

EVO_DEFAULT_WINDOW_DAYS = 14
EVO_MAX_WINDOW_DAYS = 60
EVO_MAX_DIAGNOSE_RUNS = 120
EVO_HEALTH_TTL = 600.0
EVO_MAX_CONCURRENT_JOBS = 2
EVO_MAX_SNOOZE_DAYS = 30
EVO_HEALTH_RUN_LIMIT = 80
EVO_RECENT_PROPOSAL_LIMIT = 12
EVO_PROPOSAL_LIST_LIMIT = 100
EVO_PROPOSAL_OVERVIEW_LIMIT = 50
EVO_HEALTH_MAX_ITEMS = 40

_SKIP_NODE_TYPES = ("script", "command", "approval", "sop")


class EvolutionCoreMixin:
    """Access, asset and diagnosis helpers shared by evolution handlers."""

    # ---------- access ----------

    async def requireProjectReader(self, request: Request, project_id: str) -> Response | None:
        project_id = str(project_id or "").strip()
        if project_id == "":
            return gh.json_response({"error": "请先选择项目"}, 400)
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        if project is None:
            return gh.json_response({"error": "项目不存在"}, 404)
        if not ac.auth_required() or await ac.is_platform_admin(request, self.server):
            return None
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        user_id = int(getattr(user, "id", 0) or 0)
        owner_id = int(getattr(project, "owner_id", 0) or 0)
        if owner_id == 0 or owner_id == user_id:
            return None
        for member in list(getattr(project, "members", None) or []):
            if int(getattr(member, "user_id", 0) or 0) == user_id:
                return None
        return gh.json_response({"error": "只有项目成员可以查看该项目的RSI工作台"}, 403)

    async def requireProjectWriter(self, request: Request, project_id: str) -> Response | None:
        if not ac.auth_required():
            return None
        user = await ac.request_user(request, True, self.server)
        if user is None or await ac.is_platform_admin(request, self.server):
            return None
        user_id = int(getattr(user, "id", 0) or 0)
        allowed = await pa.project_writer_allowed(request, self.server, str(project_id or "").strip(), user_id)
        if not allowed:
            return gh.json_response({"error": pa.PROJECT_WRITE_DENIED}, 403)
        return None

    async def requirePlatformAdmin(self, request: Request) -> Response | None:
        return await pa.require_platform_admin(request, self.server)

    async def requireAssetWriter(self, request: Request, asset: EvoAsset) -> Response | None:
        if bool(getattr(asset, "global_", False)):
            return await self.requirePlatformAdmin(request)
        return await self.requireProjectWriter(request, str(getattr(asset, "project_id", "") or ""))

    async def currentUserID(self, request: Request) -> int:
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return 0
        return int(getattr(user, "id", 0) or 0)

    # ---------- assets ----------

    async def loadAsset(self, kind: str, asset_id: str) -> EvoAsset | None:
        from hhcortex.domain.constants import EvoAssetAgent, EvoAssetRule

        kind = str(kind or "").strip()
        asset_id = str(asset_id or "").strip()
        if kind == EvoAssetAgent:
            agent = await repo_call(self, "catalog", ("agent", "Agent"), asset_id, default=None)
            if agent is None:
                return None
            project_id = str(getattr(agent, "project_id", "") or "")
            return EvoAsset(
                kind=kind,
                id=str(getattr(agent, "id", "") or ""),
                name=str(getattr(agent, "name", "") or ""),
                project_id=project_id,
                global_=project_id == "" or bool(getattr(agent, "shared", False)),
                content=str(getattr(agent, "prompt", "") or ""),
                agent=agent,
            )
        if kind == EvoAssetRule:
            rule = await repo_call(self, "catalog", ("rule", "Rule"), asset_id, default=None)
            if rule is None:
                return None
            project_id = str(getattr(rule, "project_id", "") or "")
            return EvoAsset(
                kind=kind,
                id=str(getattr(rule, "id", "") or ""),
                name=str(getattr(rule, "name", "") or ""),
                project_id=project_id,
                global_=project_id == "" or bool(getattr(rule, "shared", False)),
                content=str(getattr(rule, "content", "") or ""),
                rule=rule,
            )
        return None

    # ---------- window helpers ----------

    def evoWindowDays(self, raw: Any) -> int:
        text = str(raw if raw is not None else "").strip()
        try:
            days = int(text)
        except (TypeError, ValueError):
            return EVO_DEFAULT_WINDOW_DAYS
        if days <= 0:
            return EVO_DEFAULT_WINDOW_DAYS
        return min(days, EVO_MAX_WINDOW_DAYS)

    async def loadWindowRuns(self, project_id: str, days: int, limit: int) -> list[Any]:
        from hhcortex.domain.evolution import is_evolution_replay
        from hhcortex.domain.models import AnalyticsFilter

        since = now_utc() - dt.timedelta(days=int(days or 0))
        summaries = await repo_call(
            self,
            "runs",
            ("run_summaries_for", "RunSummariesFor"),
            AnalyticsFilter(project_id=str(project_id or ""), from_=since),
            "",
            default=None,
        )
        if summaries is None:
            return []

        def _created(value: Any) -> dt.datetime:
            if not isinstance(value, dt.datetime):
                return dt.datetime.min
            if value.tzinfo is not None:
                return value.astimezone(dt.UTC).replace(tzinfo=None)
            return value

        ordered = sorted(summaries, key=lambda item: _created(getattr(item, "created_at", None)), reverse=True)
        out: list[Any] = []
        for summary in ordered:
            if len(out) >= int(limit):
                break
            if run_is_workspace(summary) or not terminal_run_status(str(getattr(summary, "status", "") or "")):
                continue
            ctx = getattr(summary, "execution_context", None)
            if is_evolution_replay(ctx):
                continue
            ctx_project = str(getattr(ctx, "project_id", "") or "")
            if ctx_project != "" and ctx_project != project_id:
                continue
            run = await repo_call(
                self, "runs", ("run_state", "RunState"), str(getattr(summary, "id", "") or ""), default=None
            )
            if run is None:
                continue
            out.append(run)
        return out

    async def evolvableAgent(self, wf: Any, agent_id: str) -> tuple[Any, bool]:
        from hhcortex.domain.models import AgentDefinition
        from hhcortex.domain.preview import is_preview_build_agent

        agent_id = str(agent_id or "")
        if is_preview_build_agent(agent_id):
            return AgentDefinition(), False
        agent = await repo_call(self, "catalog", ("agent", "Agent"), agent_id, default=None)
        if agent is None:
            return AgentDefinition(), False
        project_id = str(getattr(wf, "project_id", "") or "")
        shadow = await repo_call(
            self,
            "catalog",
            ("agent_shadows_template_outside", "AgentShadowsTemplateOutside"),
            agent,
            project_id,
            default=False,
        )
        if shadow:
            return AgentDefinition(), False
        return agent, True

    async def _prefetchRunAssets(self, runs: list[Any]) -> tuple[dict[Any, Any], dict[Any, Any], dict[Any, int]]:
        from hhcortex.domain.models import AgentDefinition, RuleDefinition
        from hhcortex.domain.preview import is_preview_build_agent

        agent_map: dict[tuple[str, str], tuple[Any, bool]] = {}
        rule_ids: set[str] = set()
        for run in list(runs or []):
            wf = getattr(run, "workflow_snapshot", None)
            wf_project = str(getattr(wf, "project_id", "") or "")
            for node in list(getattr(wf, "nodes", None) or []):
                node_type = str(getattr(node, "type", "") or "")
                agent_id = str(getattr(node, "agent_id", "") or "")
                if node_type in _SKIP_NODE_TYPES or agent_id == "":
                    continue
                key = (wf_project, agent_id)
                if key in agent_map:
                    continue
                if is_preview_build_agent(agent_id):
                    agent_map[key] = (AgentDefinition(), False)
                    continue
                agent = await repo_call(self, "catalog", ("agent", "Agent"), agent_id, default=None)
                if agent is None:
                    agent_map[key] = (AgentDefinition(), False)
                    continue
                shadow = await repo_call(
                    self,
                    "catalog",
                    ("agent_shadows_template_outside", "AgentShadowsTemplateOutside"),
                    agent,
                    wf_project,
                    default=False,
                )
                if shadow:
                    agent_map[key] = (AgentDefinition(), False)
                    continue
                agent_map[key] = (agent, True)
                for rule_id in list(getattr(agent, "rules", None) or []):
                    rid = str(rule_id or "")
                    if rid != "":
                        rule_ids.add(rid)

        rule_map: dict[str, tuple[Any, bool]] = {}
        for rid in sorted(rule_ids):
            rule = await repo_call(self, "catalog", ("rule", "Rule"), rid, default=None)
            if rule is None:
                rule_map[rid] = (RuleDefinition(), False)
            else:
                rule_map[rid] = (rule, True)

        levels: dict[tuple[str, str], int] = {}
        seen: set[tuple[str, str]] = set()
        for agent, ok in agent_map.values():
            if not ok or agent is None:
                continue
            asset_id = str(getattr(agent, "id", "") or "")
            key = ("agent", asset_id)
            if key in seen:
                continue
            seen.add(key)
            levels[key] = int(
                await repo_call(self, "evolution", ("evo_level", "EvoLevel"), "agent", asset_id, default=0) or 0
            )
        for rid, (rule, ok) in rule_map.items():
            if not ok or rule is None:
                continue
            asset_id = str(getattr(rule, "id", "") or rid)
            key = ("rule", asset_id)
            if key in seen:
                continue
            seen.add(key)
            levels[key] = int(
                await repo_call(self, "evolution", ("evo_level", "EvoLevel"), "rule", asset_id, default=0) or 0
            )
        return agent_map, rule_map, levels

    # ---------- diagnosis ----------

    async def diagnoseInput(
        self,
        project_id: str,
        days: int,
        runs: list[Any],
        level: Any = None,
    ) -> Any:
        from hhcortex.domain.constants import RunEvalSucceeded
        from hhcortex.domain.models import RuleDefinition
        from hhcortex.evolution import DiagnoseInput

        run_list = list(runs or [])
        ids: list[str] = []
        evals: dict[str, Any] = {}
        for run in run_list:
            run_id = str(getattr(run, "id", "") or "")
            ids.append(run_id)
            rec = await repo_call(self, "runs", ("latest_run_eval", "LatestRunEval"), run_id, default=None)
            if rec is not None and str(getattr(rec, "status", "") or "") == RunEvalSucceeded:
                evals[run_id] = rec
        sop_detections = await repo_call(
            self,
            "runs",
            ("sop_detection_evaluations", "SOPDetectionEvaluations"),
            ids,
            default={},
        )
        since = now_utc() - dt.timedelta(days=int(days or 0))
        feedback = await repo_call(self, "evolution", ("evo_signals", "EvoSignals"), project_id, since, default=[])

        agent_map, rule_map, levels = await self._prefetchRunAssets(run_list)

        extra_rules: set[str] = set()
        for rec in evals.values():
            result = getattr(rec, "result", None)
            for finding in list(getattr(result, "findings", None) or []):
                rid = str(getattr(finding, "rule_id", "") or "")
                if rid != "" and rid not in rule_map:
                    extra_rules.add(rid)
        for rid in sorted(extra_rules):
            rule = await repo_call(self, "catalog", ("rule", "Rule"), rid, default=None)
            if rule is None:
                rule_map[rid] = (RuleDefinition(), False)
            else:
                rule_map[rid] = (rule, True)
                asset_id = str(getattr(rule, "id", "") or rid)
                levels[("rule", asset_id)] = int(
                    await repo_call(self, "evolution", ("evo_level", "EvoLevel"), "rule", asset_id, default=0) or 0
                )

        pins_map: dict[str, list[Any]] = {}
        for run in run_list:
            run_id = str(getattr(run, "id", "") or "")
            pins_map[run_id] = list(
                await repo_call(self, "evolution", ("run_asset_pins", "RunAssetPins"), run_id, default=[]) or []
            )

        def agent_cb(wf: Any, agent_id: str) -> tuple[Any, bool]:
            key = (str(getattr(wf, "project_id", "") or ""), str(agent_id or ""))
            return agent_map.get(key, (None, False))

        def rule_cb(rule_id: str) -> tuple[Any, bool]:
            return rule_map.get(str(rule_id or ""), (None, False))

        def level_cb(kind: str, asset_id: str) -> int:
            if level is not None:
                value = level(kind, asset_id)
                if value is not None:
                    return int(value)
            return int(levels.get((str(kind or ""), str(asset_id or "")), 0) or 0)

        def pins_cb(run_id: str) -> list[Any]:
            return list(pins_map.get(str(run_id or ""), []))

        return DiagnoseInput(
            project_id=str(project_id or ""),
            runs=run_list,
            evals=evals,
            sop_detections=dict(sop_detections or {}),
            feedback=list(feedback or []),
            agent=agent_cb,
            rule=rule_cb,
            level=level_cb,
            window_days=int(days or 0),
            pins=pins_cb,
        )

    async def latestVersion(self, kind: str, asset_id: str) -> int:
        version = await repo_call(
            self, "evolution", ("latest_asset_version", "LatestAssetVersion"), kind, asset_id, default=None
        )
        if version is None:
            return 0
        return int(getattr(version, "version", 0) or 0)

    async def computeEvoHealth(self, runs: list[Any]) -> list[Any]:
        from hhcortex.domain.constants import EvoAssetAgent, EvoAssetRule
        from hhcortex.domain.models import EvoAssetHealth

        run_list = list(runs or [])
        agent_map, rule_map, levels = await self._prefetchRunAssets(run_list)

        latest: dict[tuple[str, str], int] = {}
        seen_assets: set[tuple[str, str]] = set()
        for agent, ok in agent_map.values():
            if not ok or agent is None:
                continue
            asset_id = str(getattr(agent, "id", "") or "")
            key = (EvoAssetAgent, asset_id)
            if key in seen_assets:
                continue
            seen_assets.add(key)
            latest[key] = await self.latestVersion(EvoAssetAgent, asset_id)
        for rid, (rule, ok) in rule_map.items():
            if not ok or rule is None:
                continue
            asset_id = str(getattr(rule, "id", "") or rid)
            key = (EvoAssetRule, asset_id)
            if key in seen_assets:
                continue
            seen_assets.add(key)
            latest[key] = await self.latestVersion(EvoAssetRule, asset_id)

        by_key: dict[str, Any] = {}
        order: list[str] = []

        def touch(kind: str, asset_id: str, name: str) -> Any:
            key = kind + ":" + asset_id
            item = by_key.get(key)
            if item is None:
                item = EvoAssetHealth(asset_kind=kind, asset_id=asset_id, asset_name=name)
                by_key[key] = item
                order.append(key)
            return item

        for run in run_list:
            seen: set[str] = set()
            wf = getattr(run, "workflow_snapshot", None)
            wf_project = str(getattr(wf, "project_id", "") or "")
            run_nodes = getattr(run, "nodes", None) or {}
            run_status = str(getattr(run, "status", "") or "")
            for node in list(getattr(wf, "nodes", None) or []):
                node_type = str(getattr(node, "type", "") or "")
                agent_id = str(getattr(node, "agent_id", "") or "")
                if node_type in _SKIP_NODE_TYPES or agent_id == "":
                    continue
                node_id = str(getattr(node, "id", "") or "")
                nr = run_nodes.get(node_id) if isinstance(run_nodes, dict) else None
                if nr is None or str(getattr(nr, "status", "") or "") == "pending":
                    continue
                agent, ok = agent_map.get((wf_project, agent_id), (None, False))
                if not ok or agent is None:
                    continue
                agent_id_value = str(getattr(agent, "id", "") or "")
                item = touch(EvoAssetAgent, agent_id_value, str(getattr(agent, "name", "") or ""))
                if bool(getattr(agent, "shared", False)) or str(getattr(agent, "project_id", "") or "") == "":
                    item.read_only_reason = "共享或平台角色仅供诊断，请先复制为项目私有角色"
                agent_key = EvoAssetAgent + ":" + agent_id_value
                if agent_key not in seen:
                    seen.add(agent_key)
                    item.runs += 1
                    if run_status == "succeeded":
                        item.succeeded += 1
                if str(getattr(nr, "status", "") or "") == "failed":
                    item.failed += 1
                if int(getattr(nr, "rework_count", 0) or 0) > 0:
                    item.reworked += 1
                for rule_id in list(getattr(agent, "rules", None) or []):
                    rule, found = rule_map.get(str(rule_id or ""), (None, False))
                    if not found or rule is None:
                        continue
                    rule_id_value = str(getattr(rule, "id", "") or "")
                    rule_item = touch(EvoAssetRule, rule_id_value, str(getattr(rule, "name", "") or ""))
                    if bool(getattr(rule, "shared", False)) or str(getattr(rule, "project_id", "") or "") == "":
                        rule_item.read_only_reason = "共享或平台规则仅供诊断，请先复制为项目私有规则"
                    rule_key = EvoAssetRule + ":" + rule_id_value
                    if rule_key not in seen:
                        seen.add(rule_key)
                        rule_item.runs += 1
                        if run_status == "succeeded":
                            rule_item.succeeded += 1
                        else:
                            rule_item.failed += 1

        out: list[Any] = []
        for key in order:
            item = by_key[key]
            if item.runs > 0:
                item.success_rate = float(item.succeeded) / float(item.runs)
            asset_key = (item.asset_kind, item.asset_id)
            item.level = int(levels.get(asset_key, 0) or 0)
            item.latest_version = int(latest.get(asset_key, 0) or 0)
            out.append(item)
        out.sort(key=lambda entry: (entry.success_rate, -entry.runs))
        return out[:EVO_HEALTH_MAX_ITEMS]

    async def storeHealth(self, project_id: str, days: int, items: list[Any]) -> None:
        async with self.health_m:
            self.health[project_id] = {"at": now_utc(), "days": int(days), "items": [copy.deepcopy(x) for x in items]}

    async def cachedHealth(self, project_id: str, days: int, force: bool) -> list[Any]:
        async with self.health_m:
            cached = self.health.get(project_id)
        now = now_utc()
        if cached is not None and not force and int(cached.get("days", 0) or 0) == int(days):
            at = cached.get("at")
            if isinstance(at, dt.datetime):
                if at.tzinfo is not None:
                    at = at.astimezone(dt.UTC).replace(tzinfo=None)
                if (now - at).total_seconds() < EVO_HEALTH_TTL:
                    return [copy.deepcopy(item) for item in list(cached.get("items") or [])]
        runs = await self.loadWindowRuns(project_id, days, EVO_HEALTH_RUN_LIMIT)
        items = await self.computeEvoHealth(runs)
        await self.storeHealth(project_id, days, items)
        return [copy.deepcopy(item) for item in items]

    # ---------- overview & findings ----------

    async def overview(self, request: Request) -> Response:
        from hhcortex.domain.constants import (
            EvoFindingOpen,
            EvoProposalCanary,
            EvoProposalDrafting,
            EvoProposalFailed,
            EvoProposalPending,
            EvoProposalRejected,
            EvoProposalReleased,
            EvoProposalRolledBack,
            EvoProposalValidating,
        )
        from hhcortex.domain.evolution import evo_watch_active
        from hhcortex.domain.models import EvoOverview, EvoSOPDetectionSetting

        project_id = gh.query(request, "projectId", "").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        days = self.evoWindowDays(gh.query(request, "days", ""))
        generated_at = now_utc()
        out = EvoOverview(
            project_id=project_id,
            window_days=days,
            generated_at=generated_at,
            auto_enabled=evolution_auto_enabled(),
        )
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        if project is not None and getattr(project, "sop_detection", None) is not None:
            detection = project.sop_detection
            out.sop_detection = EvoSOPDetectionSetting(
                enabled=bool(getattr(detection, "enabled", False)),
                model=str(getattr(detection, "model", "") or ""),
            )
        out.budget = await self.projectBudgetStatus(project_id, generated_at)
        findings = await repo_call(
            self, "evolution", ("evo_findings", "EvoFindings"), project_id, EvoFindingOpen, default=[]
        )
        out.findings = list(findings or [])
        queue = await repo_call(self, "evolution", ("evo_queue", "EvoQueue"), project_id, default=[])
        out.queue = list(queue or [])
        validating = await repo_call(
            self,
            "evolution",
            ("evo_proposals", "EvoProposals"),
            project_id,
            EVO_PROPOSAL_OVERVIEW_LIMIT,
            [EvoProposalDrafting, EvoProposalValidating],
            default=[],
        )
        out.validating = self.evoProposalListView(validating)
        pending = await repo_call(
            self,
            "evolution",
            ("evo_proposals", "EvoProposals"),
            project_id,
            EVO_PROPOSAL_OVERVIEW_LIMIT,
            [EvoProposalPending],
            default=[],
        )
        out.pending = self.evoProposalListView(pending)
        trial = list(
            await repo_call(
                self,
                "evolution",
                ("evo_proposals", "EvoProposals"),
                project_id,
                EVO_PROPOSAL_OVERVIEW_LIMIT,
                [EvoProposalCanary],
                default=[],
            )
            or []
        )
        in_trial: dict[str, bool] = {}
        released = await repo_call(
            self,
            "evolution",
            ("evo_proposals", "EvoProposals"),
            project_id,
            EVO_PROPOSAL_OVERVIEW_LIMIT,
            [EvoProposalReleased],
            default=[],
        )
        for proposal in list(released or []):
            if evo_watch_active(getattr(proposal, "watch", None)):
                trial.append(proposal)
                in_trial[str(getattr(proposal, "id", "") or "")] = True
        out.trial = self.evoProposalListView(trial)
        recent: list[Any] = []
        recent_items = await repo_call(
            self,
            "evolution",
            ("evo_proposals", "EvoProposals"),
            project_id,
            EVO_RECENT_PROPOSAL_LIMIT + len(in_trial),
            [EvoProposalReleased, EvoProposalRolledBack, EvoProposalRejected, EvoProposalFailed],
            default=[],
        )
        for proposal in list(recent_items or []):
            if str(getattr(proposal, "id", "") or "") not in in_trial and len(recent) < EVO_RECENT_PROPOSAL_LIMIT:
                recent.append(proposal)
        out.recent = self.evoProposalListView(recent)
        policies = await repo_call(
            self, "evolution", ("evo_policies", "EvoPolicies"), project_id, default=[]
        )
        out.policies = list(policies or [])
        out.health = await self.cachedHealth(project_id, days, False)
        for item in out.health:
            for finding in out.findings:
                if str(getattr(finding, "asset_kind", "") or "") == str(
                    getattr(item, "asset_kind", "") or ""
                ) and str(getattr(finding, "asset_id", "") or "") == str(getattr(item, "asset_id", "") or ""):
                    item.open_findings += 1
        out.sops = await self.buildSOPSummaries(project_id, days)
        return gh.json_response(out, 200)

    async def diagnose(self, request: Request) -> Response:
        from hhcortex import locale
        from hhcortex.domain.constants import EvoFindingOpen, EvoFindingProposed, EvoFindingResolved
        from hhcortex.evolution import Diagnose

        try:
            req = await decode_body(request)
            project_id = str_field(req, "projectId").strip()
            days_raw = int_field(req, "days", 0)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        denied = await self.requireProjectWriter(request, project_id)
        if denied is not None:
            return denied
        async with self.findings_lock:
            days = self.evoWindowDays(str(days_raw))
            runs = await self.loadWindowRuns(project_id, days, EVO_MAX_DIAGNOSE_RUNS)
            inp = await self.diagnoseInput(project_id, days, runs, None)
            inp.language = locale.request_language(request)
            found = list(Diagnose(inp) or [])
            saved: list[Any] = []
            keep: dict[str, bool] = {}
            active = await repo_call(
                self,
                "evolution",
                ("evo_findings", "EvoFindings"),
                project_id,
                [EvoFindingOpen, EvoFindingProposed],
                default=[],
            )
            queued = await repo_call(
                self, "evolution", ("evo_queue", "EvoQueue"), project_id, default=[]
            )
            for finding in found:
                stored = await self.saveDiagnosedFinding(finding, active, queued)
                keep[str(getattr(stored, "id", "") or "")] = True
                saved.append(stored)
            archived = 0
            queue_items = await repo_call(
                self, "evolution", ("evo_queue", "EvoQueue"), project_id, default=[]
            )
            for item in list(queue_items or []):
                keep[str(getattr(item, "finding_id", "") or "")] = True
            if len(runs) > 0:
                open_findings = await repo_call(
                    self,
                    "evolution",
                    ("evo_findings", "EvoFindings"),
                    project_id,
                    EvoFindingOpen,
                    default=[],
                )
                for existing in list(open_findings or []):
                    if keep.get(str(getattr(existing, "id", "") or "")):
                        continue
                    existing.status = EvoFindingResolved
                    existing.close_note = f"近 {days} 天当前版本没有再出现问题，自动归档"
                    if await self.archiveFinding(existing):
                        archived += 1
            health = await self.computeEvoHealth(runs)
            await self.storeHealth(project_id, days, health)
        return gh.json_response(
            sorted_map({"findings": saved, "runs": len(runs), "windowDays": days, "archived": archived}),
            200,
        )

    async def archiveFinding(self, existing: Any) -> bool:
        try:
            await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), existing)
        except Exception:
            return False
        return True

    async def findings(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        status_text = gh.query(request, "status", "").strip()
        statuses = status_text.split(",") if status_text != "" else None
        items = await repo_call(
            self, "evolution", ("evo_findings", "EvoFindings"), project_id, statuses, default=[]
        )
        return gh.json_response(list(items or []), 200)

    async def dismissBlockedReason(self, finding: Any) -> str:
        from hhcortex.domain.constants import (
            EvoFindingDismissed,
            EvoProposalReleased,
        )
        from hhcortex.domain.evolution import evo_proposal_open

        if str(getattr(finding, "status", "") or "") == EvoFindingDismissed:
            return ""
        proposal_id = str(getattr(finding, "proposal_id", "") or "")
        if proposal_id != "":
            proposal = await repo_call(
                self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None
            )
            if proposal is not None and str(getattr(proposal, "finding_id", "") or "") == str(
                getattr(finding, "id", "") or ""
            ):
                if evo_proposal_open(proposal):
                    return "该问题已进入改进流程，请先驳回或关闭对应的改进提案"
                if str(getattr(proposal, "status", "") or "") == EvoProposalReleased:
                    return "该问题的改进已发布，已按已解决归档，无法忽略"
        project_id = str(getattr(finding, "project_id", "") or "")
        queue = await repo_call(self, "evolution", ("evo_queue", "EvoQueue"), project_id, default=[])
        finding_id = str(getattr(finding, "id", "") or "")
        for item in list(queue or []):
            if str(getattr(item, "finding_id", "") or "") == finding_id:
                return "该问题已排入后续改进，请先在改进任务里取消排队"
        return ""

    async def dismissFinding(self, request: Request) -> Response:
        from hhcortex.domain.constants import EvoFindingDismissed
        from hhcortex.domain.evolution import trim_evo_text

        try:
            req = await decode_optional_body(request)
            reason = str_field(req, "reason")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        finding_id = path_param(request, "id")
        finding = await repo_call(self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None)
        if finding is None:
            return gh.json_response({"error": "问题不存在"}, 404)
        denied = await self.requireProjectWriter(request, str(getattr(finding, "project_id", "") or ""))
        if denied is not None:
            return denied
        blocked = await self.dismissBlockedReason(finding)
        if blocked != "":
            return gh.json_response({"error": blocked}, 409)
        finding.status = EvoFindingDismissed
        finding.close_note = trim_evo_text(reason, 500)
        try:
            await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), finding)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(finding, 200)

    async def snoozeFinding(self, request: Request) -> Response:
        from hhcortex.domain.constants import EvoFindingOpen

        try:
            req = await decode_optional_body(request)
            days = int_field(req, "days", 0)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        finding_id = path_param(request, "id")
        finding = await repo_call(self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None)
        if finding is None:
            return gh.json_response({"error": "问题不存在"}, 404)
        denied = await self.requireProjectWriter(request, str(getattr(finding, "project_id", "") or ""))
        if denied is not None:
            return denied
        if str(getattr(finding, "status", "") or "") != EvoFindingOpen:
            return gh.json_response({"error": "只有待处理的问题可以暂缓"}, 409)
        if days > 0:
            finding.snoozed_until = now_utc() + dt.timedelta(days=min(days, EVO_MAX_SNOOZE_DAYS))
        else:
            finding.snoozed_until = None
        try:
            await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), finding)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(finding, 200)

    # ---------- proposals ----------

    def evoProposalView(self, proposal: Any, list_view: bool) -> Any:
        from hhcortex.domain.models import EvoAssetOverride

        out = copy.deepcopy(proposal)
        replays = list(getattr(out, "replays", None) or [])
        if replays:
            cleaned: list[Any] = []
            for replay in replays:
                replay.overrides = EvoAssetOverride()
                cleaned.append(replay)
            out.replays = cleaned
        if list_view:
            out.base_content = ""
            out.candidate_content = ""
        return out

    def evoProposalListView(self, items: Any) -> list[Any]:
        return [self.evoProposalView(proposal, True) for proposal in list(items or [])]

    async def proposals(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        status_text = gh.query(request, "status", "").strip()
        statuses = status_text.split(",") if status_text != "" else None
        items = await repo_call(
            self,
            "evolution",
            ("evo_proposals", "EvoProposals"),
            project_id,
            EVO_PROPOSAL_LIST_LIMIT,
            statuses,
            default=[],
        )
        return gh.json_response(self.evoProposalListView(items), 200)

    async def proposal(self, request: Request) -> Response:
        proposal_id = path_param(request, "id")
        proposal = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None)
        if proposal is None:
            return gh.json_response({"error": "提案不存在"}, 404)
        denied = await self.requireProjectReader(request, str(getattr(proposal, "project_id", "") or ""))
        if denied is not None:
            return denied
        await self.loadHistoricalReplayMeasurements(proposal)
        view = self.evoProposalView(proposal, False)
        payload = view.to_wire() if hasattr(view, "to_wire") else dict(view)
        evaluation = await self.releaseEvaluation(proposal)
        if evaluation is not None:
            payload["releaseEvaluation"] = evaluation
        return gh.json_response(payload, 200)

    async def createProposal(self, request: Request, *, start_id: str = "") -> Response:
        from hhcortex import locale
        from hhcortex.domain.constants import EvoLevelPropose, EvoProposalDrafting
        from hhcortex.domain.evolution import content_hash
        from hhcortex.domain.models import EvoFinding, EvoProposal

        lang = locale.request_language(request)
        req: dict[str, Any] = {}
        if start_id != "":
            item = await repo_call(
                self, "evolution", ("evo_queue_item", "EvoQueueItem"), start_id, default=None
            )
            if item is None or str(getattr(item, "status", "") or "") != "queued":
                return gh.json_response({"error": "待处理项已变化，请刷新"}, 409)
            req = {
                "projectId": "",
                "findingId": str(getattr(item, "finding_id", "") or ""),
                "assetKind": "",
                "assetId": "",
                "model": str(getattr(item, "model", "") or ""),
            }
        else:
            try:
                body = await decode_body(request)
                req = {
                    "projectId": str_field(body, "projectId"),
                    "findingId": str_field(body, "findingId"),
                    "assetKind": str_field(body, "assetKind"),
                    "assetId": str_field(body, "assetId"),
                    "model": str_field(body, "model"),
                }
            except gh.HTTPError as exc:
                return gh.respond(exc)

        finding: Any = EvoFinding()
        finding_id = str(req.get("findingId", "") or "").strip()
        if finding_id != "":
            found = await repo_call(self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None)
            if found is None:
                return gh.json_response({"error": "问题不存在"}, 404)
            finding = found
            req["projectId"] = str(getattr(found, "project_id", "") or "")
            req["assetKind"] = str(getattr(found, "asset_kind", "") or "")
            req["assetId"] = str(getattr(found, "asset_id", "") or "")
        project_id = str(req.get("projectId", "") or "").strip()
        req["projectId"] = project_id
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        denied = await self.requireProjectWriter(request, project_id)
        if denied is not None:
            return denied
        asset = await self.loadAsset(str(req.get("assetKind", "") or ""), str(req.get("assetId", "") or ""))
        if asset is None:
            return gh.json_response(
                {"error": "资产不存在，或该类型暂不支持进化（P1 仅支持角色 Prompt 与规则）"}, 404
            )
        if not asset.global_ and asset.project_id != project_id:
            return gh.json_response({"error": "该资产不属于当前项目"}, 403)
        err = private_evolution_asset(asset, project_id)
        if err is not None:
            return await respond_evo_error(self, err)
        level = int(
            await repo_call(
                self, "evolution", ("evo_level", "EvoLevel"), asset.kind, asset.id, default=0
            )
            or 0
        )
        if level < EvoLevelPropose:
            return gh.json_response(
                {"error": "该资产的进化级别不允许生成提案，请先在策略中调到 L2"}, 409
            )
        current = await ac.request_user(request, True, self.server)
        if current is None:
            return gh.json_response({"error": "请先登录后再生成提案"}, 401)
        user = await repo_call(self, "users", ("user", "User"), int(getattr(current, "id", 0) or 0), default=None)
        if user is None:
            return gh.json_response({"error": "账号不可用"}, 401)
        try:
            model = resolve_feature_model(user, str(req.get("model", "") or ""))
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        if str(getattr(finding, "id", "") or "") == "":
            found, ok = await self.findingForAsset(lang, project_id, asset)
            if not ok:
                return gh.json_response(
                    {"error": "近 14 天没有该资产的失败、打回或反馈信号，没有可用来验证的样本"}, 409
                )
            finding = found
        proposal = EvoProposal(
            id="evp-" + _random_id(),
            project_id=project_id,
            finding_id=str(getattr(finding, "id", "") or ""),
            asset_kind=asset.kind,
            asset_id=asset.id,
            asset_name=asset.name,
            title=locale.text(lang, "正在生成改进提案…", "Generating an improvement proposal…"),
            language=lang,
            base_content=asset.content,
            base_hash=content_hash(asset.content),
            status=EvoProposalDrafting,
            model=model,
            created_by=int(getattr(user, "id", 0) or 0),
        )
        try:
            proposal, queued, created = await repo_call(
                self,
                "evolution",
                ("submit_evo_proposal", "SubmitEvoProposal"),
                proposal,
                "evq-" + _random_id(),
                start_id,
                default=(proposal, None, False),
            )
        except Exception as exc:
            return await respond_evo_error(self, exc)
        if queued is not None:
            return gh.json_response(
                sorted_map({"status": queued.status, "queueId": queued.id, "queue": queued}), 202
            )
        if not created:
            return gh.json_response(self.evoProposalView(proposal, False), 200)
        self.launchProposalJob(proposal, finding, user)
        return gh.json_response(proposal, 202)

    async def approveProposal(self, request: Request) -> Response:
        try:
            req = await decode_optional_body(request)
            note = str_field(req, "note")
            force_req = bool_field(req, "force", False)
            mode = str_field(req, "mode").strip()
            percent = int_field(req, "percent", 0)
            min_runs = int_field(req, "minRuns", 0)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        proposal_id = path_param(request, "id")
        proposal = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None)
        if proposal is None:
            return gh.json_response({"error": "提案不存在"}, 404)
        asset = await self.loadAsset(
            str(getattr(proposal, "asset_kind", "") or ""), str(getattr(proposal, "asset_id", "") or "")
        )
        if asset is None:
            return gh.json_response({"error": "资产已删除"}, 404)
        denied = await self.requireProjectWriter(request, str(getattr(proposal, "project_id", "") or ""))
        if denied is not None:
            return denied
        denied = await self.requireAssetWriter(request, asset)
        if denied is not None:
            return denied
        if mode not in ("", "canary", "release"):
            return gh.json_response({"error": "未知的发布模式"}, 400)
        try:
            if mode == "canary":
                out = await self.startCanary(
                    proposal, asset, await self.currentUserID(request), percent, min_runs, note, False
                )
            else:
                force = force_req and (
                    not ac.auth_required() or await ac.is_platform_admin(request, self.server)
                )
                out = await self.releaseProposal(
                    proposal, asset, await self.currentUserID(request), note.strip(), force
                )
        except Exception as exc:
            return await respond_evo_error(self, exc)
        return gh.json_response(self.evoProposalView(out, False), 200)

    async def rejectProposal(self, request: Request) -> Response:
        from hhcortex.domain.constants import EvoCanaryAborted, EvoProposalRejected
        from hhcortex.domain.evolution import evo_proposal_open

        try:
            req = await decode_optional_body(request)
            note = str_field(req, "note")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        proposal_id = path_param(request, "id")
        proposal = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None)
        if proposal is None:
            return gh.json_response({"error": "提案不存在"}, 404)
        denied = await self.requireProjectWriter(request, str(getattr(proposal, "project_id", "") or ""))
        if denied is not None:
            return denied
        if not evo_proposal_open(proposal):
            return gh.json_response({"error": "提案已结束，不能打回"}, 409)
        decided_at = now_utc()
        proposal.status = EvoProposalRejected
        proposal.decided_by = await self.currentUserID(request)
        proposal.decided_at = decided_at
        proposal.decision_note = note.strip()
        canary = getattr(proposal, "canary", None)
        if canary is not None and _is_zero(getattr(canary, "ended_at", None)):
            canary.status = EvoCanaryAborted
            canary.ended_at = decided_at
            canary.verdict = ("人工终止试用。" + proposal.decision_note).strip()
        try:
            await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), proposal)
        except Exception as exc:
            return gh.respond(exc)
        await self.cancelReplays(proposal)
        await self.recordSOPProposalOutcome(
            proposal, False, first_non_empty(proposal.decision_note, "人工打回"), decided_at
        )
        stored = await repo_call(
            self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None
        )
        return gh.json_response(self.evoProposalView(stored if stored is not None else proposal, False), 200)

    async def startQueue(self, request: Request) -> Response:
        item_id = path_param(request, "id")
        item = await repo_call(self, "evolution", ("evo_queue_item", "EvoQueueItem"), item_id, default=None)
        if item is None:
            return gh.json_response({"error": "待处理项不存在"}, 404)
        project_id = str(getattr(item, "project_id", "") or "")
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        denied = await self.requireProjectWriter(request, project_id)
        if denied is not None:
            return denied
        return await self.createProposal(request, start_id=str(getattr(item, "id", "") or item_id))

    async def rejectQueue(self, request: Request) -> Response:
        item_id = path_param(request, "id")
        item = await repo_call(self, "evolution", ("evo_queue_item", "EvoQueueItem"), item_id, default=None)
        if item is None:
            return gh.json_response({"error": "待处理项不存在"}, 404)
        project_id = str(getattr(item, "project_id", "") or "")
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        denied = await self.requireProjectWriter(request, project_id)
        if denied is not None:
            return denied
        try:
            out = await repo_call(
                self, "evolution", ("reject_evo_queue", "RejectEvoQueue"), str(getattr(item, "id", "") or item_id)
            )
        except Exception as exc:
            return await respond_evo_error(self, exc)
        return gh.json_response(out, 200)

    # ---------- policies ----------

    async def policies(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        items = await repo_call(self, "evolution", ("evo_policies", "EvoPolicies"), project_id, default=[])
        return gh.json_response(list(items or []), 200)

    async def putPolicy(self, request: Request) -> Response:
        from hhcortex.domain.constants import EvoLevelAuto, EvoLevelPropose
        from hhcortex.domain.models import EvoPolicy

        try:
            req = await decode_body(request)
            level = int_field(req, "level", 0)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        kind = path_param(request, "kind")
        asset_id = path_param(request, "id")
        asset = await self.loadAsset(kind, asset_id)
        if asset is None:
            return gh.json_response({"error": "资产不存在"}, 404)
        denied = await self.requireAssetWriter(request, asset)
        if denied is not None:
            return denied
        if level >= EvoLevelPropose:
            err = private_evolution_asset(asset, asset.project_id)
            if err is not None:
                return await respond_evo_error(self, err)
        if level >= EvoLevelAuto and not evolution_auto_enabled():
            return gh.json_response({"error": "自动进化尚未启用，当前可使用 L0–L2"}, 409)
        policy = EvoPolicy(
            asset_kind=asset.kind,
            asset_id=asset.id,
            project_id=asset.project_id,
            level=level,
            updated_by=await self.currentUserID(request),
            updated_at=now_utc(),
        )
        try:
            await repo_call(self, "evolution", ("put_evo_policy", "PutEvoPolicy"), policy)
        except Exception as exc:
            return gh.respond(exc)
        stored = await repo_call(
            self, "evolution", ("evo_policy", "EvoPolicy"), asset.kind, asset.id, default=None
        )
        return gh.json_response(stored if stored is not None else policy, 200)

    # ---------- versions & rollback ----------

    async def assetReadable(self, request: Request, asset: EvoAsset) -> Response | None:
        if asset.global_:
            if not ac.auth_required():
                return None
            user = await ac.request_user(request, True, self.server)
            if user is None:
                return gh.json_response({"error": "请先登录"}, 401)
            return None
        return await self.requireProjectReader(request, asset.project_id)

    async def assetVersions(self, request: Request) -> Response:
        from hhcortex.domain.evolution import content_hash

        kind = path_param(request, "kind")
        asset_id = path_param(request, "id")
        asset = await self.loadAsset(kind, asset_id)
        if asset is None:
            return gh.json_response({"error": "资产不存在"}, 404)
        denied = await self.assetReadable(request, asset)
        if denied is not None:
            return denied
        live_hash = content_hash(asset.content)
        versions = list(
            await repo_call(
                self, "evolution", ("asset_versions", "AssetVersions"), asset.kind, asset.id, default=[]
            )
            or []
        )
        current = 0
        for version in versions:
            if str(getattr(version, "hash", "") or "") == live_hash and current == 0:
                version.current = True
                current = int(getattr(version, "version", 0) or 0)
        level = int(
            await repo_call(self, "evolution", ("evo_level", "EvoLevel"), asset.kind, asset.id, default=0) or 0
        )
        payload = sorted_map(
            {
                "assetKind": asset.kind,
                "assetId": asset.id,
                "assetName": asset.name,
                "liveHash": live_hash,
                "liveContent": asset.content,
                "currentVersion": current,
                "drifted": len(versions) > 0 and current == 0,
                "level": level,
                "versions": versions,
            }
        )
        return gh.json_response(payload, 200)

    async def rollbackAsset(self, request: Request) -> Response:
        from hhcortex.domain.evolution import content_hash

        try:
            req = await decode_body(request)
            version_number = int_field(req, "version", 0)
            note = str_field(req, "note")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        kind = path_param(request, "kind")
        asset_id = path_param(request, "id")
        asset = await self.loadAsset(kind, asset_id)
        if asset is None:
            return gh.json_response({"error": "资产不存在"}, 404)
        denied = await self.requireAssetWriter(request, asset)
        if denied is not None:
            return denied
        target = await repo_call(
            self, "evolution", ("asset_version", "AssetVersion"), asset.kind, asset.id, version_number, default=None
        )
        if target is None:
            return gh.json_response({"error": "版本不存在"}, 404)
        if content_hash(asset.content) == str(getattr(target, "hash", "") or ""):
            return gh.json_response({"error": "当前已是该版本的内容"}, 409)
        open_proposal = await repo_call(
            self,
            "evolution",
            ("open_evo_proposal_for_asset", "OpenEvoProposalForAsset"),
            asset.kind,
            asset.id,
            default=None,
        )
        if open_proposal is not None:
            return gh.json_response(
                sorted_map(
                    {
                        "error": "该资产有进行中的提案或试用，请先打回再回滚",
                        "proposalId": str(getattr(open_proposal, "id", "") or ""),
                    }
                ),
                409,
            )
        try:
            version = await self.rollbackTo(asset, target, await self.currentUserID(request), note)
        except Exception as exc:
            return await respond_evo_error(self, exc)
        return gh.json_response(version, 200)

    # ---------- run feedback & samples ----------

    async def runProject(self, run: Any) -> str:
        from hhcortex.domain.project import run_project_id

        ctx = getattr(run, "execution_context", None)
        issue_id = str(getattr(ctx, "issue_id", "") or "")
        issue_project = ""
        if issue_id != "":
            issue = await repo_call(self, "issues", ("issue", "Issue"), issue_id, default=None)
            if issue is not None:
                issue_project = str(getattr(issue, "project_id", "") or "")
        return run_project_id(run, issue_project)

    async def runFeedback(self, request: Request) -> Response:
        from hhcortex.domain.evolution import is_evolution_replay, trim_evo_text
        from hhcortex.domain.models import EvoSignal
        from hhcortex.evolution import SignalUserFeedback

        try:
            req = await decode_body(request)
            node_id = str_field(req, "nodeId")
            detail = str_field(req, "detail")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        run_id = path_param(request, "id")
        run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        if is_evolution_replay(getattr(run, "execution_context", None)):
            return gh.json_response({"error": "回放运行不收集反馈"}, 409)
        detail = detail.strip()
        if detail == "":
            return gh.json_response({"error": "请写下哪里不好"}, 400)
        project_id = await self.runProject(run)
        if project_id == "":
            return gh.json_response({"error": "该运行没有所属项目"}, 409)
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        signal = EvoSignal(
            id="evs-" + _random_id(),
            project_id=project_id,
            run_id=str(getattr(run, "id", "") or ""),
            node_id=node_id.strip(),
            kind=SignalUserFeedback,
            detail=trim_evo_text(detail, 2000),
            user_id=await self.currentUserID(request),
            created_at=now_utc(),
        )
        try:
            await repo_call(self, "evolution", ("add_evo_signal", "AddEvoSignal"), signal)
        except Exception as exc:
            return gh.respond(exc)
        out = await self.feedbackFinding(run, signal)
        return gh.json_response(out, 201)

    async def pinSample(self, request: Request) -> Response:
        from hhcortex.domain.evolution import is_evolution_replay, trim_evo_text
        from hhcortex.domain.models import EvoSample

        run_id = path_param(request, "id")
        run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        project_id = await self.runProject(run)
        if project_id == "":
            return gh.json_response({"error": "该运行没有所属项目"}, 409)
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        denied = await self.requireProjectWriter(request, project_id)
        if denied is not None:
            return denied
        if str(request.method or "").upper() == "DELETE":
            try:
                await repo_call(
                    self,
                    "evolution",
                    ("delete_evo_sample", "DeleteEvoSample"),
                    project_id,
                    str(getattr(run, "id", "") or ""),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response({"status": "deleted"}, 200)
        try:
            req = await decode_optional_body(request)
            note = str_field(req, "note")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if is_evolution_replay(getattr(run, "execution_context", None)) or str(
            getattr(run, "status", "") or ""
        ) != "succeeded":
            return gh.json_response({"error": "只能把成功的业务运行设为回归样本"}, 409)
        sample = EvoSample(
            project_id=project_id,
            run_id=str(getattr(run, "id", "") or ""),
            workflow_id=str(getattr(run, "workflow_id", "") or ""),
            note=trim_evo_text(note, 500),
            created_by=await self.currentUserID(request),
            created_at=now_utc(),
        )
        try:
            await repo_call(self, "evolution", ("put_evo_sample", "PutEvoSample"), sample)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(sample, 201)

    async def samples(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        items = await repo_call(
            self, "evolution", ("evo_samples", "EvoSamples"), project_id, default=[]
        )
        return gh.json_response(list(items or []), 200)

    async def runAssetPins(self, request: Request) -> Response:
        run_id = path_param(request, "id")
        run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        project_id = await self.runProject(run)
        if project_id != "":
            denied = await self.requireProjectReader(request, project_id)
            if denied is not None:
                return denied
        pins = await repo_call(
            self, "evolution", ("run_asset_pins", "RunAssetPins"), str(getattr(run, "id", "") or ""), default=[]
        )
        return gh.json_response(list(pins or []), 200)


def _random_id() -> str:
    from .auth_tokens import random_id

    return random_id()


class EvolutionHandlers(
    EvolutionCoreMixin,
    EvolutionSettingsMixin,
    EvolutionTrafficMixin,
    EvolutionMeasurementsMixin,
    EvolutionReleaseEvalMixin,
    EvolutionReplayViewMixin,
    EvolutionFindingsMixin,
    EvolutionFeedbackMixin,
    EvolutionJobsMixin,
    EvolutionTrialMixin,
    EvolutionAssertionsMixin,
    EvolutionDetectionMixin,
    EvolutionSOPMixin,
    HandlerBase,
):
    """Handler group for all evolution routes."""

    def __init__(self, server: Any) -> None:
        super().__init__(server)
        self.findings_lock = asyncio.Lock()
        self.health_m = asyncio.Lock()
        self.health: dict[str, dict[str, Any]] = {}
        self.trial_m = asyncio.Lock()
        self.trial_at: Any = None
        self.trial_scores: dict[str, Any] = {}
        self.sop_batch_m = asyncio.Lock()
        self.sop_batch_at: Any = None
        self.jobs = asyncio.Semaphore(EVO_MAX_CONCURRENT_JOBS)
        self._background_tasks: set[Any] = set()
        self._agent_cache: dict[str, Any] = {}
        self._agents_cache: dict[str, Any] = {}


def evolution_handlers(server: Any) -> EvolutionHandlers:
    handler = getattr(server, "handlers", {}).get("evolution") if hasattr(server, "handlers") else None
    if handler is None:
        handler = getattr(server, "evolution", None)
    if not isinstance(handler, EvolutionHandlers):
        handler = EvolutionHandlers(server)
    server.handlers["evolution"] = handler
    server.evolution = handler
    return handler


def register_routes(server: Any) -> None:
    handler = evolution_handlers(server)
    server.get("/api/evolution/overview", handler.overview)
    server.post("/api/evolution/diagnose", handler.diagnose)
    server.put("/api/evolution/sop-detection", handler.putSOPDetection)
    server.put("/api/evolution/budget", handler.putBudget)
    server.get("/api/evolution/sops", handler.listSOPs)
    server.get("/api/evolution/sops/:workflowId", handler.sopDetail)
    server.put("/api/evolution/sops/:workflowId/policy", handler.putSOPPolicy)
    server.post("/api/evolution/sops/:workflowId/assertions/generate", handler.generateSOPAssertions)
    server.post("/api/evolution/sops/:workflowId/assertions/suggest", handler.suggestSOPAssertions)
    server.put("/api/evolution/sops/:workflowId/assertions", handler.putSOPAssertions)
    server.post("/api/evolution/sops/:workflowId/baseline/reset", handler.resetSOPBaseline)
    server.post("/api/evolution/sops/:workflowId/wake", handler.wakeSOP)
    server.post("/api/evolution/sops/:workflowId/optimize", handler.optimizeSOP)
    server.get("/api/evolution/findings", handler.findings)
    server.get("/api/evolution/findings/:id/runs", handler.findingRuns)
    server.post("/api/evolution/findings/:id/dismiss", handler.dismissFinding)
    server.post("/api/evolution/findings/:id/snooze", handler.snoozeFinding)
    server.get("/api/evolution/proposals", handler.proposals)
    server.post("/api/evolution/proposals", handler.createProposal)
    server.post("/api/evolution/queue/:id/start", handler.startQueue)
    server.post("/api/evolution/queue/:id/reject", handler.rejectQueue)
    server.get("/api/evolution/proposals/:id", handler.proposal)
    server.get("/api/evolution/proposals/:id/replays/:rid/compare", handler.replayCompare)
    server.post("/api/evolution/proposals/:id/approve", handler.approveProposal)
    server.post("/api/evolution/proposals/:id/canary/traffic", handler.adjustCanaryTraffic)
    server.post("/api/evolution/proposals/:id/reject", handler.rejectProposal)
    server.get("/api/evolution/policies", handler.policies)
    server.put("/api/evolution/policies/:kind/:id", handler.putPolicy)
    server.get("/api/evolution/assets/:kind/:id/versions", handler.assetVersions)
    server.post("/api/evolution/assets/:kind/:id/rollback", handler.rollbackAsset)
    server.get("/api/evolution/samples", handler.samples)
    server.post("/api/runs/:id/feedback", handler.runFeedback)
    server.post("/api/runs/:id/pin-sample", handler.pinSample)
    server.delete("/api/runs/:id/pin-sample", handler.pinSample)
    server.get("/api/runs/:id/asset-pins", handler.runAssetPins)


__all__ = [
    "EVO_DEFAULT_WINDOW_DAYS",
    "EVO_HEALTH_TTL",
    "EVO_MAX_CONCURRENT_JOBS",
    "EVO_MAX_DIAGNOSE_RUNS",
    "EVO_MAX_SNOOZE_DAYS",
    "EVO_MAX_WINDOW_DAYS",
    "EvolutionCoreMixin",
    "EvolutionHandlers",
    "evolution_handlers",
    "register_routes",
]