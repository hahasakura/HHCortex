"""Runner preview tunnel loop and HTTP/2 stream handler.

The runtime does not bundle an HTTP/2 server library, so ``preview_loop`` only wires the connection lifecycle and delegates protocol serving to a pluggable hook. ``serve_preview_stream`` and ``open_preview_stream`` implement the request validation and stream opening semantics and are fully testable without the tunnel transport.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
from typing import Any

from hhcortex.domain.models import BrowserState, RunnerWorkspaceRequest
from hhcortex.domain.runner_workspace import runner_workspace_request_is_browser_preview
from hhcortex.preview import (
    RUNNER_TUNNEL_BODY_ERROR,
    RUNNER_TUNNEL_CONCURRENCY,
    RUNNER_TUNNEL_PATH,
    RUNNER_TUNNEL_REQUEST_PATH,
    RunnerTunnelConn,
)
from hhcortex.runtime.browser_devserver import DEV_SERVER_BODY_LIMIT

from .client import ctx_cancelled, wait_context

log = logging.getLogger(__name__)

PREVIEW_TUNNEL_MAX_REQUEST_BYTES = 20 << 20
CONTROL_RECONNECT_MIN = 1.0
CONTROL_RECONNECT_MAX = 30.0


def _ctx_is_done(ctx: Any) -> bool:
    return ctx_cancelled(ctx)


async def _connect_ws(client, ctx: Any, path: str, header: dict[str, str]):
    return await client.open_socket(ctx, path, header)


async def _serve_tunnel_conn(daemon, conn: RunnerTunnelConn, ctx: Any) -> None:
    """Serve HTTP/2 streams on *conn* when an HTTP/2 implementation exists."""
    try:
        import h2  # noqa: F401
    except ImportError:
        log.warning("preview tunnel HTTP/2 support is unavailable in this runtime")
        await wait_context(ctx, CONTROL_RECONNECT_MIN)
        return
    # The protocol server is intentionally isolated here; runtime builds that
    # provide an HTTP/2 server expose it through daemon.serve_preview_tunnel.
    handler = getattr(daemon, "serve_preview_tunnel", None)
    if handler is not None:
        result = handler(conn, ctx)
        if hasattr(result, "__await__"):
            await result
        return
    await wait_context(ctx, CONTROL_RECONNECT_MIN)


async def preview_loop(daemon, ctx: Any, preview_connection: str) -> None:
    backoff = CONTROL_RECONNECT_MIN
    while not _ctx_is_done(ctx):
        header = {"Agentflow-Preview-Connection": preview_connection}
        ws = None
        err: BaseException | None = None
        try:
            ws = await daemon.client.open_socket(ctx, RUNNER_TUNNEL_PATH, header)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            err = exc
        if err is None and ws is not None:
            conn = RunnerTunnelConn(ws)

            async def close_on_cancel(conn: Any = conn) -> None:
                while not _ctx_is_done(ctx):
                    await asyncio.sleep(0.05)
                with contextlib.suppress(Exception):
                    conn.close()

            watcher = asyncio.ensure_future(close_on_cancel())
            try:
                await _serve_tunnel_conn(daemon, conn, ctx)
            except asyncio.CancelledError:
                return
            except Exception:
                pass
            finally:
                watcher.cancel()
                with contextlib.suppress(Exception):
                    conn.close()
            backoff = CONTROL_RECONNECT_MIN
        elif err is not None and not _ctx_is_done(ctx):
            log.warning("preview websocket connect: %s", err)
            backoff = min(backoff * 2, CONTROL_RECONNECT_MAX)
        if not await wait_context(ctx, backoff):
            return


def _read_request_parts(request: Any) -> tuple[str, str, Any]:
    if isinstance(request, dict):
        method = str(request.get("method") or "POST")
        path = str(request.get("path") or "")
        body = request.get("body")
    else:
        method = str(getattr(request, "method", "") or "POST")
        path = getattr(request, "path", "")
        if not path:
            url = getattr(request, "url", None)
            if isinstance(url, str):
                path = url.split("?", 1)[0]
            elif url is not None and hasattr(url, "path"):
                path = url.path
        path = str(path or "")
        body = getattr(request, "body", None)
    return method, path, body


def _extract_body(body: Any) -> bytes:
    if body is None:
        return b""
    if callable(body):
        body = body()
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)[: PREVIEW_TUNNEL_MAX_REQUEST_BYTES + 1]
    if isinstance(body, str):
        return body.encode("utf-8")[: PREVIEW_TUNNEL_MAX_REQUEST_BYTES + 1]
    if hasattr(body, "read"):
        return body.read(PREVIEW_TUNNEL_MAX_REQUEST_BYTES + 1)
    return bytes(body)[: PREVIEW_TUNNEL_MAX_REQUEST_BYTES + 1]


async def _extract_body_async(body: Any) -> bytes:
    if body is not None and callable(body) and not isinstance(body, (bytes, bytearray, str)):
        result = body()
        if hasattr(result, "__await__"):
            chunk = await result
            return _extract_body(chunk)
        return _extract_body(result)
    if body is not None and hasattr(body, "__aiter__"):
        chunks: list[bytes] = []
        total = 0
        async for chunk in body:
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            chunks.append(bytes(chunk))
            total += len(chunk)
            if total > PREVIEW_TUNNEL_MAX_REQUEST_BYTES:
                break
        return b"".join(chunks)[: PREVIEW_TUNNEL_MAX_REQUEST_BYTES + 1]
    return _extract_body(body)


def _writer_status(writer: Any, status: int) -> None:
    if writer is None:
        return
    if hasattr(writer, "write_status"):
        writer.write_status(status)
    elif hasattr(writer, "set_status"):
        writer.set_status(status)
    elif hasattr(writer, "status_code"):
        try:
            writer.status_code = status
        except Exception:
            pass
    elif hasattr(writer, "send_response"):
        writer.send_response(status)


def _writer_header(writer: Any, name: str, value: str) -> None:
    if writer is None:
        return
    if hasattr(writer, "set_header"):
        writer.set_header(name, value)
    elif hasattr(writer, "setHeader"):
        writer.setHeader(name, value)
    elif hasattr(writer, "headers") and isinstance(writer.headers, dict):
        writer.headers[name] = value
    elif isinstance(writer, dict):
        writer.setdefault("headers", {})[name] = value


def _writer_write(writer: Any, data: bytes) -> None:
    if writer is None:
        return
    if hasattr(writer, "write"):
        writer.write(data)
    elif isinstance(writer, bytearray):
        writer.extend(data)
    elif isinstance(writer, dict):
        writer.setdefault("body", bytearray()).extend(data)


def _writer_error(writer: Any, status: int, message: str) -> None:
    _writer_status(writer, status)
    _writer_header(writer, "Content-Type", "text/plain; charset=utf-8")
    _writer_write(writer, (message + "\n").encode("utf-8"))
    if writer is not None and hasattr(writer, "end"):
        writer.end()


def _writer_end(writer: Any) -> None:
    if writer is not None and hasattr(writer, "end"):
        writer.end()


def _writer_set_trailer(writer: Any, name: str, value: str) -> None:
    if writer is None:
        return
    if hasattr(writer, "set_trailer"):
        writer.set_trailer(name, value)
    elif hasattr(writer, "set_trailer_header"):
        writer.set_trailer_header(name, value)
    else:
        _writer_header(writer, name, value)


async def serve_preview_stream(daemon, writer: Any, request: Any) -> None:
    method, path, body = _read_request_parts(request)
    if method != "POST" or path != RUNNER_TUNNEL_REQUEST_PATH:
        _writer_error(writer, 404, "404 page not found")
        return
    if body is None and hasattr(request, "body") and callable(request.body):
        raw = await _extract_body_async(request.body)
    else:
        raw = await _extract_body_async(body)
    if len(raw) > PREVIEW_TUNNEL_MAX_REQUEST_BYTES:
        _writer_error(writer, 400, "invalid preview request")
        return
    try:
        data = json.loads(raw.decode("utf-8"))
        workspace_request = RunnerWorkspaceRequest.from_wire(data)
    except Exception:
        _writer_error(writer, 400, "invalid preview request")
        return
    if (
        not runner_workspace_request_is_browser_preview(workspace_request)
        or workspace_request.browser is None
        or workspace_request.browser.ensure
    ):
        _writer_error(writer, 400, "invalid preview request")
        return
    locked = False
    update_mu = getattr(daemon, "update_mu", None)
    if update_mu is not None:
        acquire_read = getattr(update_mu, "acquire_read_lock", None)
        if callable(acquire_read):
            acquire_read()
        elif hasattr(update_mu, "rlock"):
            update_mu.rlock()
        else:
            update_mu.acquire()
        locked = True
    try:
        _writer_header(writer, "Content-Type", "application/octet-stream")
        _writer_header(writer, "Trailer", RUNNER_TUNNEL_BODY_ERROR)
        state, reply_body, err = await open_preview_stream(daemon, None, workspace_request)
        reply: dict[str, Any] = {"state": state.to_wire() if hasattr(state, "to_wire") else state}
        if err is not None:
            reply["error"] = str(err)
        try:
            encoded = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        except Exception:
            return
        _writer_status(writer, 200)
        _writer_write(writer, encoded)
        if reply_body is None:
            return
        try:
            remaining = DEV_SERVER_BODY_LIMIT + 1
            while remaining > 0:
                chunk = _read_body_chunk(reply_body, min(64 << 10, remaining))
                if hasattr(chunk, "__await__"):
                    chunk = await chunk
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                _writer_write(writer, bytes(chunk))
                remaining -= len(chunk)
                if remaining <= 0:
                    # Writes up to limit+1 without setting the error trailer.
                    break
        except Exception:
            _writer_set_trailer(writer, RUNNER_TUNNEL_BODY_ERROR, "1")
        finally:
            close = getattr(reply_body, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
    finally:
        if locked:
            update_mu.unlock()
        _writer_end(writer)


def _read_body_chunk(body: Any, size: int) -> Any:
    if hasattr(body, "read"):
        return body.read(size)
    iterator = getattr(body, "__aiter__", None)
    if iterator is not None:
        async def first() -> bytes:
            async for chunk in body:
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                return bytes(chunk)
            return b""

        return first()
    return b""


async def _resolve(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


async def open_preview_stream(
    daemon,
    ctx: Any,
    request: RunnerWorkspaceRequest | dict[str, Any] | None = None,
) -> tuple[BrowserState, Any, BaseException | None]:
    if request is None:
        request = ctx
        ctx = None
    ws_req = request if isinstance(request, RunnerWorkspaceRequest) else RunnerWorkspaceRequest.from_wire(request)
    update_ready = getattr(daemon, "update_ready", False)
    if hasattr(update_ready, "is_set"):
        update_ready = update_ready.is_set()
    if callable(update_ready):
        try:
            update_ready = update_ready()
        except TypeError:
            update_ready = bool(update_ready)
    if update_ready:
        return BrowserState(available=True, reason="Runner 即将重启，请稍后重试"), None, None
    wait_helper = getattr(daemon, "with_docker_runner_helper_wait", None)
    if callable(wait_helper):
        ctx = wait_helper(ctx)
    touch = getattr(daemon, "touch_run_sandboxes", None)
    if callable(touch):
        touch(ws_req.run_id)
    browser = ws_req.browser
    if browser is None:
        return BrowserState(available=False, reason="invalid browser request"), None, None
    if browser.operation == "http":
        from hhcortex.runtime.browser_devserver import open_dev_server_http

        state, body, err = await _resolve(open_dev_server_http(ctx, ws_req.run_id, browser.http))
        if state is None:
            state = BrowserState()
        return state, body, err
    from hhcortex.runtime.browser_view import handle_browser

    state, err = await _resolve(handle_browser(ctx, ws_req.run_id, browser))
    if state is None:
        state = BrowserState()
    if state.http is None:
        return state, None, err
    raw_body = state.http.body or b""
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")
    state.http.body = None
    return state, io.BytesIO(raw_body), err


previewLoop = preview_loop
servePreviewStream = serve_preview_stream
openPreviewStream = open_preview_stream
PreviewTunnelMaxRequestBytes = PREVIEW_TUNNEL_MAX_REQUEST_BYTES
RunnerTunnelConcurrency = RUNNER_TUNNEL_CONCURRENCY

__all__ = [
    "CONTROL_RECONNECT_MAX",
    "CONTROL_RECONNECT_MIN",
    "PREVIEW_TUNNEL_MAX_REQUEST_BYTES",
    "PreviewTunnelMaxRequestBytes",
    "RunnerTunnelConcurrency",
    "openPreviewStream",
    "open_preview_stream",
    "previewLoop",
    "preview_loop",
    "servePreviewStream",
    "serve_preview_stream",
]