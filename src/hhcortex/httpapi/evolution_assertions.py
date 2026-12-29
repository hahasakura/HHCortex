"""SOP assertions, baseline and semantic judge helpers."""

from __future__ import annotations

import copy
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import now_utc, repo_call
from .evolution_jobs import _call_improve
from .evolution_sop import filterRunsByWorkflow
from .evolution_traffic import decode_body, decode_optional_body, str_field
from .runs_helpers import path_param, sorted_map

_LOG = logging.getLogger(__name__)

EVO_NO_ASSERTIONS_AUTO_BLOCK_MSG = "该 SOP 未配置结果验收规则，按安全策略仅限人工发布"
_EVO_DEFAULT_WINDOW_DAYS = 14
_EVO_SOP_WINDOW_LIMIT = 200


def summarizeRunOutputForJudge(run: Any) -> str:
    from hhcortex.domain.evolution import trim_evo_text

    parts: list[str] = []
    total = 0
    for art in list(getattr(run, "artifacts", None) or []):
        content = str(getattr(art, "content", "") or "")
        if content.strip() == "":
            continue
        label = str(getattr(art, "path", "") or "").strip() or str(getattr(art, "name", "") or "").strip()
        piece = f"[{label}]\n{trim_evo_text(content, 1200)}\n"
        parts.append(piece)
        total += len(piece)
        if total >= 2000:
            break
    if not parts:
        nodes = getattr(run, "nodes", None) or {}
        values = list(nodes.values()) if isinstance(nodes, dict) else list(nodes or [])
        for nr in values:
            if nr is None:
                continue
            output = str(getattr(nr, "output", "") or "")
            if output.strip() == "":
                continue
            piece = trim_evo_text(output, 1200) + "\n"
            parts.append(piece)
            total += len(piece)
            if total >= 2000:
                break
    return "".join(parts).strip()


def _lang_of(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("en"):
        return "en"
    return "zh"


class EvolutionAssertionsMixin:
    """Assertion/baseline/semantic-judge helpers attached to EvolutionHandlers."""

    async def generateSOPAssertions(self, request: Request) -> Response:
        from hhcortex.domain.models import EvoProposal
        from hhcortex.evolution import (
            BacktestAssertion,
            BuildAssertionGenPrompt,
            ParseAssertionFromSentence,
            ParseAssertionGenResponse,
        )
        from hhcortex.locale import request_language

        from . import auth_context as ac

        lang = request_language(request)
        workflow_id = path_param(request, "workflowId").strip()
        try:
            req = await decode_body(request)
            project_id = str_field(req, "projectId", "").strip()
            prompt = str_field(req, "prompt", "").strip()
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if project_id == "":
            project_id = gh.query(request, "projectId", "").strip()
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        if workflow_id == "" or prompt == "":
            return gh.json_response({"error": "请输入一句话结果验收描述"}, 400)
        runs = await self.loadWindowRuns(project_id, _EVO_DEFAULT_WINDOW_DAYS, _EVO_SOP_WINDOW_LIMIT)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return gh.json_response({"error": "SOP 不存在或不属于当前项目"}, 404)
        sop_runs = filterRunsByWorkflow(runs, wf.id)

        candidates: list[Any] = []
        source = "rule"
        current = await ac.request_user(request, True, self.server)
        if current is not None:
            user = await repo_call(
                self, "users", ("user", "User"), int(getattr(current, "id", 0) or 0), default=None
            )
            if user is not None:
                pol = await repo_call(
                    self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id, default=None
                )
                model = str(getattr(pol, "model", "") or "").strip() if pol is not None else ""
                if model == "":
                    proj = await repo_call(self, "projects", ("project", "Project"), project_id, default=None)
                    if proj is not None and getattr(proj, "sop_detection", None) is not None:
                        model = str(getattr(proj.sop_detection, "model", "") or "").strip()
                resolved_user, resolved_model, err = await self.sopModelCredentials(user, model, wf, True)
                if err is None:
                    system, user_prompt = BuildAssertionGenPrompt(lang, wf, prompt, sop_runs)
                    fake = EvoProposal(project_id=project_id, workflow_id=wf.id, model=resolved_model)
                    raw, gen_err = await _call_improve(
                        self, fake, system, user_prompt, resolved_user, timeout=25.0
                    )
                    if gen_err is None:
                        parsed = ParseAssertionGenResponse(raw, prompt)
                        if parsed:
                            candidates = list(parsed)
                            source = "llm"
        if not candidates:
            candidates = list(ParseAssertionFromSentence(prompt, sop_runs) or [])
            source = "rule"
        if not candidates:
            return gh.json_response(
                {"error": "未能从该描述提取可执行的验收规则，请补充文件名、字段名或期望关键字"}, 400
            )
        results = [BacktestAssertion(lang, a, sop_runs) for a in candidates]
        return gh.json_response(sorted_map({"source": source, "candidates": results}), 200)

    async def suggestSOPAssertions(self, request: Request) -> Response:
        from hhcortex.evolution import BacktestAssertion, SuggestAssertionsFromRuns
        from hhcortex.locale import request_language

        lang = request_language(request)
        workflow_id = path_param(request, "workflowId").strip()
        try:
            req = await decode_optional_body(request)
            project_id = str_field(req, "projectId", "").strip()
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if project_id == "":
            project_id = gh.query(request, "projectId", "").strip()
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        runs = await self.loadWindowRuns(project_id, _EVO_DEFAULT_WINDOW_DAYS, _EVO_SOP_WINDOW_LIMIT)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return gh.json_response({"error": "SOP 不存在或不属于当前项目"}, 404)
        sop_runs = filterRunsByWorkflow(runs, wf.id)
        suggested = list(SuggestAssertionsFromRuns(sop_runs) or [])
        results = [BacktestAssertion(lang, a, sop_runs) for a in suggested]
        return gh.json_response({"candidates": results}, 200)

    async def putSOPAssertions(self, request: Request) -> Response:
        from hhcortex.domain.models import EvoSOPAssertion
        from hhcortex.evolution import (
            ActiveSOPAssertions,
            BacktestAssertion,
            ComputeSOPScoreBaseline,
            LocalizeDefaultAssertionName,
            NormalizeSOPBatchSize,
            NormalizeSOPPreferences,
            ValidateSOPAssertion,
        )
        from hhcortex.locale import request_language

        lang = request_language(request)
        workflow_id = path_param(request, "workflowId").strip()
        try:
            req = await decode_body(request)
            project_id = str_field(req, "projectId", "").strip()
            raw_assertions = req.get("assertions", [])
            if raw_assertions is None:
                raw_assertions = []
            if not isinstance(raw_assertions, list):
                raise gh.HTTPError(400, "invalid request body")
            parsed: list[Any] = []
            for item in raw_assertions:
                if not isinstance(item, dict):
                    raise gh.HTTPError(400, "invalid request body")
                parsed.append(EvoSOPAssertion.from_wire(item))
        except gh.HTTPError as exc:
            return gh.respond(exc)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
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
            runs = await self.loadWindowRuns(project_id, _EVO_DEFAULT_WINDOW_DAYS, _EVO_SOP_WINDOW_LIMIT)
            wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return gh.json_response({"error": "SOP 不存在或不属于当前项目"}, 404)
        if len(parsed) > 30:
            return gh.json_response({"error": "单个 SOP 最多配置 30 条结果验收规则"}, 400)
        validated: list[Any] = []
        for raw in parsed:
            try:
                norm = ValidateSOPAssertion(raw)
            except ValueError as exc:
                return gh.json_response({"error": str(exc)}, 400)
            validated.append(LocalizeDefaultAssertionName(lang, norm))
        pol = copy.deepcopy(
            await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id)
        )
        pol.project_id = project_id
        pol.workflow_id = wf.id
        pol.preferences = NormalizeSOPPreferences(pol.preferences)
        pol.batch_size = NormalizeSOPBatchSize(int(getattr(pol, "batch_size", 0) or 0))
        pol.assertions = validated
        runs = await self.loadWindowRuns(project_id, _EVO_DEFAULT_WINDOW_DAYS, _EVO_SOP_WINDOW_LIMIT)
        sop_runs = filterRunsByWorkflow(runs, wf.id)
        if pol.score_baseline is None or not bool(getattr(pol.score_baseline, "baseline_ready", False)):
            baseline = ComputeSOPScoreBaseline(sop_runs, int(pol.batch_size))
            if baseline is not None and bool(getattr(baseline, "baseline_ready", False)):
                pol.score_baseline = baseline
        pol.updated_by = await self.currentUserID(request)
        pol.updated_at = now_utc()
        try:
            await repo_call(self, "evolution", ("put_evo_sop_policy", "PutEvoSOPPolicy"), pol)
        except Exception as exc:
            return gh.respond(exc)
        backtests: list[Any] = []
        warnings: list[str] = []
        for a in validated:
            if not bool(getattr(a, "enabled", False)):
                continue
            bt = BacktestAssertion(lang, a, sop_runs)
            backtests.append(bt)
            tested = int(getattr(bt, "tested_runs", 0) or 0)
            if tested > 0 and int(getattr(bt, "passed_runs", 0) or 0) == 0:
                warnings.append(
                    f"规则「{getattr(a, 'name', '')}」在最近 {tested} 次历史成功运行上均未通过"
                    f"（0/{tested}），后台自动优化将暂停直到规则调整"
                )
        active_count = len(ActiveSOPAssertions(validated))
        payload = sorted_map(
            {
                "assertions": validated,
                "assertionCount": active_count,
                "autoReleaseAllowed": active_count > 0,
                "backtests": backtests,
                "warnings": warnings,
            }
        )
        return gh.json_response(payload, 200)

    async def resetSOPBaseline(self, request: Request) -> Response:
        from hhcortex.evolution import (
            ComputeSOPScoreBaseline,
            NormalizeSOPBatchSize,
            NormalizeSOPPreferences,
            RunScore,
        )
        from hhcortex.evolution.scorer import MinBaselineCleanRuns

        workflow_id = path_param(request, "workflowId").strip()
        try:
            req = await decode_optional_body(request)
            project_id = str_field(req, "projectId", "").strip()
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if project_id == "":
            project_id = gh.query(request, "projectId", "").strip()
        for check in (self.requireProjectReader, self.requireProjectWriter):
            denied = await check(request, project_id)
            if denied is not None:
                return denied
        runs = await self.loadWindowRuns(project_id, _EVO_DEFAULT_WINDOW_DAYS, _EVO_SOP_WINDOW_LIMIT)
        wf = await self.resolveSOPWorkflow(project_id, workflow_id, runs)
        if wf is None:
            return gh.json_response({"error": "SOP 不存在或不属于当前项目"}, 404)
        pol = copy.deepcopy(
            await repo_call(self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf.id)
        )
        pol.project_id = project_id
        pol.workflow_id = wf.id
        pol.preferences = NormalizeSOPPreferences(pol.preferences)
        pol.batch_size = NormalizeSOPBatchSize(int(getattr(pol, "batch_size", 0) or 0))
        sop_runs = filterRunsByWorkflow(runs, wf.id)
        window = max(int(pol.batch_size), int(MinBaselineCleanRuns))
        latest_clean: list[Any] = []
        for r in sop_runs:
            if RunScore(r) == 2:
                latest_clean.append(r)
                if len(latest_clean) >= window:
                    break
        if len(latest_clean) < MinBaselineCleanRuns:
            return gh.json_response(
                {
                    "error": (
                        f"至少需要 {MinBaselineCleanRuns} 次一次成功的运行才能冻结过程分基线"
                        f"（当前仅 {len(latest_clean)} 次）"
                    )
                },
                400,
            )
        pol.score_baseline = ComputeSOPScoreBaseline(latest_clean, window)
        pol.updated_by = await self.currentUserID(request)
        pol.updated_at = now_utc()
        try:
            await repo_call(self, "evolution", ("put_evo_sop_policy", "PutEvoSOPPolicy"), pol)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response({"scoreBaseline": pol.score_baseline}, 200)

    async def proposalSOPPolicy(self, p: Any) -> tuple[Any, bool]:
        wf_id = str(getattr(p, "workflow_id", "") or "").strip()
        finding_id = str(getattr(p, "finding_id", "") or "").strip()
        if wf_id == "" and finding_id != "":
            f = await repo_call(self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None)
            if f is not None and len(list(getattr(f, "workflow_ids", None) or [])) > 0:
                wf_id = str(next(iter(f.workflow_ids)) or "").strip()
        project_id = str(getattr(p, "project_id", "") or "").strip()
        if wf_id == "" or project_id == "":
            return None, False
        policy = await repo_call(
            self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), project_id, wf_id, default=None
        )
        if policy is None:
            return None, False
        return policy, True

    async def proposalSOPAssertions(self, p: Any) -> list[Any]:
        from hhcortex.evolution import ActiveSOPAssertions

        policy, ok = await self.proposalSOPPolicy(p)
        if not ok or policy is None:
            return []
        return list(ActiveSOPAssertions(list(getattr(policy, "assertions", None) or [])) or [])

    async def proposalSOPBaseline(self, p: Any) -> Any:
        from hhcortex.evolution import EffectiveSOPScoreBaseline

        policy, ok = await self.proposalSOPPolicy(p)
        if not ok or policy is None:
            return None
        baseline = getattr(policy, "score_baseline", None)
        if baseline is not None and bool(getattr(baseline, "baseline_ready", False)):
            return baseline
        runs = await self.loadWindowRuns(
            str(getattr(p, "project_id", "") or ""), _EVO_DEFAULT_WINDOW_DAYS, _EVO_SOP_WINDOW_LIMIT
        )
        return EffectiveSOPScoreBaseline(
            policy, filterRunsByWorkflow(runs, str(getattr(policy, "workflow_id", "") or ""))
        )

    async def proposalAllowsAutoRelease(self, p: Any) -> tuple[bool, str]:
        from hhcortex.evolution import ActiveSOPAssertions

        if str(getattr(p, "workflow_id", "") or "").strip() == "":
            return True, ""
        policy = await repo_call(
            self,
            "evolution",
            ("evo_sop_policy", "EvoSOPPolicy"),
            str(getattr(p, "project_id", "") or ""),
            str(getattr(p, "workflow_id", "") or ""),
            default=None,
        )
        assertions = list(getattr(policy, "assertions", None) or []) if policy is not None else []
        if len(ActiveSOPAssertions(assertions)) == 0:
            return False, EVO_NO_ASSERTIONS_AUTO_BLOCK_MSG
        return True, ""

    async def attachSemanticJudge(self, proposal_id: str, replays: list[Any], user: Any, model: str) -> None:
        from hhcortex.evolution import (
            BuildSemanticJudgePrompt,
            CombineSemanticJudgeRounds,
            ParseSemanticJudgeResponse,
        )

        p = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None)
        if p is None or getattr(p, "semantic_judge", None) is not None:
            return
        p.model = model
        old_out = ""
        new_out = ""
        for r in list(replays or []):
            outcome = str(getattr(r, "outcome", "") or "")
            if (
                outcome == ""
                or outcome == "blocked"
                or str(getattr(r, "run_id", "") or "") == ""
                or str(getattr(r, "source_run_id", "") or "") == ""
            ):
                continue
            src = await repo_call(
                self, "runs", ("run_state", "RunState"), str(r.source_run_id), default=None
            )
            rep = await repo_call(self, "runs", ("run_state", "RunState"), str(r.run_id), default=None)
            if src is None or rep is None:
                continue
            o = summarizeRunOutputForJudge(src)
            n = summarizeRunOutputForJudge(rep)
            if o != "" and n != "":
                old_out, new_out = o, n
                break
        if old_out == "" or new_out == "":
            return
        lang = _lang_of(getattr(p, "language", ""))
        sys1, prompt1 = BuildSemanticJudgePrompt(lang, old_out, new_out, False, None)
        raw1, err1 = await _call_improve(self, p, sys1, prompt1, user, timeout=40.0)
        if err1 is not None:
            _LOG.warning("evolution semantic judge r1 %s: %s", proposal_id, err1)
            return
        w1, items1, ok1 = ParseSemanticJudgeResponse(raw1, False)
        if not ok1:
            return
        sys2, prompt2 = BuildSemanticJudgePrompt(lang, old_out, new_out, True, None)
        raw2, err2 = await _call_improve(self, p, sys2, prompt2, user, timeout=40.0)
        if err2 is not None:
            _LOG.warning("evolution semantic judge r2 %s: %s", proposal_id, err2)
            return
        w2, items2, ok2 = ParseSemanticJudgeResponse(raw2, True)
        if not ok2:
            return
        cmp = CombineSemanticJudgeRounds(lang, w1, w2, items1, items2, p.model)
        latest = await repo_call(
            self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None
        )
        if latest is None:
            return
        latest.semantic_judge = cmp
        try:
            await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), latest)
        except Exception as exc:
            _LOG.warning("evolution semantic judge persist %s: %s", proposal_id, exc)


__all__ = [
    "EVO_NO_ASSERTIONS_AUTO_BLOCK_MSG",
    "EvolutionAssertionsMixin",
    "summarizeRunOutputForJudge",
]