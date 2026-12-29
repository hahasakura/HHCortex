"""Workspace preparation, sandbox terminal routing, and execution sandboxes."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from hhcortex.domain.constants import RunKindWorkspace, RunnerWorkspaceLayoutShared, RunnerWorkspaceOperationPrepare

from .run_sandbox import task_repository_context
from .workspace_edit_gate import (
    new_workspace_busy_error,
    request_gate_key,
    runner_workspace_payload,
    workspace_busy_response,
    workspace_terminal_active_response,
)

log = logging.getLogger(__name__)

runnerWorkspacePreparationTimeout = 15 * 60.0
RUNNER_WORKSPACE_PREPARATION_TIMEOUT = runnerWorkspacePreparationTimeout


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _workspace_error(err: BaseException | str):
    from .workspace import runner_workspace_error

    if isinstance(err, BaseException):
        return runner_workspace_error(err)
    return runner_workspace_error(RuntimeError(str(err)))


def _sandbox_id(sb: Any) -> str:
    ident = getattr(sb, "id", None)
    if callable(ident):
        try:
            ident = ident()
        except TypeError:
            ident = getattr(sb, "ident", "")
    if ident is None:
        ident = ""
    return str(ident)


def _sandbox_workspace(sb: Any) -> str:
    workspace = getattr(sb, "workspace", None)
    if callable(workspace):
        try:
            workspace = workspace()
        except TypeError:
            workspace = ""
    return str(workspace or "")


def _map_load(mapping: Any, key: str) -> tuple[Any, bool]:
    if mapping is None:
        return None, False
    if isinstance(mapping, dict):
        if key in mapping:
            return mapping[key], True
        return None, False
    load = getattr(mapping, "load", None)
    if callable(load):
        try:
            result = load(key)
        except Exception:
            return None, False
        if isinstance(result, tuple) and len(result) == 2:
            return result[0], bool(result[1])
        return result, result is not None
    get = getattr(mapping, "get", None)
    if callable(get):
        value = get(key)
        return value, value is not None
    return None, False


def _map_store(mapping: Any, key: str, value: Any) -> None:
    if isinstance(mapping, dict):
        mapping[key] = value
        return
    store = getattr(mapping, "store", None)
    if callable(store):
        store(key, value)
        return
    mapping[key] = value


def _map_delete(mapping: Any, key: str) -> None:
    if isinstance(mapping, dict):
        mapping.pop(key, None)
        return
    delete = getattr(mapping, "delete", None)
    if callable(delete):
        delete(key)
        return
    pop = getattr(mapping, "pop", None)
    if callable(pop):
        pop(key, None)


_MAP_FALLBACK_LOCK = threading.Lock()


def _map_lock(mapping: Any, key: str) -> threading.Lock:
    if mapping is None:
        return threading.Lock()
    load_or_store = getattr(mapping, "load_or_store", None)
    if callable(load_or_store):
        value = load_or_store(key, threading.Lock())
        if isinstance(value, tuple):
            value = value[0]
        return value
    if isinstance(mapping, dict):
        value = mapping.get(key)
        if value is None:
            value = threading.Lock()
            mapping[key] = value
        return value
    with _MAP_FALLBACK_LOCK:
        value, ok = _map_load(mapping, key)
        if not ok:
            value = threading.Lock()
            _map_store(mapping, key, value)
        return value


def _terminal_has_run_scope(terminals: Any, run_id: str) -> bool:
    for name in ("has_run_scope", "HasRunScope"):
        fn = getattr(terminals, name, None)
        if callable(fn):
            try:
                return bool(fn(run_id))
            except Exception:
                return False
    return False


def _terminal_handle_sandbox(terminals: Any, ctx: Any, sandbox: Any, scope: str, terminal: Any, release: Any):
    for name in ("handle_sandbox", "HandleSandbox", "handle", "Handle"):
        fn = getattr(terminals, name, None)
        if callable(fn):
            if name in ("handle", "Handle"):
                return fn(ctx, sandbox, scope, terminal, release) if sandbox is not None else fn(ctx, scope, terminal, release)
            return fn(ctx, sandbox, scope, terminal, release)
    raise RuntimeError("workspace terminal pool is unavailable")


def _terminal_handle_sandbox_with_git(
    terminals: Any, ctx: Any, sandbox: Any, scope: str, terminal: Any, release: Any, credentials: Any
):
    for name in ("handle_sandbox_with_git", "HandleSandboxWithGit"):
        fn = getattr(terminals, name, None)
        if callable(fn):
            return fn(ctx, sandbox, scope, terminal, release, credentials)
    return _terminal_handle_sandbox(terminals, ctx, sandbox, scope, terminal, release)


def workspace_sandbox_task(daemon: Any, root: str, request: Any) -> Any:
    from hhcortex.domain.models import RunnerSandboxSpec, RunnerTask

    if getattr(request, "workspace_layout", "") != RunnerWorkspaceLayoutShared:
        raise RuntimeError(
            "legacy per-node workspace layout does not support environment preparation or sandbox terminals; "
            "file browsing remains available"
        )
    sandbox = getattr(request, "sandbox", None)
    workflow = getattr(request, "workflow", None)
    if sandbox is None or workflow is None:
        raise RuntimeError(
            "frozen run sandbox and workflow are required; upgrade the control plane before opening this workspace"
        )
    base_fn = getattr(daemon, "workspace_base", None)
    if callable(base_fn):
        base = base_fn(request_gate_key(request))
    else:
        from .workspace_roots import workspace_base

        base = workspace_base(daemon, request_gate_key(request))
    base = os.path.abspath(base)
    relative = os.path.relpath(os.path.abspath(root), base)
    relative = relative.replace("\\", "/")
    task = RunnerTask(
        id="workspace-" + (request.run_id or ""),
        run_id=request.run_id or "",
        provider="terminal",
        workspace=relative,
    )
    if sandbox is not None:
        if isinstance(sandbox, dict):
            sandbox = RunnerSandboxSpec.from_wire(sandbox)
        task.sandbox = sandbox
    return task


workspaceSandboxTask = workspace_sandbox_task


def once_release(*callbacks: Callable[[], Any] | None) -> Callable[[], None]:
    done = threading.Event()
    lock = threading.Lock()

    def release() -> None:
        if done.is_set():
            return
        with lock:
            if done.is_set():
                return
            done.set()
        for callback in callbacks:
            if callback is not None:
                callback()

    return release


onceRelease = once_release


class _PreparationCancel:
    def __init__(self, child: Any, handle: Any) -> None:
        self.child = child
        self.handle = handle
        self.done = False

    def cancel(self) -> None:
        if self.done:
            return
        self.done = True
        handle = self.handle
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass
        try:
            self.child.cancel()
        except Exception:
            pass


def runner_workspace_preparation_context(ctx: Any, request: Any) -> tuple[Any, Callable[[], None]]:
    from .client import new_cancel_context

    child = new_cancel_context(ctx)
    if (
        getattr(request, "operation", "") == RunnerWorkspaceOperationPrepare
        and getattr(request, "run_kind", "") == RunKindWorkspace
    ):
        return child, _PreparationCancel(child, None).cancel

    handle = None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        handle = loop.call_later(runnerWorkspacePreparationTimeout, child.cancel)
    return child, _PreparationCancel(child, handle).cancel


runnerWorkspacePreparationContext = runner_workspace_preparation_context


async def prepare_runner_workspace(daemon: Any, ctx: Any, root: str, request: Any) -> Any:
    from hhcortex.domain.models import RunnerWorkspaceResponse
    from hhcortex.runtime.workspace_preparation import ensure_workspace_preparation

    prepared_ctx, cancel = runner_workspace_preparation_context(ctx, request)
    try:
        try:
            task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
        except Exception as exc:
            return _workspace_error(exc)
        gate_fn = getattr(daemon, "request_gate", None)
        gate = gate_fn(request) if callable(gate_fn) else None
        if gate is None:
            from .workspace_edit_gate import request_gate

            gate = request_gate(daemon, request)
        key = request_gate_key(request)
        if not gate.try_lock():
            if gate.try_rlock():
                try:
                    state = await _maybe_await(daemon.runner_workspace_preparation_status(prepared_ctx, root, request))
                finally:
                    gate.unlock()
                if getattr(state, "status", "") == "ready":
                    return runner_workspace_payload(state)
            preparing, _active = _map_load(getattr(daemon, "workspace_preparing", None), key)
            terminals = getattr(daemon, "workspace_terminals", None)
            if not preparing and terminals is not None and (
                _terminal_has_run_scope(terminals, request.run_id or "")
                or (key != (request.run_id or "") and _terminal_has_run_scope(terminals, key))
            ):
                return workspace_terminal_active_response(
                    "workspace is in use: a workspace terminal is still open; close it before continuing"
                )
            return workspace_busy_response(
                "workspace is in use; preparation waits for active execution or terminal to finish"
            )
        try:
            preparing_map = getattr(daemon, "workspace_preparing", None)
            _map_store(preparing_map, key, True)
            try:
                try:
                    await asyncio.to_thread(os.makedirs, root, 0o700, exist_ok=True)
                except OSError as exc:
                    return _workspace_error(exc)
                sb, release, err = await _maybe_await(daemon.acquire_task_sandbox(prepared_ctx, task))
                if err is not None:
                    return _workspace_error(err)
                try:
                    checkout_ctx = task_repository_context(
                        daemon, prepared_ctx, task, sb, request.preparation_invocation
                    )
                    try:
                        await _maybe_await(
                            daemon.checkout_invocation_repositories(
                                checkout_ctx,
                                root,
                                request.preparation_invocation,
                                getattr(request, "refresh_clean_repositories", False),
                            )
                        )
                    except Exception as exc:
                        return _workspace_error(RuntimeError(f"prepare workspace repositories: {exc}"))
                    execution, execution_err = await _maybe_await(
                        daemon.workspace_execution_sandbox(prepared_ctx, sb, request)
                    )
                    if execution_err is not None:
                        return _workspace_error(execution_err)
                    status, prep_err = await ensure_workspace_preparation(
                        checkout_ctx,
                        execution,
                        request.workflow,
                        request.repositories or [],
                        None,
                    )
                    if prep_err is not None:
                        return RunnerWorkspaceResponse(status=409, error=str(prep_err))
                    return runner_workspace_payload(status)
                finally:
                    if release is not None:
                        release()
            finally:
                _map_delete(preparing_map, key)
        finally:
            gate.unlock()
    finally:
        cancel()


prepareRunnerWorkspace = prepare_runner_workspace


async def handle_runner_workspace_terminal(
    daemon: Any, ctx: Any, root: str, scope: str, request: Any, concurrent: bool
) -> tuple[Any, BaseException | None]:
    from hhcortex.domain.models import WorkspaceTerminalRequest
    from hhcortex.runtime.workspace_preparation import ensure_workspace_preparation
    from hhcortex.runtime.workspace_terminal import TerminalGitCredentials, TerminalResult

    terminal = getattr(request, "terminal", None)
    if terminal is None:
        terminal = WorkspaceTerminalRequest()
    terminals = daemon.workspace_terminals
    if getattr(terminal, "operation", "") != "open":
        try:
            result = await _maybe_await(
                _terminal_handle_sandbox(terminals, ctx, None, scope, terminal, None)
            )
            if isinstance(result, tuple) and len(result) == 2:
                return result[0], result[1]
            return result, None
        except Exception as exc:
            return TerminalResult(), exc

    expires_at = getattr(terminal, "expires_at", None)
    if expires_at is not None and getattr(expires_at, "year", 0) > 1:
        now = dt.datetime.now(dt.UTC)
        if isinstance(expires_at, dt.datetime):
            expires = expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=dt.UTC)
            if not expires.astimezone(dt.UTC) > now:
                return TerminalResult(), RuntimeError("terminal authorization has expired")

    prepared_ctx, cancel = runner_workspace_preparation_context(ctx, request)
    try:
        try:
            task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
        except Exception as exc:
            return TerminalResult(), exc
        gate_fn = getattr(daemon, "request_gate", None)
        gate = gate_fn(request) if callable(gate_fn) else None
        if gate is None:
            from .workspace_edit_gate import request_gate

            gate = request_gate(daemon, request)
        key = request_gate_key(request)
        if not gate.try_lock():
            if concurrent:
                return await open_busy_group_terminal(daemon, prepared_ctx, root, scope, request, task)
            return TerminalResult(), new_workspace_busy_error(
                "workspace is in use; finish active execution before preparing the terminal"
            )
        unlock = once_release(gate.unlock)
        preparing_map = getattr(daemon, "workspace_preparing", None)
        _map_store(preparing_map, key, True)
        try:
            sb, release_sandbox, err = await _maybe_await(daemon.acquire_task_sandbox(prepared_ctx, task))
            if err is not None:
                unlock()
                return TerminalResult(), err
            release = once_release(release_sandbox, unlock)
            checkout_ctx = task_repository_context(
                daemon, prepared_ctx, task, sb, request.preparation_invocation
            )
            try:
                await _maybe_await(
                    daemon.checkout_invocation_repositories(
                        checkout_ctx, root, request.preparation_invocation, False
                    )
                )
            except Exception as exc:
                release()
                return TerminalResult(), RuntimeError(f"prepare workspace repositories: {exc}")
            execution, execution_err = await _maybe_await(
                daemon.workspace_execution_sandbox(prepared_ctx, sb, request)
            )
            if execution_err is not None:
                release()
                return TerminalResult(), execution_err
            _, prep_err = await ensure_workspace_preparation(
                checkout_ctx,
                execution,
                request.workflow,
                request.repositories or [],
                None,
            )
            if prep_err is not None:
                release()
                return TerminalResult(), prep_err
            if concurrent:
                unlock()
                gate.rlock()
                release = once_release(release_sandbox, gate.unlock)
            credentials = TerminalGitCredentials(
                https=dict(getattr(request, "terminal_git_http_credentials", None) or {}),
                ssh_keys=dict(getattr(request, "terminal_git_ssh_keys", None) or {}),
            )
            try:
                result = await _maybe_await(
                    _terminal_handle_sandbox_with_git(
                        terminals, prepared_ctx, execution, scope, terminal, release, credentials
                    )
                )
            except Exception as exc:
                release()
                return TerminalResult(), exc
            if isinstance(result, tuple) and len(result) == 2:
                res, res_err = result
                if res_err is not None:
                    release()
                    return res, res_err
                return res, None
            return result, None
        finally:
            _map_delete(preparing_map, key)
    finally:
        cancel()


handleRunnerWorkspaceTerminal = handle_runner_workspace_terminal


async def workspace_execution_sandbox(daemon: Any, ctx: Any, sb: Any, request: Any) -> tuple[Any, BaseException | None]:
    from hhcortex.domain.models import AgentAssetBundle
    from hhcortex.runtime.core import RunCredentials
    from hhcortex.runtime.git_workspace_tools import refresh_workspace_git_tools
    from hhcortex.runtime.mcp_provision import provision_mcp_assets, without_unprovisionable_mcp
    from hhcortex.runtime.platform_mcp import prepare_mcp_servers
    from hhcortex.runtime.remote_sandbox import with_sandbox_credentials

    try:
        await _maybe_await(refresh_workspace_git_tools(ctx, sb))
    except Exception as exc:
        return None, exc
    credentials = RunCredentials()
    inv = getattr(request, "preparation_invocation", None)
    if inv is not None:
        credentials.git_http_credentials = dict(getattr(inv, "git_http_credentials", None) or {})
        credentials.git_ssh_keys = dict(getattr(inv, "git_ssh_keys", None) or {})
        credentials.git_user_name = getattr(inv, "git_user_name", "") or ""
        credentials.git_user_email = getattr(inv, "git_user_email", "") or ""
        servers = list(getattr(inv, "mcp_call_servers", None) or [])
        assets_obj = getattr(inv, "assets", None)
        inv_mcp_servers = list(getattr(assets_obj, "mcp_servers", None) or []) if assets_obj is not None else []
        if not servers:
            servers = inv_mcp_servers
        mcp_files = getattr(assets_obj, "mcp_files", None) if assets_obj is not None else None
        bundle = AgentAssetBundle(mcp_servers=servers, mcp_files=dict(mcp_files or {}))
        target_fn = getattr(daemon, "mcp_target", None)
        if callable(target_fn):
            target = target_fn(False)
        else:
            from hhcortex.runtime.platform_mcp import MCPTarget

            target = MCPTarget()
        assets, _skipped, prep_err = prepare_mcp_servers(bundle, target)
        if prep_err is not None:
            return None, RuntimeError(f"prepare workspace MCP: {prep_err}")
        assets, skipped = without_unprovisionable_mcp(sb, assets)
        if skipped:
            log.info(
                "workspace %s: skipped MCP %s (install script needs docker, bwrap or seatbelt)",
                getattr(request, "run_id", ""),
                ", ".join(str(item) for item in skipped),
            )
        try:
            await _maybe_await(
                provision_mcp_assets(ctx, sb, _sandbox_workspace(sb), assets, None)
            )
        except Exception as exc:
            return None, RuntimeError(f"provision workspace MCP: {exc}")
        credentials.mcp_servers = list(getattr(assets, "mcp_servers", None) or [])
    return with_sandbox_credentials(sb, credentials), None


workspaceExecutionSandbox = workspace_execution_sandbox


async def runner_workspace_preparation_status(daemon: Any, ctx: Any, root: str, request: Any) -> Any:
    from hhcortex.runtime.workspace_preparation import (
        WorkspacePreparationStatus,
        read_workspace_preparation_status,
        workspace_preparation_reusable,
        workspace_preparation_trivial,
    )
    from hhcortex.runtime.workspace_terminal_sandbox import read_sandbox_environment_identity

    state = WorkspacePreparationStatus(status="unprepared", steps=[])
    try:
        task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
    except Exception as exc:
        state.error = str(exc)
        return state
    try:
        sb, release = daemon.acquire_existing_task_sandbox(task)
    except Exception as exc:
        state.error = str(exc)
        return state
    if sb is None:
        state.error = "工作区执行环境需要重新准备"
        return state
    try:
        state = read_workspace_preparation_status(root, _sandbox_id(sb))
        preparing, active = _map_load(getattr(daemon, "workspace_preparing", None), request_gate_key(request))
        if getattr(state, "status", "") == "preparing" and not active:
            state.status = "unprepared"
            state.error = "上次工作区准备已中断，请重新准备"
        if getattr(state, "status", "") != "ready":
            workflow = getattr(request, "workflow", None)
            if getattr(state, "status", "") != "preparing" and workflow is not None and workspace_preparation_trivial(workflow):
                return WorkspacePreparationStatus(status="ready", steps=[])
            return state
        epoch = ""
        identity_err: BaseException | None = None
        try:
            epoch = await _maybe_await(read_sandbox_environment_identity(ctx, sb))
        except Exception as exc:
            identity_err = exc
        if identity_err is not None or not workspace_preparation_reusable(
            state, request.workflow, request.repositories or [], epoch
        ):
            state.status = "unprepared"
            state.error = "工作区执行环境或准备配置已变化，需要重新准备"
        return state
    finally:
        if release is not None:
            release()


runnerWorkspacePreparationStatus = runner_workspace_preparation_status


async def open_busy_group_terminal(
    daemon: Any, ctx: Any, root: str, scope: str, request: Any, task: Any
) -> tuple[Any, BaseException | None]:
    from hhcortex.runtime.core import RunCredentials
    from hhcortex.runtime.remote_sandbox import with_sandbox_credentials
    from hhcortex.runtime.workspace_preparation import (
        read_workspace_preparation_status,
        workspace_preparation_reusable,
        workspace_preparation_trivial,
    )
    from hhcortex.runtime.workspace_terminal import TerminalGitCredentials, TerminalResult
    from hhcortex.runtime.workspace_terminal_sandbox import read_sandbox_environment_identity

    gate_fn = getattr(daemon, "request_gate", None)
    gate = gate_fn(request) if callable(gate_fn) else None
    if gate is None:
        from .workspace_edit_gate import request_gate

        gate = request_gate(daemon, request)
    if not gate.try_rlock():
        return TerminalResult(), new_workspace_busy_error(
            "workspace preparation is in progress; retry after it finishes"
        )
    try:
        sb, release_sandbox = daemon.acquire_existing_task_sandbox(task)
    except Exception as exc:
        gate.unlock()
        return TerminalResult(), exc
    if sb is None:
        gate.unlock()
        return TerminalResult(), RuntimeError("workspace environment is not prepared")
    release = once_release(release_sandbox, gate.unlock)
    workflow = getattr(request, "workflow", None)
    try:
        state = read_workspace_preparation_status(root, _sandbox_id(sb))
        epoch = ""
        identity_err: BaseException | None = None
        try:
            epoch = await _maybe_await(read_sandbox_environment_identity(ctx, sb))
        except Exception as exc:
            identity_err = exc
        if workflow is not None and not workspace_preparation_trivial(workflow) and (
            identity_err is not None
            or not workspace_preparation_reusable(state, workflow, request.repositories or [], epoch)
        ):
            release()
            return TerminalResult(), RuntimeError(
                "workspace environment changed; wait until active execution finishes before preparing"
            )
        credentials = RunCredentials()
        inv = getattr(request, "preparation_invocation", None)
        if inv is not None:
            credentials.git_user_name = getattr(inv, "git_user_name", "") or ""
            credentials.git_user_email = getattr(inv, "git_user_email", "") or ""
        wrapped = with_sandbox_credentials(sb, credentials)
        terminal = request.terminal
        git_credentials = TerminalGitCredentials(
            https=dict(getattr(request, "terminal_git_http_credentials", None) or {}),
            ssh_keys=dict(getattr(request, "terminal_git_ssh_keys", None) or {}),
        )
        try:
            result = await _maybe_await(
                _terminal_handle_sandbox_with_git(
                    daemon.workspace_terminals, ctx, wrapped, scope, terminal, release, git_credentials
                )
            )
        except Exception as exc:
            release()
            return TerminalResult(), exc
        if isinstance(result, tuple) and len(result) == 2:
            res, res_err = result
            if res_err is not None:
                release()
                return res, res_err
            return res, None
        return result, None
    except BaseException:
        raise


openBusyGroupTerminal = open_busy_group_terminal


async def record_runner_workspace_preparation(daemon: Any, ctx: Any, root: str, request: Any) -> Any:
    from hhcortex.domain.models import RunnerWorkspaceResponse
    from hhcortex.runtime.workspace_preparation import record_workspace_preparation

    try:
        task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
    except Exception as exc:
        return _workspace_error(exc)
    gate_fn = getattr(daemon, "request_gate", None)
    gate = gate_fn(request) if callable(gate_fn) else None
    if gate is None:
        from .workspace_edit_gate import request_gate

        gate = request_gate(daemon, request)
    if not gate.try_rlock():
        return workspace_busy_response("workspace preparation is in progress")
    try:
        sb, release = daemon.acquire_existing_task_sandbox(task)
        if sb is None:
            return RunnerWorkspaceResponse(
                status=409,
                error="the script execution environment is no longer available; cannot record it as prepared",
            )
        try:
            output = getattr(request, "preparation_output", "") or ""
            raw = output.encode("utf-8")
            if len(raw) > 32 << 10:
                output = raw[: 32 << 10].decode("utf-8", errors="ignore")
            lock = _map_lock(getattr(daemon, "workspace_preparation", None), request_gate_key(request))
            with lock:
                state, err = await record_workspace_preparation(
                    ctx,
                    sb,
                    request.workflow,
                    request.repositories or [],
                    getattr(request, "preparation_node_id", "") or "",
                    output,
                )
                if err is not None:
                    return RunnerWorkspaceResponse(status=409, error=str(err))
                return runner_workspace_payload(state)
        finally:
            if release is not None:
                release()
    finally:
        gate.unlock()


recordRunnerWorkspacePreparation = record_runner_workspace_preparation


__all__ = [
    "RUNNER_WORKSPACE_PREPARATION_TIMEOUT",
    "handleRunnerWorkspaceTerminal",
    "handle_runner_workspace_terminal",
    "onceRelease",
    "once_release",
    "openBusyGroupTerminal",
    "open_busy_group_terminal",
    "prepareRunnerWorkspace",
    "prepare_runner_workspace",
    "recordRunnerWorkspacePreparation",
    "record_runner_workspace_preparation",
    "runnerWorkspacePreparationContext",
    "runnerWorkspacePreparationStatus",
    "runnerWorkspacePreparationTimeout",
    "runner_workspace_preparation_context",
    "runner_workspace_preparation_status",
    "workspaceExecutionSandbox",
    "workspaceSandboxTask",
    "workspace_execution_sandbox",
    "workspace_sandbox_task",
]