"""CDP client and transports for the run browser."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class CDPError(RuntimeError):
    """A CDP error reply or transport failure."""


def ctx_cancelled(ctx: Any) -> bool:
    """Reports whether a context-like object is done/cancelled."""
    if ctx is None:
        return False
    if isinstance(ctx, asyncio.Event):
        return ctx.is_set()
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            if done() and hasattr(ctx, "cancelled") and callable(ctx.cancelled):
                return bool(ctx.cancelled())
        except Exception:
            return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return False
    if isinstance(cancelled, bool):
        return cancelled
    return False


def ctx_error(ctx: Any) -> Exception:
    if ctx is not None:
        reason = getattr(ctx, "reason", None)
        if reason is not None and str(reason):
            return RuntimeError(str(reason))
        err = getattr(ctx, "err", None)
        if callable(err):
            try:
                value = err()
            except Exception:
                value = None
            if value is not None:
                return value if isinstance(value, Exception) else RuntimeError(str(value))
    return RuntimeError("context canceled")


async def wait_ctx(ctx: Any) -> None:
    """Waits until ctx is cancelled; never returns for a live/None context."""
    if ctx is None:
        await asyncio.get_running_loop().create_future()
        return
    if isinstance(ctx, asyncio.Event):
        await ctx.wait()
        return
    while not ctx_cancelled(ctx):
        await asyncio.sleep(0.01)


async def wait_timeout_ctx(ctx: Any, seconds: float) -> bool:
    """Sleeps up to seconds; returns False if ctx fired first."""
    if ctx_cancelled(ctx):
        return False
    if seconds <= 0:
        return True
    if ctx is None:
        await asyncio.sleep(seconds)
        return True
    waiter = asyncio.ensure_future(wait_ctx(ctx))
    try:
        done, _ = await asyncio.wait({waiter}, timeout=seconds)
        return waiter not in done
    finally:
        if not waiter.done():
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await waiter


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@dataclass
class CDPMessage:
    id: int = 0
    method: str = ""
    session_id: str = ""
    params: Any = None
    result: Any = None
    error: str = ""

    @classmethod
    def from_wire(cls, data: Any) -> CDPMessage:
        if not isinstance(data, dict):
            raise TypeError("invalid CDP message")
        error = ""
        raw_error = data.get("error")
        if isinstance(raw_error, dict):
            error = str(raw_error.get("message") or "")
        elif raw_error:
            error = str(raw_error)
        return cls(
            id=int(data.get("id") or 0),
            method=str(data.get("method") or ""),
            session_id=str(data.get("sessionId") or ""),
            params=data.get("params"),
            result=data.get("result"),
            error=error,
        )


class CDPClient:
    """Carries CDP JSON messages over a transport; ports cdpClient."""

    def __init__(self, transport: Any, on_event: Callable[[CDPMessage], Any] | None = None) -> None:
        self.transport = transport
        self.on_event = on_event
        self._closed = False
        self._done = asyncio.Event()
        self._pending: dict[int, asyncio.Future[CDPMessage]] = {}
        self._next_id = 0
        self._write_lock: asyncio.Lock | None = None
        self._read_task: asyncio.Task[Any] | None = None
        self._close_started = False
        self._start_read_loop()

    def _start_read_loop(self) -> None:
        if self._read_task is not None or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._read_task = loop.create_task(self._read_loop())

    def _ensure_write_lock(self) -> asyncio.Lock:
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        return self._write_lock

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await maybe_await(self.transport.read())
                if raw is None:
                    continue
                if isinstance(raw, bytearray):
                    raw = bytes(raw)
                try:
                    msg = CDPMessage.from_wire(json.loads(raw))
                except (ValueError, TypeError, UnicodeDecodeError):
                    continue
                if msg.id != 0:
                    fut = self._pending.pop(msg.id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue
                if msg.method and self.on_event is not None:
                    try:
                        outcome = self.on_event(msg)
                        if inspect.isawaitable(outcome):
                            asyncio.get_running_loop().create_task(outcome)
                    except Exception:
                        pass
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            await self._finish_closed()

    def closed(self) -> bool:
        return self._closed

    @property
    def done(self) -> asyncio.Event:
        return self._done

    async def wait_closed(self) -> None:
        await self._done.wait()

    def _fail_pending(self) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(CDPError("浏览器连接已断开"))
                # Mark retrieved so abandoned waiters do not warn.
                if not fut.cancelled():
                    with contextlib.suppress(BaseException):
                        fut.exception()

    async def _close_transport(self) -> None:
        if self._close_started:
            return
        self._close_started = True
        with contextlib.suppress(Exception):
            await maybe_await(self.transport.close())

    async def _finish_closed(self) -> None:
        if not self._closed:
            self._closed = True
            self._done.set()
            self._fail_pending()
        await self._close_transport()

    async def close(self) -> None:
        already = self._closed
        if not already:
            self._closed = True
            self._done.set()
            self._fail_pending()
        task = self._read_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self._close_transport()

    async def call(
        self,
        ctx: Any,
        session: str,
        method: str,
        params: Any = None,
        out: Any = None,
    ) -> tuple[Any, Exception | None]:
        if self._closed:
            return None, CDPError("浏览器连接已断开")
        self._start_read_loop()
        self._next_id += 1
        call_id = self._next_id
        message: dict[str, Any] = {"id": call_id, "method": method}
        if session:
            message["sessionId"] = session
        if params is not None:
            message["params"] = params
        try:
            body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            return None, exc
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[CDPMessage] = loop.create_future()
        self._pending[call_id] = fut
        try:
            async with self._ensure_write_lock():
                try:
                    await maybe_await(self.transport.write(body))
                except Exception as exc:
                    return None, exc
            if self._closed:
                return None, CDPError("浏览器连接已断开")
            if ctx_cancelled(ctx):
                return None, ctx_error(ctx)
            waiters: set[asyncio.Future[Any]] = {fut, self._done_wait_task(loop)}
            done_task = next(t for t in waiters if t is not fut)
            ctx_task: asyncio.Future[Any] | None = None
            if ctx is not None:
                ctx_task = asyncio.ensure_future(wait_ctx(ctx))
                waiters.add(ctx_task)
            try:
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for extra in (done_task, ctx_task):
                    if extra is not None and not extra.done():
                        extra.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await extra
            if fut in done:
                try:
                    msg = fut.result()
                except Exception as exc:
                    return None, exc
            elif done_task in done:
                return None, CDPError("浏览器连接已断开")
            else:
                return None, ctx_error(ctx)
        finally:
            self._pending.pop(call_id, None)
        if msg.error:
            return None, CDPError(f"{method}: {msg.error}")
        result = msg.result
        if out is not None and result is not None:
            try:
                if isinstance(out, type) and hasattr(out, "from_wire"):
                    result = out.from_wire(result)
                elif callable(out):
                    result = out(result)
            except Exception as exc:
                return None, exc
        elif out is not None and isinstance(out, type) and hasattr(out, "from_wire"):
            result = out()
        return result, None

    def _done_wait_task(self, loop: asyncio.AbstractEventLoop) -> asyncio.Future[Any]:
        return loop.create_task(self._done.wait())


def new_cdp_client(transport: Any, on_event: Callable[[CDPMessage], Any] | None = None) -> CDPClient:
    return CDPClient(transport, on_event)


class PipeTransport:
    """Speaks newline-delimited JSON with cdp-relay.mjs."""

    def __init__(self, process: Any, stdin: Any, stdout: Any) -> None:
        self.cmd = process
        self.stdin = stdin
        self.stdout = stdout
        self._buffer = bytearray()
        self._eof = False
        self._closed = False

    async def read(self) -> bytes:
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                return line
            if self._eof:
                raise EOFError("EOF")
            chunk = await maybe_await(self.stdout.read(65536))
            if not chunk:
                self._eof = True
                self._buffer.clear()
                raise EOFError("EOF")
            self._buffer.extend(chunk)

    async def write(self, body: bytes) -> None:
        if self._closed:
            raise OSError("write on closed pipe")
        self.stdin.write(bytes(body) + b"\n")
        await self.stdin.drain()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self.stdin.close()
            wait_closed = getattr(self.stdin, "wait_closed", None)
            if wait_closed is not None:
                with contextlib.suppress(Exception):
                    await wait_closed()
        with contextlib.suppress(Exception):
            if self.cmd.returncode is None:
                self.cmd.kill()
        with contextlib.suppress(Exception):
            await self.cmd.wait()


async def dial_docker_cdp(ctx: Any, container: str) -> tuple[PipeTransport | None, Exception | None]:
    if ctx_cancelled(ctx):
        return None, ctx_error(ctx)
    from .container_command import resolve_container_argv

    argv = resolve_container_argv(
        [
            "docker",
            "exec",
            "-i",
            container,
            "node",
            "/opt/agentflow/cdp-relay.mjs",
        ]
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except Exception as exc:
        return None, exc
    transport = PipeTransport(proc, proc.stdin, proc.stdout)
    read_task = asyncio.ensure_future(transport.read())
    ctx_task: asyncio.Future[Any] | None = None
    try:
        waiters: set[asyncio.Future[Any]] = {read_task}
        if ctx is not None:
            ctx_task = asyncio.ensure_future(wait_ctx(ctx))
            waiters.add(ctx_task)
        done, _ = await asyncio.wait(waiters, timeout=20.0, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            await transport.close()
            return None, CDPError("连接浏览器超时")
        if ctx_task is not None and ctx_task in done and read_task not in done:
            await transport.close()
            return None, ctx_error(ctx)
        try:
            line = read_task.result()
        except Exception as exc:
            await transport.close()
            return None, CDPError(f"连接浏览器失败: {exc}")
        if line != b'{"relay":"ready"}':
            await transport.close()
            return None, CDPError("连接浏览器失败: unexpected relay handshake")
        return transport, None
    finally:
        if not read_task.done():
            read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await read_task
        if ctx_task is not None and not ctx_task.done():
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task


class WsTransport:
    def __init__(self, conn: Any) -> None:
        self.conn = conn

    async def read(self) -> bytes:
        msg = await self.conn.recv()
        if isinstance(msg, str):
            return msg.encode("utf-8")
        return bytes(msg)

    async def write(self, body: bytes) -> None:
        await self.conn.send(body.decode("utf-8"))

    async def close(self) -> None:
        await self.conn.close()


async def dial_websocket_cdp(ctx: Any, url: str) -> tuple[WsTransport | None, Exception | None]:
    if ctx_cancelled(ctx):
        return None, CDPError("连接浏览器失败: context canceled")
    try:
        try:
            from websockets.asyncio.client import connect as ws_connect
        except ImportError:  # pragma: no cover - older websockets fallback
            import websockets

            ws_connect = websockets.connect
        connect_task = asyncio.ensure_future(ws_connect(url, open_timeout=10.0, max_size=64 << 20))
        ctx_task: asyncio.Future[Any] | None = None
        waiters: set[asyncio.Future[Any]] = {connect_task}
        if ctx is not None:
            ctx_task = asyncio.ensure_future(wait_ctx(ctx))
            waiters.add(ctx_task)
        done, _ = await asyncio.wait(waiters, timeout=20.0, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            connect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await connect_task
            return None, CDPError("连接浏览器失败: timeout")
        if ctx_task is not None and ctx_task in done and connect_task not in done:
            connect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await connect_task
            return None, CDPError("连接浏览器失败: context canceled")
        if ctx_task is not None and not ctx_task.done():
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task
        conn = await connect_task
    except Exception as exc:
        return None, CDPError(f"连接浏览器失败: {exc}")
    return WsTransport(conn), None


__all__ = [
    "CDPClient",
    "CDPError",
    "CDPMessage",
    "PipeTransport",
    "WsTransport",
    "ctx_cancelled",
    "ctx_error",
    "dial_docker_cdp",
    "dial_websocket_cdp",
    "maybe_await",
    "new_cdp_client",
    "wait_ctx",
    "wait_timeout_ctx",
]