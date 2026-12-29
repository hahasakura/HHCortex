"""Tests for assistant engine helpers (Codex app-server, ACP, CLI, agent CLI, usage)."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import tempfile
import threading

import pytest

from hhcortex.httpapi import assistant_codex_usage as codex_usage
from hhcortex.httpapi import assistant_engine_acp as acp_mod
from hhcortex.httpapi import assistant_engine_agentcli as agentcli
from hhcortex.httpapi import assistant_engine_cli as cli
from hhcortex.httpapi import assistant_engine_codex as codex
from hhcortex.httpapi import assistant_stream
from hhcortex.httpapi.assistant_background_tasks import AssistantBackgroundTasks

try:
    from hhcortex.runtime.agent_cli_stream import ClaudeStream, CursorRouteFilter
except Exception:
    ClaudeStream = None
    CursorRouteFilter = None

requires_runtime_streams = pytest.mark.skipif(
    ClaudeStream is None or CursorRouteFilter is None,
    reason="hhcortex.runtime.agent_cli_stream unavailable",
)


def _codex_line_types(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        v = json.loads(line)
        kind = v.get("type", "")
        event = v.get("event") or {}
        delta = event.get("delta") or {}
        message = v.get("message") or {}
        content = message.get("content") or []
        if v.get("type") == "stream_event" and delta.get("type"):
            kind += ":" + str(delta["type"])
        elif v.get("type") == "stream_event":
            kind += ":" + str(event.get("type", ""))
        elif content:
            kind += ":" + str(content[0].get("type", ""))
        out.append(kind)
    return out


def _read_rpc(stream) -> dict:
    line = stream.readline()
    assert line, "expected JSON-RPC line from stdin"
    return json.loads(line.decode("utf-8"))


def _codex_turn(resume: bool = False):
    root = tempfile.mkdtemp(prefix="codex-turn-")
    config = os.path.join(root, "mcp.json")
    with open(config, "w", encoding="utf-8") as handle:
        handle.write('{"mcpServers":{"agentflow_session":{"url":"http://gateway/mcp"}}}')
    if resume:
        cli.write_codex_thread(root, "s1", "019a-old")
    inv = codex.prepare_assistant_codex_invocation(
        cli.AssistantEngineInvocationOpts(
            bin="codex",
            root=root,
            config=config,
            prompt="暗号是什么？",
            model="gpt-5.5",
            effort="high",
            session_id="s1",
            system_prompt="你是平台助手",
            resume=resume,
        )
    )
    assert inv.command.stdin is not None
    return inv, inv.command.stdin, root


def _read_eof(stream, timeout: float = 2.0) -> bytes:
    result: queue.Queue[bytes] = queue.Queue()

    def reader() -> None:
        try:
            result.put(stream.read(1))
        except Exception as exc:
            result.put(str(exc).encode("utf-8"))

    worker = threading.Thread(target=reader, daemon=True)
    worker.start()
    try:
        return result.get(timeout=timeout)
    except queue.Empty:
        pytest.fail("stdin still open after turn/completed")


def test_codex_app_server_turn() -> None:
    inv, stdin, root = _codex_turn(False)
    try:
        argv = inv.command.argv
        assert argv[1] == "app-server"
        assert argv[-1] == "--stdio"
        assert "exec" not in argv
        assert inv.session_ref == ""
        joined = " ".join(argv)
        for want in (
            'model_reasoning_effort="high"',
            "features.multi_agent=true",
            "features.shell_tool=false",
            "features.view_image=false",
            "features.goals=false",
            "features.hooks=true",
            "hooks.PreToolUse=",
            "allow-subagents",
            'mcp_servers.agentflow_session.url="http://gateway/mcp"',
        ):
            assert want in joined, f"missing {want} in {argv}"
        assert "--dangerously-bypass-hook-trust" not in joined
        with open(os.path.join(root, "codex-native-guard.py"), encoding="utf-8") as handle:
            guard = handle.read()
        assert 'name.startswith("mcp__agentflow_session__")' in guard

        first = _read_rpc(stdin)
        assert first["method"] == "initialize" and first["id"] == 1
        assert inv.translate('{"id":1,"result":{"userAgent":"codex"}}') == []

        initialized = _read_rpc(stdin)
        assert initialized["method"] == "initialized" and "id" not in initialized

        start = _read_rpc(stdin)
        assert start["method"] == "thread/start"
        assert start["params"]["model"] == "gpt-5.5"
        assert start["params"]["developerInstructions"] == "你是平台助手"
        assert start["params"]["sandbox"] == "read-only"
        assert start["params"]["approvalPolicy"] == "never"
        assert start["params"]["config"]["bypass_hook_trust"] is True

        out = inv.translate('{"id":2,"result":{"thread":{"id":"019a-thread"}}}')
        assert len(out) == 1 and '"session_id":"019a-thread"' in out[0]

        turn = _read_rpc(stdin)
        assert turn["method"] == "turn/start"
        assert turn["params"]["threadId"] == "019a-thread"
        assert turn["params"]["input"][0]["text"] == "暗号是什么？"

        inv.translate('{"id":3,"result":{"turn":{"id":"t1","status":"inProgress"}}}')
        inv.translate('{"id":"req-1","method":"item/commandExecution/requestApproval","params":{}}')
        answer = _read_rpc(stdin)
        assert answer["id"] == "req-1" and answer.get("error") is not None

        lines: list[str] = []
        for event in (
            '{"method":"item/started","params":{"item":{"type":"reasoning","id":"r1","summary":[]}}}',
            '{"method":"item/reasoning/summaryTextDelta","params":{"itemId":"r1","summaryIndex":0,"delta":"想"}}',
            '{"method":"item/reasoning/summaryTextDelta","params":{"itemId":"r1","summaryIndex":0,"delta":"一想"}}',
            '{"method":"item/completed","params":{"item":{"type":"reasoning","id":"r1","summary":["想一想"]}}}',
            '{"method":"item/started","params":{"item":{"type":"mcpToolCall","id":"m1","server":"agentflow","tool":"read_secret","arguments":{"k":1},"status":"inProgress"}}}',
            '{"method":"item/completed","params":{"item":{"type":"mcpToolCall","id":"m1","server":"agentflow","tool":"read_secret","arguments":{"k":1},"status":"completed","error":null}}}',
            '{"method":"item/agentMessage/delta","params":{"itemId":"a1","delta":"暗号"}}',
            '{"method":"item/agentMessage/delta","params":{"itemId":"a1","delta":"是 42"}}',
            '{"method":"item/completed","params":{"item":{"type":"agentMessage","id":"a1","text":"暗号是 42"}}}',
            '{"method":"thread/tokenUsage/updated","params":{"tokenUsage":{"last":{"inputTokens":10,"cachedInputTokens":4,"outputTokens":3},"total":{"inputTokens":99}}}}',
            '{"method":"turn/completed","params":{"turn":{"id":"t1","status":"completed","items":[]}}}',
            "not json",
        ):
            lines.extend(inv.translate(event))
        assert _codex_line_types(lines) == [
            "stream_event:content_block_start",
            "stream_event:thinking_delta",
            "stream_event:thinking_delta",
            "stream_event:content_block_stop",
            "assistant:thinking",
            "assistant:tool_use",
            "user:tool_result",
            "stream_event:content_block_start",
            "stream_event:text_delta",
            "stream_event:text_delta",
            "stream_event:content_block_stop",
            "assistant:text",
            "usage",
            "result",
        ]

        streamed = []
        for line in lines:
            streamed.extend(assistant_stream.assistant_stream_events(line))
        answer_deltas = [ev.text for ev in streamed if ev.kind == "answer" and not ev.full]
        assert answer_deltas == ["暗号", "是 42"]

        result_line = json.loads(lines[-1])
        assert result_line["result"] == "暗号是 42"
        assert result_line["usage"]["input_tokens"] == 10
        assert result_line["usage"]["cached_input_tokens"] == 4

        assert _read_eof(stdin) == b""
        inv.finish(True)
        assert cli.read_codex_thread(root, "s1") == "019a-thread"
    finally:
        try:
            inv.finish(False)
        except Exception:
            pass


def test_codex_app_server_raw_reasoning() -> None:
    inv, _stdin, _root = _codex_turn(False)
    try:
        lines: list[str] = []
        for event in (
            '{"method":"item/reasoning/textDelta","params":{"itemId":"r1","contentIndex":0,"delta":"先"}}',
            '{"method":"item/reasoning/textDelta","params":{"itemId":"r1","contentIndex":0,"delta":"想想"}}',
            '{"method":"item/completed","params":{"item":{"type":"reasoning","id":"r1","summary":[],"content":["先想想"]}}}',
        ):
            lines.extend(inv.translate(event))
        assert _codex_line_types(lines) == [
            "stream_event:content_block_start",
            "stream_event:thinking_delta",
            "stream_event:thinking_delta",
            "stream_event:content_block_stop",
            "assistant:thinking",
        ]
        assert '"thinking":"先想想"' in lines[-1]
    finally:
        inv.finish(False)


def test_codex_app_server_subagent_lifecycle() -> None:
    inv, stdin, _root = _codex_turn(False)
    try:
        _read_rpc(stdin)
        inv.translate('{"id":1,"result":{}}')
        _read_rpc(stdin)
        _read_rpc(stdin)
        inv.translate('{"id":2,"result":{"thread":{"id":"main-thread"}}}')
        _read_rpc(stdin)
        inv.translate('{"id":3,"result":{"turn":{"id":"main-turn"}}}')

        tasks = AssistantBackgroundTasks()

        def parse(line: str):
            events = []
            for out_line in inv.translate(line):
                events.extend(assistant_stream.assistant_stream_events_with_tasks(out_line, tasks))
            return events

        start = parse(
            '{"method":"item/started","params":{"threadId":"main-thread","turnId":"main-turn",'
            '"item":{"type":"subAgentActivity","kind":"started","id":"spawn-1",'
            '"agentThreadId":"child-thread","agentPath":"/root/review","model":"gpt-5.5"}}}'
        )
        assert len(start) == 1
        assert start[0].kind == "tool" and start[0].tool == "Agent" and start[0].id == "spawn-1"

        lookup = _read_rpc(stdin)
        assert lookup["method"] == "thread/read"
        assert lookup["params"]["threadId"] == "child-thread"

        assert (
            parse(
                '{"method":"item/completed","params":{"threadId":"main-thread","turnId":"main-turn",'
                '"item":{"type":"subAgentActivity","kind":"started","id":"spawn-1","agentThreadId":"child-thread"}}}'
            )
            == []
        )

        partial = parse(
            '{"method":"item/agentMessage/delta","params":{"threadId":"child-thread",'
            '"turnId":"child-turn","itemId":"child-answer","delta":"Review "}}'
        )
        assert len(partial) == 1
        assert partial[0].kind == "agentText"
        assert partial[0].parent == "spawn-1"
        assert partial[0].id == "child-answer"
        assert not partial[0].full

        report = parse(
            '{"method":"item/completed","params":{"threadId":"child-thread","turnId":"child-turn",'
            '"item":{"type":"agentMessage","id":"child-answer","text":"Review finished"}}}'
        )
        assert len(report) == 1
        assert report[0].kind == "agentText" and report[0].parent == "spawn-1"

        assert (
            parse(
                '{"method":"turn/completed","params":{"threadId":"child-thread",'
                '"turn":{"id":"child-turn","status":"completed"}}}'
            )
            == []
        )

        done = parse('{"id":4,"result":{"thread":{"id":"child-thread","agentRole":"role-qa"}}}')
        assert len(done) == 2
        first, second = done
        first_sub = first.get("subagent") if isinstance(first, dict) else first.subagent
        assert first_sub == "role-qa"
        second_get = (
            (lambda name, camel=None: second.get(camel or name, second.get(name)))
            if isinstance(second, dict)
            else (lambda name, camel=None: getattr(second, name, None))
        )
        assert second_get("kind") == "toolDone"
        assert second_get("id") == "spawn-1"
        assert second_get("agent_id", "agentId") == "child-thread"
        assert not second_get("failed")
        assert second_get("output") == "Review finished"

        assert (
            parse(
                '{"method":"item/completed","params":{"threadId":"main-thread",'
                '"item":{"type":"subAgentActivity","kind":"completed","id":"notice-1","agentThreadId":"child-thread"}}}'
            )
            == []
        )
    finally:
        inv.finish(False)


def test_codex_app_server_resume_and_missing_session() -> None:
    inv, stdin, _root = _codex_turn(True)
    try:
        assert inv.session_ref == "019a-old"
        _read_rpc(stdin)
        inv.translate('{"id":1,"result":{}}')
        _read_rpc(stdin)
        resume = _read_rpc(stdin)
        assert resume["method"] == "thread/resume"
        assert resume["params"]["threadId"] == "019a-old"
        assert resume["params"]["model"] == "gpt-5.5"
        assert resume["params"]["config"]["bypass_hook_trust"] is True

        out = inv.translate(
            '{"id":2,"error":{"code":-32600,"message":"no rollout found for thread id 019a-old"}}'
        )
        assert len(out) == 1
        assert "No conversation found with session ID: 019a-old" in out[0]
        assert _read_eof(stdin) == b""
    finally:
        inv.finish(False)

    root = tempfile.mkdtemp(prefix="codex-missing-")
    config = os.path.join(root, "mcp.json")
    with open(config, "w", encoding="utf-8") as handle:
        handle.write('{"mcpServers":{}}')
    missing = codex.prepare_assistant_codex_invocation(
        cli.AssistantEngineInvocationOpts(root=root, config=config, session_id="s2", resume=True)
    )
    assert missing.resume_missing is True
    assert missing.command is None


def test_codex_app_server_turn_failure() -> None:
    inv, stdin, _root = _codex_turn(False)
    try:
        _read_rpc(stdin)
        inv.translate('{"id":1,"result":{}}')
        _read_rpc(stdin)
        _read_rpc(stdin)
        inv.translate('{"id":2,"result":{"thread":{"id":"019a-thread"}}}')
        _read_rpc(stdin)
        inv.translate('{"id":3,"result":{"turn":{"id":"t1","status":"inProgress"}}}')
        inv.translate('{"method":"item/agentMessage/delta","params":{"itemId":"a1","delta":"半"}}')
        inv.translate(
            '{"method":"error","params":{"error":{"message":"reconnecting"},"willRetry":true}}'
        )
        inv.translate(
            '{"method":"error","params":{"error":{"message":"quota exceeded"},"willRetry":false}}'
        )
        out = inv.translate(
            '{"method":"turn/completed","params":{"turn":{"id":"t1","status":"failed","items":[]}}}'
        )
        assert _codex_line_types(out) == ["stream_event:content_block_stop", "error"]
        from hhcortex.httpapi.assistant_failure import assistant_cli_stream_failure

        err = assistant_cli_stream_failure(out[1])
        assert err is not None and "quota exceeded" in str(err)
    finally:
        inv.finish(False)


def test_claude_review_only_invocation_isolates_turns_and_settings() -> None:
    root = tempfile.mkdtemp(prefix="claude-review-")
    mcp_path = os.path.join(root, "mcp.json")
    with open(mcp_path, "w", encoding="utf-8") as handle:
        handle.write('{"mcpServers":{}}')
    inv = cli.prepare_assistant_claude_invocation(
        cli.AssistantEngineInvocationOpts(
            bin="claude",
            root=root,
            config=mcp_path,
            prompt="{}",
            model="claude-haiku-4-5",
            effort="low",
            session_id="rev-1",
            system_prompt="policy",
            review_only=True,
        )
    )
    argv = inv.command.argv
    assert _flag(argv, "--max-turns") == "1"
    assert _flag(argv, "--setting-sources") == ""
    assert _flag(argv, "--tools") == ""
    assert _flag(argv, "--effort") == "low"


def _flag(argv: list[str], name: str) -> str | None:
    for index, value in enumerate(argv):
        if value == name and index + 1 < len(argv):
            return argv[index + 1]
        if value.startswith(name + "="):
            return value[len(name) + 1 :]
    return None


@requires_runtime_streams
def test_acp_conversation_input() -> None:
    prompt = "完整的对话内容 λ\n" * 12_000
    for resume in ("", "old-session"):
        cwd = tempfile.mkdtemp(prefix="acp-cwd-")
        acp = acp_mod.new_assistant_acp(cwd, prompt, resume)
        try:
            wire = acp.input

            def read(ident: int, method: str, wire=wire):
                line = wire.readline()
                assert line, "expected ACP frame"
                request = json.loads(line.decode("utf-8"))
                assert request["id"] == ident
                assert request.get("method", "") == method
                if method == "":
                    return request.get("result")
                return request.get("params")

            read(1, "initialize")
            acp.translate(
                '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":1,'
                '"agentCapabilities":{"loadSession":true}}}'
            )
            session = "new-session"
            if resume == "":
                params = read(2, "session/new")
                assert params["cwd"] == os.path.abspath(cwd)
                init = acp.translate(
                    '{"jsonrpc":"2.0","id":2,"result":{"sessionId":"new-session",'
                    '"models":{"currentModelId":"cursor-model"}}}'
                )
                assert '"model":"cursor-model"' in "\n".join(init)
            else:
                session = resume
                load = read(2, "session/load")
                assert load["sessionId"] == "old-session"
                acp.translate('{"jsonrpc":"2.0","id":2,"result":{}}')
            turn = read(3, "session/prompt")
            assert turn["sessionId"] == session
            assert len(turn["prompt"]) == 1 and turn["prompt"][0]["text"] == prompt

            acp.translate('{"jsonrpc":"2.0","id":4,"method":"session/request_permission","params":{}}')
            result = read(4, "")
            assert '"outcome":"cancelled"' in json.dumps(result, ensure_ascii=False, separators=(",", ":"))

            for chunk in ("> Auto ro", "uted to GPT-5.6 Luna\n\n", "received"):
                encoded = json.dumps(chunk)
                lines = acp.translate(
                    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"'
                    + session
                    + '","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":'
                    + encoded
                    + "}}}}"
                )
                if chunk != "received":
                    assert lines == []
            lines = acp.translate('{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}')
            assert lines
            result = json.loads(lines[-1])
            assert "received" in result["result"]
            assert result["session_id"] == session
        finally:
            acp.close()


@requires_runtime_streams
def test_acp_stops_cli_that_lingers_after_reply() -> None:
    acp = acp_mod.new_assistant_acp(tempfile.mkdtemp(prefix="acp-linger-"), "prompt", "")
    try:

        async def run() -> tuple[str, object]:
            def callback(exec_ctx):
                acp.translate('{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}')
                assert exec_ctx.wait(8.0)
                return "", RuntimeError("context deadline exceeded")

            return await acp.execute(None, callback)

        _text, err = asyncio.run(run())
        assert err is None
    finally:
        acp.close()


@requires_runtime_streams
def test_acp_respects_user_cancellation() -> None:
    acp = acp_mod.new_assistant_acp(tempfile.mkdtemp(prefix="acp-cancel-"), "prompt", "")
    try:

        class ParentCtx:
            cancelled_flag = False

            def cancelled(self) -> bool:
                return self.cancelled_flag

            def cancel(self) -> None:
                self.cancelled_flag = True

        parent = ParentCtx()

        async def run() -> tuple[str, object]:
            def callback(exec_ctx):
                parent.cancel()
                assert exec_ctx.wait(2.0)
                return "", RuntimeError("context canceled")

            return await acp.execute(parent, callback)

        _text, err = asyncio.run(run())
        assert err is not None
        assert "cancel" in str(err).lower()
    finally:
        acp.close()


@requires_runtime_streams
def test_cursor_short_resume_keeps_its_transport() -> None:
    for acp_transport in (False, True):
        root = tempfile.mkdtemp(prefix="cursor-resume-")
        config = os.path.join(root, "mcp.json")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write('{"mcpServers":{}}')
        agentcli.write_agent_cli_session(root, "cursor", "chat", "native-cursor", acp_transport)
        inv = agentcli.prepare_assistant_agent_cli_invocation(
            "cursor",
            cli.AssistantEngineInvocationOpts(
                root=root,
                config=config,
                session_id="chat",
                resume=True,
                prompt="short follow-up",
            ),
        )
        try:
            assert inv.session_ref == "native-cursor"
            assert ("acp" in inv.command.argv) is acp_transport
            stdin_obj = inv.command.stdin
            if isinstance(stdin_obj, acp_mod.assistantACP):
                assert stdin_obj.prompt == "short follow-up"
        finally:
            try:
                inv.finish(False)
            except Exception:
                pass


def test_codex_usage_collects_delta_and_deduplicates_rollback() -> None:
    server = type("Server", (), {"usage_total": None, "usage_sum": None, "usage": None})()
    first = codex_usage.collect_usage(
        server,
        {"inputTokens": 10, "cachedInputTokens": 4, "outputTokens": 3},
        {"inputTokens": 10, "cachedInputTokens": 4, "outputTokens": 3},
    )
    assert len(first) == 1
    first_usage = json.loads(first[0])["usage"]
    assert first_usage["input_tokens"] == 10
    assert first_usage["cached_input_tokens"] == 4
    assert first_usage["output_tokens"] == 3
    assert first_usage["total_tokens"] == 13

    second = codex_usage.collect_usage(
        server,
        {"inputTokens": 5, "outputTokens": 2},
        {"inputTokens": 15, "cachedInputTokens": 4, "outputTokens": 5},
    )
    assert len(second) == 1
    second_usage = json.loads(second[0])["usage"]
    assert second_usage["input_tokens"] == 15
    assert second_usage["output_tokens"] == 5
    assert second_usage["total_tokens"] == 20

    rolled_back = codex_usage.collect_usage(
        server,
        {"inputTokens": 1, "outputTokens": 1},
        {"inputTokens": 12, "cachedInputTokens": 4, "outputTokens": 5},
    )
    assert rolled_back == []


def test_agent_cli_session_helpers_round_trip() -> None:
    root = tempfile.mkdtemp(prefix="agentcli-session-")
    assert agentcli.read_agent_cli_session(root, "cursor", "chat") == ("", False)
    agentcli.write_agent_cli_session(root, "cursor", "chat", "native-cursor", True)
    assert agentcli.read_agent_cli_session(root, "cursor", "chat") == ("native-cursor", True)
    assert agentcli.agent_cli_session_valid("native-cursor")
    assert not agentcli.agent_cli_session_valid("")
    assert agentcli.read_agent_cli_session(root, "opencode", "chat") == ("", False)