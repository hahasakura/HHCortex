"""HTTP and WebSocket client used by the runner daemon."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from hhcortex.domain.constants import (
    RunnerDockerSandboxLimitsHeader,
    RunnerPrivilegedSandboxHeader,
    RunnerSSHHostKeyProbeHeader,
    RunnerSSHKnownHostsWireLimit,
    RunnerTaskAssetWireLimit,
)
from hhcortex.domain.models import ArtifactBlob, RunnerHeartbeat, RunnerTask, RunnerTaskEvent, RunnerTaskOutputs
from hhcortex.preview import (
    RUNNER_TUNNEL_CONNECTION,
    RUNNER_TUNNEL_PROTOCOL,
)

log = logging.getLogger(__name__)

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Cancellation context helpers
# ---------------------------------------------------------------------------


class ContextCancelled(Exception):
    """Cancellation and deadline-exceeded sentinel errors."""


class CancelContext:
    """A small hierarchical cancellable context for async runner work."""

    def __init__(self, parent: Any = None) -> None:
        self._event = asyncio.Event()
        self._parent = parent

    def cancel(self) -> None:
        self._event.set()

    def cancelled(self) -> bool:
        return self._event.is_set() or ctx_cancelled(self._parent)

    def done(self) -> bool:
        return self.cancelled()

    async def wait(self) -> None:
        while not self.cancelled():
            try:
                await asyncio.wait_for(self._event.wait(), 0.05)
            except TimeoutError:
                continue


def ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, asyncio.Event):
        return ctx.is_set()
    if isinstance(ctx, asyncio.Task):
        return ctx.cancelled() or ctx.done()
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except TypeError:
            pass
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except TypeError:
            pass
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except TypeError:
            pass
    return False


def wait_cancelled(ctx: Any) -> Awaitable[None]:
    """Wait until *ctx* is cancelled (or forever when ctx has no wait)."""

    async def waiter() -> None:
        while not ctx_cancelled(ctx):
            wait = getattr(ctx, "wait", None)
            if callable(wait):
                try:
                    result = wait()
                    if hasattr(result, "__await__"):
                        await asyncio.wait_for(result, 0.25)
                    else:
                        await asyncio.sleep(0.05)
                        continue
                    return
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    raise
            else:
                await asyncio.sleep(0.05)

    return waiter()


async def wait_context(ctx: Any, delay: float) -> bool:
    """Return False if the context ends before the delay."""

    if ctx_cancelled(ctx):
        return False
    try:
        await asyncio.wait_for(wait_cancelled(ctx), timeout=delay)
        return False
    except TimeoutError:
        return not ctx_cancelled(ctx)


async def sleep_ctx(ctx: Any, delay: float) -> None:
    if delay <= 0:
        if ctx_cancelled(ctx):
            raise ContextCancelled("context canceled")
        return
    try:
        await asyncio.wait_for(wait_cancelled(ctx), timeout=delay)
    except TimeoutError:
        if ctx_cancelled(ctx):
            raise ContextCancelled("context canceled") from None
        return
    raise ContextCancelled("context canceled")


def new_cancel_context(parent: Any = None) -> CancelContext:
    return CancelContext(parent)


# ---------------------------------------------------------------------------
# Errors and request/response types
# ---------------------------------------------------------------------------


class Unauthorized(Exception):
    def __init__(self) -> None:
        super().__init__("runner session rejected by server")


class TaskLeaseLost(Exception):
    def __init__(self) -> None:
        super().__init__("task lease lost")


ERR_UNAUTHORIZED = "runner session rejected by server"
ERR_TASK_LEASE_LOST = "task lease lost"


class RunnerHTTPError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def runner_response_error(method: str, path: str, status: int, payload: bytes | str) -> Exception:
    if isinstance(payload, (bytes, bytearray)):
        text = bytes(payload).decode("utf-8", errors="replace")
    else:
        text = str(payload or "")
    if status == 401:
        return Unauthorized()
    if status == 409:
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("error") == ERR_TASK_LEASE_LOST:
            return TaskLeaseLost()
    return RunnerHTTPError(status, f"{method} {path} (HTTP {status}): {text.strip()}")


ErrUnauthorized = Unauthorized
ErrTaskLeaseLost = TaskLeaseLost
runnerHTTPError = RunnerHTTPError


def _parse_time(value: Any) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.startswith("0001-01-01T00:00:00"):
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC)
    except ValueError:
        return None


def _wire_time(value: dt.datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def _dump_json(value: Any) -> bytes:
    if hasattr(value, "to_wire"):
        value = value.to_wire()
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass
class RegisterRequest:
    runner_id: str = ""
    name: str = ""
    os: str = ""
    arch: str = ""
    version: str = ""
    labels: list[str] = field(default_factory=list)
    max_concurrency: int = 0
    runtimes: list[Any] = field(default_factory=list)
    native_sandbox_available: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.runner_id:
            out["runnerId"] = self.runner_id
        out["name"] = self.name
        out["os"] = self.os
        out["arch"] = self.arch
        out["version"] = self.version
        if self.labels:
            out["labels"] = list(self.labels)
        out["maxConcurrency"] = self.max_concurrency
        if self.runtimes:
            out["runtimes"] = [rt.to_wire() if hasattr(rt, "to_wire") else rt for rt in self.runtimes]
        out["nativeSandboxAvailable"] = self.native_sandbox_available
        return out


@dataclass
class RegisterResponse:
    runner_id: str = ""
    session_token: str = ""
    run_limit: int | None = None
    expires_at: dt.datetime | None = None
    heartbeat_interval: int = 0
    lease_ttl: int = 0

    @classmethod
    def from_wire(cls, data: Any) -> RegisterResponse:
        if not isinstance(data, dict):
            data = {}
        run_limit = data.get("runLimit")
        return cls(
            runner_id=str(data.get("runnerId") or ""),
            session_token=str(data.get("sessionToken") or ""),
            run_limit=int(run_limit) if run_limit is not None else None,
            expires_at=_parse_time(data.get("expiresAt")),
            heartbeat_interval=int(data.get("heartbeatInterval") or 0),
            lease_ttl=int(data.get("leaseTTL") or 0),
        )


@dataclass
class HeartbeatResponse:
    expires_at: dt.datetime | None = None
    run_limit: int | None = None

    @classmethod
    def from_wire(cls, data: Any) -> HeartbeatResponse:
        if not isinstance(data, dict):
            data = {}
        run_limit = data.get("runLimit")
        return cls(
            expires_at=_parse_time(data.get("expiresAt")),
            run_limit=int(run_limit) if run_limit is not None else None,
        )


@dataclass
class ClaimRequest:
    available_runtimes: list[str] = field(default_factory=list)
    capacity: int = 0
    preflight: bool = False
    no_wait: bool = False
    supports_git_ssh_known_hosts: bool = False
    supports_docker_sandbox_limits: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out["availableRuntimes"] = list(self.available_runtimes)
        out["capacity"] = self.capacity
        if self.preflight:
            out["preflight"] = True
        if self.no_wait:
            out["noWait"] = True
        if self.supports_git_ssh_known_hosts:
            out["supportsGitSshKnownHosts"] = True
        if self.supports_docker_sandbox_limits:
            out["supportsDockerSandboxLimits"] = True
        return out


@dataclass
class RenewResponse:
    lease_until: dt.datetime | None = None
    desired_state: str = ""

    @classmethod
    def from_wire(cls, data: Any) -> RenewResponse:
        if not isinstance(data, dict):
            data = {}
        return cls(
            lease_until=_parse_time(data.get("leaseUntil")),
            desired_state=str(data.get("desiredState") or ""),
        )


@dataclass
class CompleteRequest:
    status: str = ""
    exit_code: int | None = None
    result: str = ""
    error: str = ""
    artifacts: dict[str, str] | None = None
    outputs: RunnerTaskOutputs | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "exitCode": self.exit_code,
            "result": self.result,
            "error": self.error,
        }
        if self.artifacts:
            out["artifacts"] = dict(self.artifacts)
        if self.outputs is not None:
            out["outputs"] = self.outputs.to_wire() if hasattr(self.outputs, "to_wire") else self.outputs
        return out


RUNNER_TASK_CLAIM_PATH = "/runners/tasks/claim"


class Client:
    def __init__(self, server_url: str, http_client: httpx.AsyncClient | None = None) -> None:
        self.base = (server_url or "").strip().rstrip("/")
        self.http = http_client or httpx.AsyncClient(timeout=60.0)
        self._owns_http = http_client is None
        self._session = ""
        self._session_lock = threading.Lock()
        self._ws_factory: Callable[..., Any] | None = None

    def set_http_client(self, client: httpx.AsyncClient | None) -> None:
        if self._owns_http and self.http is not None and client is not None:
            with contextlib.suppress(Exception):
                # Do not close an injected/old client implicitly; tests may share it.
                pass
        self.http = client or httpx.AsyncClient(timeout=60.0)
        self._owns_http = client is None

    def set_websocket_factory(self, factory: Callable[..., Any] | None) -> None:
        self._ws_factory = factory

    async def close(self) -> None:
        if self._owns_http and self.http is not None:
            with contextlib.suppress(Exception):
                await self.http.aclose()

    def set_session(self, token: str) -> None:
        with self._session_lock:
            self._session = token or ""

    def session_token(self) -> str:
        with self._session_lock:
            return self._session

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        session = self.session_token()
        if session:
            headers["Authorization"] = "Bearer " + session
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        ctx: Any,
        method: str,
        path: str,
        *,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> httpx.Response:
        if ctx_cancelled(ctx):
            raise ContextCancelled("context canceled")
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                return await client.request(method, self.base + path, content=content, headers=headers)
            except httpx.HTTPError:
                if ctx_cancelled(ctx):
                    raise ContextCancelled("context canceled") from None
                raise

    # ---------- request plumbing ----------

    async def do(self, ctx: Any, method: str, path: str, body: Any = None, out: Any = None) -> Any:
        content: bytes | None = None
        headers: dict[str, str] = {}
        if body is not None:
            content = _dump_json(body)
            headers["Content-Type"] = "application/json"
        if path == RUNNER_TASK_CLAIM_PATH:
            headers[RunnerPrivilegedSandboxHeader] = "1"
        session = self.session_token()
        if session:
            headers["Authorization"] = "Bearer " + session
        response = await self._request(ctx, method, path, content=content, headers=headers, timeout=60.0)
        try:
            if response.status_code == 401:
                raise Unauthorized()
            if response.status_code == 204:
                return None
            limit = 8 << 20
            if path == RUNNER_TASK_CLAIM_PATH:
                limit += RunnerSSHKnownHostsWireLimit + RunnerTaskAssetWireLimit
            payload = response.content[:limit]
            if response.status_code >= 400:
                raise runner_response_error(method, path, response.status_code, payload)
            if out is not None and len(payload) > 0:
                try:
                    value = json.loads(payload.decode("utf-8"))
                except ValueError as exc:
                    raise RuntimeError(f"decode {method} {path} response: {exc}") from exc
                if isinstance(out, list):
                    out.append(value)
                elif callable(out):
                    out(value)
                elif isinstance(out, dict):
                    if isinstance(value, dict):
                        out.clear()
                        out.update(value)
                else:
                    try:
                        out.__dict__.update(value) if isinstance(value, dict) else None
                    except Exception:
                        pass
            return payload
        finally:
            await response.aclose()

    async def _do_dict(self, ctx: Any, method: str, path: str, body: Any = None) -> Any:
        box: list[Any] = []
        await self.do(ctx, method, path, body, box)
        return box[0] if box else None

    # ---------- endpoints ----------

    async def register(self, ctx: Any, bootstrap_token: str, req: RegisterRequest | dict[str, Any]) -> RegisterResponse:
        raw = _dump_json(req)
        headers = {
            "Content-Type": "application/json",
            "X-Bootstrap-Token": bootstrap_token,
        }
        response = await self._request(ctx, "POST", "/runners/register", content=raw, headers=headers, timeout=60.0)
        try:
            payload = response.content[: 1 << 20]
            if response.status_code != 200:
                raise RuntimeError("register: " + payload.decode("utf-8", errors="replace").strip())
            try:
                data = json.loads(payload.decode("utf-8"))
            except ValueError as exc:
                raise RuntimeError(f"decode register response: {exc}") from exc
            return RegisterResponse.from_wire(data)
        finally:
            await response.aclose()

    async def heartbeat(self, ctx: Any, req: RunnerHeartbeat | dict[str, Any]) -> HeartbeatResponse:
        data = req.to_wire() if hasattr(req, "to_wire") else req
        out = await self._do_dict(ctx, "POST", "/runners/heartbeat", data)
        if out is None:
            raise RuntimeError("empty runner heartbeat response")
        return HeartbeatResponse.from_wire(out)

    async def privileged_sandbox_setting(self, ctx: Any) -> bool:
        data = await self._do_dict(ctx, "GET", "/runners/privileged-sandbox")
        return bool(isinstance(data, dict) and data.get("allowed"))

    async def deregister(self, ctx: Any) -> None:
        await self.do(ctx, "POST", "/runners/deregister", {}, None)

    async def disconnect(self, ctx: Any) -> None:
        await self.do(ctx, "POST", "/runners/disconnect", {}, None)

    async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, RunnerTask | None]:
        req.preflight = True
        req.supports_git_ssh_known_hosts = True
        req.supports_docker_sandbox_limits = True
        data = await self._do_dict(ctx, "POST", RUNNER_TASK_CLAIM_PATH, req.to_wire())
        if not isinstance(data, dict):
            data = {}
        task_data = data.get("task")
        task = RunnerTask.from_wire(task_data) if isinstance(task_data, dict) else None
        if task is not None and task.id != "":
            return True, task
        return bool(data.get("taskAvailable")), None

    async def claim(self, ctx: Any, req: ClaimRequest) -> tuple[RunnerTask | None, bool]:
        req.supports_git_ssh_known_hosts = True
        req.supports_docker_sandbox_limits = True
        data = await self._do_dict(ctx, "POST", RUNNER_TASK_CLAIM_PATH, req.to_wire())
        if not isinstance(data, dict):
            data = {}
        task_data = data.get("task")
        task = RunnerTask.from_wire(task_data) if isinstance(task_data, dict) else None
        if task is None or task.id == "":
            return None, False
        return task, True

    async def start_task(self, ctx: Any, task_id: str) -> None:
        await self.do(ctx, "POST", f"/runners/tasks/{task_id}/start", {}, None)

    async def renew_lease(self, ctx: Any, task_id: str) -> RenewResponse:
        data = await self._do_dict(ctx, "POST", f"/runners/tasks/{task_id}/lease/renew", {})
        return RenewResponse.from_wire(data or {})

    async def task_control(self, ctx: Any, task_id: str) -> RenewResponse:
        data = await self._do_dict(ctx, "GET", f"/runners/tasks/{task_id}/control")
        return RenewResponse.from_wire(data or {})

    async def open_control(self, ctx: Any) -> Any:
        return await self.open_control_for_preview(ctx, "")

    async def open_control_for_preview(self, ctx: Any, preview_connection: str) -> Any:
        header: dict[str, str] = {
            RunnerSSHHostKeyProbeHeader: "1",
            RunnerDockerSandboxLimitsHeader: "1",
            RunnerPrivilegedSandboxHeader: "1",
        }
        if preview_connection:
            header["Sec-WebSocket-Protocol"] = RUNNER_TUNNEL_PROTOCOL
            header[RUNNER_TUNNEL_CONNECTION] = preview_connection
        return await self.open_socket(ctx, "/runners/connect", header)

    async def open_socket(self, ctx: Any, resource: str, header: dict[str, str] | None = None) -> Any:
        parts = urlsplit(self.base)
        scheme = parts.scheme
        if scheme == "http":
            scheme = "ws"
        elif scheme == "https":
            scheme = "wss"
        else:
            raise ValueError(f'unsupported runner server scheme "{scheme}"')
        path = parts.path.rstrip("/") + resource
        url = urlunsplit((scheme, parts.netloc, path, "", ""))
        headers = dict(header or {})
        session = self.session_token()
        if session:
            headers["Authorization"] = "Bearer " + session
        if ctx_cancelled(ctx):
            raise ContextCancelled("context canceled")
        factory = self._ws_factory
        if factory is None:
            try:
                from websockets.asyncio.client import connect as ws_connect
            except ImportError:  # pragma: no cover - older websockets fallback
                import websockets

                ws_connect = websockets.connect

            async def factory(ws_url: str, headers: dict[str, str]):
                try:
                    return await ws_connect(ws_url, additional_headers=headers)
                except TypeError:
                    return await ws_connect(ws_url, extra_headers=headers)

        try:
            return await factory(url, headers)
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            if status is not None:
                if status == 401:
                    raise Unauthorized() from None
                body = getattr(response, "body", b"") or b""
                if isinstance(body, str):
                    body = body.encode("utf-8")
                payload = bytes(body)[: 64 << 10].decode("utf-8", errors="replace").strip()
                reason = getattr(response, "reason_phrase", "") or ""
                status_text = f"{status} {reason}".strip()
                raise RuntimeError(f"runner websocket handshake ({status_text}): {payload}") from exc
            raise

    async def send_events(self, ctx: Any, task_id: str, events: list[RunnerTaskEvent]) -> None:
        body = {"events": [item.to_wire() if hasattr(item, "to_wire") else item for item in events]}
        await self.do(ctx, "POST", f"/runners/tasks/{task_id}/events", body, None)

    async def complete(self, ctx: Any, task_id: str, req: CompleteRequest) -> None:
        data = req.to_wire() if hasattr(req, "to_wire") else req
        await self.do(ctx, "POST", f"/runners/tasks/{task_id}/complete", data, None)

    async def upload_preview(self, ctx: Any, preview_id: str, token: str, body: Any) -> None:
        if ctx_cancelled(ctx):
            raise ContextCancelled("context canceled")
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Preview-Upload-Token": token,
        }
        session = self.session_token()
        if session:
            headers["Authorization"] = "Bearer " + session
        content = body
        if isinstance(body, (bytes, bytearray)):
            content = bytes(body)
        elif isinstance(body, str):
            content = body.encode("utf-8")
        elif hasattr(body, "read"):
            def _iterator():
                while True:
                    chunk = body.read(64 << 10)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    yield chunk

            content = _iterator()
        async with httpx.AsyncClient(timeout=15 * 60.0) as client:
            try:
                response = await client.put(
                    self.base + f"/runners/previews/{preview_id}/content",
                    content=content,
                    headers=headers,
                )
            except httpx.HTTPError:
                if ctx_cancelled(ctx):
                    raise ContextCancelled("context canceled") from None
                raise
            try:
                payload = response.content[: 64 << 10]
                if response.status_code >= 400:
                    text = payload.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"upload preview: {text}")
            finally:
                await response.aclose()

    async def complete_preview(self, ctx: Any, preview_id: str) -> None:
        await self.do(ctx, "POST", f"/runners/previews/{preview_id}/complete", {}, None)

    # --- Artifact transfer ---

    async def task_artifact_request(
        self,
        ctx: Any,
        method: str,
        task_id: str,
        action: str,
        path: str,
        body: Any = None,
        size: int = 0,
    ) -> httpx.Response:
        request_path = "/runners/tasks/" + quote(task_id, safe="") + "/" + action + "?path=" + quote(path, safe="")
        headers = self._headers()
        content: bytes | None = None
        if method == "PUT":
            if size != 0:
                headers["Content-Type"] = "application/octet-stream"
                headers["Expect"] = "100-continue"
            else:
                headers["Content-Type"] = "application/octet-stream"
            if body is not None and size != 0:
                if isinstance(body, (bytes, bytearray)):
                    content = bytes(body)
                elif isinstance(body, str):
                    content = body.encode("utf-8")
                elif hasattr(body, "read"):
                    content = _read_all_body(body, size)
                elif isinstance(body, (list, tuple)):
                    content = b"".join(bytes(x) for x in body)
                else:
                    content = bytes(body)
            else:
                content = b""
        if ctx_cancelled(ctx):
            raise ContextCancelled("context canceled")
        async with httpx.AsyncClient(timeout=5 * 60.0) as client:
            try:
                response = await client.request(
                    method,
                    self.base + request_path,
                    content=content,
                    headers=headers,
                )
            except httpx.HTTPError:
                if ctx_cancelled(ctx):
                    raise ContextCancelled("context canceled") from None
                raise
        if response.status_code == 200:
            return response
        try:
            payload = response.content[:2048]
        finally:
            await response.aclose()
        raise runner_response_error(method, request_path, response.status_code, payload)

    async def upload_task_output(self, ctx: Any, task_id: str, path: str, body: Any, size: int) -> ArtifactBlob:
        response = await self.task_artifact_request(ctx, "PUT", task_id, "output-file", path, body, size)
        try:
            raw = response.content[:4096]
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            return ArtifactBlob.from_wire(data)
        finally:
            await response.aclose()

    async def open_task_input(self, ctx: Any, task_id: str, path: str) -> bytes:
        response = await self.task_artifact_request(ctx, "GET", task_id, "input-file", path, None, 0)
        try:
            return response.content
        finally:
            await response.aclose()

    def open_task_input_sync(self, ctx: Any, task_id: str, path: str) -> bytes:
        """Synchronous fallback used by restore callbacks in outputs.py."""
        import io

        request_path = "/runners/tasks/" + quote(task_id, safe="") + "/input-file?path=" + quote(path, safe="")
        headers = self._headers()
        with httpx.Client(timeout=5 * 60.0) as client:
            response = client.get(self.base + request_path, headers=headers)
        if response.status_code == 200:
            return io.BytesIO(response.content)
        data = response.content[:2048]
        raise runner_response_error("GET", request_path, response.status_code, data)


def _read_all_body(body: Any, size: int) -> bytes:
    remaining = size if size > 0 else None
    chunks: list[bytes] = []
    while remaining is None or remaining > 0:
        want = 64 << 10 if remaining is None else min(64 << 10, remaining)
        chunk = body.read(want)
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        chunks.append(bytes(chunk))
        if remaining is not None:
            remaining -= len(chunk)
    return b"".join(chunks)


Client.SetSession = Client.set_session
Client.sessionToken = Client.session_token
Client.Register = Client.register
Client.Heartbeat = Client.heartbeat
Client.privilegedSandboxSetting = Client.privileged_sandbox_setting
Client.Deregister = Client.deregister
Client.Disconnect = Client.disconnect
Client.WaitForTask = Client.wait_for_task
Client.Claim = Client.claim
Client.StartTask = Client.start_task
Client.RenewLease = Client.renew_lease
Client.TaskControl = Client.task_control
Client.OpenControl = Client.open_control
Client.openControl = Client.open_control_for_preview
Client.openSocket = Client.open_socket
Client.SendEvents = Client.send_events
Client.Complete = Client.complete
Client.UploadPreview = Client.upload_preview
Client.CompletePreview = Client.complete_preview
Client.uploadTaskOutput = Client.upload_task_output
Client.openTaskInput = Client.open_task_input
Client.taskArtifactRequest = Client.task_artifact_request

Register = RegisterRequest
NewClient = Client
runnerTaskClaimPath = RUNNER_TASK_CLAIM_PATH

__all__ = [
    "ERR_TASK_LEASE_LOST",
    "ERR_UNAUTHORIZED",
    "CancelContext",
    "ClaimRequest",
    "Client",
    "CompleteRequest",
    "ContextCancelled",
    "ErrTaskLeaseLost",
    "ErrUnauthorized",
    "HeartbeatResponse",
    "NewClient",
    "Register",
    "RegisterRequest",
    "RegisterResponse",
    "RenewResponse",
    "RunnerHTTPError",
    "TaskLeaseLost",
    "Unauthorized",
    "ctx_cancelled",
    "new_cancel_context",
    "runnerHTTPError",
    "runner_response_error",
    "sleep_ctx",
    "wait_cancelled",
    "wait_context",
]