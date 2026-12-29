"""Runner control socket hub, workspace RPC relay and connect handlers.

``create_app`` wires the Starlette ``WebSocketRoute`` upgrade for GET ``/runners/connect``. The HTTP GET handler remains for non-upgrade clients and answers 401 on bad session tokens or 400 when no WebSocket upgrade was requested.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import threading
import time
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .runner_preview_queue import (
    ERR_RUNNER_PREVIEW_BUSY,
    LEGACY_PREVIEW_CONCURRENCY,
    RunnerPreviewBusyError,
    RunnerPreviewQueue,
    RunnerWorkspaceUnavailableError,
    errRunnerPreviewBusy,
    errRunnerWorkspaceUnavailable,
    preview_request_size,
    preview_workspace,
)

runnerWSPingInterval = 30.0
runnerWSWriteTimeout = 10.0
runnerWSReadTimeout = 75.0
runnerReconnectWait = 5.0
runnerReconnectGrace = 15.0
runnerStartupGrace = 30.0
runnerHandoverDrain = 10.0

RUNNER_WORKSPACE_RELAY_PATH = "/internal/runner-workspace"
runnerWorkspaceRelayPath = RUNNER_WORKSPACE_RELAY_PATH
runnerWorkspaceRelayStream = "application/x-ndjson"
RUNNER_WORKSPACE_RELAY_STREAM = runnerWorkspaceRelayStream
runnerWorkspaceRelayLimit = 24 << 20
RUNNER_WORKSPACE_RELAY_LIMIT = runnerWorkspaceRelayLimit
RUNNER_WS_READ_LIMIT = 20 << 20
RUNNER_PREVIEW_BUSY_CODE = "preview_busy"
RUNNER_TUNNEL_PROTOCOL = "agentflow-preview-h2"
RUNNER_TUNNEL_CONNECTION_HEADER = "Agentflow-Preview-Connection"
RUNNER_SSH_HOST_KEY_PROBE_HEADER = "X-AgentFlow-SSH-Host-Key-Probe"
RUNNER_DOCKER_SANDBOX_LIMITS_HEADER = "X-AgentFlow-Docker-Sandbox-Limits"
RUNNER_PRIVILEGED_SANDBOX_HEADER = "X-AgentFlow-Privileged-Sandbox-Settings"
CONTROL_TOKEN_HEADER = "X-Agentflow-Control-Token"


class _RunnerWSMessageTooBig(Exception):
    """Raised when an inbound runner control frame exceeds the read limit."""


class _RunnerWSClosed(Exception):
    """Raised when the peer closed the WebSocket while awaiting a frame."""


class RunnerWorkspaceContextCanceledError(Exception):
    """Cancellation sentinel error for workspace RPCs."""

    def __init__(self, message: str = "context canceled") -> None:
        super().__init__(message)
        self.message = message


class RunnerWorkspaceDeadlineExceededError(TimeoutError):
    """Deadline-exceeded sentinel error for workspace RPCs."""

    def __init__(self, message: str = "context deadline exceeded") -> None:
        super().__init__(message)
        self.message = message


class RunnerWorkspaceUnavailableTimeoutError(RunnerWorkspaceUnavailableError, TimeoutError):
    """Combine an unavailable error with a caller deadline."""


class RunnerWorkspaceUnavailableCanceledError(
    RunnerWorkspaceUnavailableError, RunnerWorkspaceContextCanceledError
):
    """Combine an unavailable error with caller cancellation."""


def _context_error(ctx: Any) -> BaseException:
    if ctx is not None:
        for name in ("error", "err"):
            getter = getattr(ctx, name, None)
            if not callable(getter):
                continue
            try:
                value = getter()
            except Exception:
                value = None
            if isinstance(value, BaseException):
                if isinstance(value, (TimeoutError, RunnerWorkspaceDeadlineExceededError)) or "deadline" in str(
                    value
                ).lower():
                    return RunnerWorkspaceDeadlineExceededError("context deadline exceeded")
                return RunnerWorkspaceContextCanceledError("context canceled")
            if value:
                if "deadline" in str(value).lower():
                    return RunnerWorkspaceDeadlineExceededError("context deadline exceeded")
                return RunnerWorkspaceContextCanceledError("context canceled")
        if bool(getattr(ctx, "deadline_exceeded", False)):
            return RunnerWorkspaceDeadlineExceededError("context deadline exceeded")
    return RunnerWorkspaceContextCanceledError("context canceled")


def _unavailable_context_error(ctx: Any) -> BaseException:
    cause = _context_error(ctx)
    if isinstance(cause, TimeoutError):
        return RunnerWorkspaceUnavailableTimeoutError("runner workspace unavailable: context deadline exceeded")
    return RunnerWorkspaceUnavailableCanceledError("runner workspace unavailable: context canceled")


def _wire(value: Any) -> Any:
    if value is None:
        return None
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire(item) for key, item in value.items()}
    return value


def _response(*, status: int = 0, payload: Any = None, error: str = "", code: str = "", host_path: str = "") -> Any:
    try:
        from hhcortex.domain.models import RunnerWorkspaceResponse

        return RunnerWorkspaceResponse(
            payload=payload, host_path=host_path, error=error, code=code, status=status
        )
    except Exception:
        return _ResponseFallback(status=status, payload=payload, error=error, code=code, host_path=host_path)


@dataclass
class _ResponseFallback:
    payload: Any = None
    host_path: str = ""
    error: str = ""
    code: str = ""
    status: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.payload is not None:
            out["payload"] = _wire(self.payload)
        if self.host_path != "":
            out["hostPath"] = self.host_path
        if self.error != "":
            out["error"] = self.error
        if self.code != "":
            out["code"] = self.code
        if self.status != 0:
            out["status"] = self.status
        return out


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _constant(name: str, default: str) -> str:
    try:
        from hhcortex.domain import constants

        return str(getattr(constants, name, default))
    except Exception:
        return default


def _request_is_browser_preview(request: Any) -> bool:
    operation = str(_field(request, "operation", "") or "")
    browser = _field(request, "browser")
    if operation != "browser" or browser is None:
        return False
    return str(_field(browser, "operation", "") or "") in ("http", "file")


def _request_is_file_operation(request: Any) -> bool:
    return str(_field(request, "operation", "") or "") in ("tree", "file", "write", "search")


def _request_cancel_with_caller(request: Any) -> bool:
    if _request_is_file_operation(request) or _request_is_browser_preview(request):
        return True
    return is_cancelable_runner_workspace_operation(str(_field(request, "operation", "") or ""))


def is_workspace_checkpoint_transfer_operation(operation: str) -> bool:
    return operation in (
        "checkpoint_export",
        "checkpoint_read",
        "checkpoint_close",
        "checkpoint_upload",
        "checkpoint_append",
        "checkpoint_commit",
    )


def is_cancelable_runner_workspace_operation(operation: str) -> bool:
    return (
        is_workspace_checkpoint_transfer_operation(operation)
        or operation == "checkpoint"
        or operation == "prepare"
        or operation == "preview_service"
        or operation == "root_settings"
        or operation == "workspace_root_settings"
    )


IsWorkspaceCheckpointTransferOperation = is_workspace_checkpoint_transfer_operation
IsCancelableRunnerWorkspaceOperation = is_cancelable_runner_workspace_operation


def _request_to_wire(request: Any) -> Any:
    to_wire = getattr(request, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if isinstance(request, dict):
        return request
    return _wire(request)


@dataclass
class RunnerControlMessage:
    tool_request: Any = None
    tool_response: Any = None
    type: str = ""
    task_id: str = ""
    desired_state: str = ""
    active_task_ids: list[str] | None = None
    request_id: str = ""
    workspace_request: Any = None
    workspace_response: Any = None
    observe_image_build: bool = False
    image_build_progress: Any = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.tool_request is not None:
            out["toolRequest"] = _wire(self.tool_request)
        if self.tool_response is not None:
            out["toolResponse"] = _wire(self.tool_response)
        out["type"] = self.type
        if self.task_id != "":
            out["taskId"] = self.task_id
        if self.desired_state != "":
            out["desiredState"] = self.desired_state
        if self.active_task_ids:
            out["activeTaskIds"] = list(self.active_task_ids)
        if self.request_id != "":
            out["requestId"] = self.request_id
        if self.workspace_request is not None:
            out["workspaceRequest"] = _wire(self.workspace_request)
        if self.workspace_response is not None:
            out["workspaceResponse"] = _wire(self.workspace_response)
        if self.observe_image_build:
            out["observeImageBuild"] = True
        if self.image_build_progress is not None:
            out["imageBuildProgress"] = _wire(self.image_build_progress)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerControlMessage:
        if not isinstance(data, dict):
            return cls()
        return cls(
            tool_request=data.get("toolRequest"),
            tool_response=data.get("toolResponse"),
            type=str(data.get("type") or ""),
            task_id=str(data.get("taskId") or ""),
            desired_state=str(data.get("desiredState") or ""),
            active_task_ids=list(data.get("activeTaskIds") or []) if data.get("activeTaskIds") is not None else None,
            request_id=str(data.get("requestId") or ""),
            workspace_request=data.get("workspaceRequest"),
            workspace_response=data.get("workspaceResponse"),
            observe_image_build=bool(data.get("observeImageBuild")),
            image_build_progress=data.get("imageBuildProgress"),
        )


@dataclass
class RunnerWorkspaceWaiter:
    conn: Any
    future: asyncio.Future
    image_progress: Any = None


def _schedule_awaitable(awaitable: Any, loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Task | None:
    async def _run() -> None:
        with contextlib.suppress(Exception):
            await awaitable

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None and (loop is None or running is loop):
        return running.create_task(_run())
    target = loop
    if target is not None and target.is_running():
        with contextlib.suppress(RuntimeError):
            target.call_soon_threadsafe(lambda: target.create_task(_run()))
        return None
    if inspect.iscoroutine(awaitable):
        awaitable.close()
    return None


def _ws_header(ws: Any, name: str, default: str = "") -> str:
    headers = getattr(ws, "headers", None)
    if headers is not None:
        value = headers.get(name)
        if value is not None:
            return str(value)
    scope = getattr(ws, "scope", None)
    if isinstance(scope, dict):
        wanted = name.lower().encode("latin-1")
        for key, value in scope.get("headers") or []:
            if bytes(key).lower() == wanted:
                return bytes(value).decode("latin-1")
    return default


def _websocket_auth_request(ws: Any) -> Request:
    scope = getattr(ws, "scope", None)
    if isinstance(scope, dict) and scope:
        copied = dict(scope)
        copied["type"] = "http"
        copied.setdefault("method", "GET")
        copied.setdefault("scheme", "http")
        copied.setdefault("http_version", "1.1")
        copied.setdefault("query_string", b"")
        copied.setdefault("path", "/runners/connect")
        return Request(copied)
    headers = getattr(ws, "headers", None)
    raw: list[tuple[bytes, bytes]] = []
    if headers is not None:
        for key, value in headers.items():
            raw.append((str(key).lower().encode("latin-1"), str(value).encode("latin-1")))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "http_version": "1.1",
            "path": "/runners/connect",
            "raw_path": b"/runners/connect",
            "query_string": b"",
            "headers": raw,
        }
    )


async def _safe_ws_close(ws: Any, code: int = 1000, reason: str = "") -> None:
    close = getattr(ws, "close", None)
    if not callable(close):
        return
    try:
        try:
            result = close(code, reason)
        except TypeError:
            try:
                result = close(code)
            except TypeError:
                result = close()
        await asyncio.wait_for(gh.await_maybe(result), timeout=runnerWSWriteTimeout)
    except Exception:
        return


async def _deny_websocket(ws: Any, response: Response) -> None:
    send_denial = getattr(ws, "send_denial_response", None)
    scope = getattr(ws, "scope", None)
    extensions = scope.get("extensions") if isinstance(scope, dict) else None
    if callable(send_denial) and isinstance(extensions, dict) and "websocket.http.response" in extensions:
        try:
            await gh.await_maybe(send_denial(response))
            return
        except Exception:
            pass
    await _safe_ws_close(ws, 1008, "invalid runner session")


async def _read_ws_json(ws: Any) -> Any:
    if ws is None:
        raise _RunnerWSClosed()
    receive = getattr(ws, "receive", None)
    if callable(receive):
        message = await gh.await_maybe(receive())
        if not isinstance(message, dict):
            raise _RunnerWSClosed()
        kind = message.get("type")
        if kind != "websocket.receive":
            raise _RunnerWSClosed()
        text = message.get("text")
        if text is not None:
            if len(text.encode("utf-8")) > RUNNER_WS_READ_LIMIT:
                raise _RunnerWSMessageTooBig()
            return json.loads(text)
        raw_bytes = message.get("bytes")
        if raw_bytes is not None:
            if len(raw_bytes) > RUNNER_WS_READ_LIMIT:
                raise _RunnerWSMessageTooBig()
            return json.loads(bytes(raw_bytes).decode("utf-8"))
        raise _RunnerWSClosed()
    for name in ("receive_json", "read_json"):
        reader = getattr(ws, name, None)
        if callable(reader):
            try:
                return await gh.await_maybe(reader())
            except Exception as exc:
                if type(exc).__name__ in ("WebSocketDisconnect", "ConnectionClosed", "ConnectionClosedOK", "ConnectionClosedError"):
                    raise _RunnerWSClosed() from exc
                raise
    raise _RunnerWSClosed()


async def _put_conn_message(conn: Any, message: RunnerControlMessage | dict[str, Any]) -> None:
    try:
        conn.send.put_nowait(message)
        return
    except asyncio.QueueFull:
        pass
    put = asyncio.create_task(conn.send.put(message))
    done = asyncio.create_task(conn.done.wait())
    try:
        finished, _pending = await asyncio.wait({put, done}, return_when=asyncio.FIRST_COMPLETED)
        for task in (put, done):
            if task not in finished:
                task.cancel()
        for task in (put, done):
            with contextlib.suppress(BaseException):
                await task
    except asyncio.CancelledError:
        put.cancel()
        done.cancel()
        raise


def _field_any(value: Any, *names: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        for name in names:
            if name in value:
                return value[name]
        return default
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _agent_tool_response(*, error: str = "", body: Any = None) -> Any:
    try:
        from hhcortex.domain.models import RunnerToolResponse

        return RunnerToolResponse(body=body, error=error)
    except Exception:
        out: dict[str, Any] = {}
        if body is not None:
            out["body"] = body
        if error != "":
            out["error"] = error
        return out


async def _handle_agent_tool_request(
    message: RunnerControlMessage,
    runner: Any,
    gateway: Any,
    cancel_event: asyncio.Event,
) -> Any:
    tool_request = message.tool_request
    token = str(_field_any(tool_request, "token", default="") or "")
    body_raw = _field_any(tool_request, "body")
    session = None
    found = False
    try:
        from hhcortex.httpapi.agent_tool_session import get_agent_tool_sessions

        result = get_agent_tool_sessions().get(token)
        if isinstance(result, tuple) and len(result) == 2:
            session, found = result
        elif result is not None:
            session, found = result, True
    except Exception:
        session, found = None, False
    runner_id = str(_field_any(runner, "id", "ID", default="") or "")
    if not found or session is None or str(getattr(session, "execution_runner_id", "") or "") != runner_id:
        return _agent_tool_response(error="invalid conversation gateway")
    if isinstance(body_raw, (bytes, bytearray)):
        body_raw = bytes(body_raw).decode("utf-8", errors="replace")
    if isinstance(body_raw, str):
        try:
            request = json.loads(body_raw)
        except ValueError:
            return _agent_tool_response(error="invalid tool request")
    elif isinstance(body_raw, dict):
        request = body_raw
    else:
        return _agent_tool_response(error="invalid tool request")
    if not isinstance(request, dict):
        return _agent_tool_response(error="invalid tool request")
    if cancel_event.is_set():
        return _agent_tool_response()
    rpc = getattr(gateway, "handle_rpc", None) or getattr(gateway, "handleRPC", None)
    if not callable(rpc) and callable(gateway):
        rpc = gateway
    if not callable(rpc):
        return _agent_tool_response(error="agent tool gateway unavailable")
    try:
        response = await gh.await_maybe(rpc(session, request, cancel_event))
    except Exception as exc:
        return _agent_tool_response(error=str(exc) or "agent tool gateway error")
    return _agent_tool_response(body=response)


class RunnerPreviewTunnel:
    """Preview tunnel bound to one control connection.

    ``round_trip`` may be injected by runtimes that have an HTTP/2-over-
    WebSocket client; without it requests fail with the unavailable error.
    """

    def __init__(self, conn: Any = None, round_trip: Any = None) -> None:
        self.conn = conn
        self.round_trip = round_trip
        self.queue = RunnerPreviewQueue()
        self.done = asyncio.Event()

    def close(self) -> None:
        self.done.set()
        close = getattr(self.conn, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()

    async def request(self, ctx: Any, request: Any) -> tuple[Any, str, Any]:
        closed = self.done
        try:
            release = await self.queue.acquire(
                ctx,
                closed,
                preview_workspace(request),
                preview_request_size(request),
                _tunnel_concurrency(),
            )
        except RunnerPreviewBusyError as exc:
            return _empty_browser_state(), "", exc
        except RunnerWorkspaceUnavailableError as exc:
            return _empty_browser_state(), "", exc
        try:
            if self.round_trip is None:
                return _empty_browser_state(), "", errRunnerWorkspaceUnavailable
            data = json.dumps(_request_to_wire(request), ensure_ascii=False).encode("utf-8")
            result = await gh.await_maybe(self.round_trip(data))
            if isinstance(result, tuple) and len(result) == 2:
                state, error = result
                return state, str(error or ""), None
            return result, "", None
        except Exception as exc:
            return _empty_browser_state(), "", exc
        finally:
            release()


def _tunnel_concurrency() -> int:
    try:
        from hhcortex.preview.runner_tunnel import RUNNER_TUNNEL_CONCURRENCY

        return int(RUNNER_TUNNEL_CONCURRENCY)
    except Exception:
        return 12


def _empty_browser_state() -> Any:
    try:
        from hhcortex.domain.models import BrowserState

        return BrowserState()
    except Exception:
        return {}


class RunnerControlConn:
    def __init__(
        self,
        runner_id: str,
        owner_user_id: int = 0,
        ws: Any = None,
        *,
        supports_ssh_host_key_probe: bool = False,
        supports_docker_sandbox_limits: bool = False,
        supports_privileged_sandbox: bool = False,
    ) -> None:
        self.runner_id = runner_id
        self.owner_user_id = int(owner_user_id or 0)
        self.supports_ssh_host_key_probe = supports_ssh_host_key_probe
        self.supports_docker_sandbox_limits = supports_docker_sandbox_limits
        self.supports_privileged_sandbox = supports_privileged_sandbox
        self.ws = ws
        self.send: asyncio.Queue[RunnerControlMessage | dict[str, Any]] = asyncio.Queue(maxsize=64)
        self.done = asyncio.Event()
        self._closed = False
        self.legacy_preview = RunnerPreviewQueue()
        self.preview: RunnerPreviewTunnel | None = None
        self.preview_connection = ""
        self.subprotocol = ""
        self.loop: asyncio.AbstractEventLoop | None = None
        self._close_task: asyncio.Task | None = None
        with contextlib.suppress(RuntimeError):
            self.loop = asyncio.get_running_loop()

    @property
    def ownerUserID(self) -> int:
        return self.owner_user_id

    @property
    def supportsSSHHostKeyProbe(self) -> bool:
        return self.supports_ssh_host_key_probe

    @property
    def supportsDockerSandboxLimits(self) -> bool:
        return self.supports_docker_sandbox_limits

    @property
    def supportsPrivilegedSandbox(self) -> bool:
        return self.supports_privileged_sandbox

    @property
    def legacyPreview(self) -> RunnerPreviewQueue:
        return self.legacy_preview

    @property
    def previewConnection(self) -> str:
        return self.preview_connection

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.done.set()
        ws = self.ws
        if ws is None:
            return
        close = getattr(ws, "close", None)
        if not callable(close):
            return
        try:
            result = close()
        except Exception:
            return
        if not inspect.isawaitable(result):
            return
        self._close_task = _schedule_awaitable(result, self.loop)

    def closed(self) -> bool:
        return self._closed or self.done.is_set()

    async def _write_message(self, message: RunnerControlMessage | dict[str, Any]) -> None:
        ws = self.ws
        if ws is None:
            return
        send_json = getattr(ws, "send_json", None) or getattr(ws, "write_json", None)
        if not callable(send_json):
            return
        try:
            payload = message.to_wire() if isinstance(message, RunnerControlMessage) else message
            await asyncio.wait_for(gh.await_maybe(send_json(payload)), timeout=runnerWSWriteTimeout)
        except Exception:
            self.close()

    async def _ping(self) -> None:
        ws = self.ws
        ping = getattr(ws, "ping", None)
        if ws is None or not callable(ping):
            return
        try:
            await asyncio.wait_for(gh.await_maybe(ping()), timeout=runnerWSWriteTimeout)
        except Exception:
            self.close()

    async def write_loop(self) -> None:
        while not self.closed():
            get_task = asyncio.create_task(self._next_send())
            done_task = asyncio.create_task(self.done.wait())
            try:
                finished, _pending = await asyncio.wait(
                    {get_task, done_task}, timeout=runnerWSPingInterval, return_when=asyncio.FIRST_COMPLETED
                )
            except asyncio.CancelledError:
                get_task.cancel()
                done_task.cancel()
                with contextlib.suppress(BaseException):
                    await get_task
                with contextlib.suppress(BaseException):
                    await done_task
                return
            if done_task in finished:
                get_task.cancel()
                with contextlib.suppress(BaseException):
                    await get_task
                return
            if get_task in finished:
                done_task.cancel()
                with contextlib.suppress(BaseException):
                    await done_task
                try:
                    message = get_task.result()
                except BaseException:
                    return
                await self._write_message(message)
                continue
            get_task.cancel()
            done_task.cancel()
            with contextlib.suppress(BaseException):
                await get_task
            with contextlib.suppress(BaseException):
                await done_task
            await self._ping()

    async def _next_send(self) -> RunnerControlMessage | dict[str, Any]:
        return await self.send.get()

    async def read_loop(
        self,
        runner: Any,
        hub: RunnerControlHub,
        *,
        task_lookup: Any = None,
        agent_tool_gateway: Any = None,
    ) -> None:
        """Read and dispatch runner control messages until the socket closes."""
        tool_cancels: dict[str, tuple[asyncio.Event, asyncio.Task[Any] | None]] = {}
        try:
            while not self.closed():
                try:
                    raw = await asyncio.wait_for(_read_ws_json(self.ws), timeout=runnerWSReadTimeout)
                except _RunnerWSClosed:
                    return
                except TimeoutError:
                    await _safe_ws_close(self.ws, 1001, "read timeout")
                    return
                except _RunnerWSMessageTooBig:
                    await _safe_ws_close(self.ws, 1009, "message too big")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Gorilla ReadJSON errors (bad JSON, peer close, read
                    # deadline) all terminate the read loop.
                    return
                if self.closed():
                    return
                try:
                    message = raw if isinstance(raw, RunnerControlMessage) else RunnerControlMessage.from_wire(raw)
                except Exception:
                    return
                if message.type == "agent_tool.cancel":
                    entry = tool_cancels.get(message.request_id)
                    if entry is not None:
                        stop_event, task = entry
                        stop_event.set()
                        if task is not None and not task.done():
                            task.cancel()
                    continue
                if message.type == "agent_tool.request" and message.tool_request is not None:
                    if message.request_id in tool_cancels:
                        continue
                    stop_event = asyncio.Event()
                    task: asyncio.Task[Any] | None = None

                    async def handle_tool_request(
                        request_message: RunnerControlMessage = message,
                        cancel_event: asyncio.Event = stop_event,
                    ) -> None:
                        try:
                            result = await _handle_agent_tool_request(
                                request_message, runner, agent_tool_gateway, cancel_event
                            )
                            if cancel_event.is_set() or self.closed():
                                return
                            await _put_conn_message(
                                self,
                                RunnerControlMessage(
                                    type="agent_tool.response",
                                    request_id=request_message.request_id,
                                    tool_response=result,
                                ),
                            )
                        finally:
                            tool_cancels.pop(request_message.request_id, None)

                    task = asyncio.create_task(handle_tool_request())
                    tool_cancels[message.request_id] = (stop_event, task)
                    continue
                if message.type == "hello":
                    getter = task_lookup or getattr(hub, "runner_task_lookup", None)
                    await hub.reconcile_hello_tasks_async(self, message, getter)
                    continue
                hub.handle_control_message(self, runner, message)
        finally:
            pending_tools: list[asyncio.Task[Any]] = []
            for stop_event, task in list(tool_cancels.values()):
                stop_event.set()
                if task is not None and not task.done():
                    task.cancel()
                    pending_tools.append(task)
            tool_cancels.clear()
            if pending_tools:
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*pending_tools, return_exceptions=True)


class RunnerControlHub:
    def __init__(self) -> None:
        self.mu = threading.RLock()
        self.conns: dict[str, RunnerControlConn] = {}
        self.pending: dict[str, RunnerWorkspaceWaiter] = {}
        self.next_id = 0
        self.dropped: dict[str, float] = {}
        self.started_at = time.monotonic()
        self.successor: Any = None
        self.handed_over = False
        self.ssh_host_lookup: Any = None
        self.reconnect_wait = runnerReconnectWait
        self.reconnect_grace = runnerReconnectGrace
        self.startup_grace = runnerStartupGrace
        self.handover_drain = runnerHandoverDrain
        self._registered_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._handover_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()

    # -- registry ------------------------------------------------------------

    def _signal_registered(self) -> None:
        waiters = self._registered_waiters
        self._registered_waiters = []
        for loop, event in waiters:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def _registered_event(self) -> asyncio.Event:
        event = asyncio.Event()
        loop = asyncio.get_running_loop()
        with self.mu:
            self._registered_waiters.append((loop, event))
        return event

    def register(
        self,
        runner: Any,
        ws: Any = None,
        supports_ssh_host_key_probe: bool = False,
        supports_docker_sandbox_limits: bool = False,
        supports_privileged_sandbox: bool = False,
    ) -> RunnerControlConn:
        runner_id = str(_field(runner, "id", "") or "")
        owner_user_id = int(_field(runner, "owner_user_id", 0) or 0)
        conn = RunnerControlConn(
            runner_id,
            owner_user_id,
            ws,
            supports_ssh_host_key_probe=supports_ssh_host_key_probe,
            supports_docker_sandbox_limits=supports_docker_sandbox_limits,
            supports_privileged_sandbox=supports_privileged_sandbox,
        )
        with self.mu:
            old = self.conns.get(runner_id)
            self.conns[runner_id] = conn
            self._signal_registered()
        if old is not None and old is not conn:
            old.close()
        return conn

    def unregister(self, conn: RunnerControlConn) -> None:
        with self.mu:
            if self.conns.get(conn.runner_id) is conn:
                self.conns.pop(conn.runner_id, None)
                self.dropped[conn.runner_id] = time.monotonic()
        conn.close()

    def close_all(self) -> None:
        with self.mu:
            conns = list(self.conns.values())
            now = time.monotonic()
            for runner_id in self.conns:
                self.dropped[runner_id] = now
        for conn in conns:
            conn.close()

    def hand_over(self, successor: Any = None) -> None:
        with self.mu:
            self.handed_over = True
            if successor is not None:
                self.successor = successor
            drain = self.handover_drain
        try:
            self._handover_task = asyncio.get_running_loop().create_task(self.close_when_idle(drain))
        except RuntimeError:
            self.close_all()

    def handOver(self, successor: Any = None) -> None:
        self.hand_over(successor)

    async def close_when_idle(self, limit: float) -> None:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            with self.mu:
                busy = len(self.pending)
                for conn in self.conns.values():
                    if conn.preview is not None:
                        client = getattr(conn.preview, "client", None)
                        state = getattr(client, "state", None)
                        busy += int(getattr(state, "streams_active", 0) or 0)
            if busy == 0:
                break
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                return
        self.close_all()

    # -- workspace RPC -------------------------------------------------------

    async def request_workspace(self, *args: Any, **kwargs: Any) -> Any:
        """Request a transient workspace RPC on a runner control socket.

        Accepts ``(runner_id, request)``, ``(ctx, runner_id, request)`` and an
        optional ``timeout`` argument/keyword for compatibility with callers.
        """
        ctx: Any = kwargs.pop("ctx", None)
        runner_id = kwargs.pop("runner_id", "")
        request = kwargs.pop("request", None)
        may_relay = kwargs.pop("may_relay", True)
        expect_reconnect = kwargs.pop("expect_reconnect", None)
        timeout = kwargs.pop("timeout", None)
        positional = list(args)
        if positional and not isinstance(positional[0], str) and request is None:
            ctx = positional.pop(0)
        if positional and runner_id == "":
            runner_id = str(positional.pop(0) or "")
        if positional and request is None:
            request = positional.pop(0)
        if positional:
            timeout = positional.pop(0)
        if request is None:
            raise TypeError("request_workspace requires a request")
        operation = str(_field(request, "operation", "") or "")
        if expect_reconnect is None:
            expect_reconnect = operation == "workspace_root_settings"
        if timeout is not None:
            return await asyncio.wait_for(
                self._request(ctx, str(runner_id), request, bool(may_relay), bool(expect_reconnect)),
                timeout=float(timeout),
            )
        return await self._request(ctx, str(runner_id), request, bool(may_relay), bool(expect_reconnect))

    async def requestRelayed(self, ctx: Any, runner_id: str, request: Any) -> Any:
        return await self.request_relayed(ctx, runner_id, request)

    async def request_relayed(self, ctx: Any, runner_id: str, request: Any) -> Any:
        return await self._request(ctx, str(runner_id), request, False, True)

    async def _request(
        self, ctx: Any, runner_id: str, request: Any, may_relay: bool, expect_reconnect: bool
    ) -> Any:
        if runner_id == "":
            raise errRunnerWorkspaceUnavailable
        wait_until: float | None = None
        for _attempt in range(4):
            conn, relay = await self._conn_for(ctx, runner_id, may_relay, expect_reconnect, wait_until)
            if relay is not None:
                return await gh.await_maybe(relay(ctx, runner_id, request))
            if conn is None:
                raise errRunnerWorkspaceUnavailable
            if _request_is_browser_preview(request):
                response, sent, err = await self.send_legacy_preview(ctx, conn, request)
            elif _request_is_file_operation(request):
                response, sent, err = await self.send_workspace_file(ctx, conn, request)
            else:
                response, sent, err = await self._send(ctx, conn, request)
            if sent or not isinstance(err, RunnerWorkspaceUnavailableError):
                if err is not None:
                    raise err
                return response
            # The socket closed before the request left: look up its replacement.
            expect_reconnect = True
        raise errRunnerWorkspaceUnavailable

    async def _conn_for(
        self,
        ctx: Any,
        runner_id: str,
        may_relay: bool,
        expect_reconnect: bool,
        wait_until: float | None,
    ) -> tuple[RunnerControlConn | None, Any]:
        wait_until_box = wait_until
        while True:
            with self.mu:
                if may_relay and self.handed_over and self.successor is not None:
                    return None, self.successor
                conn = self.conns.get(runner_id)
                if conn is not None and not conn.closed():
                    return conn, None
                now = time.monotonic()
                if wait_until_box is None:
                    if not expect_reconnect and not self._reconnect_expected(runner_id, now):
                        return None, None
                    wait = self.reconnect_wait
                    if not may_relay or now - self.started_at < self.startup_grace:
                        wait += self.handover_drain
                    wait_until_box = now + wait
                remaining = wait_until_box - now
            if remaining <= 0:
                return None, None
            event = self._registered_event()
            if _is_cancelled(ctx):
                raise _unavailable_context_error(ctx)
            reg_wait = asyncio.create_task(event.wait())
            timeout_wait = asyncio.create_task(asyncio.sleep(remaining))
            cancel_wait: asyncio.Task | None = _ctx_wait_task(ctx)
            waits: set[asyncio.Task] = {reg_wait, timeout_wait}
            if cancel_wait is not None:
                waits.add(cancel_wait)
            try:
                done, _pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in waits:
                    if not task.done():
                        task.cancel()
                for task in waits:
                    with contextlib.suppress(BaseException):
                        await task
            if cancel_wait is not None and cancel_wait in done:
                raise _unavailable_context_error(ctx)
            if timeout_wait in done and reg_wait not in done:
                return None, None
            # registered: loop and re-check.

    def _reconnect_expected(self, runner_id: str, now: float) -> bool:
        if now - self.started_at < self.startup_grace:
            return True
        dropped = self.dropped.get(runner_id)
        return dropped is not None and now - dropped < self.reconnect_grace

    def _next_request_id(self) -> str:
        with self.mu:
            self.next_id += 1
            return f"workspace-{self.next_id}"

    async def _workspace_ssh_known_hosts(self, ctx: Any, request: Any) -> Any:
        try:
            from hhcortex.gitwork import ssh as gitssh

            preparation_keys = None
            prep = _field(request, "preparation_invocation")
            if prep is not None:
                preparation_keys = _field(prep, "git_ssh_keys")
            conversation_keys = None
            if str(_field(request, "operation", "") or "") == "conversation_process":
                raw = _field(request, "conversation")
                if isinstance(raw, (bytes, bytearray)):
                    raw = bytes(raw).decode("utf-8", errors="replace")
                if isinstance(raw, str) and raw:
                    with contextlib.suppress(Exception):
                        decoded = json.loads(raw)
                        if (
                            isinstance(decoded, dict)
                            and decoded.get("operation") == "start"
                            and isinstance(decoded.get("command"), dict)
                        ):
                            creds = decoded["command"].get("credentials") or {}
                            if isinstance(creds, dict):
                                conversation_keys = creds.get("GitSSHHostKeys")
                                if conversation_keys is None:
                                    conversation_keys = creds.get("gitSshHostKeys")
                                if conversation_keys is None:
                                    for key, value in creds.items():
                                        if str(key).casefold() == "gitsshhostkeys":
                                            conversation_keys = value
                                            break
            key_sets = (
                preparation_keys or {},
                _field(request, "terminal_git_ssh_keys") or {},
                conversation_keys or {},
            )
            gitctx: Any = None
            lookup = self.ssh_host_lookup or getattr(self, "sshHostLookup", None)
            if lookup is not None:
                scopes = gitssh.ssh_known_host_scopes(list(key_sets))
                if scopes:
                    data: Any = b""
                    error: Any = None
                    try:
                        try:
                            loaded = lookup(scopes)
                        except TypeError:
                            loaded = lookup(ctx, scopes)
                        loaded = await gh.await_maybe(loaded)
                    except Exception as exc:
                        error = exc
                    else:
                        if isinstance(loaded, tuple) and len(loaded) == 2:
                            data, error = loaded
                        else:
                            data = loaded or b""
                    gitctx = gitssh.with_ssh_known_hosts_lookup(
                        None, lambda _ctx, _scopes: (data, error)
                    )
            return gitssh.ssh_known_hosts_for_keys(gitctx, *key_sets)
        except Exception:
            return None

    async def _send(
        self, ctx: Any, conn: RunnerControlConn, request: Any
    ) -> tuple[Any, bool, BaseException | None]:
        sandbox = _field(request, "sandbox")
        if sandbox is not None:
            profile = _field(sandbox, "profile")
            if profile is not None:
                if bool(_field(profile, "privileged", False)) and not conn.supports_privileged_sandbox:
                    return (
                        _response(
                            status=409,
                            code=_constant("WorkspaceErrorConversationSetup", "conversation_workspace_setup"),
                            error=_constant(
                                "RunnerPrivilegedSandboxUpgradeMessage",
                                "特权 Docker 沙箱需要 Runner 0.13.2 或更新版本，请先升级执行机器",
                            ),
                        ),
                        False,
                        None,
                    )
                has_limits = getattr(profile, "has_cpu_memory_limits", None)
                if callable(has_limits):
                    limited = bool(has_limits())
                else:
                    limited = bool(
                        _field(profile, "cpu_millicores", 0)
                        or _field(profile, "memory_mib", 0)
                        or _field(profile, "cpu_limit", "")
                        or _field(profile, "memory_limit", "")
                    )
                if limited and not conn.supports_docker_sandbox_limits:
                    return (
                        _response(
                            status=409,
                            code=_constant("WorkspaceErrorConversationSetup", "conversation_workspace_setup"),
                            error=_constant(
                                "RunnerDockerSandboxLimitsUpgradeMessage",
                                "配置了 CPU 或内存上限的 Docker 沙箱需要 Runner 0.12.6 或更新版本，请先升级执行机器",
                            ),
                        ),
                        False,
                        None,
                    )
        operation = str(_field(request, "operation", "") or "")
        if operation == "ssh_host_key_probe":
            owner = int(_field(request, "ssh_host_key_owner_id", 0) or 0)
            if owner <= 0 or owner != conn.owner_user_id:
                return (
                    _response(status=409, error="执行机器绑定已变更，请刷新后重试"),
                    False,
                    None,
                )
            if not conn.supports_ssh_host_key_probe:
                return (
                    _response(status=409, error="该执行机器暂不支持读取 SSH 主机公钥，请升级 Runner 或手动录入"),
                    False,
                    None,
                )
            with contextlib.suppress(Exception):
                request.ssh_host_key_owner_id = 0
        if operation == "workspace_root_settings":
            owner = int(_field(request, "workspace_root_owner_id", 0) or 0)
            if owner <= 0 or owner != conn.owner_user_id:
                return (
                    _response(status=409, error="执行机器绑定已变更，请刷新后重试"),
                    False,
                    None,
                )
            with contextlib.suppress(Exception):
                request.workspace_root_owner_id = 0
        pins = await self._workspace_ssh_known_hosts(ctx, request)
        if pins is not None:
            with contextlib.suppress(Exception):
                request.git_ssh_known_hosts = pins
        observer = None
        try:
            from hhcortex.runtime.docker_build_progress import docker_build_progress_observer

            observer = docker_build_progress_observer(ctx)
        except Exception:
            observer = None
        request_id = self._next_request_id()
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        waiter = RunnerWorkspaceWaiter(conn=conn, future=future, image_progress=observer)
        with self.mu:
            self.pending[request_id] = waiter
        try:
            if conn.closed():
                return _response(), False, errRunnerWorkspaceUnavailable
            message = RunnerControlMessage(
                type="workspace.request",
                request_id=request_id,
                workspace_request=request,
                observe_image_build=observer is not None,
            )
            if conn.loop is None:
                with contextlib.suppress(RuntimeError):
                    conn.loop = asyncio.get_running_loop()
            send_task = asyncio.create_task(self._put_message(conn, message))
            done_task = asyncio.create_task(conn.done.wait())
            send_cancel_task: asyncio.Task | None = _ctx_wait_task(ctx)
            send_waits: set[asyncio.Task] = {send_task, done_task}
            if send_cancel_task is not None:
                send_waits.add(send_cancel_task)
            try:
                done, _pending = await asyncio.wait(
                    send_waits, return_when=asyncio.FIRST_COMPLETED
                )
            except asyncio.CancelledError:
                for task in send_waits:
                    if not task.done():
                        task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*send_waits, return_exceptions=True)
                raise
            if send_task in done:
                for task in send_waits:
                    if task is not send_task and not task.done():
                        task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(
                        *(task for task in send_waits if task is not send_task), return_exceptions=True
                    )
                exc = send_task.exception()
                if exc is not None:
                    if isinstance(exc, RunnerWorkspaceUnavailableError):
                        return _response(), False, exc
                    return _response(), False, exc
            elif done_task in done:
                for task in send_waits:
                    if not task.done():
                        task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*send_waits, return_exceptions=True)
                return _response(), False, errRunnerWorkspaceUnavailable
            elif send_cancel_task is not None and send_cancel_task in done:
                send_task.cancel()
                done_task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*send_waits, return_exceptions=True)
                return _response(), False, _context_error(ctx)
            else:
                for task in send_waits:
                    if not task.done():
                        task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*send_waits, return_exceptions=True)
                return _response(), False, errRunnerWorkspaceUnavailable
            result_task = asyncio.ensure_future(future)
            wait_done = asyncio.create_task(conn.done.wait())
            cancel_task: asyncio.Task | None = _ctx_wait_task(ctx)
            wait_set: set[asyncio.Task] = {result_task, wait_done}
            if cancel_task is not None:
                wait_set.add(cancel_task)
            try:
                completed, _pending = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                for task in wait_set:
                    if not task.done():
                        task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*wait_set, return_exceptions=True)
                if _request_cancel_with_caller(request):
                    self._queue_cancel(conn, request_id)
                raise
            for task in wait_set:
                if not task.done():
                    task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(*wait_set, return_exceptions=True)
            if result_task in completed:
                return future.result(), True, None
            if cancel_task is not None and cancel_task in completed:
                if _request_cancel_with_caller(request):
                    self._queue_cancel(conn, request_id)
                return _response(), True, _context_error(ctx)
            return _response(), True, errRunnerWorkspaceUnavailable
        finally:
            with self.mu:
                self.pending.pop(request_id, None)

    async def _put_message(self, conn: RunnerControlConn, message: Any) -> None:
        put = asyncio.create_task(conn.send.put(message))
        done = asyncio.create_task(conn.done.wait())
        try:
            finished, pending = await asyncio.wait({put, done}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if done in finished and put not in finished:
                raise errRunnerWorkspaceUnavailable
        except asyncio.CancelledError:
            put.cancel()
            done.cancel()
            raise

    def _queue_cancel(self, conn: RunnerControlConn, request_id: str) -> None:
        message = RunnerControlMessage(type="workspace.cancel", request_id=request_id)
        if conn.closed():
            return
        try:
            conn.send.put_nowait(message)
            return
        except asyncio.QueueFull:
            pass
        try:
            task = asyncio.get_running_loop().create_task(self._deliver_cancel(conn, message))
        except RuntimeError:
            return
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        conn.loop_task = task

    async def _deliver_cancel(self, conn: RunnerControlConn, message: Any) -> None:
        put = asyncio.create_task(conn.send.put(message))
        done = asyncio.create_task(conn.done.wait())
        try:
            finished, pending = await asyncio.wait({put, done}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if done in finished and put not in finished:
                return
        except asyncio.CancelledError:
            for task in (put, done):
                if not task.done():
                    task.cancel()
            await asyncio.gather(put, done, return_exceptions=True)
            raise

    async def _deliver_later(self, conn: RunnerControlConn, message: Any, seconds: float) -> None:
        try:
            await asyncio.wait_for(conn.send.put(message), timeout=seconds)
        except (TimeoutError, asyncio.CancelledError):
            return

    async def send_workspace_file(
        self, ctx: Any, conn: RunnerControlConn, request: Any
    ) -> tuple[Any, bool, BaseException | None]:
        while not _is_cancelled(ctx):
            response, sent, err = await self._send(ctx, conn, request)
            if err is not None or sent is False or not _workspace_at_capacity(response):
                return response, sent, err
            if conn.closed():
                return _response(), False, errRunnerWorkspaceUnavailable
            sleep_task = asyncio.create_task(asyncio.sleep(0.2))
            cancel_task = _ctx_wait_task(ctx)
            waits: set[asyncio.Task] = {sleep_task}
            if cancel_task is not None:
                waits.add(cancel_task)
            done, _pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            for task in waits:
                if not task.done():
                    task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(*waits, return_exceptions=True)
            if conn.closed():
                return _response(), False, errRunnerWorkspaceUnavailable
            if cancel_task is not None and cancel_task in done:
                return _response(), False, _context_error(ctx)
        return _response(), False, _context_error(ctx)

    async def send_legacy_preview(
        self, ctx: Any, conn: RunnerControlConn, request: Any
    ) -> tuple[Any, bool, BaseException | None]:
        closed = conn.done
        try:
            release = await conn.legacy_preview.acquire(
                ctx,
                closed,
                preview_workspace(request),
                preview_request_size(request),
                LEGACY_PREVIEW_CONCURRENCY,
            )
        except RunnerPreviewBusyError:
            return _preview_busy_response(), False, None
        try:
            deadline = time.monotonic() + 5.0
            while True:
                response, sent, err = await self._send(ctx, conn, request)
                if err is not None or sent is False or not _workspace_at_capacity(response):
                    return response, sent, err
                if time.monotonic() >= deadline:
                    return _preview_busy_response(), True, None
                try:
                    await asyncio.wait_for(asyncio.shield(closed.wait()), timeout=0.2)
                    return _response(), False, errRunnerWorkspaceUnavailable
                except TimeoutError:
                    continue
        finally:
            release()

    def report_image_build(
        self, conn: RunnerControlConn, request_id: str, progress: Any
    ) -> None:
        with self.mu:
            waiter = self.pending.get(request_id)
        if waiter is not None and waiter.conn is conn and callable(waiter.image_progress):
            with contextlib.suppress(Exception):
                waiter.image_progress(progress)

    def reportImageBuild(
        self, conn: RunnerControlConn, request_id: str, progress: Any
    ) -> None:
        self.report_image_build(conn, request_id, progress)

    def handle_control_message(self, conn: RunnerControlConn, runner: Any, raw: Any) -> None:
        """Process one decoded runner control message."""
        if isinstance(raw, RunnerControlMessage):
            message = raw
        elif isinstance(raw, dict):
            message = RunnerControlMessage.from_wire(raw)
        else:
            return
        if message.type == "workspace.response" and message.workspace_response is not None:
            self.resolve_workspace(conn, message.request_id, message.workspace_response)
            return
        if message.type == "workspace.image_progress" and message.image_build_progress is not None:
            progress = message.image_build_progress
            if isinstance(progress, dict):
                progress = _progress_from_wire(progress)
            self.report_image_build(conn, message.request_id, progress)
            return
        if message.type == "hello":
            self.reconcile_hello_tasks(conn, runner, message)
            return

    def reconcile_hello_tasks(self, conn: RunnerControlConn, runner: Any, message: Any) -> None:
        active_ids = list(getattr(message, "active_task_ids", None) or [])
        if not active_ids:
            return
        getter = getattr(self, "runner_task_lookup", None)
        if not callable(getter):
            return
        for task_id in active_ids:
            try:
                task = getter(str(task_id))
            except Exception:
                continue
            if inspect.isawaitable(task):
                task.close()
                continue
            self._apply_hello_task(conn, task)

    async def reconcile_hello_tasks_async(
        self, conn: RunnerControlConn, message: Any, getter: Any = None
    ) -> None:
        active_ids = list(getattr(message, "active_task_ids", None) or [])
        if not active_ids:
            return
        lookup = getter if callable(getter) else getattr(self, "runner_task_lookup", None)
        if not callable(lookup):
            return
        for task_id in active_ids:
            try:
                task = await gh.await_maybe(lookup(str(task_id)))
            except Exception:
                continue
            self._apply_hello_task(conn, task)

    def _apply_hello_task(self, conn: RunnerControlConn, task: Any) -> None:
        if task is None:
            return
        desired = str(getattr(task, "desired_state", "") or "")
        if (
            str(getattr(task, "lease_owner", "") or "") == conn.runner_id
            and desired != ""
            and desired == _constant("RunnerTaskDesiredCancel", "cancel")
        ):
            self.send_control(conn.runner_id, str(getattr(task, "id", "") or ""), desired)

    def resolve_workspace(self, conn: RunnerControlConn, request_id: str, response: Any) -> None:
        with self.mu:
            waiter = self.pending.get(request_id)
        if waiter is None or waiter.conn is not conn:
            return
        if not waiter.future.done():
            waiter.future.set_result(response)

    # -- control messages ----------------------------------------------------

    def send_control(self, runner_id: str, task_id: str, desired_state: str) -> None:
        if runner_id == "" or task_id == "" or desired_state == "":
            return
        self.send_message(
            runner_id,
            RunnerControlMessage(type="task.control", task_id=task_id, desired_state=desired_state),
        )

    def sendControl(self, runner_id: str, task_id: str, desired_state: str) -> None:
        self.send_control(runner_id, task_id, desired_state)

    def send_message(self, runner_id: str, message: RunnerControlMessage | dict[str, Any]) -> None:
        with self.mu:
            conn = self.conns.get(runner_id)
        if conn is None or conn.closed():
            return
        try:
            conn.send.put_nowait(message)
            return
        except asyncio.QueueFull:
            pass
        task = asyncio.create_task(self._deliver_later(conn, message, 1.0))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def sendMessage(self, runner_id: str, message: Any) -> None:
        self.send_message(runner_id, message)

    def preview_tunnel(self, target: Any) -> RunnerPreviewTunnel | None:
        runner_id = _runner_id_from(target)
        if runner_id == "":
            return None
        with self.mu:
            conn = self.conns.get(runner_id)
            if conn is None or conn.closed() or self.handed_over or conn.preview is None:
                return None
            tunnel = conn.preview
            if getattr(tunnel, "done", None) is not None and tunnel.done.is_set():
                return None
            return tunnel

    def previewTunnel(self, target: Any) -> RunnerPreviewTunnel | None:
        return self.preview_tunnel(target)


def _runner_id_from(target: Any) -> str:
    if target is None:
        return ""
    if isinstance(target, str):
        return target
    for name in ("execution_runner_id", "executionRunnerID", "runner_id", "runnerId"):
        value = getattr(target, name, None)
        if isinstance(value, str) and value:
            return value
    if isinstance(target, dict):
        for name in ("execution_runner_id", "executionRunnerId", "runner_id", "runnerId"):
            value = target.get(name)
            if isinstance(value, str) and value:
                return value
    nested = getattr(target, "execution_context", None)
    if nested is not None and nested is not target:
        return _runner_id_from(nested)
    return ""


def _runner_id(runner_id: Any) -> str:
    return str(runner_id or "")


def _workspace_at_capacity(response: Any) -> bool:
    return int(_field(response, "status", 0) or 0) == 429 and str(_field(response, "error", "") or "") == (
        "too many workspace requests"
    )





def _preview_busy_response() -> Any:
    return _response(
        status=503,
        code=RUNNER_PREVIEW_BUSY_CODE,
        error=str(ERR_RUNNER_PREVIEW_BUSY),
    )


def _is_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for name in ("is_set", "is_cancelled", "cancelled"):
        fn = getattr(ctx, name, None)
        if not callable(fn):
            continue
        try:
            if fn():
                return True
        except Exception:
            continue
    return False


def _ctx_wait_task(ctx: Any) -> asyncio.Task | None:
    if ctx is None:
        return None
    wait = getattr(ctx, "wait", None)
    if not callable(wait):
        return None
    try:
        value = wait()
    except Exception:
        return None
    if inspect.isawaitable(value):
        try:
            return asyncio.ensure_future(value)
        except Exception:
            value.close() if inspect.iscoroutine(value) else None
            return None
    return None


def stream_response_error(status: int, message: str) -> Response:
    return gh.json_response({"error": message}, status)


async def _read_limited_json(request: Request, limit: int) -> Any:
    body = await request.body()
    if len(body) > limit:
        raise ValueError("request body too large")
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        raise ValueError("empty body")
    return json.loads(text)


def _relay_request(request_wire: Any, runner_id: str) -> dict[str, Any]:
    return {"runnerId": runner_id, "request": request_wire}


def handle_runner_workspace_relay(engine: Any, hub: RunnerControlHub) -> Any:
    """Build the HTTP handler for POST /internal/runner-workspace."""

    async def handler(request: Request) -> Response:
        token_ok = getattr(engine, "service_token_ok", None) or getattr(engine, "ServiceTokenOK", None)
        if engine is None or not callable(token_ok) or not bool(token_ok(gh.header(request, CONTROL_TOKEN_HEADER))):
            return gh.json_response({"error": "unauthorized"}, 401)
        try:
            payload = await _read_limited_json(request, runnerWorkspaceRelayLimit)
        except Exception:
            return gh.json_response({"error": "invalid request"}, 400)
        if not isinstance(payload, dict) or str(payload.get("runnerId") or "").strip() == "":
            return gh.json_response({"error": "invalid request"}, 400)
        runner_id = str(payload.get("runnerId") or "").strip()
        raw_request = payload.get("request")
        request_obj = _request_from_wire(raw_request)
        if gh.header(request, "Accept") == runnerWorkspaceRelayStream:
            return await _stream_relay(hub, runner_id, request_obj, None)
        try:
            response = await hub.request_relayed(None, runner_id, request_obj)
        except TimeoutError as exc:
            return gh.json_response({"error": str(exc) or "context deadline exceeded"}, 504)
        except Exception as exc:
            status = 504 if isinstance(exc, TimeoutError) else 503
            return gh.json_response({"error": str(exc)}, status)
        return gh.json_response(_wire(response))

    return handler


def _request_from_wire(raw: Any) -> Any:
    try:
        from hhcortex.domain.models import RunnerWorkspaceRequest

        if hasattr(RunnerWorkspaceRequest, "from_wire"):
            return RunnerWorkspaceRequest.from_wire(raw or {})
    except Exception:
        return raw or {}


async def _stream_relay(
    hub: RunnerControlHub, runner_id: str, request_obj: Any, ctx: Any = None
) -> Response:
    from starlette.responses import StreamingResponse

    from hhcortex.runtime.docker_build_progress import with_docker_build_progress

    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    finished = False

    def emit_progress(progress: Any) -> None:
        if not finished:
            queue.put_nowait({"progress": _wire(progress)})

    progress_ctx = with_docker_build_progress(ctx, emit_progress)

    async def worker() -> None:
        nonlocal finished
        try:
            response = await hub.request_relayed(progress_ctx, runner_id, request_obj)
            finished = True
            await queue.put({"response": _wire(response)})
        except Exception as exc:
            finished = True
            await queue.put({"error": str(exc)})
        finally:
            finished = True
            await queue.put(None)

    task = asyncio.create_task(worker())

    async def stream():
        yield b""
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield (json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            elif not task.cancelled():
                with contextlib.suppress(BaseException):
                    await task

    return StreamingResponse(
        stream(),
        status_code=200,
        media_type=runnerWorkspaceRelayStream,
        headers={"X-Accel-Buffering": "no"},
    )


def relay_runner_workspace_to_successor(engine: Any) -> Any:
    """Build a forwarder that relays workspace RPCs to the successor process."""

    async def forward(ctx: Any, runner_id: str, request: Any) -> Any:
        internal_api = getattr(engine, "internal_api", None) or getattr(engine, "InternalAPI", None)
        if not callable(internal_api):
            raise errRunnerWorkspaceUnavailable
        base, token = internal_api()
        if not base or not token:
            raise RunnerWorkspaceUnavailableError(
                "runner workspace unavailable: handed-over process needs "
                "AGENTFLOW_CONTROL_TOKEN and an internal API URL to reach runners"
            )
        body = json.dumps(
            _relay_request(_request_to_wire(request), runner_id),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {CONTROL_TOKEN_HEADER: token, "Content-Type": "application/json"}
        observer = None
        try:
            from hhcortex.runtime.docker_build_progress import docker_build_progress_observer

            observer = docker_build_progress_observer(ctx)
        except Exception:
            observer = None
        if observer is not None:
            headers["Accept"] = runnerWorkspaceRelayStream
        relay_url = str(base).rstrip("/") + RUNNER_WORKSPACE_RELAY_PATH
        try:
            import httpx

            async with (
                httpx.AsyncClient(timeout=None) as client,
                client.stream(
                    "POST",
                    relay_url,
                    content=body,
                    headers=headers,
                ) as resp,
            ):
                if resp.status_code != 200:
                    failure = ""
                    with contextlib.suppress(Exception):
                        raw = await resp.aread()
                        parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                        if isinstance(parsed, dict):
                            failure = str(parsed.get("error") or "").strip()
                    if resp.status_code == 504 and _is_cancelled(ctx):
                        raise TimeoutError("context deadline exceeded") from None
                    raise RunnerWorkspaceUnavailableError(
                        f"runner workspace unavailable: successor returned HTTP {resp.status_code} {failure}"
                    )
                content_type = resp.headers.get("Content-Type", "").split(";")[0].strip()
                if observer is not None and content_type == runnerWorkspaceRelayStream:
                    return await _read_relay_stream_response(resp, observer)
                raw = await resp.aread()
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                return _response_from_wire(parsed)
        except (TimeoutError, RunnerWorkspaceUnavailableError):
            raise
        except Exception as exc:
            if _is_cancelled(ctx):
                raise TimeoutError("context deadline exceeded") from None
            raise RunnerWorkspaceUnavailableError(f"runner workspace unavailable: relay to successor: {exc}") from exc

    return forward


def _consume_relay_update(update: Any, observer: Any) -> tuple[bool, Any]:
    if not isinstance(update, dict):
        return False, None
    if update.get("progress") is not None:
        with contextlib.suppress(Exception):
            observer(_progress_from_wire(update["progress"]))
        return False, None
    if update.get("response") is not None:
        return True, _response_from_wire(update["response"])
    raise RunnerWorkspaceUnavailableError(f"runner workspace unavailable: successor: {update.get('error') or ''}")


async def _read_relay_stream_response(resp: Any, observer: Any) -> Any:
    async for line in resp.aiter_lines():
        text = line.strip()
        if not text:
            continue
        try:
            update = json.loads(text)
        except ValueError as exc:
            raise TimeoutError(f"relay to successor: {exc}") from exc
        done, response = _consume_relay_update(update, observer)
        if done:
            return response
    raise TimeoutError("relay to successor: unexpected EOF")


def _read_relay_stream(text: str, observer: Any) -> Any:
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            update = json.loads(line)
        except ValueError as exc:
            raise TimeoutError(f"relay to successor: {exc}") from exc
        done, response = _consume_relay_update(update, observer)
        if done:
            return response
    raise TimeoutError("relay to successor: unexpected EOF")


def _progress_from_wire(raw: Any) -> Any:
    try:
        from hhcortex.domain.models import WorkspaceImageBuildProgress

        return WorkspaceImageBuildProgress.from_wire(raw)
    except Exception:
        return raw


def _response_from_wire(raw: Any) -> Any:
    try:
        from hhcortex.domain.models import RunnerWorkspaceResponse

        return RunnerWorkspaceResponse.from_wire(raw)
    except Exception:
        if isinstance(raw, dict):
            return _response(
                status=int(raw.get("status") or 0),
                payload=raw.get("payload"),
                error=str(raw.get("error") or ""),
                code=str(raw.get("code") or ""),
                host_path=str(raw.get("hostPath") or ""),
            )
        return _response()


def websocket_not_supported_response() -> Response:
    return Response(
        content="websocket upgrade is not supported by this server",
        status_code=400,
        media_type="text/plain; charset=utf-8",
    )


async def serve_runner_control_websocket(websocket: Any, handler: Any) -> None:
    """Upgrade GET /runners/connect and run the runner control socket loop.

    Session auth happens before the upgrade, then the connection is registered
    with the hub, a write loop drains queued control messages, and the read loop
    handles inbound runner messages until the socket closes.
    """
    auth = getattr(handler, "runner_session_auth", None)
    if not callable(auth):
        await _deny_websocket(websocket, gh.json_response({"error": "runner control unavailable"}, 503))
        return
    try:
        runner, error = await gh.await_maybe(auth(_websocket_auth_request(websocket)))
    except Exception:
        runner, error = None, gh.json_response({"error": "invalid runner session"}, 401)
    if error is not None or runner is None:
        await _deny_websocket(
            websocket,
            error or gh.json_response({"error": "invalid runner session"}, 401),
        )
        return

    hub = getattr(handler, "runner_controls", None) or getattr(handler, "runnerControls", None)
    server = getattr(handler, "server", None)
    if hub is None and server is not None:
        hub = getattr(server, "runner_controls", None)
    if hub is None:
        await _deny_websocket(websocket, gh.json_response({"error": "runner control unavailable"}, 503))
        return

    requested: list[str] = []
    scope = getattr(websocket, "scope", None)
    if isinstance(scope, dict):
        requested = [str(item) for item in (scope.get("subprotocols") or [])]
    if not requested:
        raw_protocol = _ws_header(websocket, "sec-websocket-protocol")
        requested = [item.strip() for item in raw_protocol.split(",") if item.strip()]
    subprotocol = RUNNER_TUNNEL_PROTOCOL if RUNNER_TUNNEL_PROTOCOL in requested else None

    accept = getattr(websocket, "accept", None)
    if callable(accept):
        try:
            try:
                await gh.await_maybe(accept(subprotocol=subprotocol))
            except TypeError:
                await gh.await_maybe(accept(subprotocol))
        except Exception:
            return

    conn = hub.register(
        runner,
        websocket,
        _ws_header(websocket, RUNNER_SSH_HOST_KEY_PROBE_HEADER) == "1",
        _ws_header(websocket, RUNNER_DOCKER_SANDBOX_LIMITS_HEADER) == "1",
        _ws_header(websocket, RUNNER_PRIVILEGED_SANDBOX_HEADER) == "1",
    )
    conn.subprotocol = subprotocol or ""
    if subprotocol == RUNNER_TUNNEL_PROTOCOL:
        with hub.mu:
            conn.preview_connection = _ws_header(websocket, RUNNER_TUNNEL_CONNECTION_HEADER)

    task_lookup = getattr(hub, "runner_task_lookup", None)
    if not callable(task_lookup) and server is not None:
        store = getattr(server, "store", None) or getattr(server, "repo", None)
        runners_repo = getattr(store, "runners", None) if store is not None else None
        lookup = getattr(runners_repo, "runner_task", None)
        if callable(lookup):
            task_lookup = lookup
    agent_tool_gateway = getattr(handler, "agent_tool_gateway", None)
    if agent_tool_gateway is None and server is not None:
        agent_tool_gateway = getattr(server, "agent_tool_gateway", None)

    write_task = asyncio.create_task(conn.write_loop())
    read_task = asyncio.create_task(
        conn.read_loop(
            runner,
            hub,
            task_lookup=task_lookup,
            agent_tool_gateway=agent_tool_gateway,
        )
    )
    done_task = asyncio.create_task(conn.done.wait())
    try:
        finished, _pending = await asyncio.wait({read_task, done_task}, return_when=asyncio.FIRST_COMPLETED)
        if done_task in finished and read_task not in finished:
            await _safe_ws_close(websocket, 1001, "connection closed")
    except asyncio.CancelledError:
        raise
    finally:
        hub.unregister(conn)
        for task in (read_task, done_task, write_task):
            if not task.done():
                task.cancel()
        for task in (read_task, done_task, write_task):
            with contextlib.suppress(BaseException):
                await task
        close_task = getattr(conn, "_close_task", None)
        if close_task is not None:
            with contextlib.suppress(BaseException):
                await close_task


def _resolve_runner_handler(server: Any) -> Any:
    handler = getattr(server, "runners", None)
    if handler is not None:
        return handler
    handlers = getattr(server, "handlers", None)
    if isinstance(handlers, dict):
        return handlers.get("runners")
    return None


def runner_control_websocket_endpoint(server: Any) -> Any:
    """Build the Starlette WebSocket endpoint for GET /runners/connect."""

    async def endpoint(websocket: Any) -> None:
        handler = _resolve_runner_handler(server)
        if handler is None:
            await _deny_websocket(websocket, gh.json_response({"error": "runner control unavailable"}, 503))
            return
        method = getattr(handler, "runner_control_websocket", None)
        if callable(method):
            await gh.await_maybe(method(websocket))
            return
        await serve_runner_control_websocket(websocket, handler)

    return endpoint


class RunnerControlConnectMixin:
    """Connect handlers for GET /runners/connect.

    ``runner_control_connect`` stays the HTTP handler (used by non-upgrade
    clients and the route registry).  ``runner_control_websocket`` is wired by
    ``create_app`` through a Starlette ``WebSocketRoute`` for real upgrades.
    """

    async def runner_control_connect(self, request: Request) -> Response:
        _runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        return websocket_not_supported_response()

    async def runner_control_websocket(self, websocket: Any) -> None:
        await serve_runner_control_websocket(websocket, self)


__all__ = [
    "CONTROL_TOKEN_HEADER",
    "RUNNER_DOCKER_SANDBOX_LIMITS_HEADER",
    "RUNNER_PREVIEW_BUSY_CODE",
    "RUNNER_PRIVILEGED_SANDBOX_HEADER",
    "RUNNER_SSH_HOST_KEY_PROBE_HEADER",
    "RUNNER_TUNNEL_CONNECTION_HEADER",
    "RUNNER_TUNNEL_PROTOCOL",
    "RUNNER_WORKSPACE_RELAY_LIMIT",
    "RUNNER_WORKSPACE_RELAY_PATH",
    "RUNNER_WORKSPACE_RELAY_STREAM",
    "RUNNER_WS_READ_LIMIT",
    "RunnerControlConn",
    "RunnerControlConnectMixin",
    "RunnerControlHub",
    "RunnerControlMessage",
    "RunnerPreviewTunnel",
    "RunnerWorkspaceWaiter",
    "errRunnerPreviewBusy",
    "errRunnerWorkspaceUnavailable",
    "handle_runner_workspace_relay",
    "preview_request_size",
    "preview_workspace",
    "relay_runner_workspace_to_successor",
    "runnerHandoverDrain",
    "runnerReconnectGrace",
    "runnerReconnectWait",
    "runnerStartupGrace",
    "runnerWSPingInterval",
    "runnerWSReadTimeout",
    "runnerWSWriteTimeout",
    "runnerWorkspaceRelayLimit",
    "runnerWorkspaceRelayPath",
    "runnerWorkspaceRelayStream",
    "runner_control_websocket_endpoint",
    "serve_runner_control_websocket",
    "websocket_not_supported_response",
]