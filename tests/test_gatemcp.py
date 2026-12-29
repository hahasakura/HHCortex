"""Gate MCP server and case tests."""

from __future__ import annotations

import io
import json
import threading

import pytest

from hhcortex import gatemcp


def run_lines(lines, path):
    out = io.StringIO()
    gatemcp.run(io.StringIO("\n".join(lines) + "\n"), out, path)
    return out.getvalue()


def test_run_protocol_and_validation(tmp_path):
    result_path = tmp_path / "result.json"
    lines = [
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}',
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"human","reason":"ambiguous"}}}',
        '{"jsonrpc":"2.0","id":31,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"pass","reason":"ok","findings":[{"title":"bad","extra":true}]}}}',
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"rework","reason":"test failed","actionRequired":"fix it","findings":[{"title":"failure","evidence":"go test ./..."}]}}}',
    ]
    output = run_lines(lines, str(result_path))
    for want in [
        "agentflow-gate",
        "submit_gate_result",
        "actionRequired is required",
        "finding contains unknown fields",
        "Gate result submitted",
    ]:
        assert want in output
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["decision"] == "rework"
    assert result["reason"] == "test failed"
    assert result["actionRequired"] == "fix it"
    assert len(result["findings"]) == 1
    assert result["findings"][0] == {"title": "failure", "evidence": "go test ./..."}
    # Fields that were empty are still serialized; findings has no null.
    assert result["summary"] == ""
    assert "route" not in result


def test_write_result_exclusive_allows_one_submission(tmp_path):
    path = tmp_path / "result.json"
    writers = 8
    barrier = threading.Barrier(writers)
    successes: list[int] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            gatemcp.write_result_exclusive(str(path), gatemcp.GateResult(decision="pass", reason="ok"))
        except FileExistsError:
            return
        with lock:
            successes.append(1)

    threads = [threading.Thread(target=worker) for _ in range(writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(successes) == 1


def test_decode_route_values():
    for raw in [
        '{"decision":"pass","reason":"ok","route":"small"}',
        '{"decision":"pass","reason":"ok","route":["small","frontend"]}',
    ]:
        result, problem = gatemcp.decode_result(json.loads(raw))
        assert problem == "" and result.has_route
    for raw in [
        '{"decision":"pass","reason":"ok","route":null}',
        '{"decision":"pass","reason":"ok","route":[5]}',
        '{"decision":"pass","reason":"ok","route":""}',
    ]:
        _, problem = gatemcp.decode_result(json.loads(raw))
        assert problem != "", raw


def test_route_schema_limits():
    cases = [
        ("label at limit", "界" * gatemcp.MAX_ROUTE_LABEL_LEN, True),
        ("label over limit", "界" * (gatemcp.MAX_ROUTE_LABEL_LEN + 1), False),
        ("labels at limit", ["label"] * gatemcp.MAX_ROUTE_LABELS, True),
        ("labels over limit", ["label"] * (gatemcp.MAX_ROUTE_LABELS + 1), False),
    ]
    for name, route, valid in cases:
        payload = {"decision": "pass", "reason": "ok", "route": route}
        _, problem = gatemcp.decode_result(payload)
        assert (problem == "") is valid, (name, problem)


def test_tools_call_accepts_prefixed_gate_tool_names(tmp_path):
    accepted = [
        "submit_gate_result",
        " submit_gate_result ",
        "mcp__agentflow-gate__submit_gate_result",
        "agentflow-gate__submit_gate_result",
        "agentflow-gate_submit_gate_result",
        "agentflow-gate:submit_gate_result",
        "agentflow-gate/submit_gate_result",
        "agentflow-gate.submit_gate_result",
    ]
    for i, tool_name in enumerate(accepted):
        result_path = tmp_path / f"accepted-{i}.json"
        line = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": {"decision": "pass", "reason": "ok"}},
            },
            ensure_ascii=False,
        )
        output = run_lines([line], str(result_path))
        assert "Gate result submitted" in output, tool_name

    rejected = ["", "unknown_tool", "submit_gate_result_extra", "other_submit_gate_result_v2", "__submit_gate_result"]
    for i, tool_name in enumerate(rejected):
        result_path = tmp_path / f"rejected-{i}.json"
        line = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": {"decision": "pass", "reason": "ok"}},
            },
            ensure_ascii=False,
        )
        output = run_lines([line], str(result_path))
        assert "unknown tool" in output, tool_name


def test_gate_mcp_run_protocol(tmp_path):
    path = tmp_path / "nested" / "result.json"
    lines = [
        "bad",
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
        '{"jsonrpc":"2.0","id":2,"method":"ping"}',
        '{"jsonrpc":"2.0","id":3,"method":"tools/list"}',
        '{"jsonrpc":"2.0","method":"notifications/initialized"}',
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"pass","reason":" ok "}}}',
        '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"pass","reason":"again"}}}',
        '{"jsonrpc":"2.0","id":6,"method":"unknown"}',
    ]
    output = run_lines(lines, str(path))
    assert "already submitted" in output
    assert "method not found" in output
    raw = path.read_text(encoding="utf-8")
    assert '"decision":"pass"' in raw
    with pytest.raises(ValueError):
        gatemcp.run(io.StringIO(""), io.StringIO(), "")


def test_decode_gate_result_validation():
    valid = '{"decision":"human","reason":"why","actionRequired":"confirm","summary":"sum","findings":[{"severity":"warn","title":"title","evidence":"e"}]}'
    result, problem = gatemcp.decode_result(json.loads(valid))
    assert problem == "" and result.decision == "human"

    cases = [
        "",
        "null",
        "[]",
        '{"unknown":1}',
        '{"findings":null}',
        '{"decision":"bad","reason":"x"}',
        '{"decision":"pass","reason":""}',
        '{"decision":"human","reason":"x"}',
        '{"decision":"rework","reason":"x","route":"small"}',
        '{"decision":"fail","reason":"x","route":"small"}',
        '{"decision":"pass","reason":"x","findings":[{"bad":1}]}',
        '{"decision":"pass","reason":"x","findings":[{"title":""}]}',
        '{"decision":"pass","reason":"x","findings":[{"title":"x","severity":"' + "x" * 65 + '"}]}',
    ]
    for raw in cases:
        parsed = json.loads(raw) if raw else None
        _, problem = gatemcp.decode_result(parsed)
        assert problem != "", raw

    for key in ("reason", "actionRequired", "summary"):
        partial = {"decision": "pass", "reason": "x", key: "x" * 4001}
        _, problem = gatemcp.decode_result(partial)
        assert problem != "", key

    too_many = {"decision": "pass", "reason": "x", "findings": [{"title": "x"} for _ in range(51)]}
    _, problem = gatemcp.decode_result(too_many)
    assert problem != ""


def test_initialize_echoes_protocol_version_and_defaults():
    out = io.StringIO()
    gatemcp.run(
        io.StringIO('{"jsonrpc":"2.0","id":7,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}\n'),
        out,
        "unused.json",
    )
    response = json.loads(out.getvalue().splitlines()[0])
    assert response["result"]["protocolVersion"] == "2025-03-26"
    assert response["result"]["serverInfo"] == {"name": "agentflow-gate", "version": "1.0.0"}

    out = io.StringIO()
    gatemcp.run(
        io.StringIO('{"jsonrpc":"2.0","id":8,"method":"initialize","params":{}}\n'),
        out,
        "unused.json",
    )
    response = json.loads(out.getvalue().splitlines()[0])
    assert response["result"]["protocolVersion"] == "2025-06-18"