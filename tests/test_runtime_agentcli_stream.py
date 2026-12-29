"""Agent CLI stream translator and subagent observer tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hhcortex.runtime.agent_cli_kimi_subagents import kimi_approved_subagent, new_kimi_subagent_observer
from hhcortex.runtime.agent_cli_stream import (
    CursorRouteFilter,
    new_agent_cli_translator,
    strip_cursor_auto_route,
)
from hhcortex.runtime.claude_code_subagents import ClaudeCodeSubagentObserver


def _kinds(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        event = json.loads(line)
        kind = event.get("type")
        if kind in ("assistant", "user"):
            for block in event.get("message", {}).get("content", []):
                text = block.get("text", "")
                thinking = block.get("thinking", "")
                out.append(f"{block.get('type')}:{text}{thinking}")
        elif kind == "result":
            out.append(f"result:{str(bool(event.get('is_error'))).lower()}:{event.get('result', '')}")
    return out


def _run_deep_seek(*raws: str) -> list[str]:
    translate = new_agent_cli_translator("dsh")
    lines: list[str] = []
    for raw in raws:
        lines.extend(translate(raw))
    return _kinds(lines)


@pytest.mark.parametrize(
    ("raws", "want"),
    [
        (
            [
                '{"type":"text","truncated":true,"text":"截断A"}',
                '{"type":"thinking","text":"想法"}',
            ],
            ["text:截断A", "thinking:想法"],
        ),
        (
            [
                '{"type":"text","truncated":true,"text":"截断A"}',
                '{"type":"tool_result","callId":"c1","status":"completed","result":"ok"}',
            ],
            ["text:截断A", "tool_result:"],
        ),
        (
            [
                '{"type":"text","truncated":true,"text":"截断A"}',
                '{"type":"text","truncated":true,"text":"截断B"}',
            ],
            ["text:截断A"],
        ),
        (
            [
                '{"type":"text","truncated":true,"text":"截断A"}',
                '{"type":"final","reason":{"kind":"completed"},"text":"另一段总结"}',
            ],
            ["text:截断A", "result:false:另一段总结"],
        ),
        (
            [
                '{"type":"text","truncated":true,"text":"截断A"}',
                '{"type":"status","phase":"step_end","usage":{"inputTokens":1}}',
                '{"type":"session","sessionId":"s-2"}',
            ],
            [],
        ),
        (
            [
                '{"type":"text","truncated":true,"text":"截断A"}',
                '{"type":"error","message":"quota exceeded"}',
                '{"type":"final","reason":{"kind":"error"}}',
            ],
            ["text:截断A", "result:true:quota exceeded"],
        ),
        (
            ['{"type":"final","reason":{"kind":"aborted"}}'],
            ["result:true:DeepSeek Harness 运行结束：aborted"],
        ),
    ],
)
def test_deep_seek_flushes_held_truncated_text(raws: list[str], want: list[str]) -> None:
    assert _run_deep_seek(*raws) == want


def test_deep_seek_replaces_truncated_text_with_final() -> None:
    def texts(lines: list[str]) -> list[str]:
        out: list[str] = []
        for line in lines:
            event = json.loads(line)
            if event.get("type") == "assistant":
                for block in event.get("message", {}).get("content", []):
                    if block.get("type") == "text":
                        out.append(block.get("text", ""))
        return out

    full = "长篇内容" * 1000 + "（安全完结）"
    preview = full[:2730]
    translate = new_agent_cli_translator("dsh")
    lines: list[str] = []
    for raw in [
        '{"type":"session","sessionId":"s-1"}',
        '{"type":"text","truncated":true,"text":' + json.dumps(preview, ensure_ascii=False) + "}",
        '{"type":"status","phase":"step_end","usage":{"inputTokens":1,"outputTokens":2}}',
        '{"type":"status","phase":"turn_end","reason":{"kind":"completed"}}',
        '{"type":"final","sessionId":"s-1","reason":{"kind":"completed"},"text":'
        + json.dumps(full, ensure_ascii=False)
        + "}",
    ]:
        lines.extend(translate(raw))
    got = texts(lines)
    assert len(got) == 1 and got[0] == full
    assert '"type":"result"' in lines[-1]
    assert "（安全完结）" in lines[-1]

    translate = new_agent_cli_translator("dsh")
    lines = []
    for raw in [
        '{"type":"text","text":"短回复"}',
        '{"type":"text","truncated":true,"text":"被截断的说明"}',
        '{"type":"tool_call","callId":"c1","tool":"read","input":{}}',
    ]:
        lines.extend(translate(raw))
    assert texts(lines) == ["短回复", "被截断的说明"]
    assert '"tool_use"' in lines[-1]


def test_pi_nested_tools() -> None:
    translate = new_agent_cli_translator("pi")
    lines: list[str] = []
    for raw in [
        '{"type":"session","id":"s-1"}',
        '{"type":"tool_execution_start","toolCallId":"outer","toolName":"codemode","args":{}}',
        (
            '{"type":"tool_execution_start","toolCallId":"inner","toolName":"probe_read_secret",'
            '"args":{},"parentToolCallId":"outer"}'
        ),
        (
            '{"type":"tool_execution_end","toolCallId":"inner","result":{"content":[{"type":"text",'
            '"text":"secret=42"}]},"isError":false,"parentToolCallId":"outer"}'
        ),
    ]:
        lines.extend(translate(raw))
    joined = "\n".join(lines)
    assert '"name":"probe_read_secret"' in joined
    assert '"tool_use_id":"inner"' in joined


def _cursor_partial(text: str, ts: int) -> str:
    return (
        '{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":'
        + json.dumps(text, ensure_ascii=False)
        + '}]},"session_id":"s","timestamp_ms":'
        + str(ts)
        + "}"
    )


def _translate_cursor(*raws: str) -> list[str]:
    translate = new_agent_cli_translator("cursor")
    lines: list[str] = []
    for raw in raws:
        lines.extend(translate(raw))
    return lines


def _cursor_visible(lines: list[str]) -> tuple[list[str], list[str], str]:
    deltas: list[str] = []
    blocks: list[str] = []
    result = ""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = event.get("result", "")
        delta = event.get("event", {}).get("delta", {})
        if delta.get("type") == "text_delta":
            deltas.append(delta.get("text", ""))
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "text":
                blocks.append(block.get("text", ""))
    return deltas, blocks, result


def test_cursor_stream_drops_auto_route_notice_and_repeated_progress() -> None:
    sentence = "我先查看截图内容，确认你说的「不能展开」具体指哪一处，再给你简短回复。"
    route = "> Auto routed to GPT-5.6 Luna"
    accumulated = sentence + route + "\n" + sentence
    lines = _translate_cursor(
        _cursor_partial(sentence, 1),
        _cursor_partial(route + "\n", 2),
        _cursor_partial(sentence, 3),
        _cursor_partial(accumulated, 4),
        '{"type":"tool_call","subtype":"started","call_id":"c1","tool_call":{"readToolCall":'
        '{"args":{"path":"a"}}},"timestamp_ms":5}',
        _cursor_partial("Auto routed to Grok 4.7", 6),
        '{"type":"result","is_error":false,"result":'
        + json.dumps(accumulated + "\nAuto routed to Grok 4.7", ensure_ascii=False)
        + "}",
    )
    deltas, blocks, result = _cursor_visible(lines)
    assert "".join(deltas) == sentence
    assert len(blocks) == 1 and blocks[0].strip() == sentence
    assert result.strip() == sentence and "Auto routed" not in result


def test_cursor_stream_keeps_repeated_tokens_and_increments() -> None:
    deltas, _, _ = _cursor_visible(
        _translate_cursor(_cursor_partial("哈", 1), _cursor_partial("哈", 2), _cursor_partial("!", 3))
    )
    assert "".join(deltas) == "哈哈!"
    deltas, _, _ = _cursor_visible(
        _translate_cursor(_cursor_partial("哈", 1), _cursor_partial("哈哈", 2), _cursor_partial("！", 3))
    )
    assert "".join(deltas) == "哈哈哈！"


def test_cursor_stream_keeps_repeated_lines_away_from_auto_route_notice() -> None:
    text = "输出如下：\n```\nOK\nOK\n```\n日志里如果看到 `Auto routed to` 只是普通说明。"
    lines = _translate_cursor(
        _cursor_partial("输出如下：\n```\nOK\n", 1),
        _cursor_partial("OK\n```\n", 2),
        _cursor_partial("日志里如果看到 `Auto routed to` 只是普通说明。", 3),
        '{"type":"result","is_error":false,"result":' + json.dumps(text, ensure_ascii=False) + "}",
    )
    deltas, _, result = _cursor_visible(lines)
    assert "".join(deltas) == text
    assert result == text
    assert strip_cursor_auto_route("进度。> Auto routed to GPT-5.6 Luna\n进度。\nOK\nOK") == "进度。\nOK\nOK"


def test_cursor_stream_drops_split_notice_and_repeat() -> None:
    sentence = "我先查看截图内容，再回复。"
    lines = _translate_cursor(
        _cursor_partial(sentence, 1),
        _cursor_partial("> Auto rou", 2),
        _cursor_partial("ted to GPT-5.6 Luna\n", 3),
        _cursor_partial("我先查看", 4),
        _cursor_partial("截图内容，再回复。", 5),
        _cursor_partial("\n下一步。", 6),
    )
    deltas, _, _ = _cursor_visible(lines)
    assert "".join(deltas) == sentence + "\n下一步。"


def test_cursor_prose_around_auto_route_words_is_kept() -> None:
    texts = [
        "比较 a > Auto routed to b 的情况",
        "说明：\nAuto routed to the fallback model when quota is exhausted.\n结束",
        "路由会显示 > Auto routed to GPT-5 这样的提示，然后继续。",
    ]
    for text in texts:
        assert strip_cursor_auto_route(text) == text
        raws = [_cursor_partial(ch, i + 1) for i, ch in enumerate(text)]
        deltas, _, _ = _cursor_visible(_translate_cursor(*raws))
        assert "".join(deltas) == text


def test_cursor_route_filter_streams_like_strip() -> None:
    texts = [
        "进度。> Auto routed to GPT-5.6 Luna\n进度。\nOK\nOK",
        "A\n\n> Auto routed to Grok 4.7\n\n\nA\nB",
        "A\nAuto routed to Claude 4.5 Sonnet\n\nB\n",
        "x > y\n  > Auto routed to Composer 2.5  \nx > y",
    ]
    for text in texts:
        want = strip_cursor_auto_route(text)
        route_filter = CursorRouteFilter()
        got = ""
        for ch in text:
            got += route_filter.feed(ch)
            assert want.startswith(got)
        got += route_filter.finish()
        assert got == want and "Auto routed" not in want


def test_cursor_stream_keeps_prose_that_mentions_auto_route() -> None:
    text = "请解释 Auto routed to 这句提示是什么意思"
    lines = _translate_cursor(_cursor_partial(text, 1))
    deltas, _, _ = _cursor_visible(lines)
    assert "".join(deltas) == text


def _translate_antigravity(*raws: str) -> list[str]:
    translate = new_agent_cli_translator("agy")
    lines: list[str] = []
    for raw in raws:
        lines.extend(translate(raw))
    return lines


def test_antigravity_stream_agent_response_accumulates_until_done() -> None:
    lines = _translate_antigravity(
        '{"event":"init","conversation_id":"c-1","init":{"model":"gemini-x"}}',
        '{"event":"step_update","step_update":{"step_index":0,"step_type":"agent_response",'
        '"text_delta":"你好，"}}',
        '{"event":"step_update","step_update":{"step_index":0,"step_type":"agent_response",'
        '"text_delta":"世界","state":"DONE","usage":{"input_tokens":3,"output_tokens":4}}}',
        '{"event":"result","result":{"status":"SUCCESS","response":"你好，世界"}}',
    )
    joined = "\n".join(lines)
    assert '"session_id":"c-1"' in lines[0] and '"model":"gemini-x"' in lines[0]
    assert '"text":"你好，世界"' in joined
    last = lines[-1]
    assert '"type":"result"' in last and '"is_error":false' in last and '"input_tokens":3' in last


def test_antigravity_stream_tool_step_maps_mcp_and_results() -> None:
    lines = _translate_antigravity(
        '{"event":"step_update","step_update":{"step_index":2,"conversation_id":"c-1",'
        '"step_type":"tool","tool_info":{"name":"call_mcp_tool","parameters":'
        '{"ServerName":"github","ToolName":"get_me","Arguments":{"q":1}}}}}',
        '{"event":"step_update","step_update":{"step_index":2,"conversation_id":"c-1",'
        '"step_type":"tool","state":"DONE","tool_info":{"name":"call_mcp_tool","parameters":'
        '{"ServerName":"github","ToolName":"get_me","Arguments":{"q":1}},"output":"ok-output"}}}',
        '{"event":"step_update","step_update":{"step_index":3,"conversation_id":"c-1",'
        '"step_type":"tool","state":"DONE","tool_info":{"name":"run_command",'
        '"parameters":{"cmd":"ls"},"error":"permission denied"}}}',
    )
    joined = "\n".join(lines)
    for want in [
        '"name":"mcp__github__get_me"',
        '"input":{"q":1}',
        '"tool_use_id":"c-1#2"',
        "ok-output",
        '"name":"run_command"',
        '"tool_use_id":"c-1#3"',
        "permission denied",
    ]:
        assert want in joined
    assert joined.count('"tool_use_id":"c-1#2"') == 1


def test_antigravity_stream_failure_falls_back_to_step_error() -> None:
    lines = _translate_antigravity(
        '{"event":"step_update","step_update":{"step_index":1,"step_type":"error_message",'
        '"error":"quota exceeded"}}',
        '{"event":"result","result":{"status":"FAILED"}}',
    )
    assert '"is_error":true' in lines[-1] and "quota exceeded" in lines[-1]
    lines = _translate_antigravity('{"event":"result","result":{"status":"FAILED"}}')
    assert "Antigravity 运行失败" in lines[-1]
    assert _translate_antigravity('{"event":"step_update","step_update":{"step_type":"unknown"}}') == []


def _append_journal(home: str, rel: str, *records: str) -> None:
    path = Path(home) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(records) + "\n")


def test_kimi_subagent_journal_streams_owned_child(tmp_path: Path) -> None:
    home = str(tmp_path)
    agents = ".kimi-code/sessions/wd_workspace/session_fixture/agents"
    main = agents + "/main/wire.jsonl"
    _append_journal(
        home,
        main,
        '{"type":"subagent.spawned","callerAgentId":"main","parentAgentId":"main",'
        '"parentToolCallId":"old","subagentId":"agent-0","taskId":"old-task"}',
    )
    frames: list[str] = []
    translate = new_agent_cli_translator("kimi")
    observer = new_kimi_subagent_observer(home, lambda line: frames.extend(translate(line)))
    _append_journal(
        home,
        main,
        '{"type":"context.append_loop_event","agentId":"main","event":{"type":"tool.call",'
        '"toolCallId":"dispatch","name":"Agent","args":{"prompt":"check a marker"}}}',
        '{"type":"subagent.spawned","callerAgentId":"main","parentAgentId":"main",'
        '"parentToolCallId":"dispatch","subagentId":"agent-1","taskId":"new-task"}',
    )
    _append_journal(
        home,
        agents + "/agent-1/wire.jsonl",
        '{"type":"context.append_loop_event","event":{"type":"content.part","part":'
        '{"type":"text","text":"Checking marker"}}}',
        '{"type":"context.append_loop_event","event":{"type":"tool.call","toolCallId":'
        '"child-shell","name":"Shell","args":{"command":"pwd"}}}',
    )
    observer.collect()
    live = "\n".join(frames)
    assert '"task_id":"new-task"' in live
    assert '"parent_tool_use_id":"dispatch"' in live
    assert "Checking marker" in live and "child-shell" in live
    assert "old-task" not in live and "task_notification" not in live
    frames.clear()
    _append_journal(
        home,
        agents + "/agent-1/wire.jsonl",
        '{"type":"context.append_loop_event","event":{"type":"content.part","part":'
        '{"type":"text","text":"Report complete"}}}',
    )
    _append_journal(
        home,
        main,
        '{"type":"subagent.completed","subagentId":"agent-1","resultSummary":"short summary"}',
    )
    observer.collect()
    observer.collect()
    assert len(frames) == 2
    assert "Report complete" in frames[0]
    assert '"summary":"Report complete"' in frames[1]
    assert '"status":"completed"' in frames[1]


def test_claude_code_subagent_journal_streams_sidechain_text(tmp_path: Path) -> None:
    session = "4e4b0b6b-ace5-480f-b3ff-a9d849902eaa"
    home = str(tmp_path)
    frames: list[str] = []
    observer = ClaudeCodeSubagentObserver(home=home, publish=frames.append)
    observer.forward(
        '{"type":"system","subtype":"task_started","session_id":"'
        + session
        + '","task_id":"a123","tool_use_id":"dispatch"}',
        lambda: frames.append("started"),
    )
    file = ".claude/projects/workspace/" + session + "/subagents/agent-a123.jsonl"
    _append_journal(
        home,
        file,
        '{"type":"assistant","sessionId":"'
        + session
        + '","agentId":"a123","isSidechain":true,"message":{"content":[{"type":"text",'
        '"text":"Checking marker"},{"type":"tool_use","id":"native-tool"}]}}',
        '{"type":"assistant","sessionId":"'
        + session
        + '","agentId":"a456","isSidechain":true,"message":{"content":[{"type":"text",'
        '"text":"Unrelated"}]}}',
    )
    observer.collect()
    observer.forward(
        '{"type":"system","subtype":"task_notification","session_id":"'
        + session
        + '","task_id":"a123"}',
        lambda: frames.append("completed"),
    )
    assert len(frames) == 3
    assert "Checking marker" in frames[1] and '"parent_tool_use_id":"dispatch"' in frames[1]
    assert frames[2] == "completed"


def test_kimi_approved_subagent_builds_tool_call_line() -> None:
    request = {
        "method": "agentflow/nativeApproval",
        "params": {"name": "Agent", "toolCallId": "call-1", "input": {"prompt": "inspect"}},
    }
    request_bytes = json.dumps(request).encode()
    response = json.dumps({"result": {"allow": True}}).encode()
    line = kimi_approved_subagent(request_bytes, response)
    assert line != ""
    parsed = json.loads(line)
    assert parsed["role"] == "assistant"
    call = parsed["tool_calls"][0]
    assert call["id"] == "call-1"
    assert call["function"]["name"] == "Agent"
    assert json.loads(call["function"]["arguments"]) == {"prompt": "inspect"}
    assert kimi_approved_subagent(request_bytes, b'{"result":{"allow":false}}') == ""
    assert kimi_approved_subagent(request_bytes, b'{"result":{"allow":true,"pending":true}}') == ""
    assert kimi_approved_subagent(b'{"method":"other"}', response) == ""