"""Streamable HTTP and stdio MCP server exposing the public operation manifest."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import dataclasses
import json
import os
import sys
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, BinaryIO, TextIO
from urllib.parse import urlparse

import httpx

from ..application import Operation, public_operations
from .schema import (
    JSONNumber,
    build_path,
    contract,
    normalize_path,
    normalize_tool_arguments,
    path_parameter_names,
    tool_input_schema,
    validate_tool_input,
)

SERVER_NAME = "agentflow-platform"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
MAX_BODY_BYTES = 4 << 20
MAX_REMOTE_BODY_BYTES = 32 << 20


@dataclass
class ToolInput:
    path: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    body: Any = None


@dataclass
class InvokeResult:
    status: int
    content_type: str = ""
    body: bytes = b""


@dataclass
class LocalRequest:
    method: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


@dataclass
class LocalResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


LocalHandler = Callable[[LocalRequest], Awaitable[LocalResponse]]


def asgi_local_handler(app) -> LocalHandler:
    """Adapt an ASGI app (e.g. FastAPI) into a LocalInvoker handler."""

    async def handler(request: LocalRequest) -> LocalResponse:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://hhcortex.local") as client:
            response = await client.request(
                request.method, request.path, headers=request.headers, content=request.body
            )
            return LocalResponse(
                status=response.status_code,
                headers={key: value for key, value in response.headers.items()},
                body=response.content,
            )

    return handler


# Cookie / Authorization from the outer /mcp request, forwarded to synthetic
# local API calls so login-gated endpoints see the signed-in user.
_incoming_auth: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "mcpserver_incoming_auth", default=None
)


def with_incoming_auth(headers: dict[str, str]):
    """Context manager capturing Cookie/Authorization from an incoming request."""
    lowered = {str(key).lower(): str(value) for key, value in headers.items()}
    cookie = lowered.get("cookie", "").strip()
    authz = lowered.get("authorization", "").strip()
    value = (cookie, authz) if cookie or authz else None
    return _incoming_auth.set(value)


def reset_incoming_auth(token) -> None:
    _incoming_auth.reset(token)


class LocalInvoker:
    """Invoke operations against an in-process API handler."""

    def __init__(self, handler: LocalHandler | None = None) -> None:
        self.handler = handler

    @classmethod
    def for_asgi(cls, app) -> LocalInvoker:
        return cls(asgi_local_handler(app))

    async def invoke(self, op: Operation, tool_input: ToolInput) -> InvokeResult:
        if self.handler is None:
            raise RuntimeError("HHCortex API handler is unavailable")
        path = build_path(op.path, path_params=tool_input.path, query=tool_input.query)
        body = _encode_body(tool_input.body)
        headers: dict[str, str] = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        auth = _incoming_auth.get()
        if auth is not None:
            cookie, authz = auth
            if cookie:
                headers["Cookie"] = cookie
            if authz:
                headers["Authorization"] = authz
        response = await self.handler(
            LocalRequest(method=op.method, path=path, headers=headers, body=body or b"")
        )
        content_type = ""
        for key, value in response.headers.items():
            if key.lower() == "content-type":
                content_type = value
                break
        return InvokeResult(status=response.status, content_type=content_type, body=response.body or b"")


class RemoteInvoker:
    """Invoke operations against a running HHCortex server over HTTP."""

    def __init__(
        self,
        base_url: str = "",
        username: str = "",
        password: str = "",
        token: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url
        self.username = username
        self.password = password
        self.token = token
        self._client = client

    async def invoke(self, op: Operation, tool_input: ToolInput) -> InvokeResult:
        base = (self.base_url or "").strip().rstrip("/")
        if not base:
            raise RuntimeError("AGENTFLOW_API_URL is required")
        path = build_path(op.path, path_params=tool_input.path, query=tool_input.query)
        body = _encode_body(tool_input.body)
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        token = (self.token or "").strip()
        if token:
            headers["Authorization"] = "Bearer " + token
        elif self.username or self.password:
            raw = f"{self.username}:{self.password}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        client = self._client or _shared_http_client()
        response = await client.request(op.method, base + path, headers=headers, content=body)
        raw = response.content[:MAX_REMOTE_BODY_BYTES]
        return InvokeResult(
            status=response.status_code,
            content_type=response.headers.get("content-type", ""),
            body=raw,
        )


_http_client: httpx.AsyncClient | None = None


def _shared_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=30.0))
    return _http_client


async def close_shared_http_client() -> None:
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


def _encode_body(value: Any) -> bytes | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=_json_default).encode("utf-8")


def _json_default(value: Any) -> Any:
    if isinstance(value, JSONNumber):
        literal = getattr(value, "literal", None) or getattr(value, "value", "")
        try:
            return int(literal)
        except ValueError:
            return float(literal)
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=_json_default)


_HTTP_REASONS = {status.value: status.phrase for status in HTTPStatus}


def _plain_id(value: Any) -> Any:
    if isinstance(value, JSONNumber):
        try:
            return int(value.literal)
        except ValueError:
            return float(value.literal)
    return value


def _protocol_version(params: Any) -> str:
    if isinstance(params, dict):
        version = params.get("protocolVersion")
        if version in SUPPORTED_PROTOCOL_VERSIONS:
            return version
    return DEFAULT_PROTOCOL_VERSION


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": _plain_id(req_id)}
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    response["error"] = error
    return response


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": _plain_id(req_id), "result": result}


def tool_error(message: str, status: int) -> dict[str, Any]:
    data: dict[str, Any] = {"error": message}
    if status != 0:
        data["status"] = status
    raw = _dumps(data)
    return {
        "content": [{"type": "text", "text": raw}],
        "structuredContent": data,
        "isError": True,
    }


def result_as_tool(result: InvokeResult) -> dict[str, Any]:
    text = result.body.decode("utf-8", errors="replace")
    if text == "":
        text = _HTTP_REASONS.get(result.status, "")
    elif not text.endswith("\n"):
        text += "\n"
    output: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": result.status < 200 or result.status >= 300,
    }
    try:
        structured = json.loads(result.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return output
    output["structuredContent"] = {"status": result.status, "data": structured}
    return output


def resource_templates() -> list[dict[str, Any]]:
    return [
        {
            "uriTemplate": "agentflow://runs/{runId}/artifacts/{artifactId}",
            "name": "Run artifact",
            "description": "Immutable artifact captured from a Run",
            "mimeType": "text/markdown",
        },
        {
            "uriTemplate": "agentflow://runs/{runId}/logs",
            "name": "Run worker logs",
            "description": "Complete worker log export for a Run",
            "mimeType": "text/plain",
        },
    ]


class Server:
    def __init__(self, invoker: Any) -> None:
        self.invoker = invoker
        self.operations = {op.name: op for op in public_operations()}

    def _tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for name in sorted(self.operations):
            op = self.operations[name]
            destructive = not op.read_only and (
                op.method == "DELETE" or "reject" in op.name or "cancel" in op.name
            )
            tools.append(
                {
                    "name": op.name,
                    "description": f"{op.description} ({op.method} {op.path})",
                    "inputSchema": tool_input_schema(op),
                    "annotations": {
                        "readOnlyHint": op.read_only,
                        "destructiveHint": destructive,
                        "idempotentHint": op.read_only or op.method in ("PUT", "DELETE"),
                    },
                }
            )
        return tools

    async def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        method = request.get("method") or ""
        if not isinstance(method, str):
            method = ""
        req_id = request.get("id")
        params = request.get("params")
        if method.startswith("notifications/"):
            return None
        if method == "initialize":
            return _rpc_result(
                req_id,
                {
                    "protocolVersion": _protocol_version(params),
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "HHCortex business operations. Mutating tools can start agents, change external "
                        "trackers, or alter saved definitions."
                    ),
                },
            )
        if method == "ping":
            return _rpc_result(req_id, {})
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": self._tools()})
        if method == "tools/call":
            try:
                result = await self.call_tool(params)
            except Exception as err:
                return _rpc_error(req_id, -32602, "invalid tool call", str(err))
            return _rpc_result(req_id, result)
        if method == "resources/list":
            return _rpc_result(req_id, {"resources": []})
        if method == "resources/templates/list":
            return _rpc_result(req_id, {"resourceTemplates": resource_templates()})
        if method == "resources/read":
            try:
                result = await self.read_resource(params)
            except Exception as err:
                return _rpc_error(req_id, -32602, "resource read failed", str(err))
            return _rpc_result(req_id, result)
        return _rpc_error(req_id, -32601, "method not found", method)

    async def call_tool(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise TypeError("invalid tool parameters")
        name = params.get("name")
        if not isinstance(name, str):
            name = ""
        op = self.operations.get(name)
        if op is None:
            raise ValueError(f'unknown tool "{name}"')
        args: dict[str, Any] = {}
        raw_arguments = params.get("arguments")
        if raw_arguments is not None:
            if not isinstance(raw_arguments, dict):
                return tool_error("arguments must be an object", 400)
            args = raw_arguments
        args = normalize_tool_arguments(op, args)
        try:
            validate_tool_input(op, args)
        except ValueError as err:
            return tool_error(str(err), 400)
        tool_input = ToolInput()
        if args:
            path = args.get("path")
            if path is not None:
                if not isinstance(path, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str) for key, value in path.items()
                ):
                    raise TypeError("path must be an object with string values")
                tool_input.path = path
            query = args.get("query")
            if query is not None:
                if not isinstance(query, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str) for key, value in query.items()
                ):
                    raise TypeError("query must be an object with string values")
                tool_input.query = query
            tool_input.body = args.get("body")
        try:
            result = await self.invoker.invoke(op, tool_input)
        except Exception as err:
            return tool_error(str(err), 0)
        return result_as_tool(result)

    async def read_resource(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise TypeError("invalid resource parameters")
        uri = params.get("uri")
        if not isinstance(uri, str):
            uri = ""
        parsed = urlparse(uri)
        if parsed.scheme != "agentflow" or parsed.netloc != "runs":
            raise ValueError("unsupported resource URI")
        path = parsed.path.strip("/")
        parts = path.split("/")
        tool_input = ToolInput(path={})
        if len(parts) == 2 and parts[1] == "logs":
            op = self.operations["runs_logs_download"]
            tool_input.path["id"] = parts[0]
        elif len(parts) == 3 and parts[1] == "artifacts":
            op = self.operations["runs_artifact_get"]
            tool_input.path["id"] = parts[0]
            tool_input.path["artifactId"] = parts[2]
        else:
            raise ValueError("unsupported resource URI")
        result = await self.invoker.invoke(op, tool_input)
        if result.status < 200 or result.status >= 300:
            raise RuntimeError(
                f"HHCortex API returned {result.status}: {result.body.decode('utf-8', errors='replace').strip()}"
            )
        mime = result.content_type.split(";")[0].strip()
        if mime == "":
            mime = "text/plain"
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": mime,
                    "text": result.body.decode("utf-8", errors="replace"),
                }
            ]
        }

    # --- HTTP -----------------------------------------------------------------

    def http_handler(self):
        """Return a raw ASGI handler for stateless Streamable HTTP MCP."""

        async def app(scope, receive, send) -> None:
            if scope["type"] != "http":
                return
            method = scope.get("method", "").upper()
            if method == "GET":
                await _send_response(
                    send,
                    405,
                    _dumps({"error": "stateless Streamable HTTP accepts JSON-RPC POST requests"}).encode() + b"\n",
                    {"allow": "POST, DELETE", "content-type": "application/json"},
                )
                return
            if method == "DELETE":
                await _send_response(send, 204, b"", {})
                return
            if method != "POST":
                await _send_response(send, 405, b"", {"allow": "POST, DELETE"})
                return
            raw = await _read_body(receive, MAX_BODY_BYTES)
            raw_headers = scope.get("headers", [])
            headers: dict[str, str] = {}
            for key, value in raw_headers:
                name = key.decode("latin-1") if isinstance(key, bytes) else str(key)
                text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
                if name.lower() == "accept" and name in headers:
                    headers[name] = headers[name] + "," + text
                else:
                    headers[name] = text
            try:
                request = json.loads(raw.decode("utf-8"), parse_int=JSONNumber, parse_float=JSONNumber)
            except (ValueError, UnicodeDecodeError) as err:
                payload = _rpc_error(None, -32700, "parse error", str(err))
                await _send_response(
                    send, 400, (_dumps(payload) + "\n").encode(), {"content-type": "application/json"}
                )
                return
            if not isinstance(request, dict):
                payload = _rpc_error(
                    None, -32700, "parse error", "json: cannot unmarshal into rpcRequest"
                )
                await _send_response(
                    send, 400, (_dumps(payload) + "\n").encode(), {"content-type": "application/json"}
                )
                return
            token = with_incoming_auth(headers)
            try:
                response = await self.handle(request)
            finally:
                reset_incoming_auth(token)
            if response is None:
                await _send_response(send, 202, b"", {})
                return
            await _send_response(
                send,
                200,
                (_dumps(response) + "\n").encode(),
                {
                    "content-type": "application/json",
                    "mcp-protocol-version": _protocol_version(request.get("params")),
                },
            )

        return app

    # --- stdio ----------------------------------------------------------------

    async def serve_stdio(
        self,
        stdin: TextIO | BinaryIO | None = None,
        stdout: TextIO | BinaryIO | None = None,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        stdin = stdin if stdin is not None else sys.stdin
        stdout = stdout if stdout is not None else sys.stdout
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def reader() -> None:
            # A daemon thread keeps a blocked stdin read from holding up
            # interpreter shutdown on cancellation.
            try:
                while True:
                    raw = stdin.readline(MAX_BODY_BYTES + 2)
                    if raw is None or raw == b"" or raw == "":
                        loop.call_soon_threadsafe(queue.put_nowait, ("eof", None))
                        return
                    if isinstance(raw, bytes):
                        if len(raw) > MAX_BODY_BYTES:
                            loop.call_soon_threadsafe(queue.put_nowait, ("toolong", None))
                            return
                        raw = raw.decode("utf-8", errors="replace")
                    loop.call_soon_threadsafe(queue.put_nowait, ("line", raw))
            except Exception as err:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, ("error", err))

        threading.Thread(target=reader, name="mcp-stdin", daemon=True).start()

        def write_line(line: str) -> None:
            try:
                stdout.write(line)
            except TypeError:
                stdout.write(line.encode("utf-8"))  # type: ignore[arg-type]
            stdout.flush()

        while True:
            if should_stop is not None and should_stop():
                raise asyncio.CancelledError()
            kind, value = await queue.get()
            if kind == "eof":
                return
            if kind == "toolong":
                raise ValueError("bufio.Scanner: token too long")
            if kind == "error":
                raise value
            text = value.strip()
            try:
                request = json.loads(text, parse_int=JSONNumber, parse_float=JSONNumber)
            except ValueError as err:
                write_line(_dumps(_rpc_error(None, -32700, "parse error", str(err))) + "\n")
                continue
            if not isinstance(request, dict):
                write_line(
                    _dumps(
                        _rpc_error(
                            None, -32700, "parse error", "json: cannot unmarshal into rpcRequest"
                        )
                    )
                    + "\n"
                )
                continue
            response = await self.handle(request)
            if response is not None:
                write_line(_dumps(response) + "\n")


async def serve_remote_stdio() -> None:
    server = Server(
        RemoteInvoker(
            base_url=os.environ.get("AGENTFLOW_API_URL", ""),
            username=os.environ.get("AGENTFLOW_API_USER", ""),
            password=os.environ.get("AGENTFLOW_API_PASS", ""),
            token=os.environ.get("AGENTFLOW_API_TOKEN", ""),
        )
    )
    try:
        await server.serve_stdio()
    finally:
        await close_shared_http_client()


# --- raw ASGI helpers -------------------------------------------------------


async def _read_body(receive, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunk = message.get("body", b"")
        if chunk:
            chunks.append(chunk)
            size += len(chunk)
        if not message.get("more_body", False) or size >= limit:
            break
    return b"".join(chunks)[:limit]


async def _send_response(send, status: int, body: bytes, headers: dict[str, str]) -> None:
    raw_headers = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in headers.items()]
    if body and "content-length" not in headers:
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": body})


# --- Streamable HTTP SSE tool responses -------------------------------------


def accepts_event_stream(headers) -> bool:
    """Report whether the client advertised Streamable HTTP SSE (q > 0)."""
    values = []
    if hasattr(headers, "getlist"):
        values = list(headers.getlist("accept"))
    else:
        lowered = {str(key).lower(): str(value) for key, value in headers.items()}
        if "accept" in lowered:
            values = [lowered["accept"]]
    for header in values:
        for entry in header.split(","):
            parts = [part.strip() for part in entry.split(";")]
            if not parts or parts[0].lower() != "text/event-stream":
                continue
            quality = None
            valid = True
            for param in parts[1:]:
                key, _, value = param.partition("=")
                if key.strip().lower() == "q":
                    try:
                        quality = float(value.strip())
                    except ValueError:
                        valid = False
                        break
            if not valid:
                continue
            if quality is None or 0 < quality <= 1:
                return True
    return False


async def write_tool_response(
    send,
    req_id: Any,
    call: Callable[[], Awaitable[bytes]],
    *,
    first_heartbeat: float = 1.0,
    heartbeat_interval: float = 15.0,
) -> None:
    """Keep slow tool calls alive, then send the tool result frame or JSON."""
    task = asyncio.create_task(call())
    try:
        done, _ = await asyncio.wait({task}, timeout=first_heartbeat)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if done:
        try:
            body = task.result()
        except Exception:
            await _send_response(send, 502, b"gateway unavailable\n", {"content-type": "text/plain; charset=utf-8"})
            return
        await _send_json_body(send, body)
        return

    # Slow call: switch to an SSE response and send comment heartbeats.
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/event-stream"),
                (b"cache-control", b"no-cache"),
                (b"x-accel-buffering", b"no"),
            ],
        }
    )
    try:
        await send({"type": "http.response.body", "body": b": awaiting tool result\n\n", "more_body": True})
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=heartbeat_interval)
            if task.done():
                break
            await send(
                {"type": "http.response.body", "body": b": awaiting tool result\n\n", "more_body": True}
            )
        try:
            body = task.result()
        except Exception:
            body = _dumps(
                {
                    "jsonrpc": "2.0",
                    "id": _plain_id(req_id),
                    "error": {"code": -32603, "message": "gateway unavailable"},
                }
            ).encode()
        frame = b"event: message\ndata: " + body + b"\n\n"
        await send({"type": "http.response.body", "body": frame, "more_body": False})
    except asyncio.CancelledError:
        task.cancel()
        raise


async def _send_json_body(send, body: bytes) -> None:
    if not body:
        await _send_response(send, 202, b"", {})
        return
    await _send_response(send, 200, body, {"content-type": "application/json"})


# Re-exported helpers used by tests and callers.
__all__ = [
    "InvokeResult",
    "LocalInvoker",
    "LocalRequest",
    "LocalResponse",
    "RemoteInvoker",
    "Server",
    "ToolInput",
    "accepts_event_stream",
    "asgi_local_handler",
    "build_path",
    "close_shared_http_client",
    "contract",
    "normalize_path",
    "normalize_tool_arguments",
    "path_parameter_names",
    "resource_templates",
    "result_as_tool",
    "serve_remote_stdio",
    "tool_error",
    "tool_input_schema",
    "validate_tool_input",
    "with_incoming_auth",
    "write_tool_response",
]