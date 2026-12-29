"""Evolution proposal jobs, replay scheduling and sweeps.

This module exposes the shared
``EvoFlowError`` / ``respond_evo_error`` helpers, the test improver hook, and
the ``EvolutionJobsMixin`` used by ``EvolutionHandlers``.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import inspect
import logging
import os
from typing import Any

from starlette.responses import Response

from . import gin_helpers as gh
from .auth_tokens import random_id
from .business_permissions import now_utc, repo_call
from .evolution_measurements import _is_zero_time, evo_replay_measurements
from .evolution_settings import EvoAsset, private_evolution_asset
from .language import contains_han, english_error_message

_LOG = logging.getLogger(__name__)

EVO_PROPOSAL_JOB_TIMEOUT = 15 * 60
EVO_REPLAY_SWEEP_INTERVAL = 20
EVO_DEFAULT_REPLAY_TIMEOUT = 2 * 60 * 60
EVO_DEFAULT_WAIT_GRACE = 30 * 60
EVO_REPLAY_START_GRACE = 5 * 60
EVO_SAMPLE_WINDOW_DAYS = 30


class EvoFlowError(Exception):
    """Flow error carrying an HTTP status."""

    def __init__(self, status: int, msg: str) -> None:
        super().__init__(msg)
        self.status = int(status)
        self.msg = str(msg)


def evoConflict(msg: str) -> EvoFlowError:
    return EvoFlowError(409, msg)


async def respond_evo_error(handler: Any, err: BaseException | None) -> Response:
    if err is None:
        return gh.respond(None)
    from hhcortex.repo import EvoBusyError, EvoParallelError, EvoStaleError

    if isinstance(err, (EvoStaleError, EvoBusyError, EvoParallelError)):
        return gh.json_response({"error": str(err)}, 409)
    if isinstance(err, EvoFlowError):
        return gh.json_response({"error": err.msg}, err.status)
    # Repo/domain errors may carry the same names without importing classes.
    name = type(err).__name__
    if name in ("EvoStaleError", "EvoBusyError", "EvoParallelError"):
        return gh.json_response({"error": str(err)}, 409)
    return gh.respond(err)


# ---------- improver hook ----------

_evo_improve_override: Any = None


def set_evo_improve_for_test(fn: Any) -> None:
    global _evo_improve_override
    _evo_improve_override = fn


def current_evo_improve() -> Any:
    if _evo_improve_override is not None:
        return _evo_improve_override
    return _default_evo_improve


async def _default_evo_improve(ctx: Any, p: Any, system: str, prompt: str, user: Any) -> str:
    """Best-effort bridge to the assistant CLI runner (owned by another lane)."""
    payload = {
        "prompt": prompt,
        "model": str(getattr(p, "model", "") or ""),
        "system_prompt": system,
        "user_id": int(getattr(user, "id", 0) or 0),
        "review_only": True,
    }
    modules = (
        "hhcortex.httpapi.assistant_process",
        "hhcortex.httpapi.assistant",
        "hhcortex.httpapi.assistant_cli",
        "hhcortex.httpapi.assistant_native_approval",
        "hhcortex.httpapi.assistant_engine_cli",
    )
    last_err: Any = None
    for module_name in modules:
        try:
            module = __import__(module_name, fromlist=["run_assistant_cli"])
        except Exception:
            continue
        fn = getattr(module, "run_assistant_cli", None)
        if not callable(fn):
            continue
        try:
            result = fn(payload, user, None)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            last_err = exc
            continue
        if isinstance(result, tuple):
            raw = result[0] if result else ""
            err = result[2] if len(result) > 2 else None
            if err is not None:
                raise RuntimeError(str(err))
            if len(result) > 1 and result[1] is None and len(result) == 2:
                raw = result[0]
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            return str(raw or "")
        if isinstance(result, (bytes, bytearray)):
            result = result.decode("utf-8", errors="replace")
        return str(result or "")
    if last_err is not None:
        raise RuntimeError(str(last_err))
    raise RuntimeError("assistant CLI runner is not available")


async def _call_improve(
    handler: Any,
    p: Any,
    system: str,
    prompt: str,
    user: Any,
    timeout: float | None = None,
) -> tuple[str, BaseException | None]:
    fn = current_evo_improve()
    ctx = _ImproveContext(str(getattr(p, "language", "") or "zh"))
    args = (ctx, p, system, prompt, user)
    try:
        params = inspect.signature(fn).parameters
        positional = [
            param
            for param in params.values()
            if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(positional) == 4:
            call_args = (p, system, prompt, user)
        elif len(positional) <= 3:
            call_args = (p, prompt, user)
        else:
            call_args = args
    except (TypeError, ValueError):
        call_args = args

    async def invoke() -> Any:
        result = fn(*call_args)
        if inspect.isawaitable(result):
            result = await result
        return result

    try:
        if timeout is not None:
            result = await asyncio.wait_for(invoke(), timeout=timeout)
        else:
            result = await invoke()
    except TimeoutError:
        return "", TimeoutError("context deadline exceeded")
    except Exception as exc:
        return "", exc
    if isinstance(result, tuple):
        if len(result) >= 2:
            raw, err = result[0], result[1]
        else:
            raw, err = (result[0] if result else ""), None
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return str(raw or ""), err
    return str(result or ""), None


class _ImproveContext:
    def __init__(self, language: str) -> None:
        self.language = language


# ---------- durations ----------


def evo_duration_env_seconds(name: str, fallback: float) -> float:
    raw = (os.environ.get(name, "") or "").strip()
    if raw == "":
        return float(fallback)
    try:
        from hhcortex.domain.run import parse_go_duration

        ns = int(parse_go_duration(raw))
    except Exception:
        return float(fallback)
    if ns <= 0:
        return float(fallback)
    return ns / 1_000_000_000.0


def format_go_duration(seconds: float) -> str:
    """Format whole-second durations for display."""
    ns = round(float(seconds) * 1_000_000_000)
    if ns == 0:
        return "0s"
    sign = ""
    if ns < 0:
        sign = "-"
        ns = -ns
    if ns < 1_000:
        return f"{sign}{ns}ns"
    if ns < 1_000_000:
        return f"{sign}{_trim_float(ns / 1_000)}µs"
    if ns < 1_000_000_000:
        return f"{sign}{_trim_float(ns / 1_000_000)}ms"
    total_s = ns // 1_000_000_000
    rem = ns % 1_000_000_000
    hours = total_s // 3600
    minutes = (total_s % 3600) // 60
    secs = total_s % 60
    if rem == 0:
        sec_text = f"{secs}s"
    else:
        frac = f"{rem:09d}".rstrip("0")
        sec_text = f"{secs}.{frac}s"
    if hours > 0:
        return f"{sign}{hours}h{minutes}m{sec_text}"
    if minutes > 0:
        return f"{sign}{minutes}m{sec_text}"
    return f"{sign}{sec_text}"


def _trim_float(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _as_td(seconds: float) -> dt.timedelta:
    return dt.timedelta(seconds=float(seconds))


def _elapsed_seconds(now: dt.datetime, then: dt.datetime | None) -> float:
    if _is_zero_time(then):
        return float("inf")
    assert isinstance(then, dt.datetime)
    return (now - then).total_seconds()


def _engine_method(engine: Any, *names: str) -> Any:
    for name in names:
        fn = getattr(engine, name, None)
        if callable(fn):
            return fn
    return None


async def _call_engine(handler: Any, names: tuple[str, ...], *args: Any) -> tuple[Any, BaseException | None]:
    engine = getattr(handler, "engine", None)
    if engine is None:
        engine = getattr(getattr(handler, "server", None), "engine", None)
    fn = _engine_method(engine, *names)
    if fn is None:
        return None, None
    try:
        result = fn(*args)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:
        return None, exc
    return result, None


def _spawn(handler: Any, coro: Any) -> asyncio.Task:
    loop = asyncio.get_running_loop()
    task = loop.create_task(coro)
    tasks = getattr(handler, "_background_tasks", None)
    if tasks is None:
        tasks = set()
        handler._background_tasks = tasks
    tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        tasks.discard(t)
        try:
            exc = t.exception()
        except (asyncio.CancelledError, Exception):
            return
        if exc is not None:
            _LOG.warning("evolution background job failed: %s", exc)

    task.add_done_callback(_done)
    return task


class EvolutionJobsMixin:
    """Proposal job/replay/sweep helpers attached to EvolutionHandlers."""

    # ---------- finding helpers ----------

    async def findingForAsset(self, lang: str, project_id: str, asset: EvoAsset) -> tuple[Any, bool]:
        from hhcortex.domain.constants import EvoLevelPropose
        from hhcortex.evolution import Diagnose

        existing = await repo_call(
            self,
            "evolution",
            ("active_evo_finding_for_asset", "ActiveEvoFindingForAsset"),
            project_id,
            asset.kind,
            asset.id,
            default=None,
        )
        if existing is not None:
            return existing, True
        days = 14
        runs = await self.loadWindowRuns(project_id, days, 120)

        def level_override(kind: str, asset_id: str) -> int | None:
            if kind == asset.kind and asset_id == asset.id:
                return EvoLevelPropose
            return None

        inp = await self.diagnoseInput(project_id, days, runs, level_override)
        inp.language = lang
        found = Diagnose(inp)
        for f in found:
            if (
                str(getattr(f, "asset_kind", "") or "") == asset.kind
                and str(getattr(f, "asset_id", "") or "") == asset.id
            ):
                f.id = "evf-" + random_id()
                try:
                    await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), f)
                except Exception:
                    return None, False
                return f, True
        return None, False

    def launchProposalJob(self, p: Any, finding: Any, user: Any) -> None:
        try:
            _spawn(self, self.runProposalJob(p, finding, user))
        except RuntimeError:
            _LOG.warning("evolution proposal %s: no running loop", getattr(p, "id", ""))

    async def failProposal(self, p: Any, msg: str) -> None:
        current = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
        if current is None:
            return
        if current.status not in ("drafting", "validating"):
            return
        current.status = "failed"
        current.error = msg
        if current.language == "en" and contains_han(msg):
            current.error = english_error_message(msg, 500)
        if not current.candidate_content:
            from hhcortex.locale import text as ltext

            current.title = ltext(current.language or "zh", "提案生成失败", "Proposal generation failed")
        try:
            await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), current)
        except Exception as exc:
            _LOG.warning("evolution proposal %s fail persist: %s", current.id, exc)

    # ---------- proposal generation job ----------

    async def runProposalJob(self, p: Any, finding: Any, user: Any) -> None:
        from hhcortex.domain.evolution import content_hash
        from hhcortex.evolution import (
            BuildEvidenceWithTools,
            BuildImproverPrompt,
            CandidateReview,
            ParseCandidate,
            StaticCheck,
        )

        lang = str(getattr(p, "language", "") or "zh")
        timeout = EVO_PROPOSAL_JOB_TIMEOUT
        deadline = timeout

        async def guard(coro: Any) -> Any:
            return await asyncio.wait_for(coro, timeout=deadline)

        try:
            try:
                await asyncio.wait_for(self.jobs.acquire(), timeout=deadline)
            except TimeoutError:
                await self.failProposal(p, "提案排队超时")
                return
            try:
                current = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
                if current is None or current.status != "drafting":
                    return
                p = current
                asset = await self.loadAsset(p.asset_kind, p.asset_id)
                if asset is None:
                    await self.failProposal(p, "资产已删除")
                    return
                plans = await self.planReplays(p, finding, asset)
                engine = getattr(self, "engine", None)
                validate = getattr(engine, "validate_evolution_replay", None)
                for plan in plans:
                    if not callable(validate):
                        break
                    try:
                        res = validate(plan.run)
                        if inspect.isawaitable(res):
                            await res
                    except Exception as exc:
                        await self.failProposal(p, "样本 " + str(plan.run.id) + " 不可回放：" + str(exc))
                        return
                evidence = []
                for plan in plans:
                    if plan.group != "diagnosis":
                        continue
                    tools = await repo_call(
                        self, "runs", ("sop_detection_tools", "SOPDetectionTools"), plan.run.id, 120, default=None
                    )
                    evidence.append(BuildEvidenceWithTools(plan.run, finding, list(tools or [])))
                if not evidence:
                    await self.failProposal(
                        p, "没有可回放的样本（样本运行可能已删除、仍在运行，或不属于可回放的 LOOP）"
                    )
                    return
                system, prompt = BuildImproverPrompt(
                    lang,
                    asset.kind,
                    asset.name,
                    asset.content,
                    finding,
                    evidence,
                    await self.experienceLines(p),
                )
                raw, err = await _call_improve(self, p, system, prompt, user, timeout=deadline)
                if err is not None:
                    await self.failProposal(p, "改进器调用失败：" + str(err))
                    return
                try:
                    candidate = ParseCandidate(raw)
                except Exception as exc:
                    await self.failProposal(p, str(exc))
                    return
                try:
                    StaticCheck(asset.content, candidate.content)
                except Exception as exc:
                    await self.failProposal(p, "静态检查未通过：" + str(exc))
                    return
                latest = await self.loadAsset(p.asset_kind, p.asset_id)
                if latest is None or content_hash(latest.content) != p.base_hash:
                    await self.failProposal(p, "生成期间资产被修改过，请重新生成")
                    return
                fresh = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
                if fresh is not None:
                    if fresh.status != "drafting":
                        return
                    p = fresh
                p.title = candidate.title
                p.rationale = candidate.rationale
                p.candidate_content = candidate.content
                p.review = CandidateReview(candidate, p.base_content, evidence)
                p.expected_replays = len(plans)
                p.status = "validating"
                try:
                    await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
                except Exception as exc:
                    await self.failProposal(p, str(exc))
                    return
                from hhcortex.domain.models import EvoAssetOverride

                overrides = EvoAssetOverride()
                if asset.kind == "agent":
                    overrides.agent_prompts = {asset.id: candidate.content}
                else:
                    overrides.rule_contents = {asset.id: candidate.content}
                for plan in plans:
                    await self.startReplay(p, plan, asset, overrides, user)
                await self.sweepProposal(p, now_utc())
            finally:
                self.jobs.release()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOG.exception("evolution proposal %s job failed", getattr(p, "id", ""))
            await self.failProposal(p, f"提案任务异常：{exc}")

    async def planReplays(self, p: Any, finding: Any, asset: EvoAsset) -> list[Any]:
        from hhcortex.domain.evolution import is_evolution_replay
        from hhcortex.evolution import (
            MaxDiagnosisSamples,
            MaxHoldoutSamples,
            MaxRegressionSamples,
            PlanSamples,
            RunScore,
            feedback_sample,
        )

        failing: list[Any] = []
        max_failing = MaxDiagnosisSamples + MaxHoldoutSamples + 2
        for raw_id in list(getattr(finding, "sample_run_ids", None) or []):
            if len(failing) >= max_failing:
                break
            run = await repo_call(self, "runs", ("run_state", "RunState"), str(raw_id or ""), default=None)
            if run is None or await self.runProject(run) != p.project_id:
                continue
            if is_evolution_replay(getattr(run, "execution_context", None)):
                continue
            score = RunScore(run)
            if score in (0, 1) or feedback_sample(run, finding):
                failing.append(run)
        pinned: list[Any] = []
        samples = await repo_call(self, "evolution", ("evo_samples", "EvoSamples"), p.project_id, default=None)
        for sample in list(samples or []):
            run = await repo_call(
                self, "runs", ("run_state", "RunState"), str(getattr(sample, "run_id", "") or ""), default=None
            )
            if (
                run is not None
                and await self.runProject(run) == p.project_id
                and self.runUsesAsset(run, asset)
                and RunScore(run) == 2
            ):
                pinned.append(run)
        succeeded: list[Any] = []
        seen: dict[str, bool] = {}

        def consider(run: Any) -> None:
            if (
                seen.get(str(run.id))
                or self.runProjectSync(run) not in ("", p.project_id)
                or is_evolution_replay(getattr(run, "execution_context", None))
                or RunScore(run) != 2
                or not self.runUsesAsset(run, asset)
            ):
                return
            seen[str(run.id)] = True
            succeeded.append(run)

        async def consider_async(run: Any) -> None:
            if (
                seen.get(str(run.id))
                or await self.runProject(run) != p.project_id
                or is_evolution_replay(getattr(run, "execution_context", None))
                or RunScore(run) != 2
                or not self.runUsesAsset(run, asset)
            ):
                return
            seen[str(run.id)] = True
            succeeded.append(run)

        since = now_utc() - dt.timedelta(days=EVO_SAMPLE_WINDOW_DAYS)
        pinned_ids = await repo_call(
            self, "evolution", ("run_ids_pinned_to", "RunIDsPinnedTo"), asset.kind, asset.id, since, 40, default=None
        )
        for run_id in list(pinned_ids or []):
            run = await repo_call(self, "runs", ("run_state", "RunState"), str(run_id or ""), default=None)
            if run is not None:
                await consider_async(run)
        if len(succeeded) < MaxRegressionSamples:
            for run in await self.loadWindowRuns(p.project_id, EVO_SAMPLE_WINDOW_DAYS, 60):
                await consider_async(run)
        _ = consider
        return PlanSamples(failing, succeeded, pinned)

    def runProjectSync(self, run: Any) -> str:
        ctx = getattr(run, "execution_context", None)
        return str(getattr(ctx, "project_id", "") or "").strip()

    def runUsesAsset(self, run: Any, asset: EvoAsset) -> bool:
        if len(self.assetNodeIDs(run, asset)) > 0:
            return True
        if asset.kind == "rule" and asset.rule is not None and bool(getattr(asset.rule, "global_", False)):
            for wid in list(getattr(asset.rule, "workflow_ids", None) or []):
                if str(wid or "").strip() == str(getattr(run, "workflow_id", "") or ""):
                    return True
        return False

    def assetNodeIDs(self, run: Any, asset: EvoAsset) -> dict[str, bool]:
        out: dict[str, bool] = {}
        snapshot = getattr(run, "workflow_snapshot", None)
        nodes = list(getattr(snapshot, "nodes", None) or [])
        skip_types = ("script", "command", "approval", "sop")
        for node in nodes:
            agent_id = str(getattr(node, "agent_id", "") or "")
            node_type = str(getattr(node, "type", "") or "")
            if agent_id == "" or node_type in skip_types:
                continue
            node_id = str(getattr(node, "id", "") or "")
            if asset.kind == "agent" and agent_id == asset.id:
                out[node_id] = True
            if asset.kind == "rule":
                agent = self._sync_agent(agent_id)
                if agent is not None:
                    for rule_id in list(getattr(agent, "rules", None) or []):
                        if str(rule_id or "") == asset.id:
                            out[node_id] = True
        if asset.kind == "rule" and asset.rule is not None and bool(getattr(asset.rule, "global_", False)) and len(out) == 0:
            for wid in list(getattr(asset.rule, "workflow_ids", None) or []):
                if str(wid or "").strip() != str(getattr(run, "workflow_id", "") or ""):
                    continue
                for node in nodes:
                    agent_id = str(getattr(node, "agent_id", "") or "")
                    node_type = str(getattr(node, "type", "") or "")
                    if agent_id != "" and node_type not in skip_types:
                        out[str(getattr(node, "id", "") or "")] = True
        return out

    def _sync_agent(self, agent_id: str) -> Any:
        cache = getattr(self, "_agent_cache", None) or {}
        agent = cache.get(agent_id)
        if agent is not None:
            return agent
        # Fall back to any cached list.
        agents = getattr(self, "_agents_cache", None) or {}
        return agents.get(agent_id)

    async def experienceLines(self, p: Any) -> list[str]:
        from hhcortex.domain.evolution import trim_evo_text
        from hhcortex.locale import text as ltext

        lang = str(getattr(p, "language", "") or "zh")
        lines: list[str] = []
        released = await repo_call(
            self,
            "evolution",
            ("evo_proposals", "EvoProposals"),
            p.project_id,
            30,
            ["released"],
            default=None,
        )
        for prior in list(released or []):
            if str(getattr(prior, "asset_kind", "") or "") != p.asset_kind or prior.id == p.id:
                continue
            lines.append(
                ltext(lang, "[有效经验] ", "[Released change] ")
                + str(getattr(prior, "title", "") or "")
                + ltext(lang, "：", ": ")
                + trim_evo_text(str(getattr(prior, "rationale", "") or ""), 180)
            )
            if len(lines) >= 4:
                break
        negatives: list[Any] = []
        for status in ("failed", "rejected"):
            items = await repo_call(
                self,
                "evolution",
                ("evo_proposals", "EvoProposals"),
                p.project_id,
                30,
                [status],
                default=None,
            )
            negatives.extend(list(items or []))
        neg_count = 0
        seen: dict[str, bool] = {}

        def add_negative(prior: Any) -> bool:
            nonlocal neg_count
            if prior.id == p.id or seen.get(str(prior.id)):
                return False
            seen[str(prior.id)] = True
            summary = getattr(prior, "summary", None)
            reason = str(getattr(prior, "decision_note", "") or "") or str(
                getattr(summary, "verdict", "") or ""
            ) or str(getattr(prior, "error", "") or "")
            if reason.strip() == "" or str(getattr(prior, "title", "") or "").strip() == "":
                return False
            if not str(getattr(prior, "candidate_content", "") or ""):
                return False
            body = str(getattr(prior, "title", "") or "")
            rationale = trim_evo_text(str(getattr(prior, "rationale", "") or ""), 90)
            if rationale:
                body += ltext(lang, "（%s）", " (%s)") % rationale
            lines.append(
                ltext(lang, "[避免重复失败] ", "[Failed change] ")
                + body
                + ltext(lang, " -> 未通过/被打回原因：", ". Failure or rejection reason: ")
                + trim_evo_text(reason, 120)
            )
            neg_count += 1
            return neg_count >= 3

        for prior in negatives:
            if str(getattr(prior, "asset_kind", "") or "") != p.asset_kind:
                continue
            if str(getattr(prior, "asset_id", "") or "") != p.asset_id:
                continue
            if add_negative(prior):
                break
        if neg_count < 3:
            for prior in negatives:
                if str(getattr(prior, "asset_kind", "") or "") != p.asset_kind:
                    continue
                if add_negative(prior):
                    break
        return lines

    async def proposalPreferences(self, p: Any) -> list[str] | None:
        from hhcortex.evolution import NormalizeSOPPreferences

        prefs = list(getattr(p, "preferences", None) or [])
        if prefs:
            return NormalizeSOPPreferences(prefs)
        if str(getattr(p, "workflow_id", "") or "").strip():
            policy = await repo_call(
                self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), p.project_id, p.workflow_id, default=None
            )
            if policy is not None:
                return NormalizeSOPPreferences(list(getattr(policy, "preferences", None) or []))
        return None

    async def resolveRefineActor(self, p: Any) -> tuple[Any, str, bool]:
        wf = None
        if str(getattr(p, "workflow_id", "") or "").strip():
            wf = await repo_call(self, "catalog", ("workflow", "Workflow"), p.workflow_id, default=None)
        if int(getattr(p, "created_by", 0) or 0) > 0:
            user = await repo_call(self, "users", ("user", "User"), p.created_by, default=None)
            if user is None:
                return None, "", False
            login = str(getattr(user, "login_name", "") or "").strip()
            is_admin = False
            if login:
                is_admin = bool(
                    await repo_call(self, "users", ("is_platform_admin", "IsPlatformAdmin"), login, default=False)
                )
            if not is_admin:
                from hhcortex.httpapi.project_access import project_member_writes

                if not await project_member_writes(self.store, p.project_id, getattr(user, "id", 0)):
                    return None, "", False
            from .evolution_sop import evoAutoAllowSharedKey

            allow_shared = str(getattr(p, "workflow_id", "") or "") != "" and evoAutoAllowSharedKey()
            actor, model, err = await self.sopModelCredentials(user, p.model, wf, allow_shared)
            if err is not None:
                return None, "", False
            return actor, model, True
        if str(getattr(p, "workflow_id", "") or "").strip():
            policy = await repo_call(
                self, "evolution", ("evo_sop_policy", "EvoSOPPolicy"), p.project_id, p.workflow_id, default=None
            )
            if policy is not None:
                if p.model:
                    policy.model = p.model
                actor, model, ok = await self.resolveSOPActorUser(policy, wf)
                return actor, model, ok
        return None, "", False

    # ---------- replay jobs ----------

    async def startReplay(self, p: Any, plan: Any, asset: EvoAsset, overrides: Any, user: Any) -> None:
        from hhcortex.domain.constants import RunPurposeEvolutionReplay
        from hhcortex.evolution import ReplayRepositories, RunScore

        fresh = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
        if fresh is None or fresh.status != "validating":
            return
        source = plan.run
        now = now_utc()
        replay = _new_replay(
            proposal_id=p.id,
            project_id=p.project_id,
            group=plan.group,
            source=source,
            score=RunScore(source),
            overrides=overrides,
            started_at=now,
        )
        try:
            await repo_call(self, "evolution", ("put_evo_replay", "PutEvoReplay"), replay)
        except Exception as exc:
            _LOG.warning("evolution replay %s create: %s", replay.id, exc)
            return
        exec_ctx = _new_exec_context(
            project_id=p.project_id,
            language=str(getattr(p, "language", "") or "zh"),
            user_id=int(getattr(user, "id", 0) or 0),
            purpose=RunPurposeEvolutionReplay,
            replay_id=replay.id,
        )
        engine = getattr(self, "engine", None)
        starter = getattr(engine, "start_evolution_replay", None)
        shaped = self.assetNodeIDs(source, asset)
        try:
            if not callable(starter):
                raise RuntimeError("evolution replay engine is not available")
            result = starter(source, ReplayRepositories(source, replay.id), exec_ctx, shaped)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            replay.status = "error"
            replay.outcome = "blocked"
            replay.error = "回放启动失败：" + str(exc)
            replay.finished_at = now
            await repo_call(self, "evolution", ("put_evo_replay", "PutEvoReplay"), replay, default=None)
            return
        run = result[0] if isinstance(result, tuple) and result else result
        reused = result[1] if isinstance(result, tuple) and len(result) > 1 else []
        if run is None:
            replay.status = "error"
            replay.outcome = "blocked"
            replay.error = "回放启动失败：未返回运行"
            replay.finished_at = now
            await repo_call(self, "evolution", ("put_evo_replay", "PutEvoReplay"), replay, default=None)
            return
        replay.run_id = str(getattr(run, "id", "") or "")
        replay.status = str(getattr(run, "status", "") or "") or "running"
        replay.reused_nodes = [str(x) for x in list(reused or [])]
        replay.source_measurements = evo_replay_measurements(source, replay.reused_nodes)
        current = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
        if current is None or current.status != "validating":
            await _cancel_run(self, replay.run_id)
            blockReplay(replay, now, "提案已结束，回放已停止")
        await repo_call(self, "evolution", ("put_evo_replay", "PutEvoReplay"), replay, default=None)

    async def startReplayMonitor(self) -> None:
        while True:
            try:
                await self.maybeSweepSOPBatches(now_utc())
                await self.sweepReplays(now_utc())
                await self.maybeSweepTrials(now_utc())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning("evolution replay monitor: %s", exc)
            await asyncio.sleep(EVO_REPLAY_SWEEP_INTERVAL)

    async def sweepReplays(self, now: Any) -> None:
        timeout = evo_duration_env_seconds("AGENTFLOW_EVOLUTION_REPLAY_TIMEOUT", EVO_DEFAULT_REPLAY_TIMEOUT)
        drafting = await repo_call(
            self, "evolution", ("evo_proposals", "EvoProposals"), "", 100, ["drafting"], default=None
        )
        for p in list(drafting or []):
            updated = getattr(p, "updated_at", None)
            if _is_zero_time(updated) or _elapsed_seconds(now, updated) > timeout + 60:
                await self.failProposal(p, "提案生成已超时或执行进程已中断，请手动重试")
        validating = await repo_call(
            self, "evolution", ("evo_proposals", "EvoProposals"), "", 100, ["validating"], default=None
        )
        for p in list(validating or []):
            await self.sweepProposal(p, now)

    async def cancelReplays(self, p: Any) -> None:
        now = now_utc()
        replays = await repo_call(self, "evolution", ("evo_replays", "EvoReplays"), p.id, default=None)
        for r in list(replays or []):
            if str(getattr(r, "outcome", "") or "") != "":
                continue
            if str(getattr(r, "run_id", "") or "") != "":
                await _cancel_run(self, str(r.run_id))
            blockReplay(r, now, "提案已打回，回放已停止")
            await repo_call(self, "evolution", ("put_evo_replay", "PutEvoReplay"), r, default=None)

    async def sweepProposal(self, p: Any, now: Any) -> Any:
        from hhcortex.domain.evolution import content_hash, trim_evo_text
        from hhcortex.evolution import (
            EvaluateRunAssertionsForSource,
            Outcome,
            ReplayWaiting,
            RunScore,
            ScoreRunProcess,
            SummarizeWithPreferences,
        )

        fresh = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
        if fresh is not None:
            p = fresh
        if p.status != "validating":
            return p
        timeout = evo_duration_env_seconds("AGENTFLOW_EVOLUTION_REPLAY_TIMEOUT", EVO_DEFAULT_REPLAY_TIMEOUT)
        grace = evo_duration_env_seconds("AGENTFLOW_EVOLUTION_WAIT_GRACE", EVO_DEFAULT_WAIT_GRACE)
        asset = await self.loadAsset(p.asset_kind, p.asset_id)
        asset_ok = asset is not None
        sop_assertions = await self.proposalSOPAssertions(p)
        sop_baseline = await self.proposalSOPBaseline(p)
        replays = list(
            await repo_call(self, "evolution", ("evo_replays", "EvoReplays"), p.id, default=None) or []
        )
        if len(replays) < int(getattr(p, "expected_replays", 0) or 0):
            updated = getattr(p, "updated_at", None)
            if not _is_zero_time(updated) and _elapsed_seconds(now, updated) > timeout:
                p.status = "failed"
                p.error = "回放样本未全部创建，已超时停止"
                await self.failProposal(p, p.error)
            return p
        for r in replays:
            if str(getattr(r, "outcome", "") or "") != "":
                continue
            before_status = r.status
            before_outcome = r.outcome
            before_waiting = r.waiting_since
            if not str(getattr(r, "run_id", "") or ""):
                started_at = r.started_at
                if _is_zero_time(started_at) or _elapsed_seconds(now, started_at) > EVO_REPLAY_START_GRACE:
                    blockReplay(r, now, "回放没有启动")
            else:
                run = await repo_call(self, "runs", ("run_state", "RunState"), r.run_id, default=None)
                if run is None:
                    blockReplay(r, now, "回放运行已被删除")
                else:
                    r.status = str(getattr(run, "status", "") or "")
                    score = RunScore(run)
                    if score >= 0:
                        r.score = score
                        r.replay_measurements = evo_replay_measurements(
                            run, list(getattr(r, "reused_nodes", None) or [])
                        )
                        r.finished_at = now
                        if str(getattr(run, "status", "") or "") == "cancelled":
                            blockReplay(r, now, str(r.error or "") or "回放运行被取消")
                        else:
                            ok_src = False
                            src_run = None
                            if len(sop_assertions) > 0:
                                rep = EvaluateRunAssertionsForSource(run, r.source_run_id, sop_assertions)
                                r.assertion_report = rep
                                if rep.configured and not rep.all_passed:
                                    src_run = await repo_call(
                                        self, "runs", ("run_state", "RunState"), r.source_run_id, default=None
                                    )
                                    ok_src = src_run is not None
                                    if ok_src:
                                        src_rep = EvaluateRunAssertionsForSource(
                                            src_run, r.source_run_id, sop_assertions
                                        )
                                        if src_rep.configured and not src_rep.all_passed:
                                            blockReplay(
                                                r,
                                                now,
                                                "结果验收规则在原运行上同样未通过（请检查规则配置）："
                                                + formatFailedAssertionReasons(rep),
                                            )
                                            _persist_if_changed(
                                                await self._persist_replay_if_changed(
                                                    r, before_status, before_outcome, before_waiting
                                                )
                                            )
                                            continue
                                    r.score = 0
                                    r.outcome = "regressed"
                                    r.error = "结果验收未通过：" + formatFailedAssertionReasons(rep)
                            if str(getattr(r, "outcome", "") or "") == "" or str(r.outcome) == "":
                                r.replay_process_score = ScoreRunProcess(run, sop_baseline)
                                if ok_src or src_run is None:
                                    src_run = src_run or await repo_call(
                                        self, "runs", ("run_state", "RunState"), r.source_run_id, default=None
                                    )
                                if src_run is not None:
                                    r.source_process_score = ScoreRunProcess(src_run, sop_baseline)
                                r.outcome = Outcome(int(r.source_score or 0), score)
                                if asset_ok and r.outcome == "regressed" and evoFeedbackSampleGroup(r):
                                    node, verdict = self.deliberateAssetVerdict(run, asset)
                                    if node != "":
                                        r.outcome = "changed"
                                        r.error = (
                                            "「" + node + "」按新正文给出阻断结论：" + trim_evo_text(verdict, 160)
                                        )
                                    else:
                                        note = self.assetRework(run, asset)
                                        if note != "" and str(getattr(run, "status", "") or "") == "succeeded":
                                            r.outcome = "changed"
                                            r.error = note
                            if str(r.outcome) == "" and ReplayWaiting(run):
                                if asset_ok and evoFeedbackSampleGroup(r):
                                    node, verdict = self.deliberateAssetVerdict(run, asset)
                                    if node != "":
                                        await _cancel_run(self, str(run.id))
                                        r.status = "cancelled"
                                        r.score = 0
                                        r.finished_at = now
                                        r.waiting_since = None
                                        r.outcome = "changed"
                                        r.error = (
                                            "「" + node + "」按新正文返工后仍给出阻断结论："
                                            + trim_evo_text(verdict, 160)
                                        )
                                if str(r.outcome) == "":
                                    if asset_ok and await self.autoApproveReplayGates(r, run, asset):
                                        r.status = "running"
                                        r.waiting_since = None
                                    else:
                                        r.status = "waiting"
                                        if _is_zero_time(r.waiting_since):
                                            r.waiting_since = now
                                        elif _elapsed_seconds(now, r.waiting_since) > grace:
                                            await _cancel_run(self, str(run.id))
                                            blockReplay(
                                                r,
                                                now,
                                                "回放停在人工节点超过 " + format_go_duration(grace) + "，已停止",
                                            )
                            elif str(r.outcome) == "":
                                r.waiting_since = None
                                started = r.started_at
                                if not _is_zero_time(started) and _elapsed_seconds(now, started) > timeout:
                                    await _cancel_run(self, str(run.id))
                                    blockReplay(
                                        r, now, "回放超过 " + format_go_duration(timeout) + "，已停止"
                                    )
            await self._persist_replay_if_changed(r, before_status, before_outcome, before_waiting)
        summary = SummarizeWithPreferences(
            str(getattr(p, "language", "") or "zh"), replays, await self.proposalPreferences(p)
        )
        changed = _summary_wire(summary) != _summary_wire(p.summary)
        p.summary = summary
        launch_refine = False
        refine_actor: Any = None
        if summary.total == 0 or summary.finished == summary.total:
            changed = True
            if summary.passed:
                p.status = "pending"
            elif (
                summary.total > summary.blocked
                and int(p.refine_round or 0) < 1
                and asset_ok
                and content_hash(asset.content) == p.base_hash
                and str(getattr(p, "finding_id", "") or "").strip() != ""
            ):
                budget = await self.projectBudgetStatus(p.project_id, now)
                if budget.exceeded:
                    p.status = "failed"
                    p.error = summary.verdict + "（" + budget.reason + "，已跳过自动反思修正）"
                else:
                    actor, model, ok = await self.resolveRefineActor(p)
                    if ok:
                        from hhcortex.domain.models import EvoRefineAttempt

                        p.model = model
                        p.refine_history = list(p.refine_history or []) + [
                            EvoRefineAttempt(
                                round=int(p.refine_round or 0) + 1,
                                title=p.title,
                                rationale=p.rationale,
                                verdict=summary.verdict,
                                candidate_content=p.candidate_content,
                                summary=summary,
                                finished_at=now,
                            )
                        ]
                        p.refine_round = int(p.refine_round or 0) + 1
                        p.status = "drafting"
                        from hhcortex.domain.models import EvoReplaySummary

                        p.summary = EvoReplaySummary()
                        p.error = ""
                        launch_refine = True
                        refine_actor = actor
                    else:
                        p.status = "failed"
                        p.error = summary.verdict
            else:
                p.status = "failed"
                p.error = summary.verdict
        if changed:
            try:
                await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
            except Exception as exc:
                _LOG.warning("evolution proposal %s persist: %s", p.id, exc)
                return await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=p)
            stored = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
            if stored is not None:
                p = stored
            if launch_refine:
                replays_copy = list(replays)
                _spawn(self, self.refineProposalJob(p, replays_copy, refine_actor))
                return p
            if p.status == "failed" and (
                summary.total > summary.blocked or summary.assertions_failed > 0
            ):
                await self.recordSOPProposalOutcome(p, False, p.error, now)
            should_semantic_judge = (
                p.status == "pending"
                and p.semantic_judge is None
                and summary.assertions_failed == 0
                and -5 < summary.process_delta < 5
            )
            if p.status == "pending" and asset_ok and await self.autoEvolution(asset):
                allowed, reason = await self.proposalAllowsAutoRelease(p)
                if not allowed:
                    p.auto_release_blocked = reason
                    await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p, default=None)
                else:
                    try:
                        p = await self.startCanary(p, asset, 0, 0, 0, "L3 自动开始试用", True)
                    except Exception as exc:
                        _LOG.warning("evolution proposal %s auto trial: %s", p.id, exc)
            if should_semantic_judge:
                actor, model, ok = await self.resolveRefineActor(p)
                if ok:
                    replays_copy = list(replays)
                    _spawn(self, self.attachSemanticJudge(p.id, replays_copy, actor, model))
        p.replays = replays
        return p

    async def _persist_replay_if_changed(
        self, r: Any, before_status: str, before_outcome: str, before_waiting: Any
    ) -> None:
        if (
            before_status != r.status
            or before_outcome != r.outcome
            or not _same_time(before_waiting, getattr(r, "waiting_since", None))
        ):
            try:
                await repo_call(self, "evolution", ("put_evo_replay", "PutEvoReplay"), r)
            except Exception as exc:
                _LOG.warning("evolution replay %s persist: %s", r.id, exc)

    # ---------- deliberate verdict / rework / auto-approval ----------

    def deliberateAssetVerdict(self, run: Any, asset: EvoAsset) -> tuple[str, str]:
        nodes = getattr(run, "nodes", None) or {}
        for node_id in self.assetNodeIDs(run, asset):
            nr = nodes.get(node_id)
            if nr is None:
                continue
            status = str(getattr(nr, "status", "") or "")
            if status not in ("failed", "waiting_approval"):
                continue
            gate = getattr(nr, "gate_result", None)
            if gate is None:
                continue
            if str(getattr(gate, "decision", "") or "") not in ("fail", "rework"):
                continue
            verdict = first_non_empty(
                str(getattr(gate, "reason", "") or ""), str(getattr(gate, "summary", "") or "")
            )
            return evoNodeName(run, node_id), verdict
        return "", ""

    def assetRework(self, run: Any, asset: EvoAsset) -> str:
        nodes = getattr(run, "nodes", None) or {}
        for node_id in self.assetNodeIDs(run, asset):
            node, found = evoSnapshotNode(run, node_id)
            if not found:
                continue
            reject_to = str(getattr(node, "reject_to", "") or "")
            if reject_to == "":
                continue
            target = nodes.get(reject_to)
            if target is not None and int(getattr(target, "rework_count", 0) or 0) > 0:
                return (
                    "「"
                    + evoNodeName(run, node_id)
                    + "」按新正文打回「"
                    + evoNodeName(run, reject_to)
                    + "」返工 "
                    + str(int(getattr(target, "rework_count", 0) or 0))
                    + " 次后通过"
                )
        return ""

    async def autoApproveReplayGates(self, r: Any, run: Any, asset: EvoAsset) -> bool:
        source = await repo_call(
            self, "runs", ("run_state", "RunState"), str(getattr(r, "source_run_id", "") or ""), default=None
        )
        if source is None:
            return False
        shaped = self.assetNodeIDs(run, asset)
        from hhcortex.locale import text as ltext

        lang = str(getattr(getattr(run, "execution_context", None), "language", "") or "zh")
        note = ltext(
            lang,
            "进化回放自动确认：原运行在此节点已继续执行。请沿用需求中的信息和常规默认做法继续，不要再等待人工补充。",
            "Replay auto-approval: the source run passed this node. Continue using the work item and standard defaults.",
        )
        approved = False
        source_nodes = getattr(source, "nodes", None) or {}
        for node_id, nr in dict(getattr(run, "nodes", None) or {}).items():
            if nr is None or str(getattr(nr, "status", "") or "") != "waiting_approval":
                continue
            node, found = evoSnapshotNode(run, node_id)
            if not found:
                continue
            if shaped.get(node_id) and str(getattr(node, "type", "") or "") != "approval":
                continue
            src_node = source_nodes.get(node_id)
            if src_node is None or str(getattr(src_node, "status", "") or "") != "succeeded":
                continue
            _, err = await _call_engine(self, ("approve", "Approve"), str(run.id), node_id, note)
            if err is not None:
                _LOG.warning("evolution replay approve %s/%s: %s", run.id, node_id, err)
                continue
            approved = True
        return approved

    # ---------- refine job ----------

    async def refineProposalJob(self, p: Any, prev_replays: list[Any], user: Any) -> None:
        from hhcortex.domain.evolution import content_hash, trim_evo_text
        from hhcortex.evolution import (
            BuildRefinePrompt,
            BuildToolTraceSummary,
            CandidateReview,
            ParseCandidate,
            ReplayCritique,
            StaticCheck,
        )

        lang = str(getattr(p, "language", "") or "zh")
        timeout = EVO_PROPOSAL_JOB_TIMEOUT
        try:
            try:
                await asyncio.wait_for(self.jobs.acquire(), timeout=timeout)
            except TimeoutError:
                await self.failProposal(p, "反思修正排队超时")
                return
            try:
                fresh = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
                if fresh is None or fresh.status != "drafting":
                    return
                p = fresh
                asset = await self.loadAsset(p.asset_kind, p.asset_id)
                if asset is None:
                    await self.failProposal(p, "资产已删除")
                    return
                if content_hash(asset.content) != p.base_hash:
                    await self.failProposal(p, "反思修正期间资产被修改过，请重新生成")
                    return
                finding = await repo_call(
                    self, "evolution", ("evo_finding", "EvoFinding"), p.finding_id, default=None
                )
                if finding is None:
                    await self.failProposal(p, "原始诊断问题不存在，无法继续反思修正")
                    return
                plans = await self.planReplays(p, finding, asset)
                engine = getattr(self, "engine", None)
                validate = getattr(engine, "validate_evolution_replay", None)
                for plan in plans:
                    if not callable(validate):
                        break
                    try:
                        res = validate(plan.run)
                        if inspect.isawaitable(res):
                            await res
                    except Exception as exc:
                        await self.failProposal(p, "样本 " + str(plan.run.id) + " 不可回放：" + str(exc))
                        return
                critiques: list[Any] = []
                diag_evidence: list[Any] = []
                hidden_total = 0
                hidden_fixed = 0
                hidden_regressed = 0
                hidden_tok_count = 0
                hidden_before_tok = 0
                hidden_after_tok = 0
                for replay in list(prev_replays or []):
                    if str(getattr(replay, "group", "") or "") == "diagnosis":
                        source_run_id = str(getattr(replay, "source_run_id", "") or "")
                        from hhcortex.evolution import Evidence

                        node_id = ""
                        for signal in list(getattr(finding, "signals", None) or []):
                            if str(getattr(signal, "run_id", "") or "") == source_run_id:
                                node_id = str(getattr(signal, "node_id", "") or "")
                                break
                        await repo_call(
                            self,
                            "runs",
                            ("sop_detection_tools", "SOPDetectionTools"),
                            source_run_id,
                            120,
                            default=None,
                        )
                        replay_run = await repo_call(
                            self, "runs", ("run_state", "RunState"), replay.run_id, default=None
                        )
                        ev = Evidence(run_id=source_run_id, node_id=node_id)
                        if replay_run is not None:
                            ev.tokens = 0
                        diag_evidence.append(ev)
                        continue
                    if str(getattr(replay, "outcome", "") or "") in ("", "blocked"):
                        continue
                    hidden_total += 1
                    outcome = str(getattr(replay, "outcome", "") or "")
                    if outcome == "fixed":
                        hidden_fixed += 1
                    elif outcome == "regressed":
                        hidden_regressed += 1
                    source_run = await repo_call(
                        self, "runs", ("run_state", "RunState"), replay.source_run_id, default=None
                    )
                    replay_run = await repo_call(self, "runs", ("run_state", "RunState"), replay.run_id, default=None)
                    src_m = getattr(replay, "source_measurements", None)
                    rep_m = getattr(replay, "replay_measurements", None)
                    src_tok = int(getattr(src_m, "tokens", 0) or 0) if src_m is not None else 0
                    rep_tok = int(getattr(rep_m, "tokens", 0) or 0) if rep_m is not None else 0
                    if src_tok > 0:
                        hidden_tok_count += 1
                        hidden_before_tok += src_tok
                        hidden_after_tok += rep_tok
                    critique = ReplayCritique(
                        source_run_id=str(getattr(replay, "source_run_id", "") or ""),
                        replay_run_id=str(getattr(replay, "run_id", "") or ""),
                        source_status=str(getattr(source_run, "status", "") or "") if source_run else "",
                        replay_status=str(getattr(replay_run, "status", "") or "") if replay_run else "",
                        outcome=outcome,
                        error=trim_evo_text(str(getattr(replay, "error", "") or ""), 400),
                        source_tokens=src_tok,
                        replay_tokens=rep_tok,
                        source_tools=int(getattr(src_m, "tool_calls", 0) or 0) if src_m is not None else 0,
                        replay_tools=int(getattr(rep_m, "tool_calls", 0) or 0) if rep_m is not None else 0,
                        source_dur_sec=(
                            float(getattr(src_m, "execution_ms", 0) or 0) / 1000.0 if src_m is not None else 0.0
                        ),
                        replay_dur_sec=(
                            float(getattr(rep_m, "execution_ms", 0) or 0) / 1000.0 if rep_m is not None else 0.0
                        ),
                    )
                    if replay_run is not None:
                        replays_tools = await repo_call(
                            self,
                            "runs",
                            ("sop_detection_tools", "SOPDetectionTools"),
                            str(getattr(replay, "run_id", "") or ""),
                            120,
                            default=None,
                        )
                        tools_list = list(replays_tools or [])
                        if not tools_list:
                            tools_list = list(getattr(replay_run, "telemetry", None) or [])
                        critique.tool_trace = BuildToolTraceSummary(tools_list, "")
                    critiques.append(critique)
                if len(plans) == 0:
                    await self.failProposal(p, "反思修正缺少可回放样本")
                    return
                from hhcortex.locale import text as ltext

                hidden_note = ltext(
                    lang,
                    f"隐藏留出/回归集共 {hidden_total} 条：修好 {hidden_fixed}，回归 {hidden_regressed}",
                    f"Holdout and regression samples: {hidden_total} total, {hidden_fixed} fixed, "
                    f"{hidden_regressed} regressed",
                )
                if hidden_tok_count > 0 and hidden_before_tok > 0:
                    delta = (hidden_after_tok - hidden_before_tok) / float(hidden_before_tok) * 100.0
                    hidden_note += ltext(
                        lang,
                        f"，平均 Token 变化 {delta:+.1f}%",
                        f", average token change {delta:+.1f}%",
                    )
                hidden_note += ltext(lang, "。", ".")
                prev_candidate = str(getattr(p, "candidate_content", "") or "")
                prev_verdict = ""
                history = list(getattr(p, "refine_history", None) or [])
                if history:
                    prev_verdict = str(getattr(history[-1], "verdict", "") or "")
                system, prompt = BuildRefinePrompt(
                    lang,
                    asset.kind,
                    asset.name,
                    asset.content,
                    prev_candidate,
                    finding,
                    await self.proposalPreferences(p),
                    prev_verdict,
                    critiques,
                    hidden_note,
                    await self.experienceLines(p),
                )
                raw, err = await _call_improve(self, p, system, prompt, user, timeout=timeout)
                if err is not None:
                    await self.failProposal(p, "反思修正调用失败：" + str(err))
                    return
                try:
                    candidate = ParseCandidate(raw)
                except Exception as exc:
                    await self.failProposal(p, "反思修正输出无效：" + str(exc))
                    return
                try:
                    StaticCheck(asset.content, candidate.content)
                except Exception as exc:
                    await self.failProposal(p, "反思修正静态检查未通过：" + str(exc))
                    return
                if candidate.content.strip() == prev_candidate.strip():
                    await self.failProposal(p, "反思修正未能产出与上轮不同的候选正文：" + prev_verdict)
                    return
                latest = await self.loadAsset(p.asset_kind, p.asset_id)
                if latest is None or content_hash(latest.content) != p.base_hash:
                    await self.failProposal(p, "反思修正期间资产被修改过，请重新生成")
                    return
                fresh = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), p.id, default=None)
                if fresh is None or fresh.status != "drafting":
                    return
                p = fresh
                try:
                    await repo_call(self, "evolution", ("delete_evo_replays", "DeleteEvoReplays"), p.id)
                except Exception as exc:
                    await self.failProposal(p, "清理上轮回放记录失败：" + str(exc))
                    return
                from hhcortex.domain.models import EvoReplaySummary

                p.title = candidate.title
                p.rationale = candidate.rationale
                p.candidate_content = candidate.content
                p.review = CandidateReview(candidate, p.base_content, diag_evidence)
                p.summary = EvoReplaySummary()
                p.expected_replays = len(plans)
                p.status = "validating"
                try:
                    await repo_call(self, "evolution", ("put_evo_proposal", "PutEvoProposal"), p)
                except Exception as exc:
                    await self.failProposal(p, str(exc))
                    return
                from hhcortex.domain.models import EvoAssetOverride

                overrides = EvoAssetOverride()
                if asset.kind == "agent":
                    overrides.agent_prompts = {asset.id: candidate.content}
                else:
                    overrides.rule_contents = {asset.id: candidate.content}
                for plan in plans:
                    await self.startReplay(p, plan, asset, overrides, user)
                await self.sweepProposal(p, now_utc())
            finally:
                self.jobs.release()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOG.exception("evolution refine job failed")
            await self.failProposal(p, f"提案任务异常：{exc}")

    # ---------- release ----------

    async def releaseProposal(
        self, p: Any, asset: EvoAsset, user_id: int, note: str, force: bool
    ) -> Any:
        from hhcortex.evolution.trial import DefaultWatchMinRuns

        err = private_evolution_asset(asset, p.project_id)
        if err is not None:
            raise err
        if p.status == "canary" and (p.canary is None or getattr(p.canary, "status", "") != "passed"):
            raise evoConflict("灰度尚未通过，不能发布")
        watch_min_runs = DefaultWatchMinRuns
        sop_runs = await self.proposalSOPWatchHealthyRuns(p)
        if 0 < sop_runs < watch_min_runs:
            watch_min_runs = sop_runs
        released = await repo_call(
            self,
            "evolution",
            ("release_evo_proposal", "ReleaseEvoProposal"),
            p,
            user_id,
            note,
            force,
            watch_min_runs,
        )
        if released is not None:
            await self.recordSOPProposalOutcome(released, True, "", now_utc())
        return released


# ---------- module helpers ----------


def _new_replay(
    *,
    proposal_id: str,
    project_id: str,
    group: str,
    source: Any,
    score: int,
    overrides: Any,
    started_at: Any,
) -> Any:
    from hhcortex.domain.models import EvoAssetOverride, EvoReplay

    replay = EvoReplay(
        id="evr-" + random_id(),
        proposal_id=proposal_id,
        project_id=project_id,
        group=group,
        source_run_id=str(getattr(source, "id", "") or ""),
        source_status=str(getattr(source, "status", "") or ""),
        source_score=int(score or 0),
        status="pending",
        overrides=copy.deepcopy(overrides) if overrides is not None else EvoAssetOverride(),
        started_at=started_at,
    )
    return replay


def _new_exec_context(*, project_id: str, language: str, user_id: int, purpose: str, replay_id: str) -> Any:
    from hhcortex.domain.models import TelemetryContext

    return TelemetryContext(
        language=language,
        project_id=project_id,
        responsible_user_id=user_id,
        purpose=purpose,
        evolution_replay_id=replay_id,
    )


async def _cancel_run(handler: Any, run_id: str) -> None:
    if not run_id:
        return
    await _call_engine(handler, ("cancel", "Cancel"), run_id)


def blockReplay(r: Any, now: Any, msg: str) -> None:
    r.outcome = "blocked"
    r.error = msg
    r.finished_at = now


def evoFeedbackSampleGroup(r: Any) -> bool:
    group = str(getattr(r, "group", "") or "")
    if group not in ("diagnosis", "holdout"):
        return False
    return int(getattr(r, "source_score", 0) or 0) == 2


def evoSnapshotNode(run: Any, node_id: str) -> tuple[Any, bool]:
    snapshot = getattr(run, "workflow_snapshot", None)
    for node in list(getattr(snapshot, "nodes", None) or []):
        if str(getattr(node, "id", "") or "") == node_id:
            return node, True
    return None, False


def evoNodeName(run: Any, node_id: str) -> str:
    node, found = evoSnapshotNode(run, node_id)
    if found:
        name = str(getattr(node, "name", "") or "").strip()
        if name:
            return name
    return node_id


def first_non_empty(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def formatFailedAssertionReasons(rep: Any) -> str:
    parts: list[str] = []
    for res in list(getattr(rep, "results", None) or []):
        if bool(getattr(res, "passed", False)):
            continue
        if len(parts) >= 2:
            break
        parts.append(
            first_non_empty(str(getattr(res, "detail", "") or ""), str(getattr(res, "name", "") or ""))
        )
    if not parts:
        return "未通过配置的结果断言"
    return "；".join(parts)


def _same_time(a: Any, b: Any) -> bool:
    if _is_zero_time(a) and _is_zero_time(b):
        return True
    return a == b


def _persist_if_changed(value: Any) -> None:
    # Kept for readability at call sites; persistence is awaited in methods.
    return None


def _summary_wire(summary: Any) -> Any:
    if summary is None:
        return None
    writer = getattr(summary, "to_wire", None)
    if callable(writer):
        return writer()
    return summary


__all__ = [
    "EVO_DEFAULT_REPLAY_TIMEOUT",
    "EVO_DEFAULT_WAIT_GRACE",
    "EVO_PROPOSAL_JOB_TIMEOUT",
    "EVO_REPLAY_START_GRACE",
    "EVO_SAMPLE_WINDOW_DAYS",
    "EvoFlowError",
    "EvolutionJobsMixin",
    "blockReplay",
    "current_evo_improve",
    "evoConflict",
    "evoDurationEnv",
    "evoFeedbackSampleGroup",
    "evoNodeName",
    "evoSnapshotNode",
    "formatFailedAssertionReasons",
    "format_go_duration",
    "respond_evo_error",
    "set_evo_improve_for_test",
]


evoDurationEnv = evo_duration_env_seconds