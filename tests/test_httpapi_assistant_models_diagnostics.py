"""Tests for assistant diagnostic helpers and environment.

Process/CLI integration scenarios that need external binaries or live gateways are
covered by the engine tests and are not duplicated here.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from hhcortex.domain import models
from hhcortex.httpapi import assistant_diagnostic_environment as env
from hhcortex.httpapi import assistant_diagnostic_evidence as ev
from hhcortex.httpapi import assistant_diagnostics as diag


def _generation(**overrides):
    data = {
        "id": "diag-turn",
        "session_id": "diag-session",
        "status": "running",
    }
    data.update(overrides)
    return models.AssistantGeneration(**data)


def _event(**overrides):
    data = {
        "id": "evt",
        "name": "process.stdout",
        "message": "",
        "attributes": {},
    }
    data.update(overrides)
    return models.TelemetryEvent(**data)


def test_native_milestone_classifies_protocol_events() -> None:
    cases = [
        ({"type": "system", "subtype": "init"}, "cli.initialized", True),
        ({"result": {"userAgent": "codex_cli_rs/0.40.0"}}, "cli.initialized", True),
        ({"event": "init"}, "cli.initialized", True),
        ({"type": "system", "subtype": "status"}, "", False),
        ({"method": "turn/started"}, "model.turn_started", False),
        ({"type": "turn_start"}, "model.turn_started", False),
        ({"method": "item/agentMessage/delta"}, "model.first_output_delta", True),
        ({"method": "item/reasoning/summaryTextDelta"}, "model.first_output_delta", True),
        ({"method": "item/reasoning/textDelta"}, "model.first_output_delta", True),
        (
            {"type": "stream_event", "event": {"type": "content_block_delta"}},
            "model.first_output_delta",
            True,
        ),
        (
            {"type": "stream_event", "event": {"type": "message_start"}},
            "",
            False,
        ),
        ({"type": "model.streaming"}, "model.first_output_delta", True),
        ({"type": "message_update"}, "model.first_output_delta", True),
        ({"method": "turn/completed"}, "model.turn_finished", False),
        ({"type": "result"}, "protocol.result_received", False),
        ({"type": "final"}, "protocol.result_received", False),
        ({"type": "agent_end"}, "protocol.result_received", False),
        ({"type": "result", "event": "init"}, "cli.initialized", True),
        ({"type": "assistant", "method": "item/started"}, "", False),
        ({}, "", False),
    ]
    for raw, milestone, dedupe in cases:
        assert ev.native_milestone(raw) == (milestone, dedupe), raw
    assert ev.native_milestone(None) == ("", False)  # type: ignore[arg-type]


def test_native_metadata_records_milestones_with_per_attempt_dedupe() -> None:
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    user = models.User(id=1)
    first = collector.begin("codex", "model-a", False, user)
    lines = [
        '{"type":"system","subtype":"init"}',
        '{"type":"system","subtype":"init"}',
        '{"method":"turn/started"}',
        '{"method":"item/agentMessage/delta"}',
        '{"method":"item/reasoning/textDelta"}',
        '{"method":"turn/completed"}',
        '{"method":"turn/started"}',
        '{"method":"item/agentMessage/delta"}',
        '{"method":"turn/completed"}',
        '{"type":"system","subtype":"status"}',
    ]
    for line in lines:
        first.protocol(line)
    second = collector.begin("codex", "model-a", True, user)
    second.protocol('{"type":"system","subtype":"init"}')
    second.protocol('{"method":"item/agentMessage/delta"}')

    counts: dict[str, dict[str, int]] = {}
    for event in collector.snapshot(_generation()).timeline:
        if event.source != "cli":
            continue
        counts.setdefault(event.attempt_id, {})
        counts[event.attempt_id][event.kind] = counts[event.attempt_id].get(event.kind, 0) + 1
    assert counts[first.id] == {
        "cli.initialized": 1,
        "model.turn_started": 2,
        "model.first_output_delta": 1,
        "model.turn_finished": 2,
    }
    assert counts[second.id] == {
        "cli.initialized": 1,
        "model.first_output_delta": 1,
    }


def test_native_metadata_version_and_session_ids_are_retained() -> None:
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    user = models.User(id=1)
    attempt = collector.begin("codex", "codex:gpt-5", True, user)
    attempt.nativeMetadata({"result": {"userAgent": "codex_cli_rs/0.40.0"}})
    attempt.nativeMetadata(
        {
            "session_id": "native-session",
            "method": "turn/started",
            "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}},
        }
    )
    attempt.nativeMetadata(
        {
            "type": "session.updated",
            "payload": {"requestHeaders": {"x-zcode-app-version": "0.17.1"}},
        }
    )
    report = collector.snapshot(_generation())
    att = report.attempts[0]
    assert att.cli_version == "0.40.0"
    assert att.version_source == "native_handshake"
    assert att.native_session_id == "thread-1"
    assert att.native_turn_id == "turn-1"

    zcode = diag.newAssistantDiagnosticsCollector(_generation())
    zattempt = zcode.begin("zcode", "zcode:model", False, user)
    zattempt.nativeMetadata(
        {
            "type": "session.updated",
            "payload": {"requestHeaders": {"x-zcode-app-version": "0.17.1"}},
        }
    )
    zatt = zcode.snapshot(_generation()).attempts[0]
    assert zatt.cli_version == "0.17.1"
    assert zatt.version_source == "native_protocol"


def test_sanitize_diagnostic_redacts_secrets_urls_paths_and_pem() -> None:
    user = models.User(
        id=1,
        git_token="git-secret",
        gongfeng_refresh_token="refresh-secret",
        agent_cli_credentials={
            "zcode": models.AgentCLICredential(api_key="agent-secret"),
        },
    )
    pem_block = (
        "-----BEGIN "
        + "PRIVATE KEY-----\nprivate-key-content\n-----END "
        + "PRIVATE KEY-----"
    )
    raw = (
        '{"api_key":"unrecognized-key","Authorization":"Bearer unknown-bearer","password":"unknown-pass"}\n'
        "https://username:url-pass@example.com/v1?signature=url-secret#fragment-secret\n"
        "git-secret refresh-secret agent-secret sk-abcdefghijklmnopqrstuvwxyz\n"
        + pem_block
        + "\n/home/user/.config/private.json C:\\Users\\user\\private.json"
    )
    out = ev.sanitize_assistant_diagnostic(raw, user, 8192)
    for secret in (
        "unrecognized-key",
        "unknown-bearer",
        "unknown-pass",
        "url-pass",
        "url-secret",
        "fragment-secret",
        "git-secret",
        "refresh-secret",
        "agent-secret",
        "sk-abc",
        "private-key-content",
        "/home/user",
        "C:\\Users",
    ):
        assert secret not in out
    assert "<redacted>" in out
    assert "https://example.com/v1" in out


def test_collector_bounds_attempts_stderr_events_and_snapshot_is_immutable() -> None:
    user = models.User(id=1)
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    for _ in range(20):
        attempt = collector.begin("codebuddy", "model", False, user)
        for _ in range(80):
            attempt.stderr("x" * 2048)
            attempt.protocol(
                '{"type":"error","error":{"message":"sample failure","requestId":"req-example"},'
                '"input":{"password":"never keep tool input"}}'
            )
    report = collector.snapshot(_generation())
    assert len(report.attempts) == 16
    assert report.truncated is True
    for attempt in report.attempts:
        assert len(attempt.stderr) <= 20
        assert len(attempt.events) <= 40
    raw = json.dumps(report.to_wire(), ensure_ascii=False)
    assert "never keep tool input" not in raw
    assert report.attempts[0].events or report.attempts[-1].events

    # Snapshot must not change when another attempt is appended later.
    first_len = len(report.attempts)
    first_event_count = len(report.attempts[-1].events)
    collector.begin("codebuddy", "second-model", True, user).stderr("new output")
    snapshot_again = collector.snapshot(_generation())
    assert len(report.attempts) == first_len
    assert len(report.attempts[-1].events) == first_event_count
    assert len(snapshot_again.attempts) <= 16


def test_protocol_events_extract_metadata_and_error_event() -> None:
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    user = models.User(id=1)
    attempt = collector.begin("codebuddy", "model", False, user)
    attempt.protocol(
        json.dumps(
            {
                "type": "error",
                "error": {
                    "message": "rate limit reached",
                    "code": "rate_limit",
                    "statusCode": 429,
                    "requestId": "request-example",
                    "traceId": "trace-example",
                    "retryable": True,
                },
            }
        )
    )
    report = collector.snapshot(_generation())
    events = report.attempts[0].events
    assert len(events) == 1
    event = events[0]
    assert event.kind == "provider.error"
    assert event.request_id == "request-example"
    assert event.trace_id == "trace-example"
    assert event.status_code == 429
    assert event.retryable is True
    assert "rate limit reached" in event.message


def test_diagnostic_text_error_and_status_helpers() -> None:
    assert ev.diagnostic_error_text(json.dumps("plain text")) == "plain text"
    assert ev.diagnostic_error_text(b'{"message":"m","error":"e"}') == "m e"
    assert ev.diagnostic_error_text([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "a\nb"
    assert ev.diagnostic_error_text("not-json") == ""
    assert ev.diagnostic_error_text('{"message":"bad")') == ""

    assert ev.assistant_http_status("HTTP/1.1 429 Too Many Requests") == 429
    assert ev.assistant_http_status("status code: 503") == 503
    assert ev.assistant_http_status("401 Unauthorized") == 401
    assert ev.assistant_http_status("403") == 403
    assert ev.assistant_http_status("all good") == 0
    assert ev.is_credential_rejection("401 Unauthorized")
    assert not ev.is_credential_rejection("HTTP/1.1 401 Unauthorized with a long trailing explanation")

    event = models.AssistantDiagnosticEvent(message="request_id=req-1234 traceId=trace-5678 HTTP 500 failed")
    ev.diagnostic_text_metadata(event)
    assert event.request_id == "req-1234"
    assert event.trace_id == "trace-5678"
    assert event.status_code == 500


def test_tools_event_tracks_cli_tool_lifecycle_and_error_text() -> None:
    user = models.User(id=1)
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    attempt = collector.begin("claude-code", "model", False, user)
    attempt.tools(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "tool-1", "name": "Read"},
                    ]
                },
            }
        ),
        [],
    )
    assert collector.snapshot(_generation()).tools[0].status == "running"

    attempt.tools(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tool-1",
                            "is_error": True,
                            "content": [{"type": "text", "text": "file does not exist password=secret"}],
                        }
                    ]
                },
            }
        ),
        [SimpleNamespace(kind="toolDone", id="tool-1", outcome="failed", failed=True)],
    )
    report = collector.snapshot(_generation())
    tool = report.tools[0]
    assert tool.status == "failed"
    assert tool.finished_at is not None
    assert "file does not exist" in tool.error
    assert "secret" not in tool.error


def test_terminate_records_once_and_platform_events_are_sanitized() -> None:
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    user = models.User(id=1, code_buddy_api_key="known-secret")
    collector.platform("generation.note", "using known-secret", user)
    collector.terminate("limit", "first known-secret", user)
    collector.terminate("other", "second", user)
    report = collector.snapshot(_generation())
    assert report.termination is not None
    assert report.termination.code == "limit"
    assert "known-secret" not in report.termination.message
    term_events = [e for e in report.timeline if e.kind == "generation.termination"]
    assert len(term_events) == 1


def test_environment_and_session_ids_are_generated_once_and_reused() -> None:
    first = env.assistant_diagnostic_environment()
    second = env.assistant_diagnostic_environment()
    assert first is not second
    assert first == second
    assert first.instance_id.startswith("api-af")
    assert first.instance_id == second.instance_id
    assert first.platform_version == env.PLATFORM_VERSION_DEVELOPMENT
    assert first.os and first.arch

    session_id = env.new_assistant_session_id()
    assert session_id.startswith("af")
    assert all(ch in "0123456789abcdefghijklmnopqrstuvwxyz" for ch in session_id[2:])
    assert env.new_assistant_session_id() != session_id


def _configure_attempt(engine_model: str, user=None, *, binary: str = "/usr/local/bin/cli", **req):
    collector = diag.newAssistantDiagnosticsCollector(_generation())
    attempt = collector.begin("placeholder", "model", False, user or models.User(id=1))
    request = SimpleNamespace(model=engine_model, **req)
    attempt.configure(binary, request)
    return attempt, collector.snapshot(_generation()).attempts[0]


def test_configure_attempt_describes_engines_and_binary_sources(monkeypatch, tmp_path) -> None:
    managed_root = tmp_path / "managed"
    claude_binary = str(managed_root / "claude")
    monkeypatch.setenv("AGENTFLOW_CODEX_BIN", "/usr/local/bin/codex")
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(managed_root))
    monkeypatch.delenv("AGENTFLOW_CLAUDE_BIN", raising=False)

    _attempt, codex = _configure_attempt(
        "codex:gpt-5",
        models.User(id=1, codex_base_url="https://gateway.example/v1/secret-key"),
        binary="/usr/local/bin/codex",
    )
    assert codex.endpoint == "https://gateway.example"
    assert codex.protocol == "responses / app-server JSON-RPC"
    assert codex.binary_source == "explicit_override"
    assert codex.effort == ""

    _attempt, claude = _configure_attempt(
        "claude-code:sonnet",
        models.User(id=1),
        binary=claude_binary,
        effort="high",
    )
    assert claude.endpoint == "https://api.anthropic.com"
    assert claude.protocol == "messages / stream-json"
    assert claude.binary_source == "managed_inventory"
    assert claude.effort == "high"

    _attempt, codebuddy = _configure_attempt(
        "codebuddy:hy4std",
        models.User(id=1),
        binary="/remote/cli",
        remote_binary=True,
    )
    assert codebuddy.endpoint == "CLI-managed (default)"
    assert codebuddy.protocol == "stream-json"
    assert codebuddy.binary_source == "discovered"

    _attempt, custom = _configure_attempt(
        "cursor:model",
        models.User(
            id=1,
            agent_cli_credentials={
                "cursor": models.AgentCLICredential(
                    base_url="https://user:pass@custom.example:8443/openai/v1",
                    protocol="openai",
                )
            },
        ),
        binary="/somewhere/custom",
    )
    assert custom.endpoint == "https://custom.example:8443"
    assert custom.protocol == "openai"
    assert custom.binary_source == "discovered"


def test_diagnostic_mixins_register_no_routes() -> None:
    assert ev.register_routes(object()) is None
    assert env.register_routes(object()) is None
    assert hasattr(ev, "AssistantDiagnosticEvidenceMixin")
    assert hasattr(env, "AssistantDiagnosticEnvironmentMixin")