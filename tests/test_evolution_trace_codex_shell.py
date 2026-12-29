from __future__ import annotations

import json
from typing import Any

from hhcortex.domain.models import ErrorObservation, TelemetryEvent, ToolObservation
from hhcortex.evolution import build_tool_trace_summary


def _summarize_tool_call(name: str, item: dict[str, Any]) -> str:
    command = item.get("command")
    if isinstance(command, str) and command != "":
        return f"{name} {command}"
    return name


def _summarize_tool_result(name: str, failed: bool, output: str) -> str:
    if failed:
        clipped = output.splitlines()[0][:200] if output else ""
        return f"{name} 失败: {clipped}" if clipped else f"{name} 失败"
    return f"{name} 完成"


def _codex_command_event(frame_type: str, item: dict[str, Any]) -> TelemetryEvent:
    phase = "start" if frame_type == "item.started" else "finish"
    command = str(item.get("command") or "")
    call_id = str(item.get("id") or "")
    exit_code = item.get("exit_code", 0)
    success = exit_code == 0
    output = str(item.get("aggregated_output") or "")
    tool = ToolObservation(
        name="Shell",
        command=command,
        operation="command_execution" if phase == "finish" else "tool.call",
        call_id=call_id,
        success=success if phase == "finish" else None,
    )
    if phase == "start":
        message = f"Shell {command}"
        error = None
    else:
        message = _summarize_tool_result("Shell", not success, output)
        error = None if success else ErrorObservation(message=output)
    return TelemetryEvent(
        category="tool",
        name="tool.call",
        phase=phase,
        message=message,
        tool_call_id=call_id,
        attributes={"command": command, "exitCode": exit_code},
        tool=tool,
        error=error,
    )


def test_codex_shell_commands_stay_distinct_in_tool_trace() -> None:
    events: list[TelemetryEvent] = []

    def frame(frame_type: str, item_id: str, command: str, exit_code: int, output: str) -> None:
        item: dict[str, Any] = {"type": "command_execution", "id": item_id, "command": command}
        if frame_type == "item.completed":
            item["exit_code"] = exit_code
            item["aggregated_output"] = output
        raw = json.dumps({"type": frame_type, "item": item})
        payload = json.loads(raw)
        event = _codex_command_event(payload["type"], payload["item"])
        event.node_id = "build"
        event.sequence = len(events) + 1
        events.append(event)

    for c in [
        ("a", "go build ./...", 0, ""),
        ("b", "go test ./internal/foo/...", 1, "--- FAIL: TestFoo"),
        ("c", "git status --short", 0, " M a.go"),
        ("d", "git status --short", 0, " M a.go"),
    ]:
        frame("item.started", c[0], c[1], 0, "")
        frame("item.completed", c[0], c[1], c[2], c[3])

    trace = build_tool_trace_summary(events, "build")
    assert trace is not None
    assert trace.total_calls == 4 and trace.failed_calls == 1
    assert trace.duplicate_calls == 1 and len(trace.duplicates) == 1
    assert trace.duplicates[0] == "Shell(git status --short) ×2"
    assert len(trace.failures) == 1
    assert "Shell(go test ./internal/foo/...)" in trace.failures[0]
    assert len(trace.steps) == 4
    assert trace.steps[0].startswith("1. Shell(go build ./...)")