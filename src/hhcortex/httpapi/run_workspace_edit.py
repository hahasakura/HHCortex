"""Workspace editing and terminal endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
from typing import Any

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh
from .run_access import RunAccessMixin
from .runs_helpers import call_engine, path_param, run_is_workspace, subrepo, terminal_run_status

logger = logging.getLogger(__name__)

WORKSPACE_WRITE_LIMIT = 2 << 20
WORKSPACE_TERMINAL_LIMIT = 64 << 10
WORKSPACE_TAKEOVER_TTL = dt.timedelta(minutes=15)


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def main_bot_workspace_run(request: Request) -> str:
    state = getattr(request, "state", None)
    value = getattr(state, "main_bot_workspace_run", "") if state is not None else ""
    if not value:
        scope_state = (getattr(request, "scope", None) or {}).get("state") or {}
        if isinstance(scope_state, dict):
            value = str(scope_state.get("main_bot_workspace_run") or "")
    return str(value or "")


def workspace_run_ident(run: Any) -> str:
    """Return the workspace run id for a run."""
    try:
        from hhcortex.engine.workspace_owner import workspace_run_id

        ident = workspace_run_id(run)
        if ident:
            return ident
    except Exception:
        pass
    ctx = getattr(run, "execution_context", None)
    ident = str(getattr(ctx, "workspace_run_id", "") or "").strip()
    return ident or str(getattr(run, "id", "") or "")


def runner_workspace_run_id(run: Any) -> str:
    """Return the runner workspace run id for a run."""
    ctx = getattr(run, "execution_context", None)
    layout = str(getattr(ctx, "runner_workspace_layout", "") or "")
    shared = "shared"
    try:
        from hhcortex.domain.constants import RunnerWorkspaceLayoutShared

        shared = RunnerWorkspaceLayoutShared
    except Exception:
        pass
    if layout == shared:
        return workspace_run_ident(run)
    return str(getattr(run, "id", "") or "")


def _run_human_editable(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_human_editable

        return bool(run_human_editable(run))
    except Exception:
        return getattr(run, "status", "") in ("waiting", "paused", "failed", "cancelled", "succeeded")


def _run_live_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_live_workspace

        return bool(run_live_workspace(run))
    except Exception:
        return getattr(run, "status", "") in ("queued", "running", "waiting", "paused")


def human_workspace_edit(request: Request, run: Any) -> bool:
    return (
        main_bot_workspace_run(request) != getattr(run, "id", "")
        and _run_human_editable(run)
        and not terminal_run_status(getattr(run, "status", ""))
    )


def main_bot_workspace_mode(request: Request, run: Any) -> str:
    if main_bot_workspace_run(request) == getattr(run, "id", ""):
        return str(getattr(run, "kind", "") or "")
    return ""


def _is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return bool(run_is_personal_workspace(run))
    except Exception:
        return run_is_workspace(run) and getattr(
            getattr(run, "execution_context", None), "project_id", ""
        ) == ""


class RunWorkspaceEditMixin(RunAccessMixin):
    # -- access ---------------------------------------------------------------

    async def workspace_edit_allowed(self, request: Request, run: Any, user_id: int) -> bool:
        if _is_personal_workspace(run):
            ctx = getattr(run, "execution_context", None)
            return user_id > 0 and user_id == int(getattr(ctx, "responsible_user_id", 0) or 0)
        try:
            if await ac.is_platform_admin(request, self.server):
                return True
        except Exception:
            pass
        ctx = getattr(run, "execution_context", None)
        projects = subrepo(self, "projects")
        project_id = str(getattr(ctx, "project_id", "") or "")
        project = await gh.await_maybe(projects.project(project_id)) if projects is not None and project_id else None
        if project is None:
            return False
        owner_id = int(getattr(project, "owner_id", 0) or 0)
        members = getattr(project, "members", None) or []
        if owner_id == user_id or (owner_id == 0 and len(members) == 0):
            return True
        for member in members:
            if int(getattr(member, "user_id", 0) or 0) == user_id and str(
                getattr(member, "role", "") or ""
            ).lower() != "viewer":
                return True
        return False

    async def workspace_owner_access(self, request: Request, run: Any) -> tuple[int, int, str]:
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return 0, 401, "请先登录"
        user_id = int(getattr(user, "id", 0) or 0)
        if getattr(run, "id", "") == "" or (
            main_bot_workspace_run(request) != getattr(run, "id", "")
            and not await self.workspace_edit_allowed(request, run, user_id)
        ):
            return 0, 403, "无权编辑该任务工作区"
        if workspace_run_ident(run) != getattr(run, "id", ""):
            return 0, 409, "子 LOOP 的共享工作区仅支持浏览"
        return user_id, 0, ""

    async def workspace_edit_access(self, request: Request, run: Any) -> tuple[int, int, str]:
        user_id, status, message = await self.workspace_owner_access(request, run)
        if status != 0:
            return user_id, status, message
        nodes = getattr(run, "nodes", None) or {}
        nodes_iter = nodes.values() if isinstance(nodes, dict) else nodes
        for node in nodes_iter:
            if node is not None and getattr(node, "child_run_id", ""):
                return 0, 409, "父子 LOOP 的共享工作区仅支持浏览"
        return user_id, 0, ""

    async def workspace_edit_actor(self, request: Request) -> tuple[Any, int, Any]:
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run_state(path_param(request, "id"))) if runs is not None else None
        if run is None:
            return None, 0, gh.json_response({"error": "运行不存在"}, 404)
        user_id, status, message = await self.workspace_edit_access(request, run)
        if status != 0:
            return run, 0, gh.json_response({"error": message}, status)
        return run, user_id, None

    async def workspace_writable(self, request: Request, run: Any) -> bool:
        _uid, status, _message = await self.workspace_edit_access(request, run)
        if status != 0:
            return False
        if main_bot_workspace_run(request) == getattr(run, "id", ""):
            return (
                _run_live_workspace(run)
                or (
                    getattr(run, "status", "") == "waiting"
                    and bool(getattr(run, "pause_requested", False))
                    and not bool(getattr(run, "cancel_requested", False))
                )
                or terminal_run_status(getattr(run, "status", ""))
            )
        return _run_human_editable(run)

    # -- takeover / release ---------------------------------------------------

    async def workspace_takeover(self, request: Request) -> Any:
        run, user_id, error = await self.workspace_edit_actor(request)
        if error is not None:
            return error
        runs = subrepo(self, "runs")
        try:
            await gh.await_maybe(runs.acquire_workspace_editor(getattr(run, "id", ""), user_id))
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        return gh.json_response({"editorId": user_id, "expiresAt": _now_utc() + WORKSPACE_TAKEOVER_TTL})

    async def workspace_release(self, request: Request) -> Any:
        run, user_id, error = await self.workspace_edit_actor(request)
        if error is not None:
            return error
        runs = subrepo(self, "runs")

        async def _close(locked: Any) -> None:
            await self.close_workspace_terminals(request, locked, user_id)

        try:
            await gh.await_maybe(
                runs.release_workspace_editor(getattr(run, "id", ""), user_id, [_close])
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        return gh.json_response({"ok": True})

    # -- writer coordination --------------------------------------------------

    async def acquire_workspace_file_slot(self, request: Request, owner_id: str) -> Any:
        slots = getattr(self, "workspace_files", None)
        if slots is None:
            return lambda: None
        try:
            acquire = getattr(slots, "acquire", None)
            if callable(acquire):
                return await asyncio.wait_for(acquire(request, owner_id), timeout=60.0)
            enqueue = getattr(slots, "enqueue", None)
            if callable(enqueue):
                slot = enqueue(owner_id)
                return await asyncio.wait_for(slot.wait(), timeout=60.0)
        except TimeoutError:
            return None
        return lambda: None

    async def with_workspace_writer(self, request: Request, run_id: str, user: int, fn: Any) -> Any:
        engine = getattr(self, "engine", None)
        token = ""
        get_token = getattr(engine, "conversation_workspace_token", None) or getattr(
            engine, "ConversationWorkspaceToken", None
        )
        if callable(get_token):
            with contextlib.suppress(Exception):
                token = str(await gh.await_maybe(get_token(request))) or ""
        if engine is not None and token == "":
            begin = getattr(engine, "begin_conversation_workspace_use", None) or getattr(
                engine, "BeginConversationWorkspaceUse", None
            )
            if callable(begin):
                try:
                    token = str(await gh.await_maybe(begin(run_id)) or "")
                except Exception as exc:
                    raise RuntimeError(str(exc)) from exc
        if engine is not None:
            prepare = getattr(engine, "prepare_conversation_workspace", None) or getattr(
                engine, "PrepareConversationWorkspace", None
            )
            if callable(prepare):
                await gh.await_maybe(prepare(request, run_id, token))
        runs = subrepo(self, "runs")
        if main_bot_workspace_run(request) == run_id:
            await gh.await_maybe(runs.with_main_bot_workspace(run_id, user, fn))
        else:
            await gh.await_maybe(runs.with_workspace_editor(run_id, user, fn))
        if engine is not None and token != "":
            end = getattr(engine, "end_conversation_workspace_use", None) or getattr(
                engine, "EndConversationWorkspaceUse", None
            )
            if callable(end):
                with contextlib.suppress(Exception):
                    await gh.await_maybe(end(run_id, token))
        return None

    # -- file write -----------------------------------------------------------

    async def workspace_write(self, request: Request) -> Any:
        run, user, error = await self.workspace_edit_actor(request)
        if error is not None:
            return error
        try:
            body = await gh.decode_limit(request, limit=WORKSPACE_WRITE_LIMIT)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        path = str(body.get("path") or "")
        content = str(body.get("content") or "")
        expected_sha = str(body.get("expectedSha256") or "")
        runner_id = await call_engine(self, "run_execution_runner", "RunExecutionRunner", args=(run,), default="") or ""
        if runner_id == "":
            release = await self.acquire_workspace_file_slot(request, getattr(run, "id", ""))
            if release is None:
                return gh.json_response({"error": "context deadline exceeded"}, 408)
            try:
                return await self._workspace_write_apply(
                    request, run, user, runner_id, path, content, expected_sha, release
                )
            finally:
                with contextlib.suppress(Exception):
                    release()
        return await self._workspace_write_apply(
            request, run, user, runner_id, path, content, expected_sha, None
        )

    async def _workspace_write_apply(
        self,
        request: Request,
        run: Any,
        user: int,
        runner_id: str,
        path: str,
        content: str,
        expected_sha: str,
        _release: Any,
    ) -> Any:
        sha_box = {"sha": ""}

        async def _writer(locked: Any) -> None:
            if runner_id != "":
                controls = getattr(self, "runner_controls", None)
                if controls is None:
                    raise RuntimeError("执行端未连接")
                try:
                    req_obj = _runner_workspace_request(
                        run_id=runner_workspace_run_id(locked),
                        run_status=getattr(locked, "status", ""),
                        workspace_layout=getattr(getattr(run, "execution_context", None), "runner_workspace_layout", ""),
                        run_kind=main_bot_workspace_mode(request, locked),
                        concurrent_edit=human_workspace_edit(request, locked),
                        operation="write",
                        path=path,
                        content=content,
                        expected_sha256=expected_sha,
                        terminal_owner=user,
                    )
                    response = await gh.await_maybe(
                        controls.request_workspace(runner_id, req_obj, timeout=10.0)
                    )
                except Exception as exc:
                    raise RuntimeError(f"执行端写入失败：{exc}") from exc
                err_text = getattr(response, "error", "") or ""
                if err_text != "":
                    raise RuntimeError(err_text)
                payload = getattr(response, "payload", None)
                result = json.loads(payload) if isinstance(payload, (str, bytes)) else (payload or {})
                sha_box["sha"] = str(result.get("sha256") or "") if isinstance(result, dict) else ""
                return
            root, reason = "", ""
            loc = getattr(self, "engine", None)
            local_fn = getattr(loc, "local_run_workspace", None) or getattr(loc, "LocalRunWorkspace", None)
            if callable(local_fn):
                value = await gh.await_maybe(local_fn(locked))
                if isinstance(value, tuple) and len(value) == 2:
                    root, reason = str(value[0] or ""), str(value[1] or "")
                else:
                    root = str(value or "")
            if reason != "":
                raise RuntimeError(reason)
            try:
                from hhcortex.runtime.workspace_edit import write_workspace_file
            except Exception as exc:
                raise RuntimeError(str(exc)) from exc
            sha_box["sha"] = str(write_workspace_file(root, path, content, expected_sha) or "")

        try:
            await self.with_workspace_writer(request, getattr(run, "id", ""), user, _writer)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        engine = getattr(self, "engine", None)
        append = getattr(engine, "append_run_event", None) or getattr(engine, "AppendRunEvent", None)
        if callable(append):
            with contextlib.suppress(Exception):
                await gh.await_maybe(
                    append(getattr(run, "id", ""), "workspace.changed", "工作区文件已修改，之前的检查仅供历史参考")
                )
        return gh.json_response({"sha256": sha_box["sha"]})

    # -- terminal -------------------------------------------------------------

    async def close_workspace_terminals(self, request: Request, run: Any, user: int) -> None:
        terminals = getattr(self, "terminals", None)
        scope = f"{getattr(run, 'id', '')}:{user}"
        if terminals is not None:
            close = getattr(terminals, "close_scope", None) or getattr(terminals, "CloseScope", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    await gh.await_maybe(close(scope))
        runner_id = await call_engine(self, "run_execution_runner", "RunExecutionRunner", args=(run,), default="") or ""
        if runner_id != "":
            controls = getattr(self, "runner_controls", None)
            if controls is None:
                raise RuntimeError("执行端未连接，暂不能结束编辑")
            req_obj = _runner_workspace_request(
                run_id=runner_workspace_run_id(run),
                run_status=getattr(run, "status", ""),
                workspace_layout=getattr(getattr(run, "execution_context", None), "runner_workspace_layout", ""),
                operation="terminal",
                terminal={"operation": "close-all"},
                terminal_owner=user,
            )
            try:
                response = await gh.await_maybe(controls.request_workspace(runner_id, req_obj, timeout=5.0))
            except Exception as exc:
                raise RuntimeError(str(exc)) from exc
            err_text = getattr(response, "error", "") or ""
            if err_text != "":
                raise RuntimeError(err_text)

    async def workspace_terminal(self, request: Request) -> Any:
        run, user, error = await self.workspace_edit_actor(request)
        if error is not None:
            return error
        try:
            body = await gh.decode_limit(request, limit=WORKSPACE_TERMINAL_LIMIT)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        req = _terminal_request_from_wire(body)
        runner_id = await call_engine(self, "run_execution_runner", "RunExecutionRunner", args=(run,), default="") or ""
        remote_host = await call_engine(self, "workspace_remote_host", "WorkspaceRemoteHost", args=(run,), default=False)
        trusted: Any = None
        if runner_id != "" or remote_host:
            try:
                fn = getattr(self.engine, "trusted_workspace_request", None) or getattr(
                    self.engine, "TrustedWorkspaceRequest", None
                )
                base = _runner_workspace_request(
                    run_id=getattr(run, "id", ""),
                    operation="terminal",
                    terminal=req,
                    terminal_owner=user,
                )
                trusted = await gh.await_maybe(fn(getattr(run, "id", ""), base)) if callable(fn) else base
                if isinstance(trusted, tuple) and len(trusted) == 2 and (
                    trusted[1] is None or isinstance(trusted[1], BaseException)
                ):
                    trusted, trusted_err = trusted
                    if trusted_err is not None:
                        raise trusted_err
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 409)

        result_box = {"value": None}

        async def _launch() -> None:
            credentials: Any = None
            if getattr(req, "operation", "") == "open" and runner_id == "" and not remote_host:
                cred_fn = getattr(self.engine, "workspace_terminal_git_credentials", None) or getattr(
                    self.engine, "WorkspaceTerminalGitCredentials", None
                )
                if callable(cred_fn):
                    credentials = await gh.await_maybe(cred_fn(request, run, user))

            async def _writer(locked: Any) -> None:
                req.expires_at = getattr(locked, "workspace_edit_until", None)
                target = trusted if trusted is not None else _runner_workspace_request()
                if not isinstance(target, dict):
                    target.run_id = runner_workspace_run_id(locked)
                    target.run_status = getattr(locked, "status", "")
                    target.workspace_layout = getattr(
                        getattr(locked, "execution_context", None), "runner_workspace_layout", ""
                    )
                    target.run_kind = main_bot_workspace_mode(request, locked)
                    target.concurrent_edit = human_workspace_edit(request, locked)
                if runner_id != "":
                    controls = getattr(self, "runner_controls", None)
                    if controls is None:
                        raise RuntimeError("执行端未连接")
                    try:
                        response = await gh.await_maybe(controls.request_workspace(runner_id, target, timeout=5.0))
                    except Exception as exc:
                        raise RuntimeError(str(exc)) from exc
                    err_text = getattr(response, "error", "") or ""
                    if err_text != "":
                        code = getattr(response, "code", "") or ""
                        if getattr(req, "operation", "") == "open" and code == "workspace_busy":
                            raise WorkspaceBusyError(f"{err_text}") from None
                        raise RuntimeError(err_text)
                    result_box["value"] = _maybe_json(getattr(response, "payload", None))
                    return
                if remote_host:
                    fn = getattr(self.engine, "forward_prepared_workspace_request", None) or getattr(
                        self.engine, "ForwardPreparedWorkspaceRequest", None
                    )
                    response = await gh.await_maybe(fn(locked, target))
                    err_text = getattr(response, "error", "") or ""
                    if err_text != "":
                        raise RuntimeError(err_text)
                    result_box["value"] = _maybe_json(getattr(response, "payload", None))
                    return
                fn = getattr(self.engine, "handle_prepared_workspace_terminal", None) or getattr(
                    self.engine, "HandlePreparedWorkspaceTerminal", None
                )
                terminals = getattr(self, "terminals", None)
                if terminals is None:
                    from hhcortex.runtime.workspace_terminal import TerminalPool

                    terminals = TerminalPool()
                    self.terminals = terminals
                value = await gh.await_maybe(
                    fn(request, run, terminals, f"{getattr(run, 'id', '')}:{user}", req, credentials)
                )
                if isinstance(value, tuple) and len(value) == 2 and (
                    value[1] is None or isinstance(value[1], BaseException)
                ):
                    value, term_err = value
                    if term_err is not None:
                        raise term_err
                result_box["value"] = value

            await self.with_workspace_writer_holder(request, getattr(run, "id", ""), user, _writer)

        try:
            if getattr(req, "operation", "") == "open":
                prep = getattr(self, "prepare_workspace_hook", None)
                if not callable(prep):
                    from . import workspace_preparation as wp

                    prep = getattr(wp, "prepare_workspace_for_run", None)
                if callable(prep):
                    await gh.await_maybe(prep(self, request, getattr(run, "id", ""), _launch))
                else:
                    await _launch()
            else:
                await _launch()
        except WorkspaceBusyError as exc:
            return gh.json_response({"code": "workspace_busy", "error": str(exc)}, 409)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        engine = getattr(self, "engine", None)
        append = getattr(engine, "append_run_event", None) or getattr(engine, "AppendRunEvent", None)
        if callable(append) and getattr(req, "operation", "") == "input" and getattr(req, "data", ""):
            with contextlib.suppress(Exception):
                await gh.await_maybe(
                    append(getattr(run, "id", ""), "workspace.changed", "工作区终端收到输入，之前的检查仅供历史参考")
                )
        return gh.json_response(result_box["value"])

    async def with_workspace_writer_holder(self, request: Request, run_id: str, user: int, fn: Any) -> None:
        return await self.with_workspace_writer(request, run_id, user, fn)


class WorkspaceBusyError(RuntimeError):
    pass


class _TerminalRequest:
    def __init__(self, data: dict[str, Any]) -> None:
        self.expires_at = None
        self.operation = str(data.get("operation") or "")
        self.id = str(data.get("id") or "")
        self.data = str(data.get("data") or "")
        self.cols = int(data.get("cols") or 0)
        self.rows = int(data.get("rows") or 0)


class _RunnerWorkspaceReq(dict):
    pass


def _terminal_request_from_wire(body: Any) -> Any:
    if not isinstance(body, dict):
        return _TerminalRequest({})
    try:
        from hhcortex.domain import models

        return models.WorkspaceTerminalRequest.from_wire(body)
    except Exception:
        return _TerminalRequest(body)


def _runner_workspace_request(**kwargs: Any) -> Any:
    try:
        from hhcortex.domain import models

        return models.RunnerWorkspaceRequest(**kwargs)
    except Exception:
        class _Fallback:
            def __init__(self, **values: Any) -> None:
                for key, value in values.items():
                    setattr(self, key, value)

        return _Fallback(**kwargs)


def _maybe_json(payload: Any) -> Any:
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", errors="replace")
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except Exception:
            return payload
    return payload


def register_routes(server: Any) -> None:
    from .runs import runs_handler

    handler = runs_handler(server)
    server.post("/api/runs/:id/workspace/takeover", handler.workspace_takeover)
    server.post("/api/runs/:id/workspace/release", handler.workspace_release)
    server.put("/api/runs/:id/workspace/file", handler.workspace_write)
    server.post("/api/runs/:id/workspace/terminal", handler.workspace_terminal)


__all__ = [
    "RunWorkspaceEditMixin",
    "WorkspaceBusyError",
    "human_workspace_edit",
    "main_bot_workspace_mode",
    "main_bot_workspace_run",
    "register_routes",
    "runner_workspace_run_id",
    "workspace_run_ident",
]