"""MCP server tests."""

from __future__ import annotations

import asyncio
import io
import json

import httpx
import pytest

from hhcortex.application import Operation, public_operations
from hhcortex.mcpserver import (
    JSONNumber,
    LocalInvoker,
    LocalRequest,
    LocalResponse,
    RemoteInvoker,
    Server,
    ToolInput,
    accepts_event_stream,
    resource_templates,
    result_as_tool,
    tool_error,
)
from hhcortex.mcpserver import schema as mcp_schema
from hhcortex.mcpserver import server as mcp_server

# --- manifest / contract ----------------------------------------------------


def test_public_operations_are_unique_and_exclude_internal_control_plane():
    seen: set[str] = set()
    for op in public_operations():
        assert op.name and op.method and op.path.startswith("/api/")
        assert op.name not in seen, f"duplicate operation name {op.name}"
        seen.add(op.name)
        for forbidden in ("/signals", "/otel/", "/leases", "/sandboxes/reclaim"):
            assert forbidden not in op.path, f"internal operation {op.path} is public"
    assert len(seen) >= 70


def test_tool_contracts_cover_manifest():
    paths = mcp_schema.contract_object(mcp_schema.contract().get("paths"))
    for op in public_operations():
        schema = mcp_schema.tool_input_schema(op)
        json.dumps(schema)  # must be serializable
        found = any(
            mcp_schema.normalize_contract_path(str(path)) == mcp_schema.normalize_contract_path(op.path)
            and isinstance(mcp_schema.contract_object(value).get(op.method.lower()), dict)
            for path, value in paths.items()
        )
        assert found, f"missing HTTP contract {op.method} {op.path} ({op.name})"


def _ops_by_name() -> dict[str, Operation]:
    return {op.name: op for op in public_operations()}


def test_draft_contract_rejects_missing_import_url_and_accepts_repository_paste():
    ops = _ops_by_name()
    with pytest.raises(ValueError) as excinfo:
        mcp_schema.validate_tool_input(
            ops["issues_import_tapd"], {"body": {"projectId": "p"}}
        )
    assert "url" in str(excinfo.value)
    mcp_schema.validate_tool_input(
        ops["repositories_save"],
        {"body": {"projectId": "p", "url": "https://git.example.com/example/login"}},
    )
    with pytest.raises(ValueError):
        mcp_schema.validate_tool_input(
            ops["repositories_save"], {"body": {"projectId": "p", "name": "login"}}
        )


def test_public_repository_tool_supports_github():
    op = _ops_by_name()["repositories_save"]
    assert "GitHub" in op.description and "Gongfeng" not in op.description
    mcp_schema.validate_tool_input(
        op,
        {
            "body": {
                "projectId": "p",
                "repoUrl": "https://github.com/Tencent/HHCortex",
                "provider": "github",
            }
        },
    )


def test_issue_save_contract_offers_sop_mode():
    save = _ops_by_name()["issues_save"]
    body = mcp_schema.contract_object(
        mcp_schema.contract_object(
            mcp_schema.tool_input_schema(save)["properties"]
        )["body"]
    )
    found = False
    for part in body["allOf"]:
        properties = mcp_schema.contract_object(mcp_schema.contract_object(part).get("properties"))
        if "sopMode" in properties:
            found = True
            enum = mcp_schema.contract_object(properties["sopMode"]).get("enum")
            assert "none" in enum
    assert found, f"issues_save body lacks sopMode: {body}"
    for mode in ("none", "sop", ""):
        mcp_schema.validate_tool_input(
            save, {"body": {"projectId": "p", "title": "t", "sopMode": mode}}
        )
    with pytest.raises(ValueError):
        mcp_schema.validate_tool_input(
            save, {"body": {"projectId": "p", "title": "t", "sopMode": "off"}}
        )


def test_contract_operation_matches_renamed_path_parameter():
    route, method = mcp_schema.contract_operation(
        Operation("", "", "GET", "/api/assistant/tasks", True)
    )
    assert route is not None and method is not None
    assert method.get("operationId") == "listAssistantTasks"
    route, method = mcp_schema.contract_operation(
        Operation("", "", "GET", "/api/no-such-route/{id}", True)
    )
    assert route is None and method is None


def test_contract_operation_ignores_path_parameter_names():
    route, method = mcp_schema.contract_operation(Operation("", "", "GET", "/api/issues/{id}", True))
    assert route is not None and method is not None
    assert method.get("operationId") == "getIssue"
    assert isinstance(route.get("parameters"), list)


def test_contract_operation_undocumented_method():
    route, method = mcp_schema.contract_operation(
        Operation("", "", "PATCH", "/api/issues/{id}", False)
    )
    assert route is not None
    assert method is None


def test_query_parameter_schema_merges_route_and_method_parameters():
    route = {
        "parameters": [
            {"name": "path", "in": "query", "required": True},
            {"name": "id", "in": "path", "required": True},
        ]
    }
    method = {
        "parameters": [
            {"name": "limit", "in": "query", "description": "page size"},
            {"name": "", "in": "query", "required": True},
        ]
    }
    fields, required = mcp_schema.query_parameter_schema(route, method)
    assert fields == {
        "path": {"type": "string"},
        "limit": {"type": "string", "description": "page size"},
    }
    assert required == ["path"]


def test_query_parameter_schema_without_contract():
    fields, required = mcp_schema.query_parameter_schema(None, None)
    assert fields == {} and required == []


def test_query_parameter_schema_resolves_contract_refs():
    route, method = mcp_schema.contract_operation(
        Operation("", "", "DELETE", "/api/repositories", False)
    )
    fields, required = mcp_schema.query_parameter_schema(route, method)
    assert fields == {"id": {"type": "string"}}
    assert required == ["id"]
    route, method = mcp_schema.contract_operation(
        Operation("", "", "GET", "/api/issues/{id}/runs", True)
    )
    fields, required = mcp_schema.query_parameter_schema(route, method)
    assert fields == {} and required == []


def test_tool_input_schema_requires_ref_query_parameter():
    op = Operation("", "", "DELETE", "/api/repositories", False)
    schema = mcp_schema.tool_input_schema(op)
    assert schema["required"] == ["query"]
    with pytest.raises(ValueError):
        mcp_schema.validate_tool_input(op, {})
    mcp_schema.validate_tool_input(op, {"query": {"id": "repo-1"}})


def test_normalize_tool_arguments_moves_top_level_parameters():
    ops = _ops_by_name()
    cases = [
        (
            "workflows_list",
            {"projectId": "p1", "includeShared": True, "fields": ["id", "name"]},
            {"query": {"projectId": "p1", "includeShared": "true", "fields": "id,name"}},
        ),
        (
            "issues_list",
            {"projectId": "top", "query": {"projectId": "p1", "limit": JSONNumber("20")}},
            {"query": {"projectId": "p1", "limit": "20"}},
        ),
        (
            "runs_get",
            {"id": "run-1"},
            {"path": {"id": "run-1"}},
        ),
        (
            "runs_get",
            {"id": "run-1", "path": {"id": ""}},
            {"path": {"id": "run-1"}},
        ),
        (
            "runs_get",
            {"id": "run-top", "path": {"id": "run-1"}},
            {"path": {"id": "run-1"}},
        ),
        (
            "issues_list",
            {"limit": JSONNumber("20.0"), "query": {"offset": JSONNumber("2e1")}},
            {"query": {"limit": "20", "offset": "20"}},
        ),
        (
            "issues_save",
            {"title": "t", "body": {"title": "t"}},
            {"title": "t", "body": {"title": "t"}},
        ),
        (
            "issues_list",
            {"query": "projectId=p1", "status": "open"},
            {"query": "projectId=p1", "status": "open"},
        ),
    ]
    for name, raw, want in cases:
        got = mcp_schema.normalize_tool_arguments(ops[name], raw)
        assert got == want, name
        if name != "issues_save" and name != cases[7][0]:
            mcp_schema.validate_tool_input(ops[name], got)


def test_query_argument_string_rejects_nested_values():
    for value in (None, {"a": "b"}, ["a", {}]):
        _, ok = mcp_schema.query_argument_string(value)
        assert not ok
    for value, want in [(1.5, "1.5"), (3, "3"), (False, "false"), ("x", "x")]:
        got, ok = mcp_schema.query_argument_string(value)
        assert ok and got == want
    got, ok = mcp_schema.query_argument_string(["a", "b"])
    assert ok and got == "a,b"


def test_query_argument_string_json_numbers():
    cases = {
        "20": "20",
        "20.0": "20",
        "2e1": "20",
        "-3E0": "-3",
        "9007199254740993": "9007199254740993",
        "20.5": "20.5",
        "1e100": "1e100",
        "123456789012345678e0": "123456789012345678",
        "100e-2": "1",
        "1.5e1": "15",
        "0.0e-5": "0",
        "20.000000000000001": "20.000000000000001",
        "1e-400": "1e-400",
        "150e-2": "150e-2",
        "-2.5e0": "-2.5e0",
        "9223372036854775808": "9223372036854775808",
        "9.3e18": "9.3e18",
        "1e1000000": "1e1000000",
    }
    for literal, want in cases.items():
        got, ok = mcp_schema.query_argument_string(JSONNumber(literal))
        assert ok and got == want, literal


def test_schema_primitive_and_composition_branches():
    cases = [
        ({"type": "string"}, "x", True),
        ({"type": "string"}, 1, False),
        ({"type": "integer"}, JSONNumber("2"), True),
        ({"type": "integer"}, 2.5, False),
        ({"type": "number"}, JSONNumber("bad"), False),
        ({"type": "boolean"}, True, True),
        ({"type": "boolean"}, "true", False),
        ({"type": "array", "items": {"type": "string"}}, ["x"], True),
        ({"type": "array"}, "x", False),
        ({"type": "string", "enum": ["a", "b"]}, "c", False),
        ({"oneOf": [{"type": "string"}, {"type": "number"}]}, "x", True),
        ({"allOf": [{"type": "string"}, {"enum": ["x"]}]}, "x", True),
        (
            {
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
                "additionalProperties": False,
            },
            {"y": "x"},
            False,
        ),
    ]
    for index, (schema, value, ok) in enumerate(cases):
        try:
            mcp_schema._validate_input_value(schema, value, "value")
            passed = True
        except ValueError:
            passed = False
        assert passed is ok, index


# --- HTTP / stdio server ----------------------------------------------------


def _rpc_post(client: httpx.AsyncClient, body: str):
    response = client.post(
        "/mcp",
        content=body,
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_streamable_http_initialize_list_and_call():
    async def api(_request: LocalRequest) -> LocalResponse:
        return LocalResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=b'[{"id":"platform","name":"Platform"}]',
        )

    app = Server(LocalInvoker(api)).http_handler()
    transport = httpx.ASGITransport(app=app)

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
            init = await client.post(
                "/mcp",
                content='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}',
            )
            assert init.json()["result"]["protocolVersion"] == "2025-06-18"
            assert init.headers["mcp-protocol-version"] == "2025-06-18"
            listed = await client.post(
                "/mcp", content='{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
            )
            raw = listed.text
            assert '"projects_list"' in raw and '"runs_signals"' not in raw
            called = await client.post(
                "/mcp",
                content='{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"projects_list","arguments":{}}}',
            )
            raw = called.text
            assert '"Platform"' in raw and '"isError":false' in raw

    asyncio.run(scenario())


def test_tool_call_renders_path_query_and_body():
    seen: dict = {}

    async def api(request: LocalRequest) -> LocalResponse:
        seen["method"] = request.method
        seen["path"] = request.path
        seen["body"] = json.loads(request.body) if request.body else None
        return LocalResponse(status=201, body=b'{"id":"task-1"}')

    server = Server(LocalInvoker(api))
    result = asyncio.run(
        server.call_tool(
            {
                "name": "issues_dispatch",
                "arguments": {
                    "path": {"id": "issue-1"},
                    "query": {"dryRun": "true"},
                    "body": {"rerun": True},
                },
            }
        )
    )
    assert result["isError"] is False
    assert seen["method"] == "POST"
    assert seen["path"] == "/api/issues/issue-1/dispatch?dryRun=true"
    assert seen["body"] == {"rerun": True}


def test_tool_call_returns_structured_api_error():
    async def api(_request: LocalRequest) -> LocalResponse:
        return LocalResponse(status=409, body=b'{"error":"run is not waiting"}')

    result = asyncio.run(
        Server(LocalInvoker(api)).call_tool(
            {
                "name": "runs_approve",
                "arguments": {"path": {"id": "run-1"}, "body": {"nodeId": "develop"}},
            }
        )
    )
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == 409


def test_resource_reads_artifact_and_logs():
    async def api(request: LocalRequest) -> LocalResponse:
        if request.path == "/api/runs/run-1/artifacts/art-1":
            return LocalResponse(
                status=200,
                headers={"Content-Type": "text/markdown; charset=utf-8"},
                body=b"# report",
            )
        if request.path == "/api/runs/run-1/logs.txt":
            return LocalResponse(status=200, headers={"Content-Type": "text/plain"}, body=b"worker log")
        return LocalResponse(status=404, body=b"404 page not found")

    server = Server(LocalInvoker(api))

    async def scenario():
        for uri, want in {
            "agentflow://runs/run-1/artifacts/art-1": "# report",
            "agentflow://runs/run-1/logs": "worker log",
        }.items():
            result = await server.read_resource({"uri": uri})
            assert want in json.dumps(result)

    asyncio.run(scenario())


def test_resource_variants():
    async def api(request: LocalRequest) -> LocalResponse:
        if "bad" in request.path:
            return LocalResponse(status=404, body=b"no")
        return LocalResponse(
            status=200, headers={"Content-Type": "text/markdown; charset=utf-8"}, body=b"content"
        )

    server = Server(LocalInvoker(api))

    async def scenario():
        for uri in ("agentflow://runs/run-1/logs", "agentflow://runs/run-1/artifacts/art-1"):
            result = await server.read_resource({"uri": uri})
            assert result.get("contents")
        for raw in ("{", {"uri": "agentflow://runs/run-1/unknown"}, {"uri": "agentflow://runs/bad/logs"}):
            with pytest.raises((TypeError, ValueError, RuntimeError)):
                if isinstance(raw, str):
                    await server.read_resource(json.loads(raw) if raw != "{" else None)
                else:
                    await server.read_resource(raw)
        with pytest.raises((TypeError, ValueError)):
            await server.call_tool(None)
        result = await server.call_tool({"name": "projects_list", "arguments": []})
        assert result["isError"] is True

    asyncio.run(scenario())


def test_http_and_handle_branches():
    async def api(_request: LocalRequest) -> LocalResponse:
        return LocalResponse(status=404, body=b"no")

    server = Server(LocalInvoker(api))
    app = server.http_handler()
    transport = httpx.ASGITransport(app=app)

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
            assert (await client.get("/")).status_code == 405
            assert (await client.delete("/")).status_code == 204
            assert (await client.put("/")).status_code == 405
            bad = await client.post("/", content="bad")
            assert bad.status_code == 400
            assert bad.json()["error"]["code"] == -32700
            note = await client.post("/", content='{"jsonrpc":"2.0","method":"notifications/initialized"}')
            assert note.status_code == 202
        for method in ("ping", "resources/list", "resources/templates/list", "unknown"):
            response = await server.handle({"jsonrpc": "2.0", "id": 1, "method": method})
            assert response is not None
        assert mcp_server._protocol_version({"protocolVersion": "old"}) == "2025-06-18"

    asyncio.run(scenario())


def test_stdio_and_tool_errors():
    async def api(_request: LocalRequest) -> LocalResponse:
        return LocalResponse(status=500, body=b"failed")

    server = Server(LocalInvoker(api))
    lines = (
        "bad\n"
        '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"resources/read","params":{"uri":"bad://x"}}\n'
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"missing","arguments":{}}}\n'
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"projects_list"}}\n'
        '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"projects_list","arguments":[]}}\n'
    )
    out = io.StringIO()
    asyncio.run(server.serve_stdio(io.StringIO(lines), out))
    text = out.getvalue()
    for want in ("parse error", "resource read failed", "invalid tool call", '"isError":true'):
        assert want in text, want
    assert len(resource_templates()) == 2
    assert tool_error("x", 400)["isError"] is True
    assert result_as_tool(mcp_server.InvokeResult(status=204))["isError"] is False
    assert result_as_tool(mcp_server.InvokeResult(status=204))["content"][0]["text"] == "No Content"
    assert result_as_tool(mcp_server.InvokeResult(status=200, body=b'{"a":1}'))["content"][0]["text"] == '{"a":1}\n'


def test_local_invoker_forwards_incoming_auth():
    received: dict = {}

    async def api(request: LocalRequest) -> LocalResponse:
        received.update(request.headers)
        return LocalResponse(status=200, headers={"Content-Type": "application/json"}, body=b'{"ok":true}')

    app = Server(LocalInvoker(api)).http_handler()
    transport = httpx.ASGITransport(app=app)

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
            response = await client.post(
                "/mcp",
                content='{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"projects_list","arguments":{}}}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": "agentflow_user=signed-session",
                    "Authorization": "Bearer afp_forward_me",
                },
            )
            assert response.status_code == 200
        assert received.get("Cookie") == "agentflow_user=signed-session"
        assert received.get("Authorization") == "Bearer afp_forward_me"

    asyncio.run(scenario())


def test_tool_call_accepts_top_level_query_parameters():
    seen: dict = {}

    async def api(request: LocalRequest) -> LocalResponse:
        seen["path"] = request.path
        return LocalResponse(status=200, body=b"[]")

    server = Server(LocalInvoker(api))
    result = asyncio.run(
        server.call_tool(
            {
                "name": "issues_list",
                "arguments": {
                    "projectId": "hh-cortex",
                    "limit": 20,
                    "query": {"status": "open"},
                },
            }
        )
    )
    assert result["isError"] is False
    assert seen["path"] == "/api/issues?limit=20&projectId=hh-cortex&status=open"


def test_tool_call_still_rejects_top_level_body_fields():
    async def api(_request: LocalRequest) -> LocalResponse:
        raise AssertionError("unexpected API request")

    result = asyncio.run(
        Server(LocalInvoker(api)).call_tool(
            {"name": "issues_save", "arguments": {"title": "misplaced"}}
        )
    )
    assert result["isError"] is True


def test_remote_invoker_bearer_and_basic_auth():
    async def run_with_backend(handler, invoker_factory):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            invoker = invoker_factory(client)
            return await invoker.invoke(public_operations()[0], ToolInput())

    seen_headers: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(200, json={"status": "ok"})

    result = asyncio.run(
        run_with_backend(
            handler,
            lambda client: RemoteInvoker(
                base_url="http://backend",
                token="afp_test_token",
                username="legacy-user",
                password="legacy-pass",
                client=client,
            ),
        )
    )
    assert result.status == 200
    assert seen_headers["authorization"] == "Bearer afp_test_token"

    seen_headers.clear()
    result = asyncio.run(
        run_with_backend(
            handler,
            lambda client: RemoteInvoker(
                base_url="http://backend", username="api-user", password="api-pass", client=client
            ),
        )
    )
    assert result.status == 200
    assert seen_headers["authorization"].startswith("Basic ")


def test_remote_invoker_requires_base_url():
    invoker = RemoteInvoker(base_url="  ")
    with pytest.raises(RuntimeError, match="AGENTFLOW_API_URL is required"):
        asyncio.run(invoker.invoke(public_operations()[0], ToolInput()))


def test_accepts_event_stream():
    assert accepts_event_stream({"Accept": "application/json, text/event-stream"})
    assert accepts_event_stream({"accept": "text/event-stream;q=0.5"})
    assert not accepts_event_stream({"Accept": "application/json"})
    assert not accepts_event_stream({"Accept": "text/event-stream;q=0"})
    assert not accepts_event_stream({})


def test_write_tool_response_fast_and_slow():
    async def scenario():
        sent: list[dict] = []

        async def send(message):
            sent.append(message)

        async def fast():
            return b'{"jsonrpc":"2.0","id":1,"result":{}}'

        await mcp_server.write_tool_response(send, 1, fast, first_heartbeat=0.05)
        assert sent[0]["status"] == 200
        assert (b"content-type", b"application/json") in sent[0]["headers"]
        assert b'"result"' in sent[1]["body"]

        sent.clear()

        async def slow():
            await asyncio.sleep(0.12)
            return b'{"jsonrpc":"2.0","id":2,"result":{"ok":true}}'

        await mcp_server.write_tool_response(
            send, 2, slow, first_heartbeat=0.05, heartbeat_interval=0.05
        )
        assert sent[0]["status"] == 200
        assert (b"content-type", b"text/event-stream") in sent[0]["headers"]
        bodies = [message["body"] for message in sent[1:]]
        assert bodies[0] == b": awaiting tool result\n\n"
        assert bodies[-1].startswith(b"event: message\ndata: ")
        assert bodies[-1].endswith(b"\n\n")

        # Failing fast call becomes a 502, failing slow call becomes an error frame.
        sent.clear()

        async def broken():
            raise RuntimeError("boom")

        await mcp_server.write_tool_response(send, 3, broken, first_heartbeat=0.05)
        assert sent[0]["status"] == 502

        sent.clear()

        async def slow_broken():
            await asyncio.sleep(0.12)
            raise RuntimeError("boom")

        await mcp_server.write_tool_response(
            send, 4, slow_broken, first_heartbeat=0.05, heartbeat_interval=0.05
        )
        assert b'"code":-32603' in sent[-1]["body"]

    asyncio.run(scenario())