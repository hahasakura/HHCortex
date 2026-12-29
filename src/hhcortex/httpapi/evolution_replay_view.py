"""Replay comparison view."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import repo_call
from .runs_helpers import path_param

EVO_REPLAY_INPUT_MAX = 240
EVO_REPLAY_REASON_MAX = 200


def _first_non_empty(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def evo_replay_side(nr: Any) -> dict[str, Any] | None:
    from hhcortex.domain.evolution import trim_evo_text

    if nr is None:
        return None
    status = str(getattr(nr, "status", "") or "")
    if status == "" or status == "pending":
        return None
    side: dict[str, Any] = {"status": status}
    rework = int(getattr(nr, "rework_count", 0) or 0)
    if rework != 0:
        side["rework"] = rework
    gate = getattr(nr, "gate_result", None)
    if gate is not None:
        decision = str(getattr(gate, "decision", "") or "")
        if decision != "":
            side["decision"] = decision
        reason = trim_evo_text(
            _first_non_empty(getattr(gate, "reason", ""), getattr(gate, "summary", "")),
            EVO_REPLAY_REASON_MAX,
        )
        if reason != "":
            side["reason"] = reason
    elif status == "failed":
        reason = trim_evo_text(str(getattr(nr, "error", "") or ""), EVO_REPLAY_REASON_MAX)
        if reason != "":
            side["reason"] = reason
    return side


class EvolutionReplayViewMixin:
    """Replay comparison handler attached to EvolutionHandlers."""

    async def replayCompare(self, request: Request) -> Response:
        from hhcortex.domain.evolution import trim_evo_text

        proposal_id = path_param(request, "id")
        p = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None)
        if p is None:
            return gh.json_response({"error": "提案不存在"}, 404)
        denied = await self.requireProjectReader(request, str(getattr(p, "project_id", "") or ""))
        if denied is not None:
            return denied
        rid = path_param(request, "rid")
        replay = None
        replays = await repo_call(self, "evolution", ("evo_replays", "EvoReplays"), str(getattr(p, "id", "") or ""), default=None)
        for r in list(replays or []):
            if str(getattr(r, "id", "") or "") == rid:
                replay = r
                break
        if replay is None:
            return gh.json_response({"error": "回放不存在"}, 404)
        source_run_id = str(getattr(replay, "source_run_id", "") or "")
        source = await repo_call(self, "runs", ("run_state", "RunState"), source_run_id, default=None)
        if source is None:
            return gh.json_response({"error": "原运行已被删除"}, 404)
        project_id = str(getattr(p, "project_id", "") or "")
        if await self.runProject(source) != project_id:
            return gh.json_response({"error": "原运行不属于提案项目"}, 403)
        wf_name = ""
        snapshot = getattr(source, "workflow_snapshot", None)
        if snapshot is not None:
            wf_name = str(getattr(snapshot, "name", "") or "")
        input_text = trim_evo_text(str(getattr(source, "input", "") or ""), EVO_REPLAY_INPUT_MAX)
        out: dict[str, Any] = {
            "replayId": str(getattr(replay, "id", "") or ""),
            "sourceRunId": source_run_id,
        }
        replay_run_id = str(getattr(replay, "run_id", "") or "")
        if replay_run_id != "":
            out["runId"] = replay_run_id
        if wf_name != "":
            out["workflowName"] = wf_name
        if input_text != "":
            out["input"] = input_text
        out["nodes"] = []
        shaped_run = source
        run = None
        has_run = False
        if replay_run_id != "":
            run = await repo_call(self, "runs", ("run_state", "RunState"), replay_run_id, default=None)
            if run is not None:
                has_run = True
                if await self.runProject(run) != project_id:
                    return gh.json_response({"error": "回放运行不属于提案项目"}, 403)
                shaped_run = run
        shaped: dict[str, bool] = {}
        asset = await self.loadAsset(
            str(getattr(p, "asset_kind", "") or ""), str(getattr(p, "asset_id", "") or "")
        )
        if asset is not None:
            shaped = self.assetNodeIDs(shaped_run, asset)
        reused: dict[str, bool] = {}
        for node_id in list(getattr(replay, "reused_nodes", None) or []):
            reused[str(node_id or "")] = True
        shaped_nodes = getattr(getattr(shaped_run, "workflow_snapshot", None), "nodes", None) or []
        for node in shaped_nodes:
            node_id = str(getattr(node, "id", "") or "")
            name = str(getattr(node, "name", "") or "").strip() or node_id
            item: dict[str, Any] = {"id": node_id, "name": name}
            node_type = str(getattr(node, "type", "") or "")
            if node_type != "":
                item["type"] = node_type
            if shaped.get(node_id):
                item["shaped"] = True
            if reused.get(node_id):
                item["reused"] = True
            source_nodes = getattr(source, "nodes", None) or {}
            source_side = evo_replay_side(source_nodes.get(node_id))
            replay_side = None
            if has_run and not reused.get(node_id):
                replay_nodes = getattr(run, "nodes", None) or {}
                replay_side = evo_replay_side(replay_nodes.get(node_id))
            if source_side is None and replay_side is None and not reused.get(node_id):
                continue
            changed = False
            if not reused.get(node_id) and ((source_side is None) != (replay_side is None)):
                changed = has_run
            elif source_side is not None and replay_side is not None:
                changed = (
                    source_side.get("status", "") != replay_side.get("status", "")
                    or source_side.get("rework", 0) != replay_side.get("rework", 0)
                    or source_side.get("decision", "") != replay_side.get("decision", "")
                )
            if source_side is not None:
                item["source"] = source_side
            if replay_side is not None:
                item["replay"] = replay_side
            if changed:
                item["changed"] = True
            out["nodes"].append(item)
        return gh.json_response(out, 200)


__all__ = [
    "EVO_REPLAY_INPUT_MAX",
    "EVO_REPLAY_REASON_MAX",
    "EvolutionReplayViewMixin",
    "evo_replay_side",
]