"""Minimal Streamable HTTP MCP client.

Sends JSON-RPC 2.0 requests to an MCP
gateway, negotiates the protocol version and session id, parses JSON or SSE
responses and re-handshakes once when a session id is forgotten (HTTP 404).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import (
    INIT_MESSAGE,
    NOT_TOOL_LIST_MESSAGE,
    REDIRECT_LIMIT_MESSAGE,
    AddressNotAllowedError,
    CrossOriginRedirectError,
    DecodeError,
    ErrAddressNotAllowed,
    ErrCrossOriginRedirect,
    ErrInit,
    ErrNotToolList,
    HTTPError,
    InitError,
    MCPError,
    NotToolListError,
    RedirectLimitError,
    RequestError,
    ResponseError,
    RPCError,
    ToolError,
    redact_http_error_body,
    wrap_error,
)
from .transport import new_guarded_transport

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REDIRECTS = 5
DEFAULT_TIMEOUT = 60.0
MAX_ERROR_BODY_BYTES = 8 * 1024
MAX_SCANNER_TOKEN = 4 * 1024 * 1024
PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class _JSONShapeError(ValueError):
    """JSON decoded but it does not have the target object shape."""


def _reject_json_constant(value: str) -> Any:
    raise _JSONShapeError(f"invalid character {value!r} looking for beginning of value")


def go_json_dumps(value: Any) -> str:
    """Serialize compact JSON with UTF-8 kept and HTML escaped."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _go_json_bytes(value: Any) -> bytes:
    return go_json_dumps(value).encode("utf-8")


def _loads_json(raw: bytes | str) -> Any:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes | bytearray) else raw
    return json.loads(text, parse_constant=_reject_json_constant)


def _header_get(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name, "")
        if value is not None and str(value) != "":
            return str(value)
    if isinstance(headers, Mapping):
        target = name.lower()
        for key, value in headers.items():
            if str(key).lower() == target:
                return "" if value is None else str(value)
    return ""


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _is_go_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _error_detail(err: BaseException) -> str:
    detail = str(err)
    if isinstance(err, TimeoutError) and detail == "":
        return "context deadline exceeded"
    if detail == "":
        return type(err).__name__
    return detail


@dataclass
class _RPCErrorObject:
    code: int = 0
    message: str = ""


@dataclass
class _RPCResponse:
    jsonrpc: str = ""
    id: int = 0
    result: bytes = b""
    has_result: bool = False
    error: _RPCErrorObject | None = None


def _decode_rpc_response(raw: bytes | str) -> _RPCResponse:
    """Decode a JSON-RPC envelope, rejecting field type mismatches."""
    parsed = _loads_json(raw)
    if parsed is None:
        return _RPCResponse()
    if not isinstance(parsed, dict):
        raise _JSONShapeError(f"json: cannot unmarshal {_json_type_name(parsed)} into rpcResponse")
    response = _RPCResponse()
    jsonrpc = parsed.get("jsonrpc")
    if jsonrpc is not None:
        if not isinstance(jsonrpc, str):
            raise _JSONShapeError("json: cannot unmarshal value into rpcResponse.jsonrpc")
        response.jsonrpc = jsonrpc
    req_id = parsed.get("id")
    if req_id is not None:
        if not _is_go_int(req_id):
            raise _JSONShapeError("json: cannot unmarshal value into rpcResponse.id")
        response.id = req_id
    if "result" in parsed:
        response.has_result = True
        response.result = _go_json_bytes(parsed["result"])
    error_value = parsed.get("error")
    if error_value is not None:
        if not isinstance(error_value, dict):
            raise _JSONShapeError("json: cannot unmarshal value into rpcResponse.error")
        code = error_value.get("code")
        message = error_value.get("message")
        if code is not None and not _is_go_int(code):
            raise _JSONShapeError("json: cannot unmarshal value into rpcResponse.error.code")
        if message is not None and not isinstance(message, str):
            raise _JSONShapeError("json: cannot unmarshal value into rpcResponse.error.message")
        response.error = _RPCErrorObject(
            code=0 if code is None else code,
            message="" if message is None else message,
        )
    return response


def _marshal_rpc_response(response: _RPCResponse) -> bytes:
    parts = [
        b'{"jsonrpc":',
        _go_json_bytes(response.jsonrpc),
        b',"id":',
        str(response.id).encode("ascii"),
    ]
    if response.has_result:
        parts.extend((b',"result":', response.result))
    if response.error is not None:
        parts.extend(
            (
                b',"error":',
                _go_json_bytes({"code": response.error.code, "message": response.error.message}),
            )
        )
    parts.append(b"}")
    return b"".join(parts)


@dataclass
class Tool:
    """Remote MCP tool descriptor; raw JSON fields are preserved as bytes."""

    name: str = ""
    description: str = ""
    input_schema: bytes = b""
    output_schema: bytes = b""
    annotations: bytes = b""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.description:
            out["description"] = self.description
        for key, raw in (
            ("inputSchema", self.input_schema),
            ("outputSchema", self.output_schema),
            ("annotations", self.annotations),
        ):
            if not raw:
                continue
            try:
                out[key] = _loads_json(raw)
            except ValueError:
                out[key] = raw.decode("utf-8", errors="replace")
        return out


def _parse_tool(value: Any) -> Tool:
    if value is None:
        return Tool()
    if not isinstance(value, dict):
        raise _JSONShapeError(f"json: cannot unmarshal {_json_type_name(value)} into Go value of type mcpclient.Tool")
    tool = Tool()
    name = value.get("name")
    if name is not None:
        if not isinstance(name, str):
            raise _JSONShapeError("json: cannot unmarshal value into Go struct field Tool.name of type string")
        tool.name = name
    description = value.get("description")
    if description is not None:
        if not isinstance(description, str):
            raise _JSONShapeError("json: cannot unmarshal value into Go struct field Tool.description of type string")
        tool.description = description
    if "inputSchema" in value:
        tool.input_schema = _go_json_bytes(value["inputSchema"])
    if "outputSchema" in value:
        tool.output_schema = _go_json_bytes(value["outputSchema"])
    if "annotations" in value:
        tool.annotations = _go_json_bytes(value["annotations"])
    return tool


def _parse_tool_list(value: Any) -> list[Tool]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _JSONShapeError(f"json: cannot unmarshal {_json_type_name(value)} into Go value of type []mcpclient.Tool")
    return [_parse_tool(item) for item in value]


def _parse_tools_result(raw: bytes | None) -> list[Tool]:
    if raw is None or len(raw) == 0:
        raise _JSONShapeError("unexpected end of JSON input")
    parsed = _loads_json(raw)
    if parsed is None:
        return []
    if not isinstance(parsed, dict):
        raise _JSONShapeError(
            f"json: cannot unmarshal {_json_type_name(parsed)} into Go value of type mcpclient.toolsResult"
        )
    return _parse_tool_list(parsed.get("tools"))


def _parse_tool_call_result(raw: bytes) -> tuple[list[tuple[str, str]], bytes, bool] | None:
    """Return (content blocks, structuredContent bytes, isError), or None on mismatch."""
    try:
        parsed = _loads_json(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if parsed is None:
        return [], b"", False
    if not isinstance(parsed, dict):
        return None
    blocks: list[tuple[str, str]] = []
    content = parsed.get("content")
    if content is not None:
        if not isinstance(content, list):
            return None
        for item in content:
            if item is None:
                item = {}
            if not isinstance(item, dict):
                return None
            block_type = item.get("type")
            block_text = item.get("text")
            if block_type is None:
                block_type = ""
            elif not isinstance(block_type, str):
                return None
            if block_text is None:
                block_text = ""
            elif not isinstance(block_text, str):
                return None
            blocks.append((block_type, block_text))
    is_error_value = parsed.get("isError")
    if is_error_value is None:
        is_error = False
    elif isinstance(is_error_value, bool):
        is_error = is_error_value
    else:
        return None
    structured = b""
    if "structuredContent" in parsed and parsed["structuredContent"] is not None:
        candidate = _go_json_bytes(parsed["structuredContent"]).strip()
        if candidate != b"null":
            structured = candidate
    return blocks, structured, is_error


def normalize_endpoint_url(raw: str) -> str:
    """Trim a trailing slash on the path only; query parameters stay intact."""
    raw = (raw or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.rstrip("/")
    hostport = parts.netloc.rsplit("@", 1)[-1]
    if parts.scheme == "" or hostport == "":
        return raw.rstrip("/")
    path = parts.path.rstrip("/")
    result = f"{parts.scheme}://{hostport}{path}"
    if parts.query:
        result += "?" + parts.query
    elif raw.split("#", 1)[0].endswith("?"):
        result += "?"
    return result


def clone_headers(headers: Mapping[str, str] | None) -> dict[str, str] | None:
    if headers is None:
        return None
    return dict(headers)


def _split_lines(text: str) -> Iterable[str]:
    if text == "":
        return
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        yield line.removesuffix("\r")


def _iter_lines(body: Any) -> Iterable[str]:
    if body is None:
        return
    if isinstance(body, bytes | bytearray):
        yield from _split_lines(bytes(body).decode("utf-8", errors="replace"))
        return
    if isinstance(body, str):
        yield from _split_lines(body)
        return
    reader = getattr(body, "read", None)
    if callable(reader):
        data = reader()
        if isinstance(data, bytes | bytearray):
            data = bytes(data).decode("utf-8", errors="replace")
        if isinstance(data, str):
            yield from _split_lines(data)
            return
    if isinstance(body, Iterable):
        buffer = ""
        for item in body:
            chunk = bytes(item).decode("utf-8", errors="replace") if isinstance(item, bytes | bytearray) else str(item)
            buffer += chunk
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                yield line.removesuffix("\r")
        if buffer:
            yield buffer.removesuffix("\r")


def _response_body(resp: Any) -> bytes:
    content = getattr(resp, "content", None)
    if isinstance(content, bytes | bytearray):
        return bytes(content)
    if isinstance(content, str):
        return content.encode("utf-8")
    reader = getattr(resp, "read", None)
    if callable(reader):
        data = reader()
        if isinstance(data, bytes | bytearray):
            return bytes(data)
        if isinstance(data, str):
            return data.encode("utf-8")
    body = getattr(resp, "body", None)
    if isinstance(body, bytes | bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    body_reader = getattr(body, "read", None)
    if callable(body_reader):
        data = body_reader()
        if isinstance(data, bytes | bytearray):
            return bytes(data)
        if isinstance(data, str):
            return data.encode("utf-8")
    return b""


def _same_origin(new_url: str, origin_url: str) -> bool:
    try:
        target = urlsplit(new_url)
        origin = urlsplit(origin_url)
    except ValueError:
        return False
    target_host = target.netloc.rsplit("@", 1)[-1]
    origin_host = origin.netloc.rsplit("@", 1)[-1]
    return target.scheme.lower() == origin.scheme.lower() and target_host.lower() == origin_host.lower()


async def _with_timeout(coro: Any, timeout: float | None) -> Any:
    if timeout is None or timeout <= 0:
        return await coro
    async with asyncio.timeout(timeout):
        return await coro


class Client:
    """Minimal Streamable HTTP MCP client."""

    def __init__(self, url: str, headers: Mapping[str, str] | None = None) -> None:
        self._url = normalize_endpoint_url(url)
        self._headers: dict[str, str] | None = None if headers is None else {str(k): str(v) for k, v in headers.items()}
        self._timeout = DEFAULT_TIMEOUT
        self._transport: Any = None
        self._http: httpx.AsyncClient | None = None
        self._mu = asyncio.Lock()
        self._init_mu = asyncio.Lock()
        self._next_id = 0
        self._init = False
        self._session_id = ""
        self._session_gen = 0

    # --- configuration / headers -------------------------------------------

    @property
    def init(self) -> bool:
        return self._init

    @init.setter
    def init(self, value: bool) -> None:
        self._init = bool(value)

    @property
    def url(self) -> str:
        return self._url

    @property
    def timeout(self) -> float:
        return self._timeout

    @property
    def transport(self) -> Any:
        return self._get_transport()

    def set_headers(self, headers: Mapping[str, str] | None) -> None:
        if self is None:
            return
        self._headers = None if headers is None else {str(k): str(v) for k, v in headers.items()}

    def header(self, key: str) -> str:
        if self is None:
            return ""
        headers = self._headers or {}
        target = key.casefold()
        for name, value in headers.items():
            if name.casefold() == target:
                return value
        return ""

    def header_snapshot(self) -> dict[str, str] | None:
        if self is None:
            return None
        return clone_headers(self._headers)

    def with_transport(self, transport: Any) -> Client:
        if self is not None and transport is not None:
            self._transport = transport
            self._http = None
        return self

    def with_timeout(self, timeout: float) -> Client:
        if self is not None and timeout is not None and timeout > 0:
            self._timeout = float(timeout)
        return self

    def clone(self, timeout: float = 0.0) -> Client | None:
        if self is None:
            return None
        cloned = Client(self._url, clone_headers(self.header_snapshot()))
        cloned.with_transport(self._get_transport())
        cloned.with_timeout(timeout)
        return cloned

    def _get_transport(self) -> Any:
        if self._transport is None:
            self._transport = new_guarded_transport()
        return self._transport

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                transport=self._get_transport(),
                timeout=None,
                trust_env=False,
                follow_redirects=False,
            )
        return self._http

    async def close(self) -> None:
        if self is None:
            return
        http = self._http
        self._http = None
        if http is not None and not http.is_closed:
            await http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    # --- tools / calls ------------------------------------------------------

    async def call_tool(self, name: str, args: Mapping[str, Any] | None = None) -> str:
        return await self.call_tool_context(name, args)

    async def call_tool_context(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> str:
        async def run() -> str:
            text, structured = await self._call_tool_structured(name, args)
            if text.strip() == "" and structured and structured != b"null":
                return structured.decode("utf-8", errors="replace").strip()
            return text

        return await _with_timeout(run(), timeout)

    async def call_tool_structured(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
    ) -> tuple[str, bytes]:
        return await self.call_tool_structured_context(name, args)

    async def call_tool_structured_context(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[str, bytes]:
        return await _with_timeout(self._call_tool_structured(name, args), timeout)

    async def _call_tool_structured(
        self,
        name: str,
        args: Mapping[str, Any] | None,
    ) -> tuple[str, bytes]:
        params = {"name": name, "arguments": None if args is None else dict(args)}
        raw = await self._call_rpc("tools/call", params, f"tool {name}")
        parsed = _parse_tool_call_result(raw)
        if parsed is None:
            return raw.decode("utf-8", errors="replace").strip(), b""
        blocks, structured, is_error = parsed
        if is_error:
            if blocks and blocks[0][1].strip() != "":
                raise ToolError(f"mcp tool {name}: {blocks[0][1]}")
            raise ToolError(f"mcp tool {name} returned isError")
        text_blocks = [text for block_type, text in blocks if block_type == "text" and text != ""]
        return "\n".join(text_blocks), structured

    async def list_tools(self) -> list[Tool]:
        return await self.list_tools_context()

    async def list_tools_context(self, timeout: float | None = None) -> list[Tool]:
        async def run() -> list[Tool]:
            raw = await self._call_rpc("tools/list", {}, "tools/list")
            try:
                return _parse_tools_result(raw)
            except (ValueError, TypeError) as err:
                wrapped = wrap_error(DecodeError, err, f"mcp tools/list result: {err}")
                raise wrapped from err

        return await _with_timeout(run(), timeout)

    async def verify_tools_context(self, timeout: float | None = None) -> list[Tool]:
        async def run() -> list[Tool]:
            response, request_id = await self._call_rpc_envelope("tools/list", {}, "tools/list")
            valid = response.jsonrpc == "2.0" and response.id == request_id and response.has_result
            tools_value: Any = None
            if valid:
                try:
                    parsed = _loads_json(response.result)
                except (ValueError, UnicodeDecodeError):
                    valid = False
                else:
                    if parsed is None or not isinstance(parsed, dict) or parsed.get("tools") is None:
                        valid = False
                    else:
                        tools_value = parsed["tools"]
                        if not _go_json_bytes(tools_value).lstrip().startswith(b"["):
                            valid = False
            if not valid:
                raise NotToolListError()
            try:
                return _parse_tool_list(tools_value)
            except (ValueError, TypeError) as err:
                wrapped = wrap_error(NotToolListError, err, f"{NOT_TOOL_LIST_MESSAGE}: {err}")
                raise wrapped from err

        return await _with_timeout(run(), timeout)

    # --- JSON-RPC -----------------------------------------------------------------

    async def _call_rpc(self, method: str, params: Any, label: str) -> bytes:
        response, _ = await self._call_rpc_envelope(method, params, label)
        return response.result

    async def _call_rpc_envelope(
        self,
        method: str,
        params: Any,
        label: str,
    ) -> tuple[_RPCResponse, int]:
        for attempt in range(2):
            try:
                await self._ensure_init()
            except Exception as err:
                wrapped = wrap_error(InitError, err, f"{INIT_MESSAGE}: {_error_detail(err)}")
                raise wrapped from err
            session, generation = await self._snapshot_session()
            try:
                raw, request_id = await self._do_rpc(method, params, session)
            except HTTPError as err:
                if attempt == 0 and err.status_code == 404 and session != "":
                    await self._reset_session_if(session, generation)
                    continue
                raise
            try:
                response = _decode_rpc_response(raw)
            except (ValueError, UnicodeDecodeError) as err:
                body = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes | bytearray) else str(raw)
                wrapped = wrap_error(DecodeError, err, f"mcp decode {label}: {err} (body: {body})")
                raise wrapped from err
            if response.error is not None:
                raise RPCError(
                    code=response.error.code,
                    message=response.error.message,
                    label=label,
                )
            return response, request_id
        raise MCPError(f"mcp {label}: session retry exhausted")

    async def _do_rpc(self, method: str, params: Any, session: str) -> tuple[bytes, int]:
        request_id = await self._next_request_id()
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        body = _go_json_bytes(payload)
        headers = self._build_headers(session)
        try:
            resp = await self._send_post(body, headers)
        except HTTPError:
            raise
        except Exception as err:
            wrapped = wrap_error(RequestError, err, f"mcp request {method}: {_error_detail(err)}")
            raise wrapped from err
        status = resp.status_code
        if status < 200 or status >= 300:
            try:
                raw_error = _response_body(resp)[:MAX_ERROR_BODY_BYTES]
            except Exception:
                raw_error = b""
            raise HTTPError(
                status_code=status,
                www_authenticate=_header_get(resp.headers, "WWW-Authenticate"),
                retry_after=_header_get(resp.headers, "Retry-After"),
                body=raw_error.decode("utf-8", errors="replace").strip(),
            )
        try:
            raw = self.read_response(resp)
        except Exception as err:
            wrapped = wrap_error(ResponseError, err, f"mcp response {method}: {err}")
            raise wrapped from err
        # A JSON body shaped like {"error": "..."} with neither result nor id is a
        # gateway-level error, not a JSON-RPC envelope.
        try:
            gateway = _loads_json(raw)
        except (ValueError, UnicodeDecodeError):
            gateway = None
        if isinstance(gateway, dict):
            gateway_error = gateway.get("error")
            if (
                isinstance(gateway_error, str)
                and gateway_error != ""
                and "result" not in gateway
                and "id" not in gateway
            ):
                raise MCPError(f"mcp gateway error: {gateway_error}")
        return raw, request_id

    async def _next_request_id(self) -> int:
        async with self._mu:
            self._next_id += 1
            return self._next_id

    def current_session(self) -> str:
        if self is None:
            return ""
        return self._session_id

    @property
    def session_id(self) -> str:
        return self.current_session()

    async def _snapshot_session(self) -> tuple[str, int]:
        async with self._mu:
            return self._session_id, self._session_gen

    async def _reset_session_if(self, session: str, generation: int) -> bool:
        async with self._mu:
            if session == "" or self._session_id != session or self._session_gen != generation:
                return False
            self._session_id = ""
            self._init = False
            self._session_gen += 1
            return True

    def _build_headers(self, session: str) -> httpx.Headers:
        headers = httpx.Headers()
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json, text/event-stream"
        for key, value in (self._headers or {}).items():
            headers[key] = value
        if session != "":
            headers["Mcp-Session-Id"] = session
        return headers

    async def _send_post(self, body: bytes, headers: httpx.Headers) -> httpx.Response:
        http = self._get_http()
        url = self._url
        method = "POST"
        content: bytes | None = body
        current_headers = headers
        redirects = 0
        async with asyncio.timeout(self._timeout):
            while True:
                request = http.build_request(
                    method,
                    url,
                    headers=current_headers,
                    content=content,
                    timeout=None,
                )
                try:
                    resp = await http.send(request, follow_redirects=False)
                except Exception as err:
                    wrapped = wrap_error(RequestError, err, f'Post "{url}": {_error_detail(err)}')
                    raise wrapped from err
                location = _header_get(resp.headers, "Location")
                if resp.status_code in REDIRECT_STATUSES and location != "":
                    await resp.aclose()
                    new_url = urljoin(url, location)
                    via_len = redirects + 1
                    if via_len > MAX_REDIRECTS:
                        limit_err = RedirectLimitError(REDIRECT_LIMIT_MESSAGE % MAX_REDIRECTS)
                        wrapped = wrap_error(RequestError, limit_err, f'Post "{new_url}": {limit_err}')
                        raise wrapped from limit_err
                    if not _same_origin(new_url, self._url):
                        redirect_err = CrossOriginRedirectError()
                        wrapped = wrap_error(RequestError, redirect_err, f'Post "{new_url}": {redirect_err}')
                        raise wrapped from redirect_err
                    redirects = via_len
                    if resp.status_code in (301, 302, 303) and method not in ("GET", "HEAD"):
                        method = "GET"
                        content = None
                    url = new_url
                    continue
                return resp

    async def _ensure_init(self) -> None:
        if self._init:
            return
        async with self._init_mu:
            if self._init:
                return
            latest_session = ""
            for index, version in enumerate(PROTOCOL_VERSIONS):
                request_id = await self._next_request_id()
                payload = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": version,
                        "capabilities": {},
                        "clientInfo": {"name": "agentflow", "version": "1.0.0"},
                    },
                }
                body = _go_json_bytes(payload)
                headers = self._build_headers("")
                resp = await self._send_post(body, headers)
                # Authentication failures must reach the caller so an OAuth connector
                # can refresh and retry; other initialize failures stay non-fatal.
                if resp.status_code in (401, 403):
                    try:
                        raw_auth_error = _response_body(resp)[:MAX_ERROR_BODY_BYTES]
                    except Exception:
                        raw_auth_error = b""
                    raise HTTPError(
                        status_code=resp.status_code,
                        www_authenticate=_header_get(resp.headers, "WWW-Authenticate"),
                        retry_after=_header_get(resp.headers, "Retry-After"),
                        body=raw_auth_error.decode("utf-8", errors="replace").strip(),
                    )
                session_header = _header_get(resp.headers, "Mcp-Session-Id").strip()
                if session_header != "":
                    latest_session = session_header
                status_code = resp.status_code
                try:
                    raw = self.read_response(resp)
                except Exception:
                    break
                has_rpc_error = False
                try:
                    envelope = _decode_rpc_response(raw)
                except (ValueError, UnicodeDecodeError):
                    envelope = None
                if envelope is not None and envelope.error is not None:
                    has_rpc_error = True
                # If the server rejected 2025-06-18 (HTTP 400 or JSON-RPC error),
                # fall back once to 2024-11-05.
                if index == 0 and (status_code == 400 or has_rpc_error):
                    continue
                break
            async with self._mu:
                if latest_session != "":
                    self._session_id = latest_session
                    self._session_gen += 1
                self._next_id += 1
                session = self._session_id
                self._init = True
            notif_body = _go_json_bytes({"jsonrpc": "2.0", "id": 0, "method": "notifications/initialized"})
            notif_headers = self._build_headers(session)
            with contextlib.suppress(Exception):
                notif_resp = await self._send_post(notif_body, notif_headers)
                await notif_resp.aclose()

    # --- response / SSE parsing -------------------------------------------

    def read_response(self, resp: Any) -> bytes:
        content_type = _header_get(getattr(resp, "headers", None), "Content-Type")
        if "text/event-stream" in content_type:
            body = _response_body(resp)
            if len(body) > MAX_RESPONSE_BYTES:
                body = body[:MAX_RESPONSE_BYTES]
            return self.read_sse(body)
        raw = _response_body(resp)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ResponseError(f"mcp response exceeds {MAX_RESPONSE_BYTES} bytes")
        return raw

    def read_sse(self, body: Any) -> bytes:
        data_lines: list[str] = []
        for line in _iter_lines(body):
            if len(line.encode("utf-8")) > MAX_SCANNER_TOKEN:
                raise ResponseError("SSE read error: bufio.Scanner: token too long")
            if line == "":
                if data_lines:
                    data = "\n".join(data_lines)
                    data_lines = []
                    try:
                        response = _decode_rpc_response(data)
                    except (ValueError, UnicodeDecodeError):
                        response = None
                    if response is not None and response.id > 0 and (response.has_result or response.error is not None):
                        return _marshal_rpc_response(response)
                continue
            if line.startswith("data: "):
                data_lines.append(line[len("data: ") :])
        if data_lines:
            return "\n".join(data_lines).encode("utf-8")
        raise ResponseError("no data in SSE stream")

    # Compatibility aliases matching the public surface names mentioned in the task.
    call = call_tool
    Call = call_tool
    CallTool = call_tool
    CallToolContext = call_tool_context
    CallToolStructured = call_tool_structured
    CallToolStructuredContext = call_tool_structured_context
    ListTools = list_tools
    ListToolsContext = list_tools_context
    VerifyToolsContext = verify_tools_context
    CurrentSession = current_session
    ReadResponse = read_response
    ReadSSE = read_sse
    SetHeaders = set_headers
    Header = header
    HeaderSnapshot = header_snapshot
    Clone = clone
    WithTimeout = with_timeout
    WithTransport = with_transport
    Close = close


def new_client(url: str, headers: Mapping[str, str] | None = None) -> Client:
    """Create a client for an MCP gateway endpoint."""
    return Client(url, headers)


__all__ = [
    "DEFAULT_TIMEOUT",
    "MAX_ERROR_BODY_BYTES",
    "MAX_REDIRECTS",
    "MAX_RESPONSE_BYTES",
    "MAX_SCANNER_TOKEN",
    "PROTOCOL_VERSIONS",
    "AddressNotAllowedError",
    "Client",
    "CrossOriginRedirectError",
    "DecodeError",
    "ErrAddressNotAllowed",
    "ErrCrossOriginRedirect",
    "ErrInit",
    "ErrNotToolList",
    "HTTPError",
    "InitError",
    "MCPError",
    "NotToolListError",
    "RPCError",
    "RedirectLimitError",
    "RequestError",
    "ResponseError",
    "Tool",
    "ToolError",
    "clone_headers",
    "go_json_dumps",
    "new_client",
    "normalize_endpoint_url",
    "redact_http_error_body",
    "wrap_error",
]
