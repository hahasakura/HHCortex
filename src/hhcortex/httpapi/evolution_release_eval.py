"""Release evaluation pairing."""

from __future__ import annotations

from typing import Any

from .business_permissions import repo_call
from .evolution_measurements import evo_run_settled_by


def evo_release_eval_dimension(name: str, weight: int, before: int, after: int) -> dict[str, Any]:
    return {
        "name": name,
        "weight": weight,
        "before": before,
        "after": after,
    }


def evo_release_eval_scores(before: Any, after: Any) -> dict[str, Any] | None:
    from hhcortex.domain.run_eval import (
        effective_run_eval_policy,
        run_eval_policy_is_zero,
        score_run_eval_dimensions,
    )

    if (
        str(getattr(before, "status", "") or "") != "succeeded"
        or str(getattr(after, "status", "") or "") != "succeeded"
        or str(getattr(before, "model", "") or "") == ""
        or str(getattr(before, "model", "") or "") != str(getattr(after, "model", "") or "")
        or run_eval_policy_is_zero(before.policy)
        or run_eval_policy_is_zero(after.policy)
    ):
        return None
    policy = effective_run_eval_policy(before.policy)
    after_policy = effective_run_eval_policy(after.policy)
    if policy != after_policy:
        return None
    for evaluation in (before, after):
        result = getattr(evaluation, "result", None)
        dimensions = dict(getattr(result, "dimensions", None) or {})
        score, _clean, err = score_run_eval_dimensions(policy, dimensions)
        if err is not None or score != int(getattr(evaluation, "score", 0) or 0):
            return None
    out_dimensions = []
    before_dims = dict(getattr(getattr(before, "result", None), "dimensions", None) or {})
    after_dims = dict(getattr(getattr(after, "result", None), "dimensions", None) or {})
    for dim in policy.dimensions:
        dim_id = str(getattr(dim, "id", "") or "")
        out_dimensions.append(
            evo_release_eval_dimension(
                str(getattr(dim, "name", "") or ""),
                max(1, int(getattr(dim, "weight", 0) or 0)),
                int(before_dims.get(dim_id, 0) or 0),
                int(after_dims.get(dim_id, 0) or 0),
            )
        )
    return {
        "before": int(getattr(before, "score", 0) or 0),
        "after": int(getattr(after, "score", 0) or 0),
        "threshold": int(getattr(policy, "threshold", 0) or 0),
        "model": str(getattr(before, "model", "") or ""),
        "dimensions": out_dimensions,
    }


def evo_release_evaluation_wire(replay_id: str, source_run_id: str, replay_run_id: str, scores: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "replayId": replay_id,
        "sourceRunId": source_run_id,
        "replayRunId": replay_run_id,
    }
    if scores is not None:
        out["scores"] = scores
    return out


class EvolutionReleaseEvalMixin:
    """Release evaluation handler attached to EvolutionHandlers."""

    async def releaseEvaluation(self, p: Any) -> dict[str, Any] | None:
        from hhcortex.domain.evolution import is_evolution_replay
        from hhcortex.domain.run_timing import terminal_run_status
        from hhcortex.evolution import RunScore

        first: dict[str, Any] | None = None
        project_id = str(getattr(p, "project_id", "") or "")
        for r in list(getattr(p, "replays", None) or []):
            if (
                getattr(r, "finished_at", None) is None
                or str(getattr(r, "outcome", "") or "") == ""
                or str(getattr(r, "outcome", "") or "") == "blocked"
                or str(getattr(r, "source_run_id", "") or "") == ""
                or str(getattr(r, "run_id", "") or "") == ""
            ):
                continue
            source = await repo_call(
                self, "runs", ("run_state", "RunState"), str(getattr(r, "source_run_id", "") or ""), default=None
            )
            replay = await repo_call(
                self, "runs", ("run_state", "RunState"), str(getattr(r, "run_id", "") or ""), default=None
            )
            if source is None or replay is None:
                continue
            source_project = await self.runProject(source)
            replay_project = await self.runProject(replay)
            replay_ctx = getattr(replay, "execution_context", None)
            if (
                source_project != project_id
                or replay_project != project_id
                or not is_evolution_replay(replay_ctx)
                or str(getattr(replay_ctx, "evolution_replay_id", "") or "") != str(getattr(r, "id", "") or "")
                or not terminal_run_status(str(getattr(source, "status", "") or ""))
                or not terminal_run_status(str(getattr(replay, "status", "") or ""))
                or RunScore(source) != int(getattr(r, "source_score", 0) or 0)
                or RunScore(replay) != int(getattr(r, "score", 0) or 0)
                or not evo_run_settled_by(source, getattr(r, "started_at", None))
                or not evo_run_settled_by(replay, getattr(r, "finished_at", None))
            ):
                continue
            pair = evo_release_evaluation_wire(
                str(getattr(r, "id", "") or ""),
                str(getattr(source, "id", "") or ""),
                str(getattr(replay, "id", "") or ""),
                None,
            )
            if first is None:
                first = pair
            before = await repo_call(
                self, "runs", ("latest_run_eval", "LatestRunEval"), str(getattr(source, "id", "") or ""), default=None
            )
            after = await repo_call(
                self, "runs", ("latest_run_eval", "LatestRunEval"), str(getattr(replay, "id", "") or ""), default=None
            )
            if (
                before is None
                or after is None
                or not evo_run_settled_by(source, getattr(before, "created_at", None))
                or not evo_run_settled_by(replay, getattr(after, "created_at", None))
            ):
                continue
            scores = evo_release_eval_scores(before, after)
            if scores is not None:
                pair["scores"] = scores
                return pair
        return first


__all__ = [
    "EvolutionReleaseEvalMixin",
    "evo_release_eval_dimension",
    "evo_release_eval_scores",
    "evo_release_evaluation_wire",
]