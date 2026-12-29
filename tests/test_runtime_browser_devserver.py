"""Dev server HTTP preview proxy tests."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import shutil
import socket
from typing import Any

import pytest

from hhcortex.domain.models import BrowserHTTPRequest, BrowserRequest
from hhcortex.runtime import browser_devserver
from hhcortex.runtime.browser import BrowserEndpoint
from hhcortex.runtime.browser_devserver import (
    DEV_SERVER_CLIENTS,
    DEV_SERVER_PIPE_SCRIPT,
    dev_server_refused,
    dial_exec_port,
)
from hhcortex.runtime.browser_view import handle_browser


async def _read_request(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes]:
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    while lines and lines[-1] == "":
        lines.pop()
    method, target, _version = lines[0].split(" ", 2)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0") or 0)
    body = await reader.readexactly(length) if length > 0 else b""
    return method, target, headers, body


async def _start_http_server(handler: Any) -> tuple[asyncio.Server, int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    sockets = server.sockets or []
    assert sockets
    port = int(sockets[0].getsockname()[1])
    return server, port


async def _close_server(server: asyncio.Server) -> None:
    server.close()
    await server.wait_closed()


@pytest.fixture(autouse=True)
def _clean_dev_server_clients() -> Any:
    DEV_SERVER_CLIENTS.clear()
    yield
    DEV_SERVER_CLIENTS.clear()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
async def test_dev_server_pipe_script_relays_http() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                _method, target, _headers, _body = await _read_request(reader)
                payload = ("hello " + target).encode()
                response = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/plain\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: keep-alive\r\n\r\n"
                ).encode() + payload
                writer.write(response)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server, port = await _start_http_server(handle)
    try:
        conn, err = await dial_exec_port(None, "node", "-e", DEV_SERVER_PIPE_SCRIPT, str(port))
        assert err is None and conn is not None
        buffer = bytearray()

        async def read_body() -> bytes:
            while b"\r\n\r\n" not in buffer:
                chunk = await conn.read()
                if not chunk:
                    raise AssertionError("unexpected EOF before headers")
                buffer.extend(chunk)
            head, rest = bytes(buffer).split(b"\r\n\r\n", 1)
            buffer.clear()
            buffer.extend(rest)
            lines = head.decode("latin-1").split("\r\n")
            length = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
            while len(buffer) < length:
                chunk = await conn.read()
                if not chunk:
                    raise AssertionError("unexpected EOF in body")
                buffer.extend(chunk)
            body = bytes(buffer[:length])
            del buffer[:length]
            return body

        try:
            for i in range(2):  # keep-alive: two requests on one relay
                request = (
                    f"GET /p{i} HTTP/1.1\r\nHost: localhost:{port}\r\nConnection: keep-alive\r\n\r\n"
                ).encode()
                await conn.write(request)
                body = await asyncio.wait_for(read_body(), timeout=5.0)
                assert body == f"hello /p{i}".encode()
        finally:
            await conn.close()

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        idle_port = int(probe.getsockname()[1])
        probe.close()
        refused_conn, refused_err = await dial_exec_port(
            None, "node", "-e", DEV_SERVER_PIPE_SCRIPT, str(idle_port)
        )
        assert refused_conn is None and refused_err is not None
        assert "ECONNREFUSED" in str(refused_err)
    finally:
        await _close_server(server)


async def test_handle_dev_server_http_through_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            method, target, headers, _body = await _read_request(reader)
            payload = f"{method} {target} {headers.get('host', '')}".encode()
            response = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/plain\r\n"
                "Connection: keep-alive\r\n"
                f"Content-Length: {len(payload)}\r\n\r\n"
            ).encode() + payload
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server, port = await _start_http_server(handle)
    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(kind="local"), True),
    )
    try:
        state, err = await handle_browser(
            None,
            "dev-run",
            BrowserRequest(
                operation="http",
                http=BrowserHTTPRequest(port=port, method="POST", path="/a?b=1"),
            ),
        )
        assert err is None and state.http is not None
        assert bytes(state.http.body) == f"POST /a?b=1 localhost:{port}".encode()
        assert "Connection" not in state.http.header

        for request in [
            BrowserHTTPRequest(port=port, path="no-slash"),
            BrowserHTTPRequest(port=port, path="/a\r\nb: c"),
            BrowserHTTPRequest(port=port, method="INVALID", path="/"),
            BrowserHTTPRequest(port=port, method="TRACE", path="/"),
        ]:
            _, invalid_err = await handle_browser(
                None,
                "dev-run",
                BrowserRequest(operation="http", http=request),
            )
            assert invalid_err is not None, request

        monkeypatch.setattr(
            browser_devserver,
            "DEV_SERVER_LOOKUP",
            lambda ctx, run_id: (BrowserEndpoint(), False),
        )
        DEV_SERVER_CLIENTS.pop("other-run", None)
        state, err = await handle_browser(
            None,
            "other-run",
            BrowserRequest(operation="http", http=BrowserHTTPRequest(port=port, path="/")),
        )
        assert err is None
        assert not state.available and state.http is None
    finally:
        await _close_server(server)


async def test_dev_server_dial_failures_are_not_reported_as_idle_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for raw, want in {
        "ECONNREFUSED,ECONNREFUSED": True,
        "ECONNREFUSED,EADDRNOTAVAIL": True,
        "EADDRNOTAVAIL,ENETUNREACH": False,
        "ETIMEDOUT,ECONNREFUSED": False,
        "exit status 126": False,
        "连接开发服务器超时": False,
    }.items():
        assert dev_server_refused(RuntimeError(raw)) is want, raw
    assert dev_server_refused(OSError(errno.ECONNREFUSED, "Connection refused"))

    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(kind="docker", container="dial-sidecar"), True),
    )

    def dial_failure(ctx: Any, endpoint: Any, port: int) -> tuple[None, Exception]:
        del ctx, endpoint, port
        return None, RuntimeError('OCI runtime exec failed: exec: "node": executable file not found')

    monkeypatch.setattr(browser_devserver, "DEV_SERVER_DIAL", dial_failure)
    state, err = await handle_browser(
        None,
        "dial-run",
        BrowserRequest(operation="http", http=BrowserHTTPRequest(port=8000, path="/")),
    )
    assert err is None and state.http is None
    assert "连接端口 8000 失败" in state.reason
    assert "executable file not found" in state.reason

    def dial_refused(ctx: Any, endpoint: Any, port: int) -> tuple[None, Exception]:
        del ctx, endpoint, port
        return None, OSError(errno.ECONNREFUSED, "Connection refused")

    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(kind="local"), True),
    )
    monkeypatch.setattr(browser_devserver, "DEV_SERVER_DIAL", dial_refused)
    state, err = await handle_browser(
        None,
        "dial-refused-run",
        BrowserRequest(operation="http", http=BrowserHTTPRequest(port=8001, path="/")),
    )
    assert err is None and state.http is None
    assert "端口 8001 上没有正在监听的开发服务器" in state.reason


async def test_handle_dev_server_http_method_allowlist_and_path_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hits: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            method, _target, _headers, _body = await _read_request(reader)
            hits.append(method)
            writer.write(
                (
                    "HTTP/1.1 200 OK\r\n"
                    f"X-Seen-Method: {method}\r\n"
                    "Content-Length: 0\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server, port = await _start_http_server(handle)
    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(kind="local"), True),
    )
    try:
        for raw, want in {
            "": "GET",
            "get": "GET",
            " head ": "HEAD",
            "post": "POST",
            "Put": "PUT",
            "patch": "PATCH",
            "DELETE": "DELETE",
            "\toptions": "OPTIONS",
        }.items():
            state, err = await handle_browser(
                None,
                "dev-method-run",
                BrowserRequest(
                    operation="http",
                    http=BrowserHTTPRequest(port=port, method=raw, path="/"),
                ),
            )
            assert err is None and state.http is not None, raw
            seen = state.http.header.get("X-Seen-Method") or []
            assert seen and seen[0] == want, (raw, seen)

        before = len(hits)
        for method in ["CONNECT", "trace", "PROPFIND", "GET\r\nX-Injected: 1", "G ET"]:
            _, err = await handle_browser(
                None,
                "dev-method-run",
                BrowserRequest(
                    operation="http",
                    http=BrowserHTTPRequest(port=port, method=method, path="/"),
                ),
            )
            assert err is not None, method
        for path in ["/a\nb", "/a\rb", "/\r\n"]:
            _, err = await handle_browser(
                None,
                "dev-method-run",
                BrowserRequest(
                    operation="http",
                    http=BrowserHTTPRequest(port=port, method="GET", path=path),
                ),
            )
            assert err is not None, path
        assert len(hits) == before
    finally:
        await _close_server(server)