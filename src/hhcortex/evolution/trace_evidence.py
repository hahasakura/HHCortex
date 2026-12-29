"""Tool-trace digest helpers."""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from functools import cmp_to_key
from typing import Any

from hhcortex.domain.evolution import trim_evo_text

from ._common import as_utc, duration_ms

maxTraceHotspotTools = 6
maxTraceDuplicates = 6
maxTraceFailures = 5
maxTraceHeavyCalls = 5
maxTraceSteps = 16
heavyCallDurationMs = 3000
heavyCallOutputBytes = 8000

preferredToolTargetKeys = [
    "command",
    "cmd",
    "path",
    "file_path",
    "filePath",
    "file",
    "pattern",
    "query",
    "url",
    "target",
    "symbol",
    "directory",
    "dir",
    "input",
    "args",
    "arguments",
]


@dataclasses.dataclass
class ToolHotspot:
    tool: str = ""
    calls: int = 0
    failed: int = 0
    duplicates: int = 0
    total_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tool": self.tool, "calls": self.calls}
        if self.failed != 0:
            out["failed"] = self.failed
        if self.duplicates != 0:
            out["duplicates"] = self.duplicates
        if self.total_ms != 0:
            out["totalMs"] = self.total_ms
        return out


@dataclasses.dataclass
class ToolTraceSummary:
    total_calls: int = 0
    failed_calls: int = 0
    duplicate_calls: int = 0
    top_tools: list[ToolHotspot] = dataclasses.field(default_factory=list)
    duplicates: list[str] = dataclasses.field(default_factory=list)
    failures: list[str] = dataclasses.field(default_factory=list)
    heavy_calls: list[str] = dataclasses.field(default_factory=list)
    steps: list[str] = dataclasses.field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"totalCalls": self.total_calls}
        if self.failed_calls != 0:
            out["failedCalls"] = self.failed_calls
        if self.duplicate_calls != 0:
            out["duplicateCalls"] = self.duplicate_calls
        if self.top_tools:
            out["topTools"] = [tool.to_wire() for tool in self.top_tools]
        if self.duplicates:
            out["duplicates"] = list(self.duplicates)
        if self.failures:
            out["failures"] = list(self.failures)
        if self.heavy_calls:
            out["heavyCalls"] = list(self.heavy_calls)
        if self.steps:
            out["steps"] = list(self.steps)
        return out


@dataclasses.dataclass
class collapsedToolCall:
    index: int = 0
    call_id: str = ""
    tool: str = ""
    target: str = ""
    sig: str = ""
    failed: bool = False
    err_msg: str = ""
    duration_ms: int = 0
    output_bytes: int = 0
    start_at: dt.datetime | None = None
    end_at: dt.datetime | None = None


def _ts(value: dt.datetime | None) -> dt.datetime | None:
    return as_utc(value)


def build_tool_trace_summary(events: list[Any], node_id: str) -> ToolTraceSummary | None:
    node_id = (node_id or "").strip()
    all_tool: list[Any] = []
    node_tool: list[Any] = []
    for ev in events or []:
        if ev.category != "tool":
            continue
        all_tool.append(ev)
        if node_id != "" and ev.node_id == node_id:
            node_tool.append(ev)
    selected = node_tool if node_tool else all_tool
    if not selected:
        return None

    def cmp_events(a: Any, b: Any) -> int:
        if a.sequence != 0 and b.sequence != 0 and a.sequence != b.sequence:
            return -1 if a.sequence < b.sequence else 1
        ta, tb = _ts(a.timestamp), _ts(b.timestamp)
        if ta != tb:
            return -1 if (ta or dt.datetime.min) < (tb or dt.datetime.min) else 1
        if a.id < b.id:
            return -1
        if a.id > b.id:
            return 1
        return 0

    selected = sorted(selected, key=cmp_to_key(cmp_events))

    calls: list[collapsedToolCall] = []
    by_call_id: dict[str, collapsedToolCall] = {}

    for ev in selected:
        name = tool_event_name(ev)
        if name == "":
            continue
        call_id = (ev.tool_call_id or "").strip()
        if call_id == "" and ev.tool is not None:
            call_id = (ev.tool.call_id or "").strip()
        item = by_call_id.get(call_id) if call_id != "" else None
        ts = _ts(ev.timestamp)
        if item is None:
            item = collapsedToolCall(
                index=len(calls) + 1,
                call_id=call_id,
                tool=name,
                start_at=ts,
                end_at=ts,
            )
            calls.append(item)
            if call_id != "":
                by_call_id[call_id] = item
        else:
            if item.tool == "" or item.tool == "tool":
                item.tool = name
            if ts is not None and (item.start_at is None or ts < item.start_at):
                item.start_at = ts
            if ts is not None and (item.end_at is None or ts > item.end_at):
                item.end_at = ts
        target = tool_event_target(ev)
        if target != "" and item.target == "":
            item.target = target
        if ev.tool is not None and ev.tool.duration_ms > item.duration_ms:
            item.duration_ms = ev.tool.duration_ms
        ob = tool_event_output_bytes(ev)
        item.output_bytes = max(item.output_bytes, ob)
        if tool_event_failed(ev):
            item.failed = True
            msg = tool_event_error(ev)
            if msg != "" and item.err_msg == "":
                item.err_msg = msg

    if not calls:
        return None

    for c in calls:
        if c.duration_ms <= 0 and c.start_at is not None and c.end_at is not None and c.end_at > c.start_at:
            c.duration_ms = duration_ms(c.end_at - c.start_at)
        c.sig = normalize_tool_signature(c.tool, c.target)

    summary = ToolTraceSummary(total_calls=len(calls))
    tool_agg: dict[str, ToolHotspot] = {}
    sig_counts: dict[str, int] = {}
    sig_example: dict[str, collapsedToolCall] = {}
    heavy: list[collapsedToolCall] = []

    for c in calls:
        agg = tool_agg.get(c.tool)
        if agg is None:
            agg = ToolHotspot(tool=c.tool)
            tool_agg[c.tool] = agg
        agg.calls += 1
        agg.total_ms += c.duration_ms
        if c.failed:
            agg.failed += 1
            summary.failed_calls += 1
            if len(summary.failures) < maxTraceFailures:
                line = format_tool_call_label(c.tool, c.target)
                if c.err_msg != "":
                    line += ": " + trim_evo_text(c.err_msg, 120)
                summary.failures.append(f"#{c.index} {line}")
        if c.sig != "":
            sig_counts[c.sig] = sig_counts.get(c.sig, 0) + 1
            if c.sig not in sig_example:
                sig_example[c.sig] = c
        if c.duration_ms >= heavyCallDurationMs or c.output_bytes >= heavyCallOutputBytes:
            heavy.append(c)

    dups: list[tuple[str, int, collapsedToolCall]] = []
    for sig, count in sig_counts.items():
        if count <= 1:
            continue
        ex = sig_example[sig]
        extra = count - 1
        summary.duplicate_calls += extra
        agg = tool_agg.get(ex.tool)
        if agg is not None:
            agg.duplicates += extra
        dups.append((sig, count, ex))
    dups.sort(key=lambda d: (-d[1], d[2].index))
    for d in dups[:maxTraceDuplicates]:
        _, count, ex = d
        summary.duplicates.append(f"{format_tool_call_label(ex.tool, ex.target)} ×{count}")

    hotspots = list(tool_agg.values())
    hotspots.sort(key=lambda h: (-h.calls, -h.duplicates, -h.total_ms, h.tool))
    summary.top_tools = hotspots[:maxTraceHotspotTools]

    heavy.sort(key=lambda c: (-(c.duration_ms + int(c.output_bytes / 4)), c.index))
    for c in heavy[:maxTraceHeavyCalls]:
        parts: list[str] = []
        if c.duration_ms > 0:
            parts.append(f"{float(c.duration_ms) / 1000.0:.1f}s")
        if c.output_bytes > 0:
            parts.append(format_byte_size(c.output_bytes))
        summary.heavy_calls.append(
            f"#{c.index} {format_tool_call_label(c.tool, c.target)} ({', '.join(parts)})"
        )

    summary.steps = build_trace_steps(calls)
    return summary


def build_trace_steps(calls: list[collapsedToolCall]) -> list[str]:
    def format_step(c: collapsedToolCall) -> str:
        status = "ok"
        if c.failed:
            if c.err_msg != "":
                status = "fail: " + trim_evo_text(c.err_msg, 60)
            else:
                status = "fail"
        meta = status
        if c.duration_ms >= 1000:
            meta += f", {float(c.duration_ms) / 1000.0:.1f}s"
        return f"{c.index}. {format_tool_call_label(c.tool, c.target)} [{meta}]"

    if len(calls) <= maxTraceSteps:
        return [format_step(c) for c in calls]
    head_count = 10
    tail_count = maxTraceSteps - head_count - 1
    steps: list[str] = []
    for i in range(head_count):
        steps.append(format_step(calls[i]))
    omitted = len(calls) - head_count - tail_count
    steps.append(f"... (省略中间 {omitted} 步) ...")
    for i in range(len(calls) - tail_count, len(calls)):
        steps.append(format_step(calls[i]))
    return steps


def tool_event_name(ev: Any) -> str:
    if ev.tool is not None and (ev.tool.name or "").strip() != "":
        return ev.tool.name.strip()
    return (ev.name or "").strip()


def tool_event_failed(ev: Any) -> bool:
    if ev.tool is not None and ev.tool.success is not None and not ev.tool.success:
        return True
    return ev.error is not None or ev.phase == "error" or ev.level == "error"


def tool_event_error(ev: Any) -> str:
    if ev.error is not None and (ev.error.message or "").strip() != "":
        return ev.error.message.strip()
    if tool_event_failed(ev) and (ev.message or "").strip() != "":
        return ev.message.strip()
    return ""


def compact_attr_value(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        for key in preferredToolTargetKeys:
            if key in value:
                s = compact_attr_value(value[key])
                if s != "":
                    return s
        keys = sorted(value.keys())
        parts: list[str] = []
        for key in keys:
            s = compact_attr_value(value[key])
            if s != "":
                parts.append(str(key) + "=" + s)
                if len(parts) >= 2:
                    break
        return " ".join(parts)
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            s = compact_attr_value(item)
            if s != "":
                parts.append(s)
                if len(parts) >= 3:
                    break
        return " ".join(parts)
    return ""


def tool_event_target(ev: Any) -> str:
    attrs = ev.attributes
    if attrs:
        for key in preferredToolTargetKeys:
            if key in attrs:
                val = compact_attr_value(attrs[key])
                if val != "":
                    return trim_evo_text(val, 80)
    if ev.tool is not None and (ev.tool.operation or "").strip() != "":
        return trim_evo_text(ev.tool.operation.strip(), 80)
    if not tool_event_failed(ev) and (ev.message or "").strip() != "":
        return trim_evo_text(ev.message.strip(), 80)
    return ""


def tool_event_output_bytes(ev: Any) -> int:
    attrs = ev.attributes
    if not attrs:
        return 0
    for key in ("outputBytes", "output_bytes", "resultBytes", "size", "bytes"):
        if key in attrs:
            raw = attrs[key]
            if isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)) and raw > 0:
                return int(raw)
    for key in ("output", "result", "stdout"):
        value = attrs.get(key)
        if isinstance(value, str) and len(value) > 0:
            return len(value.encode("utf-8"))
    return 0


def normalize_tool_signature(tool: str, target: str) -> str:
    t = (tool or "").strip().lower()
    if t == "":
        return ""
    arg = " ".join((target or "").split()).lower()
    if arg == "":
        return ""
    return t + "|" + arg


def format_tool_call_label(tool: str, target: str) -> str:
    if target == "":
        return tool
    return f"{tool}({trim_evo_text(target, 72)})"


def format_byte_size(b: int) -> str:
    if b >= 1024:
        return f"{float(b) / 1024.0:.1f}KB"
    return f"{b}B"


BuildToolTraceSummary = build_tool_trace_summary
buildTraceSteps = build_trace_steps
normalizeToolSignature = normalize_tool_signature
formatToolCallLabel = format_tool_call_label
formatByteSize = format_byte_size

_ = re  # keep module import parity for future patterns
_ = dataclasses