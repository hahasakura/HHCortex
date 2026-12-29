"""SOP trace detection configuration and worker."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import now_utc, repo_call
from .evolution_findings import _is_zero
from .evolution_jobs import respond_evo_error
from .evolution_traffic import bool_field, decode_body, str_field

_LOG = logging.getLogger(__name__)

SOP_DETECTION_INTERVAL = 10.0
SOP_DETECTION_TIMEOUT = 180.0
SOP_DETECTION_LEASE = 240.0

_EVO_DEFAULT_WINDOW_DAYS = 14


def _lang_of(run: Any) -> str:
    ctx = getattr(run, "execution_context", None)
    value = str(getattr(ctx, "language", "") or "").strip().lower()
    if value.startswith("en"):
        return "en"
    return "zh"


class EvolutionDetectionMixin:
    """SOP detection handlers and worker attached to EvolutionHandlers."""

    async def speakerProjectWriter(self, project_id: str, user: Any, user_id: int) -> bool:
        from . import auth_context as ac

        if not ac.auth_required() or str(project_id or "").strip() == "":
            return True
        login = str(getattr(user, "login_name", "") or "").strip()
        if login != "":
            is_admin = bool(
                await repo_call(self, "users", ("is_platform_admin", "IsPlatformAdmin"), login, default=False)
            )
            if is_admin:
                return True
        from .project_access import project_member_writes

        return await project_member_writes(getattr(self, "store", None), project_id, int(user_id or 0))

    async def putSOPDetection(self, request: Request) -> Response:
        from hhcortex.domain.models import EvoSOPDetectionSetting, SOPDetectionConfig

        from . import auth_context as ac
        from . import feature_model as fm

        project_id = gh.query(request, "projectId", "").strip()
        if project_id == "":
            return gh.json_response({"error": "请选择项目"}, 400)
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
        if project is None or getattr(project, "archived_at", None) is not None:
            return gh.json_response({"error": "项目不存在"}, 404)
        try:
            req = await decode_body(request)
            enabled = bool_field(req, "enabled", False)
            model_req = str_field(req, "model", "")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        config = SOPDetectionConfig()
        if enabled:
            current = await ac.request_user(request, True, self.server)
            if current is None:
                return gh.json_response({"error": "请登录并选择检测模型"}, 401)
            user = await repo_call(
                self, "users", ("user", "User"), int(getattr(current, "id", 0) or 0), default=None
            )
            if user is None:
                return gh.json_response({"error": "配置账号不可用"}, 403)
            if fm.assistant_model_unspecified(model_req):
                return gh.json_response({"error": "请选择检测模型"}, 400)
            try:
                model = fm.resolve_feature_model(user, model_req)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            config = SOPDetectionConfig(
                enabled=True,
                model=model,
                enabled_at=now_utc(),
                configured_by=int(getattr(user, "id", 0) or 0),
            )
        elif getattr(project, "sop_detection", None) is not None:
            config.model = str(getattr(project.sop_detection, "model", "") or "")
        try:
            await repo_call(self, "projects", ("put_sop_detection", "PutSOPDetection"), project_id, config)
        except Exception as exc:
            return await respond_evo_error(self, exc)
        return gh.json_response(
            EvoSOPDetectionSetting(enabled=bool(config.enabled), model=str(config.model or "")), 200
        )

    async def monitorSOPDetection(self, recovery: Any = None) -> None:
        """Background loop that periodically sweeps pending SOP detections."""
        if recovery is not None:
            try:
                if asyncio.iscoroutine(recovery):
                    await recovery
                elif hasattr(recovery, "wait"):
                    result = recovery.wait()
                    if asyncio.iscoroutine(result):
                        await result
            except asyncio.CancelledError:
                return
        try:
            while True:
                await self.sweepSOPDetections(None, self.evaluateSOPTrace)
                await asyncio.sleep(SOP_DETECTION_INTERVAL)
        except asyncio.CancelledError:
            return

    async def sweepSOPDetections(self, ctx: Any = None, evaluate: Any = None) -> None:
        from hhcortex.domain.evolution import is_evolution_replay
        from hhcortex.domain.models import SOPDetectionConfig
        from hhcortex.evolution import IsSOPPolicySleeping

        if evaluate is None:
            evaluate = self.evaluateSOPTrace
        try:
            projects = await repo_call(
                self, "projects", ("sop_detection_projects", "SOPDetectionProjects"), default=[]
            )
        except Exception as exc:
            _LOG.warning("SOP detection projects: %s", exc)
            return
        now = now_utc()
        scanned_projects: dict[str, bool] = {}
        for project in list(projects or []):
            if ctx is not None and getattr(ctx, "cancelled", lambda: False)():
                return
            config = getattr(project, "config", None)
            if config is None or _is_zero(getattr(config, "enabled_at", None)):
                continue
            budget = await self.projectBudgetStatus(project.id, now)
            if bool(getattr(budget, "exceeded", False)):
                _LOG.info("SOP detection project %s skipped: %s", project.id, getattr(budget, "reason", ""))
                scanned_projects[project.id] = True
                continue
            scanned_projects[project.id] = True
            disabled_wf_ids: list[str] = []
            policies = await repo_call(
                self, "evolution", ("evo_sop_policies", "EvoSOPPolicies"), project.id, default={}
            )
            if isinstance(policies, dict):
                for wf_id, pol in policies.items():
                    if (
                        not bool(getattr(pol, "enabled", False))
                        or IsSOPPolicySleeping(pol, now)
                    ) and str(wf_id or "").strip() != "":
                        disabled_wf_ids.append(wf_id)
            try:
                ids = await repo_call(
                    self,
                    "runs",
                    ("pending_sop_detections_excluding_workflows", "PendingSOPDetectionsExcludingWorkflows"),
                    project.id,
                    disabled_wf_ids,
                    config.enabled_at,
                    now_utc() - dt.timedelta(seconds=SOP_DETECTION_LEASE),
                    2,
                    default=[],
                )
            except Exception as exc:
                _LOG.warning("SOP detection queue %s: %s", project.id, exc)
                continue
            for run_id in list(ids or []):
                if ctx is not None and getattr(ctx, "cancelled", lambda: False)():
                    return
                try:
                    await self.detectSOPRun(project, str(run_id), evaluate)
                except Exception as exc:
                    _LOG.warning("SOP detection run %s: %s", run_id, exc)

        stale_before = now_utc() - dt.timedelta(seconds=SOP_DETECTION_LEASE)
        since = now_utc() - dt.timedelta(days=_EVO_DEFAULT_WINDOW_DAYS)
        policies_by_project: dict[str, dict[str, Any]] = {}
        all_policies = await repo_call(
            self, "evolution", ("all_enabled_evo_sop_policies", "AllEnabledEvoSOPPolicies"), default=[]
        )
        for policy in list(all_policies or []):
            pid = str(getattr(policy, "project_id", "") or "")
            if scanned_projects.get(pid) or IsSOPPolicySleeping(policy, now):
                continue
            group = policies_by_project.get(pid)
            if group is None:
                group = {}
                policies_by_project[pid] = group
            group[str(getattr(policy, "workflow_id", "") or "")] = policy
        for project_id, wf_policies in policies_by_project.items():
            if ctx is not None and getattr(ctx, "cancelled", lambda: False)():
                return
            budget = await self.projectBudgetStatus(project_id, now)
            if bool(getattr(budget, "exceeded", False)):
                _LOG.info(
                    "SOP policy detection project %s skipped: %s", project_id, getattr(budget, "reason", "")
                )
                continue
            wf_ids = list(wf_policies.keys())
            if not wf_ids:
                continue
            try:
                ids = await repo_call(
                    self,
                    "runs",
                    ("pending_sop_detections_for_workflows", "PendingSOPDetectionsForWorkflows"),
                    project_id,
                    wf_ids,
                    since,
                    stale_before,
                    4,
                    default=[],
                )
            except Exception:
                continue
            for run_id in list(ids or []):
                run = await repo_call(
                    self, "runs", ("run_state", "RunState"), str(run_id), default=None
                )
                if run is None or str(getattr(run, "workflow_id", "") or "").strip() == "":
                    continue
                policy = wf_policies.get(str(run.workflow_id))
                if policy is None or not bool(getattr(policy, "enabled", False)):
                    continue
                wf = await self.resolveSOPWorkflow(project_id, str(run.workflow_id), [run])
                user, resolved_model, ok = await self.resolveSOPActorUser(policy, wf)
                if not ok:
                    continue
                model = str(getattr(policy, "model", "") or "").strip()
                if model == "":
                    model = str(resolved_model or "").strip()
                if model == "":
                    project = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
                    if project is not None and getattr(project, "sop_detection", None) is not None:
                        model = str(getattr(project.sop_detection, "model", "") or "").strip()
                if model == "":
                    continue
                if is_evolution_replay(getattr(run, "execution_context", None)):
                    continue
                cfg = SOPDetectionConfig(
                    enabled=True,
                    model=model,
                    enabled_at=since,
                    configured_by=int(getattr(user, "id", 0) or 0),
                )
                try:
                    await self.detectSOPRunWithConfig(project_id, cfg, run, evaluate)
                except Exception as exc:
                    _LOG.warning("SOP policy detection run %s: %s", run_id, exc)

    async def detectSOPRun(self, project: Any, run_id: str, evaluate: Any) -> None:
        from hhcortex.domain.evolution import is_evolution_replay
        from hhcortex.domain.run import run_is_workspace

        latest = await repo_call(
            self, "projects", ("project", "Project"), str(getattr(project, "id", "") or ""), default=None
        )
        if (
            latest is None
            or getattr(latest, "archived_at", None) is not None
            or getattr(latest, "sop_detection", None) is None
            or latest.sop_detection != getattr(project, "config", None)
        ):
            return
        run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
        if run is None:
            return
        if (
            run_is_workspace(run)
            or _run_historical_group(run)
            or is_evolution_replay(getattr(run, "execution_context", None))
            or str(getattr(run, "status", "") or "") not in ("succeeded", "failed")
            or await self.runProject(run) != str(getattr(project, "id", "") or "")
        ):
            return
        cfg = copy.deepcopy(project.config)
        workflow_id = str(getattr(run, "workflow_id", "") or "").strip()
        if workflow_id != "":
            policy = await repo_call(
                self,
                "evolution",
                ("evo_sop_policy_stored", "EvoSOPPolicyStored"),
                str(project.id),
                workflow_id,
                default=None,
            )
            if policy is not None:
                if not bool(getattr(policy, "enabled", False)):
                    return
                model = str(getattr(policy, "model", "") or "").strip()
                if model != "":
                    cfg.model = model
        await self.detectSOPRunWithConfig(str(project.id), cfg, run, evaluate)

    async def detectSOPRunWithConfig(
        self, project_id: str, cfg: Any, run: Any, evaluate: Any
    ) -> None:
        from hhcortex.domain.constants import (
            RunEvalFailed,
            RunEvalRunning,
            RunEvalSucceeded,
        )
        from hhcortex.domain.evolution import is_evolution_replay, trim_evo_text
        from hhcortex.domain.models import RunEvalRecord, RunEvalResult
        from hhcortex.domain.run import run_is_workspace
        from hhcortex.httpapi.language import english_error_message
        from hhcortex.repo.runs_extra import sop_detection_eval_id

        if (
            run_is_workspace(run)
            or _run_historical_group(run)
            or is_evolution_replay(getattr(run, "execution_context", None))
            or str(getattr(run, "status", "") or "") not in ("succeeded", "failed")
            or await self.runProject(run) != project_id
        ):
            return
        now = now_utc()
        now = now.replace(microsecond=(now.microsecond // 1000) * 1000)
        rec = RunEvalRecord(
            sop_detection=True,
            id=sop_detection_eval_id(str(getattr(run, "id", "") or "")),
            run_id=str(getattr(run, "id", "") or ""),
            status=RunEvalRunning,
            model=str(getattr(cfg, "model", "") or ""),
            created_by=int(getattr(cfg, "configured_by", 0) or 0),
            created_at=now,
        )
        try:
            claimed = await repo_call(
                self,
                "runs",
                ("claim_sop_detection", "ClaimSOPDetection"),
                rec,
                now - dt.timedelta(seconds=SOP_DETECTION_LEASE),
                default=False,
            )
        except Exception as exc:
            _LOG.warning("SOP detection claim %s: %s", rec.run_id, exc)
            return
        if not claimed:
            return
        lang = _lang_of(run)
        err: BaseException | None = None
        result = RunEvalResult()
        try:
            evaluated = await asyncio.wait_for(evaluate(project_id, cfg, run), timeout=SOP_DETECTION_TIMEOUT)
            if evaluated is not None:
                result = evaluated
        except TimeoutError:
            err = TimeoutError("context deadline exceeded")
        except asyncio.CancelledError:
            return
        except Exception as exc:
            err = exc
        rec.result = result
        rec.finished_at = now_utc()
        rec.status = RunEvalSucceeded
        rec.score = int(getattr(result, "score", 0) or 0)
        rec.passed = bool(getattr(result, "passed", False))
        if err is None and not rec.passed:
            try:
                await self.publishSOPDetection(project_id, run, rec)
            except Exception as pub_exc:
                _LOG.warning("SOP detection publish %s: %s", rec.run_id, pub_exc)
                return
        if err is not None:
            rec.status = RunEvalFailed
            rec.error = trim_evo_text(str(err), 400)
            if lang == "en":
                rec.error = english_error_message(rec.error, 500)
        await repo_call(self, "runs", ("finish_sop_detection", "FinishSOPDetection"), rec)

    async def evaluateSOPTrace(self, project_id: str, cfg: Any, run: Any) -> Any:
        from hhcortex.locale import text as locale_text
        from hhcortex.runeval import ParseSOPTraceResult, SOPTraceCandidates, SOPTracePrompt

        from . import feature_model as fm
        from .run_eval import _run_assistant_cli

        lang = _lang_of(run)
        configured_by = int(getattr(cfg, "configured_by", 0) or 0)
        user = await repo_call(self, "users", ("user", "User"), configured_by, default=None)
        if user is None or not await self.speakerProjectWriter(project_id, user, configured_by):
            raise RuntimeError("检测配置账号已失去项目权限")
        model = fm.resolve_feature_model(user, str(getattr(cfg, "model", "") or ""))
        tools = await repo_call(
            self,
            "runs",
            ("sop_detection_tools", "SOPDetectionTools"),
            str(getattr(run, "id", "") or ""),
            2000,
            default=[],
        )
        evidence = SOPTraceCandidates(run, list(tools or []))
        system, prompt = SOPTracePrompt(lang, str(getattr(run, "status", "") or ""), evidence)
        try:
            raw = await _run_assistant_cli(
                prompt, model, system, int(getattr(user, "id", 0) or 0)
            )
        except Exception as exc:
            raise RuntimeError(
                locale_text(
                    lang,
                    "检测模型调用失败，请检查模型、执行器及账号配置",
                    "The trace review model failed. Check the model, executor, and account configuration.",
                )
            ) from exc
        return ParseSOPTraceResult(lang, raw, evidence)

    async def publishSOPDetection(self, project_id: str, run: Any, rec: Any) -> None:
        from hhcortex.evolution import Diagnose, SignalSOPDetection

        async with self.findings_lock:
            days = _EVO_DEFAULT_WINDOW_DAYS
            runs = await self.loadWindowRuns(project_id, days, 120)
            run_id = str(getattr(run, "id", "") or "")
            if not any(str(getattr(item, "id", "") or "") == run_id for item in runs):
                runs = list(runs) + [run]
            inp = await self.diagnoseInput(project_id, days, runs, None)
            inp.language = _lang_of(run)
            inp.sop_detections[run_id] = rec
            findings = await repo_call(
                self,
                "evolution",
                ("evo_findings", "EvoFindings"),
                project_id,
                ["open", "proposed"],
                default=[],
            )
            queue = await repo_call(
                self, "evolution", ("evo_queue", "EvoQueue"), project_id, default=[]
            )
            for finding in Diagnose(inp):
                detected = False
                for cluster in list(getattr(finding, "clusters", None) or []):
                    if str(getattr(cluster, "kind", "") or "") != SignalSOPDetection:
                        continue
                    for item in list(getattr(cluster, "occurrences", None) or []):
                        if str(getattr(item, "run_id", "") or "") == run_id:
                            detected = True
                            break
                    if detected:
                        break
                if detected:
                    await self.saveDiagnosedFinding(finding, list(findings or []), list(queue or []))


def _run_historical_group(run: Any) -> bool:
    from .runs_helpers import run_historical_group

    return bool(run_historical_group(run))


__all__ = [
    "SOP_DETECTION_INTERVAL",
    "SOP_DETECTION_LEASE",
    "SOP_DETECTION_TIMEOUT",
    "EvolutionDetectionMixin",
]