"""Persistent preview service through the workspace sandbox."""

from __future__ import annotations

from hhcortex.domain.models import RunnerWorkspaceRequest, RunnerWorkspaceResponse

from .workspace_edit_gate import request_gate, runner_workspace_payload, workspace_busy_response


async def workspace_preview_service_request(daemon, ctx, root: str, request: RunnerWorkspaceRequest) -> RunnerWorkspaceResponse:
    from hhcortex.domain.workspace_preview_service import validate_workspace_preview_service_request
    from hhcortex.runtime.workspace_preview_service import workspace_preview_service

    req = request.preview_service
    if req is None:
        return RunnerWorkspaceResponse(status=400, error="invalid preview service request")
    try:
        validate_workspace_preview_service_request(req)
    except Exception as exc:
        return RunnerWorkspaceResponse(status=400, error=str(exc))
    if daemon.cfg.disable_run_sandbox_reuse:
        return RunnerWorkspaceResponse(status=409, error="持续预览需要执行机器启用工作区沙箱复用")
    try:
        task = daemon.workspace_sandbox_task(root, request)
    except Exception as exc:
        from .workspace import runner_workspace_error

        return runner_workspace_error(exc)
    gate = request_gate(daemon, request)
    if not gate.try_rlock():
        return workspace_busy_response("workspace is still in use")
    try:
        from .run_sandbox import acquire_task_sandbox

        sb, release, err = await acquire_task_sandbox(daemon, ctx, task)
        if err is not None:
            from .workspace import runner_workspace_error

            return runner_workspace_error(err)
        try:
            state = await workspace_preview_service(ctx, sb, req)
        except Exception as exc:
            from .workspace import runner_workspace_error

            return runner_workspace_error(exc)
        finally:
            if release is not None:
                release()
        return runner_workspace_payload(state)
    finally:
        gate.unlock()


workspace_preview_service_task = workspace_preview_service_request

__all__ = ["workspace_preview_service_request", "workspace_preview_service_task"]