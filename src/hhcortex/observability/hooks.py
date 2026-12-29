"""Telemetry hook bridge, hook NDJSON parsing and adapter selection."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hhcortex import config
from hhcortex.domain import models

AdapterLive = "anthropic-stream-v1"
AdapterHooks = "agent-hooks-v1"
AdapterLegacyHooks = "codebuddy-hooks-v1"
AdapterOTEL = "otlp-v1"
AdapterLegacyOTEL = "codebuddy-otel-v1"

_HOOKS = (AdapterHooks, AdapterLegacyHooks)
_OTEL = (AdapterOTEL, AdapterLegacyOTEL)

hookPython = """#!/usr/bin/env python3
import json, os, sys, time
raw = sys.stdin.read()
try:
    payload = json.loads(raw) if raw.strip() else {}
except Exception:
    payload = {"raw": raw[:4000]}
if not isinstance(payload, dict):
    payload = {"payload": payload}
payload["_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
path = os.environ.get("AGENTFLOW_HOOK_OUTPUT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks.ndjson")
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "a", encoding="utf-8") as f:
    f.write(json.dumps(payload, ensure_ascii=False) + "\\n")
"""
hook_python = hookPython


def _go_json_indent(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def write_file_if_changed(path: str | os.PathLike[str], data: bytes | str, mode: int) -> None:
    target = Path(path)
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    perm = mode & 0o777
    try:
        info = os.lstat(target)
        if stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == perm:
            try:
                if target.read_bytes() == payload:
                    return
            except OSError:
                pass
    except OSError:
        pass
    fd, temp = tempfile.mkstemp(
        prefix="." + target.name + ".tmp-", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.chmod(temp, perm)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def code_buddy_hook_command(relative_script_path: str) -> str:
    script = (relative_script_path or "").replace("\\", "/")
    encoded = base64.b64encode(hookPython.encode("utf-8")).decode("ascii")
    return (
        f"bash -lc 'H={script}; if [ ! -f \"$H\" ]; then mkdir -p \"$(dirname \"$H\")\" "
        f"&& echo {encoded} | base64 -d > \"$H\" && chmod +x \"$H\"; fi; exec python3 \"$H\"'"
    )


def write_code_buddy_hook_bridge(workspace: str) -> None:
    write_code_buddy_hook_bridge_at(
        workspace, os.path.join(".agentflow", "observability")
    )


def write_code_buddy_hook_bridge_at(workspace: str, relative_root: str) -> None:
    root = os.path.join(workspace, relative_root)
    os.makedirs(root, mode=0o755, exist_ok=True)
    script = os.path.join(root, "hook.py")
    write_file_if_changed(script, hookPython, 0o755)
    command = code_buddy_hook_command(os.path.join(relative_root, "hook.py"))

    def hook(timeout: int) -> dict[str, Any]:
        return {
            "hooks": [
                {"type": "command", "command": command, "timeout": timeout}
            ]
        }

    settings = {
        "hooks": {
            "SessionStart": [hook(5)],
            "UserPromptSubmit": [hook(5)],
            "PreToolUse": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": command, "timeout": 8}
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": command, "timeout": 10}
                    ],
                }
            ],
            "Stop": [hook(8)],
        }
    }
    raw = _go_json_indent(settings)
    settings_path = os.path.join(
        workspace, os.path.dirname(relative_root), "codebuddy-settings.json"
    )
    write_file_if_changed(settings_path, raw, 0o600)


def hook_file(workspace: str) -> str:
    return os.path.join(workspace, ".agentflow", "observability", "hooks.ndjson")


def hook_file_at(workspace: str, relative_root: str) -> str:
    return os.path.join(workspace, relative_root, "hooks.ndjson")


def clip(value: str, n: int) -> str:
    """Clip hook output to a byte limit and trim whitespace."""
    value = (value or "").strip()
    raw = value.encode("utf-8")
    if len(raw) <= n:
        return value
    if n < 0:
        raise ValueError("negative clip length")
    return raw[:n].decode("utf-8", errors="replace") + "…"


def first_string(mapping: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip() != "":
            return value.strip()
    return ""


def first_int64(mapping: dict[str, Any], *keys: str) -> tuple[int, bool]:
    for key in keys:
        if key not in mapping:
            continue
        value = mapping[key]
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value, True
        if isinstance(value, float):
            return int(value), True
    return 0, False


def hook_tool_detail(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in (
        "command",
        "cmd",
        "path",
        "file_path",
        "filePath",
        "pattern",
        "glob",
        "query",
    ):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip() != "":
            return " ".join(value.split())
    return ""


def summarize_hook_tool(
    tool: str, input_a: Any, input_b: Any, done: bool
) -> str:
    label = (tool or "").strip()
    if label == "":
        label = "tool"
    detail = hook_tool_detail(input_a)
    if detail == "":
        detail = hook_tool_detail(input_b)
    if done:
        if detail == "":
            return label + " 完成"
        return clip(label + " 完成: " + detail, 180)
    if detail == "":
        return label
    return clip(label + " " + detail, 180)


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def hook_event(raw: bytes | str) -> tuple[models.TelemetryEvent, bool]:
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    else:
        text = raw
    try:
        payload = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return models.TelemetryEvent(), False
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return models.TelemetryEvent(), False
    name = first_string(payload, "hook_event_name", "hookEventName", "event")
    tool = first_string(payload, "tool_name", "toolName")
    msg = name.strip()
    category, event_name, phase = (
        "lifecycle",
        "hook." + name.lower(),
        "progress",
    )
    lowered = name.lower()
    if lowered == "sessionstart":
        msg, event_name, phase = (
            "hook: session start",
            "agent.initialized",
            "start",
        )
    elif lowered == "userpromptsubmit":
        msg, category, event_name = (
            "hook: prompt submitted",
            "lifecycle",
            "agent.prompt",
        )
    elif lowered == "pretooluse":
        category, event_name, phase = "tool", "tool.call", "start"
        msg = summarize_hook_tool(
            tool, payload.get("tool_input"), payload.get("toolInput"), False
        )
    elif lowered == "posttooluse":
        category, event_name, phase = "tool", "tool.call", "finish"
        msg = summarize_hook_tool(
            tool, payload.get("tool_input"), payload.get("toolInput"), True
        )
    elif lowered == "stop":
        msg, event_name, phase = (
            "hook: session stop",
            "agent.completed",
            "finish",
        )
    if msg == "":
        msg = "hook event"
    provider = first_string(payload, "_agentflow_provider")
    if provider == "":
        provider = "codebuddy"
    hook_id = first_string(payload, "_agentflow_hook_id")
    hook_name = first_string(payload, "_agentflow_hook_name")
    execution_phase = first_string(payload, "_agentflow_execution_phase")
    exit_code, has_exit_code = first_int64(payload, "_agentflow_exit_code")
    duration_ms, has_duration = first_int64(payload, "_agentflow_duration_ms")
    if hook_id != "" and execution_phase in ("start", "finish"):
        category, event_name, phase = (
            "hook",
            "hook." + execution_phase,
            execution_phase,
        )
        label = hook_name
        if label == "":
            label = hook_id
        if execution_phase == "start":
            msg = label + " · " + name + " · 开始"
        else:
            status_text = "成功"
            if has_exit_code and exit_code != 0:
                status_text = f"失败（exit {exit_code}）"
            msg = label + " · " + name + " · " + status_text
            if has_duration:
                msg += f" · {duration_ms} ms"
    elif hook_name != "":
        msg = hook_name + " · " + msg
    attributes: dict[str, Any] = {"hook": name, "tool": tool}
    if hook_id != "":
        attributes["hookId"] = hook_id
    if hook_name != "":
        attributes["hookName"] = hook_name
    attribute_map = {
        "_agentflow_execution_phase": "executionPhase",
        "_agentflow_matcher": "matcher",
        "_agentflow_language": "language",
        "_agentflow_stdout": "stdout",
        "_agentflow_stderr": "stderr",
        "_agentflow_repository_id": "repositoryId",
        "_agentflow_repository_name": "repositoryName",
        "_agentflow_repository_dir": "repositoryDir",
    }
    for source, target in attribute_map.items():
        value = first_string(payload, source)
        if value != "":
            attributes[target] = clip(value, 2000)
    if has_exit_code:
        attributes["exitCode"] = exit_code
    if has_duration:
        attributes["durationMs"] = duration_ms
    level = ""
    if has_exit_code and exit_code != 0:
        level = "error"
    return (
        models.TelemetryEvent(
            category=category,
            name=event_name,
            phase=phase,
            level=level,
            message=clip(msg, 180),
            session_id=first_string(payload, "session_id", "sessionId"),
            tool_call_id=first_string(payload, "tool_use_id", "toolUseId"),
            source=models.TelemetrySource(
                layer="executor",
                adapter=AdapterHooks,
                provider=provider,
                protocol="hooks",
            ),
            attributes=attributes,
        ),
        True,
    )


def _read_hook_lines(path: str | Path, offset: int) -> tuple[list[tuple[models.TelemetryEvent, bool]], int]:
    events: list[tuple[models.TelemetryEvent, bool]] = []
    try:
        with open(path, "rb") as handle:
            if offset > 0:
                try:
                    handle.seek(offset)
                except OSError:
                    offset = 0
                    handle.seek(0)
            data = handle.read()
            # Match bufio.Scanner: split on newlines, drop a trailing CR, emit the
            # final token even without a terminating newline.
            pieces = data.split(b"\n")
            if data.endswith(b"\n"):
                pieces = pieces[:-1]
            for piece in pieces:
                if piece.endswith(b"\r"):
                    piece = piece[:-1]
                line = piece.decode("utf-8", errors="replace").strip()
                if line == "":
                    continue
                events.append(hook_event(line))
            try:
                offset = os.fstat(handle.fileno()).st_size
            except OSError:
                offset = handle.tell()
    except OSError:
        return [], offset
    return events, offset


async def watch_hook_file(
    path: str,
    emit: Callable[[models.TelemetryEvent], Any] | None,
    stop: asyncio.Event | None = None,
    *,
    poll_interval: float = 0.25,
) -> None:
    """Watch an NDJSON hook file and emit parsed events as new lines arrive."""
    if not path or emit is None:
        return
    try:
        await asyncio.to_thread(os.makedirs, os.path.dirname(path), 0o755, True)
    except OSError:
        pass
    offset = 0

    async def dispatch() -> None:
        nonlocal offset
        events, offset = await asyncio.to_thread(_read_hook_lines, path, offset)
        for event, ok in events:
            if not ok:
                continue
            result = emit(event)
            if inspect.isawaitable(result):
                await result

    try:
        await dispatch()
        while True:
            if stop is not None and stop.is_set():
                return
            if stop is None:
                await asyncio.sleep(poll_interval)
            else:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_interval)
                except TimeoutError:
                    pass
            await dispatch()
            if stop is not None and stop.is_set():
                return
    except asyncio.CancelledError:
        await dispatch()
        raise


def match_adapter(event: models.TelemetryEvent, view: str) -> bool:
    adapter = event.source.adapter
    view = (view or "").strip()
    if view in ("", "all"):
        return True
    if view == "hooks":
        return adapter in _HOOKS
    if view == "otel":
        return adapter in _OTEL
    if view == "live":
        return adapter not in _HOOKS and adapter not in _OTEL
    return adapter == view


def collector_traces_url() -> str:
    value = os.environ.get("AGENTFLOW_OTEL_TRACES_ENDPOINT", "").strip()
    if value != "":
        return value
    base = os.environ.get("AGENTFLOW_OTEL_ENDPOINT", "").strip()
    if base == "":
        base = config.current().collector_base + "/api/otel"
    return base.rstrip("/") + "/v1/traces"


def inject_codebuddy_env(
    env: dict[str, str] | None, run_id: str, node_id: str
) -> None:
    if env is None:
        return
    env["AGENTFLOW_RUN_ID"] = run_id
    env["AGENTFLOW_NODE_ID"] = node_id
    env["CODEBUDDY_CODE_ENABLE_TELEMETRY"] = "1"
    env["CLAUDE_CODE_ENABLE_TELEMETRY"] = "1"
    env["OTEL_TRACES_EXPORTER"] = "otlp"
    env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
    env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = collector_traces_url()
    env["OTEL_LOG_TOOL_DETAILS"] = "1"
    env["OTEL_RESOURCE_ATTRIBUTES"] = (
        f"agentflow.run_id={run_id},agentflow.node_id={node_id},"
        "service.name=agentflow-codebuddy"
    )


WriteCodeBuddyHookBridge = write_code_buddy_hook_bridge
writeCodeBuddyHookBridge = write_code_buddy_hook_bridge
WriteCodeBuddyHookBridgeAt = write_code_buddy_hook_bridge_at
writeCodeBuddyHookBridgeAt = write_code_buddy_hook_bridge_at
writeFileIfChanged = write_file_if_changed
codeBuddyHookCommand = code_buddy_hook_command
HookFile = hook_file
hookFile = hook_file
HookFileAt = hook_file_at
hookFileAt = hook_file_at
HookEvent = hook_event
hookEvent = hook_event
firstInt64 = first_int64
summarizeHookTool = summarize_hook_tool
hookToolDetail = hook_tool_detail
WatchHookFile = watch_hook_file
watchHookFile = watch_hook_file
firstString = first_string
MatchAdapter = match_adapter
matchAdapter = match_adapter
CollectorTracesURL = collector_traces_url
collectorTracesURL = collector_traces_url
InjectCodeBuddyEnv = inject_codebuddy_env
injectCodeBuddyEnv = inject_codebuddy_env