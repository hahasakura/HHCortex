"""Feedback-driven finding materialization."""

from __future__ import annotations

import datetime as dt
from typing import Any

from .auth_tokens import random_id
from .business_permissions import now_utc, repo_call
from .evolution_measurements import _is_zero_time


def evo_finding_queued(items: Any, finding_id: str) -> bool:
    for item in list(items or []):
        if str(getattr(item, "finding_id", "") or "") == finding_id:
            return True
    return False


def same_evo_finding_intent(a: Any, b: Any) -> bool:
    def keys(f: Any) -> list[str]:
        seen: dict[str, bool] = {}
        for cluster in list(getattr(f, "clusters", None) or []):
            seen[
                str(getattr(cluster, "kind", "") or "")
                + "|"
                + str(getattr(cluster, "node_id", "") or "")
                + "|"
                + str(getattr(cluster, "label", "") or "")
            ] = True
        if not seen:
            for signal in list(getattr(f, "signals", None) or []):
                seen[
                    str(getattr(signal, "kind", "") or "")
                    + "|"
                    + str(getattr(signal, "node_id", "") or "")
                    + "|"
                    + str(getattr(signal, "detail", "") or "")
                ] = True
        return sorted(seen.keys())

    ak = keys(a)
    bk = keys(b)
    return len(ak) > 0 and len(ak) == len(bk) and "\n".join(ak) == "\n".join(bk)


def merge_evo_finding(f: Any, existing: Any) -> Any:
    f.id = existing.id
    f.created_at = existing.created_at
    if str(getattr(existing, "status", "") or "") == "proposed":
        f.status = existing.status
        f.proposal_id = existing.proposal_id
    if not _is_zero_time(getattr(existing, "first_seen_at", None)) and (
        _is_zero_time(getattr(f, "first_seen_at", None))
        or existing.first_seen_at < f.first_seen_at
    ):
        f.first_seen_at = existing.first_seen_at
    snoozed_until = getattr(existing, "snoozed_until", None)
    if isinstance(snoozed_until, dt.datetime) and snoozed_until > now_utc():
        f.snoozed_until = snoozed_until
    return f


class EvolutionFeedbackMixin:
    """Feedback finding helpers attached to EvolutionHandlers."""

    async def saveDiagnosedFinding(self, f: Any, active: Any, queued: Any) -> Any:
        active_list = list(active or [])
        matched = False
        for existing in active_list:
            if (
                str(getattr(existing, "asset_kind", "") or "") != str(getattr(f, "asset_kind", "") or "")
                or str(getattr(existing, "asset_id", "") or "") != str(getattr(f, "asset_id", "") or "")
            ):
                continue
            if (
                str(getattr(existing, "status", "") or "") == "proposed"
                or str(getattr(existing, "proposal_id", "") or "") != ""
                or evo_finding_queued(queued, str(getattr(existing, "id", "") or ""))
            ):
                if not same_evo_finding_intent(f, existing):
                    continue
                f = existing
            else:
                f = merge_evo_finding(f, existing)
            matched = True
            break
        if not matched:
            f.id = "evf-" + random_id()
        open_proposal = await repo_call(
            self,
            "evolution",
            ("open_evo_proposal_for_asset", "OpenEvoProposalForAsset"),
            str(getattr(f, "asset_kind", "") or ""),
            str(getattr(f, "asset_id", "") or ""),
            default=None,
        )
        if (
            open_proposal is not None
            and str(getattr(open_proposal, "project_id", "") or "") == str(getattr(f, "project_id", "") or "")
            and str(getattr(open_proposal, "finding_id", "") or "") == str(getattr(f, "id", "") or "")
        ):
            f.proposal_id = str(getattr(open_proposal, "id", "") or "")
        await repo_call(self, "evolution", ("put_evo_finding", "PutEvoFinding"), f, default=None)
        return f

    async def feedbackFinding(self, run: Any, sig: Any) -> dict[str, Any]:
        from hhcortex.domain.evolution import evo_agent_content, trim_evo_text
        from hhcortex.domain.run import run_is_workspace
        from hhcortex.domain.run_timing import terminal_run_status
        from hhcortex.evolution import Diagnose, FeedbackNode, SignalUserFeedback

        out: dict[str, Any] = dict(sig.to_wire())

        def finish(message: str, finding_id: str = "", cluster_id: str = "") -> dict[str, Any]:
            if finding_id != "":
                out["findingId"] = finding_id
            if cluster_id != "":
                out["clusterId"] = cluster_id
            out["message"] = message
            return out

        if run_is_workspace(run):
            return finish("反馈已保存。工作区对话暂不支持资产进化，请在绑定已保存角色的 LOOP 运行中验证。")
        status = str(getattr(run, "status", "") or "")
        if not terminal_run_status(status):
            return finish("反馈已保存。运行结束后可在RSI工作台检查最近运行。")
        node, ok = FeedbackNode(run, str(getattr(sig, "node_id", "") or ""))
        if not ok or node is None:
            return finish("反馈已保存。该运行没有已执行的角色节点，暂时无法生成角色改进问题。")
        agent, evolvable = await self.evolvableAgent(
            getattr(run, "workflow_snapshot", None), str(getattr(node, "agent_id", "") or "")
        )
        if not evolvable or agent is None:
            return finish("反馈已保存。该节点未绑定可进化的已保存角色，请在 LOOP 中绑定项目角色后新建运行。")
        level = await repo_call(
            self, "evolution", ("evo_level", "EvoLevel"), "agent", str(getattr(agent, "id", "") or ""), default=0
        )
        if int(level or 0) == 0:
            return finish("反馈已保存。该角色已关闭进化，可在进化设置中开启后检查最近运行。")
        pins = await repo_call(
            self, "evolution", ("run_asset_pins", "RunAssetPins"), str(getattr(run, "id", "") or ""), default=None
        )
        from hhcortex.domain.evolution import content_hash

        for pin in list(pins or []):
            if (
                str(getattr(pin, "asset_kind", "") or "") == "agent"
                and str(getattr(pin, "asset_id", "") or "") == str(getattr(agent, "id", "") or "")
                and str(getattr(pin, "hash", "") or "") != content_hash(evo_agent_content(agent))
            ):
                return finish("反馈已保存。该运行使用旧版角色正文，请用当前版本新建运行后验证。")
        at = getattr(run, "created_at", None)
        if _is_zero_time(at):
            at = getattr(run, "updated_at", None)
        if isinstance(at, dt.datetime) and at < now_utc() - dt.timedelta(days=14):
            return finish("反馈已保存。该运行超出近 14 天的检查范围，请用当前角色新建运行后验证。")
        async with self.findings_lock:
            project_id = str(getattr(sig, "project_id", "") or "")
            runs = await self.loadWindowRuns(project_id, 14, 120)
            contains_run = any(str(getattr(item, "id", "") or "") == str(getattr(run, "id", "") or "") for item in runs)
            if not contains_run:
                if len(runs) == 120:
                    runs = runs[: len(runs) - 1]
                runs = list(runs) + [run]
            inp = await self.diagnoseInput(project_id, 14, runs, None)
            ctx = getattr(run, "execution_context", None)
            inp.language = str(getattr(ctx, "language", "") or "zh") or "zh"
            findings = Diagnose(inp)
            for f in findings:
                if str(getattr(f, "asset_kind", "") or "") != "agent" or str(
                    getattr(f, "asset_id", "") or ""
                ) != str(getattr(agent, "id", "") or ""):
                    continue
                active = await repo_call(
                    self,
                    "evolution",
                    ("evo_findings", "EvoFindings"),
                    project_id,
                    ["open", "proposed"],
                    default=None,
                )
                queued = await repo_call(self, "evolution", ("evo_queue", "EvoQueue"), project_id, default=None)
                try:
                    saved = await self.saveDiagnosedFinding(f, active, queued)
                except Exception:
                    return finish("反馈已保存，整理问题暂未完成。请稍后在RSI工作台检查最近运行。")
                cluster_id = ""
                for cluster in list(getattr(saved, "clusters", None) or []):
                    if str(getattr(cluster, "kind", "") or "") != SignalUserFeedback or str(
                        getattr(cluster, "node_id", "") or ""
                    ) != str(getattr(node, "id", "") or ""):
                        continue
                    for occurrence in list(getattr(cluster, "occurrences", None) or []):
                        if str(getattr(occurrence, "run_id", "") or "") == str(
                            getattr(run, "id", "") or ""
                        ) and str(getattr(occurrence, "detail", "") or "") == trim_evo_text(
                            str(getattr(sig, "detail", "") or ""), 400
                        ):
                            cluster_id = str(getattr(cluster, "id", "") or "")
                return finish("反馈已加入RSI工作台。", str(getattr(saved, "id", "") or ""), cluster_id)
            return finish("反馈已保存，暂未能关联到当前角色问题。请在RSI工作台检查最近运行。")


__all__ = [
    "EvolutionFeedbackMixin",
    "evo_finding_queued",
    "merge_evo_finding",
    "same_evo_finding_intent",
]