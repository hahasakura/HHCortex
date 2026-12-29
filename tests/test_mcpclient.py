"""MCP client call, session, protocol upgrade and case tests."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from hhcortex.mcpclient import (
    DEFAULT_TIMEOUT,
    AddressNotAllowedError,
    Client,
    CrossOriginRedirectError,
    HTTPError,
    InitError,
    MCPError,
    New,
    NewClient,
    NotToolListError,
    RedirectLimitError,
    RequestError,
    ResponseError,
    RPCError,
    ToolError,
    clone_headers,
    new_client,
    normalize_endpoint_url,
)

# --- helpers -----------------------------------------------------------------


def _json_response(
    payload: Any,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    return httpx.Response(
        status,
        headers=merged,
        content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )


class FakeMCP:
    """Answers initialize/notifications itself and delegates other methods."""

    def __init__(self, respond: Callable[[httpx.Request, int, dict[str, Any]], Any]) -> None:
        self.respond = respond
        self.inits = 0
        self.auth = ""
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        self.requests.append(body)
        self.headers.append(request.headers)
        if "Authorization" in request.headers:
            self.auth = request.headers["Authorization"]
        method = body.get("method", "")
        req_id = body.get("id", 0)
        if method == "initialize":
            self.inits += 1
            return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        result = self.respond(request, req_id, body)
        if inspect.isawaitable(result):
            result = await result
        return result


def _client_for(fake: FakeMCP, headers: dict[str, str] | None = None) -> Client:
    return New("https://mcp.test/mcp", headers or {"Authorization": "Bearer tok"}).with_transport(
        httpx.MockTransport(fake.handle)
    )


def _respond_tool_is_error(_request: httpx.Request, req_id: int, _body: dict[str, Any]) -> httpx.Response:
    return _json_response(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"isError": True, "content": [{"type": "text", "text": "denied"}]},
        }
    )


def _respond_rpc_error(_request: httpx.Request, req_id: int, _body: dict[str, Any]) -> httpx.Response:
    return _json_response(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": "no such tool"},
        }
    )


def _respond_http_502(_request: httpx.Request, _req_id: int, _body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(502, headers={"Content-Type": "text/plain"}, content=b"upstream down\n")


def _respond_gateway_error(_request: httpx.Request, _req_id: int, _body: dict[str, Any]) -> httpx.Response:
    return _json_response({"error": "token expired"})


# --- MCP client calls ---


async def test_call_tool_joins_text_blocks_and_initializes_once():
    def respond(_request: httpx.Request, req_id: int, _body: dict[str, Any]) -> httpx.Response:
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": "a"},
                        {"type": "image", "text": "x"},
                        {"type": "text", "text": "b"},
                    ]
                },
            }
        )

    fake = FakeMCP(respond)
    async with _client_for(fake) as client:
        for _ in range(2):
            out = await client.call_tool("search", {"q": "x"})
            assert out == "a\nb"
        assert fake.inits == 1
        assert fake.auth == "Bearer tok"
        init_req = fake.requests[0]
        assert init_req["method"] == "initialize"
        assert init_req["params"] == {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "agentflow", "version": "1.0.0"},
        }
        notif = next(req for req in fake.requests if req["method"] == "notifications/initialized")
        assert notif["id"] == 0
        assert "params" not in notif
        call_headers = next(
            headers for headers, req in zip(fake.headers, fake.requests, strict=True) if req["method"] == "tools/call"
        )
        assert call_headers["Content-Type"] == "application/json"
        assert call_headers["Accept"] == "application/json, text/event-stream"
        assert call_headers["Authorization"] == "Bearer tok"


async def test_call_tool_context_cancels_initialize():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["method"] == "initialize"
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(500)  # pragma: no cover

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    task = asyncio.create_task(client.call_tool_context("create", None))
    await asyncio.wait_for(started.wait(), 1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started.is_set()
    await asyncio.wait_for(cancelled.wait(), 1.0)
    await client.close()


async def test_call_tool_parses_sse():
    def respond(_request: httpx.Request, _req_id: int, _body: dict[str, Any]) -> httpx.Response:
        content = (
            'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            'data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"streamed"}]}}\n\n'
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=content.encode())

    fake = FakeMCP(respond)
    async with _client_for(fake) as client:
        out = await client.call_tool("search", None)
        assert out == "streamed"
        call_req = next(req for req in fake.requests if req["method"] == "tools/call")
        assert call_req["params"] == {"name": "search", "arguments": None}


@pytest.mark.parametrize(
    ("respond", "want"),
    [
        (_respond_tool_is_error, "denied"),
        (_respond_rpc_error, "no such tool"),
        (_respond_http_502, "HTTP 502"),
        (_respond_gateway_error, "token expired"),
    ],
)
async def test_call_tool_errors(respond: Callable[[httpx.Request, int, dict[str, Any]], Any], want: str):
    fake = FakeMCP(respond)
    async with _client_for(fake) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.call_tool("search", None)
    assert want in str(excinfo.value)


def test_clone_keeps_headers_independent():
    client = New("http://example.invalid", {"X-A": "1"})
    clone = client.clone(0)
    assert clone is not None
    clone.set_headers({"X-A": "2"})
    assert client.header("X-A") == "1"
    assert clone.header("X-A") == "2"


# --- MCP client ---


async def test_list_tools_preserves_schema():
    def respond(_request: httpx.Request, req_id: int, _body: dict[str, Any]) -> httpx.Response:
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "stories_get",
                            "description": "get",
                            "inputSchema": {"type": "object", "required": ["id"]},
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                },
            }
        )

    fake = FakeMCP(respond)
    async with _client_for(fake) as client:
        tools = await client.list_tools()
    assert len(tools) == 1
    assert tools[0].name == "stories_get"
    assert tools[0].description == "get"
    assert b'"required"' in tools[0].input_schema
    assert b"readOnlyHint" in tools[0].annotations
    assert json.loads(tools[0].input_schema) == {"type": "object", "required": ["id"]}
    assert tools[0].to_wire()["inputSchema"] == {"type": "object", "required": ["id"]}


def test_clone_preserves_transport():
    rt = httpx.MockTransport(lambda _request: httpx.Response(204))
    client = New("http://example.invalid/mcp", {"Authorization": "Bearer tok"}).with_transport(rt)
    clone = client.clone(5.0)
    assert clone is not None
    assert clone.transport is rt
    assert clone.header("Authorization") == "Bearer tok"
    assert clone.timeout == 5.0
    no_timeout = client.clone(0)
    assert no_timeout is not None
    assert no_timeout.transport is rt
    assert client.timeout == DEFAULT_TIMEOUT


# --- MCP client cases ---


def test_client_helpers_and_sse():
    assert clone_headers(None) is None
    client = New("http://example.invalid/", {"Authorization": "x"})
    assert client.url == "http://example.invalid"
    assert client.header("authorization") == "x"
    clone = client.clone(1.0)
    assert clone is not None
    assert clone.header("Authorization") == "x"
    client.set_headers({"X-Test": "y"})
    assert client.header("x-test") == "y"
    assert client.header("missing") == ""
    assert client.header_snapshot() == {"X-Test": "y"}
    snapshot = client.header_snapshot()
    assert snapshot is not None
    snapshot["X-Test"] = "z"
    assert client.header("x-test") == "y"

    body = (
        'event: message\ndata: {"jsonrpc":"2.0","id":0}\n\n'
        'data: {"jsonrpc":"2.0","id":2,\ndata: "result":{"ok":true}}\n\n'
    )
    raw = client.read_sse(body)
    assert b'"ok":true' in raw
    assert json.loads(raw) == {"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}
    with pytest.raises(ResponseError) as excinfo:
        client.read_sse("event: ping\n\n")
    assert str(excinfo.value) == "no data in SSE stream"
    trailing = client.read_sse('data: {"jsonrpc":"2.0","id":1,"result":{}}')
    assert len(trailing) > 0
    assert client.read_sse(['data: {"jsonrpc":"2.0",', ' "id":2,"result":{}}\n\n']) == (
        b'{"jsonrpc":"2.0","id":2,"result":{}}'
    )
    resp = httpx.Response(200, headers={"Content-Type": "application/json"}, content=b'{"x":1}')
    assert client.read_response(resp) == b'{"x":1}'


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, b"down"),
        (200, b"bad"),
        (200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-1,"message":"no"}}'),
        (200, b'{"jsonrpc":"2.0","id":1,"result":"bad"}'),
    ],
)
async def test_list_and_call_error_responses(status: int, body: bytes):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"Content-Type": "application/json"}, content=body)

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    client._init = True
    with pytest.raises(MCPError):
        await client.list_tools_context()
    await client.close()


async def test_gateway_error_response():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"error":"gateway failed"}')

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    client._init = True
    with pytest.raises(MCPError) as excinfo:
        await client.call_tool_context("x", None)
    assert "gateway failed" in str(excinfo.value)
    await client.close()


# --- Protocol upgrade ---


async def test_initialize_fallback_and_structured_content():
    init_versions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            version = body.get("params", {}).get("protocolVersion", "")
            init_versions.append(version)
            if version == "2025-06-18":
                return _json_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "unsupported protocolVersion"},
                    }
                )
            return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}})
        if method == "notifications/initialized":
            return _json_response({})
        if method == "tools/call":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "正文摘要"}],
                        "structuredContent": {"document_id": "d-1", "title": "结构化标题"},
                    },
                }
            )
        return httpx.Response(400)

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    text, structured = await client.call_tool_structured_context("get_content", {"file_id": "d-1"})
    assert init_versions == ["2025-06-18", "2024-11-05"]
    assert text == "正文摘要"
    assert structured
    assert json.loads(structured) == {"document_id": "d-1", "title": "结构化标题"}
    assert "结构化标题".encode() in structured
    await client.close()


async def test_initialize_falls_back_on_http_400():
    init_versions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        req_id = body.get("id")
        if body.get("method") == "initialize":
            version = body["params"]["protocolVersion"]
            init_versions.append(version)
            if version == "2025-06-18":
                return httpx.Response(400, content=b"unsupported protocol version")
            return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {}})
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}})

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    assert await client.list_tools() == []
    assert init_versions == ["2025-06-18", "2024-11-05"]
    await client.close()


# --- Session generation ---


class StaleSessionFake:
    """Hands out gen-N sessions and expires gen-1 while holding stale requests."""

    def __init__(self) -> None:
        self.inits = 0
        self.expired = False
        self.old_seen = 0
        self.both_old = asyncio.Event()
        self.release = asyncio.Event()

    def expire(self) -> None:
        self.expired = True

    def init_count(self) -> int:
        return self.inits

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        req_id = body.get("id")
        method = body.get("method")
        if method == "initialize":
            self.inits += 1
            session = f"gen-{self.inits}"
            return _json_response(
                {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}},
                headers={"Mcp-Session-Id": session},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            session = request.headers.get("Mcp-Session-Id", "")
            if self.expired and session == "gen-1":
                self.old_seen += 1
                if self.old_seen >= 2:
                    self.both_old.set()
                await self.release.wait()
                return httpx.Response(404)
            return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "kb_search"}]}})
        return httpx.Response(400)


async def test_concurrent_404_reinitializes_once():
    fake = StaleSessionFake()
    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(fake.handle))
    await client.list_tools()
    assert client.current_session() == "gen-1"
    fake.expire()
    before = fake.init_count()
    tasks = [asyncio.create_task(client.list_tools_context()) for _ in range(2)]
    await asyncio.wait_for(fake.both_old.wait(), 5.0)
    fake.release.set()
    results = await asyncio.gather(*tasks)
    assert all(len(tools) == 1 for tools in results)
    assert fake.init_count() - before == 1
    assert client.current_session() == "gen-2"
    await client.close()


# --- extra behavior coverage ------------------------------------------------


async def test_verify_tools_accepts_empty_and_rejects_non_tool_list():
    def make_handler(result: Any, *, response_id: Any = None) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            req_id = body.get("id")
            if body.get("method") == "initialize":
                return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {}})
            if body.get("method") == "notifications/initialized":
                return httpx.Response(202)
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id if response_id is None else response_id,
                    "result": result,
                }
            )

        return handler

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(make_handler({"tools": []})))
    assert await client.verify_tools_context() == []
    await client.close()

    for result in ({"tools": "nope"}, {}, {"tools": [123]}):
        client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(make_handler(result)))
        with pytest.raises(NotToolListError):
            await client.verify_tools_context()
        await client.close()

    bad_id = make_handler({"tools": []}, response_id=999)
    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(bad_id))
    with pytest.raises(NotToolListError):
        await client.verify_tools_context()
    await client.close()


async def test_structured_content_fallback_and_invalid_tool_result():
    def respond(_request: httpx.Request, req_id: int, body: dict[str, Any]) -> httpx.Response:
        if body.get("method") == "tools/call" and body["params"]["name"] == "empty_text":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [], "structuredContent": {"a": 1}},
                }
            )
        if body.get("method") == "tools/call" and body["params"]["name"] == "invalid":
            return _json_response({"jsonrpc": "2.0", "id": req_id, "result": "not-an-object"})
        if body.get("method") == "tools/call":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": "line"},
                            {"type": "text", "text": "two"},
                        ],
                        "structuredContent": {"b": 2},
                    },
                }
            )
        return httpx.Response(400)

    fake = FakeMCP(respond)
    async with _client_for(fake) as client:
        assert await client.call_tool("empty_text") == '{"a":1}'
        text, structured = await client.call_tool_structured_context("empty_text")
        assert text == ""
        assert structured == b'{"a":1}'
        assert await client.call_tool("empty_text") == '{"a":1}'
        text, structured = await client.call_tool_structured_context("both")
        assert text == "line\ntwo"
        assert structured == b'{"b":2}'
        assert await client.call_tool("both") == "line\ntwo"
        assert await client.call_tool("invalid") == '"not-an-object"'


async def test_is_error_without_text_and_null_result():
    def respond(_request: httpx.Request, req_id: int, body: dict[str, Any]) -> httpx.Response:
        if body.get("method") == "tools/call" and body["params"]["name"] == "null":
            return _json_response({"jsonrpc": "2.0", "id": req_id, "result": None})
        return _json_response({"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": []}})

    fake = FakeMCP(respond)
    async with _client_for(fake) as client:
        with pytest.raises(ToolError) as excinfo:
            await client.call_tool("boom")
        assert str(excinfo.value) == "mcp tool boom returned isError"
        text, structured = await client.call_tool_structured_context("null")
        assert text == ""
        assert structured == b""


async def test_http_errors_redaction_and_init_401():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": 'Bearer realm="mcp"',
                "Retry-After": "7",
            },
            content=b"Bearer secret-token access_token=abc123",
        )

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    with pytest.raises(InitError) as excinfo:
        await client.call_tool("x", None)
    err = excinfo.value
    assert isinstance(err, HTTPError)
    assert err.status_code == 401
    assert err.www_authenticate == 'Bearer realm="mcp"'
    assert err.retry_after == "7"
    text = str(err)
    assert text.startswith("mcp init: gateway HTTP 401: Bearer ***")
    assert "secret-token" not in text
    assert "access_token=***" in text
    await client.close()

    empty = HTTPError(502)
    assert str(empty) == "gateway HTTP 502"
    truncated = str(HTTPError(502, body="x" * 600))
    assert truncated.startswith("gateway HTTP 502: ")
    assert truncated.endswith("…")
    assert len(truncated) == len("gateway HTTP 502: ") + 513
    rpc = RPCError(code=-32601, message="no such tool", label="tool search")
    assert str(rpc) == "mcp tool search error [-32601]: no such tool"
    assert rpc.code == -32601


async def test_redirect_same_origin_method_and_cross_origin():
    seen: list[tuple[str, str]] = []

    def redirect_301(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen.append((request.method, request.url.path))
        if body.get("method") == "initialize":
            return _json_response({"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        if request.url.path == "/start":
            return httpx.Response(301, headers={"Location": "/final"})
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": [{"type": "text", "text": "ok"}]},
            }
        )

    client = New("https://mcp.test/start", None).with_transport(httpx.MockTransport(redirect_301))
    assert await client.call_tool("x") == "ok"
    assert ("GET", "/final") in seen
    await client.close()

    seen_307: list[tuple[str, str, dict[str, Any]]] = []

    def redirect_307(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_307.append((request.method, request.url.path, body))
        if body.get("method") == "initialize":
            return _json_response({"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        if request.url.path == "/start":
            return httpx.Response(307, headers={"Location": "/final"})
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 0),
                "result": {"content": [{"type": "text", "text": "kept"}]},
            }
        )

    client = New("https://mcp.test/start", None).with_transport(httpx.MockTransport(redirect_307))
    assert await client.call_tool("x") == "kept"
    final_calls = [entry for entry in seen_307 if entry[1] == "/final" and entry[2].get("method") == "tools/call"]
    assert final_calls and final_calls[0][0] == "POST"
    await client.close()

    def cross_origin(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("method") == "initialize":
            return _json_response({"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(302, headers={"Location": "https://other.test/mcp"})

    client = New("https://mcp.test/start", None).with_transport(httpx.MockTransport(cross_origin))
    with pytest.raises(CrossOriginRedirectError) as excinfo:
        await client.call_tool("x")
    assert isinstance(excinfo.value, RequestError)
    assert "mcp refuses cross-origin redirect" in str(excinfo.value)
    await client.close()


async def test_redirect_limit():
    requests_seen = 0

    def loop(_request: httpx.Request) -> httpx.Response:
        nonlocal requests_seen
        requests_seen += 1
        return httpx.Response(302, headers={"Location": "/loop"})

    client = New("https://mcp.test/start", None).with_transport(httpx.MockTransport(loop))
    with pytest.raises(InitError) as excinfo:
        await client.call_tool("x")
    err = excinfo.value
    assert isinstance(err, RedirectLimitError)
    assert "mcp redirect limit (5) exceeded" in str(err)
    assert requests_seen == 6
    await client.close()


async def test_timeout_and_init_error_detail():
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)  # pragma: no cover

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(slow)).with_timeout(0.05)
    with pytest.raises(InitError) as excinfo:
        await client.call_tool("x")
    err = excinfo.value
    assert isinstance(err, TimeoutError)
    assert "context deadline exceeded" in str(err)
    assert str(err).startswith("mcp init: ")
    await client.close()


async def test_out_of_range_response_limits():
    def too_big(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"x" * (16 * 1024 * 1024 + 1))

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(too_big))
    client._init = True
    with pytest.raises(ResponseError) as excinfo:
        await client.list_tools()
    assert "mcp response exceeds 16777216 bytes" in str(excinfo.value)
    await client.close()


def test_exported_api_and_endpoint_normalization():
    assert New is new_client
    assert NewClient is new_client
    assert Client is not None
    assert normalize_endpoint_url(" https://user:pass@example.com/mcp//?company_from=abc#frag ") == (
        "https://example.com/mcp?company_from=abc"
    )
    assert normalize_endpoint_url("http://example.invalid///") == "http://example.invalid"
    assert normalize_endpoint_url("example.invalid//") == "example.invalid"
    assert normalize_endpoint_url("http://example.invalid/mcp/?") == "http://example.invalid/mcp?"


async def test_blocked_endpoint_surfaces_address_not_allowed():
    client = New("http://169.254.169.254:80/mcp", None).with_timeout(5.0)
    with pytest.raises(InitError) as excinfo:
        await client.list_tools()
    err = excinfo.value
    assert isinstance(err, AddressNotAllowedError)
    assert "mcp address is not allowed" in str(err)
    assert str(err).startswith("mcp init: ")
    await client.close()


async def test_list_tools_missing_result_reports_unexpected_end():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("method") == "initialize":
            return _json_response({"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        return _json_response({"jsonrpc": "2.0", "id": body["id"]})

    client = New("https://mcp.test/mcp", None).with_transport(httpx.MockTransport(handler))
    with pytest.raises(MCPError) as excinfo:
        await client.list_tools()
    assert "unexpected end of JSON input" in str(excinfo.value)
    await client.close()
