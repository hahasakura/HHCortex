"""Agent browser request handling and runner relay."""

from __future__ import annotations

import inspect
import json

from hhcortex.domain.constants import (
    RunnerWorkspaceLayoutShared,
    RunnerWorkspaceOperationBrowser,
)
from hhcortex.domain.models import (
    BrowserState,
    RunnerWorkspaceRequest,
    RunnerWorkspaceResponse,
)


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _workspace_run_id(run) -> str:
    ident = (run.execution_context.workspace_run_id or "").strip()
    if ident:
        return ident
    return run.id


def _is_browser_preview(request: RunnerWorkspaceRequest) -> bool:
    browser = request.browser
    return (
        request.operation == RunnerWorkspaceOperationBrowser
        and browser is not None
        and browser.operation in ("http", "file")
    )


def _browser_workspace_request(run, req) -> RunnerWorkspaceRequest:
    request = RunnerWorkspaceRequest(
        run_id=run.id,
        run_status=run.status,
        workspace_layout=run.execution_context.runner_workspace_layout,
        operation=RunnerWorkspaceOperationBrowser,
        browser=req,
    )
    if _is_browser_preview(request) and request.workspace_layout == RunnerWorkspaceLayoutShared:
        request.workspace_run_id = _workspace_run_id(run)
    return request


def _state_payload(state: BrowserState) -> bytes:
    return json.dumps(
        state.to_wire(),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _reason_payload(reason: str) -> bytes:
    return _state_payload(BrowserState(reason=reason))


def _runtime_call(name: str, *args, **kwargs):
    try:
        from hhcortex import runtime as runtime_pkg
    except Exception:
        return None
    for module_name in ("browser", "core"):
        try:
            module = __import__(f"hhcortex.runtime.{module_name}", fromlist=[name])
        except Exception:
            module = None
        if module is not None:
            fn = getattr(module, name, None)
            if fn is not None:
                return fn(*args, **kwargs)
    fn = getattr(runtime_pkg, name, None)
    if fn is not None:
        return fn(*args, **kwargs)
    return None


def _conversation_token(ctx, run_id: str) -> str:
    try:
        from .conversation_workspace import conversation_workspace_token

        return conversation_workspace_token(ctx, run_id) or ""
    except Exception:
        pass
    if isinstance(ctx, dict):
        token = ctx.get("conversation_workspace_token") or ""
        owner = ctx.get("conversation_workspace_run_id") or ""
        if owner and owner != run_id:
            return ""
        return token
    return ""


def _with_conversation_token(ctx, token: str, run_id: str):
    try:
        from .conversation_workspace import with_conversation_workspace_token

        return with_conversation_workspace_token(ctx, token, run_id)
    except Exception:
        pass
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["conversation_workspace_token"] = token
        out["conversation_workspace_run_id"] = run_id
        return out
    return ctx


class BrowserMixin:
    async def handle_browser_request(self, ctx, run, req) -> RunnerWorkspaceResponse:
        if req is None:
            return RunnerWorkspaceResponse(status=400, error="invalid browser request")
        runner_id = await _maybe_await(self.default_execution_runner(run))
        if runner_id:
            transport = getattr(self, "workspace_checkpoint_transport", None)
            if transport is None:
                transport = getattr(self, "WorkspaceCheckpointTransport", None)
            if transport is None:
                return RunnerWorkspaceResponse(status=503, error="runner transport unavailable")
            try:
                request = await self.browser_workspace_request(run, req)
            except Exception as exc:
                return RunnerWorkspaceResponse(payload=_reason_payload(str(exc)))
            try:
                response = await _maybe_await(transport(ctx, run, request))
                if isinstance(response, tuple) and len(response) == 2:
                    response, error = response
                    if error is not None:
                        raise error if isinstance(error, BaseException) else RuntimeError(str(error))
            except Exception as exc:
                return RunnerWorkspaceResponse(status=503, error=str(exc))
            return response
        if req.ensure:
            running = await _maybe_await(_runtime_call("browser_running", ctx, run.id))
            if not running:
                try:
                    await self.ensure_run_browser(ctx, run)
                except Exception as exc:
                    return RunnerWorkspaceResponse(payload=_reason_payload(str(exc)))
        state = await _maybe_await(_runtime_call("handle_browser", ctx, run.id, req))
        error = None
        if state is None:
            state = BrowserState(reason="Agent browser runtime unavailable")
            error = RuntimeError(state.reason)
        elif isinstance(state, tuple) and len(state) == 2:
            state, error = state
        payload = _state_payload(state)
        response = RunnerWorkspaceResponse(payload=payload)
        if error is not None:
            response.error = str(error)
            response.status = 409
        return response

    async def forward_browser_request(self, ctx, run, req):
        request = _browser_workspace_request(run, req)
        return await _maybe_await(self.request_workspace_checkpoint(ctx, run, request))

    async def browser_workspace_request(self, run, req) -> RunnerWorkspaceRequest:
        request = _browser_workspace_request(run, req)
        if not req.ensure:
            return request
        prepared = await _maybe_await(self.prepared_workspace_request(run, request))
        if isinstance(prepared, tuple) and len(prepared) == 2 and (
            prepared[1] is None or isinstance(prepared[1], BaseException)
        ):
            prepared, err = prepared
            if err is not None:
                raise err
        return prepared

    async def ensure_run_browser(self, ctx, run) -> None:
        enabled = await _maybe_await(_runtime_call("browser_enabled"))
        if enabled is False:
            raise RuntimeError("平台已关闭 Agent 浏览器")
        if _conversation_token(ctx, run.id) == "":
            token = await _maybe_await(self.begin_conversation_workspace_use(run.id))
            if isinstance(token, tuple) and len(token) == 2:
                token, error = token
                if error is not None:
                    raise error if isinstance(error, BaseException) else RuntimeError(str(error))
            try:
                prepared = await _maybe_await(self.prepare_conversation_workspace(ctx, run.id, token))
                if isinstance(prepared, tuple) and len(prepared) == 2:
                    _, error = prepared
                    if error is not None:
                        raise error if isinstance(error, BaseException) else RuntimeError(str(error))
                latest = await _maybe_await(self.repo.runs.run_state(run.id))
                if latest is not None:
                    run = latest
                ctx = _with_conversation_token(ctx, token, run.id)
            finally:
                try:
                    await _maybe_await(self.end_conversation_workspace_use(ctx, run.id, token))
                except Exception:
                    pass
        env = await _maybe_await(self.acquire_conversation_environment(ctx, run))
        if isinstance(env, tuple) and len(env) == 2:
            env, error = env
            if error is not None:
                raise error if isinstance(error, BaseException) else RuntimeError(str(error))
        sandbox = getattr(env, "sandbox", None)
        workspace = getattr(env, "workspace", None)
        if callable(workspace):
            workspace = workspace()
        server = await _maybe_await(_runtime_call("ensure_sandbox_browser", ctx, sandbox, workspace, run.id, None))
        if server is None:
            raise RuntimeError("Agent 浏览器启动失败：当前运行环境不支持，或 Chromium 不可用")


__all__ = [
    "BrowserMixin",
]
