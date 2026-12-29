"""SOP optimization, budget and LOOP workbench helpers."""

from __future__ import annotations

import contextvars
import copy
import dataclasses
import datetime as dt
import logging
import os
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .auth_tokens import random_id
from .business_permissions import now_utc, repo_call
from .evolution_findings import _is_zero
from .evolution_jobs import EvoFlowError, _spawn, evoConflict, first_non_empty, respond_evo_error
from .evolution_settings import EvoAsset, private_evolution_asset
from .evolution_traffic import decode_body, decode_optional_body, int_field, str_field
from .runs_helpers import path_param, sorted_map, terminal_run_status

_LOG = logging.getLogger(__name__)

_ASSISTANT_EDIT_SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "assistant_edit_source", default=""
)


def with_assistant_edit_source(source: str) -> contextvars.Token[str]:
    return _ASSISTANT_EDIT_SOURCE.set(str(source or ""))


def reset_assistant_edit_source(token: contextvars.Token[str]) -> None:
    _ASSISTANT_EDIT_SOURCE.reset(token)


def catalog_edit_source() -> tuple[str, str]:
    if _ASSISTANT_EDIT_SOURCE.get() == "chatbot":
        return "chatbot", "通过 Chatbot 修改"
    return "manual", "手动修改"


EVO_SOP_BATCH_SWEEP_GAP = 30.0
EVO_SOP_WINDOW_LIMIT = 200
EVO_SOP_FAILED_RETRY_COOLDOWN = 600.0
EVO_DEFAULT_WINDOW_DAYS = 14

_SOP_PREFERENCE_PREFIXES = (
    "LOOP 优化优先级",
    "LOOP 优化偏好",
    "SOP 优化优先级",
    "SOP 优化偏好",
    "LOOP optimization priorities",
)


def evoAutoAllowSharedKey() -> bool:
    return (os.environ.get("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", "") or "").strip().lower() == "true"


def hasSOPPreferenceNote(summary: str) -> bool:
    text = str(summary or "")
    return any(prefix in text for prefix in _SOP_PREFERENCE_PREFIXES)


def _gt(a: Any, b: Any) -> bool:
    """Compare timestamps with zero-time semantics."""
    if _is_zero(a):
        return False
    if _is_zero(b):
        return True
    return a > b


def _le(a: Any, b: Any) -> bool:
    return not _gt(a, b)


def countSOPPendingRuns(sop_runs: list[Any], sop_proposals: list[Any], batch_size: int) -> int:
    since: Any = None
    for p in sop_proposals:
        if str(getattr(p, "status", "") or "") == "failed":
            continue
        at = getattr(p, "created_at", None)
        decided_at = getattr(p, "decided_at", None)
        if not _is_zero(decided_at) and _gt(decided_at, at):
            at = decided_at
        if _gt(at, since):
            since = at
    pending = 0
    for r in sop_runs:
        if _is_zero(since) or _gt(getattr(r, "created_at", None), since):
            pending += 1
    pending = min(pending, batch_size)
    return pending


def filterRunsByWorkflow(runs: list[Any], workflow_id: str) -> list[Any]:
    return [r for r in runs if str(getattr(r, "workflow_id", "") or "") == workflow_id]


def findingMatchesWorkflow(f: Any, workflow_id: str) -> bool:
    workflow_ids = list(getattr(f, "workflow_ids", None) or [])
    if not workflow_ids:
        return True
    return any(str(wid or "").strip() == workflow_id for wid in workflow_ids)


def resolvePinAssetVersion(pin: Any, run_at: Any, asset_vers_desc: list[Any]) -> int:
    version = int(getattr(pin, "version", 0) or 0)
    if version > 0:
        return version
    pin_hash = str(getattr(pin, "hash", "") or "").strip()
    if pin_hash == "" or not asset_vers_desc:
        return 0
    asc = sorted(asset_vers_desc, key=lambda av: int(getattr(av, "version", 0) or 0))
    earliest = 0
    matched = 0
    for av in asc:
        if str(getattr(av, "hash", "") or "") != pin_hash:
            continue
        ver = int(getattr(av, "version", 0) or 0)
        if earliest == 0:
            earliest = ver
        created = getattr(av, "created_at", None)
        if _is_zero(run_at) or _is_zero(created) or not _gt(created, run_at):
            matched = ver
    if matched > 0:
        return matched
    return earliest


@dataclasses.dataclass
class _SOPSummaryContext:
    sop_runs: list[Any] = dataclasses.field(default_factory=list)
    sop_signals: list[Any] = dataclasses.field(default_factory=list)
    sop_findings: list[Any] = dataclasses.field(default_factory=list)
    sop_proposals: list[Any] = dataclasses.field(default_factory=list)
    active: Any = None
    last: Any = None


def _error(message: str, status: int = 400) -> EvoFlowError:
    return EvoFlowError(status, message)


class EvolutionSOPMixin:
    """SOP/budget handlers and helpers attached to EvolutionHandlers."""

    async def requireProjectManager(self, request: Request, project_id: str) -> Response | None:
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        from . import auth_context as ac

        if not ac.auth_required() or await ac.is_platform_admin(request, self.server):
            return None
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        if project is None:
            return gh.json_response({"error": "项目不存在"}, 404)
        user_id = int(getattr(user, "id", 0) or 0)
        owner_id = int(getattr(project, "owner_id", 0) or 0)
        if owner_id == 0 or owner_id == user_id:
            return None
        for member in list(getattr(project, "members", None) or []):
            if int(getattr(member, "user_id", 0) or 0) == user_id and (
                str(getattr(member, "role", "") or "").strip().lower() == "maintainer"
            ):
                return None
        return gh.json_response({"error": "仅项目负责人、维护者或平台管理员可调整 RSI Token 预算"}, 403)

    async def putBudget(self, request: Request) -> Response:
        from hhcortex.domain.models import EvoBudgetConfig

        try:
            req = await decode_body(request)
            project_id = gh.query(request, "projectId", "").strip()
            if project_id == "":
                project_id = str_field(req, "projectId").strip()
            denied = await self.requireProjectManager(request, project_id)
            if denied is not None:
                return denied
            daily = int_field(req, "dailyTokenLimit")
            monthly = int_field(req, "monthlyTokenLimit")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if daily < 0 or monthly < 0:
            return gh.json_response({"error": "Token 预算不能为负数"}, 400)
        if daily > 0 and monthly > 0 and monthly < daily:
            return gh.json_response({"error": "每月 Token 预算不能小于每日 Token 预算"}, 400)
        now = now_utc()
        cfg = EvoBudgetConfig(
            daily_token_limit=daily,
            monthly_token_limit=monthly,
            updated_by=await self.currentUserID(request),
            updated_at=now,
        )
        try:
            await repo_call(self, "projects", ("put_evolution_budget", "PutEvolutionBudget"), project_id, cfg)
        except Exception as exc:
            return gh.respond(exc)
        status = await self.projectBudgetStatus(project_id, now)
        return gh.json_response(status, 200)

    async def projectBudgetStatus(self, project_id: str, now: Any) -> Any:
        from hhcortex.domain.models import EvoBudgetStatus

        if _is_zero(now):
            now = now_utc()
        elif getattr(now, "tzinfo", None) is not None:
            now = now.astimezone(dt.UTC).replace(tzinfo=None)
        status = EvoBudgetStatus()
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        budget = getattr(project, "evolution_budget", None) if project is not None else None
        if budget is not None:
            status.daily_token_limit = max(0, int(getattr(budget, "daily_token_limit", 0) or 0))
            status.monthly_token_limit = max(0, int(getattr(budget, "monthly_token_limit", 0) or 0))
        day_start = dt.datetime(now.year, now.month, now.day)
        month_start = dt.datetime(now.year, now.month, 1)
        try:
            used = await repo_call(
                self,
                "runs",
                ("evolution_replay_tokens_since", "EvolutionReplayTokensSince"),
                project_id,
                day_start,
                default=0,
            )
            status.daily_used_tokens = int(used or 0)
        except Exception:
            pass
        try:
            used = await repo_call(
                self,
                "runs",
                ("evolution_replay_tokens_since", "EvolutionReplayTokensSince"),
                project_id,
                month_start,
                default=0,
            )
            status.monthly_used_tokens = int(used or 0)
        except Exception:
            pass
        if status.daily_token_limit > 0 and status.daily_used_tokens >= status.daily_token_limit:
            status.daily_exceeded = True
            status.exceeded = True
            status.reason = f"项目今日 RSI Token 预算已用尽（{status.daily_used_tokens} / {status.daily_token_limit}）"
        if status.monthly_token_limit > 0 and status.monthly_used_tokens >= status.monthly_token_limit:
            status.monthly_exceeded = True
            status.exceeded = True
            if status.reason == "":
                status.reason = (
                    f"项目本月 RSI Token 预算已用尽（{status.monthly_used_tokens} / {status.monthly_token_limit}）"
                )
        return status

    async def wakeSOP(self, request: Request) -> Response:
        from hhcortex.evolution import NormalizeSOPBatchSize, NormalizeSOPPreferences, WakeSOPPolicy

        try:
            workflow_id = path_param(request, "workflowId").strip()
            req = await decode_optional_body(request)
            project_id = str_field(req, "projectId").strip()
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if project_id == "":
            project_id = gh.query(request, "projectId", "").strip()
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        if workflow_id == "":
            return gh.json_response({"error": "缺少 workflowId"}, 400)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, None)
        if wf is None:
            runs = await self.loadWindowRuns(project_id, EVO_DEFAULT_WINDOW_DAYS, EVO_SOP_WINDOW_LIMIT)
            wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return gh.json_response({"error": "SOP 不存在或不属于当前项目"}, 404)
        cur = copy.deepcopy(
            await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id)
        )
        cur = WakeSOPPolicy(cur)
        cur.project_id = project_id
        cur.workflow_id = wf.id
        cur.preferences = NormalizeSOPPreferences(cur.preferences)
        cur.batch_size = NormalizeSOPBatchSize(cur.batch_size)
        if int(cur.updated_by or 0) <= 0:
            cur.updated_by = await self.currentUserID(request)
        cur.updated_at = now_utc()
        try:
            await repo_call(self, "evolution", ("put_evo_sop_policy", "PutEvoSOPPolicy"), cur)
        except Exception as exc:
            return gh.respond(exc)
        saved = await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id)
        if bool(getattr(saved, "enabled", False)):
            _spawn(self, self.checkSOPBatchAutoTrigger(saved))
        return gh.json_response(saved, 200)

    async def recordSOPProposalOutcome(self, p: Any, gained: bool, reason: str, now: Any) -> None:
        from hhcortex.evolution import ApplySOPProposalOutcome

        wf_id = str(getattr(p, "workflow_id", "") or "").strip()
        finding_id = str(getattr(p, "finding_id", "") or "").strip()
        if wf_id == "" and finding_id != "":
            f = await repo_call(self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None)
            if f is not None and len(getattr(f, "workflow_ids", None) or []) > 0:
                wf_id = str(getattr(f, "workflow_ids", None)[0] or "").strip()
        project_id = str(getattr(p, "project_id", "") or "").strip()
        if wf_id == "" or project_id == "":
            return
        stored = await repo_call(
            self, "evolution", ("evo_sop_policy_stored", "EvoSOPPolicyStored"), project_id, wf_id, default=None
        )
        if stored is None:
            return
        updated = ApplySOPProposalOutcome(copy.deepcopy(stored), gained, reason, now)
        try:
            await repo_call(self, "evolution", ("put_evo_sop_policy", "PutEvoSOPPolicy"), updated)
        except Exception as exc:
            _LOG.warning("evolution sop outcome %s/%s persist: %s", project_id, wf_id, exc)

    async def listSOPs(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        days = self.evoWindowDays(gh.query(request, "days", ""))
        return gh.json_response(await self.buildSOPSummaries(project_id, days), 200)

    async def sopDetail(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        workflow_id = path_param(request, "workflowId").strip()
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        if workflow_id == "":
            return gh.json_response({"error": "缺少 workflowId"}, 400)
        days = self.evoWindowDays(gh.query(request, "days", ""))
        detail = await self.buildSOPDetail(project_id, workflow_id, days)
        if detail is None:
            return gh.json_response({"error": "LOOP 不存在"}, 404)
        return gh.json_response(detail, 200)

    async def putSOPPolicy(self, request: Request) -> Response:
        from hhcortex.evolution import (
            ComputeSOPScoreBaseline,
            IsSOPPolicySleeping,
            NormalizeSOPBatchSize,
            NormalizeSOPPreferences,
            WakeSOPPolicy,
        )

        try:
            workflow_id = path_param(request, "workflowId").strip()
            req = await decode_body(request)
            project_id = str_field(req, "projectId").strip()
            wake = bool(req.get("wake")) if req.get("wake") is not None else False
            enabled_raw = req.get("enabled")
            enabled = None
            if enabled_raw is not None:
                if not isinstance(enabled_raw, bool):
                    raise gh.HTTPError(
                        400,
                        f"json: cannot unmarshal {type(enabled_raw).__name__} into Go struct field .enabled of type bool",
                    )
                enabled = enabled_raw
            prefs_raw = req.get("preferences")
            prefs: list[str] | None = None
            if prefs_raw is not None:
                if not isinstance(prefs_raw, list):
                    raise gh.HTTPError(400, "json: cannot unmarshal preferences into Go struct field .preferences")
                prefs = [str(item) for item in prefs_raw]
            batch_raw = req.get("batchSize")
            batch_size: int | None = None
            if batch_raw is not None:
                batch_size = int_field(req, "batchSize")
            model_raw = req.get("model")
            model: str | None = None
            if model_raw is not None:
                model = str_field(req, "model")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if project_id == "":
            project_id = gh.query(request, "projectId", "").strip()
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        if workflow_id == "":
            return gh.json_response({"error": "缺少 workflowId"}, 400)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, None)
        if wf is None:
            runs = await self.loadWindowRuns(project_id, EVO_DEFAULT_WINDOW_DAYS, EVO_SOP_WINDOW_LIMIT)
            wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return gh.json_response({"error": "LOOP 不存在或不属于当前项目"}, 404)
        cur = copy.deepcopy(
            await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id)
        )
        cur.project_id = project_id
        cur.workflow_id = wf.id
        if wake:
            cur = WakeSOPPolicy(cur)
        if enabled is not None:
            if enabled and IsSOPPolicySleeping(cur, now_utc()):
                cur = WakeSOPPolicy(cur)
            cur.enabled = enabled
        if prefs is not None:
            cur.preferences = NormalizeSOPPreferences(prefs)
        elif not cur.preferences:
            cur.preferences = NormalizeSOPPreferences(None)
        if batch_size is not None:
            cur.batch_size = NormalizeSOPBatchSize(batch_size)
        else:
            cur.batch_size = NormalizeSOPBatchSize(cur.batch_size)
        if model is not None:
            resolved, err = await self.sopPolicyModel(request, model, wf)
            if err is not None:
                return gh.json_response({"error": str(err)}, 400)
            cur.model = resolved
        if cur.score_baseline is None or not bool(getattr(cur.score_baseline, "baseline_ready", False)):
            runs = await self.loadWindowRuns(project_id, EVO_DEFAULT_WINDOW_DAYS, EVO_SOP_WINDOW_LIMIT)
            baseline = ComputeSOPScoreBaseline(filterRunsByWorkflow(runs, wf.id), cur.batch_size)
            if baseline is not None and bool(getattr(baseline, "baseline_ready", False)):
                cur.score_baseline = baseline
        cur.updated_by = await self.currentUserID(request)
        cur.updated_at = now_utc()
        try:
            await repo_call(self, "evolution", ("put_evo_sop_policy", "PutEvoSOPPolicy"), cur)
        except Exception as exc:
            return gh.respond(exc)
        saved = await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id)
        if bool(getattr(saved, "enabled", False)):
            _spawn(self, self.checkSOPBatchAutoTrigger(saved))
        return gh.json_response(saved, 200)

    async def sopPolicyModel(self, request: Request, requested: str, wf: Any) -> tuple[str, BaseException | None]:
        from . import auth_context as ac
        from . import feature_model as fm

        if fm.assistant_model_unspecified(requested):
            return "", None
        try:
            model = fm.normalize_feature_model(requested)
        except Exception as exc:
            return "", exc
        current = await ac.request_user(request, True, self.server)
        if current is None:
            return model, None
        user = await repo_call(
            self, "users", ("user", "User"), int(getattr(current, "id", 0) or 0), default=None
        )
        if user is None:
            return "", _error("账号不可用", 400)
        _, model, err = await self.sopModelCredentials(user, model, wf, True)
        if err is not None:
            return "", err
        engine, mid = fm.assistant_model_engine(model)
        if engine == fm.ASSISTANT_ENGINE_CODEBUDDY and str(getattr(user, "code_buddy_api_key", "") or "") != "":
            from .assistant_models import assistant_models_for_request
            from .assistant_sponsor import assistant_catalog_lists

            catalog = assistant_models_for_request(request, user, mid)
            if not assistant_catalog_lists(catalog, mid):
                return "", _error("所选模型不在当前可用模型列表中，请重新选择", 400)
        return model, None

    async def optimizeSOP(self, request: Request) -> Response:
        from hhcortex.domain.evolution import evo_proposal_open, evo_watch_active
        from hhcortex.locale import request_language

        try:
            workflow_id = path_param(request, "workflowId").strip()
            req = await decode_optional_body(request)
            project_id = str_field(req, "projectId").strip()
            model = str_field(req, "model")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if project_id == "":
            project_id = gh.query(request, "projectId", "").strip()
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        from . import auth_context as ac

        current = await ac.request_user(request, True, self.server)
        if current is None:
            return gh.json_response({"error": "请先登录后再发起优化"}, 401)
        user = await repo_call(
            self, "users", ("user", "User"), int(getattr(current, "id", 0) or 0), default=None
        )
        if user is None:
            return gh.json_response({"error": "账号不可用"}, 401)
        p, queued, created, err = await self.startSOPOptimization(
            request_language(request), project_id, workflow_id, model, user, False
        )
        if err is not None:
            return await respond_evo_error(self, err)
        if queued is not None:
            label = first_non_empty(getattr(queued, "asset_name", ""), getattr(queued, "asset_id", ""))
            msg = f"关联资产「{label}」已有进行中的优化任务，本次优化已加入排队。"
            occ, busy = await repo_call(
                self,
                "evolution",
                ("current_evo_proposal_for_asset", "CurrentEvoProposalForAsset"),
                queued.asset_kind,
                queued.asset_id,
                default=(None, False),
            )
            if busy and occ is not None:
                if str(occ.status) == "released" and evo_watch_active(occ.watch):
                    msg = (
                        f"关联资产「{label}」正处于 v{occ.watch.version} 发布后观察期"
                        f"（{first_non_empty(occ.watch.verdict, '观察中')}），"
                        "本次优化已加入排队，观察期结束后可启动。"
                    )
                elif evo_proposal_open(occ):
                    msg = (
                        f"关联资产「{label}」已有进行中的提案「{first_non_empty(occ.title, occ.id)}」，"
                        "本次优化已加入排队。"
                    )
            payload = sorted_map(
                {"status": queued.status, "queueId": queued.id, "queue": queued, "message": msg}
            )
            return gh.json_response(payload, 202)
        if created:
            return gh.json_response(self.evoProposalView(p, False), 202)
        if str(p.workflow_id or "").strip() != "" and p.workflow_id != workflow_id:
            msg = (
                f"关联资产「{first_non_empty(p.asset_name, p.asset_id)}」正被另一条 LOOP"
                f"（{p.workflow_id}）的进行中提案「{first_non_empty(p.title, p.id)}」占用，"
                "当前 LOOP 暂无法发起新优化。"
            )
            return gh.json_response(
                sorted_map(
                    {"error": msg, "status": "busy", "proposalId": p.id, "workflowId": p.workflow_id}
                ),
                409,
            )
        return gh.json_response(self.evoProposalView(p, False), 200)

    async def maybeSweepSOPBatches(self, now: Any) -> None:
        if _is_zero(now):
            now = now_utc()

        async with self.sop_batch_m:
            last = getattr(self, "sop_batch_at", None)
            due = _is_zero(last) or (now - last).total_seconds() >= EVO_SOP_BATCH_SWEEP_GAP
            if due:
                self.sop_batch_at = now
        if not due:
            return
        await self.sweepSOPBatches(now)

    async def sweepSOPBatches(self, now: Any) -> None:
        if _is_zero(now):
            now = now_utc()
        runs_by_project: dict[str, list[Any]] = {}
        policies = await repo_call(
            self, "evolution", ("all_enabled_evo_sop_policies", "AllEnabledEvoSOPPolicies"), default=None
        )
        for policy in list(policies or []):
            if not bool(getattr(policy, "enabled", False)):
                continue
            project_id = str(getattr(policy, "project_id", "") or "").strip()
            workflow_id = str(getattr(policy, "workflow_id", "") or "").strip()
            if project_id == "" or workflow_id == "":
                continue
            runs = runs_by_project.get(project_id)
            if runs is None:
                runs = await self.loadWindowRuns(project_id, EVO_DEFAULT_WINDOW_DAYS, EVO_SOP_WINDOW_LIMIT)
                runs_by_project[project_id] = runs
            try:
                await self.checkSOPBatchAutoTriggerWithRuns(policy, runs, now)
            except Exception as exc:
                _LOG.warning("evolution sop batch sweep %s/%s: %s", project_id, workflow_id, exc)

    async def checkSOPBatchAutoTrigger(self, policy: Any) -> None:
        if not bool(getattr(policy, "enabled", False)):
            return
        project_id = str(getattr(policy, "project_id", "") or "").strip()
        workflow_id = str(getattr(policy, "workflow_id", "") or "").strip()
        if project_id == "" or workflow_id == "":
            return
        runs = await self.loadWindowRuns(project_id, EVO_DEFAULT_WINDOW_DAYS, EVO_SOP_WINDOW_LIMIT)
        await self.checkSOPBatchAutoTriggerWithRuns(policy, runs, now_utc())

    async def checkSOPBatchAutoTriggerWithRuns(self, policy: Any, runs: list[Any], now: Any) -> None:
        from hhcortex.domain.constants import EvoProposalFailed, EvoSOPStageMonitor
        from hhcortex.evolution import (
            DetermineSOPStage,
            DiagnoseUnsatisfiableAssertions,
            IsSOPPolicySleeping,
            NormalizeSOPBatchSize,
        )

        if not bool(getattr(policy, "enabled", False)):
            return
        project_id = str(getattr(policy, "project_id", "") or "").strip()
        workflow_id = str(getattr(policy, "workflow_id", "") or "").strip()
        if project_id == "" or workflow_id == "":
            return
        if _is_zero(now):
            now = now_utc()
        if IsSOPPolicySleeping(policy, now):
            _LOG.debug(
                "evolution sop auto-batch %s/%s sleeping until %s (%s)",
                project_id,
                workflow_id,
                getattr(policy, "sleeping_until", None),
                getattr(policy, "sleep_reason", ""),
            )
            return
        budget = await self.projectBudgetStatus(project_id, now)
        if bool(getattr(budget, "exceeded", False)):
            _LOG.debug("evolution sop auto-batch %s/%s skipped: %s", project_id, workflow_id, budget.reason)
            return
        policy = copy.deepcopy(policy)
        policy.batch_size = NormalizeSOPBatchSize(int(getattr(policy, "batch_size", 0) or 0))
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return
        sop_runs = filterRunsByWorkflow(runs, wf.id)
        if len(sop_runs) < int(policy.batch_size):
            return
        reason = DiagnoseUnsatisfiableAssertions(list(policy.assertions or []), sop_runs)
        if reason:
            _LOG.debug("evolution sop auto-batch %s/%s skipped: %s", project_id, wf.id, reason)
            return
        asset_keys = await self.collectSOPAssetKeys(wf, sop_runs)
        all_findings = await repo_call(
            self,
            "evolution",
            ("evo_findings", "EvoFindings"),
            project_id,
            ["open", "proposed"],
            default=[],
        )
        findings = self.sopFindings(list(all_findings or []), wf.id, asset_keys)
        proposals = await repo_call(
            self, "evolution", ("evo_proposals", "EvoProposals"), project_id, 200, default=[]
        )
        sop_proposals = await self.filterSOPProposals(
            wf.id, asset_keys, list(all_findings or []), findings, list(proposals or []), len(sop_runs) > 0
        )
        stage, _, last = DetermineSOPStage(sop_proposals)
        if stage != EvoSOPStageMonitor:
            return
        pending = countSOPPendingRuns(sop_runs, sop_proposals, int(policy.batch_size))
        if pending < int(policy.batch_size):
            _LOG.debug(
                "evolution sop auto-batch %s/%s waiting: %d/%d pending runs (total window runs=%d)",
                project_id,
                wf.id,
                pending,
                policy.batch_size,
                len(sop_runs),
            )
            return
        if (
            last is not None
            and str(getattr(last, "status", "") or "") == EvoProposalFailed
            and len(sop_runs) > 0
            and _le(getattr(sop_runs[0], "created_at", None), getattr(last, "updated_at", None))
        ):
            updated_at = getattr(last, "updated_at", None)
            if not _is_zero(updated_at) and (now - updated_at).total_seconds() < EVO_SOP_FAILED_RETRY_COOLDOWN:
                _LOG.debug(
                    "evolution sop auto-batch %s/%s in cooldown after failed proposal %s (%s)",
                    project_id,
                    wf.id,
                    last.id,
                    getattr(last, "error", ""),
                )
                return
        user, resolved_model, ok = await self.resolveSOPActorUser(policy, wf)
        if not ok:
            _LOG.debug(
                "evolution sop auto-batch %s/%s skipped (%d/%d runs): policy owner %d lacks permission or CLI credentials",
                project_id,
                wf.id,
                pending,
                policy.batch_size,
                int(getattr(policy, "updated_by", 0) or 0),
            )
            return
        lang = str(getattr(getattr(sop_runs[0], "execution_context", None), "language", "") or "")
        await self._run_sop_auto_optimization(
            lang or "zh", project_id, wf.id, resolved_model, user, pending, int(policy.batch_size)
        )

    async def _run_sop_auto_optimization(
        self, lang: str, project_id: str, workflow_id: str, model: str, user: Any, pending: int, batch_size: int
    ) -> None:
        _, queued, created, err = await self.startSOPOptimization(
            lang, project_id, workflow_id, model, user, True
        )
        if err is not None:
            _LOG.warning("evolution sop auto-batch %s/%s: %s", project_id, workflow_id, err)
        elif created:
            _LOG.info(
                "evolution sop auto-batch triggered optimization for %s/%s (%d/%d runs)",
                project_id,
                workflow_id,
                pending,
                batch_size,
            )
        elif queued is not None:
            _LOG.info(
                "evolution sop auto-batch %s/%s queued (%s): asset busy", project_id, workflow_id, queued.id
            )

    async def workflowPreferredModel(self, wf: Any) -> str:
        from . import feature_model as fm
        from .assistant_engines import assistant_request_model

        for node in list(getattr(wf, "nodes", None) or []):
            agent_id = str(getattr(node, "agent_id", "") or "").strip()
            if agent_id == "":
                continue
            agent = await repo_call(self, "catalog", ("agent", "Agent"), agent_id, default=None)
            if agent is None:
                continue
            model = str(getattr(agent, "model", "") or "").strip()
            if fm.assistant_model_unspecified(model):
                continue
            executor = first_non_empty(getattr(agent, "executor_id", ""), getattr(node, "executor_id", ""))
            return assistant_request_model(executor, model)
        return ""

    async def sopModelCredentials(
        self, user: Any, requested: str, wf: Any, allow_shared_key: bool
    ) -> tuple[Any, str, BaseException | None]:
        if str(requested or "").strip() != "":
            return await self.sopModelCredentialsFor(user, requested, allow_shared_key)
        inherited = await self.workflowPreferredModel(wf)
        if inherited != "":
            actor, model, err = await self.sopModelCredentialsFor(user, inherited, allow_shared_key)
            if err is None:
                return actor, model, None
        return await self.sopModelCredentialsFor(user, "", allow_shared_key)

    async def sopModelCredentialsFor(
        self, user: Any, requested: str, allow_shared_key: bool
    ) -> tuple[Any, str, BaseException | None]:
        from . import feature_model as fm
        from .assistant_sponsor import err_assistant_sponsored_model

        try:
            model = fm.resolve_feature_model(user, requested)
            return user, model, None
        except Exception as exc:
            err: BaseException = exc
        engine, model_id = fm.assistant_model_engine(requested)
        if (
            not allow_shared_key
            or engine != fm.ASSISTANT_ENGINE_CODEBUDDY
            or str(getattr(user, "code_buddy_api_key", "") or "") != ""
        ):
            return user, "", err
        key, ok = await repo_call(
            self, "users", ("shared_code_buddy_key", "SharedCodeBuddyKey"), default=(None, False)
        )
        if not ok or key is None:
            return user, "", err
        sponsor_id = int(getattr(key, "sponsor_id", 0) or 0)
        if sponsor_id != 0 and sponsor_id == int(getattr(user, "id", 0) or 0):
            return user, "", err
        if fm.code_buddy_is_default_model(model_id):
            model_id = ""
        chosen, allowed = key.model(model_id)
        if not allowed:
            return user, "", _error(err_assistant_sponsored_model(list(key.models or [])), 400)
        actor = copy.deepcopy(user)
        actor.code_buddy_api_key = key.api_key
        actor.code_buddy_base_url = ""
        actor.code_buddy_internet_environment = key.internet_environment
        actor.code_buddy_models = None
        return actor, chosen, None

    async def resolveSOPActorUser(self, policy: Any, wf: Any) -> tuple[Any, str, bool]:
        updated_by = int(getattr(policy, "updated_by", 0) or 0)
        if updated_by <= 0:
            return None, "", False
        user = await repo_call(self, "users", ("user", "User"), updated_by, default=None)
        if user is None:
            return None, "", False
        login_name = str(getattr(user, "login_name", "") or "").strip()
        is_admin = False
        if login_name != "":
            is_admin = bool(
                await repo_call(self, "users", ("is_platform_admin", "IsPlatformAdmin"), login_name, default=False)
            )
        if not is_admin:
            from .project_access import project_member_writes

            store = getattr(self, "store", None)
            if not await project_member_writes(store, str(getattr(policy, "project_id", "") or ""), int(getattr(user, "id", 0) or 0)):
                return None, "", False
        req_model = str(getattr(policy, "model", "") or "").strip()
        if req_model == "":
            project = await repo_call(
                self, "projects", ("project", "Project"), str(getattr(policy, "project_id", "") or ""), default=None
            )
            detection = getattr(project, "sop_detection", None) if project is not None else None
            if detection is not None:
                req_model = str(getattr(detection, "model", "") or "").strip()
        actor, model, err = await self.sopModelCredentials(user, req_model, wf, evoAutoAllowSharedKey())
        return actor, model, err is None

    async def sopActorCredentialError(self, user: Any, policy: Any, wf: Any) -> BaseException | None:
        req_model = str(getattr(policy, "model", "") or "").strip()
        if req_model == "":
            project = await repo_call(
                self, "projects", ("project", "Project"), str(getattr(policy, "project_id", "") or ""), default=None
            )
            detection = getattr(project, "sop_detection", None) if project is not None else None
            if detection is not None:
                req_model = str(getattr(detection, "model", "") or "").strip()
        _, _, err = await self.sopModelCredentials(user, req_model, wf, evoAutoAllowSharedKey())
        return err

    async def startSOPOptimization(
        self,
        lang: str,
        project_id: str,
        workflow_id: str,
        requested_model: str,
        user: Any,
        is_auto: bool,
    ) -> tuple[Any, Any, bool, BaseException | None]:
        from hhcortex.domain.constants import (
            EvoAssetAgent,
            EvoFindingOpen,
            EvoLevelPropose,
            EvoProposalDrafting,
            EvoProposalReleased,
        )
        from hhcortex.domain.evolution import content_hash, evo_watch_active
        from hhcortex.domain.models import EvoProposal
        from hhcortex.evolution import (
            BuildSOPPreferenceFinding,
            IsSOPPolicySleeping,
            NormalizeSOPBatchSize,
            NormalizeSOPPreferences,
            SignalSOPPreference,
            SOPPreferencePriorityText,
            SOPPreferencePromptGuidance,
            SummarizeSOPRuns,
            WakeSOPPolicy,
        )
        from hhcortex.evolution.sop_metrics import NodeTokens
        from hhcortex.locale import text as locale_text

        runs = await self.loadWindowRuns(project_id, EVO_DEFAULT_WINDOW_DAYS, EVO_SOP_WINDOW_LIMIT)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return EvoProposal(), None, False, _error("LOOP 不存在", 404)
        now = now_utc()
        policy = copy.deepcopy(
            await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, workflow_id)
        )
        if not bool(getattr(policy, "enabled", False)):
            return EvoProposal(), None, False, evoConflict("该 LOOP 已关闭自动进化，请先开启进化开关")
        if is_auto:
            if IsSOPPolicySleeping(policy, now):
                return (
                    EvoProposal(),
                    None,
                    False,
                    evoConflict(first_non_empty(getattr(policy, "sleep_reason", ""), "该 SOP 处于休眠状态")),
                )
            budget = await self.projectBudgetStatus(project_id, now)
            if bool(getattr(budget, "exceeded", False)):
                return EvoProposal(), None, False, evoConflict(str(budget.reason or ""))
        elif IsSOPPolicySleeping(policy, now):
            policy = WakeSOPPolicy(policy)
            if int(getattr(policy, "updated_by", 0) or 0) <= 0:
                policy.updated_by = int(getattr(user, "id", 0) or 0)
            policy.updated_at = now
            try:
                await repo_call(self, "evolution", ("put_evo_sop_policy", "PutEvoSOPPolicy"), policy)
            except Exception:
                pass
        policy.preferences = NormalizeSOPPreferences(policy.preferences)
        policy.batch_size = NormalizeSOPBatchSize(int(getattr(policy, "batch_size", 0) or 0))

        model = str(requested_model or "").strip()
        if model == "":
            model = str(getattr(policy, "model", "") or "").strip()
        if model == "":
            project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
            detection = getattr(project, "sop_detection", None) if project is not None else None
            if detection is not None:
                model = str(getattr(detection, "model", "") or "").strip()
        resolved_user, resolved_model, err = await self.sopModelCredentials(
            user, model, wf, (not is_auto) or evoAutoAllowSharedKey()
        )
        if err is not None:
            return EvoProposal(), None, False, _error(str(err), 400)
        user = resolved_user

        sop_runs = filterRunsByWorkflow(runs, workflow_id)
        batch_runs = sop_runs
        batch_size = int(getattr(policy, "batch_size", 0) or 0)
        if len(batch_runs) > batch_size:
            batch_runs = batch_runs[:batch_size]
        evals, _detections = await self.loadSOPRunEvals(batch_runs)
        batch_metrics = SummarizeSOPRuns(batch_runs, evals)
        asset_set = await self.collectSOPAssetKeys(wf, sop_runs)
        all_findings = await repo_call(
            self, "evolution", ("evo_findings", "EvoFindings"), project_id, [EvoFindingOpen], default=[]
        )
        findings = self.sopFindings(list(all_findings or []), workflow_id, asset_set)

        target_asset: EvoAsset | None = None
        target_node_id = ""
        target_finding: Any = None

        for f in findings:
            asset = await self.loadAsset(str(f.asset_kind or ""), str(f.asset_id or ""))
            if asset is None or private_evolution_asset(asset, project_id) is not None:
                continue
            level = await repo_call(self, "evolution", ("evo_level", "EvoLevel"), asset.kind, asset.id, default=0)
            if int(level or 0) < EvoLevelPropose:
                continue
            target_asset = asset
            target_finding = f
            for node in list(getattr(wf, "nodes", None) or []):
                if asset.kind == EvoAssetAgent and str(getattr(node, "agent_id", "") or "") == asset.id:
                    target_node_id = str(getattr(node, "id", "") or "")
                    break
            break

        if target_asset is None or target_asset.id == "":
            prefs = list(getattr(policy, "preferences", None) or [])

            def better(a: dict[str, Any], b: dict[str, Any]) -> bool:
                for pref in prefs:
                    if pref == "tokens" and a["tokens"] != b["tokens"]:
                        return a["tokens"] > b["tokens"]
                    if pref == "tools" and a["tools"] != b["tools"]:
                        return a["tools"] > b["tools"]
                    if pref == "duration" and a["duration_ms"] != b["duration_ms"]:
                        return a["duration_ms"] > b["duration_ms"]
                    if pref == "clean" and a["unclean"] != b["unclean"]:
                        return a["unclean"] > b["unclean"]
                if a["tokens"] != b["tokens"]:
                    return a["tokens"] > b["tokens"]
                return a["tools"] > b["tools"]

            best: dict[str, Any] | None = None
            for node in list(getattr(wf, "nodes", None) or []):
                agent_id = str(getattr(node, "agent_id", "") or "")
                if agent_id == "":
                    continue
                asset = await self.loadAsset(EvoAssetAgent, agent_id)
                if asset is None or private_evolution_asset(asset, project_id) is not None:
                    continue
                level = await repo_call(
                    self, "evolution", ("evo_level", "EvoLevel"), asset.kind, asset.id, default=0
                )
                if int(level or 0) < EvoLevelPropose:
                    continue
                node_id = str(getattr(node, "id", "") or "")
                cur = {"asset": asset, "node_id": node_id, "tokens": 0, "tools": 0, "duration_ms": 0, "unclean": 0}
                for r in batch_runs:
                    nodes = getattr(r, "nodes", None) or {}
                    nr = nodes.get(node_id) if hasattr(nodes, "get") else None
                    if nr is None:
                        continue
                    cur["tokens"] += int(NodeTokens(nr))
                    cur["tools"] += int(getattr(nr, "tool_calls", 0) or 0)
                    started = getattr(nr, "started_at", None)
                    finished = getattr(nr, "finished_at", None)
                    if not _is_zero(started) and not _is_zero(finished) and _gt(finished, started):
                        cur["duration_ms"] += int((finished - started).total_seconds() * 1000)
                    if (
                        str(getattr(nr, "status", "") or "") != "succeeded"
                        or int(getattr(nr, "rework_count", 0) or 0) > 0
                        or int(getattr(nr, "attempt", 0) or 0) > 1
                    ):
                        cur["unclean"] += (
                            1
                            + int(getattr(nr, "rework_count", 0) or 0)
                            + max(0, int(getattr(nr, "attempt", 0) or 0) - 1)
                        )
                if best is None or better(cur, best):
                    best = dict(cur)
            if best is not None:
                target_asset = best["asset"]
                target_node_id = best["node_id"]
                found_finding, found = await self.findingForAsset(lang, project_id, target_asset)
                if found and found_finding is not None and findingMatchesWorkflow(found_finding, wf.id):
                    target_finding = found_finding

        if target_asset is None or target_asset.id == "":
            return (
                EvoProposal(),
                None,
                False,
                evoConflict("当前 LOOP 暂无可自动优化的私有角色（共享/平台角色请先复制为项目私有角色）"),
            )

        if target_finding is None or str(getattr(target_finding, "id", "") or "") == "":
            if len(batch_runs) == 0:
                return (
                    EvoProposal(),
                    None,
                    False,
                    evoConflict("当前 LOOP 尚无已完成的业务运行样本，至少完成 1 次运行后再优化"),
                )
            f = BuildSOPPreferenceFinding(
                lang,
                project_id,
                wf,
                target_asset.kind,
                target_asset.id,
                target_asset.name,
                target_node_id,
                policy,
                batch_runs,
                batch_metrics,
            )
            f.id = "evf-" + random_id()
            try:
                await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), f)
            except Exception as exc:
                return EvoProposal(), None, False, exc
            target_finding = f
        elif len(batch_runs) > 0:
            pref_finding = BuildSOPPreferenceFinding(
                lang,
                project_id,
                wf,
                target_asset.kind,
                target_asset.id,
                target_asset.name,
                target_node_id,
                policy,
                batch_runs,
                batch_metrics,
            )
            priority_text = SOPPreferencePriorityText(lang, policy.preferences)
            guidance = SOPPreferencePromptGuidance(lang, policy.preferences)
            pref_note = locale_text(
                lang,
                "【LOOP 优化优先级：%s】近 %d 次运行平均 Token %d、平均工具调用 %.1f 次、"
                "平均耗时 %.1fs、一次成功率 %.0f%%。%s",
                "LOOP optimization priorities: %s. Across %d recent runs, average tokens: %d, "
                "tool calls: %.1f, duration: %.1fs, first-pass success: %.0f%%. %s",
            ) % (
                priority_text,
                int(batch_metrics.runs),
                int(batch_metrics.avg_tokens),
                float(batch_metrics.avg_tools),
                float(batch_metrics.avg_duration),
                float(batch_metrics.clean_rate) * 100.0,
                guidance,
            )
            if not hasSOPPreferenceNote(str(getattr(target_finding, "summary", "") or "")):
                summary = str(getattr(target_finding, "summary", "") or "")
                target_finding.summary = pref_note + "\n" + summary if summary != "" else pref_note
            seen_sample = {str(item) for item in list(getattr(target_finding, "sample_run_ids", None) or [])}
            sample_ids = list(getattr(target_finding, "sample_run_ids", None) or [])
            for sample_id in list(getattr(pref_finding, "sample_run_ids", None) or []):
                if sample_id not in seen_sample and len(sample_ids) < 8:
                    seen_sample.add(sample_id)
                    sample_ids.append(sample_id)
            target_finding.sample_run_ids = sample_ids
            seen_pref_sig = set()
            for sig in list(getattr(target_finding, "signals", None) or []):
                if str(getattr(sig, "kind", "") or "") == SignalSOPPreference:
                    seen_pref_sig.add(str(getattr(sig, "run_id", "") or ""))
            signals = list(getattr(target_finding, "signals", None) or [])
            for sig in list(getattr(pref_finding, "signals", None) or []):
                if str(getattr(sig, "kind", "") or "") == SignalSOPPreference:
                    run_id = str(getattr(sig, "run_id", "") or "")
                    if run_id not in seen_pref_sig:
                        seen_pref_sig.add(run_id)
                        signals.append(sig)
            target_finding.signals = signals
            try:
                await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), target_finding)
            except Exception:
                pass

        occ, busy = await repo_call(
            self,
            "evolution",
            ("current_evo_proposal_for_asset", "CurrentEvoProposalForAsset"),
            target_asset.kind,
            target_asset.id,
            default=(None, False),
        )
        if busy and occ is not None and str(occ.status) == EvoProposalReleased and evo_watch_active(occ.watch):
            await self.sweepWatch(occ, now)

        p = EvoProposal(
            id="evp-" + random_id(),
            project_id=project_id,
            finding_id=str(getattr(target_finding, "id", "") or ""),
            asset_kind=target_asset.kind,
            asset_id=target_asset.id,
            asset_name=target_asset.name,
            workflow_id=wf.id,
            preferences=list(policy.preferences or []),
            title=locale_text(
                lang,
                "正在根据偏好生成 LOOP 优化提案…",
                "Generating a LOOP optimization proposal from the selected priorities…",
            ),
            language=str(lang),
            base_content=target_asset.content,
            base_hash=content_hash(target_asset.content),
            status=EvoProposalDrafting,
            model=resolved_model,
            created_by=int(getattr(user, "id", 0) or 0),
        )
        try:
            p, queued, created = await repo_call(
                self,
                "evolution",
                ("submit_evo_proposal", "SubmitEvoProposal"),
                p,
                "evq-" + random_id(),
                "",
                default=(p, None, False),
            )
        except Exception as exc:
            return EvoProposal(), None, False, exc
        if queued is not None:
            try:
                _, busy_now = await repo_call(
                    self,
                    "evolution",
                    ("current_evo_proposal_for_asset", "CurrentEvoProposalForAsset"),
                    p.asset_kind,
                    p.asset_id,
                    default=(None, False),
                )
                if not busy_now:
                    promoted, promoted_queue, promoted_created = await repo_call(
                        self,
                        "evolution",
                        ("submit_evo_proposal", "SubmitEvoProposal"),
                        p,
                        "",
                        queued.id,
                        default=(p, queued, False),
                    )
                    p, queued, created = promoted, promoted_queue, promoted_created
            except Exception:
                pass
        if queued is not None:
            return p, queued, False, None
        if created:
            self.launchProposalJob(p, target_finding, user)
            return p, None, True, None
        return p, None, False, None

    async def loadSOPRunEvals(self, runs: list[Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        evals: dict[str, Any] = {}
        ids: list[str] = []
        for run in runs:
            run_id = str(getattr(run, "id", "") or "")
            ids.append(run_id)
            rec = await repo_call(self, "runs", ("latest_run_eval", "LatestRunEval"), run_id, default=None)
            if rec is not None and str(getattr(rec, "status", "") or "") == "succeeded":
                evals[run_id] = rec
        detections = await repo_call(
            self, "runs", ("sop_detection_evaluations", "SOPDetectionEvaluations"), ids, default=None
        )
        if not isinstance(detections, dict):
            detections = {}
        return evals, detections

    async def collectSOPAssetKeys(self, wf: Any, runs: list[Any]) -> dict[str, bool]:
        keys: dict[str, bool] = {}

        async def add_agent(agent_id: str) -> None:
            agent_id = str(agent_id or "").strip()
            if agent_id == "":
                return
            keys["agent:" + agent_id] = True
            agent = await repo_call(self, "catalog", ("agent", "Agent"), agent_id, default=None)
            if agent is not None:
                for rule_id in list(getattr(agent, "rules", None) or []):
                    rule_id = str(rule_id or "").strip()
                    if rule_id != "":
                        keys["rule:" + rule_id] = True

        for node in list(getattr(wf, "nodes", None) or []):
            await add_agent(getattr(node, "agent_id", ""))
        for run in runs:
            snapshot = getattr(run, "workflow_snapshot", None)
            for node in list(getattr(snapshot, "nodes", None) or []):
                await add_agent(getattr(node, "agent_id", ""))
        return keys

    def sopFindings(self, all_findings: list[Any], workflow_id: str, asset_keys: dict[str, bool]) -> list[Any]:
        out: list[Any] = []
        for f in all_findings:
            workflow_ids = list(getattr(f, "workflow_ids", None) or [])
            if workflow_ids:
                if any(str(wid or "") == workflow_id for wid in workflow_ids):
                    out.append(f)
                continue
            if asset_keys.get(f"{f.asset_kind}:{f.asset_id}"):
                out.append(f)
        return out

    async def filterSOPProposals(
        self,
        workflow_id: str,
        asset_keys: dict[str, bool],
        all_findings: list[Any],
        sop_findings: list[Any],
        all_proposals: list[Any],
        has_sop_runs: bool,
    ) -> list[Any]:
        finding_id_set = {str(getattr(f, "id", "") or "") for f in sop_findings}
        finding_by_id = {str(getattr(f, "id", "") or ""): f for f in all_findings}
        out: list[Any] = []
        for p in all_proposals:
            wid = str(getattr(p, "workflow_id", "") or "").strip()
            if wid != "":
                if wid == workflow_id:
                    out.append(p)
                continue
            finding_id = str(getattr(p, "finding_id", "") or "")
            if finding_id != "":
                if finding_id in finding_id_set:
                    out.append(p)
                    continue
                f = finding_by_id.get(finding_id)
                if f is not None:
                    if len(getattr(f, "workflow_ids", None) or []) > 0:
                        continue
                else:
                    f = await repo_call(
                        self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None
                    )
                    if f is not None and len(getattr(f, "workflow_ids", None) or []) > 0:
                        matched = any(str(wid2 or "") == workflow_id for wid2 in f.workflow_ids)
                        if matched:
                            out.append(p)
                        continue
            if has_sop_runs and asset_keys.get(f"{p.asset_kind}:{p.asset_id}"):
                out.append(p)
        return out

    async def latestSOPExternalEdit(self, asset_keys: dict[str, bool]) -> Any:
        from hhcortex.domain.models import EvoSOPExternalEdit

        best: Any = None
        for key in sorted(asset_keys):
            parts = key.split(":", 1)
            if len(parts) != 2:
                continue
            kind, asset_id = parts[0], parts[1]
            latest = await repo_call(
                self, "evolution", ("latest_asset_version", "LatestAssetVersion"), kind, asset_id, default=None
            )
            if latest is None or str(getattr(latest, "source", "") or "") not in ("chatbot", "manual"):
                continue
            if best is None or _gt(getattr(latest, "created_at", None), getattr(best, "created_at", None)):
                name = asset_id
                asset = await self.loadAsset(kind, asset_id)
                if asset is not None and asset.name != "":
                    name = asset.name
                best = EvoSOPExternalEdit(
                    asset_kind=kind,
                    asset_id=asset_id,
                    asset_name=name,
                    version=int(getattr(latest, "version", 0) or 0),
                    source=str(getattr(latest, "source", "") or ""),
                    note=str(getattr(latest, "note", "") or ""),
                    created_at=getattr(latest, "created_at", None),
                )
        return best

    async def collectSOPAssets(self, project_id: str, wf: Any, sop_runs: list[Any]) -> list[Any]:
        from hhcortex.domain.evolution import content_hash
        from hhcortex.domain.models import EvoSOPAssetRef

        seen: dict[str, bool] = {}
        out: list[Any] = []

        async def add(kind: str, asset_id: str) -> None:
            asset_id = str(asset_id or "").strip()
            if asset_id == "":
                return
            key = kind + ":" + asset_id
            if seen.get(key):
                return
            seen[key] = True
            asset = await self.loadAsset(kind, asset_id)
            if asset is None:
                return
            versions = await repo_call(
                self, "evolution", ("asset_versions", "AssetVersions"), kind, asset_id, default=[]
            )
            versions = list(versions or [])
            live_hash = content_hash(asset.content)
            cur_ver = 0
            for v in versions:
                if str(getattr(v, "hash", "") or "") == live_hash:
                    cur_ver = int(getattr(v, "version", 0) or 0)
                    break
            if cur_ver == 0 and versions:
                cur_ver = int(getattr(versions[0], "version", 0) or 0)
            name = str(asset.name or "").strip()
            if name == "":
                name = asset.id
            out.append(
                EvoSOPAssetRef(
                    kind=kind,
                    id=asset_id,
                    name=name,
                    current_version=cur_ver,
                    version_count=len(versions),
                    read_only=private_evolution_asset(asset, project_id) is not None,
                )
            )

        for node in list(getattr(wf, "nodes", None) or []):
            agent_id = str(getattr(node, "agent_id", "") or "").strip()
            if agent_id == "":
                continue
            await add("agent", agent_id)
            agent = await repo_call(self, "catalog", ("agent", "Agent"), agent_id, default=None)
            if agent is not None:
                for rule_id in list(getattr(agent, "rules", None) or []):
                    await add("rule", rule_id)
        for r in sop_runs:
            snapshot = getattr(r, "workflow_snapshot", None)
            for node in list(getattr(snapshot, "nodes", None) or []):
                agent_id = str(getattr(node, "agent_id", "") or "").strip()
                if agent_id == "":
                    continue
                await add("agent", agent_id)
        out.sort(key=lambda item: (1 if item.read_only else 0, -int(item.version_count or 0)))
        return out

    async def collectSOPExternalEdits(self, wf: Any, sop_runs: list[Any]) -> list[Any]:
        from hhcortex.domain.models import EvoSOPExternalEdit
        from hhcortex.evolution import BuildAssetDiffFile

        asset_keys = await self.collectSOPAssetKeys(wf, sop_runs)
        out: list[Any] = []
        for key in sorted(asset_keys):
            parts = key.split(":", 1)
            if len(parts) != 2:
                continue
            kind, asset_id = parts[0], parts[1]
            asset = await self.loadAsset(kind, asset_id)
            if asset is None:
                continue
            versions = list(
                await repo_call(self, "evolution", ("asset_versions", "AssetVersions"), kind, asset_id, default=[])
                or []
            )
            if len(versions) < 2:
                continue
            asc = sorted(versions, key=lambda v: int(getattr(v, "version", 0) or 0))
            for idx in range(1, len(asc)):
                cur = asc[idx]
                if str(getattr(cur, "source", "") or "") not in ("chatbot", "manual", "rollback"):
                    continue
                diff = BuildAssetDiffFile(
                    kind,
                    asset_id,
                    asset.name,
                    str(getattr(asc[idx - 1], "content", "") or ""),
                    str(getattr(cur, "content", "") or ""),
                )
                if diff is None:
                    continue
                out.append(
                    EvoSOPExternalEdit(
                        id=f"{kind}:{asset_id}:v{int(getattr(cur, 'version', 0) or 0)}",
                        asset_kind=kind,
                        asset_id=asset_id,
                        asset_name=asset.name,
                        version=int(getattr(cur, "version", 0) or 0),
                        source=str(getattr(cur, "source", "") or ""),
                        note=str(getattr(cur, "note", "") or ""),
                        created_at=getattr(cur, "created_at", None),
                        diff=diff,
                    )
                )
        out.sort(key=lambda item: item.created_at or dt.datetime.min, reverse=True)
        return out[:10]

    async def computeSOPSummary(
        self,
        project_id: str,
        wf: Any,
        policy: Any,
        project_model: str,
        budget: Any,
        all_runs: list[Any],
        evals: dict[str, Any],
        detections: dict[str, Any],
        all_signals: list[Any],
        all_findings: list[Any],
        all_proposals: list[Any],
    ) -> tuple[Any, _SOPSummaryContext]:
        from hhcortex.domain.constants import (
            EvoFindingOpen,
            EvoProposalFailed,
            EvoSOPStageMonitor,
            EvoSOPStageSleeping,
        )
        from hhcortex.domain.evolution import trim_evo_text
        from hhcortex.domain.models import EvoSOPSummary
        from hhcortex.evolution import (
            ActiveSOPAssertions,
            DetermineSOPStage,
            EffectiveSOPScoreBaseline,
            FormatSOPVersion,
            IsSOPPolicySleeping,
            LastRunSummaryNote,
            NormalizeSOPBatchSize,
            NormalizeSOPPreferences,
            SummarizeSOPRunsWithScorer,
        )
        from hhcortex.evolution.sop_metrics import SOPNoGainSleepThreshold

        policy = copy.deepcopy(policy)
        policy.preferences = NormalizeSOPPreferences(policy.preferences)
        policy.batch_size = NormalizeSOPBatchSize(int(getattr(policy, "batch_size", 0) or 0))

        sop_runs = filterRunsByWorkflow(all_runs, wf.id)
        run_id_set = {str(getattr(r, "id", "") or "") for r in sop_runs}
        sop_signals = [s for s in all_signals if str(getattr(s, "run_id", "") or "") in run_id_set]

        asset_keys = await self.collectSOPAssetKeys(wf, sop_runs)
        sop_findings = self.sopFindings(all_findings, wf.id, asset_keys)
        open_findings = sum(1 for f in sop_findings if str(getattr(f, "status", "") or "") == EvoFindingOpen)

        sop_proposals = await self.filterSOPProposals(
            wf.id, asset_keys, all_findings, sop_findings, all_proposals, len(sop_runs) > 0
        )
        stage, active, last = DetermineSOPStage(sop_proposals)
        now = now_utc()
        sleeping = IsSOPPolicySleeping(policy, now)
        if stage == EvoSOPStageMonitor and sleeping:
            stage = EvoSOPStageSleeping

        batch_slice = sop_runs
        batch_size = int(policy.batch_size)
        if len(batch_slice) > batch_size:
            batch_slice = batch_slice[:batch_size]
        baseline = EffectiveSOPScoreBaseline(policy, sop_runs)
        latest_metrics = SummarizeSOPRunsWithScorer(batch_slice, baseline, policy.assertions)
        active_assertions = ActiveSOPAssertions(policy.assertions)
        assertion_count = len(active_assertions)

        last_run = sop_runs[0] if sop_runs else None
        last_detection = detections.get(str(getattr(last_run, "id", "") or "")) if last_run is not None else None

        pending_runs = countSOPPendingRuns(sop_runs, sop_proposals, batch_size)
        auto_block_reason = ""
        if stage == EvoSOPStageMonitor and bool(policy.enabled) and pending_runs >= batch_size:
            auto_block_reason = await self.diagnoseSOPAutoBlockReason(
                project_id, wf, policy, budget, sop_runs, last, now
            )

        model = str(policy.model or "").strip()
        if model == "":
            model = project_model
        active_id = str(getattr(active, "id", "") or "") if active is not None else ""

        last_note = LastRunSummaryNote(last_run, sop_signals, last_detection)
        if stage == EvoSOPStageSleeping:
            sleeping_until = getattr(policy, "sleeping_until", None)
            until_text = sleeping_until.strftime("%m-%d %H:%M UTC") if not _is_zero(sleeping_until) else ""
            last_note = (
                f"休眠中（连续 {max(int(getattr(policy, 'consecutive_no_gain', 0) or 0), SOPNoGainSleepThreshold)} "
                f"次无收益，预计 {until_text} 恢复）"
            )
        elif (
            stage == EvoSOPStageMonitor
            and last is not None
            and str(getattr(last, "status", "") or "") == EvoProposalFailed
        ):
            if last_run is None or _le(
                getattr(last_run, "created_at", None), getattr(last, "updated_at", None)
            ):
                reason = str(getattr(last, "error", "") or "").strip()
                if reason == "":
                    reason = "优化生成或回放未通过"
                last_note = "上次优化失败 · " + trim_evo_text(reason, 56)
        if stage != EvoSOPStageSleeping:
            latest_edit = await self.latestSOPExternalEdit(asset_keys)
            if latest_edit is not None and (
                last_run is None or _gt(getattr(latest_edit, "created_at", None), getattr(last_run, "created_at", None))
            ):
                src = "Chatbot 已调整" if str(getattr(latest_edit, "source", "") or "") == "chatbot" else "手动修改"
                name = str(getattr(latest_edit, "asset_name", "") or "")
                if name == "":
                    name = str(getattr(latest_edit, "asset_id", "") or "")
                last_note = f"{src}「{name}」 · 等待新运行验证"

        summary = EvoSOPSummary(
            workflow_id=wf.id,
            workflow_name=wf.name,
            description=wf.description,
            current_version=FormatSOPVersion(int(getattr(wf, "version", 0) or 0)),
            enabled=bool(policy.enabled),
            preferences=list(policy.preferences or []),
            batch_size=batch_size,
            model=model,
            stage=stage,
            pending_runs=pending_runs,
            consecutive_no_gain=int(getattr(policy, "consecutive_no_gain", 0) or 0),
            sleep_stage=int(getattr(policy, "sleep_stage", 0) or 0),
            sleeping_until=getattr(policy, "sleeping_until", None),
            sleep_reason=str(getattr(policy, "sleep_reason", "") or ""),
            auto_block_reason=auto_block_reason,
            last_run_note=last_note,
            latest_metrics=latest_metrics,
            assertion_count=assertion_count,
            auto_release_allowed=assertion_count > 0,
            score_baseline=baseline,
            active_proposal_id=active_id,
            open_findings=open_findings,
        )
        if summary.workflow_name == "":
            summary.workflow_name = wf.id
        return summary, _SOPSummaryContext(
            sop_runs=sop_runs,
            sop_signals=sop_signals,
            sop_findings=sop_findings,
            sop_proposals=sop_proposals,
            active=active,
            last=last,
        )

    async def diagnoseSOPAutoBlockReason(
        self,
        project_id: str,
        wf: Any,
        policy: Any,
        budget: Any,
        sop_runs: list[Any],
        last: Any,
        now: Any,
    ) -> str:
        from hhcortex.domain.constants import (
            EvoProposalFailed,
            EvoProposalReleased,
            EvoWatchDegraded,
            EvoWatchWatching,
        )
        from hhcortex.domain.evolution import evo_proposal_open, evo_watch_active
        from hhcortex.evolution import DiagnoseUnsatisfiableAssertions, JudgeWatchWithHealthyRuns

        if bool(getattr(budget, "exceeded", False)):
            return str(getattr(budget, "reason", "") or "")
        reason = DiagnoseUnsatisfiableAssertions(list(policy.assertions or []), sop_runs)
        if reason:
            return reason
        if (
            last is not None
            and str(getattr(last, "status", "") or "") == EvoProposalFailed
            and len(sop_runs) > 0
            and _le(getattr(sop_runs[0], "created_at", None), getattr(last, "updated_at", None))
        ):
            remain = EVO_SOP_FAILED_RETRY_COOLDOWN - (now - last.updated_at).total_seconds()
            if remain > 0:
                return (
                    f"上次优化刚失败，冷却中（约 {max(1, int(remain / 60) + 1)} 分钟后自动重试），"
                    "也可点击右侧按钮立即重试"
                )
        if int(getattr(policy, "updated_by", 0) or 0) <= 0:
            return "自动进化策略未绑定执行账号，请重新保存一次策略或关闭再开启开关"
        user = await repo_call(
            self,
            "users",
            ("user", "User"),
            int(getattr(policy, "updated_by", 0) or 0),
            default=None,
        )
        if user is None:
            return "开启自动进化的账号不可用，请重新保存一次策略"
        login_name = str(getattr(user, "login_name", "") or "").strip()
        is_admin = False
        if login_name != "":
            is_admin = bool(
                await repo_call(self, "users", ("is_platform_admin", "IsPlatformAdmin"), login_name, default=False)
            )
        if not is_admin:
            from .project_access import project_member_writes

            store = getattr(self, "store", None)
            if not await project_member_writes(store, project_id, int(getattr(user, "id", 0) or 0)):
                return "开启自动进化的账号已失去项目写权限，请由具备写权限的成员重新保存策略"
        cred_err = await self.sopActorCredentialError(user, policy, wf)
        if cred_err is not None:
            from .feature_model import FEATURE_CREDENTIALS_ERROR

            if str(cred_err) == FEATURE_CREDENTIALS_ERROR:
                if not evoAutoAllowSharedKey():
                    key, found = await repo_call(
                        self, "users", ("shared_code_buddy_key", "SharedCodeBuddyKey"), default=(None, False)
                    )
                    if found and key is not None and str(getattr(key, "api_key", "") or "").strip() != "":
                        return (
                            "策略配置人未配置个人模型 Key（后台自动任务默认不使用平台共享 Key）；"
                            "请配置个人 Key 后自动生效，或点击右侧按钮手动发起"
                        )
                return (
                    "策略配置人尚未配置可用的 AI 模型凭据（CodeBuddy / Codex / Claude 等），"
                    "请先在个人配置中填写后再开启自动优化"
                )
            return "策略配置人的模型不可用：" + str(cred_err).rstrip("。") + "。可在进化策略里改选已配置凭据的模型"
        private_assets: list[EvoAsset] = []
        for node in list(getattr(wf, "nodes", None) or []):
            agent_id = str(getattr(node, "agent_id", "") or "").strip()
            if agent_id == "":
                continue
            asset = await self.loadAsset("agent", agent_id)
            if asset is None or private_evolution_asset(asset, project_id) is not None:
                continue
            level = await repo_call(self, "evolution", ("evo_level", "EvoLevel"), asset.kind, asset.id, default=0)
            if int(level or 0) < 2:
                continue
            private_assets.append(asset)
        if not private_assets:
            return (
                "当前 LOOP 暂无可自动优化的项目私有角色"
                "（共享/平台角色请先复制为项目私有角色，且角色自治级别需 ≥ L2）"
            )
        for asset in private_assets:
            occ, busy = await repo_call(
                self,
                "evolution",
                ("current_evo_proposal_for_asset", "CurrentEvoProposalForAsset"),
                asset.kind,
                asset.id,
                default=(None, False),
            )
            if busy and occ is not None:
                if str(occ.status) == EvoProposalReleased and evo_watch_active(occ.watch):
                    w = copy.deepcopy(occ.watch)
                    pins = await repo_call(
                        self,
                        "evolution",
                        ("asset_pins_between", "AssetPinsBetween"),
                        asset.kind,
                        asset.id,
                        w.started_at,
                        None,
                        200,
                        default=[],
                    )
                    w.current = await self.armStats(project_id, list(pins or []), w.hash, asset, 0)
                    healthy = await self.proposalSOPWatchHealthyRuns(occ)
                    started = getattr(w, "started_at", None)
                    age = (now - started) if not _is_zero(started) else dt.timedelta(0)
                    st, verdict = JudgeWatchWithHealthyRuns(str(getattr(occ, "language", "") or ""), w, age, healthy)
                    if st in (EvoWatchWatching, EvoWatchDegraded):
                        return (
                            f"关联角色「{first_non_empty(asset.name, asset.id)}」正处于 v{int(w.version)} "
                            f"发布后观察期（{first_non_empty(verdict, '观察中')}），观察结束后可开启下一轮"
                        )
                    continue
                if evo_proposal_open(occ):
                    return (
                        f"关联角色「{first_non_empty(asset.name, asset.id)}」正被进行中的提案"
                        f"「{first_non_empty(occ.title, occ.id)}」占用，该提案结束后再检查触发条件"
                    )
        return ""

    async def buildSOPGrayRounds(
        self,
        project_id: str,
        wf: Any,
        proposals: list[Any],
        baseline: Any,
        assertions: list[Any],
    ) -> list[Any]:
        from hhcortex.domain.constants import EvoProposalCanary, EvoProposalReleased, EvoProposalRolledBack
        from hhcortex.domain.evolution import content_hash, is_evolution_replay
        from hhcortex.domain.models import EvoSOPGrayRound, EvoSOPGrayRunEvent
        from hhcortex.evolution import (
            FormatSOPVersion,
            RunDurationMs,
            RunScore,
            RunTokens,
            RunToolCalls,
            ScoreRunProcess,
            SummarizeSOPRunsWithScorer,
        )

        canary_props = [p for p in proposals if getattr(p, "canary", None) is not None]
        if not canary_props:
            return []
        canary_props.sort(key=lambda p: (p.canary.started_at or dt.datetime.min))
        if len(canary_props) > 6:
            canary_props = canary_props[len(canary_props) - 6 :]

        rounds: list[Any] = []
        for cache_p in canary_props:
            p = cache_p
            full = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
            if full is not None:
                p = full
            if getattr(p, "canary", None) is None:
                continue
            end = getattr(p.canary, "ended_at", None)
            if _is_zero(end) and str(p.status) == EvoProposalReleased and not _is_zero(getattr(p, "decided_at", None)):
                end = p.decided_at
            pins = await repo_call(
                self,
                "evolution",
                ("asset_pins_between", "AssetPinsBetween"),
                p.asset_kind,
                p.asset_id,
                p.canary.started_at,
                end,
                200,
                default=[],
            )
            cand_hash = content_hash(str(getattr(p, "candidate_content", "") or ""))
            ctrl_runs: list[Any] = []
            cand_runs: list[Any] = []
            seen: dict[str, bool] = {}
            for pin in list(pins or []):
                run_id = str(getattr(pin, "run_id", "") or "")
                if seen.get(run_id):
                    continue
                seen[run_id] = True
                run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
                if run is None:
                    continue
                if not terminal_run_status(str(getattr(run, "status", "") or "")):
                    continue
                if is_evolution_replay(getattr(run, "execution_context", None)):
                    continue
                if await self.runProject(run) != project_id:
                    continue
                if str(getattr(run, "workflow_id", "") or "") != wf.id:
                    continue
                pin_hash = str(getattr(pin, "hash", "") or "")
                if pin_hash == str(getattr(p, "base_hash", "") or ""):
                    ctrl_runs.append(run)
                elif pin_hash == cand_hash:
                    cand_runs.append(run)

            ctrl_metrics = SummarizeSOPRunsWithScorer(ctrl_runs, baseline, assertions)
            cand_metrics = SummarizeSOPRunsWithScorer(cand_runs, baseline, assertions)
            if ctrl_metrics.runs == 0 and cand_metrics.runs == 0 and str(p.status) != EvoProposalCanary:
                continue
            tagged = [("control", r) for r in ctrl_runs] + [("candidate", r) for r in cand_runs]
            tagged.sort(key=lambda item: getattr(item[1], "created_at", None) or dt.datetime.min, reverse=True)
            if len(tagged) > 12:
                tagged = tagged[:12]
            recent: list[Any] = []
            for group, run in tagged:
                score = ScoreRunProcess(run, baseline).score
                recent.append(
                    EvoSOPGrayRunEvent(
                        run_id=str(getattr(run, "id", "") or ""),
                        group=group,
                        tokens=RunTokens(run),
                        tools=RunToolCalls(run),
                        duration=float(RunDurationMs(run)) / 1000.0,
                        clean=RunScore(run) == 2,
                        score=score,
                    )
                )
            wf_version = int(getattr(wf, "version", 0) or 0)
            base_version = int(getattr(p, "base_version", 0) or 0)
            released_version = int(getattr(p, "released_version", 0) or 0)
            base_ver = FormatSOPVersion(wf_version)
            if base_version > 0:
                base_ver = FormatSOPVersion(base_version)
            target_ver = FormatSOPVersion(wf_version + 1)
            if released_version > 0:
                target_ver = FormatSOPVersion(released_version)
            elif base_version > 0:
                target_ver = FormatSOPVersion(base_version + 1)
            status = str(getattr(p.canary, "status", "") or "")
            published = str(p.status) == EvoProposalReleased
            if published:
                status = "published"
            elif str(p.status) == EvoProposalRolledBack:
                status = EvoProposalRolledBack
            rounds.append(
                EvoSOPGrayRound(
                    proposal_id=p.id,
                    base_version=base_ver,
                    target=target_ver,
                    status=status,
                    published=published,
                    percent=int(getattr(p.canary, "percent", 0) or 0),
                    min_runs=int(getattr(p.canary, "min_runs", 0) or 0),
                    control=ctrl_metrics,
                    candidate=cand_metrics,
                    recent_runs=recent,
                )
            )
        return rounds

    async def buildSOPSummaries(self, project_id: str, days: int) -> list[Any]:
        from hhcortex.domain.evolution import default_evo_sop_policy
        from hhcortex.evolution.sop_metrics import SOPNoGainSleepThreshold  # noqa: F401 - imported for parity

        runs = await self.loadWindowRuns(project_id, days, EVO_SOP_WINDOW_LIMIT)
        evals, detections = await self.loadSOPRunEvals(runs)
        now = now_utc()
        signals = await repo_call(
            self, "evolution", ("evo_signals", "EvoSignals"), project_id, now - dt.timedelta(days=days), default=[]
        )
        findings = await repo_call(
            self, "evolution", ("evo_findings", "EvoFindings"), project_id, ["open", "proposed"], default=[]
        )
        proposals = await repo_call(
            self, "evolution", ("evo_proposals", "EvoProposals"), project_id, 200, default=[]
        )
        policies = await repo_call(
            self, "evolution", ("evo_sop_policies", "EvoSOPPolicies"), project_id, default={}
        )
        if not isinstance(policies, dict):
            policies = {}
        project_model = ""
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        if project is not None and getattr(project, "sop_detection", None) is not None:
            project_model = str(getattr(project.sop_detection, "model", "") or "").strip()
        wfs = await self.projectSOPWorkflows(project_id, runs)
        budget = await self.projectBudgetStatus(project_id, now)
        out: list[Any] = []
        for wf in wfs:
            policy = policies.get(wf.id)
            if policy is None:
                policy = default_evo_sop_policy(project_id, wf.id)
            summary, _ = await self.computeSOPSummary(
                project_id,
                wf,
                policy,
                project_model,
                budget,
                runs,
                evals,
                detections,
                list(signals or []),
                list(findings or []),
                list(proposals or []),
            )
            out.append(summary)
        rank = {"gray": 0, "optimize": 1, "monitor": 2, "sleeping": 3}
        out.sort(
            key=lambda s: (
                rank.get(str(s.stage), 0),
                -int(getattr(s.latest_metrics, "runs", 0) or 0),
                str(s.workflow_name or ""),
            )
        )
        return out

    async def buildSOPDetail(self, project_id: str, workflow_id: str, days: int) -> Any:
        from hhcortex.domain.models import EvoSOPDetail
        from hhcortex.evolution import (
            BuildSOPChangeFiles,
            BuildSOPProblems,
            BuildSOPVersionsWithScorer,
            EffectiveSOPScoreBaseline,
            ScoreRunProcess,
            SplitSOPVersionsByAssetHistoryWithScorer,
            SplitSOPVersionsWithExternalEditsWithScorer,
            SummarizeSOPRunsWithScorer,
        )

        runs = await self.loadWindowRuns(project_id, days, EVO_SOP_WINDOW_LIMIT)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return None
        evals, detections = await self.loadSOPRunEvals(runs)
        now = now_utc()
        signals = await repo_call(
            self, "evolution", ("evo_signals", "EvoSignals"), project_id, now - dt.timedelta(days=days), default=[]
        )
        findings = await repo_call(
            self, "evolution", ("evo_findings", "EvoFindings"), project_id, ["open", "proposed"], default=[]
        )
        proposals = await repo_call(
            self, "evolution", ("evo_proposals", "EvoProposals"), project_id, 200, default=[]
        )
        policy = copy.deepcopy(
            await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, workflow_id)
        )
        project_model = ""
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        if project is not None and getattr(project, "sop_detection", None) is not None:
            project_model = str(getattr(project.sop_detection, "model", "") or "").strip()
        budget = await self.projectBudgetStatus(project_id, now)
        summary, ctx = await self.computeSOPSummary(
            project_id,
            wf,
            policy,
            project_model,
            budget,
            runs,
            evals,
            detections,
            list(signals or []),
            list(findings or []),
            list(proposals or []),
        )
        baseline = EffectiveSOPScoreBaseline(policy, ctx.sop_runs)
        recent_edits = await self.collectSOPExternalEdits(wf, ctx.sop_runs)
        assets = await self.collectSOPAssets(project_id, wf, ctx.sop_runs)
        versions = BuildSOPVersionsWithScorer(
            wf, ctx.sop_runs, baseline, list(policy.assertions or []), int(policy.batch_size or 0)
        )
        if assets and int(assets[0].version_count or 0) >= 2:
            primary = assets[0]
            asset_vers = list(
                await repo_call(
                    self, "evolution", ("asset_versions", "AssetVersions"), primary.kind, primary.id, default=[]
                )
                or []
            )
            run_pin_ver: dict[str, int] = {}
            for r in ctx.sop_runs:
                pins = await repo_call(self, "evolution", ("run_asset_pins", "RunAssetPins"), r.id, default=[])
                for pin in list(pins or []):
                    if str(pin.asset_kind or "") == primary.kind and str(pin.asset_id or "") == primary.id:
                        ver = resolvePinAssetVersion(pin, getattr(r, "created_at", None), asset_vers)
                        if ver > 0:
                            run_pin_ver[str(r.id)] = ver
                        break
            versions = SplitSOPVersionsByAssetHistoryWithScorer(
                wf,
                versions,
                ctx.sop_runs,
                baseline,
                list(policy.assertions or []),
                primary,
                asset_vers,
                run_pin_ver,
                int(policy.batch_size or 0),
            )
        else:
            versions = SplitSOPVersionsWithExternalEditsWithScorer(
                wf,
                versions,
                ctx.sop_runs,
                baseline,
                list(policy.assertions or []),
                recent_edits,
                int(policy.batch_size or 0),
            )
        gray_rounds = await self.buildSOPGrayRounds(
            project_id, wf, ctx.sop_proposals, baseline, list(policy.assertions or [])
        )

        active_full: Any = None
        last_full: Any = None
        if ctx.active is not None:
            loaded = await repo_call(
                self, "evolution", ("evo_proposal", "EvoProposal"), ctx.active.id, default=None
            )
            if loaded is not None:
                await self.loadHistoricalReplayMeasurements(loaded)
                active_full = self.evoProposalView(loaded, False)
        if ctx.last is not None:
            if active_full is not None and ctx.last.id == active_full.id:
                last_full = active_full
            else:
                loaded = await repo_call(
                    self, "evolution", ("evo_proposal", "EvoProposal"), ctx.last.id, default=None
                )
                if loaded is not None:
                    await self.loadHistoricalReplayMeasurements(loaded)
                    last_full = self.evoProposalView(loaded, False)

        change_source = active_full if active_full is not None else last_full
        change_files = BuildSOPChangeFiles(change_source)
        batch_slice = ctx.sop_runs
        batch_size = int(policy.batch_size or 0)
        if len(batch_slice) > batch_size:
            batch_slice = batch_slice[:batch_size]
        batch_metrics = SummarizeSOPRunsWithScorer(batch_slice, baseline, list(policy.assertions or []))
        problems = BuildSOPProblems(
            ctx.sop_findings, ctx.sop_signals, list(policy.preferences or []), change_source
        )
        latest_trace: list[Any] = []
        if ctx.sop_runs:
            process = ScoreRunProcess(ctx.sop_runs[0], baseline)
            latest_trace = list(getattr(process, "deductions", None) or [])
        return EvoSOPDetail(
            workflow_id=summary.workflow_id,
            workflow_name=summary.workflow_name,
            description=summary.description,
            current_version=summary.current_version,
            enabled=summary.enabled,
            preferences=summary.preferences,
            batch_size=summary.batch_size,
            model=summary.model,
            stage=summary.stage,
            pending_runs=summary.pending_runs,
            consecutive_no_gain=summary.consecutive_no_gain,
            sleep_stage=summary.sleep_stage,
            sleeping_until=summary.sleeping_until,
            sleep_reason=summary.sleep_reason,
            auto_block_reason=summary.auto_block_reason,
            last_run_note=summary.last_run_note,
            latest_metrics=summary.latest_metrics,
            assertion_count=summary.assertion_count,
            auto_release_allowed=summary.auto_release_allowed,
            score_baseline=summary.score_baseline,
            active_proposal_id=summary.active_proposal_id,
            open_findings=summary.open_findings,
            versions=versions,
            gray_rounds=gray_rounds,
            active_proposal=active_full,
            last_proposal=last_full,
            batch_metrics=batch_metrics,
            problems=problems,
            change_files=change_files,
            recent_edits=recent_edits,
            assets=assets,
            assertions=list(policy.assertions or []),
            latest_score_trace=latest_trace,
        )

    async def projectSOPWorkflows(self, project_id: str, runs: list[Any]) -> list[Any]:
        by_id: dict[str, Any] = {}
        order: list[str] = []

        def add(wf: Any) -> None:
            wf_id = str(getattr(wf, "id", "") or "").strip()
            if wf_id == "" or str(getattr(wf, "status", "") or "") == "archived":
                return
            if wf_id not in by_id:
                order.append(wf_id)
            by_id[wf_id] = wf

        workflows = await repo_call(self, "catalog", ("workflows", "Workflows"), default=[])
        for wf in list(workflows or []):
            if str(getattr(wf, "project_id", "") or "") == project_id:
                add(wf)
        for run in runs:
            wf_id = str(getattr(run, "workflow_id", "") or "").strip()
            if wf_id == "":
                continue
            if wf_id in by_id:
                continue
            wf = await repo_call(self, "catalog", ("workflow", "Workflow"), wf_id, default=None)
            if wf is not None:
                add(wf)
            else:
                snapshot = getattr(run, "workflow_snapshot", None)
                if snapshot is not None and str(getattr(snapshot, "id", "") or "") != "":
                    add(snapshot)
        return [by_id[wf_id] for wf_id in order]

    async def resolveSOPWorkflow(self, project_id: str, workflow_id: str, runs: list[Any] | None) -> Any:
        wf = await repo_call(self, "catalog", ("workflow", "Workflow"), workflow_id, default=None)
        if wf is not None:
            wf_project = str(getattr(wf, "project_id", "") or "")
            if wf_project == "" or wf_project == project_id or bool(getattr(wf, "shared", False)):
                return wf
        for run in list(runs or []):
            snapshot = getattr(run, "workflow_snapshot", None)
            if str(getattr(run, "workflow_id", "") or "") == workflow_id and snapshot is not None and str(
                getattr(snapshot, "id", "") or ""
            ) != "":
                return snapshot
        return None


__all__ = [
    "EVO_DEFAULT_WINDOW_DAYS",
    "EVO_SOP_BATCH_SWEEP_GAP",
    "EVO_SOP_FAILED_RETRY_COOLDOWN",
    "EVO_SOP_WINDOW_LIMIT",
    "EvolutionSOPMixin",
    "catalog_edit_source",
    "countSOPPendingRuns",
    "evoAutoAllowSharedKey",
    "filterRunsByWorkflow",
    "findingMatchesWorkflow",
    "hasSOPPreferenceNote",
    "reset_assistant_edit_source",
    "resolvePinAssetVersion",
    "with_assistant_edit_source",
]