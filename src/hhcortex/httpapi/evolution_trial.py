"""Trials (canary) and post-release watches."""

from __future__ import annotations

import copy
import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

from .business_permissions import now_utc, repo_call
from .evolution_findings import _is_zero
from .evolution_jobs import evoConflict
from .evolution_settings import EvoAsset, private_evolution_asset

_LOG = logging.getLogger(__name__)

EVO_TRIAL_SWEEP_INTERVAL = 120.0
EVO_TRIAL_SCORE_CACHE_MAX = 5000


@dataclass
class TrialRunSample:
    score: int = 0
    tokens: int = 0
    tools: int = 0
    dur_ms: int = 0


def _lang_of(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("en"):
        return "en"
    return "zh"


def _field(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class EvolutionTrialMixin:
    """Trial/watch sweep logic attached to EvolutionHandlers."""

    async def startCanary(
        self,
        p: Any,
        asset: EvoAsset,
        user_id: int,
        percent: int,
        min_runs: int,
        note: str,
        auto: bool,
    ) -> Any:
        from hhcortex.domain.evolution import content_hash
        from hhcortex.domain.models import EvoCanary
        from hhcortex.evolution import ClampCanary

        err = private_evolution_asset(asset, p.project_id)
        if err is not None:
            raise err
        if auto and not await self.autoEvolution(asset):
            raise evoConflict("自动进化尚未启用，请使用人工确认的 L2 流程")
        summary = getattr(p, "summary", None)
        if p.status != "pending" or not bool(getattr(summary, "passed", False)):
            raise evoConflict("只有回放通过、等待确认的提案可以开始试用")
        if str(getattr(p, "candidate_content", "") or "").strip() == "":
            raise evoConflict("提案没有候选正文")
        if content_hash(str(getattr(asset, "content", "") or "")) != p.base_hash:
            raise evoConflict("资产在提案生成后被修改过，请打回后重新生成")
        percent, min_runs = ClampCanary(int(percent or 0), int(min_runs or 0))
        now = now_utc()
        p.status = "canary"
        p.canary = EvoCanary(
            percent=percent,
            min_runs=min_runs,
            status="running",
            auto=bool(auto),
            started_by=int(user_id or 0),
            started_at=now,
            verdict=f"试用中，每组需要 {min_runs} 次运行",
        )
        trimmed_note = str(note or "").strip()
        if trimmed_note != "":
            p.decision_note = trimmed_note
        await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
        stored = await repo_call(
            self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None
        )
        return stored if stored is not None else p

    async def maybeSweepTrials(self, now: Any) -> None:
        trial_m = getattr(self, "trial_m", None)
        if trial_m is None:
            return
        async with trial_m:
            trial_at = getattr(self, "trial_at", None)
            due = _is_zero(trial_at) or (now - trial_at).total_seconds() >= EVO_TRIAL_SWEEP_INTERVAL
            if due:
                self.trial_at = now
        if due:
            await self.sweepTrials(now)

    async def sweepTrials(self, now: Any) -> None:
        from hhcortex.domain.evolution import evo_watch_active

        try:
            canary_list = await repo_call(
                self, "evolution", ("evo_proposals", "EvoProposals"), "", 100, ["canary"], default=[]
            )
            for p in list(canary_list or []):
                await self.sweepCanary(p, now)
            released_list = await repo_call(
                self, "evolution", ("evo_proposals", "EvoProposals"), "", 200, ["released"], default=[]
            )
            for p in list(released_list or []):
                if evo_watch_active(getattr(p, "watch", None)):
                    await self.sweepWatch(p, now)
        except Exception as exc:
            _LOG.warning("evolution trial sweep failed: %s", exc)

    async def trialSample(
        self, project_id: str, run_id: str, asset: EvoAsset
    ) -> tuple[TrialRunSample, bool]:
        from hhcortex.domain.evolution import is_evolution_replay
        from hhcortex.evolution import (
            AssetRunScore,
            RunDurationMs,
            RunTokens,
            RunToolCalls,
        )

        from .runs_helpers import terminal_run_status

        key = f"{project_id}:{asset.kind}:{asset.id}:{run_id}"
        trial_m = getattr(self, "trial_m", None)
        if trial_m is not None:
            async with trial_m:
                cached = self.trial_scores.get(key)
            if cached is not None:
                return cached, cached.score >= 0
        run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
        if run is None:
            return TrialRunSample(), False
        ctx = getattr(run, "execution_context", None)
        if is_evolution_replay(ctx) or await self.runProject(run) != project_id:
            await self.cacheTrialSample(key, TrialRunSample(score=-1))
            return TrialRunSample(), False
        score, ok = AssetRunScore(run, self.assetNodeIDs(run, asset))
        out = TrialRunSample(
            score=int(score),
            tokens=int(RunTokens(run) or 0),
            tools=int(RunToolCalls(run) or 0),
            dur_ms=int(RunDurationMs(run) or 0),
        )
        if terminal_run_status(str(getattr(run, "status", "") or "")):
            await self.cacheTrialSample(key, out if ok else TrialRunSample(score=-1))
        return out, bool(ok)

    async def cacheTrialSample(self, key: str, sample: TrialRunSample) -> None:
        trial_m = getattr(self, "trial_m", None)
        if trial_m is None:
            return
        async with trial_m:
            if len(self.trial_scores) >= EVO_TRIAL_SCORE_CACHE_MAX:
                self.trial_scores = {}
            self.trial_scores[key] = sample

    async def armStats(
        self,
        project_id: str,
        pins: Any,
        hash_value: str,
        asset: EvoAsset,
        limit: int,
    ) -> Any:
        from hhcortex.domain.models import EvoArmStats
        from hhcortex.evolution import AddScore
        from hhcortex.evolution.trial import ArmMetricAcc

        stats = EvoArmStats()
        acc = ArmMetricAcc()
        for pin in list(pins or []):
            if str(getattr(pin, "hash", "") or "") != hash_value:
                continue
            if limit > 0 and stats.runs >= limit:
                break
            sample, ok = await self.trialSample(project_id, str(getattr(pin, "run_id", "") or ""), asset)
            if ok:
                AddScore(stats, sample.score)
                acc.add(sample.tokens, sample.tools, sample.dur_ms)
        acc.apply(stats)
        return stats

    async def endCanary(self, p: Any, now: Any, canary_status: str, verdict: str) -> None:
        from hhcortex.domain.constants import EvoCanaryFailed, EvoProposalFailed

        p.canary.status = canary_status
        p.canary.verdict = verdict
        p.canary.ended_at = now
        p.canary.checked_at = now
        p.status = EvoProposalFailed
        p.error = verdict
        try:
            await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
        except Exception as exc:
            _LOG.warning("evolution trial %s persist: %s", getattr(p, "id", ""), exc)
            return
        if canary_status == EvoCanaryFailed:
            await self.recordSOPProposalOutcome(p, False, verdict, now)

    async def sweepCanary(self, p: Any, now: Any) -> Any:
        from hhcortex.domain.constants import (
            EvoCanaryAborted,
            EvoCanaryFailed,
            EvoCanaryPassed,
        )
        from hhcortex.domain.evolution import (
            content_hash,
            evo_proposal_trial_active,
        )
        from hhcortex.evolution import JudgeCanaryWithPreferences, ProbWorse
        from hhcortex.evolution.trial import TrialRunScanLimit

        if p.canary is None or not evo_proposal_trial_active(p):
            return p
        asset = await self.loadAsset(p.asset_kind, p.asset_id)
        if asset is None:
            await self.endCanary(p, now, EvoCanaryAborted, "资产已删除，试用已终止")
            return p
        if (
            private_evolution_asset(asset, p.project_id) is not None
            or content_hash(str(getattr(asset, "content", "") or "")) != p.base_hash
        ):
            await self.endCanary(
                p,
                now,
                EvoCanaryAborted,
                "试用期间资产在进化流程外被修改，试用已终止，请重新生成提案",
            )
            return p
        before = copy.deepcopy(p.canary)
        pins = await repo_call(
            self,
            "evolution",
            ("asset_pins_between", "AssetPinsBetween"),
            asset.kind,
            asset.id,
            p.canary.started_at,
            None,
            TrialRunScanLimit,
            default=[],
        )
        p.canary.canary = await self.armStats(
            p.project_id, pins, content_hash(str(getattr(p, "candidate_content", "") or "")), asset, 0
        )
        p.canary.control = await self.armStats(p.project_id, pins, p.base_hash, asset, 0)
        p.canary.prob_worse = ProbWorse(p.canary.canary, p.canary.control)
        preferences = await self.proposalPreferences(p)
        status, verdict = JudgeCanaryWithPreferences(_lang_of(p.language), p.canary, preferences)
        p.canary.verdict = verdict
        if status == EvoCanaryFailed:
            await self.endCanary(p, now, EvoCanaryFailed, verdict)
            return p
        if status == EvoCanaryPassed:
            p.canary.status = EvoCanaryPassed
        after = copy.deepcopy(p.canary)
        after.checked_at = before.checked_at
        if after != before:
            p.canary.checked_at = now
            try:
                await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
            except Exception as exc:
                _LOG.warning("evolution trial %s persist: %s", getattr(p, "id", ""), exc)
                return p
            stored = await repo_call(
                self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None
            )
            if stored is not None:
                p = stored
        if p.canary is not None and p.canary.status == EvoCanaryPassed and await self.autoEvolution(asset):
            allowed, reason = await self.proposalAllowsAutoRelease(p)
            if not allowed:
                if p.auto_release_blocked != reason:
                    p.auto_release_blocked = reason
                    try:
                        await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
                    except Exception:
                        pass
                return p
            try:
                released = await self.releaseProposal(p, asset, 0, "L3 自动全量：" + verdict, False)
            except Exception as exc:
                _LOG.warning("evolution trial %s auto release: %s", getattr(p, "id", ""), exc)
                return p
            return released
        return p

    async def sweepWatch(self, p: Any, now: Any) -> Any:
        from hhcortex.domain.constants import EvoWatchDegraded, EvoWatchEnded, EvoWatchHealthy
        from hhcortex.domain.evolution import content_hash, evo_watch_active
        from hhcortex.evolution import JudgeWatchWithHealthyRuns, ProbWorse
        from hhcortex.evolution.trial import (
            TrialRunScanLimit,
            WatchBaselineDays,
            WatchBaselineRuns,
        )

        w = p.watch
        if not evo_watch_active(w):
            return p

        async def save() -> bool:
            nonlocal p, w
            try:
                await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
            except Exception as exc:
                _LOG.warning("evolution watch %s persist: %s", getattr(p, "id", ""), exc)
                return False
            stored = await repo_call(
                self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None
            )
            if stored is not None:
                p = stored
                w = p.watch
            return True

        asset = await self.loadAsset(p.asset_kind, p.asset_id)
        if (
            asset is None
            or private_evolution_asset(asset, p.project_id) is not None
            or content_hash(str(getattr(asset, "content", "") or "")) != w.hash
        ):
            w.status = EvoWatchEnded
            w.verdict = "资产已被修改、回滚或删除，停止观察"
            w.ended_at = now
            w.checked_at = now
            await save()
            return p
        before = copy.deepcopy(w)
        if not w.baseline_ready:
            started = w.started_at if isinstance(w.started_at, dt.datetime) else now
            since = started - dt.timedelta(days=WatchBaselineDays)
            pins = await repo_call(
                self,
                "evolution",
                ("asset_pins_between", "AssetPinsBetween"),
                asset.kind,
                asset.id,
                since,
                w.started_at,
                TrialRunScanLimit,
                default=[],
            )
            w.baseline = await self.armStats(p.project_id, pins, w.prev_hash, asset, WatchBaselineRuns)
            w.baseline_ready = True
        pins = await repo_call(
            self,
            "evolution",
            ("asset_pins_between", "AssetPinsBetween"),
            asset.kind,
            asset.id,
            w.started_at,
            None,
            TrialRunScanLimit,
            default=[],
        )
        w.current = await self.armStats(p.project_id, pins, w.hash, asset, 0)
        w.prob_worse = ProbWorse(w.current, w.baseline)
        started = w.started_at if isinstance(w.started_at, dt.datetime) else now
        age = now - started
        healthy_runs = await self.proposalSOPWatchHealthyRuns(p)
        status, verdict = JudgeWatchWithHealthyRuns(_lang_of(p.language), w, age, healthy_runs)
        w.status = status
        w.verdict = verdict
        if status in (EvoWatchHealthy, EvoWatchEnded):
            w.ended_at = now
        after = copy.deepcopy(w)
        after.checked_at = before.checked_at
        if after != before:
            w.checked_at = now
            if not await save():
                stored = await repo_call(
                    self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None
                )
                return stored if stored is not None else p
        if status != EvoWatchDegraded or not await self.autoEvolution(asset):
            return p
        target = await repo_call(
            self,
            "evolution",
            ("asset_version", "AssetVersion"),
            asset.kind,
            asset.id,
            w.prev_version,
            default=None,
        )
        if target is None:
            return p
        open_proposal = await repo_call(
            self,
            "evolution",
            ("open_evo_proposal_for_asset", "OpenEvoProposalForAsset"),
            asset.kind,
            asset.id,
            default=None,
        )
        if open_proposal is not None:
            _LOG.info(
                "evolution watch %s: auto rollback skipped, proposal %s is open",
                getattr(p, "id", ""),
                getattr(open_proposal, "id", ""),
            )
            return p
        try:
            await self.rollbackTo(asset, target, 0, "L3 自动回滚：" + verdict)
        except Exception as exc:
            _LOG.warning("evolution watch %s auto rollback: %s", getattr(p, "id", ""), exc)
            return p
        stored = await repo_call(
            self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None
        )
        return stored if stored is not None else p

    async def proposalSOPWatchHealthyRuns(self, p: Any) -> int:
        from hhcortex.domain.evolution import EvoAssetAgent, EvoAssetRule
        from hhcortex.evolution import NormalizeSOPBatchSize

        project_id = str(getattr(p, "project_id", "") or "").strip()
        if project_id == "":
            return 0

        async def check_wf(wf_id: str) -> int:
            wf_id = str(wf_id or "").strip()
            if wf_id == "":
                return 0
            pol = await repo_call(
                self,
                "evolution",
                ("evo_sop_policy_stored", "EvoSOPPolicyStored"),
                project_id,
                wf_id,
                default=None,
            )
            if pol is not None and bool(getattr(pol, "enabled", False)):
                return int(NormalizeSOPBatchSize(int(getattr(pol, "batch_size", 0) or 0)))
            return 0

        n = await check_wf(str(getattr(p, "workflow_id", "") or ""))
        if n > 0:
            return n
        finding_id = str(getattr(p, "finding_id", "") or "").strip()
        if finding_id != "":
            finding = await repo_call(
                self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None
            )
            if finding is not None:
                for wf_id in list(getattr(finding, "workflow_ids", None) or []):
                    n = await check_wf(str(wf_id or ""))
                    if n > 0:
                        return n
        policies = await repo_call(
            self, "evolution", ("evo_sop_policies", "EvoSOPPolicies"), project_id, default={}
        )
        if not isinstance(policies, dict):
            return 0
        asset_kind = str(getattr(p, "asset_kind", "") or "")
        asset_id = str(getattr(p, "asset_id", "") or "")
        min_batch = 0
        for wf_id, pol in policies.items():
            if not bool(getattr(pol, "enabled", False)):
                continue
            wf = await repo_call(self, "catalog", ("workflow", "Workflow"), str(wf_id), default=None)
            if wf is None:
                continue
            uses = False
            for node in list(getattr(wf, "nodes", None) or []):
                agent_id = str(_field(node, "agent_id", "") or "")
                if asset_kind == EvoAssetAgent and agent_id == asset_id:
                    uses = True
                    break
                if asset_kind == EvoAssetRule and agent_id != "":
                    ag = await repo_call(
                        self, "catalog", ("agent", "Agent"), agent_id, default=None
                    )
                    if ag is not None:
                        for rid in list(getattr(ag, "rules", None) or []):
                            rid_value = str(_field(rid, "id", rid) or "")
                            if rid_value == asset_id:
                                uses = True
                                break
                if uses:
                    break
            if uses:
                b = int(NormalizeSOPBatchSize(int(getattr(pol, "batch_size", 0) or 0)))
                if min_batch == 0 or b < min_batch:
                    min_batch = b
        return min_batch

    async def rollbackTo(self, asset: EvoAsset, target: Any, user_id: int, note: str) -> Any:
        from hhcortex.domain.evolution import content_hash

        note = str(note or "").strip()
        if note == "":
            note = f"回滚到 v{int(getattr(target, 'version', 0) or 0)}"
        return await repo_call(
            self,
            "evolution",
            ("rollback_evo_asset", "RollbackEvoAsset"),
            asset.kind,
            asset.id,
            content_hash(str(getattr(asset, "content", "") or "")),
            int(getattr(target, "version", 0) or 0),
            int(user_id or 0),
            note,
        )


__all__ = [
    "EVO_TRIAL_SCORE_CACHE_MAX",
    "EVO_TRIAL_SWEEP_INTERVAL",
    "EvolutionTrialMixin",
    "TrialRunSample",
]