"""Shared HTTP helpers and compatible middleware.

Only the standard library, Starlette and FastAPI are imported at module import time.
Other HHCortex packages are imported lazily inside functions so a partially migrated
repository never breaks ``import hhcortex.httpapi``.
"""

from __future__ import annotations

import dataclasses
import enum
import gzip
import inspect
import ipaddress
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

DEFAULT_JSON_BODY_LIMIT = 2 << 20
BODY_TOO_LARGE_MESSAGE = "http: request body too large"
JSON_CONTENT_TYPE = "application/json; charset=utf-8"
TEXT_NOT_FOUND = b"404 page not found\n"

_LOGGER = logging.getLogger("hhcortex.httpapi")


class HTTPError(Exception):
    """Domain error carrying an exact HTTP status code and message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message


class _JSONDecodeFailure(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# Wire encoding


_JSON_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")


def _raw_json_number(value: Any) -> str | None:
    """Return the literal text of a JSON number, or None."""
    if type(value).__name__ != "JSONNumber":
        return None
    literal = getattr(value, "value", None)
    if not isinstance(literal, str):
        literal = getattr(value, "literal", None)
    if isinstance(literal, str) and _JSON_NUMBER_RE.match(literal):
        return literal
    return None


def _parse_json_number(value: Any) -> Any:
    literal = _raw_json_number(value)
    if literal is None:
        return None
    if any(ch in literal for ch in ".eE"):
        try:
            return float(literal)
        except ValueError:
            return 0
    try:
        return int(literal)
    except ValueError:
        return 0


class RawJSON:
    """Marks pre-encoded JSON bytes/str that must be emitted verbatim."""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        if isinstance(value, (bytes, bytearray)):
            self.value = bytes(value).decode("utf-8", errors="replace")
        else:
            self.value = str(value or "")


def _wire_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, RawJSON):
        return value
    number = _parse_json_number(value)
    if number is not None:
        return number
    if isinstance(value, dict):
        return {str(key): _wire_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_wire_value(item) for item in value]
    if isinstance(value, enum.Enum):
        return _wire_value(value.value)
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return _wire_value(to_wire())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _wire_value({field.name: getattr(value, field.name) for field in dataclasses.fields(value)})
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _escape_go_json(text: str) -> str:
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _encode_go_json(value: Any) -> str:
    if isinstance(value, RawJSON):
        return value.value
    literal = _raw_json_number(value)
    if literal is not None:
        return literal
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return _escape_go_json(json.dumps(value, ensure_ascii=False))
    if isinstance(value, dict):
        parts = [
            _escape_go_json(json.dumps(str(key), ensure_ascii=False)) + ":" + _encode_go_json(item)
            for key, item in value.items()
        ]
        return "{" + ",".join(parts) + "}"
    if isinstance(value, (list, tuple, set, frozenset)):
        return "[" + ",".join(_encode_go_json(item) for item in value) + "]"
    if isinstance(value, enum.Enum):
        return _encode_go_json(value.value)
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return _encode_go_json(to_wire())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _encode_go_json({field.name: getattr(value, field.name) for field in dataclasses.fields(value)})
    if isinstance(value, (bytes, bytearray)):
        return _encode_go_json(bytes(value).decode("utf-8", errors="replace"))
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def go_json_marshal(value: Any) -> str:
    """Compact JSON encoding that keeps UTF-8 and escapes HTML characters."""
    return _encode_go_json(value)


def json_response(payload: Any, status_code: int = 200, headers: dict[str, str] | None = None) -> Response:
    body = go_json_marshal(payload).encode("utf-8")
    raw_headers = {"content-type": JSON_CONTENT_TYPE}
    if headers:
        raw_headers.update({str(key): str(value) for key, value in headers.items()})
    return Response(content=body, status_code=int(status_code), headers=raw_headers)


def empty_response(status_code: int, headers: dict[str, str] | None = None) -> Response:
    raw_headers = {str(key): str(value) for key, value in (headers or {}).items()}
    return Response(content=b"", status_code=int(status_code), headers=raw_headers)


def not_found_text() -> Response:
    return Response(
        content=TEXT_NOT_FOUND,
        status_code=404,
        headers={"content-type": "text/plain; charset=utf-8"},
    )


def text_response(text: str, status_code: int = 200, content_type: str = "text/plain; charset=utf-8") -> Response:
    return Response(content=text.encode("utf-8"), status_code=int(status_code), headers={"content-type": content_type})


def go_html_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&#34;")
        .replace("'", "&#39;")
    )


def go_quote(value: str) -> str:
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\a":
            out.append("\\a")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\v":
            out.append("\\v")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\x{code:02x}")
        elif ch.isprintable():
            out.append(ch)
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    out.append('"')
    return "".join(out)


def clip_run_text(value: str, n: int) -> str:
    if n <= 0:
        return ""
    if len(value) <= n:
        return value
    clipped = value[:n]
    open_idx = clipped.rfind("[[knowledge:")
    if open_idx >= 0 and "]]" not in clipped[open_idx:]:
        clipped = clipped[:open_idx].rstrip(" \t")
    return clipped + "\u2026"


# ---------------------------------------------------------------------------
# Error rendering


def app_err_status(kind: Any) -> int:
    try:
        numeric = int(kind)
    except (TypeError, ValueError):
        numeric = 0
    return {2: 404, 3: 409, 4: 403, 5: 503, 6: 502}.get(numeric, 400)


def _walk_exception_chain(err: BaseException):
    seen: set[int] = set()
    stack: list[BaseException] = [err]
    while stack:
        current = stack.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if cause is not None:
            stack.append(cause)
        if context is not None:
            stack.append(context)


def _execution_disabled(item: BaseException) -> bool:
    if getattr(item, "execution_disabled", False):
        return True
    message = str(item)
    if message == "run execution is disabled on this instance":
        return True
    return "ExecutionDisabled" in type(item).__name__


def respond(err: BaseException | None = None) -> Response:
    """The single response entry point: None -> 200 {"ok": true}, else the error shape."""
    if err is None:
        return json_response({"ok": True})

    chain = list(_walk_exception_chain(err))
    for item in chain:
        if isinstance(item, HTTPError):
            return json_response({"error": item.message}, item.status)

    try:
        from hhcortex import apperr as _apperr
    except Exception:
        _apperr = None
    for item in chain:
        if _apperr is not None and isinstance(item, _apperr.AppError):
            body: dict[str, Any] = {"error": item.message}
            fields = getattr(item, "fields", None) or {}
            for key, value in fields.items():
                body[key] = value
            ordered = {key: body[key] for key in sorted(body)}
            return json_response(ordered, app_err_status(item.kind))
        if (
            _apperr is None
            and type(item).__name__ == "AppError"
            and hasattr(item, "kind")
            and hasattr(item, "message")
            and hasattr(item, "fields")
        ):
            body = {"error": item.message}
            for key, value in (getattr(item, "fields", None) or {}).items():
                body[key] = value
            ordered = {key: body[key] for key in sorted(body)}
            return json_response(ordered, app_err_status(item.kind))
    for item in chain:
        if _execution_disabled(item):
            return json_response({"error": str(item)}, 403)
    return json_response({"error": str(err)}, 400)


# ---------------------------------------------------------------------------
# Request body decoding


async def _read_body_limited(request: Request, limit: int) -> bytes:
    cached = request.scope.get("hhcortex_body") if hasattr(request, "scope") else None
    if cached is not None:
        if len(cached) > limit:
            raise HTTPError(400, BODY_TOO_LARGE_MESSAGE)
        request._body = cached  # type: ignore[attr-defined]
        return cached
    existing = getattr(request, "_body", None)
    if existing is not None:
        if len(existing) > limit:
            raise HTTPError(400, BODY_TOO_LARGE_MESSAGE)
        return existing
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            raise HTTPError(400, BODY_TOO_LARGE_MESSAGE)
        chunks.append(chunk)
    raw = b"".join(chunks)
    request._body = raw  # type: ignore[attr-defined]
    try:
        request.scope["hhcortex_body"] = raw
    except Exception:
        pass
    return raw


def _go_char(ch: str) -> str:
    if ch == "\n":
        return "'\\n'"
    if ch == "\r":
        return "'\\r'"
    if ch == "\t":
        return "'\\t'"
    if ch == "'":
        return "'\\''"
    if ch == "\\":
        return "'\\\\'"
    if ch.isprintable():
        return f"'{ch}'"
    return f"'\\x{ord(ch):02x}'"


def _go_json_error(text: str, exc: json.JSONDecodeError) -> str:
    stripped = text.lstrip(" \t\r\n")
    pos = exc.pos
    if exc.msg.startswith("Unterminated string") or pos >= len(stripped):
        return "unexpected EOF"
    ch = stripped[pos] if pos < len(stripped) else ""
    if exc.msg == "Expecting value":
        return f"invalid character {_go_char(ch)} looking for beginning of value"
    if exc.msg.startswith("Expecting property name"):
        return f"invalid character {_go_char(ch)} looking for beginning of object key string"
    if exc.msg.startswith("Expecting ':' delimiter"):
        return f"invalid character {_go_char(ch)} after object key"
    if exc.msg.startswith("Expecting ',' delimiter"):
        return f"invalid character {_go_char(ch)} after object key:value pair"
    return f"invalid character {_go_char(ch)} looking for beginning of value"


def _parse_json_value(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    stripped = text.lstrip(" \t\r\n")
    if stripped == "":
        raise _JSONDecodeFailure("EOF")

    def _reject_constant(token: str) -> Any:
        raise ValueError(token)

    decoder = json.JSONDecoder(parse_constant=_reject_constant)
    try:
        value, _end = decoder.raw_decode(stripped)
        return value
    except json.JSONDecodeError as exc:
        raise _JSONDecodeFailure(_go_json_error(text, exc)) from None
    except ValueError:
        first = stripped[0]
        raise _JSONDecodeFailure(f"invalid character {_go_char(first)} looking for beginning of value") from None


def _bind_target(data: Any, target: Any) -> Any:
    if target is None:
        return data
    from_wire = getattr(target, "from_wire", None)
    if callable(from_wire):
        try:
            return from_wire(data)
        except Exception as exc:
            message = str(exc)
            raise HTTPError(400, message) from None
    if callable(target):
        try:
            return target(data)
        except Exception as exc:
            raise HTTPError(400, str(exc)) from None
    return data


def parse_json(raw: bytes) -> Any:
    try:
        return _parse_json_value(raw)
    except _JSONDecodeFailure as exc:
        raise HTTPError(400, exc.message) from None


async def decode(request: Request, target: Any = None, limit: int = DEFAULT_JSON_BODY_LIMIT) -> Any:
    """Decode the request JSON body; raises HTTPError(400) with stable messages."""
    raw = await _read_body_limited(request, limit)
    data = parse_json(raw)
    return _bind_target(data, target)


async def decode_limit(request: Request, target: Any = None, limit: int = DEFAULT_JSON_BODY_LIMIT) -> Any:
    return await decode(request, target, limit)


async def decode_optional(request: Request, target: Any = None, limit: int = DEFAULT_JSON_BODY_LIMIT) -> Any:
    raw = await _read_body_limited(request, limit)
    if raw.strip() == b"":
        return None
    try:
        data = _parse_json_value(raw)
    except _JSONDecodeFailure as exc:
        raise HTTPError(400, exc.message) from None
    return _bind_target(data, target)


async def peek_json(request: Request, target: Any = None, limit: int = DEFAULT_JSON_BODY_LIMIT) -> Any:
    """Bound, parse and replay a request body (ports peekJSON)."""
    try:
        raw = await _read_body_limited(request, limit)
    except HTTPError as exc:
        if exc.message == BODY_TOO_LARGE_MESSAGE:
            raise HTTPError(413, BODY_TOO_LARGE_MESSAGE) from None
        raise HTTPError(400, "could not read request body") from None
    except Exception:
        raise HTTPError(400, "could not read request body") from None
    try:
        data = _parse_json_value(raw)
    except _JSONDecodeFailure as exc:
        raise HTTPError(400, exc.message) from None
    request._body = raw  # type: ignore[attr-defined]
    return _bind_target(data, target)


# ---------------------------------------------------------------------------
# Query / header helpers


def query(request: Request, name: str, default: str = "") -> str:
    values = request.query_params.getlist(name)
    if values:
        return values[0]
    return default


def header(request: Request, name: str, default: str = "") -> str:
    value = request.headers.get(name)
    return default if value is None else value


def is_loopback_addr(remote: str) -> bool:
    if not remote:
        return False
    host = remote
    if remote.startswith("["):
        end = remote.find("]")
        if end >= 0:
            host = remote[1:end]
    elif remote.count(":") == 1:
        host = remote.rsplit(":", 1)[0]
    elif remote.count(":") > 1:
        host = remote
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback


def scope_client_addr(scope: dict[str, Any]) -> str:
    client = scope.get("client")
    if not client:
        return ""
    host = client[0] if isinstance(client, (tuple, list)) else str(client)
    port = client[1] if isinstance(client, (tuple, list)) and len(client) > 1 else None
    if port is None:
        return str(host)
    return f"{host}:{port}"


# ---------------------------------------------------------------------------
# ASGI header helpers and middleware


def _header_get(headers: list[tuple[bytes, bytes]], name: str) -> str:
    target = name.lower().encode("latin-1")
    for key, value in headers:
        if key.lower() == target:
            return value.decode("latin-1")
    return ""


def _header_get_all(headers: list[tuple[bytes, bytes]], name: str) -> list[str]:
    target = name.lower().encode("latin-1")
    return [value.decode("latin-1") for key, value in headers if key.lower() == target]


def _header_set(headers: list[tuple[bytes, bytes]], name: str, value: str) -> None:
    lower = name.lower()
    encoded = value.encode("latin-1")
    found = False
    out: list[tuple[bytes, bytes]] = []
    for key, current in headers:
        if key.decode("latin-1").lower() == lower:
            if not found:
                out.append((key, encoded))
                found = True
            continue
        out.append((key, current))
    if not found:
        out.append((lower.encode("latin-1"), encoded))
    headers[:] = out


def _header_add(headers: list[tuple[bytes, bytes]], name: str, value: str) -> None:
    headers.append((name.lower().encode("latin-1"), value.encode("latin-1")))


def _header_del(headers: list[tuple[bytes, bytes]], name: str) -> None:
    lower = name.lower()
    headers[:] = [(key, value) for key, value in headers if key.decode("latin-1").lower() != lower]


def _header_exists(headers: list[tuple[bytes, bytes]], name: str) -> bool:
    lower = name.lower()
    return any(key.decode("latin-1").lower() == lower for key, _value in headers)


def _vary_tokens(headers: list[tuple[bytes, bytes]]) -> list[str]:
    tokens: list[str] = []
    for value in _header_get_all(headers, "vary"):
        for piece in value.split(","):
            piece = piece.strip()
            if piece and piece not in tokens:
                tokens.append(piece)
    return tokens


def _vary_set(headers: list[tuple[bytes, bytes]], tokens: list[str]) -> None:
    _header_del(headers, "vary")
    if tokens:
        _header_add(headers, "vary", ", ".join(tokens))


def knowledge_stream_path(path: str) -> bool:
    if not path.startswith("/api/knowledge/documents/"):
        return False
    return path.endswith(("/preview", "/download"))


def redact_agent_tool_path(path: str) -> str:
    prefix = "/internal/agent-tools/"
    if not path.startswith(prefix):
        return path
    rest = path[len(prefix):]
    _token, sep, suffix = rest.partition("/")
    redacted = "[redacted]" + (sep + suffix if sep else "")
    return prefix + redacted


def _seconds_to_duration(seconds: float) -> str:
    millis = int(seconds * 1000)
    if millis <= 0:
        return "0s"
    return f"{millis}ms"


class LoggingMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        start = time.monotonic()
        status = 500
        size = 0

        async def _send(message: dict[str, Any]) -> None:
            nonlocal status, size
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 500))
            elif message.get("type") == "http.response.body":
                size += len(message.get("body", b"") or b"")
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            elapsed = _seconds_to_duration(time.monotonic() - start)
            method = scope.get("method", "")
            path = redact_agent_tool_path(scope.get("path", ""))
            _LOGGER.info("[HTTP] %s %s -> %d (%d bytes, %s)", method, path, status, size, elapsed)


_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "strict-origin-when-cross-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}
_DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "worker-src 'self' blob:; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'; form-action 'self'; frame-src 'self' blob:"
)
_CHATBOT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; "
    "frame-ancestors 'self'; frame-src 'self' blob:; form-action 'self'"
)
_CHATBOT_PREVIEW_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: https: http:; font-src data: https:; connect-src 'none'; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'self'; form-action 'none'"
)


def _security_csp(path: str) -> tuple[str, str]:
    frame_options = "DENY"
    csp = _DEFAULT_CSP
    if path.startswith("/chatbot/"):
        frame_options = "SAMEORIGIN"
        csp = _CHATBOT_CSP
    if path == "/chatbot/preview.html":
        csp = _CHATBOT_PREVIEW_CSP
    if path.startswith(("/vscode-web/", "/extensions/")) or path == "/vscode.html":
        frame_options = "SAMEORIGIN"
        script_src = "'self' 'unsafe-eval' 'wasm-unsafe-eval' blob:"
        if path.startswith("/vscode-web/"):
            script_src += " 'unsafe-inline'"
        csp = (
            f"default-src 'self'; script-src {script_src}; style-src 'self' 'unsafe-inline'; "
            "worker-src 'self' blob:; child-src 'self' blob:; frame-src 'self' blob:; "
            "font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'self'; form-action 'self'"
        )
    return frame_options, csp


class SecurityHeadersMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        frame_options, csp = _security_csp(path)

        async def _send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                for name, value in _SECURITY_HEADERS.items():
                    if not _header_exists(headers, name):
                        _header_add(headers, name, value)
                if not _header_exists(headers, "x-frame-options"):
                    _header_add(headers, "x-frame-options", frame_options)
                if not _header_exists(headers, "content-security-policy"):
                    _header_add(headers, "content-security-policy", csp)
                if path == "/" or path.endswith(".html"):
                    if not _header_exists(headers, "cache-control"):
                        _header_add(headers, "cache-control", "no-store")
                elif path.endswith((".js", ".css")) and not _header_exists(headers, "cache-control"):
                    query_string = scope.get("query_string", b"").decode("latin-1")
                    cache = "public, max-age=31536000, immutable" if query_string else "no-cache"
                    _header_add(headers, "cache-control", cache)
                message = dict(message)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, _send)


class CorsMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        origin = _header_get(list(scope.get("headers", [])), "origin")
        if origin:
            request_host = _header_get(list(scope.get("headers", [])), "host")
            allowed = False
            try:
                parsed = urlsplit(origin)
                origin_host = parsed.netloc
                if parsed.scheme and parsed.hostname and "@" in origin_host:
                    origin_host = origin_host.rsplit("@", 1)[-1]
                allowed = parsed.scheme != "" and origin_host.casefold() == request_host.casefold()
            except ValueError:
                allowed = False
            if not allowed:
                response = json_response({"error": "cross-origin request denied"}, 403)
                await response(scope, receive, send)
                return
            if scope.get("method") == "OPTIONS":
                # CORS middleware aborts every OPTIONS request with 204 after attaching
                # CORS headers, before gzip/language run.
                response = empty_response(
                    204,
                    {
                        "vary": "Origin",
                        "access-control-allow-origin": origin,
                        "access-control-allow-headers": "Content-Type",
                        "access-control-allow-methods": "GET,PUT,POST,PATCH,DELETE,OPTIONS",
                    },
                )
                await response(scope, receive, send)
                return

            async def _send(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    headers = list(message.get("headers", []))
                    if not _header_exists(headers, "access-control-allow-origin"):
                        _header_add(headers, "access-control-allow-origin", origin)
                    if not _header_exists(headers, "access-control-allow-headers"):
                        _header_add(headers, "access-control-allow-headers", "Content-Type")
                    if not _header_exists(headers, "access-control-allow-methods"):
                        _header_add(
                            headers, "access-control-allow-methods", "GET,PUT,POST,PATCH,DELETE,OPTIONS"
                        )
                    if _header_get(headers, "content-encoding").casefold() != "gzip":
                        tokens = _vary_tokens(headers)
                        if "Origin" not in tokens:
                            tokens.insert(0, "Origin")
                            _vary_set(headers, tokens)
                    message = dict(message)
                    message["headers"] = headers
                await send(message)

            await self.app(scope, receive, _send)
            return
        if scope.get("method") == "OPTIONS":
            response = empty_response(204)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class GzipMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request_headers = list(scope.get("headers", []))
        path = scope.get("path", "")
        method = scope.get("method", "")
        accept_encoding = _header_get(request_headers, "accept-encoding")
        upgrade = _header_get(request_headers, "upgrade")
        accept = _header_get(request_headers, "accept")
        if (
            method == "HEAD"
            or upgrade.casefold() == "websocket"
            or "gzip" not in accept_encoding
            or "/stream" in path
            or path.startswith("/api/otel/")
            or "text/event-stream" in accept
            or knowledge_stream_path(path)
        ):
            await self.app(scope, receive, send)
            return

        started = False
        compress = False
        plain_start_sent = False
        start_message: dict[str, Any] | None = None
        body_chunks: list[bytes] = []

        async def _send(message: dict[str, Any]) -> None:
            nonlocal started, compress, plain_start_sent, start_message
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                started = True
                headers = list(message.get("headers", []))
                existing_encoding = _header_get(headers, "content-encoding")
                if existing_encoding and existing_encoding.casefold() != "gzip":
                    compress = False
                else:
                    compress = True
                    _header_set(headers, "content-encoding", "gzip")
                tokens = _vary_tokens(headers)
                keep = [token for token in tokens if token in ("Accept-Language", "Cookie", "X-HHCortex-Language")]
                _vary_set(headers, ["Accept-Encoding", *keep])
                if compress:
                    _header_del(headers, "content-length")
                message = dict(message)
                message["headers"] = headers
                start_message = message
                if not compress:
                    plain_start_sent = True
                    await send(message)
                return
            if msg_type == "http.response.body":
                body = message.get("body", b"") or b""
                if compress:
                    body_chunks.append(body)
                    if message.get("more_body", False):
                        return
                    payload = gzip.compress(b"".join(body_chunks), mtime=0)
                    final_start = dict(start_message or {"type": "http.response.start", "status": 200, "headers": []})
                    final_headers = list(final_start.get("headers", []))
                    _header_del(final_headers, "content-length")
                    final_start["headers"] = final_headers
                    await send(final_start)
                    await send({"type": "http.response.body", "body": payload, "more_body": False})
                    return
                await send(message)
                return
            await send(message)

        await self.app(scope, receive, _send)


def maybe_await(value: Any) -> Any:
    """Return an awaitable wrapper-friendly result for possibly async repo methods."""
    return value


async def await_maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value
