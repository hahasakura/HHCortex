"""Workspace preview service entry points."""

from __future__ import annotations

import asyncio
import json

from hhcortex.domain.constants import RunnerWorkspaceOperationPreviewService
from hhcortex.domain.models import (
    RunnerWorkspaceRequest,
    WorkspacePreviewServiceState,
)
from hhcortex.domain.workspace_preview_service import validate_workspace_preview_service_request

from ._common import maybe_await

PREVIEW_SERVICE_TIMEOUT = 25.0


def _runtime_preview_service():
    try:
        from hhcortex.runtime import workspace_preview_service as module

        fn = getattr(module, "workspace_preview_service", None)
        if callable(fn):
            return fn
    except Exception:
        pass
    return None


def _decode_state(payload) -> WorkspacePreviewServiceState:
    if payload is None or payload == b"" or payload == "":
        return WorkspacePreviewServiceState()
    if isinstance(payload, WorkspacePreviewServiceState):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        data = json.loads(payload) if payload.strip() else {}
    else:
        data = payload
    if isinstance(data, WorkspacePreviewServiceState):
        return data
    return WorkspacePreviewServiceState.from_wire(data)


class WorkspacePreviewServiceMixin:
    async def workspace_preview_service(self, ctx, run, req) -> WorkspacePreviewServiceState:
        try:
            return await asyncio.wait_for(
                self._workspace_preview_service(ctx, run, req), timeout=PREVIEW_SERVICE_TIMEOUT
            )
        except TimeoutError as err:
            raise RuntimeError("预览服务操作超时") from err

    async def _workspace_preview_service(self, ctx, run, req) -> WorkspacePreviewServiceState:
        foreign = bool(await maybe_await(self.foreign_workspace_bind(run)))
        runner = await maybe_await(self.default_execution_runner(run))
        if not foreign and not runner:
            return await self.local_workspace_preview_service(ctx, run, req)
        response = await maybe_await(
            self.forward_workspace_request(
                ctx,
                run,
                RunnerWorkspaceRequest(
                    operation=RunnerWorkspaceOperationPreviewService,
                    preview_service=req,
                ),
            )
        )
        if isinstance(response, tuple) and len(response) == 2:
            response, err = response
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        error = getattr(response, "error", "") or ""
        if error:
            if "unsupported workspace operation" in error:
                raise RuntimeError("执行机器版本过旧，请升级后再使用持续预览")
            raise RuntimeError(error)
        return _decode_state(getattr(response, "payload", None))

    async def local_workspace_preview_service(self, ctx, run, req) -> WorkspacePreviewServiceState:
        validate_workspace_preview_service_request(req)
        env = await maybe_await(self.acquire_conversation_environment(ctx, run))
        if isinstance(env, tuple) and len(env) == 2:
            env, err = env
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        fn = _runtime_preview_service()
        if fn is None:
            override = getattr(self, "workspace_preview_service_runtime", None)
            fn = override
        if fn is None:
            raise RuntimeError("runtime.WorkspacePreviewService is not available in this build")
        result = await maybe_await(fn(ctx, getattr(env, "sandbox", env), req))
        if isinstance(result, tuple) and len(result) == 2:
            state, err = result
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            return state
        return result


WorkspacePreviewService = WorkspacePreviewServiceMixin.workspace_preview_service

__all__ = [
    "PREVIEW_SERVICE_TIMEOUT",
    "WorkspacePreviewService",
    "WorkspacePreviewServiceMixin",
]