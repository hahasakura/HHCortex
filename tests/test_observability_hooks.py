"""Observability hook and bridge helper tests."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess

import pytest

from hhcortex import config
from hhcortex.domain import models
from hhcortex.observability import (
    AdapterHooks,
    AdapterLegacyHooks,
    AdapterLive,
    AdapterOTEL,
    collector_traces_url,
    first_int64,
    hook_event,
    inject_codebuddy_env,
    match_adapter,
    summarize_hook_tool,
    watch_hook_file,
    write_code_buddy_hook_bridge,
    write_code_buddy_hook_bridge_at,
)


def test_hook_event_parses_tool_lifecycle():
    event, ok = hook_event(
        b'{"hook_event_name":"PreToolUse","tool_name":"Bash",'
        b'"tool_input":{"command":"git status"},"session_id":"s1",'
        b'"_agentflow_provider":"codex","_agentflow_hook_id":"audit",'
        b'"_agentflow_hook_name":"Audit"}'
    )
    assert ok
    assert event.source.adapter == AdapterHooks
    assert event.category == "tool"
    assert event.name == "tool.call"
    assert event.phase == "start"
    assert "Bash" in event.message
    assert "git status" in event.message
    assert event.source.provider == "codex"
    assert event.attributes["hookId"] == "audit"
    assert event.attributes["hookName"] == "Audit"


def test_hook_event_parses_execution_result():
    event, ok = hook_event(
        (
            '{"hook_event_name":"Stop","_agentflow_provider":"claude-code",'
            '"_agentflow_hook_id":"audit-stop",'
            '"_agentflow_hook_name":"记录会话结束",'
            '"_agentflow_matcher":"","_agentflow_language":"python",'
            '"_agentflow_execution_phase":"finish",'
            '"_agentflow_duration_ms":24,"_agentflow_exit_code":3,'
            '"_agentflow_stdout":"partial output",'
            '"_agentflow_stderr":"hook failed"}'
        ).encode()
    )
    assert ok
    assert event.category == "hook"
    assert event.name == "hook.finish"
    assert event.phase == "finish"
    assert event.level == "error"
    assert "失败（exit 3）" in event.message
    assert event.attributes["durationMs"] == 24
    assert event.attributes["stdout"] == "partial output"
    assert event.attributes["stderr"] == "hook failed"


def test_match_adapter():
    live = models.TelemetryEvent(
        source=models.TelemetrySource(adapter=AdapterLive)
    )
    hooks = models.TelemetryEvent(
        source=models.TelemetrySource(adapter=AdapterHooks)
    )
    legacy_hooks = models.TelemetryEvent(
        source=models.TelemetrySource(adapter=AdapterLegacyHooks)
    )
    otel = models.TelemetryEvent(
        source=models.TelemetrySource(adapter=AdapterOTEL)
    )
    platform = models.TelemetryEvent(
        source=models.TelemetrySource(adapter="agentflow-control-plane")
    )
    cases = [
        ("live", live, True),
        ("live", platform, True),
        ("live", hooks, False),
        ("live", otel, False),
        ("hooks", hooks, True),
        ("hooks", legacy_hooks, True),
        ("live", legacy_hooks, False),
        ("hooks", live, False),
        ("otel", otel, True),
        ("all", hooks, True),
    ]
    for view, event, want in cases:
        assert match_adapter(event, view) == want


def test_write_code_buddy_hook_bridge(tmp_path):
    write_code_buddy_hook_bridge(str(tmp_path))
    for rel in (
        os.path.join(".agentflow", "observability", "hook.py"),
        os.path.join(".agentflow", "codebuddy-settings.json"),
    ):
        assert (tmp_path / rel).is_file()
    raw = (tmp_path / ".agentflow" / "codebuddy-settings.json").read_text(
        encoding="utf-8"
    )
    assert "PreToolUse" in raw
    assert "base64 -d" in raw


def test_code_buddy_hook_command_self_heals(tmp_path):
    if shutil.which("bash") is None or shutil.which("python3") is None:
        pytest.skip("bash/python3 unavailable")
    rel_root = os.path.join(".agentflow", "hooks", "codebuddy")
    write_code_buddy_hook_bridge_at(str(tmp_path), rel_root)
    hook_path = tmp_path / rel_root / "hook.py"
    hook_path.unlink()
    settings_path = (
        tmp_path / ".agentflow" / "hooks" / "codebuddy-settings.json"
    )
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    hooks = settings["hooks"]
    pre = hooks["PreToolUse"]
    entry = pre[0]
    inner = entry["hooks"]
    first = inner[0]
    cmd = first["command"]
    assert "base64 -d" in cmd
    completed = subprocess.run(
        ["bash", "-lc", cmd],
        cwd=tmp_path,
        input='{"hook_event_name":"PreToolUse","tool_name":"Bash"}',
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert hook_path.is_file()


def test_inject_code_buddy_env(monkeypatch):
    prev = config.current()
    config.set_current(
        config.Endpoints(collector_base="http://127.0.0.1:50333")
    )
    monkeypatch.delenv("AGENTFLOW_OTEL_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("AGENTFLOW_OTEL_ENDPOINT", raising=False)
    try:
        env: dict[str, str] = {}
        inject_codebuddy_env(env, "run-1", "fix")
        assert env["CODEBUDDY_CODE_ENABLE_TELEMETRY"] == "1"
        assert (
            env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
            == "http://127.0.0.1:50333/api/otel/v1/traces"
        )
        assert "agentflow.run_id=run-1" in env["OTEL_RESOURCE_ATTRIBUTES"]
    finally:
        config.set_current(prev)


async def test_hook_watch_and_helpers(tmp_path):
    path = tmp_path / "nested" / "hooks.ndjson"
    await watch_hook_file("", lambda event: None)
    await watch_hook_file(str(path), None)
    assert collector_traces_url()
    path.parent.mkdir(parents=True, exist_ok=True)
    seen: list[str] = []
    got = asyncio.Event()

    async def emit(event: models.TelemetryEvent) -> None:
        seen.append(event.message)
        got.set()

    task = asyncio.create_task(
        watch_hook_file(str(path), emit, poll_interval=0.02)
    )
    try:
        path.write_text(
            '\nnot-json\n{"event":"Stop"}\n', encoding="utf-8"
        )
        await asyncio.wait_for(got.wait(), timeout=2.0)
        assert "stop" in seen[0]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_hook_branches():
    raws = [
        '{"hook_event_name":"PreToolUse","tool_name":"","tool_input":{"command":"  go   test "}}',
        '{"hookEventName":"PostToolUse","toolName":"Read","toolInput":{"path":" x "}}',
        '{"event":"Unknown","_agentflow_hook_name":"named"}',
        (
            '{"event":"Stop","_agentflow_hook_id":"h","_agentflow_hook_name":"hook",'
            '"_agentflow_execution_phase":"finish","_agentflow_exit_code":1,'
            '"_agentflow_duration_ms":12}'
        ),
    ]
    for raw in raws:
        event, ok = hook_event(raw.encode("utf-8"))
        assert ok and event.message
    _, ok = hook_event(b"bad")
    assert not ok
    mapping = {"a": 2, "b": 3}
    assert first_int64(mapping, "a") == (2, True)
    assert first_int64(mapping, "b") == (3, True)
    assert summarize_hook_tool("", None, None, True) == "tool 完成"