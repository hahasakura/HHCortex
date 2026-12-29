"""Conversation workspace leases, restoration and idle reclamation."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import stat
import time
from typing import Any

from hhcortex.domain.constants import (
    FreeCollaborationWorkflowID,
    RunnerTaskLeased,
    RunnerTaskQueued,
    RunnerTaskRunning,
    RunnerWorkspaceOperationPrepare,
)
from hhcortex.domain.models import RunnerWorkspaceRequest
from hhcortex.domain.run import (
    run_has_active_node,
    run_is_workspace,
)
from hhcortex.repo.errors import WorkspaceInUseError
from hhcortex.repo.workspace_checkpoints import WorkspaceCheckpoint

from ._common import (
    ensure_utc,
    is_zero_time,
    maybe_await,
    repo_call,
    run_repositories,
    safe_runner_path,
)
from .workspace_busy import runner_workspace_busy
from .workspace_owner import shares_workspace, workspace_run_id

logger = logging.getLogger(__name__)

CONVERSATION_WORKSPACE_IDLE_TTL = dt.timedelta(hours=1)
ConversationWorkspaceIdleTTL = CONVERSATION_WORKSPACE_IDLE_TTL

ERR_CONVERSATION_WORKSPACE_BOUND = "工作区绑定在其他慧核实例"
ERR_CONVERSATION_WORKSPACE_LOST = (
    "原工作区实例已下线，未保存的改动无法恢复。工作区已换到当前实例，请重试"
)

RUNNER_MATERIALIZE_BUSY_WAIT = 30.0
RUNNER_MATERIALIZE_BUSY_RETRY = 0.3


class ConversationWorkspaceBoundError(RuntimeError):
    """Error raised when the conversation workspace is already bound."""

    def __init__(self, message: str = ERR_CONVERSATION_WORKSPACE_BOUND) -> None:
        super().__init__(message)


class ConversationWorkspaceLostError(RuntimeError):
    """Error raised when the conversation workspace was lost."""

    def __init__(self, message: str = ERR_CONVERSATION_WORKSPACE_LOST) -> None:
        super().__init__(message)


ErrConversationWorkspaceBound = ConversationWorkspaceBoundError
ErrConversationWorkspaceLost = ConversationWorkspaceLostError


def conversation_workspace_idle_timeout() -> dt.timedelta:
    ttl = CONVERSATION_WORKSPACE_IDLE_TTL
    try:
        from hhcortex import procwatch

        seconds = procwatch.duration_env(
            "AGENTFLOW_WORKSPACE_IDLE_TIMEOUT",
            ttl.total_seconds(),
        )
    except Exception:
        seconds = ttl.total_seconds()
    if seconds and seconds > 0:
        return dt.timedelta(seconds=seconds)
    return ttl


ConversationWorkspaceIdleTimeout = conversation_workspace_idle_timeout


# ---------------------------------------------------------------------------
# Workspace token context
# ---------------------------------------------------------------------------

_TOKEN_KEY = "conversation_workspace_lease"
_LEGACY_TOKEN_KEY = "conversation_workspace_token"
_LEGACY_RUN_KEY = "conversation_workspace_run_id"


class _ConversationWorkspaceLease:
    __slots__ = ("run_id", "token")

    def __init__(self, token: str, run_id: str = "") -> None:
        self.token = token or ""
        self.run_id = run_id or ""

    def __iter__(self):
        yield self.token
        yield self.run_id


class _TokenContext:
    """Minimal context carrying the workspace lease and cancellation hooks."""

    __slots__ = ("_base", "values")

    def __init__(self, values: dict[Any, Any] | None = None, base: Any = None) -> None:
        self.values: dict[Any, Any] = dict(values or {})
        self._base = base

    def get(self, key: Any, default: Any = None) -> Any:
        return self.values.get(key, default)

    def with_value(self, key: Any, value: Any) -> _TokenContext:
        values = dict(self.values)
        values[key] = value
        return _TokenContext(values, self._base)

    def with_token(self, token: str, run_id: str = "") -> _TokenContext:
        out = self.with_value(_TOKEN_KEY, _ConversationWorkspaceLease(token, run_id))
        return out.with_value(_LEGACY_TOKEN_KEY, (token or "", run_id or ""))

    def is_cancelled(self) -> bool:
        return _ctx_cancelled(self._base) if self._base is not None else False

    @property
    def cancelled(self) -> bool:
        return self.is_cancelled()

    def done(self) -> bool:
        return _ctx_cancelled(self) if self._base is None else _ctx_cancelled(self._base)

    def err(self) -> BaseException | None:
        base = self._base
        if base is None:
            return None
        err_fn = getattr(base, "err", None)
        if callable(err_fn):
            try:
                return err_fn()
            except Exception:
                return None
        return None


def _context_values(ctx: Any) -> dict[Any, Any]:
    if ctx is None:
        return {}
    if isinstance(ctx, _TokenContext):
        return ctx.values
    if isinstance(ctx, dict):
        return dict(ctx)
    values = getattr(ctx, "values", None)
    if isinstance(values, dict):
        return values
    return {}


def with_conversation_workspace_token(ctx: Any, token: str, run_id: str = "") -> Any:
    lease = _ConversationWorkspaceLease(token, run_id)
    if isinstance(ctx, dict):
        out = dict(ctx)
        out[_TOKEN_KEY] = lease
        out[_LEGACY_TOKEN_KEY] = (token or "", run_id or "")
        out[_LEGACY_RUN_KEY] = run_id or ""
        # Prefer returning the original mapping shape; gitwork's as_context
        # accepts mappings through ``get``.
        return out
    if isinstance(ctx, _TokenContext):
        out = ctx.with_value(_TOKEN_KEY, lease)
        out = out.with_value(_LEGACY_TOKEN_KEY, (token or "", run_id or ""))
        return out.with_value(_LEGACY_RUN_KEY, run_id or "")
    if ctx is not None:
        with_value = getattr(ctx, "with_value", None)
        if callable(with_value):
            try:
                return with_value(_TOKEN_KEY, lease)
            except Exception:
                pass
    base = ctx
    values = _context_values(ctx)
    values[_TOKEN_KEY] = lease
    values[_LEGACY_TOKEN_KEY] = (token or "", run_id or "")
    values[_LEGACY_RUN_KEY] = run_id or ""
    return _TokenContext(values, base)


WithConversationWorkspaceToken = with_conversation_workspace_token


def _lease_from_value(value: Any) -> tuple[str, str] | None:
    if value is None:
        return None
    if isinstance(value, _ConversationWorkspaceLease):
        return value.token, value.run_id
    if isinstance(value, (tuple, list)):
        if len(value) >= 2:
            return str(value[0] or ""), str(value[1] or "")
        if len(value) == 1:
            return str(value[0] or ""), ""
        return None
    if isinstance(value, str):
        return value, ""
    token = getattr(value, "token", None)
    if token is not None:
        return str(token or ""), str(getattr(value, "run_id", "") or "")
    return None


def conversation_workspace_token(ctx: Any, run_id: str = "") -> str:
    if ctx is None:
        return ""
    values = _context_values(ctx)
    lease = None
    if _TOKEN_KEY in values:
        lease = _lease_from_value(values.get(_TOKEN_KEY))
    if lease is None:
        raw = values.get(_LEGACY_TOKEN_KEY)
        if raw is None and isinstance(ctx, dict):
            raw = ctx.get(_LEGACY_TOKEN_KEY)
        if raw is None and not values:
            getter = getattr(ctx, "get", None)
            if callable(getter):
                try:
                    raw = getter(_TOKEN_KEY)
                except Exception:
                    raw = None
                if raw is None:
                    try:
                        raw = getter(_LEGACY_TOKEN_KEY)
                    except Exception:
                        raw = None
        if raw is not None:
            lease = _lease_from_value(raw)
            if lease is not None and lease[1] == "":
                stored_run = values.get(_LEGACY_RUN_KEY)
                if stored_run is None and callable(getattr(ctx, "get", None)):
                    try:
                        stored_run = ctx.get(_LEGACY_RUN_KEY)
                    except Exception:
                        stored_run = None
                if stored_run:
                    lease = (lease[0], str(stored_run))
    if lease is None:
        return ""
    token, owner = lease
    if run_id and (owner == "" or owner != run_id):
        return ""
    return token


ConversationWorkspaceToken = conversation_workspace_token


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _aware(value: Any) -> Any:
    return ensure_utc(value)


def _before(a: Any, b: Any) -> bool:
    """Compare timestamps, treating None or zero as the zero time."""
    a = _aware(a)
    b = _aware(b)
    if b is None:
        return False
    if a is None:
        return True
    return a < b


def _after(a: Any, b: Any) -> bool:
    a = _aware(a)
    b = _aware(b)
    if a is None:
        return False
    if b is None:
        return True
    return a > b


def _add(value: Any, delta: dt.timedelta) -> Any:
    value = _aware(value)
    if value is None:
        return None
    return value + delta


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, dict):
        if ctx.get("cancelled"):
            return True
    for name in ("is_cancelled", "cancelled"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                if attr():
                    return True
            except Exception:
                pass
        elif attr is True:
            return True
    for name in ("is_set",):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                if attr():
                    return True
            except Exception:
                pass
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            if done():
                return True
        except Exception:
            pass
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            if err_fn() is not None:
                return True
        except Exception:
            pass
    return False


def child_run_ids(run: Any) -> list[str]:
    ids: list[str] = []
    for nr in (getattr(run, "nodes", None) or {}).values():
        if nr is not None and (getattr(nr, "child_run_id", "") or "") != "":
            ids.append(str(nr.child_run_id))
    ids.sort()
    return ids


def idle_sop_status(run: Any) -> bool:
    if run is None:
        return False
    execution = getattr(run, "execution_context", None)
    parent = getattr(execution, "parent_run_id", "") or ""
    return (
        not run_is_workspace(run)
        and (getattr(run, "workflow_id", "") or "") != FreeCollaborationWorkflowID
        and parent == ""
        and (getattr(run, "status", "") or "") in ("failed", "waiting")
    )


def workspace_checkpoint_needs_save(
    meta: Any, changed_at: Any, now: Any
) -> bool:
    if meta is None:
        return True
    saved_at = getattr(meta, "saved_at", None)
    if saved_at is None:
        return True
    if (getattr(meta, "sha256", "") or "") == "":
        return True
    if (getattr(meta, "error", "") or "") != "":
        return True
    if _after(changed_at, saved_at):
        return True
    retry_at = getattr(meta, "save_retry_at", None)
    if retry_at is not None and not _before(now, retry_at):
        return True
    return False


def held_workspace_checkpoint_needs_save(
    meta: Any, idle_since: Any, now: Any
) -> bool:
    if meta is None:
        return True
    released_at = getattr(meta, "released_at", None)
    released = bool(getattr(meta, "released", lambda: False)())
    if released:
        if _after(released_at, idle_since):
            idle_since = released_at
    else:
        deadline = _add(idle_since, CONVERSATION_WORKSPACE_IDLE_TTL)
        if deadline is not None and not _before(now, deadline):
            idle_since = deadline
    return workspace_checkpoint_needs_save(meta, idle_since, now)


async def _unwrap(value: Any) -> Any:
    value = await maybe_await(value)
    if isinstance(value, tuple) and len(value) == 2 and (
        value[1] is None or isinstance(value[1], BaseException)
    ):
        first, err = value
        if err is not None:
            raise err
        return first
    return value


async def _unwrap_err(value: Any) -> tuple[Any, BaseException | None]:
    value = await maybe_await(value)
    if isinstance(value, tuple) and len(value) == 2 and (
        value[1] is None or isinstance(value[1], BaseException)
    ):
        return value[0], value[1]
    return value, None


def _sandbox_root(sandboxes: Any) -> str:
    if sandboxes is None:
        return ""
    fn = getattr(sandboxes, "root", None)
    if fn is None:
        fn = getattr(sandboxes, "Root", None)
    if callable(fn):
        try:
            value = fn()
            if not hasattr(value, "__await__"):
                return str(value or "")
        except Exception:
            pass
    return str(getattr(sandboxes, "root", "") or "")


async def _sandbox_run_workspace(sandboxes: Any, run_id: str) -> str:
    if sandboxes is None:
        return ""
    fn = getattr(sandboxes, "run_workspace", None)
    if fn is None:
        fn = getattr(sandboxes, "RunWorkspace", None)
    if callable(fn):
        return str((await maybe_await(fn(run_id))) or "")
    return ""


async def _discard_run_container(sandboxes: Any, ctx: Any, run_id: str) -> None:
    if sandboxes is None:
        return
    fn = getattr(sandboxes, "discard_run_container", None)
    if fn is None:
        fn = getattr(sandboxes, "DiscardRunContainer", None)
    if callable(fn):
        await maybe_await(fn(ctx, run_id))


async def _wait_ctx(ctx: Any, seconds: float) -> None:
    """Sleep unless cancelled; raise CancelledError when cancelled."""
    if _ctx_cancelled(ctx):
        raise asyncio.CancelledError()
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if _ctx_cancelled(ctx):
            raise asyncio.CancelledError()
        await asyncio.sleep(min(remaining, 0.05))
    if _ctx_cancelled(ctx):
        raise asyncio.CancelledError()


class ConversationWorkspaceMixin:
    """Engine methods for conversation workspaces."""

    # -- leases -------------------------------------------------------------

    async def begin_conversation_workspace_use(self, ident: str) -> str:
        now = dt.datetime.now(dt.UTC)
        try:
            value = await repo_call(
                self.repo,
                "begin_workspace_use_preempting_save",
                ident,
                now,
                domain="runs",
            )
        except BaseException as err:
            token, previous = "", ""
            token, out_err = await self.finish_taking_workspace_lease(
                ident, token, previous, err
            )
            if out_err is not None:
                raise out_err
            return token
        if isinstance(value, tuple):
            token = value[0] if len(value) > 0 and value[0] is not None else ""
            previous = value[1] if len(value) > 1 and value[1] is not None else ""
            err = value[2] if len(value) > 2 else None
        else:
            token, previous, err = value or "", "", None
        token, out_err = await self.finish_taking_workspace_lease(
            ident, str(token or ""), str(previous or ""), err
        )
        if out_err is not None:
            raise out_err
        return token

    async def finish_taking_workspace_lease(
        self,
        ident: str,
        token: str,
        previous: str,
        err: BaseException | None = None,
    ) -> tuple[str, BaseException | None]:
        if err is not None or (previous or "") == "":
            return token, err
        saves = getattr(self, "conversation_saves", None)
        if saves is None:
            saves = getattr(self, "_conversation_saves", dict)()
        value = None
        if saves is not None:
            try:
                value = saves.get(previous)
            except Exception:
                value = None
        if value is not None:
            if isinstance(value, tuple):
                stop = value[0] if value else None
                if stop is not None:
                    if callable(getattr(stop, "set", None)):
                        stop.set()
                    elif callable(stop):
                        stop()
                elif len(value) > 1 and callable(getattr(value[1], "cancel", None)):
                    value[1].cancel()
            elif callable(getattr(value, "set", None)):
                value.set()
            elif callable(getattr(value, "cancel", None)):
                value.cancel()
            elif callable(value):
                value()
        wait_error: BaseException | None = None
        try:
            wait_error = await self.wait_for_background_workspace_save(ident)
            if isinstance(wait_error, tuple) and len(wait_error) == 2:
                wait_error = wait_error[1]
            if not isinstance(wait_error, BaseException):
                wait_error = None if wait_error in (None, False) else RuntimeError(str(wait_error))
        except BaseException as wait_err:
            wait_error = wait_err
        if wait_error is not None:
            try:
                await repo_call(
                    self.repo,
                    "finish_workspace_use",
                    ident,
                    token,
                    dt.datetime.now(dt.UTC),
                    None,
                    "",
                    domain="runs",
                )
            except Exception:
                pass
            return "", wait_error
        return token, None

    async def renew_conversation_workspace_use(self, ident: str, token: str) -> None:
        await repo_call(
            self.repo,
            "renew_workspace_use",
            ident,
            token,
            dt.datetime.now(dt.UTC),
            domain="runs",
        )

    async def release_conversation_workspace(self, ident: str) -> None:
        await repo_call(
            self.repo,
            "release_workspace",
            ident,
            dt.datetime.now(dt.UTC),
            domain="runs",
        )

    async def conversation_workspace_status(self, ident: str) -> WorkspaceCheckpoint | None:
        return await repo_call(self.repo, "workspace_checkpoint", ident, domain="runs")

    # -- idle checks --------------------------------------------------------

    async def conversation_workspace_idle(self, run: Any) -> bool:
        if shares_workspace(run):
            return False
        return await self.sop_workspace_tree_idle(run)

    async def sop_workspace_tree_idle(self, run: Any) -> bool:
        terminals = getattr(self, "workspace_terminals", None)
        has_scope = getattr(terminals, "has_run_scope", None) if terminals is not None else None
        if callable(has_scope):
            try:
                if await maybe_await(has_scope(run.id)):
                    return False
            except Exception:
                return False
        active = getattr(self, "workspace_active", None)
        if active is None:
            active = getattr(self, "WorkspaceActive", None)
        if callable(active):
            try:
                if await maybe_await(active(run)):
                    return False
            except Exception:
                return False
        pending = [run]
        seen = {run.id: True}
        while pending:
            current = pending.pop()
            if (getattr(current, "status", "") or "") in ("running", "queued") or run_has_active_node(
                current
            ):
                return False
            try:
                tasks = await repo_call(
                    self.repo,
                    "active_runner_tasks_for_run",
                    current.id,
                    domain="runners",
                )
            except Exception:
                return False
            if tasks:
                return False
            for child_id in child_run_ids(current):
                if child_id in seen:
                    continue
                seen[child_id] = True
                try:
                    child = await repo_call(
                        self.repo, "run_with_nodes", child_id, domain="runs"
                    )
                except Exception:
                    return False
                if child is not None and (getattr(child, "id", "") or "") != "":
                    pending.append(child)
        return True

    async def conversation_generation_running(self, run: Any) -> bool:
        try:
            from hhcortex.repo.assistant_shared import run_assistant_session_id
        except Exception:
            return False
        try:
            result = await repo_call(
                self.repo,
                "shared_assistant_session",
                run_assistant_session_id(run.id),
                domain="assistant",
            )
        except Exception:
            return False
        session = None
        if isinstance(result, tuple) and len(result) == 2:
            session, ok = result
            if not ok:
                return False
        else:
            session = result
        if session is None:
            return False
        try:
            job = await repo_call(
                self.repo,
                "peek_assistant_generation",
                getattr(session, "user_id", 0),
                getattr(session, "id", ""),
                domain="assistant",
            )
        except Exception:
            return False
        if isinstance(job, tuple) and len(job) == 2:
            job, ok = job
            if not ok:
                return False
        if job is None:
            return False
        return (getattr(job, "status", "") or "") == "running"

    # -- foreground save and restore ---------------------------------------

    async def end_conversation_workspace_use(self, ctx: Any, ident: str, token: str) -> BaseException | None:
        now = dt.datetime.now(dt.UTC)
        err: BaseException | None = None
        try:
            fn = getattr(self, "save_conversation_workspace_after_use", None)
            if callable(fn):
                await maybe_await(fn(ctx, ident, token))
        except BaseException as save_err:
            err = save_err
        message = "" if err is None else str(err)
        try:
            await repo_call(
                self.repo,
                "finish_workspace_use",
                ident,
                token,
                now,
                None,
                message,
                domain="runs",
            )
        except BaseException as finish_err:
            if isinstance(finish_err, Exception):
                raise
            return finish_err
        if err is not None:
            raise err
        return None

    async def ensure_conversation_workspace(self, ctx: Any, ident: str, token: str) -> None:
        await self.prepare_conversation_workspace(ctx, ident, token, True)

    # -- materialize --------------------------------------------------------

    async def materialize_conversation_workspace(self, ctx: Any, ident: str) -> None:
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None:
            raise RuntimeError("运行不存在")
        if (
            not run_is_workspace(run)
            or shares_workspace(run)
            or not is_zero_time(getattr(run, "workspace_cleaned_at", None))
            or await maybe_await(self.foreign_workspace_bind(run))
        ):
            return None
        meta = await repo_call(self.repo, "workspace_checkpoint", ident, domain="runs")
        if meta is not None and getattr(meta, "saved_at", None) is not None:
            return None
        runner_id = await maybe_await(self.default_execution_runner(run))
        if runner_id:
            return await self.materialize_runner_conversation_workspace(ctx, run)
        root_result = await maybe_await(self.local_run_workspace(run))
        if isinstance(root_result, tuple) and len(root_result) == 2:
            root, reason = root_result
        else:
            root, reason = root_result, ""
        if reason:
            raise RuntimeError(str(reason))
        try:
            os.lstat(root)
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError:
            raise
        if exists:
            missing = False
            from .repository_workspace import repository_workspace_dirs

            for directory in repository_workspace_dirs(root, run_repositories(run)):
                if not os.path.exists(os.path.join(directory, ".git")):
                    missing = True
            if not missing:
                return None
        env = await _unwrap(await maybe_await(self.acquire_conversation_environment(ctx, run)))
        if env is None:
            raise RuntimeError("workspace environment is unavailable")
        lock = getattr(env, "node_mu", None)
        lock_cm = lock if lock is not None and hasattr(lock, "__enter__") else None
        if lock_cm is not None:
            lock_cm.__enter__()
        try:
            credentials = _env_credentials(env)
            ctx = await maybe_await(self.with_preparation_progress(ctx, run.id))
            from .git_auth import with_run_git_credentials

            ctx = with_run_git_credentials(ctx, credentials)
            try:
                from hhcortex import gitwork

                ssh_keys = getattr(credentials, "git_ssh_keys", {}) or {}
                known = await maybe_await(self.with_ssh_known_hosts(ctx))
                ctx = gitwork.with_ssh_keys(known, ssh_keys)
            except Exception:
                pass
            try:
                from hhcortex.runtime.repository_cache import with_repository_cache_in

                ctx = with_repository_cache_in(ctx, _env_unwrap(env))
            except Exception:
                pass
            from .repository_workspace import prepare_repositories

            async def checkout() -> None:
                try:
                    await maybe_await(
                        prepare_repositories(ctx, _env_workspace(env), run_repositories(run))
                    )
                except Exception as exc:
                    from .git_auth import explain_git_auth_failure

                    token_configured = bool(
                        getattr(credentials, "git_http_credentials", None) or {}
                    )
                    raise explain_git_auth_failure(
                        RuntimeError(f"repository checkout: {exc}"), token_configured
                    ) from exc

            await _prepare_repositories_once(env, checkout)
        finally:
            if lock_cm is not None:
                lock_cm.__exit__(None, None, None)
        return None

    async def materialize_runner_conversation_workspace(self, ctx: Any, run: Any) -> None:
        request = await _unwrap(
            await maybe_await(
                self.prepared_workspace_request(
                    run,
                    RunnerWorkspaceRequest(
                        run_id=run.id,
                        operation=RunnerWorkspaceOperationPrepare,
                    ),
                )
            )
        )
        request.refresh_clean_repositories = False
        deadline = time.monotonic() + RUNNER_MATERIALIZE_BUSY_WAIT
        while True:
            response, err = await _unwrap_err(
                await maybe_await(self.request_workspace_checkpoint(ctx, run, request))
            )
            if err is not None:
                raise err
            error_text = getattr(response, "error", "") or ""
            if error_text == "":
                return
            if not runner_workspace_busy(response) or time.monotonic() > deadline:
                token_configured = False
                try:
                    creds = await _resolve_run_credentials(self, run)
                    token_configured = bool(
                        getattr(creds, "git_http_credentials", None) or {}
                    )
                except Exception:
                    pass
                from .git_auth import explain_git_auth_failure

                raise explain_git_auth_failure(RuntimeError(error_text), token_configured)
            await _wait_ctx(ctx, RUNNER_MATERIALIZE_BUSY_RETRY)

    async def prepare_conversation_workspace(
        self, ctx: Any, ident: str, token: str, require_local: bool = False
    ) -> list[str] | None:
        try:
            await self._ensure_conversation_workspace(ctx, ident, token)
        except ConversationWorkspaceBoundError:
            if require_local:
                raise
        meta = await repo_call(self.repo, "workspace_checkpoint", ident, domain="runs")
        if meta is not None and getattr(meta, "saved_at", None) is not None:
            return None
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None:
            raise RuntimeError("运行不存在")
        if run_has_active_node(run) or (
            not run_is_workspace(run)
            and (getattr(run, "status", "") or "") in ("running", "queued")
        ):
            return None
        return await maybe_await(self.restore_archived_workspace_files(ctx, run))

    async def _ensure_conversation_workspace(self, ctx: Any, ident: str, token: str) -> None:
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is not None and shares_workspace(run):
            raise RuntimeError("子 LOOP 共享父任务工作区，请从父任务操作")
        meta = await repo_call(self.repo, "workspace_checkpoint", ident, domain="runs")
        now = dt.datetime.now(dt.UTC)
        lease_until = getattr(meta, "lease_until", None) if meta is not None else None
        if (
            meta is None
            or (getattr(meta, "lease_token", "") or "") != token
            or lease_until is None
            or _before(lease_until, now)
        ):
            raise WorkspaceInUseError()
        ctx = with_conversation_workspace_token(ctx, token, ident)
        await repo_call(
            self.repo,
            "mark_workspace_follow_up",
            ident,
            token,
            dt.datetime.now(dt.UTC),
            domain="runs",
        )
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None:
            raise RuntimeError("运行不存在")
        runner_id = await maybe_await(self.default_execution_runner(run))
        foreign = bool(await maybe_await(self.foreign_workspace_bind(run)))
        cleaned = is_zero_time(getattr(run, "workspace_cleaned_at", None))
        if runner_id == "" and foreign and (
            cleaned or await maybe_await(self.workspace_blocked(run))
        ):
            if not cleaned:
                await maybe_await(
                    self.restore_or_reuse_remote_conversation_checkpoint(ctx, run)
                )
                await repo_call(
                    self.repo,
                    "restore_checkpoint_workspace_binding",
                    ident,
                    token,
                    getattr(run, "workspace_host", "") or "",
                    getattr(run, "workspace_root", "") or "",
                    dt.datetime.now(dt.UTC),
                    domain="runs",
                )
                return
            if await maybe_await(self.workspace_blocked(run)):
                raise ConversationWorkspaceBoundError()
            await self.rebind_offline_conversation_workspace(ctx, ident, token, run)
            return
        if runner_id == "" and cleaned:
            root_result = await maybe_await(self.local_run_workspace(run))
            if isinstance(root_result, tuple) and len(root_result) == 2:
                root, reason = root_result
            else:
                root, reason = root_result, ""
            if reason:
                raise RuntimeError(str(reason))
            try:
                info = os.lstat(root)
            except FileNotFoundError:
                info = None
            except OSError:
                raise
            if info is not None:
                if not stat.S_ISDIR(info.st_mode):
                    raise RuntimeError("工作区路径不是目录")
                if run_is_workspace(run) and (getattr(run, "workspace_root", "") or "") == "":
                    await repo_call(
                        self.repo,
                        "restore_checkpoint_workspace_binding",
                        ident,
                        token,
                        getattr(self, "workspace_host", "") or "",
                        _sandbox_root(getattr(self, "sandboxes", None)),
                        dt.datetime.now(dt.UTC),
                        domain="runs",
                    )
                return
        elif runner_id != "" and cleaned:
            return
        if runner_id != "":
            await self.cancel_queued_runner_workspace_cleanup(ident)
            await maybe_await(
                self.restore_or_reuse_remote_conversation_checkpoint(ctx, run)
            )
            host = getattr(run, "workspace_host", "") or ""
            root = getattr(run, "workspace_root", "") or ""
            owns_fn = getattr(self, "owns_run", None)
            owns = bool(await maybe_await(owns_fn(run))) if callable(owns_fn) else False
            if owns:
                host = getattr(self, "workspace_host", "") or ""
                root = _sandbox_root(getattr(self, "sandboxes", None))
            elif (
                not run_is_workspace(run)
                and foreign
                and not await maybe_await(self.workspace_blocked(run))
            ):
                host, root = "", ""
            await repo_call(
                self.repo,
                "restore_checkpoint_workspace_binding",
                ident,
                token,
                host,
                root,
                dt.datetime.now(dt.UTC),
                domain="runs",
            )
            return
        sandboxes = getattr(self, "sandboxes", None)
        root = await _sandbox_run_workspace(sandboxes, ident)
        try:
            info = os.lstat(root)
        except FileNotFoundError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode) and not foreign:
            from hhcortex.runtime.workspace_checkpoint import workspace_dir_has_content

            has_content = await maybe_await(workspace_dir_has_content(root))
            if has_content:
                await maybe_await(self.verify_stored_checkpoint(ctx, ident))
                await repo_call(
                    self.repo,
                    "restore_checkpoint_workspace_binding",
                    ident,
                    token,
                    getattr(self, "workspace_host", "") or "",
                    _sandbox_root(sandboxes),
                    dt.datetime.now(dt.UTC),
                    domain="runs",
                )
                return
            await _release_run_environment(self, ident, False)
            await _discard_run_container(sandboxes, ctx, ident)
        await maybe_await(self.restore_conversation_checkpoint(ctx, run, root))
        await repo_call(
            self.repo,
            "restore_checkpoint_workspace_binding",
            ident,
            token,
            getattr(self, "workspace_host", "") or "",
            _sandbox_root(sandboxes),
            dt.datetime.now(dt.UTC),
            domain="runs",
        )
        return

    async def rebind_offline_conversation_workspace(
        self, ctx: Any, ident: str, token: str, run: Any
    ) -> None:
        bind = await maybe_await(self.workspace_bind(run))
        if isinstance(bind, tuple) and len(bind) == 2:
            _host, bound_root = bind
        else:
            bound_root = ""
        sandboxes = getattr(self, "sandboxes", None)
        local = await _sandbox_run_workspace(sandboxes, ident)
        same_root = bound_root == _sandbox_root(sandboxes)
        has_checkout = False
        if same_root:
            from hhcortex.runtime.workspace_checkpoint import workspace_dir_has_content

            has_checkout = bool(await maybe_await(workspace_dir_has_content(local)))
        message = "原工作区实例已下线，当前实例继续使用同一目录中的检出"
        lost: BaseException | None = None
        if not has_checkout:
            await _release_run_environment(self, ident, not same_root)
            await _discard_run_container(sandboxes, ctx, ident)
            meta = await repo_call(
                self.repo, "workspace_checkpoint", ident, domain="runs"
            )
            if (
                meta is not None
                and getattr(meta, "saved_at", None) is not None
                and (getattr(meta, "sha256", "") or "") != ""
            ):
                await maybe_await(self.restore_conversation_checkpoint(ctx, run, local))
                message = (
                    "原工作区实例已下线，已从最近一次快照恢复；快照之后的未提交改动已丢失"
                )
            else:
                os.makedirs(local, mode=0o700, exist_ok=True)
                lost = ConversationWorkspaceLostError()
                message = str(lost)
        await repo_call(
            self.repo,
            "restore_checkpoint_workspace_binding",
            ident,
            token,
            getattr(self, "workspace_host", "") or "",
            _sandbox_root(sandboxes),
            dt.datetime.now(dt.UTC),
            domain="runs",
        )
        await self.note_conversation_workspace_rebound(ident, message)
        if lost is not None:
            raise lost

    async def note_conversation_workspace_rebound(self, ident: str, message: str) -> None:
        async def mutate(r: Any) -> None:
            ev = getattr(self, "event", None)
            if callable(ev):
                await maybe_await(ev(r, "", "workspace.rebound", message))

        updater = getattr(self, "update_run_settling", None)
        if callable(updater):
            await maybe_await(updater(ident, mutate))
            return
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is not None:
            await mutate(run)
            put = getattr(getattr(self.repo, "runs", None), "put_run", None)
            if callable(put):
                await maybe_await(put(run))
        return

    # -- idle claim ---------------------------------------------------------

    async def claim_idle_conversation_workspace(
        self, run: Any, now: Any
    ) -> tuple[bool, bool, Any, BaseException | None]:
        if shares_workspace(run):
            return False, False, None, None
        sop_idle_reclaim = idle_sop_status(run)
        if (
            not run_is_workspace(run)
            and (getattr(run, "status", "") or "") in ("failed", "waiting")
            and not sop_idle_reclaim
        ):
            return True, False, None, None
        meta = await repo_call(
            self.repo, "workspace_checkpoint", run.id, domain="runs"
        )
        exists = meta is not None
        status = getattr(run, "status", "") or ""
        if (
            not exists
            and not run_is_workspace(run)
            and not sop_idle_reclaim
            and status not in ("succeeded", "cancelled")
        ):
            return False, False, None, None
        if not is_zero_time(getattr(run, "workspace_cleaned_at", None)):
            return False, False, None, None
        timeout = conversation_workspace_idle_timeout()
        idle_since_before_lease = getattr(run, "updated_at", None)
        if exists and _after(getattr(meta, "last_used_at", None), idle_since_before_lease):
            idle_since_before_lease = getattr(meta, "last_used_at", None)
        cleanup_not_before = getattr(run, "workspace_cleanup_not_before", None)
        if sop_idle_reclaim and (
            is_zero_time(idle_since_before_lease)
            or _before(now, _add(idle_since_before_lease, timeout))
            or _before(now, cleanup_not_before)
        ):
            return True, False, None, None
        if meta is not None and getattr(meta, "save_retry_at", None) is not None and _before(
            now, meta.save_retry_at
        ):
            return True, False, None, None
        released = bool(meta.released()) if exists else False
        retry_due = bool(meta is not None and getattr(meta, "save_retry_at", None) is not None)
        if (
            exists
            and bool(getattr(meta, "follow_up", False))
            and not retry_due
            and not released
            and _before(now, _add(idle_since_before_lease, timeout))
        ):
            return True, False, None, None
        if run_is_workspace(run):
            try:
                busy = await repo_call(
                    self.repo,
                    "has_workspace_sop_runs",
                    run.id,
                    ("running", "queued", "waiting"),
                    domain="runs",
                )
            except BaseException as err:
                return True, False, None, err
            if isinstance(busy, tuple) and len(busy) == 2:
                busy, err = busy
                if err is not None:
                    return True, False, None, err
            if busy:
                return True, False, None, None
        if not await self.conversation_workspace_idle(run) or await self.conversation_generation_running(
            run
        ):
            return True, False, None, None
        cleanup_held = _before(now, cleanup_not_before)
        if cleanup_held and not held_workspace_checkpoint_needs_save(
            meta, idle_since_before_lease, now
        ):
            return True, False, None, None
        try:
            token = await repo_call(
                self.repo,
                "begin_workspace_checkpoint_save",
                run.id,
                now,
                domain="runs",
            )
        except Exception:
            return True, False, None, None
        if not token:
            return True, False, None, None
        meta = await repo_call(
            self.repo, "workspace_checkpoint", run.id, domain="runs"
        )
        if meta is None:
            meta = WorkspaceCheckpoint(run_id=run.id)
        idle_since = getattr(meta, "last_used_at", None)
        if _after(getattr(run, "updated_at", None), idle_since):
            idle_since = getattr(run, "updated_at", None)
        if is_zero_time(idle_since):
            idle_since = now
        if run_is_workspace(run) and not bool(getattr(meta, "follow_up", False)):
            try:
                await repo_call(
                    self.repo,
                    "mark_workspace_follow_up",
                    run.id,
                    token,
                    idle_since,
                    domain="runs",
                )
                meta.follow_up = True
            except BaseException as err:
                try:
                    await repo_call(
                        self.repo,
                        "finish_workspace_checkpoint_save",
                        run.id,
                        token,
                        idle_since,
                        now,
                        str(err),
                        domain="runs",
                    )
                except Exception:
                    pass
                return True, False, None, err
        save_error = ""
        claimed = False

        async def finish() -> None:
            attempted_at = dt.datetime.now(dt.UTC)
            if _after(now, attempted_at):
                attempted_at = now
            try:
                await repo_call(
                    self.repo,
                    "finish_workspace_checkpoint_save",
                    run.id,
                    token,
                    idle_since,
                    attempted_at,
                    save_error,
                    domain="runs",
                )
            except Exception:
                pass

        try:
            if sop_idle_reclaim:
                try:
                    current = await repo_call(
                        self.repo, "run_with_nodes", run.id, domain="runs"
                    )
                except Exception:
                    return True, False, None, None
                if (
                    current is None
                    or (getattr(current, "id", "") or "") == ""
                    or int(getattr(current, "revision", 0) or 0) != int(getattr(run, "revision", 0) or 0)
                    or not is_zero_time(getattr(current, "workspace_cleaned_at", None))
                    or _before(now, _add(idle_since, timeout))
                    or not await self.conversation_workspace_idle(current)
                ):
                    return True, False, None, None
            ready_to_reclaim = not cleanup_held and (
                not bool(getattr(meta, "follow_up", False))
                or released
                or not _before(now, _add(idle_since, timeout))
            )
            needs_save = ready_to_reclaim or workspace_checkpoint_needs_save(
                meta, getattr(run, "updated_at", None), now
            )
            if cleanup_held:
                needs_save = held_workspace_checkpoint_needs_save(meta, idle_since, now)
            if needs_save:
                try:
                    ctx = with_conversation_workspace_token(None, token, run.id)
                    previous = None
                    if (
                        ready_to_reclaim
                        and getattr(meta, "saved_at", None) is not None
                        and (getattr(meta, "sha256", "") or "") != ""
                    ):
                        previous = meta
                    await maybe_await(
                        _with_timeout(
                            self.save_conversation_workspace(ctx, run, token, previous),
                            300.0,
                        )
                    )
                except BaseException as capture_err:
                    save_error = str(capture_err)
                    return True, False, None, capture_err
            if not ready_to_reclaim:
                return True, False, None, None
            if sop_idle_reclaim and not await self.conversation_workspace_idle(run):
                return True, False, None, None
            claimed = bool(
                await repo_call(
                    self.repo,
                    "claim_checkpoint_workspace_cleanup",
                    run.id,
                    token,
                    int(getattr(run, "revision", 0) or 0),
                    now,
                    domain="runs",
                )
            )
            return True, claimed, (finish if claimed else None), None
        finally:
            if not claimed:
                await finish()

    # -- restoration --------------------------------------------------------

    async def restore_checkpoint_before_execution(self, ctx: Any, run: Any) -> None:
        if shares_workspace(run):
            await maybe_await(
                self.restore_conversation_workspace_if_needed(ctx, workspace_run_id(run))
            )
            return
        checkpoint = await repo_call(
            self.repo, "workspace_checkpoint", run.id, domain="runs"
        )
        now = dt.datetime.now(dt.UTC)
        if checkpoint is None or getattr(checkpoint, "saved_at", None) is None:
            lease_until = (
                getattr(checkpoint, "lease_until", None) if checkpoint is not None else None
            )
            lease_token = (
                getattr(checkpoint, "lease_token", "") if checkpoint is not None else ""
            ) or ""
            if (
                lease_until is not None
                and _after(lease_until, now)
                and lease_token != conversation_workspace_token(ctx, run.id)
            ):
                raise WorkspaceInUseError()
            if not is_zero_time(
                getattr(run, "workspace_cleaned_at", None)
            ) and (await maybe_await(self.default_execution_runner(run))) != "":
                await self.cancel_queued_runner_workspace_cleanup(run.id)
            return
        token = conversation_workspace_token(ctx, run.id)
        owned = token != ""
        if not owned:
            token = await self.begin_workspace_use_after_cleanup(ctx, run.id)
            try:
                await self.ensure_conversation_workspace(ctx, run.id, token)
            finally:
                try:
                    await repo_call(
                        self.repo,
                        "finish_workspace_use",
                        run.id,
                        token,
                        dt.datetime.now(dt.UTC),
                        None,
                        "",
                        domain="runs",
                    )
                except Exception:
                    pass
            return
        await self.ensure_conversation_workspace(ctx, run.id, token)
        return

    async def cancel_queued_runner_workspace_cleanup(self, run_id: str) -> None:
        task_id = "rt-cleanup-" + safe_runner_path(run_id)
        task = await repo_call(self.repo, "runner_task", task_id, domain="runners")
        if task is not None and (getattr(task, "status", "") or "") == RunnerTaskQueued:
            await repo_call(
                self.repo,
                "cancel_runner_task",
                task.id,
                dt.datetime.now(dt.UTC),
                domain="runners",
            )
            task = await repo_call(self.repo, "runner_task", task.id, domain="runners")
        if task is not None and (getattr(task, "status", "") or "") in (
            RunnerTaskLeased,
            RunnerTaskRunning,
        ):
            raise WorkspaceInUseError(
                "工作区尚在回收，请稍后恢复：" + str(WorkspaceInUseError())
            )

    async def restore_checkpoint_for_execution(
        self, ctx: Any, run: Any, on_busy: Any = None
    ) -> None:
        notified = False
        while True:
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()
            try:
                await self.restore_checkpoint_before_execution(ctx, run)
                return
            except WorkspaceInUseError:
                if not notified and callable(on_busy):
                    await maybe_await(on_busy())
                    notified = True
                await _wait_ctx(ctx, 0.1)
            except BaseException:
                raise

    async def restore_conversation_workspace_if_needed(self, ctx: Any, ident: str) -> None:
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None:
            return
        if is_zero_time(getattr(run, "workspace_cleaned_at", None)):
            return
        await self.restore_checkpoint_before_execution(ctx, run)
        return

    async def begin_workspace_use_after_cleanup(self, ctx: Any, ident: str) -> str:
        last_err: BaseException = WorkspaceInUseError()
        for _attempt in range(50):
            try:
                return await self.begin_conversation_workspace_use(ident)
            except WorkspaceInUseError as err:
                last_err = err
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()
            await _wait_ctx(ctx, 0.1)
        raise last_err


# ---------------------------------------------------------------------------
# Module helpers used by the mixin
# ---------------------------------------------------------------------------


def with_conversation_workspace_token_ctx(ctx: Any, token: str, run_id: str = "") -> Any:
    return with_conversation_workspace_token(ctx, token, run_id)


# A defensive wrapper used when a helper above was shadowed by an instance attr.
def with_conversation_workspace_token_safe(token: str, run_id: str = "") -> Any:
    return with_conversation_workspace_token(_TokenContext(), token, run_id)


def _env_credentials(env: Any) -> Any:
    fn = getattr(env, "credential_snapshot", None)
    if fn is None:
        fn = getattr(env, "credentialSnapshot", None)
    if callable(fn):
        try:
            return fn()
        except Exception:
            return None
    return getattr(env, "credentials", None)


def _env_unwrap(env: Any) -> Any:
    fn = getattr(env, "unwrap", None)
    if callable(fn):
        try:
            return fn()
        except Exception:
            return env
    return getattr(env, "sandbox", env)


def _env_workspace(env: Any) -> str:
    fn = getattr(env, "workspace", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            pass
    return str(getattr(env, "workspace_path", "") or "")


async def _prepare_repositories_once(env: Any, checkout: Any) -> None:
    fn = getattr(env, "prepare_repositories_once", None)
    if fn is None:
        fn = getattr(env, "prepareRepositoriesOnce", None)
    if callable(fn):
        result = fn(checkout)
        await maybe_await(result)
        return
    await checkout()


async def _resolve_run_credentials(engine: Any, run: Any) -> Any:
    fn = getattr(engine, "resolve_run_credentials", None)
    if callable(fn):
        try:
            return await maybe_await(fn(run))
        except Exception:
            return None
    envs = getattr(engine, "run_envs", None)
    if isinstance(envs, dict):
        env = envs.get(getattr(run, "id", ""))
        if env is not None:
            return _env_credentials(env)
    return None


async def _release_run_environment(engine: Any, ident: str, remove_workspace: bool) -> Any:
    fn = getattr(engine, "release_run_environment", None)
    if callable(fn):
        result = await maybe_await(fn(ident, remove_workspace))
        if isinstance(result, BaseException):
            raise result
        return result
    envs = getattr(engine, "run_envs", None)
    if isinstance(envs, dict):
        env = envs.pop(ident, None)
        if env is not None:
            for name in ("close", "detach"):
                close = getattr(env, name, None)
                if callable(close):
                    try:
                        await maybe_await(close())
                    except Exception:
                        pass
                    break
    return None


async def _with_timeout(awaitable: Any, timeout: float) -> Any:
    return await asyncio.wait_for(awaitable, timeout=timeout)


def with_conversation_workspace_token_ctx_alias(ctx: Any, token: str, run_id: str = "") -> Any:
    return with_conversation_workspace_token(ctx, token, run_id)


# ---------------------------------------------------------------------------
# Public compatibility aliases
# ---------------------------------------------------------------------------

WithConversationWorkspaceToken = with_conversation_workspace_token
ConversationWorkspaceToken = conversation_workspace_token
BeginConversationWorkspaceUse = ConversationWorkspaceMixin.begin_conversation_workspace_use
RenewConversationWorkspaceUse = ConversationWorkspaceMixin.renew_conversation_workspace_use
ReleaseConversationWorkspace = ConversationWorkspaceMixin.release_conversation_workspace
ConversationWorkspaceStatus = ConversationWorkspaceMixin.conversation_workspace_status
EndConversationWorkspaceUse = ConversationWorkspaceMixin.end_conversation_workspace_use
EnsureConversationWorkspace = ConversationWorkspaceMixin.ensure_conversation_workspace
MaterializeConversationWorkspace = ConversationWorkspaceMixin.materialize_conversation_workspace
PrepareConversationWorkspace = ConversationWorkspaceMixin.prepare_conversation_workspace
RestoreConversationWorkspaceIfNeeded = (
    ConversationWorkspaceMixin.restore_conversation_workspace_if_needed
)

__all__ = [
    "CONVERSATION_WORKSPACE_IDLE_TTL",
    "ERR_CONVERSATION_WORKSPACE_BOUND",
    "ERR_CONVERSATION_WORKSPACE_LOST",
    "ConversationWorkspaceBoundError",
    "ConversationWorkspaceIdleTTL",
    "ConversationWorkspaceIdleTimeout",
    "ConversationWorkspaceLostError",
    "ConversationWorkspaceMixin",
    "ConversationWorkspaceToken",
    "ErrConversationWorkspaceBound",
    "ErrConversationWorkspaceLost",
    "WithConversationWorkspaceToken",
    "child_run_ids",
    "conversation_workspace_idle_timeout",
    "conversation_workspace_token",
    "held_workspace_checkpoint_needs_save",
    "idle_sop_status",
    "with_conversation_workspace_token",
    "workspace_checkpoint_needs_save",
]