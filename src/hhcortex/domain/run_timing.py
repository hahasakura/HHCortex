"""Run timing computation."""

from __future__ import annotations

import datetime as dt
from typing import Any

from .models import Run, RunTiming
from .run_eval import terminal_run_status

RunTimingEventTypes: list[str] = [
    "node.started",
    "node.succeeded",
    "node.failed",
    "node.paused",
    "node.cancelled",
    "node.interrupted",
    "node.passed",
    "gate.waiting",
    "gate.auto_approved",
    "run.parked",
    "run.paused",
    "run.failed",
    "run.cancelled",
    "run.succeeded",
]

_NODE_INTERVAL_CLOSERS = {
    "node.succeeded",
    "node.failed",
    "node.paused",
    "node.cancelled",
    "node.interrupted",
    "node.passed",
    "gate.waiting",
    "gate.auto_approved",
}
_RUN_INTERVAL_CLOSERS = {"run.parked", "run.paused", "run.failed", "run.cancelled", "run.succeeded"}
_RUN_TERMINAL_EVENTS = {"run.failed", "run.cancelled", "run.succeeded"}


_UTC = dt.UTC
_ZERO_OFFSET = dt.timedelta(0)


def _utc(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize to an aware UTC instant; None for missing/zero times."""
    if value is None or value.year <= 1:
        return None
    zone = value.tzinfo
    if zone is None:
        return value.replace(tzinfo=_UTC)
    if zone is _UTC:
        return value
    if value.utcoffset() == _ZERO_OFFSET:
        return value.replace(tzinfo=_UTC)
    return value.astimezone(_UTC)


class RunExecutionInterval:
    """One observed span of node execution, excluding waits."""

    __slots__ = ("finished_at", "started_at")

    def __init__(self, started_at: dt.datetime, finished_at: dt.datetime) -> None:
        self.started_at = started_at
        self.finished_at = finished_at

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, RunExecutionInterval):
            return NotImplemented
        return self.started_at == other.started_at and self.finished_at == other.finished_at

    def __repr__(self) -> str:
        return f"RunExecutionInterval({self.started_at!r}, {self.finished_at!r})"


class _TimingInterval:
    __slots__ = ("end", "start")

    def __init__(self, start: dt.datetime, end: dt.datetime) -> None:
        self.start = start
        self.end = end


def _timedelta_ms(delta: dt.timedelta) -> int:
    return int(delta // dt.timedelta(milliseconds=1))


def compute_run_timing(run: Run, events: Any, now: dt.datetime) -> RunTiming:
    """Compute run timing from RunEvent objects or ``(timestamp, node_id, type)`` rows."""
    timing, _, _ = _compute_run_timing(run, events or [], now)
    return timing


def run_execution_intervals(
    run: Run, events: Any, now: dt.datetime
) -> tuple[list[RunExecutionInterval], bool]:
    _, intervals, known = _compute_run_timing(run, events or [], now)
    return intervals, known


def _compute_run_timing(
    run: Run, events: Any, now: dt.datetime
) -> tuple[RunTiming, list[RunExecutionInterval], bool]:
    now_utc = _utc(now)
    assert now_utc is not None
    intervals: list[_TimingInterval] = []
    open_nodes: dict[str, dt.datetime] = {}
    last_event: dt.datetime | None = None
    terminal_at: dt.datetime | None = None
    started = False

    timed: list[tuple[dt.datetime, str, str]] = []
    for ev in events:
        if type(ev) is tuple:
            raw_at, node_id, event_type = ev
        else:
            raw_at, node_id, event_type = ev.timestamp, ev.node_id, ev.type
        at = _utc(raw_at)
        if at is not None:
            timed.append((at, event_type, node_id))
    timed.sort(key=lambda item: item[0])
    for at, event_type, node_id in timed:
        last_event = at
        if event_type == "node.started" and node_id != "":
            started = True
            start = open_nodes.pop(node_id, None)
            if start is not None:
                intervals.append(_TimingInterval(start, at))
            open_nodes[node_id] = at
        elif event_type in _NODE_INTERVAL_CLOSERS and node_id != "":
            start = open_nodes.pop(node_id, None)
            if start is not None:
                intervals.append(_TimingInterval(start, at))
        elif event_type in _RUN_INTERVAL_CLOSERS:
            for open_id in list(open_nodes):
                start = open_nodes.pop(open_id)
                intervals.append(_TimingInterval(start, at))
        if event_type in _RUN_TERMINAL_EVENTS:
            terminal_at = at
        elif event_type == "node.started":
            terminal_at = None

    out = RunTiming(as_of=now)
    end = _run_timing_end(run, terminal_at, last_event, now)
    if not started:
        intervals = []
        open_nodes = {}
        for node_id, node in (run.nodes or {}).items():
            if node is None:
                continue
            node_started = _utc(node.started_at)
            if node_started is None:
                continue
            node_finished = _utc(node.finished_at)
            if node_finished is not None:
                intervals.append(_TimingInterval(node_started, node_finished))
            elif node.status == "running":
                open_nodes[node_id] = node_started
    open_end = last_event
    if run.status == "running":
        open_end = end
        out.executing = len(open_nodes) > 0
    if open_end is not None:
        for start in open_nodes.values():
            if open_end > start:
                intervals.append(_TimingInterval(start, open_end))

    created_at = _utc(run.created_at)
    merged, total_ms, known = merge_execution_intervals(intervals, created_at, end)
    out.execution_ms = total_ms
    if created_at is not None and end > created_at:
        out.wall_ms = _timedelta_ms(end - created_at)
    out.wall_ms = max(out.wall_ms, out.execution_ms)
    out.waiting_ms = out.wall_ms - out.execution_ms
    return out, merged, known


def _run_timing_end(
    run: Run,
    terminal_at: dt.datetime | None,
    last_event: dt.datetime | None,
    now: dt.datetime,
) -> dt.datetime:
    now_utc = _utc(now)
    assert now_utc is not None
    if not terminal_run_status(run.status):
        return now_utc
    for at in (terminal_at, last_event, run.updated_at):
        normalized = _utc(at)
        if normalized is not None:
            return normalized
    return now_utc


def run_timing_end(
    run: Run,
    terminal_at: dt.datetime | None,
    last_event: dt.datetime | None,
    now: dt.datetime,
) -> dt.datetime:
    return _run_timing_end(run, terminal_at, last_event, now)


def merge_execution_intervals(
    intervals: list[_TimingInterval], created_at: dt.datetime | None, end: dt.datetime
) -> tuple[list[RunExecutionInterval], int, bool]:
    """Clip intervals to [created_at, end], union overlaps; total is milliseconds."""
    created_utc = _utc(created_at)
    end_utc = _utc(end)
    assert end_utc is not None
    clipped: list[_TimingInterval] = []
    known = False
    for iv in intervals:
        start = _utc(iv.start) or iv.start
        finish = _utc(iv.end) or iv.end
        if created_utc is not None and start < created_utc:
            start = created_utc
        finish = min(finish, end_utc)
        if start.year > 1 and finish.year > 1 and finish >= start:
            known = True
        if finish > start:
            clipped.append(_TimingInterval(start, finish))
    clipped.sort(key=lambda iv: iv.start)
    total = dt.timedelta()
    merged: list[RunExecutionInterval] = []
    i = 0
    while i < len(clipped):
        cur = clipped[i]
        i += 1
        while i < len(clipped) and clipped[i].start <= cur.end:
            cur.end = max(cur.end, clipped[i].end)
            i += 1
        total += cur.end - cur.start
        merged.append(RunExecutionInterval(cur.start, cur.end))
    return merged, _timedelta_ms(total), known


__all__ = [
    "RunExecutionInterval",
    "RunTimingEventTypes",
    "compute_run_timing",
    "merge_execution_intervals",
    "run_execution_intervals",
    "run_timing_end",
]