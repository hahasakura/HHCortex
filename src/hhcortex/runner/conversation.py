"""Conversation process workspace requests."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from typing import Any

from hhcortex.domain.constants import (
    WorkspaceErrorConversationProcess,
    WorkspaceErrorConversationSetup,
    WorkspaceErrorConversationState,
)
from hhcortex.domain.models import RunnerWorkspaceRequest, RunnerWorkspaceResponse

from .client import ctx_cancelled
from .workspace_edit_gate import (
    new_workspace_busy_error,
    request_gate,
    runner_workspace_payload,
)

conversationKeyPattern = re.compile(r"^[a-f0-9]{64}$")


def _conversation_supported_driver(driver: str) -> bool:
    value = (driver or "").strip().casefold()
    return value in ("docker", "native", "local", "bwrap", "seatbelt")


async def conversation_process(daemon, ctx: Any, request: RunnerWorkspaceRequest) -> RunnerWorkspaceResponse:
    from hhcortex.runtime.conversation_assets import ConversationStateError
    from hhcortex.runtime.conversation_process import (
        ConversationProcessRequest,
        ConversationWorkspaceSetupError,
    )

    req = None
    try:
        raw = request.conversation
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            raise ValueError("conversation must be an object")
        req = ConversationProcessRequest.from_wire(data)
    except Exception:
        req = None
    if req is None or not conversationKeyPattern.match(req.session_key or ""):
        return RunnerWorkspaceResponse(
            status=400,
            code=WorkspaceErrorConversationProcess,
            error="invalid conversation process request",
        )
    root = os.path.join(daemon.cfg.default_workspace_root, ".conversations", req.session_key)
    if req.transient:
        if (request.run_id or "") != "":
            return RunnerWorkspaceResponse(
                status=400,
                code=WorkspaceErrorConversationProcess,
                error="transient processes cannot use a run workspace",
            )
        root = os.path.join(daemon.cfg.default_workspace_root, ".conversations", ".transient", req.session_key)
    workspace = ""
    if (request.run_id or "") != "":
        try:
            workspace = daemon.runner_workspace_root(request)
        except Exception as exc:
            from .workspace import runner_workspace_error

            response = runner_workspace_error(exc)
            response.code = WorkspaceErrorConversationSetup
            return response
        sandbox = request.sandbox
        driver = ""
        if sandbox is not None and getattr(sandbox, "profile", None) is not None:
            driver = getattr(sandbox.profile, "driver", "") or ""
        if sandbox is None or not _conversation_supported_driver(driver):
            return RunnerWorkspaceResponse(
                status=400,
                code=WorkspaceErrorConversationSetup,
                error="对话工作区只支持 Docker 或 native 沙箱",
            )
    with daemon.conversation_mu:
        forward = daemon.conversation_forward
    if forward is None:
        return RunnerWorkspaceResponse(
            status=400,
            code=WorkspaceErrorConversationProcess,
            error="conversation control channel unavailable",
        )

    def no_run_factory(env_ctx: Any, _root: str):
        return _no_run_conversation_factory(daemon, req, env_ctx)

    def run_factory(env_ctx: Any, native_root: str):
        return _run_conversation_factory(daemon, req, request, workspace, env_ctx, native_root)

    factory = no_run_factory if (request.run_id or "") == "" else run_factory
    from hhcortex.runtime.privileged_sandbox import with_privileged_sandbox_setting

    ctx = with_privileged_sandbox_setting(ctx, daemon.client.privileged_sandbox_setting)
    try:
        result = await daemon.conversation_processes.handle(
            ctx,
            root,
            workspace,
            request.sandbox,
            req,
            forward,
            [factory],
        )
    except Exception as exc:
        from .workspace import runner_workspace_error

        response = runner_workspace_error(exc)
        if isinstance(exc, ConversationStateError):
            response.code = WorkspaceErrorConversationState
        elif isinstance(exc, ConversationWorkspaceSetupError):
            response.code = WorkspaceErrorConversationSetup
        else:
            response.code = WorkspaceErrorConversationProcess
        return response
    return runner_workspace_payload(result)


async def _no_run_conversation_factory(daemon, req: Any, env_ctx: Any):
    from hhcortex.managedcli import BeginClaim, ReadInventory

    from .detect import lookup_cli, provider_binary_path
    from .managed_cli import default_provider_binary

    lease = None
    inventory = None
    if (daemon.cfg.managed_cli_root or "") != "":
        try:
            lease = await BeginClaim(daemon.cfg.managed_cli_root)
            inventory = ReadInventory(daemon.cfg.managed_cli_root)
            if hasattr(inventory, "__await__"):
                inventory = await inventory
        except Exception as exc:
            if lease is not None:
                try:
                    result = lease.close()
                    if hasattr(result, "__await__"):
                        await result
                except Exception:
                    pass
            return None, None, exc

    async def release() -> None:
        if lease is not None:
            try:
                result = lease.close()
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                pass

    provider = req.command.provider
    binary = ((daemon.cfg.extra_binaries or {}).get(provider, "") or "").strip()
    if not binary and inventory is not None:
        from .detect import _inventory_binary_for

        binary, ok = _inventory_binary_for(inventory, provider)
        if not ok:
            binary = ""
    if not binary:
        binary, _ = provider_binary_path(daemon.current_runtimes(), provider)
    if not binary:
        binary, _ = lookup_cli(default_provider_binary(provider) or provider)
    if not binary:
        await release()
        return None, None, RuntimeError(f"执行机器未安装 CLI {provider}")
    if req.command.argv:
        req.command.argv[0] = binary
    return None, release, None


def _once_release(release, unlock):
    done = threading.Event()
    lock = threading.Lock()

    def run() -> None:
        if done.is_set():
            return
        with lock:
            if done.is_set():
                return
            done.set()
        for callback in (release, unlock):
            if callback is not None:
                callback()

    return run


async def lock_conversation_workspace(ctx: Any, gate: Any, timeout: float = 2.0) -> None:
    end = time.monotonic() + timeout
    while True:
        if ctx_cancelled(ctx):
            raise RuntimeError("context canceled")
        if gate.try_lock():
            return
        if ctx_cancelled(ctx):
            raise RuntimeError("context canceled")
        if time.monotonic() >= end:
            raise new_workspace_busy_error("workspace is in use")
        await asyncio.sleep(0.025)


async def _run_conversation_factory(daemon, req: Any, request: RunnerWorkspaceRequest, workspace: str, env_ctx: Any, native_root: str):
    from hhcortex.runtime.conversation_sandbox import configure_conversation_sandbox
    from hhcortex.runtime.workspace_preparation import ensure_workspace_preparation

    gate = request_gate(daemon, request)
    await lock_conversation_workspace(env_ctx, gate)
    try:
        task = daemon.workspace_sandbox_task(workspace, request)
    except Exception:
        gate.unlock()
        raise
    from .run_sandbox import acquire_task_sandbox

    sb, release, err = await acquire_task_sandbox(daemon, env_ctx, task)
    if err is not None:
        gate.unlock()
        return None, None, err
    try:
        await configure_conversation_sandbox(env_ctx, sb, native_root)
        execution, err = await daemon.workspace_execution_sandbox(env_ctx, sb, request)
        if err is not None:
            raise err
        status, prep_err = await ensure_workspace_preparation(
            env_ctx,
            execution,
            request.workflow,
            request.repositories or [],
            None,
        )
        if prep_err is not None:
            raise prep_err
    except Exception as exc:
        if release is not None:
            release()
        gate.unlock()
        return None, None, exc
    gate.unlock()
    gate.rlock()
    finish = _once_release(release, gate.unlock)
    return sb, finish, None


__all__ = [
    "conversationKeyPattern",
    "conversation_process",
    "lock_conversation_workspace",
]