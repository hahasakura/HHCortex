"""CodeBuddy SOP stream and provider credential binding tests."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ExecutorDefinition,
    TelemetryEvent,
)
from hhcortex.runtime import codebuddy_background_stream as code_buddy_stream_module
from hhcortex.runtime.claude_endpoint import bind_claude_code_endpoint
from hhcortex.runtime.codebuddy_background_stream import (
    CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT,
    new_code_buddy_background_stream,
)
from hhcortex.runtime.command_binding import bind_command
from hhcortex.runtime.core import (
    CodeBuddyCredential,
    CommandSpec,
    InvocationOptions,
    ProviderCredential,
    RunCredentials,
)
from hhcortex.runtime.materialize import CompiledConfig
from hhcortex.runtime.process import compact_command
from hhcortex.runtime.protocol import ProtocolObserver
from hhcortex.runtime.provider import provider_for_kind, provider_invocation
from hhcortex.runtime.runner import ExecutorRunner, RemoteInvocation


class _LocalSandbox:
    def __init__(self, workspace: str, driver: str = "local") -> None:
        self._workspace = workspace
        self._driver = driver

    def driver(self) -> str:
        return self._driver

    def workspace(self) -> str:
        return self._workspace


def test_codebuddy_sop_input_remains_open_for_background_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executor = ExecutorDefinition(
        kind="codebuddy",
        binary="codebuddy",
        protocol="stream-json",
        args=["-p", "--input-format=text", "--output-format", "text"],
    )
    prepared = asyncio.run(
        ExecutorRunner().prepare_remote(
            str(workspace),
            RemoteInvocation(
                invocation_id="sop-node",
                executor=executor,
                agent=AgentDefinition(id="test-agent", name="Test Agent"),
                prompt="line 1\nline 2",
                options={"resume_session_id": "session-1"},
                driver="local",
            ),
        )
    )
    argv = prepared.command.argv
    assert _value_after(argv, "--input-format") == "stream-json"
    assert _value_after(argv, "--output-format") == "stream-json"
    assert _value_after(argv, "--resume") == "session-1"
    assert "line 1\nline 2" not in argv

    phases: list[str] = []
    events: list[TelemetryEvent] = []

    def sink(event: TelemetryEvent) -> None:
        events.append(event)
        if event.name == "agent.background":
            phases.append(event.phase)

    observer = ProtocolObserver(executor, sink)
    command, close_input, err = observer.open_sop_input(prepared.command)
    assert err is None
    try:
        assert command is not prepared.command
        assert isinstance(command.code_buddy_sop_input, bytes)
        line = command.stdin.readline()
        frame = json.loads(line.decode("utf-8"))
        assert frame == {
            "type": "user",
            "message": {"role": "user", "content": "line 1\nline 2"},
        }

        def handle(line: str) -> None:
            observer.handle(TelemetryEvent(name="process.stdout", message=line))

        handle(
            '{"type":"system","subtype":"task_started","task_type":"Agent","task_id":"agent-1"}'
        )
        handle(
            '{"type":"system","subtype":"task_started","task_type":"Agent","task_id":"agent-2"}'
        )
        handle(
            '{"type":"system","subtype":"task_started","task_type":"Bash","task_id":"bash-1"}'
        )
        handle(
            '{"type":"result","parent_tool_use_id":"agent-call","result":"child output"}'
        )
        handle(
            '{"type":"error","parent_tool_use_id":"agent-call","error":"child error"}'
        )
        assert not observer.adapter.finished()
        handle('{"type":"result","result":"parent output"}')
        handle(
            '{"type":"system","subtype":"task_updated","task_id":"agent-1",'
            '"patch":{"status":"completed"}}'
        )
        assert not observer.adapter.completed().is_set()
        handle(
            '{"type":"system","subtype":"task_notification","task_id":"agent-2",'
            '"status":"completed"}'
        )
        assert asyncio.run(command.stdin.read(1)) == b""
        assert observer.visible_output() == "parent output"
        assert phases == ["start", "start", "finish", "finish"]
    finally:
        if callable(close_input):
            close_input()


def test_codebuddy_background_stream_timeout_warning() -> None:
    reader = _ClosingStream()
    stream = new_code_buddy_background_stream(reader)
    events: list[TelemetryEvent] = []

    def emit(event: TelemetryEvent) -> None:
        events.append(event)

    stream.observe_task(
        {
            "type": "system",
            "subtype": "task_started",
            "task_type": "Agent",
            "task_id": "agent-1",
        },
        emit,
    )
    stream.observe_stdout('{"type":"result","result":"parent output"}')
    # The stream keeps the input open until the grace timer expires.
    assert not reader.closed
    # Force the timeout completion path deterministically.
    stream._on_grace_timeout()
    assert reader.closed
    assert stream.is_drained()
    warning = stream.timeout_event()
    assert warning.name == CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT
    assert warning.level == "warn"
    assert warning.attributes["taskIds"] == ["agent-1"]
    assert warning.attributes["graceMs"] == 5000


def test_codebuddy_sop_finishes_when_child_never_reports_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    monkeypatch.setattr(
        code_buddy_stream_module, "CODE_BUDDY_BACKGROUND_RESULT_GRACE", 0.05
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    stdin_closed: list[bool] = []
    result_line = '{"type":"result","result":"","is_error":false}'

    class StubSandbox:
        def id(self) -> str:
            return "stub"

        def driver(self) -> str:
            return "local"

        def workspace(self) -> str:
            return str(workspace)

        async def exec(
            self, ctx: Any, command: CommandSpec, sink: Any = None
        ) -> tuple[str, None]:
            assert command.stdin is not None
            first = await asyncio.to_thread(command.stdin.readline)
            assert json.loads(first.decode("utf-8"))["type"] == "user"
            if sink is not None:
                sink(
                    TelemetryEvent(
                        name="process.stdout",
                        message='{"type":"system","subtype":"task_started",'
                        '"task_type":"Agent","task_id":"agent-1"}',
                    )
                )
                sink(TelemetryEvent(name="process.stdout", message=result_line))
            extra = await asyncio.to_thread(command.stdin.readline)
            stdin_closed.append(extra == b"")
            return result_line, None

    warnings: list[TelemetryEvent] = []

    def sink(event: TelemetryEvent) -> None:
        if event.name == CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT:
            warnings.append(event)

    output, err = asyncio.run(
        asyncio.wait_for(
            ExecutorRunner().run(
                None,
                StubSandbox(),
                "test",
                ExecutorDefinition(
                    kind="codebuddy", binary="codebuddy", protocol="stream-json"
                ),
                AgentDefinition(id="test", name="Test"),
                AgentAssetBundle(),
                "prompt",
                InvocationOptions(disable_browser=True),
                sink,
            ),
            timeout=5,
        )
    )
    assert err is None, err
    assert '"type":"result"' in output
    assert stdin_closed == [True]
    assert warnings, "missing timeout warning for unreported child"
    warning = warnings[-1]
    assert warning.level == "warn"
    assert warning.attributes["taskIds"] == ["agent-1"]


class _ClosingStream:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _value_after(argv: list[str], flag: str) -> str:
    for index, value in enumerate(argv):
        if value == flag and index + 1 < len(argv):
            return argv[index + 1]
        if value.startswith(flag + "="):
            return value.split("=", 1)[1]
    return ""


def test_provider_credential_binding_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "host-openai")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-anthropic")
    monkeypatch.setenv("CODEBUDDY_API_KEY", "host-codebuddy")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "host-codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "host-claude"))
    creds = RunCredentials(
        code_buddy=CodeBuddyCredential(
            api_key="codebuddy-user-secret", internet_environment="ioa"
        ),
        codex=ProviderCredential(
            api_key="codex-user-secret", base_url="https://codex.example/v1"
        ),
        claude_code=ProviderCredential(
            api_key="claude-user-secret", base_url="https://claude.example"
        ),
    )
    for kind in ("codebuddy", "codex", "claude-code"):
        workspace = tmp_path / ("workspace-" + kind)
        workspace.mkdir()
        sandbox = _LocalSandbox(str(workspace))
        command = provider_for_kind(kind).prepare(
            provider_invocation(
                executor=ExecutorDefinition(kind=kind, binary=kind),
                compiled=CompiledConfig(agent_root=".agentflow/probe"),
                prompt="test",
                driver="local",
            )
        )
        bound = asyncio.run(
            bind_command(None, sandbox, str(workspace), command, creds)
        )
        assert "user-secret" not in " ".join(bound.argv)
        assert bound.environment["OPENAI_API_KEY"] == ""
        assert bound.environment["ANTHROPIC_AUTH_TOKEN"] == ""
        home = bound.environment["HOME"]
        assert home.startswith(str(workspace) + os.path.sep)
        skip = bound.environment.get("CODEBUDDY_SKIP_BUILTIN_MARKETPLACE", "")
        assert (skip == "1") is (kind == "codebuddy")
        if kind == "codebuddy":
            assert bound.environment["CODEBUDDY_API_KEY"] == "codebuddy-user-secret"
            assert bound.environment["CODEBUDDY_INTERNET_ENVIRONMENT"] == "ioa"
            assert bound.environment["CODEX_API_KEY"] == ""
            assert bound.environment["ANTHROPIC_API_KEY"] == ""
        elif kind == "codex":
            assert bound.environment["CODEX_API_KEY"] == "codex-user-secret"
            assert bound.environment["ANTHROPIC_API_KEY"] == ""
            assert (
                bound.environment["CODEX_HOME"]
                == home.replace("\\", "/") + "/.codex"
            )
            assert "https://codex.example/v1" in " ".join(bound.argv)
        else:
            assert bound.environment["ANTHROPIC_API_KEY"] == "claude-user-secret"
            assert bound.environment["ANTHROPIC_BASE_URL"] == "https://claude.example"
            assert bound.environment["CODEX_API_KEY"] == ""
            assert (
                bound.environment["CLAUDE_CONFIG_DIR"]
                == home.replace("\\", "/") + "/.claude"
            )
        with pytest.raises(ValueError, match="未配置"):
            asyncio.run(
                bind_command(None, sandbox, str(workspace), command, RunCredentials())
            )

    plain_workspace = tmp_path / "plain-workspace"
    plain_workspace.mkdir()
    plain = asyncio.run(
        bind_command(
            None,
            _LocalSandbox(str(plain_workspace)),
            str(plain_workspace),
            CommandSpec(argv=["true"]),
            creds,
        )
    )
    for key in ("CODEBUDDY_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"):
        assert plain.environment[key] == ""
    redacted = compact_command(
        [
            "docker",
            "exec",
            "-e",
            "CODEX_API_KEY=codex-user-secret",
            "-e",
            "ANTHROPIC_API_KEY=claude-user-secret",
        ]
    )
    assert "user-secret" not in redacted


def test_claude_code_bearer_credential_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-token")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "host-login")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = _LocalSandbox(str(workspace))
    command = CommandSpec(
        argv=["claude", "-p", "test"],
        provider="claude-code",
        credential_bindings=["claude-code"],
    )
    creds = RunCredentials(
        claude_code=ProviderCredential(
            api_key=" bEaReR  fixture-gateway-token ",
            base_url="https://gateway.example/anthropic",
        )
    )
    bound = asyncio.run(
        bind_command(None, sandbox, str(workspace), command, creds)
    )
    assert bound.environment["ANTHROPIC_BASE_URL"] == creds.claude_code.base_url
    assert bound.environment["ANTHROPIC_AUTH_TOKEN"] == "fixture-gateway-token"
    assert bound.environment["ANTHROPIC_API_KEY"] == ""
    assert bound.environment["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert (
        "fixture-gateway-token"
        not in compact_command(
            ["docker", "exec", "-e", "ANTHROPIC_AUTH_TOKEN=fixture-gateway-token"]
        )
    )


def test_claude_code_endpoint_only_disables_tool_search_for_deepseek() -> None:
    cases = [
        (
            " https://api.deepseek.com/anthropic ",
            "https://api.deepseek.com/anthropic",
            "false",
            "1",
        ),
        ("", "https://api.anthropic.com", "auto", ""),
        (
            "https://api.deepseek.com.example.org/anthropic",
            "https://api.deepseek.com.example.org/anthropic",
            "auto",
            "",
        ),
    ]
    for base_url, want_url, want_tool_search, want_disable_betas in cases:
        env = {"ENABLE_TOOL_SEARCH": "auto"}
        bind_claude_code_endpoint(env, base_url)
        assert env["ANTHROPIC_BASE_URL"] == want_url
        assert env["ENABLE_TOOL_SEARCH"] == want_tool_search
        assert env.get("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", "") == want_disable_betas