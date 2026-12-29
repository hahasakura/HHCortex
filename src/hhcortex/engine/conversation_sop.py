"""Borrowing a conversation workspace for a child LOOP."""

from __future__ import annotations

import asyncio
import inspect
import json
import posixpath
from datetime import UTC, datetime

from hhcortex.domain.constants import (
    RunnerWorkspaceOperationCheckouts,
    RunnerWorkspaceOperationCheckpointStatus,
    WorkspaceErrorBusy,
    WorkspaceErrorMissing,
    WorkspaceErrorTerminalActive,
)
from hhcortex.domain.models import RunnerWorkspaceRequest, RunnerWorkspaceResponse
from hhcortex.domain.run import (
    run_is_workspace,
    run_repository_contexts,
    run_uses_conversation_workspace,
)
from hhcortex.gitwork.checkouts import Checkout, same_checkout_origin
from hhcortex.repo.errors import WorkspaceInUseError

ERR_WORKSPACE_TERMINAL_ACTIVE = "工作区终端仍处于打开状态，请先关闭终端再继续"
LEGACY_CHECKPOINT_TERMINAL_ACTIVE = "workspace terminal is still active"
_CONVERSATION_TOKEN_KEY = "conversation_workspace_token"


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def now_utc() -> datetime:
    return datetime.now(UTC)


def workspace_run_id(run) -> str:
    ident = (run.execution_context.workspace_run_id or "").strip()
    if ident:
        return ident
    return run.id


def borrows_conversation_workspace(run) -> bool:
    return run_uses_conversation_workspace(run) and (
        run.execution_context.parent_run_id or ""
    ) == ""


def _repository_checkout_remote(repository) -> str:
    remote = (repository.clone_url or "").strip()
    if remote:
        return remote
    return (repository.local_path or "").strip()


def _is_zero_time(value) -> bool:
    if value is None:
        return True
    if isinstance(value, datetime):
        return value.year <= 1
    return False


def _runner_workspace_busy(response: RunnerWorkspaceResponse) -> bool:
    if response.code == WorkspaceErrorBusy:
        return True
    if response.code != "" or response.status != 409:
        return False
    if response.error in (
        "workspace is still in use",
        "workspace preparation is in progress",
        "execution is still stopping",
    ):
        return True
    return (response.error or "").startswith(
        "workspace is in use;"
    ) or (response.error or "").startswith("workspace preparation is in progress;")


def workspace_checkpoint_response_error(response: RunnerWorkspaceResponse) -> BaseException | None:
    if (response.error or "") == "" and response.status < 400:
        return None
    if response.code == WorkspaceErrorTerminalActive or response.error == LEGACY_CHECKPOINT_TERMINAL_ACTIVE:
        return RuntimeError(f"{ERR_WORKSPACE_TERMINAL_ACTIVE}（{response.error}）")
    if _runner_workspace_busy(response):
        return WorkspaceInUseError()
    if response.code == WorkspaceErrorMissing or response.status == 404:
        return FileNotFoundError(f"file does not exist: {response.error}")
    return RuntimeError(
        f"workspace checkpoint request failed (HTTP {response.status}): {response.error}"
    )


def runner_workspace_response_error(response: RunnerWorkspaceResponse) -> BaseException:
    if response.code == WorkspaceErrorTerminalActive:
        return RuntimeError(f"{ERR_WORKSPACE_TERMINAL_ACTIVE}（{response.error}）")
    if _runner_workspace_busy(response):
        return WorkspaceInUseError(f"{WorkspaceInUseError.DEFAULT_MESSAGE}（{response.error}）")
    return RuntimeError(str(response.error or ""))


def with_conversation_workspace_token(ctx, token: str, run_id: str):
    try:
        from .conversation_workspace import with_conversation_workspace_token as impl

        return impl(ctx, token, run_id)
    except Exception:
        pass
    if isinstance(ctx, dict):
        out = dict(ctx)
        out[_CONVERSATION_TOKEN_KEY] = token
        out["conversation_workspace_run_id"] = run_id
        return out
    with_value = getattr(ctx, "with_value", None)
    if callable(with_value):
        return with_value(_CONVERSATION_TOKEN_KEY, (token, run_id))
    return ctx


def _ctx_cancelled(ctx) -> bool:
    if ctx is None:
        return False
    for name in ("is_cancelled", "cancelled"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                return bool(attr())
            except Exception:
                return False
        if attr is True:
            return True
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            return err_fn() is not None
        except Exception:
            return False
    return False


def _append_event(engine, run_id: str, kind: str, message: str) -> None:
    for name in ("append_run_event", "AppendRunEvent"):
        fn = getattr(engine, name, None)
        if callable(fn):
            try:
                result = fn(run_id, kind, message)
                if inspect.isawaitable(result):
                    return
            except TypeError:
                pass
            return


class ConversationSopMixin:
    async def sop_conversation_workspace(self, ec):
        owner = await self.repo.runs.run_state(ec.workspace_run_id)
        if (
            owner is None
            or not run_is_workspace(owner)
            or not owner.execution_context.project_id
            or owner.execution_context.project_id != ec.project_id
        ):
            raise ValueError("当前项目的对话工作区不可用")
        return owner

    async def prepare_borrowed_conversation_workspace(self, ctx, run) -> None:
        ident = workspace_run_id(run)
        notified = False
        while True:
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()
            error: BaseException | None = None
            token = ""
            previous = ""
            try:
                begin = await self.repo.runs.begin_sop_workspace_preparation(ident, now_utc())
                if isinstance(begin, tuple):
                    token = begin[0] if len(begin) > 0 else ""
                    previous = begin[1] if len(begin) > 1 else ""
                    if len(begin) > 2 and begin[2] is not None:
                        raise begin[2] if isinstance(begin[2], BaseException) else RuntimeError(str(begin[2]))
                else:
                    token = begin or ""
            except Exception as exc:
                error = exc
            finisher = getattr(self, "finish_taking_workspace_lease", None)
            if finisher is not None:
                try:
                    result = await _maybe_await(finisher(ident, token, previous, error))
                    if isinstance(result, tuple) and len(result) == 2:
                        token, error = result
                except Exception as exc:
                    error = exc
            if error is None:
                try:
                    await self.open_borrowed_conversation_workspace(ctx, run, token)
                except Exception as exc:
                    error = exc
                finish_error: BaseException | None = None
                try:
                    await self.repo.runs.finish_workspace_use(ident, token, now_utc(), None, "")
                except Exception as exc:
                    finish_error = exc
                if error is not None and finish_error is not None:
                    error = RuntimeError(f"{error}\n{finish_error}")
                elif finish_error is not None:
                    error = finish_error
            if not isinstance(error, WorkspaceInUseError):
                if error is not None:
                    raise error
                return
            if not notified:
                _append_event(self, run.id, "workspace.waiting", "等待对话释放工作区")
                notified = True
            await asyncio.sleep(0.25)
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()

    async def open_borrowed_conversation_workspace(self, ctx, run, token: str) -> None:
        owner = await self.sop_conversation_workspace(run.execution_context)
        terminals = getattr(self, "workspace_terminals", None)
        has_scope = getattr(terminals, "has_run_scope", None) if terminals is not None else None
        terminal_active = bool(has_scope(owner.id)) if callable(has_scope) else False
        if not terminal_active:
            active = getattr(self, "workspace_active", None)
            if active is None:
                active = getattr(self, "WorkspaceActive", None)
            if active is not None:
                terminal_active = bool(await _maybe_await(active(owner)))
        if terminal_active:
            raise RuntimeError(ERR_WORKSPACE_TERMINAL_ACTIVE)
        ctx = with_conversation_workspace_token(ctx, token, owner.id)
        await _maybe_await(
            self.ensure_conversation_workspace(ctx, owner.id, token)
        )
        runner_id = await _maybe_await(self.default_execution_runner(owner))
        if runner_id and _is_zero_time(owner.workspace_cleaned_at):
            request = RunnerWorkspaceRequest(
                run_id=owner.id,
                workspace_layout=owner.execution_context.runner_workspace_layout,
                operation=RunnerWorkspaceOperationCheckpointStatus,
            )
            response = await _maybe_await(
                self.request_workspace_checkpoint(ctx, owner, request)
            )
            if isinstance(response, tuple) and len(response) == 2:
                response, err = response
                if err is not None:
                    raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            error = workspace_checkpoint_response_error(response)
            if isinstance(error, FileNotFoundError):
                await _maybe_await(self.restore_conversation_checkpoint(ctx, owner, ""))
            elif error is not None:
                raise error
        if len(run_repository_contexts(run)) == 0:
            return
        await self.bind_conversation_checkouts(ctx, run, owner)

    async def bind_conversation_checkouts(self, ctx, run, owner) -> None:
        checkouts: list[Checkout] = []
        runner_id = await _maybe_await(self.default_execution_runner(owner))
        if runner_id:
            request = await _maybe_await(
                self.prepared_workspace_request(
                    run, RunnerWorkspaceRequest(operation=RunnerWorkspaceOperationCheckouts)
                )
            )
            if isinstance(request, tuple) and len(request) == 2:
                request, err = request
                if err is not None:
                    raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            request.workspace_layout = run.execution_context.runner_workspace_layout
            response = await _maybe_await(self.request_workspace_checkpoint(ctx, run, request))
            if isinstance(response, tuple) and len(response) == 2:
                response, err = response
                if err is not None:
                    raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            if response.error:
                raise runner_workspace_response_error(response)
            payload = response.payload or b""
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8")
            inventory = json.loads(payload) if payload else {}
            for item in (inventory or {}).get("checkouts") or []:
                if isinstance(item, Checkout):
                    checkouts.append(item)
                elif isinstance(item, dict):
                    checkouts.append(
                        Checkout(
                            dir=str(item.get("dir") or ""),
                            origin=str(item.get("origin") or ""),
                            remotes=list(item.get("remotes") or []),
                            heads=list(item.get("heads") or []),
                        )
                    )
        else:
            profile, _, err = await self._workspace_profile(run)
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            requirements = await self._workflow_sandbox_requirements(self.repo, run.workflow_snapshot)
            acquired = await _maybe_await(
                self.acquire_run_environment(ctx, run, profile, requirements)
            )
            env = acquired[0] if isinstance(acquired, tuple) else acquired
            env_error = None
            if isinstance(acquired, tuple):
                if len(acquired) == 3:
                    env_error = acquired[2]
                elif len(acquired) == 2 and isinstance(acquired[1], BaseException):
                    env_error = acquired[1]
            if env_error is not None:
                raise env_error if isinstance(env_error, BaseException) else RuntimeError(str(env_error))
            sandbox_checkouts = self._resolve_sandbox_checkouts()
            if sandbox_checkouts is None:
                raise RuntimeError("runtime.SandboxCheckouts is not available in this build")
            checkouts = await _maybe_await(
                sandbox_checkouts(
                    self.with_preparation_progress(ctx, run.id)
                    if getattr(self, "with_preparation_progress", None) is not None
                    else ctx,
                    getattr(env, "sandbox", env),
                )
            )
            checkouts = list(checkouts or [])
        current = run_repository_contexts(run)
        repositories = [current_item for current_item in current]
        for index, repository in enumerate(repositories):
            remote = _repository_checkout_remote(repository)
            matches: list[str] = []
            for checkout in checkouts:
                directory = posixpath.normpath((checkout.dir or "").replace("\\", "/"))
                if not same_checkout_origin(checkout.origin, remote):
                    continue
                if (
                    posixpath.isabs(directory)
                    or directory == ".."
                    or directory.startswith("../")
                    or directory != directory.strip()
                    or any(ch in directory for ch in "\r\n\t\\")
                ):
                    raise ValueError(
                        f"已检出仓库 {repository.name} 的目录不能用于 LOOP，请整理路径后重试"
                    )
                if directory == ".":
                    directory = ""
                if directory == repository.workspace_dir:
                    matches = [directory]
                    break
                matches.append(directory)
            if len(matches) > 1:
                raise ValueError(
                    f"工作区中有多份 {repository.name} 检出，请保留要交给 LOOP 的检出后重试"
                )
            if len(matches) == 1:
                repositories[index].workspace_dir = matches[0]
        if current == repositories:
            return
        update = getattr(self, "update_run_err", None)
        if update is None:
            update = getattr(self, "updateRunErr", None)

        async def apply(r):
            r.repositories = repositories
            r.repository = repositories[0]

        result = update(run.id, apply)
        if inspect.isawaitable(result):
            await result
        elif isinstance(result, tuple) and len(result) == 2 and result[1] is not None:
            err = result[1]
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))

    async def _workspace_profile(self, run):
        fn = getattr(self, "workspace_sandbox_profile", None)
        if fn is None:
            raise RuntimeError("workspace_sandbox_profile is not available in this build")
        result = await _maybe_await(fn(run))
        if isinstance(result, tuple):
            if len(result) == 3:
                return result[0], result[1], result[2]
            if len(result) == 2:
                return result[0], None, result[1] if isinstance(result[1], BaseException) else None
        return result, None, None

    async def _workflow_sandbox_requirements(self, store, wf):
        fn = getattr(self, "workflow_sandbox_requirements", None)
        if fn is not None:
            return await _maybe_await(fn(store, wf))
        try:
            from .node_execute import workflow_sandbox_requirements

            return await workflow_sandbox_requirements(store, wf)
        except Exception:
            return None

    def _resolve_sandbox_checkouts(self):
        try:
            from hhcortex import runtime as runtime_pkg
        except Exception:
            return None
        for name in ("sandbox_checkouts", "SandboxCheckouts"):
            fn = getattr(runtime_pkg, name, None)
            if fn is not None:
                return fn
        for module_name in ("sandbox", "browser", "core"):
            try:
                module = __import__(f"hhcortex.runtime.{module_name}", fromlist=["sandbox_checkouts"])
            except Exception:
                continue
            for name in ("sandbox_checkouts", "SandboxCheckouts"):
                fn = getattr(module, name, None)
                if fn is not None:
                    return fn
        return None


__all__ = [
    "ERR_WORKSPACE_TERMINAL_ACTIVE",
    "ConversationSopMixin",
    "borrows_conversation_workspace",
    "runner_workspace_response_error",
    "with_conversation_workspace_token",
    "workspace_checkpoint_response_error",
    "workspace_run_id",
]
