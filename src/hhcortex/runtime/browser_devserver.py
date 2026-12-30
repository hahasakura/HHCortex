"""Dev server HTTP preview proxy through the run browser's network namespace."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.models import BrowserHTTPResponse, BrowserState

from .browser_cdp import ctx_cancelled, ctx_error, maybe_await, wait_ctx

DEV_SERVER_BODY_LIMIT = 12 << 20
DEV_SERVER_ENDPOINT_TTL = 15.0
DEV_SERVER_CLIENT_IDLE = 600.0

logger = logging.getLogger(__name__)

DEV_SERVER_HOP = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

DEV_SERVER_PIPE_SCRIPT = (
    r'const net=require("net");const port=+process.argv[1];const hosts=["127.0.0.1","::1"];const codes=[];'
    r'(function go(){const s=net.connect({port,host:hosts.shift()});let up=false;'
    r's.once("connect",()=>{up=true;process.stdout.write("\x01");process.stdin.pipe(s);s.on("data",d=>process.stdout.write(d));s.on("close",()=>process.stdout.write("",()=>process.exit(0)));});'
    r's.on("error",e=>{if(up)return;codes.push(String(e.code||e));if(hosts.length)return go();process.stderr.write(codes.join(","));process.exit(2);});})();'
)


class DevServerUnreachableError(RuntimeError):
    pass


ERR_DEV_SERVER_UNREACHABLE = DevServerUnreachableError("dev server unreachable")


class DevServerDialError(RuntimeError):
    def __init__(self, err: Exception) -> None:
        super().__init__(str(err))
        self.err = err
        self.unreachable = True
        self.__cause__ = err


def dev_server_refused(err: Exception) -> bool:
    if _is_econnrefused(err):
        return True
    text = str(err).strip()
    refused = False
    for raw_code in text.split(","):
        code = raw_code.strip()
        if code == "ECONNREFUSED":
            refused = True
        elif code in ("EADDRNOTAVAIL", "ENETUNREACH", "EAFNOSUPPORT"):
            continue
        else:
            return False
    return refused


def _is_econnrefused(err: Any) -> bool:
    seen: set[int] = set()
    current = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError):
            return True
        if isinstance(current, OSError) and getattr(current, "errno", None) in (
            errno.ECONNREFUSED,
            getattr(errno, "WSAECONNREFUSED", errno.ECONNREFUSED),
        ):
            return True
        cause = getattr(current, "err", None) if isinstance(current, DevServerDialError) else None
        if cause is None:
            cause = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        current = cause
    return False


def dev_server_hop_header(name: str) -> bool:
    return (name or "").lower() in DEV_SERVER_HOP


@dataclass
class DevServerClient:
    endpoint: Any
    checked: float = 0.0
    used: float = 0.0


DEV_SERVER_CLIENTS: dict[str, DevServerClient] = {}

DEV_SERVER_LOOKUP: Callable[..., Any] | None = None
DEV_SERVER_DIAL: Callable[..., Any] | None = None


async def _call_lookup(ctx: Any, run_id: str) -> tuple[Any, bool]:
    hook = DEV_SERVER_LOOKUP
    if hook is None:
        from .browser import lookup_browser_endpoint

        hook = lookup_browser_endpoint
    try:
        result = await maybe_await(hook(ctx, run_id))
    except Exception:
        return None, False
    if result is None:
        return None, False
    if isinstance(result, tuple) and len(result) >= 2:
        endpoint, ok = result[0], bool(result[1])
        return endpoint, ok
    return result, True


async def dev_server_client_for(
    ctx: Any, run_id: str
) -> tuple[DevServerClient | None, Any, bool]:
    now = time.time()
    for key, entry in list(DEV_SERVER_CLIENTS.items()):
        if now - entry.used > DEV_SERVER_CLIENT_IDLE:
            DEV_SERVER_CLIENTS.pop(key, None)
    cached = DEV_SERVER_CLIENTS.get(run_id)
    if cached is not None and now - cached.checked < DEV_SERVER_ENDPOINT_TTL:
        cached.used = now
        return cached, cached.endpoint, True
    endpoint, ok = await _call_lookup(ctx, run_id)
    if not ok:
        return None, None, False
    cached = DEV_SERVER_CLIENTS.get(run_id)
    if cached is not None and cached.endpoint == endpoint:
        cached.checked, cached.used = now, now
        return cached, endpoint, True
    DEV_SERVER_CLIENTS[run_id] = DevServerClient(endpoint=endpoint, checked=now, used=now)
    return DEV_SERVER_CLIENTS[run_id], endpoint, True


def forget_dev_server_endpoint(run_id: str, endpoint: Any) -> None:
    cached = DEV_SERVER_CLIENTS.get(run_id)
    if cached is not None and cached.endpoint == endpoint:
        cached.checked = 0.0


class TcpConn:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    async def read(self, n: int = 65536) -> bytes:
        return await self.reader.read(n)

    async def write(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.close()
            await self.writer.wait_closed()


class ExecConn:
    def __init__(self, proc: Any) -> None:
        self.proc = proc
        self._closed = False

    async def read(self, n: int = 65536) -> bytes:
        data = await self.proc.stdout.read(n)
        if not data:
            return b""
        return data

    async def write(self, data: bytes) -> None:
        self.proc.stdin.write(data)
        await self.proc.stdin.drain()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self.proc.stdin.close()
        with contextlib.suppress(Exception):
            if self.proc.returncode is None:
                self.proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.proc.wait(), timeout=1.0)


async def dial_exec_port(ctx: Any, name: str, *args: str) -> tuple[ExecConn | None, Exception | None]:
    if ctx_cancelled(ctx):
        return None, ctx_error(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            name,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:
        return None, exc
    conn = ExecConn(proc)
    handshake = asyncio.ensure_future(proc.stdout.readexactly(1))
    ctx_task: asyncio.Future[Any] | None = None
    waiters: set[asyncio.Future[Any]] = {handshake}
    if ctx is not None:
        ctx_task = asyncio.ensure_future(wait_ctx(ctx))
        waiters.add(ctx_task)
    done, _ = await asyncio.wait(waiters, timeout=15.0, return_when=asyncio.FIRST_COMPLETED)
    if ctx_task is not None and not ctx_task.done():
        ctx_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await ctx_task
    if not done:
        handshake.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await handshake
        await conn.close()
        return None, RuntimeError("连接开发服务器超时")
    if ctx_task is not None and ctx_task in done and handshake not in done:
        handshake.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await handshake
        await conn.close()
        return None, ctx_error(ctx)
    err: Exception | None = None
    try:
        byte = handshake.result()
        if byte != b"\x01":
            err = RuntimeError("unexpected handshake")
    except Exception as exc:
        err = exc
    if err is not None:
        await conn.close()
        stderr = b""
        with contextlib.suppress(Exception):
            stderr = await asyncio.wait_for(proc.stderr.read(), timeout=1.0)
        message = stderr.decode("utf-8", errors="replace").strip()
        if message:
            return None, RuntimeError(message)
        return None, err
    return conn, None


async def dial_docker_port(ctx: Any, container: str, port: int) -> tuple[ExecConn | None, Exception | None]:
    from .container_command import resolve_container_argv

    argv = resolve_container_argv(
        [
            "docker",
            "exec",
            "-i",
            container,
            "node",
            "-e",
            DEV_SERVER_PIPE_SCRIPT,
            str(port),
        ]
    )
    return await dial_exec_port(ctx, argv[0], *argv[1:])


async def _default_dev_server_dial(ctx: Any, endpoint: Any, port: int) -> Any:
    if getattr(endpoint, "kind", "") == "docker":
        conn, err = await dial_docker_port(ctx, endpoint.container, port)
        if err is not None:
            raise err
        return conn
    if ctx_cancelled(ctx):
        raise ctx_error(ctx)
    reader, writer = await asyncio.open_connection("localhost", port)
    return TcpConn(reader, writer)


async def _dial_for_request(ctx: Any, endpoint: Any, port: int) -> Any:
    hook = DEV_SERVER_DIAL
    try:
        if hook is None:
            return await _default_dev_server_dial(ctx, endpoint, port)
        result = await maybe_await(hook(ctx, endpoint, port))
    except DevServerDialError:
        raise
    except Exception as exc:
        raise DevServerDialError(exc) from exc
    if isinstance(result, tuple) and len(result) >= 2:
        stream, err = result[0], result[1]
        if err is not None:
            raise DevServerDialError(err if isinstance(err, Exception) else RuntimeError(str(err)))
        if stream is None:
            raise DevServerDialError(RuntimeError("dial returned no connection"))
        return stream
    if result is None:
        raise DevServerDialError(RuntimeError("dial returned no connection"))
    return result


def _canonical_header_name(name: str) -> str:
    if not name:
        return name
    return "-".join(part[:1].upper() + part[1:].lower() for part in name.split("-"))


class _BufferedStream:
    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.buffer = bytearray()
        self.eof = False

    async def _fill(self) -> bool:
        if self.eof:
            return False
        chunk = await maybe_await(self.stream.read(65536))
        if not chunk:
            self.eof = True
            return False
        self.buffer.extend(chunk)
        return True

    async def readline(self) -> bytes:
        while True:
            index = self.buffer.find(b"\n")
            if index >= 0:
                line = bytes(self.buffer[: index + 1])
                del self.buffer[: index + 1]
                return line
            if not await self._fill():
                line = bytes(self.buffer)
                self.buffer.clear()
                return line

    async def read_some(self, n: int = 65536) -> bytes:
        if self.buffer:
            take = min(n, len(self.buffer))
            data = bytes(self.buffer[:take])
            del self.buffer[:take]
            return data
        if self.eof:
            return b""
        chunk = await maybe_await(self.stream.read(n))
        if not chunk:
            self.eof = True
            return b""
        return bytes(chunk)

    async def read_exact(self, n: int) -> bytes:
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            data = await self.read_some(remaining)
            if not data:
                raise RuntimeError("unexpected EOF")
            chunks.append(data)
            remaining -= len(data)
        return b"".join(chunks)


class _EmptyBody:
    async def read(self, n: int = 65536) -> bytes:
        return b""

    async def close(self) -> None:
        return None


class _LengthBody:
    def __init__(self, buffered: _BufferedStream, length: int, close_cb: Callable[[], Any]) -> None:
        self.buffered = buffered
        self.remaining = length
        self.close_cb = close_cb
        self.closed = False

    async def read(self, n: int = 65536) -> bytes:
        if self.remaining <= 0:
            return b""
        size = self.remaining if n is None or n < 0 else min(n, self.remaining)
        data = await self.buffered.read_some(size)
        if not data:
            raise RuntimeError("unexpected EOF")
        self.remaining -= len(data)
        return data

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await maybe_await(self.close_cb())


class _CloseBody:
    def __init__(self, buffered: _BufferedStream, close_cb: Callable[[], Any]) -> None:
        self.buffered = buffered
        self.close_cb = close_cb
        self.closed = False

    async def read(self, n: int = 65536) -> bytes:
        return await self.buffered.read_some(65536 if n is None or n < 0 else n)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await maybe_await(self.close_cb())


class _ChunkedBody:
    def __init__(self, buffered: _BufferedStream, close_cb: Callable[[], Any]) -> None:
        self.buffered = buffered
        self.close_cb = close_cb
        self.remaining = 0
        self.done = False
        self.need_crlf = False
        self.closed = False

    async def read(self, n: int = 65536) -> bytes:
        if self.done:
            return b""
        if n is None or n < 0:
            n = 65536
        if self.need_crlf:
            line = await self.buffered.readline()
            if line not in (b"\r\n", b"\n"):
                raise RuntimeError("malformed chunked encoding")
            self.need_crlf = False
        if self.remaining == 0:
            line = await self.buffered.readline()
            if not line:
                raise RuntimeError("unexpected EOF")
            text = line.split(b";", 1)[0].strip()
            try:
                size = int(text, 16)
            except ValueError as exc:
                raise RuntimeError("malformed chunked encoding") from exc
            if size == 0:
                while True:
                    trailer = await self.buffered.readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                self.done = True
                return b""
            self.remaining = size
        data = await self.buffered.read_some(min(n, self.remaining))
        if not data:
            raise RuntimeError("unexpected EOF")
        self.remaining -= len(data)
        if self.remaining == 0:
            self.need_crlf = True
        return data

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await maybe_await(self.close_cb())


@dataclass
class _OpenedResponse:
    status: int
    header: dict[str, list[str]]
    body: Any = field(default_factory=_EmptyBody)


async def _read_http_response(
    buffered: _BufferedStream,
    method: str,
    close_cb: Callable[[], Any],
) -> _OpenedResponse:
    while True:
        status_line = await buffered.readline()
        if not status_line:
            raise RuntimeError("EOF")
        text = status_line.decode("latin-1").rstrip("\r\n")
        parts = text.split(" ", 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/"):
            raise RuntimeError("malformed HTTP response")
        try:
            status = int(parts[1])
        except ValueError as exc:
            raise RuntimeError("malformed HTTP status code") from exc
        headers: dict[str, list[str]] = {}
        total = 0
        while True:
            line = await buffered.readline()
            if not line:
                raise RuntimeError("unexpected EOF")
            total += len(line)
            if total > (1 << 20):
                raise RuntimeError("malformed HTTP response headers")
            if line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("latin-1").rstrip("\r\n")
            if ":" not in decoded:
                continue
            name, value = decoded.split(":", 1)
            key = _canonical_header_name(name.strip())
            headers.setdefault(key, []).append(value.strip())
        if 100 <= status < 200 and status != 101:
            continue
        break
    lower = {key.lower(): value for key, value in headers.items()}
    body: Any = _EmptyBody()
    if method == "HEAD" or status in (204, 304) or 100 <= status < 200:
        body = _EmptyBody()
        await maybe_await(close_cb())
    else:
        transfer = ",".join(lower.get("transfer-encoding", [])).lower()
        if "chunked" in transfer:
            body = _ChunkedBody(buffered, close_cb)
        elif "content-length" in lower:
            try:
                length = int(lower["content-length"][0].strip())
            except (ValueError, IndexError) as exc:
                raise RuntimeError("bad Content-Length") from exc
            body = _LengthBody(buffered, max(0, length), close_cb) if length > 0 else _EmptyBody()
            if length == 0:
                await maybe_await(close_cb())
        else:
            body = _CloseBody(buffered, close_cb)
    return _OpenedResponse(status=status, header=headers, body=body)


def _encode_request(
    method: str,
    path: str,
    port: int,
    headers: dict[str, list[str]],
    body: bytes,
) -> bytes:
    lines = [
        f"{method} {path} HTTP/1.1",
        f"Host: localhost:{port}",
        "Connection: close",
    ]
    for name, values in headers.items():
        for value in values:
            lines.append(f"{name}: {value}")
    if body or method in ("POST", "PUT", "PATCH"):
        lines.append(f"Content-Length: {len(body)}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
    return head + body


async def open_dev_server_http(
    ctx: Any, run_id: str, req: Any
) -> tuple[BrowserState, Any, Exception | None]:
    if (
        req is None
        or getattr(req, "port", 0) <= 0
        or getattr(req, "port", 0) > 65535
        or not str(getattr(req, "path", "") or "").startswith("/")
        or any(ch in str(getattr(req, "path", "") or "") for ch in ("\r", "\n"))
    ):
        return BrowserState(), None, ValueError("无效的开发服务器请求")
    client, _endpoint, ok = await dev_server_client_for(ctx, run_id)
    if not ok or client is None:
        return (
            BrowserState(
                available=False,
                reason="Agent 浏览器尚未启动：开发服务器预览需要它所在的沙箱网络",
            ),
            None,
            None,
        )
    raw_method = str(getattr(req, "method", "") or "").strip().upper()
    allowed = {
        "": "GET",
        "GET": "GET",
        "HEAD": "HEAD",
        "POST": "POST",
        "PUT": "PUT",
        "PATCH": "PATCH",
        "DELETE": "DELETE",
        "OPTIONS": "OPTIONS",
    }
    if raw_method not in allowed:
        return BrowserState(), None, ValueError("无效或不支持的 HTTP 请求方法")
    method = allowed[raw_method]
    port = int(req.port)
    path = str(req.path)
    headers: dict[str, list[str]] = {}
    for name, values in (getattr(req, "header", None) or {}).items():
        if dev_server_hop_header(name) or name.lower() == "host":
            continue
        key = _canonical_header_name(name)
        bucket = headers.setdefault(key, [])
        for value in values or []:
            bucket.append(str(value))
    body_bytes = req.body or b""
    if isinstance(body_bytes, str):
        body_bytes = body_bytes.encode("utf-8")
    try:
        stream = await _dial_for_request(ctx, client.endpoint, port)
    except DevServerDialError as exc:
        forget_dev_server_endpoint(run_id, client.endpoint)
        if dev_server_refused(exc.err):
            return (
                BrowserState(
                    available=True,
                    kind=client.endpoint.kind,
                    reason=f"端口 {port} 上没有正在监听的开发服务器",
                ),
                None,
                None,
            )
        logger.warning(
            "browser dev server dial run=%s kind=%s container=%s port=%d: %s",
            run_id,
            getattr(client.endpoint, "kind", ""),
            getattr(client.endpoint, "container", ""),
            port,
            exc.err,
        )
        return (
            BrowserState(
                available=True,
                kind=client.endpoint.kind,
                reason=f"连接端口 {port} 失败：{exc.err}",
            ),
            None,
            None,
        )
    close_called = False

    async def close_stream() -> None:
        nonlocal close_called
        if close_called:
            return
        close_called = True
        with contextlib.suppress(Exception):
            await maybe_await(stream.close())

    try:
        payload = _encode_request(method, path, port, headers, body_bytes)
        await maybe_await(stream.write(payload))
        buffered = _BufferedStream(stream)
        opened = await _read_http_response(buffered, method, close_stream)
    except Exception as exc:
        await close_stream()
        if ctx_cancelled(ctx):
            return (
                BrowserState(
                    available=True,
                    kind=client.endpoint.kind,
                    reason=f"端口 {port} 的开发服务器响应超时",
                ),
                None,
                None,
            )
        return (
            BrowserState(
                available=True,
                kind=client.endpoint.kind,
                reason="访问开发服务器失败：" + str(exc),
            ),
            None,
            None,
        )
    header: dict[str, list[str]] = {}
    for name, values in opened.header.items():
        if dev_server_hop_header(name) or name.lower() == "content-length":
            continue
        header[name] = list(values)
    response = BrowserHTTPResponse(status=opened.status, header=header)
    return BrowserState(available=True, kind=client.endpoint.kind, http=response), opened.body, None


async def read_dev_server_response(state: BrowserState, body: Any) -> BrowserState:
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            data = await maybe_await(body.read(65536))
            if isinstance(data, str):
                data = data.encode("utf-8")
            if not data:
                break
            chunks.append(bytes(data))
            total += len(data)
            if total > DEV_SERVER_BODY_LIMIT:
                break
    except Exception as exc:
        state.http = None
        state.reason = "读取开发服务器响应失败：" + str(exc)
        return state
    if total > DEV_SERVER_BODY_LIMIT:
        state.http = None
        state.reason = f"响应超过 {DEV_SERVER_BODY_LIMIT >> 20} MB，预览暂不支持"
        return state
    if state.http is not None:
        state.http.body = b"".join(chunks)
    return state


async def handle_dev_server_http(
    ctx: Any, run_id: str, req: Any
) -> tuple[BrowserState, Exception | None]:
    state, body, err = await open_dev_server_http(ctx, run_id, req)
    if body is not None:
        try:
            state = await read_dev_server_response(state, body)
        finally:
            with contextlib.suppress(Exception):
                await maybe_await(body.close())
    return state, err


__all__ = [
    "DEV_SERVER_BODY_LIMIT",
    "DEV_SERVER_CLIENTS",
    "DEV_SERVER_CLIENT_IDLE",
    "DEV_SERVER_DIAL",
    "DEV_SERVER_ENDPOINT_TTL",
    "DEV_SERVER_HOP",
    "DEV_SERVER_LOOKUP",
    "DEV_SERVER_PIPE_SCRIPT",
    "ERR_DEV_SERVER_UNREACHABLE",
    "DevServerClient",
    "DevServerDialError",
    "DevServerUnreachableError",
    "ExecConn",
    "TcpConn",
    "dev_server_client_for",
    "dev_server_hop_header",
    "dev_server_refused",
    "dial_docker_port",
    "dial_exec_port",
    "forget_dev_server_endpoint",
    "handle_dev_server_http",
    "open_dev_server_http",
    "read_dev_server_response",
]