"""Replay resource measurements."""

from __future__ import annotations

import datetime as dt
from typing import Any

from .business_permissions import now_utc, repo_call


def _is_zero_time(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, dt.datetime):
        return value.year <= 1
    return False


def evo_run_settled_by(run: Any, at: Any) -> bool:
    events = list(getattr(run, "events", None) or [])
    status = str(getattr(run, "status", "") or "")
    for event in reversed(events):
        event_type = str(getattr(event, "type", "") or "")
        timestamp = getattr(event, "timestamp", None)
        if event_type == "run." + status and not _is_zero_time(timestamp):
            return not _is_zero_time(at) and timestamp <= at
    updated_at = getattr(run, "updated_at", None)
    return not _is_zero_time(at) and not _is_zero_time(updated_at) and updated_at <= at


def evo_replay_measurements(run: Any, reused: Any) -> Any:
    from hhcortex.domain import models as m
    from hhcortex.domain.run_timing import run_execution_intervals

    metrics = m.EvoReplayMeasurements()
    usage = getattr(run, "usage", None)
    tokens = int(getattr(usage, "total_tokens", 0) or 0)
    calls = int(getattr(run, "tool_calls", 0) or 0)
    skip: dict[str, bool] = {}
    nodes = dict(getattr(run, "nodes", None) or {})
    for raw_id in list(reused or []):
        node_id = str(raw_id or "")
        if skip.get(node_id):
            continue
        skip[node_id] = True
        node = nodes.get(node_id)
        if node is not None:
            node_usage = getattr(node, "usage", None)
            tokens -= int(getattr(node_usage, "total_tokens", 0) or 0)
            calls -= int(getattr(node, "tool_calls", 0) or 0)
    if tokens > 0:
        metrics.tokens = tokens
    sequence = int(getattr(run, "telemetry_sequence", 0) or 0)
    raw_tool_calls = int(getattr(run, "tool_calls", 0) or 0)
    if calls >= 0 and (sequence > 0 or raw_tool_calls > 0):
        metrics.tool_calls = calls
    timing_run = run
    events = list(getattr(run, "events", None) or [])
    if skip:
        filtered_nodes = {key: value for key, value in nodes.items() if not skip.get(key)}
        filtered_events = [
            event
            for event in events
            if not skip.get(str(getattr(event, "node_id", "") or ""))
        ]
        try:
            timing_run = _copy_run_with(run, filtered_nodes, filtered_events)
        except Exception:
            timing_run = run
        events = filtered_events
    at = getattr(run, "updated_at", None)
    if _is_zero_time(at):
        at = now_utc()
    intervals, known = run_execution_intervals(timing_run, events, at)
    if known:
        elapsed = dt.timedelta()
        for interval in intervals:
            started = getattr(interval, "started_at", None)
            finished = getattr(interval, "finished_at", None)
            if _is_zero_time(started) or _is_zero_time(finished):
                continue
            elapsed += finished - started
        ms = int(elapsed.total_seconds() * 1000)
        if elapsed.total_seconds() < 0 and ms != 0:
            ms = int(elapsed // dt.timedelta(milliseconds=1))
        metrics.execution_ms = ms
    return metrics


def _copy_run_with(run: Any, nodes: dict[str, Any], events: list[Any]) -> Any:
    import copy

    cloned = copy.copy(run)
    cloned.nodes = nodes
    cloned.events = events
    return cloned


class EvolutionMeasurementsMixin:
    """Replay measurement helpers attached to EvolutionHandlers."""

    async def loadHistoricalReplayMeasurements(self, p: Any) -> None:
        from hhcortex.domain.evolution import is_evolution_replay

        for replay in list(getattr(p, "replays", None) or []):
            outcome = str(getattr(replay, "outcome", "") or "")
            finished_at = getattr(replay, "finished_at", None)
            if outcome == "" or outcome == "blocked" or _is_zero_time(finished_at):
                continue
            if getattr(replay, "source_measurements", None) is None:
                source_id = str(getattr(replay, "source_run_id", "") or "")
                run = await repo_call(self, "runs", ("run_state", "RunState"), source_id, default=None)
                if run is None:
                    run = await repo_call(self, "runs", ("run", "Run"), source_id, default=None)
                if run is not None:
                    project_id = await self.runProject(run)
                    from hhcortex.evolution import RunScore

                    if (
                        project_id == getattr(p, "project_id", "")
                        and RunScore(run) == int(getattr(replay, "source_score", 0) or 0)
                        and evo_run_settled_by(run, getattr(replay, "started_at", None))
                    ):
                        replay.source_measurements = evo_replay_measurements(
                            run, list(getattr(replay, "reused_nodes", None) or [])
                        )
            if getattr(replay, "replay_measurements", None) is None:
                run_id = str(getattr(replay, "run_id", "") or "")
                if run_id:
                    run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
                    if run is None:
                        run = await repo_call(self, "runs", ("run", "Run"), run_id, default=None)
                else:
                    run = None
                if run is not None:
                    project_id = await self.runProject(run)
                    ctx = getattr(run, "execution_context", None)
                    from hhcortex.evolution import RunScore

                    if (
                        project_id == getattr(p, "project_id", "")
                        and is_evolution_replay(ctx)
                        and RunScore(run) == int(getattr(replay, "score", 0) or 0)
                        and evo_run_settled_by(run, getattr(replay, "finished_at", None))
                    ):
                        replay.replay_measurements = evo_replay_measurements(
                            run, list(getattr(replay, "reused_nodes", None) or [])
                        )


__all__ = [
    "EvolutionMeasurementsMixin",
    "evo_replay_measurements",
    "evo_run_settled_by",
]