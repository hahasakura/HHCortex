"""Workspace control-channel transport and service handler."""

from __future__ import annotations

import json
import os
from typing import Any

from hhcortex.domain.constants import (
    RunnerWorkspaceOperationArtifacts,
    RunnerWorkspaceOperationBrowser,
    RunnerWorkspaceOperationCheckouts,
    RunnerWorkspaceOperationCheckpoint,
    RunnerWorkspaceOperationCheckpointAppend,
    RunnerWorkspaceOperationCheckpointClose,
    RunnerWorkspaceOperationCheckpointCommit,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointStatus,
    RunnerWorkspaceOperationCheckpointUpload,
    RunnerWorkspaceOperationPreparationRecord,
    RunnerWorkspaceOperationPreparationStatus,
    RunnerWorkspaceOperationPrepare,
    RunnerWorkspaceOperationPreviewService,
    RunnerWorkspaceOperationReclaim,
    RunnerWorkspaceOperationRestore,
    RunnerWorkspaceOperationTerminal,
    WorkspaceErrorBusy,
)
from hhcortex.domain.models import (
    RunnerWorkspaceRequest,
    RunnerWorkspaceResponse,
)
from hhcortex.domain.run import (
    run_has_active_node,
    run_is_workspace,
    run_uses_conversation_workspace,
)
from hhcortex.domain.runner_workspace import is_workspace_checkpoint_transfer_operation

from ._common import ensure_utc, is_zero_time, maybe_await, repo_call
from .run_control import CONTROL_TOKEN_HEADER
from .workspace_owner import shares_workspace

ERR_WORKSPACE_CONTROL_CONFIGURATION = "工作区控制通道配置错误"


class WorkspaceControlConfigurationError(RuntimeError):
    """Error raised when workspace control configuration is invalid."""


ErrWorkspaceControlConfiguration = WorkspaceControlConfigurationError


def _trim(value: Any) -> str:
    return (value or "").strip() if isinstance(value, str) else ""


def workspace_operation_label(operation: str) -> str:
    if operation == RunnerWorkspaceOperationCheckpointStatus:
        return "检查工作区恢复状态"
    if operation in (
        RunnerWorkspaceOperationCheckpointExport,
        RunnerWorkspaceOperationCheckpointRead,
        RunnerWorkspaceOperationCheckpointClose,
    ):
        return "保存工作区快照"
    if operation in (
        RunnerWorkspaceOperationCheckpointUpload,
        RunnerWorkspaceOperationCheckpointAppend,
        RunnerWorkspaceOperationCheckpointCommit,
    ):
        return "恢复工作区快照"
    if operation == RunnerWorkspaceOperationCheckpoint:
        return "保存工作区快照"
    if operation == RunnerWorkspaceOperationRestore:
        return "恢复工作区快照"
    if operation == RunnerWorkspaceOperationReclaim:
        return "回收工作区"
    if operation == RunnerWorkspaceOperationPrepare:
        return "重建工作区环境"
    if operation == RunnerWorkspaceOperationPreparationStatus:
        return "检查工作区环境"
    if operation == RunnerWorkspaceOperationPreparationRecord:
        return "记录工作区准备结果"
    if operation == RunnerWorkspaceOperationArtifacts:
        return "恢复归档产物"
    if operation == RunnerWorkspaceOperationBrowser:
        return "连接 Agent 浏览器"
    if operation == RunnerWorkspaceOperationPreviewService:
        return "操作预览服务"
    if operation == RunnerWorkspaceOperationTerminal:
        return "访问工作区终端"
    return "访问工作区"


def _get_locked(obj: Any, *names: str, default: Any = None) -> Any:
    mu = getattr(obj, "mu", None)
    if mu is not None and hasattr(mu, "__enter__"):
        try:
            with mu:
                for name in names:
                    if hasattr(obj, name):
                        return getattr(obj, name)
                return default
        except Exception:
            pass
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


async def post_workspace_request(
    ctx: Any,
    base: str,
    token: str,
    request: RunnerWorkspaceRequest,
) -> tuple[RunnerWorkspaceResponse, BaseException | None]:
    operation = workspace_operation_label(request.operation)
    try:
        body = json.dumps(request.to_wire(), ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    except Exception as err:
        return RunnerWorkspaceResponse(), err if isinstance(err, BaseException) else RuntimeError(str(err))
    url = (base or "").rstrip("/") + "/internal/workspace-checkpoint"
    headers = {
        CONTROL_TOKEN_HEADER: token,
        "Content-Type": "application/json",
    }
    try:
        import httpx

        async with httpx.AsyncClient(follow_redirects=False) as client:
            resp = await client.post(url, content=body, headers=headers)
    except Exception as err:
        return RunnerWorkspaceResponse(), err if isinstance(err, BaseException) else RuntimeError(str(err))
    status = resp.status_code
    if status != 200:
        if status == 400 and request.operation == RunnerWorkspaceOperationCheckpointStatus:
            return (
                RunnerWorkspaceResponse(status=400, error="unsupported workspace operation"),
                None,
            )
        if status in (401, 403):
            return RunnerWorkspaceResponse(), WorkspaceControlConfigurationError(
                f"{ERR_WORKSPACE_CONTROL_CONFIGURATION}：{operation}认证失败（HTTP {status}）；"
                "请核对 API/Worker 的 AGENTFLOW_CONTROL_TOKEN 和内部 API 地址"
            )
        return RunnerWorkspaceResponse(), RuntimeError(
            f"{operation}失败：工作区控制服务返回 HTTP {status}"
        )
    try:
        data = resp.json()
        result = (
            data
            if isinstance(data, RunnerWorkspaceResponse)
            else RunnerWorkspaceResponse.from_wire(data)
        )
        return result, None
    except Exception as err:
        return RunnerWorkspaceResponse(), err if isinstance(err, BaseException) else RuntimeError(str(err))


class WorkspaceCheckpointTransportMixin:
    """Engine methods for workspace checkpoint transport."""

    def workspace_control_api(self) -> tuple[str, str]:
        api_base = _get_locked(self, "workspace_control_base", default="") or ""
        token = _get_locked(self, "control_token", default="") or ""
        return str(api_base), str(token)

    async def request_workspace_checkpoint(
        self, ctx: Any, run: Any, request: RunnerWorkspaceRequest
    ) -> tuple[RunnerWorkspaceResponse, BaseException | None]:
        api_base, token = self.workspace_control_api()
        base = ""
        runner_id = await maybe_await(self.default_execution_runner(run))
        foreign = False
        if not runner_id:
            foreign = bool(await maybe_await(self.foreign_workspace_bind(run)))
        if runner_id:
            transport = getattr(self, "workspace_checkpoint_transport", None)
            if transport is None:
                transport = getattr(self, "WorkspaceCheckpointTransport", None)
            if transport is not None:
                result = await maybe_await(transport(ctx, run, request))
                if isinstance(result, tuple) and len(result) == 2:
                    response, err = result
                    if err is not None and not isinstance(err, BaseException):
                        err = RuntimeError(str(err))
                    return response, err
                return result, None
            base = api_base
        elif foreign:
            base = await maybe_await(
                repo_call(
                    self.repo,
                    "workspace_host_control_url",
                    getattr(run, "workspace_host", "") or "",
                    domain="engine_instances",
                )
            )
        operation = workspace_operation_label(request.operation)
        if token == "":
            return RunnerWorkspaceResponse(), WorkspaceControlConfigurationError(
                f"{ERR_WORKSPACE_CONTROL_CONFIGURATION}：无法{operation}；"
                "请为 API 和 Worker 配置相同的 AGENTFLOW_CONTROL_TOKEN"
            )
        if base == "":
            hint = "工作区所属 Worker 未公布有效的 AGENTFLOW_CONTROL_URL"
            if runner_id:
                hint = "Worker 未配置内部 API 地址 AGENTFLOW_API_URL"
            return RunnerWorkspaceResponse(), WorkspaceControlConfigurationError(
                f"{ERR_WORKSPACE_CONTROL_CONFIGURATION}：无法{operation}；{hint}"
            )
        if not request.checkpoint_lease:
            from .conversation_workspace import conversation_workspace_token

            request.checkpoint_lease = conversation_workspace_token(ctx, request.run_id)
        return await post_workspace_request(ctx, base, token, request)

    async def owns_workspace_checkpoint_lease(
        self, run: Any, request: RunnerWorkspaceRequest
    ) -> bool:
        if not request.checkpoint_lease:
            return False
        meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
        if meta is None:
            return False
        lease_until = getattr(meta, "lease_until", None)
        now = _now_utc()
        return (
            (getattr(meta, "lease_token", "") or "") == request.checkpoint_lease
            and lease_until is not None
            and lease_until > now
        )

    async def owns_execution_restore_lease(
        self, run: Any, request: RunnerWorkspaceRequest
    ) -> bool:
        if (
            (getattr(run, "status", "") or "") != "running"
            or not is_zero_time(getattr(run, "workspace_cleaned_at", None))
            or not request.checkpoint_lease
        ):
            return False
        if request.operation not in (
            RunnerWorkspaceOperationRestore,
            RunnerWorkspaceOperationCheckpointCommit,
            RunnerWorkspaceOperationCheckpointStatus,
            RunnerWorkspaceOperationCheckpointExport,
            RunnerWorkspaceOperationCheckpoint,
        ):
            return False
        meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
        if meta is None:
            return False
        lease_until = getattr(meta, "lease_until", None)
        if not (
            (getattr(meta, "lease_token", "") or "") == request.checkpoint_lease
            and lease_until is not None
            and lease_until > _now_utc()
            and getattr(meta, "saved_at", None) is not None
            and not (getattr(meta, "error", "") or "")
        ):
            return False
        terminals = getattr(self, "workspace_terminals", None)
        has_scope = getattr(terminals, "has_run_scope", None) if terminals is not None else None
        if callable(has_scope) and has_scope(run.id):
            return False
        active = getattr(self, "workspace_active", None)
        if active is None:
            active = getattr(self, "WorkspaceActive", None)
        if active is not None:
            if await maybe_await(active(run)):
                return False
        return True

    async def discard_empty_workspace_container(
        self, ctx: Any, run_id: str, root: str
    ) -> None:
        try:
            info = os.lstat(root)
        except OSError:
            return
        if not _is_dir_stat(info):
            return
        try:
            from hhcortex.runtime.workspace_checkpoint import workspace_dir_has_content

            has_content = await maybe_await(workspace_dir_has_content(root))
        except Exception:
            return
        if has_content:
            return
        release = getattr(self, "release_run_environment", None)
        if callable(release):
            err = await maybe_await(release(run_id, False))
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        sandboxes = getattr(self, "sandboxes", None)
        discard = getattr(sandboxes, "discard_run_container", None) if sandboxes is not None else None
        if callable(discard):
            await maybe_await(discard(ctx, run_id))
        return

    async def handle_workspace_checkpoint(
        self, request: RunnerWorkspaceRequest, token_header: str, ctx: Any = None
    ) -> tuple[int, Any]:
        configured = bool(
            _get_locked(self, "control_token", default="")
        )
        ok_fn = getattr(self, "control_token_ok", None)
        if not configured or not callable(ok_fn) or not ok_fn(token_header):
            return 401, "unauthorized\n"
        if isinstance(request, dict):
            request = RunnerWorkspaceRequest.from_wire(request)
        run = await repo_call(self.repo, "run_state", request.run_id, domain="runs")
        if run is None:
            return 404, "run not found\n"
        if request.operation == RunnerWorkspaceOperationBrowser:
            response = await maybe_await(
                self.handle_browser_request(ctx, run, request.browser)
            )
            return 200, response
        if request.operation == RunnerWorkspaceOperationPreviewService:
            if request.preview_service is None:
                return 400, "invalid preview service request\n"
            try:
                state = await maybe_await(
                    self.local_workspace_preview_service(ctx, run, request.preview_service)
                )
                payload = state.to_wire() if hasattr(state, "to_wire") else state
                response = RunnerWorkspaceResponse(payload=payload)
            except Exception as err:
                response = RunnerWorkspaceResponse(status=409, error=str(err))
            return 200, response
        transfer = is_workspace_checkpoint_transfer_operation(request.operation)
        runner_id = await maybe_await(self.default_execution_runner(run))
        probe = request.operation == RunnerWorkspaceOperationCheckpointStatus or (
            request.operation == RunnerWorkspaceOperationCheckouts and bool(runner_id)
        )
        if not probe and not transfer and request.operation not in (
            RunnerWorkspaceOperationPreparationRecord,
            RunnerWorkspaceOperationPrepare,
            RunnerWorkspaceOperationPreparationStatus,
            RunnerWorkspaceOperationTerminal,
            RunnerWorkspaceOperationCheckpoint,
            RunnerWorkspaceOperationRestore,
            RunnerWorkspaceOperationReclaim,
            RunnerWorkspaceOperationArtifacts,
        ):
            return 400, "unsupported operation\n"
        if request.operation == RunnerWorkspaceOperationTerminal and (
            request.terminal is None or request.terminal_owner <= 0
        ):
            return 400, "invalid terminal request\n"
        artifacts_allowed = request.operation == RunnerWorkspaceOperationArtifacts and (
            run_is_workspace(run)
            or (
                getattr(run, "status", "") not in ("running", "queued")
                and not run_has_active_node(run)
            )
        )
        interactive = request.operation in (
            RunnerWorkspaceOperationPreparationRecord,
            RunnerWorkspaceOperationPrepare,
            RunnerWorkspaceOperationPreparationStatus,
            RunnerWorkspaceOperationTerminal,
        )
        transfer_aux = transfer and request.operation not in (
            RunnerWorkspaceOperationCheckpointExport,
            RunnerWorkspaceOperationCheckpointCommit,
        )
        restore_during_execution = await self.owns_execution_restore_lease(run, request)
        idle_for_checkpoint = bool(
            await maybe_await(self.conversation_workspace_idle(run))
        ) and (
            getattr(run, "status", "") != "waiting"
            or run_is_workspace(run)
            or not is_zero_time(getattr(run, "workspace_cleaned_at", None))
            or await self.owns_workspace_checkpoint_lease(run, request)
        )
        if (
            not probe
            and not interactive
            and (
                shares_workspace(run)
                or (
                    not artifacts_allowed
                    and not transfer_aux
                    and not restore_during_execution
                    and not idle_for_checkpoint
                )
            )
        ):
            return 409, "workspace in use\n"
        request.run_status = getattr(run, "status", "") or ""
        request.run_kind = getattr(run, "kind", "") or ""
        execution = getattr(run, "execution_context", None)
        request.workspace_layout = (
            getattr(execution, "runner_workspace_layout", "") or ""
            if execution is not None
            else ""
        )
        if interactive or (
            request.operation == RunnerWorkspaceOperationCheckouts
            and run_uses_conversation_workspace(run)
        ):
            try:
                prepared = await maybe_await(self.prepared_workspace_request(run, request))
                if isinstance(prepared, tuple) and len(prepared) == 2:
                    prepared, prep_err = prepared
                    if prep_err is not None:
                        raise prep_err if isinstance(prep_err, BaseException) else RuntimeError(
                            str(prep_err)
                        )
                request = prepared
            except Exception as err:
                return 409, str(err) + "\n"
        result = RunnerWorkspaceResponse()
        if runner_id:
            transport = getattr(self, "workspace_checkpoint_transport", None)
            if transport is None:
                transport = getattr(self, "WorkspaceCheckpointTransport", None)
            if transport is None:
                return 503, "runner transport unavailable\n"
            request.checkpoint_lease = ""
            try:
                out = await maybe_await(transport(ctx, run, request))
                if isinstance(out, tuple) and len(out) == 2:
                    out, err = out
                    if err is not None:
                        raise err if isinstance(err, BaseException) else RuntimeError(str(err))
                result = out
            except Exception as err:
                result = RunnerWorkspaceResponse(status=503, error=str(err))
        elif interactive:
            result = await self._handle_interactive_workspace_request(ctx, run, request)
        else:
            try:
                result = await self._handle_local_workspace_request(ctx, run, request, probe, transfer)
            except WorkspaceLocalRequestError as err:
                return 409, str(err) + "\n"
            except WorkspaceCleanupNotReservedError as err:
                return 409, str(err) + "\n"
        return 200, result

    async def _handle_interactive_workspace_request(
        self, ctx: Any, run: Any, request: RunnerWorkspaceRequest
    ) -> RunnerWorkspaceResponse:
        result = RunnerWorkspaceResponse()
        if request.operation == RunnerWorkspaceOperationPreparationRecord:
            try:
                env = await maybe_await(self.acquire_conversation_environment(ctx, run))
                if isinstance(env, tuple) and len(env) == 2:
                    env, env_err = env
                    if env_err is not None:
                        raise env_err if isinstance(env_err, BaseException) else RuntimeError(
                            str(env_err)
                        )
                from hhcortex.runtime.workspace_preparation import record_workspace_preparation

                lock = getattr(env, "node_mu", None)
                if lock is not None and hasattr(lock, "__enter__"):
                    with lock:
                        state, err = await maybe_await(
                            record_workspace_preparation(
                                ctx,
                                getattr(env, "sandbox", env),
                                request.workflow,
                                request.repositories,
                                request.preparation_node_id,
                                request.preparation_output,
                            )
                        )
                else:
                    state, err = await maybe_await(
                        record_workspace_preparation(
                            ctx,
                            getattr(env, "sandbox", env),
                            request.workflow,
                            request.repositories,
                            request.preparation_node_id,
                            request.preparation_output,
                        )
                    )
                result.payload = state
                if err is not None:
                    result.error = str(err)
                    result.status = 409
            except Exception as err:
                result.error = str(err)
                result.status = 409
        elif request.operation == RunnerWorkspaceOperationPrepare:
            try:
                state = await maybe_await(self.ensure_workspace_ready(ctx, run.id))
                if isinstance(state, tuple) and len(state) == 2:
                    state, err = state
                    if err is not None:
                        result.error = str(err)
                        result.status = 409
                result.payload = state
            except Exception as err:
                result.error = str(err)
                result.status = 409
        elif request.operation == RunnerWorkspaceOperationPreparationStatus:
            try:
                state = await maybe_await(self.workspace_preparation_status(ctx, run.id))
                if isinstance(state, tuple) and len(state) == 2:
                    state, err = state
                    if err is not None:
                        result.error = str(err)
                        result.status = 409
                result.payload = state
            except Exception as err:
                result.error = str(err)
                result.status = 409
        elif request.operation == RunnerWorkspaceOperationTerminal:
            if request.terminal is None or request.terminal_owner <= 0:
                result.error = "invalid terminal request"
                result.status = 400
                return result
            scope = f"{run.id}:{request.terminal_owner}"
            terminals = getattr(self, "workspace_terminals", None)
            if request.terminal.operation == "close-all":
                close_scope = getattr(terminals, "close_scope", None) if terminals is not None else None
                if callable(close_scope):
                    await maybe_await(close_scope(scope))
                result.payload = {"ok": True}
                return result
            credentials = None
            if request.terminal.operation == "open":
                credentials = await maybe_await(
                    self.workspace_terminal_git_credentials(ctx, run, request.terminal_owner)
                )
            handler = getattr(self, "handle_prepared_workspace_terminal", None)
            if callable(handler):
                try:
                    value, err = await _unwrap(handler(ctx, run, terminals, scope, request.terminal, credentials))
                    result.payload = value
                    if err is not None:
                        result.error = str(err)
                        result.status = 409
                except Exception as err:
                    result.error = str(err)
                    result.status = 409
            else:
                result.error = "workspace terminal runtime is unavailable"
                result.status = 409
        return result

    async def _handle_local_workspace_request(
        self,
        ctx: Any,
        run: Any,
        request: RunnerWorkspaceRequest,
        probe: bool,
        transfer: bool,
    ) -> RunnerWorkspaceResponse | None:
        root, reason = await maybe_await(self.local_run_workspace(run))
        if isinstance(root, tuple) and len(root) == 2:
            root, reason = root
        if reason:
            raise WorkspaceLocalRequestError(str(reason))
        result = RunnerWorkspaceResponse()
        if probe:
            restore_during_execution = await self.owns_execution_restore_lease(run, request)
            if not restore_during_execution and not await maybe_await(
                self.conversation_workspace_idle(run)
            ):
                result = RunnerWorkspaceResponse(
                    status=409,
                    code=WorkspaceErrorBusy,
                    error="workspace is still in use",
                )
            else:
                from hhcortex.runtime.workspace_checkpoint_transfer import (
                    workspace_checkpoint_status,
                )

                result = workspace_checkpoint_status(root)
            return result
        if transfer:
            if request.operation == RunnerWorkspaceOperationCheckpointCommit:
                try:
                    await self.discard_empty_workspace_container(ctx, run.id, root)
                except Exception as err:
                    result.error = str(err)
            if not result.error:
                transfers = getattr(self, "checkpoint_transfers", None)
                if transfers is None:
                    from hhcortex.runtime.workspace_checkpoint_transfer import (
                        CheckpointTransfers,
                    )

                    transfers = CheckpointTransfers()
                    try:
                        self.checkpoint_transfers = transfers
                    except Exception:
                        pass
                result = await maybe_await(transfers.handle(ctx, root, request))
            return result
        if request.operation == RunnerWorkspaceOperationReclaim:
            meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
            now = _now_utc()
            if (
                meta is None
                or getattr(meta, "saved_at", None) is None
                or (getattr(meta, "error", "") or "")
                or is_zero_time(getattr(run, "workspace_cleaned_at", None))
                or not request.checkpoint_lease
                or (getattr(meta, "lease_token", "") or "") != request.checkpoint_lease
                or getattr(meta, "lease_until", None) is None
                or not ensure_utc(meta.lease_until) > now
            ):
                raise WorkspaceCleanupNotReservedError()
            failed = getattr(run, "status", "") not in ("succeeded", "cancelled")
            try:
                await maybe_await(self.reclaim_local_run_workspace(run.id, failed))
                result.payload = {"reclaimed": True}
            except Exception as err:
                result.error = str(err)
            return result
        if request.operation == RunnerWorkspaceOperationArtifacts:
            try:
                from hhcortex.runtime.workspace_artifacts import (
                    restore_missing_workspace_artifacts,
                )

                restored = await maybe_await(
                    restore_missing_workspace_artifacts(root, request.artifact_files)
                )
                result.payload = {"restoredArtifacts": restored}
            except Exception as err:
                result.error = str(err)
            return result
        if request.operation == RunnerWorkspaceOperationCheckpoint:
            try:
                from hhcortex.runtime.workspace_checkpoint import (
                    create_workspace_checkpoint_context,
                )

                archive = await maybe_await(create_workspace_checkpoint_context(ctx, root))
                result.payload = {"checkpoint": archive}
            except Exception as err:
                result.error = str(err)
            return result
        try:
            await self.discard_empty_workspace_container(ctx, run.id, root)
            from hhcortex.runtime.workspace_checkpoint import restore_workspace_checkpoint

            await maybe_await(restore_workspace_checkpoint(root, request.checkpoint))
            result.payload = {"restored": True}
        except Exception as err:
            result.error = str(err)
        return result


class WorkspaceLocalRequestError(RuntimeError):
    """Local workspace root could not be resolved."""


class WorkspaceCleanupNotReservedError(RuntimeError):
    """Workspace cleanup was not reserved (HTTP 409)."""

    def __init__(self) -> None:
        super().__init__("workspace cleanup not reserved")


def _is_dir_stat(info: os.stat_result) -> bool:
    import stat

    return stat.S_ISDIR(info.st_mode)


def _now_utc() -> Any:
    import datetime as dt

    return dt.datetime.now(dt.UTC)


async def _unwrap(result: Any) -> tuple[Any, BaseException | None]:
    if isinstance(result, tuple) and len(result) == 2:
        value, err = result
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return value, err
    return result, None


__all__ = [
    "ERR_WORKSPACE_CONTROL_CONFIGURATION",
    "ErrWorkspaceControlConfiguration",
    "WorkspaceCheckpointTransportMixin",
    "WorkspaceCleanupNotReservedError",
    "WorkspaceControlConfigurationError",
    "WorkspaceLocalRequestError",
    "post_workspace_request",
    "workspace_operation_label",
]