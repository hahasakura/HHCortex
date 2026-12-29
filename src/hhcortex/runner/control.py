"""WebSocket control channel and task control queues."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import threading
from typing import Any

from hhcortex.domain.constants import RunnerWorkspaceOperationMaintenance
from hhcortex.domain.models import (
    RunnerToolRequest,
    RunnerToolResponse,
    RunnerWorkspaceRequest,
    RunnerWorkspaceResponse,
)

from .client import (
    Unauthorized,
    ctx_cancelled,
    new_cancel_context,
    wait_context,
)

log = logging.getLogger(__name__)

CONTROL_RECONNECT_MIN = 1.0
CONTROL_RECONNECT_MAX = 30.0
CONTROL_READ_TIMEOUT = 75.0
CONTROL_WRITE_TIMEOUT = 10.0
CONTROL_SLOTS = 8

controlReconnectMin = CONTROL_RECONNECT_MIN
controlReconnectMax = CONTROL_RECONNECT_MAX
controlReadTimeout = CONTROL_READ_TIMEOUT
controlWriteTimeout = CONTROL_WRITE_TIMEOUT


class ControlMessage:
    __slots__ = (
        "active_task_ids",
        "desired_state",
        "image_build_progress",
        "observe_image_build",
        "request_id",
        "task_id",
        "tool_request",
        "tool_response",
        "type",
        "workspace_request",
        "workspace_response",
    )

    def __init__(
        self,
        *,
        tool_request: RunnerToolRequest | None = None,
        tool_response: RunnerToolResponse | None = None,
        type: str = "",
        task_id: str = "",
        desired_state: str = "",
        active_task_ids: list[str] | None = None,
        request_id: str = "",
        workspace_request: RunnerWorkspaceRequest | None = None,
        workspace_response: RunnerWorkspaceResponse | None = None,
        observe_image_build: bool = False,
        image_build_progress: Any = None,
    ) -> None:
        self.tool_request = tool_request
        self.tool_response = tool_response
        self.type = type
        self.task_id = task_id
        self.desired_state = desired_state
        self.active_task_ids = active_task_ids
        self.request_id = request_id
        self.workspace_request = workspace_request
        self.workspace_response = workspace_response
        self.observe_image_build = observe_image_build
        self.image_build_progress = image_build_progress

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type}
        if self.tool_request is not None:
            out["toolRequest"] = self.tool_request.to_wire()
        if self.tool_response is not None:
            out["toolResponse"] = self.tool_response.to_wire()
        if self.task_id:
            out["taskId"] = self.task_id
        if self.desired_state:
            out["desiredState"] = self.desired_state
        if self.active_task_ids:
            out["activeTaskIds"] = list(self.active_task_ids)
        if self.request_id:
            out["requestId"] = self.request_id
        if self.workspace_request is not None:
            out["workspaceRequest"] = self.workspace_request.to_wire()
        if self.workspace_response is not None:
            out["workspaceResponse"] = self.workspace_response.to_wire()
        if self.observe_image_build:
            out["observeImageBuild"] = True
        if self.image_build_progress is not None:
            progress = self.image_build_progress
            out["imageBuildProgress"] = progress.to_wire() if hasattr(progress, "to_wire") else progress
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ControlMessage:
        if not isinstance(data, dict):
            return cls()
        tool_request = data.get("toolRequest")
        tool_response = data.get("toolResponse")
        workspace_request = data.get("workspaceRequest")
        workspace_response = data.get("workspaceResponse")
        return cls(
            tool_request=RunnerToolRequest.from_wire(tool_request) if isinstance(tool_request, dict) else None,
            tool_response=RunnerToolResponse.from_wire(tool_response) if isinstance(tool_response, dict) else None,
            type=str(data.get("type") or ""),
            task_id=str(data.get("taskId") or ""),
            desired_state=str(data.get("desiredState") or ""),
            active_task_ids=list(data.get("activeTaskIds") or []),
            request_id=str(data.get("requestId") or ""),
            workspace_request=RunnerWorkspaceRequest.from_wire(workspace_request) if isinstance(workspace_request, dict) else None,
            workspace_response=RunnerWorkspaceResponse.from_wire(workspace_response) if isinstance(workspace_response, dict) else None,
            observe_image_build=bool(data.get("observeImageBuild") or False),
            image_build_progress=data.get("imageBuildProgress"),
        )


async def _conn_send(conn: Any, message: ControlMessage) -> None:
    payload = message.to_wire()
    sender = getattr(conn, "send_json", None)
    if callable(sender):
        result = sender(payload)
    else:
        sender = getattr(conn, "write_json", None)
        if callable(sender):
            result = sender(payload)
        else:
            result = conn.send(json.dumps(payload, ensure_ascii=False))
    if hasattr(result, "__await__"):
        await result


async def _conn_recv(conn: Any) -> Any:
    receiver = getattr(conn, "recv_json", None)
    if callable(receiver):
        result = receiver()
    else:
        receiver = getattr(conn, "read_json", None)
        if callable(receiver):
            result = receiver()
        else:
            raw = conn.recv()
            if hasattr(raw, "__await__"):
                raw = await raw
            if isinstance(raw, (bytes, bytearray)):
                raw = bytes(raw).decode("utf-8", errors="replace")
            result = json.loads(raw) if isinstance(raw, str) else raw
    if hasattr(result, "__await__"):
        result = await result
    return result


async def _conn_close(conn: Any) -> None:
    closer = getattr(conn, "close", None)
    if callable(closer):
        try:
            result = closer()
            if hasattr(result, "__await__"):
                await result
        except Exception:
            pass


def _conn_subprotocol(conn: Any) -> str:
    value = getattr(conn, "subprotocol", None)
    if isinstance(value, str):
        return value
    if value is not None and not callable(value):
        return str(value)
    return ""


def _write_with_deadline(conn: Any, message: ControlMessage, timeout: float) -> Any:
    async def run() -> None:
        await _conn_send(conn, message)

    return asyncio.wait_for(run(), timeout=timeout)


async def control_loop(daemon, ctx: Any) -> None:
    from hhcortex.preview import RUNNER_TUNNEL_PROTOCOL

    from .preview_tunnel import preview_loop

    backoff = controlReconnectMin
    while not ctx_cancelled(ctx):
        preview_connection = secrets.token_hex(16)
        try:
            conn = await daemon.client.open_control_for_preview(ctx, preview_connection)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("control websocket connect: %s", exc)
            if isinstance(exc, Unauthorized):
                try:
                    await daemon.reregister(ctx)
                except Exception as register_err:
                    log.warning("control re-register: %s", register_err)
            if not await wait_context(ctx, backoff):
                return
            backoff = min(backoff * 2, controlReconnectMax)
            continue
        daemon.ws_online = True
        backoff = controlReconnectMin
        err: BaseException | None = None
        try:
            await asyncio.wait_for(
                _conn_send(conn, ControlMessage(type="hello", active_task_ids=daemon.active_task_ids())),
                timeout=controlWriteTimeout,
            )
        except asyncio.CancelledError:
            await _conn_close(conn)
            return
        except Exception as exc:
            err = exc
        if err is None:
            preview_ctx = new_cancel_context(ctx)
            preview_task: asyncio.Task | None = None
            if _conn_subprotocol(conn) == RUNNER_TUNNEL_PROTOCOL:
                preview_task = asyncio.ensure_future(preview_loop(daemon, preview_ctx, preview_connection))
            try:
                err = await read_controls(daemon, ctx, conn)
            except asyncio.CancelledError:
                err = None
            preview_ctx.cancel()
            if preview_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await preview_task
        daemon.ws_online = False
        await _conn_close(conn)
        if not ctx_cancelled(ctx) and err is not None:
            log.warning("control websocket disconnected: %s", err)
        if not await wait_context(ctx, backoff):
            return


async def read_controls(daemon, daemon_ctx: Any, conn: Any) -> BaseException | None:
    from .preview_archive import execute_preview_archive  # noqa: F401 - ensure import cycle free

    ctx = new_cancel_context(daemon_ctx)
    write_mu = asyncio.Lock()
    pending: set[asyncio.Task] = set()
    workspace_cancel_mu = threading.Lock()
    workspace_cancels: dict[str, Any] = {}

    async def write_message(message: ControlMessage) -> BaseException | None:
        async with write_mu:
            try:
                await asyncio.wait_for(_conn_send(conn, message), timeout=controlWriteTimeout)
                return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                ctx.cancel()
                return exc

    with daemon.conversation_mu:
        if daemon.conversation_replies is None:
            daemon.conversation_replies = {}
        daemon.conversation_forward = lambda call_ctx, token, body: forward_conversation_tool(
            daemon, ctx, call_ctx, write_message, token, body
        )

    control_slots = asyncio.Semaphore(CONTROL_SLOTS)

    async def closer() -> None:
        while not ctx_cancelled(ctx):
            await asyncio.sleep(0.05)
        await _conn_close(conn)

    close_task = asyncio.ensure_future(closer())
    try:
        while True:
            try:
                raw = await asyncio.wait_for(_conn_recv(conn), timeout=controlReadTimeout)
            except asyncio.CancelledError:
                return None
            except Exception as exc:
                return exc
            message = raw if isinstance(raw, ControlMessage) else ControlMessage.from_wire(raw)
            if message.type == "agent_tool.response" and message.tool_response is not None:
                daemon.deliver_conversation_reply(message.request_id, message.tool_response)
                continue
            if message.type == "workspace.cancel":
                with workspace_cancel_mu:
                    stop = workspace_cancels.get(message.request_id)
                if stop is not None:
                    stop()
                continue
            if message.type == "heartbeat.request":
                daemon.wake_heartbeat()
                continue
            if message.type == "task.control":
                daemon.signal_task_control(message.task_id, message.desired_state)
                continue
            if message.type == "workspace.request" and message.workspace_request is not None:
                ws_request = message.workspace_request
                file_slot = None
                if getattr(ws_request, "is_file_operation", lambda: False)():
                    file_slot = daemon.workspace_requests.enqueue(
                        _request_gate_key(ws_request)
                    )
                else:
                    # Control slot sends are non-blocking. Python's
                    # asyncio.wait_for(..., timeout=0) cancels before an
                    # immediately-ready coroutine can run, so check the
                    # semaphore first and only then acquire it.
                    if control_slots.locked():
                        response = RunnerWorkspaceResponse(status=429, error="too many workspace requests")
                        err = await write_message(
                            ControlMessage(
                                type="workspace.response",
                                request_id=message.request_id,
                                workspace_response=response,
                            )
                        )
                        if err is not None:
                            return err
                        continue
                    await control_slots.acquire()
                request_ctx: Any = ctx
                stop_request = lambda: None
                if getattr(ws_request, "cancel_with_caller", lambda: False)():
                    request_ctx = new_cancel_context(ctx)

                    def stop_request(_cancel=request_ctx.cancel):
                        _cancel()

                    with workspace_cancel_mu:
                        workspace_cancels[message.request_id] = stop_request

                async def handle_request(
                    msg=message,
                    req_ctx=request_ctx,
                    slot=file_slot,
                    stop=stop_request,
                    ws_req=ws_request,
                ):
                    try:
                        release_file = None
                        if slot is None:
                            pass
                        else:
                            try:
                                release_file = await slot.wait(req_ctx)
                            except Exception:
                                return
                        try:
                            response: RunnerWorkspaceResponse
                            start_update = None
                            if ws_req.operation == RunnerWorkspaceOperationMaintenance:
                                response, start_update = await daemon.maintenance_response(
                                    req_ctx, daemon_ctx, ws_req.maintenance
                                )
                            else:
                                effective_ctx = req_ctx
                                if msg.observe_image_build:
                                    from hhcortex.domain.models import WorkspaceImageBuildProgress
                                    from hhcortex.runtime.docker_build_progress import with_docker_build_progress

                                    def report(progress: Any) -> None:
                                        if ctx_cancelled(effective_ctx):
                                            return
                                        if not isinstance(progress, WorkspaceImageBuildProgress):
                                            try:
                                                progress = WorkspaceImageBuildProgress.from_wire(progress)
                                            except Exception:
                                                pass
                                        asyncio.ensure_future(
                                            write_message(
                                                ControlMessage(
                                                    type="workspace.image_progress",
                                                    request_id=msg.request_id,
                                                    image_build_progress=progress,
                                                )
                                            )
                                        )

                                    effective_ctx = with_docker_build_progress(effective_ctx, report)
                                response = await daemon.read_runner_workspace(effective_ctx, ws_req)
                            err = await write_message(
                                ControlMessage(
                                    type="workspace.response",
                                    request_id=msg.request_id,
                                    workspace_response=response,
                                )
                            )
                            if start_update is not None:
                                result = start_update()
                                if hasattr(result, "__await__"):
                                    await result
                            if err is not None:
                                await _conn_close(conn)
                        finally:
                            stop()
                            with workspace_cancel_mu:
                                workspace_cancels.pop(msg.request_id, None)
                            if release_file is not None:
                                release_file()
                            if slot is None:
                                control_slots.release()
                    finally:
                        pass

                task = asyncio.ensure_future(handle_request())
                pending.add(task)

                def _done(done: asyncio.Task) -> None:
                    pending.discard(done)

                task.add_done_callback(_done)
    finally:
        ctx.cancel()
        close_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await close_task
        await _conn_close(conn)
        for task in list(pending):
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        daemon.checkpoint_transfers.close()


def _request_gate_key(request: RunnerWorkspaceRequest) -> str:
    from .workspace_edit_gate import request_gate_key

    return request_gate_key(request)


def register_task_control(daemon, task_id: str) -> asyncio.Queue:
    with daemon.control_mu:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        daemon.controls[task_id] = queue
        pending_state = daemon.pending_controls.pop(task_id, "")
        if pending_state:
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(pending_state)
        return queue


def unregister_task_control(daemon, task_id: str) -> None:
    with daemon.control_mu:
        daemon.controls.pop(task_id, None)
        daemon.pending_controls.pop(task_id, None)


def task_control(daemon, task_id: str) -> asyncio.Queue | None:
    with daemon.control_mu:
        return daemon.controls.get(task_id)


def signal_task_control(daemon, task_id: str, desired_state: str) -> None:
    with daemon.control_mu:
        queue = daemon.controls.get(task_id)
        if queue is None:
            daemon.pending_controls[task_id] = desired_state
            return
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(desired_state)


def active_task_ids(daemon) -> list[str]:
    with daemon.control_mu:
        return list(daemon.controls.keys())


async def forward_conversation_tool(daemon, conn_ctx: Any, call_ctx: Any, write, token: str, body: Any):
    if ctx_cancelled(call_ctx):
        raise RuntimeError("context canceled")
    with daemon.conversation_mu:
        daemon.conversation_tool_seq += 1
        request_id = f"tool-{daemon.conversation_tool_seq}"
        reply: asyncio.Future = asyncio.get_running_loop().create_future()
        if daemon.conversation_replies is None:
            daemon.conversation_replies = {}
        daemon.conversation_replies[request_id] = reply
    try:
        if isinstance(body, (bytes, bytearray)):
            body_wire: Any = bytes(body).decode("utf-8", errors="replace")
        else:
            body_wire = body
        message = ControlMessage(
            type="agent_tool.request",
            request_id=request_id,
            tool_request=RunnerToolRequest(token=token, body=body_wire, supports_cancel=True),
        )
        err = write(message)
        if hasattr(err, "__await__"):
            err = await err
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        wait_reply = asyncio.ensure_future(asyncio.shield(reply))
        wait_call = asyncio.ensure_future(_wait_cancelled(call_ctx))
        wait_conn = asyncio.ensure_future(_wait_cancelled(conn_ctx))
        try:
            done, pending_tasks = await asyncio.wait(
                [wait_reply, wait_call, wait_conn],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending_tasks:
                task.cancel()
            if wait_reply in done and not wait_reply.cancelled():
                response = wait_reply.result()
                if isinstance(response, RunnerToolResponse):
                    if response.error:
                        raise RuntimeError(response.error)
                    return response.body
                if isinstance(response, dict):
                    error = response.get("error") or ""
                    if error:
                        raise RuntimeError(str(error))
                    return response.get("body")
                return getattr(response, "body", response)
            if wait_call in done:
                if not ctx_cancelled(conn_ctx):
                    cancel_result = write(ControlMessage(type="agent_tool.cancel", request_id=request_id))
                    if hasattr(cancel_result, "__await__"):
                        with contextlib.suppress(Exception):
                            await cancel_result
                raise RuntimeError("context canceled")
            raise RuntimeError("context canceled")
        finally:
            for t in (wait_reply, wait_call, wait_conn):
                if not t.done():
                    t.cancel()
    finally:
        with daemon.conversation_mu:
            if daemon.conversation_replies is not None:
                daemon.conversation_replies.pop(request_id, None)


async def _wait_cancelled(ctx: Any) -> None:
    while not ctx_cancelled(ctx):
        await asyncio.sleep(0.02)


def deliver_conversation_reply(daemon, request_id: str, response: RunnerToolResponse) -> None:
    with daemon.conversation_mu:
        reply = (daemon.conversation_replies or {}).get(request_id)
    if reply is not None and not reply.done():
        reply.set_result(response)


__all__ = [
    "CONTROL_READ_TIMEOUT",
    "CONTROL_RECONNECT_MAX",
    "CONTROL_RECONNECT_MIN",
    "CONTROL_WRITE_TIMEOUT",
    "ControlMessage",
    "active_task_ids",
    "control_loop",
    "deliver_conversation_reply",
    "forward_conversation_tool",
    "read_controls",
    "register_task_control",
    "signal_task_control",
    "task_control",
    "unregister_task_control",
]