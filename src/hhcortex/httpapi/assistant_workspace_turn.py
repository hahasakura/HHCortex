"""Conversation workspace turn lease management."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from typing import Any

from . import gin_helpers as gh

ERR_ASSISTANT_TURN_CLOSED = "本轮对话已结束"
ASSISTANT_WORKSPACE_RENEW_GRACE = 5 * 60.0
ASSISTANT_WORKSPACE_RENEW_INTERVAL = 30.0


def _call(engine: Any, names: tuple[str, ...], *args: Any) -> Any:
    for name in names:
        fn = getattr(engine, name, None)
        if callable(fn):
            return fn(*args)
    raise AttributeError(names[0] if names else "engine method")


def _with_token(ctx: Any, token: str, run_id: str) -> Any:
    try:
        from hhcortex.engine import with_conversation_workspace_token

        return with_conversation_workspace_token(ctx, token, run_id)
    except Exception:
        if isinstance(ctx, dict):
            out = dict(ctx)
            out["conversationWorkspaceToken"] = token
            out["conversationWorkspaceRunID"] = run_id
            return out
        return ctx


def _conversation_workspace_token(ctx: Any, run_id: str) -> str:
    try:
        from hhcortex.engine import conversation_workspace_token

        return str(conversation_workspace_token(ctx, run_id) or "")
    except Exception:
        if isinstance(ctx, dict):
            return str(ctx.get("conversationWorkspaceToken", "") or "")
        return str(getattr(ctx, "conversation_workspace_token", "") or "")


def _is_workspace_in_use(err: BaseException) -> bool:
    try:
        from hhcortex.repo import ErrWorkspaceInUse

        return isinstance(err, ErrWorkspaceInUse)
    except Exception:
        return type(err).__name__ == "WorkspaceInUseError" or "workspace is in use" in str(err).lower()


class _AssistantWorkspaceTurn:
    """Holds the workspace lease across tools of an ordinary conversation turn."""

    def __init__(self, engine: Any, cancel: Any = None, *, start_renewal: bool = True) -> None:
        self._operations = threading.RLock()
        self._preparation = threading.Lock()
        self._mu = threading.RLock()
        self.engine = engine
        self.cancel = cancel
        self.run_id = ""
        self.token = ""
        self.renewed_at = 0.0
        self.prepared = False
        self.closed = False
        self.renew_error: BaseException | None = None
        self.save_errors: dict[str, BaseException] = {}
        self.on_lease: Any = None
        self._stop = threading.Event()
        self._done = threading.Event()
        self._task: asyncio.Task[Any] | None = None
        if start_renewal and engine is not None:
            self._start_loop()

    def _start_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._renew_loop())

    async def _renew_loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=ASSISTANT_WORKSPACE_RENEW_INTERVAL)
                    break
                except TimeoutError:
                    pass
                try:
                    err = await self.renew()
                except BaseException:
                    break
                if err is not None:
                    break
        finally:
            self._done.set()

    def record_leases(self, fn: Any) -> None:
        with self._mu:
            self.on_lease = fn

    def lock_operation(self) -> Any:
        self._operations.acquire()
        depth = 1

        def _release() -> None:
            nonlocal depth
            if depth > 0:
                depth -= 1
                self._operations.release()

        return _release

    def usable(self) -> BaseException | None:
        with self._mu:
            return self._usable_locked()

    def _usable_locked(self) -> BaseException | None:
        if self.closed:
            return RuntimeError(ERR_ASSISTANT_TURN_CLOSED)
        return self.renew_error

    async def lease(self, ctx: Any, run_id: str) -> tuple[Any, BaseException | None]:
        with self._mu:
            err = self._usable_locked()
            if err is not None:
                return ctx, err
            if self.token and self.run_id != run_id:
                return ctx, RuntimeError("工作区已切换，请重新调用工具")
            if not self.token:
                try:
                    token = await gh.await_maybe(
                        _call(self.engine, ("begin_conversation_workspace_use", "BeginConversationWorkspaceUse"), run_id)
                    )
                except Exception as exc:
                    return ctx, exc
                self.run_id = run_id
                self.token = str(token or "")
                self.renewed_at = time.monotonic()
                if self.on_lease is not None:
                    try:
                        self.on_lease(run_id, self.token)
                    except Exception:
                        self.on_lease = None
            ctx = _with_token(ctx, self.token, run_id)
        self._preparation.acquire()
        try:
            with self._mu:
                prepared = self.prepared
            if not prepared:
                try:
                    await gh.await_maybe(
                        _call(
                            self.engine,
                            ("materialize_conversation_workspace", "MaterializeConversationWorkspace"),
                            ctx,
                            run_id,
                        )
                    )
                    await gh.await_maybe(
                        _call(
                            self.engine,
                            ("ensure_conversation_workspace", "EnsureConversationWorkspace"),
                            ctx,
                            run_id,
                            _conversation_workspace_token(ctx, run_id),
                        )
                    )
                except Exception as exc:
                    return ctx, exc
                with self._mu:
                    self.prepared = True
        finally:
            self._preparation.release()
        return ctx, None

    def with_lease(self, ctx: Any, run_id: str) -> Any:
        with self._mu:
            if self.token and self.run_id == run_id and not self.closed:
                return _with_token(ctx, self.token, run_id)
            return ctx

    async def renew(self) -> BaseException | None:
        with self._mu:
            if self.closed or not self.token:
                return None
            run_id, token = self.run_id, self.token
        try:
            await gh.await_maybe(
                _call(
                    self.engine,
                    ("renew_conversation_workspace_use", "RenewConversationWorkspaceUse"),
                    run_id,
                    token,
                )
            )
        except Exception as exc:
            with self._mu:
                if self.closed or not self.token:
                    return None
                if not _is_workspace_in_use(exc) and (
                    time.monotonic() - self.renewed_at < ASSISTANT_WORKSPACE_RENEW_GRACE
                ):
                    return None
                self.renew_error = RuntimeError(f"工作区 {run_id} 租约续期失败：{exc}")
                err = self.renew_error
        else:
            with self._mu:
                if self.token == token:
                    self.renewed_at = time.monotonic()
            return None
        if callable(self.cancel):
            try:
                result = self.cancel()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                return err
        return err

    async def checkpoint(self, ctx: Any) -> BaseException | None:
        with self._mu:
            if self.closed:
                return RuntimeError(ERR_ASSISTANT_TURN_CLOSED)
            return await self._finish_locked(ctx)

    async def _finish_locked(self, ctx: Any) -> BaseException | None:
        if not self.token:
            return None
        run_id, token = self.run_id, self.token
        err: BaseException | None = None
        try:
            done = await gh.await_maybe(
                _call(
                    self.engine,
                    ("end_conversation_workspace_use_async", "EndConversationWorkspaceUseAsync"),
                    ctx,
                    run_id,
                    token,
                )
            )
        except Exception as exc:
            err = RuntimeError(f"工作区 {run_id}：{exc}")
            self.save_errors[run_id] = err
        else:
            self.save_errors.pop(run_id, None)
            _track_assistant_workspace_save(run_id, done)
        self.run_id = ""
        self.token = ""
        self.prepared = False
        return err

    async def close(self, ctx: Any) -> BaseException | None:
        with self._mu:
            if not self.closed:
                self.closed = True
                self._stop.set()
                await self._finish_locked(ctx)
            errors: list[BaseException] = []
            if self.renew_error is not None:
                errors.append(self.renew_error)
            errors.extend(self.save_errors.values())
        if self._task is not None:
            try:
                await self._task
            except BaseException:
                self._done.set()
        if not errors:
            return None
        if len(errors) == 1:
            return errors[0]
        return RuntimeError("; ".join(str(e) for e in errors))


def _track_assistant_workspace_save(run_id: str, result: Any) -> None:
    if result is None:
        return
    if hasattr(result, "__await__"):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(_await_save(result))


async def _await_save(result: Any) -> None:
    try:
        await gh.await_maybe(result)
    except Exception:
        return


def new_assistant_workspace_turn(engine: Any, cancel: Any = None, *, start_renewal: bool = True) -> _AssistantWorkspaceTurn:
    return _AssistantWorkspaceTurn(engine, cancel, start_renewal=start_renewal)


track_assistant_workspace_save = _track_assistant_workspace_save


class AssistantWorkspaceTurnMixin:
    """Workspace turn lease helpers attached to AssistantHandlers."""

    def new_workspace_turn(self, engine: Any, cancel: Any = None) -> _AssistantWorkspaceTurn:
        return _AssistantWorkspaceTurn(engine, cancel)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ASSISTANT_WORKSPACE_RENEW_GRACE",
    "ASSISTANT_WORKSPACE_RENEW_INTERVAL",
    "ERR_ASSISTANT_TURN_CLOSED",
    "AssistantWorkspaceTurnMixin",
    "new_assistant_workspace_turn",
    "register_routes",
    "track_assistant_workspace_save",
]

with contextlib.suppress(Exception):
    pass