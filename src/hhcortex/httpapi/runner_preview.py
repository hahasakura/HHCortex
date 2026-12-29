"""Runner preview tunnel connect handler and busy response helpers."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .runner_preview_queue import (
    ERR_RUNNER_PREVIEW_BUSY,
    RunnerPreviewBusyError,
    RunnerPreviewQueue,
    RunnerWorkspaceUnavailableError,
    errRunnerPreviewBusy,
    errRunnerWorkspaceUnavailable,
    preview_request_size,
    preview_workspace,
)
from .runner_ws import (
    RUNNER_PREVIEW_BUSY_CODE,
    RUNNER_TUNNEL_CONNECTION_HEADER,
    RunnerPreviewTunnel,
    websocket_not_supported_response,
)

runnerPreviewBusyCode = RUNNER_PREVIEW_BUSY_CODE
previewTunnelConcurrency = 12


def _runner_workspace_response(**kwargs: Any) -> Any:
    try:
        from hhcortex.domain.models import RunnerWorkspaceResponse

        return RunnerWorkspaceResponse(**kwargs)
    except Exception:

        class _FallbackResponse:
            def __init__(self, **values: Any) -> None:
                for key, value in values.items():
                    setattr(self, key, value)
                self.payload = values.get("payload")
                self.host_path = values.get("host_path", "")
                self.error = values.get("error", "")
                self.code = values.get("code", "")
                self.status = values.get("status", 0)

            def to_wire(self) -> dict[str, Any]:
                out: dict[str, Any] = {}
                if self.payload is not None:
                    out["payload"] = self.payload
                if self.host_path:
                    out["hostPath"] = self.host_path
                if self.error:
                    out["error"] = self.error
                if self.code:
                    out["code"] = self.code
                if self.status:
                    out["status"] = self.status
                return out

        return _FallbackResponse(**kwargs)


def runner_preview_busy_response() -> Any:
    return _runner_workspace_response(
        status=503,
        code=RUNNER_PREVIEW_BUSY_CODE,
        error=str(errRunnerPreviewBusy),
    )


runnerPreviewBusyResponse = runner_preview_busy_response()


class RunnerPreviewConnectMixin:
    """HTTP-compatible handler for GET /runners/preview/connect."""

    async def runner_preview_connect(self, request: Request) -> Response:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        hub = getattr(self, "runner_controls", None) or getattr(self, "runnerControls", None)
        if hub is None:
            return gh.empty_response(409)
        expected = gh.header(request, RUNNER_TUNNEL_CONNECTION_HEADER)
        with hub.mu:
            control = hub.conns.get(str(getattr(runner, "id", "") or ""))
            matches_control = (
                control is not None
                and not control.closed()
                and control.owner_user_id == int(getattr(runner, "owner_user_id", 0) or 0)
                and control.preview_connection != ""
                and control.preview_connection == expected
            )
            handed_over = bool(hub.handed_over)
        if not matches_control or handed_over:
            return gh.empty_response(409)
        return websocket_not_supported_response()


def register_routes(server: Any) -> None:
    from .runners import runners_handler

    handler = runners_handler(server)
    server.get("/runners/preview/connect", handler.runner_preview_connect)


__all__ = [
    "ERR_RUNNER_PREVIEW_BUSY",
    "RunnerPreviewBusyError",
    "RunnerPreviewConnectMixin",
    "RunnerPreviewQueue",
    "RunnerPreviewTunnel",
    "RunnerWorkspaceUnavailableError",
    "errRunnerPreviewBusy",
    "errRunnerWorkspaceUnavailable",
    "previewTunnelConcurrency",
    "preview_request_size",
    "preview_workspace",
    "register_routes",
    "runnerPreviewBusyCode",
    "runnerPreviewBusyResponse",
    "runner_preview_busy_response",
]