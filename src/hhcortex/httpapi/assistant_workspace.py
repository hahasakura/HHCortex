"""Workspace helpers for the Main Bot gateway."""

from __future__ import annotations

import json
import posixpath
import re
from typing import Any

from . import gin_helpers as gh

WORKSPACE_ATTACHMENT_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".py": "text/plain",
    ".csv": "text/csv",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".json": "application/json",
    ".xml": "application/xml",
}

WORKSPACE_OPEN_TOOL_NAME = "workbench_workspace_open"
WORKSPACE_PLATFORM_MODE_TOOL_NAME = "workbench_platform_mode"
WORKSPACE_ATTACH_INTERNAL = "workbench_workspace_attach"

_ASSISTANT_HANDOFF_NOTICE = (
    "内部控制指令，不向用户展示或复述：只回复一句「好的。」并结束本阶段，不再输出其他说明、搜索或调用工具。"
    "平台会自动续接当前原生会话，继续完成本轮用户请求。不要解释交接、进程重启、工具注入或运行模式等内部机制。"
)


class MainBotWorkspaceError(RuntimeError):
    """Keeps the HTTP status and body of a workspace endpoint failure."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(body)
        self.status = status
        self.body = body


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def main_bot_workspace_run(ctx: Any) -> str:
    """Return the run bound in a gateway context, or an empty string."""
    if isinstance(ctx, dict):
        value = ctx.get("mainBotWorkspaceRun", "")
        return value if isinstance(value, str) else ""
    value = getattr(ctx, "main_bot_workspace_run", "") if ctx is not None else ""
    return value if isinstance(value, str) else ""


def _conversation_may_bind(conv: Any, run: Any, project_id: str) -> bool:
    try:
        from .assistant_workspace_open import conversation_may_bind

        return bool(conversation_may_bind(conv, run, project_id))
    except Exception:
        return _attr(conv, "project_id", "ProjectID", default="") == project_id


def _run_is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return bool(run_is_personal_workspace(run))
    except Exception:
        method = getattr(run, "is_personal_workspace", None)
        if callable(method):
            return bool(method())
        return bool(_attr(run, "personal_workspace", "PersonalWorkspace", default=False))


def _session_workspace_run(session: Any) -> str:
    method = getattr(session, "workspace_run", None) or getattr(session, "workspaceRun", None)
    if callable(method):
        try:
            value = method()
            if isinstance(value, str):
                return value
        except Exception:
            pass
    run_id = _attr(session, "run_id", "RunID", default="") or ""
    if run_id:
        return str(run_id)
    return str(_attr(session, "workspace_run_id", "workspaceRunID", default="") or "")


def session_workspace_run(session: Any) -> str:
    """Return the run whose workspace the workspace tools operate on."""
    return _session_workspace_run(session)


def session_conversation_workspace(session: Any) -> str:
    if _attr(session, "run_id", "RunID", default=""):
        return ""
    return str(_attr(session, "workspace_run_id", "workspaceRunID", default="") or "")


def can_open_conversation_workspace(session: Any) -> bool:
    if _attr(session, "run_id", "RunID", default=""):
        return False
    chat_session_id = _attr(session, "chat_session_id", "ChatSessionID", default="") or ""
    if not chat_session_id:
        return False
    project_id = _attr(session, "project_id", "ProjectID", default="") or ""
    if project_id:
        return True
    user_id = int(_attr(session, "user_id", "UserID", default=0) or 0)
    chat_owner_id = int(_attr(session, "chat_owner_id", "ChatOwnerID", default=0) or 0)
    return user_id > 0 and chat_owner_id == user_id


def _workspace_open_descriptor() -> Any:
    try:
        from .assistant_workspace_open import workspace_open_descriptor

        return workspace_open_descriptor()
    except Exception:
        return {
            "name": WORKSPACE_OPEN_TOOL_NAME,
            "description": "打开或切换会话绑定机器的工作区。",
            "inputSchema": {
                "type": "object",
                "properties": {"choice": {"type": "string"}},
                "additionalProperties": False,
            },
            "kind": "workspace",
        }


def main_bot_workspace_tools(session: Any) -> list[Any]:
    mode = _attr(session, "mode", "Mode", default="")
    if mode != "assistant":
        return []
    if not _attr(session, "run_id", "RunID", default="") and not can_open_conversation_workspace(session):
        return []
    return [_workspace_open_descriptor()]


def _error_text(exc: BaseException) -> str:
    return str(exc)


def _go_json(value: Any) -> str:
    out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _redact_result(text: str, user: Any) -> str:
    try:
        from .agent_tool_catalog import redact_agent_tool_result

        return redact_agent_tool_result(text, user)
    except Exception:
        return text


def _role_deliverable(ctx: Any) -> bool:
    if isinstance(ctx, dict):
        for key in ("roleDeliverable", "role_deliverable"):
            if key in ctx and ctx.get(key):
                return True
        return False
    for name in ("role_deliverable", "roleDeliverable"):
        if getattr(ctx, name, False):
            return True
    return False


def _with_request_user(ctx: Any, user: Any) -> Any:
    if user is None:
        return ctx
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["request_user"] = user
        return out
    try:
        ctx.request_user = user
    except Exception:
        return ctx
    return ctx


async def _engine_call(engine: Any, snake: str, camel: str, *args: Any) -> Any:
    method = getattr(engine, snake, None) or getattr(engine, camel, None)
    if not callable(method):
        raise RuntimeError(f"engine method unavailable: {snake}")
    return await gh.await_maybe(method(*args))


async def _gateway_invoke_local(
    handler: Any, ctx: Any, session: Any, op: Any, tool_input: Any, user: Any = None
) -> Any:
    """Invoke an internal API operation carrying the acting user and workspace run."""
    run_id = main_bot_workspace_run(ctx)
    if user is None and session is not None:
        user = _attr(session, "user", "User", default=None)
    if user is None:
        if isinstance(ctx, dict):
            user = ctx.get("request_user")
        else:
            user = getattr(ctx, "request_user", None)
    api = getattr(handler, "api", None)
    invoke = getattr(api, "invoke", None)
    if callable(invoke):
        try:
            result = invoke(ctx, op, tool_input)
        except TypeError:
            result = invoke(op, tool_input)
        return await gh.await_maybe(result)
    server = getattr(handler, "server", None)
    if server is None and api is not None:
        try:
            from hhcortex.mcpserver.server import LocalInvoker
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
        if callable(api):
            invoker = LocalInvoker(api)
        else:
            invoker = LocalInvoker.for_asgi(api)
        return await gh.await_maybe(invoker.invoke(op, tool_input))
    if server is None:
        raise RuntimeError("未连接数据源")
    try:
        from .assistant_mcp import _server_local_invoker
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    invoker = _server_local_invoker(server, user, main_bot_workspace_run=run_id)
    return await gh.await_maybe(invoker.invoke(op, tool_input))


async def main_bot_workspace_lease(
    handler: Any, ctx: Any, session: Any, run_id: str
) -> tuple[Any, Any, Any, Any]:
    """Reuse the turn lease or open a short operation lease for a workspace."""
    def _noop() -> None:
        return None

    engine = getattr(handler, "engine", None)
    if engine is None:
        return ctx, None, _noop, None
    try:
        from .assistant_workspace_build import with_assistant_docker_build_progress

        ctx = with_assistant_docker_build_progress(ctx, session)
    except Exception:
        pass
    turn = _attr(session, "workspace_turn", "workspaceTurn", default=None)
    if turn is not None:
        lease_fn = getattr(turn, "lease", None)
        if callable(lease_fn):
            try:
                leased = await gh.await_maybe(lease_fn(ctx, run_id))
            except Exception as exc:
                return ctx, None, _noop, exc
            if isinstance(leased, tuple) and len(leased) >= 2:
                ctx, err = leased[0], leased[1]
            elif isinstance(leased, tuple) and len(leased) == 1:
                ctx, err = leased[0], None
            else:
                err = None
            if err is not None:
                return ctx, None, _noop, err
        try:
            from hhcortex.engine.conversation_workspace import conversation_workspace_token

            token = conversation_workspace_token(ctx, run_id)
        except Exception:
            token = ""
        try:
            restored = await _engine_call(
                engine,
                "prepare_conversation_workspace",
                "PrepareConversationWorkspace",
                ctx,
                run_id,
                token,
            )
        except Exception as exc:
            return ctx, None, _noop, exc
        return ctx, restored, _noop, None

    try:
        await _engine_call(
            engine,
            "materialize_conversation_workspace",
            "MaterializeConversationWorkspace",
            ctx,
            run_id,
        )
    except Exception as exc:
        return ctx, None, _noop, RuntimeError(f"准备工作区失败：{exc}")
    token = ""
    if run_id == str(_attr(session, "run_id", "RunID", default="") or ""):
        token = str(_attr(session, "workspace_token", "WorkspaceToken", default="") or "")

    async def release() -> None:
        try:
            from .assistant_workspace_turn import track_assistant_workspace_save

            result = await _engine_call(
                engine,
                "end_conversation_workspace_use_async",
                "EndConversationWorkspaceUseAsync",
                ctx,
                run_id,
                token,
            )
            track_assistant_workspace_save(run_id, result)
        except Exception:
            return

    if token == "":
        try:
            token = str(
                await _engine_call(
                    engine,
                    "begin_conversation_workspace_use",
                    "BeginConversationWorkspaceUse",
                    run_id,
                )
                or ""
            )
        except Exception as exc:
            return ctx, None, _noop, exc
    try:
        restored = await _engine_call(
            engine,
            "prepare_conversation_workspace",
            "PrepareConversationWorkspace",
            ctx,
            run_id,
            token,
        )
    except Exception as exc:
        await gh.await_maybe(release())
        return ctx, None, _noop, exc
    try:
        from hhcortex.engine.conversation_workspace import with_conversation_workspace_token

        ctx = with_conversation_workspace_token(ctx, token, run_id)
    except Exception:
        pass
    return ctx, restored, release, None


async def invoke_main_bot_workspace(
    handler: Any,
    ctx: Any,
    session: Any,
    method: str,
    endpoint: str,
    body: Any,
    query: dict[str, str] | None = None,
) -> str:
    run_id = main_bot_workspace_run(ctx) or _session_workspace_run(session)
    path = "/api/runs/{id}/workspace"
    if endpoint:
        path += "/" + endpoint
    try:
        from hhcortex.application import Operation
        from hhcortex.mcpserver.server import ToolInput
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    op = Operation(method=method, path=path)
    tool_input = ToolInput(path={"id": run_id}, query=query or {}, body=body)
    result = await _gateway_invoke_local(handler, ctx, session, op, tool_input)
    status = int(_attr(result, "status", default=200) or 200)
    raw_body = _attr(result, "body", default=b"")
    if isinstance(raw_body, (bytes, bytearray)):
        body_text = bytes(raw_body).decode("utf-8", errors="replace")
    else:
        body_text = str(raw_body or "")
    if status < 200 or status >= 300:
        raise MainBotWorkspaceError(status, body_text)
    return _redact_result(body_text, _attr(session, "user", "User", default=None))


async def invoke_run_workspace_file(handler: Any, ctx: Any, run_id: str, rel: str) -> Any:
    try:
        from hhcortex.application import Operation
        from hhcortex.mcpserver.server import ToolInput
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    op = Operation(method="GET", path="/api/runs/{id}/workspace/file")
    tool_input = ToolInput(path={"id": run_id}, query={"path": rel})
    return await _gateway_invoke_local(handler, ctx, None, op, tool_input)


def _is_dispatch_running(session: Any) -> bool:
    method = getattr(session, "dispatch_running", None) or getattr(session, "dispatchRunning", None)
    if callable(method):
        return bool(method())
    value = getattr(session, "dispatch_running", False)
    return bool(value() if callable(value) else value)


def _lock_operation(session: Any) -> Any:
    turn = _attr(session, "workspace_turn", "workspaceTurn", default=None)
    if turn is None:
        return lambda: None
    method = getattr(turn, "lock_operation", None) or getattr(turn, "lockOperation", None)
    if callable(method):
        return method()
    return lambda: None


class AssistantWorkspaceMixin:
    """Workspace gateway helpers attached to AssistantHandlers."""

    async def may_use_workspace(self, session: Any, run: Any) -> bool:
        user = _attr(session, "user", "User", default=None)
        if _attr(run, "execution_context", "ExecutionContext", default=None) is not None:
            project_id = _attr(_attr(run, "execution_context", "ExecutionContext"), "project_id", "ProjectID", default="")
        else:
            project_id = _attr(run, "project_id", "ProjectID", default="")
        if project_id != _attr(session, "project_id", "ProjectID", default=""):
            return False
        user_id = _attr(session, "user_id", "UserID", default=0)
        if _attr(user, "id", "ID", default=0) != user_id:
            return False
        if not _run_is_personal_workspace(run):
            return True
        if not can_open_conversation_workspace(session):
            return False
        chat_session_id = _attr(session, "chat_session_id", "ChatSessionID", default="")
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        assistant = getattr(store, "assistant", None) if store is not None else None
        if assistant is None:
            return False
        conv = await gh.await_maybe(assistant.assistant_session(int(user_id), str(chat_session_id)))
        if conv is None:
            return False
        if _attr(conv, "workspace_run_id", "WorkspaceRunID", default="") != _attr(run, "id", "ID", default=""):
            return False
        return _conversation_may_bind(conv, run, str(project_id))

    async def call_main_bot_workspace(
        self, ctx: Any, session: Any, name: str, args: dict[str, Any] | None = None
    ) -> str:
        args = args or {}
        if len(main_bot_workspace_tools(session)) == 0:
            raise RuntimeError("该工具不在当前场景的允许列表中")
        if name == WORKSPACE_PLATFORM_MODE_TOOL_NAME:
            request_mode = getattr(session, "request_mode", None) or getattr(session, "requestMode", None)
            if callable(request_mode):
                request_mode("platform")
            else:
                session.pending_mode = "platform"
            return _go_json(
                {
                    "mode": "platform",
                    "handoff": True,
                    "notice": "工作区保留，准备切回平台模式。" + _ASSISTANT_HANDOFF_NOTICE,
                }
            )
        if name == WORKSPACE_OPEN_TOOL_NAME:
            if _attr(session, "runtime_mode", "RuntimeMode", default="") == "workspace":
                raise RuntimeError("切换工作区前先调用 workbench_platform_mode，等待原生进程退出后再打开工作区")
            if _is_dispatch_running(session):
                raise RuntimeError(
                    "子 Agent 运行期间不能打开或切换工作区：子 Agent 只在当前工作区里工作。"
                    "需要别的工作区时在汇报里说明，由 Main Bot 在子 Agent 结束后打开"
                )
            opener = getattr(self, "open_conversation_workspace", None) or getattr(
                self, "openConversationWorkspace", None
            )
            if opener is None:
                raise RuntimeError("workbench_workspace_open is unavailable")
            return str(await gh.await_maybe(opener(ctx, session, args)))
        release_turn = _lock_operation(session)
        try:
            run_id = _session_workspace_run(session)
            expected = main_bot_workspace_run(ctx)
            if expected and expected != run_id:
                raise RuntimeError("工作区已切换，请重新调用工具")
            if not run_id:
                raise RuntimeError("本对话还没有工作区：先调用 workbench_workspace_open 打开一个")
            store = getattr(self, "repo", None) or getattr(self, "store", None)
            run = await _lookup_run(store, run_id)
            if run is None or not await self.may_use_workspace(session, run):
                raise RuntimeError("该工具不在当前场景的允许列表中")
            try:
                from .run_workspace_edit import workspace_run_ident

                run_ident = workspace_run_ident(run)
            except Exception:
                run_ident = str(_attr(run, "id", "ID", default="") or "")
            if run_ident != str(_attr(run, "id", "ID", default="") or ""):
                raise RuntimeError("子 LOOP 共享父任务工作区，请从父任务操作")
            was_reclaimed = not _zero_time(_attr(run, "workspace_cleaned_at", "WorkspaceCleanedAt", default=None))
            restored_artifacts: list[str] = []
            lease = getattr(self, "main_bot_workspace_lease", None) or getattr(
                self, "mainBotWorkspaceLease", None
            ) or (lambda c, s, r: main_bot_workspace_lease(self, c, s, r))
            lease_result = await gh.await_maybe(lease(ctx, session, run_id))
            ctx, restored_artifacts, release, err = lease_result
            if err is not None:
                raise err
            try:
                user = _attr(session, "user", "User", default=None)
                ctx = _with_request_user(ctx, user)
                ctx = _with_main_bot_workspace(ctx, run_id)
                result = ""
                if name == "workbench_preview_service":
                    caller = getattr(self, "call_workspace_preview_service", None) or getattr(
                        self, "callWorkspacePreviewService", None
                    )
                    if callable(caller):
                        result = str(await gh.await_maybe(caller(ctx, session, run, args)))
                elif name == "workbench_workspace_tree":
                    invoke = getattr(self, "invoke_main_bot_workspace", None) or getattr(
                        self, "invokeMainBotWorkspace", None
                    ) or (
                        lambda c, s, m, e, b, q=None: invoke_main_bot_workspace(self, c, s, m, e, b, q)
                    )
                    path = args.get("path", "") if isinstance(args, dict) else ""
                    result = str(
                        await gh.await_maybe(invoke(ctx, session, "GET", "tree", None, {"path": path}))
                    )
                elif name == WORKSPACE_ATTACH_INTERNAL:
                    attach = getattr(self, "attach_workspace_file", None) or getattr(
                        self, "attachWorkspaceFile", None
                    )
                    result = str(await gh.await_maybe(attach(ctx, session, args)))
                else:
                    raise RuntimeError("unknown tool")
                payload = _try_json_object(result)
                if payload is not None and was_reclaimed:
                    payload["workspaceRestored"] = True
                    payload["workspaceNotice"] = (
                        "原工作区已回收，本次已恢复保存的文件快照。命令执行前会检查并准备当前运行环境。达到空闲时限后会再次回收。"
                    )
                if payload is not None and restored_artifacts:
                    payload["restoredArtifacts"] = restored_artifacts
                    payload["workspaceNotice"] = (
                        "当前目录已补回缺失的归档产物，已有文件未覆盖；这是产物重建，不是完整历史工作区快照恢复。"
                    )
                if payload is not None and (was_reclaimed or restored_artifacts):
                    result = _go_json(payload)
                return result
            finally:
                if callable(release):
                    await gh.await_maybe(release())
        finally:
            if callable(release_turn):
                release_turn()

    async def attach_workspace_file(self, ctx: Any, session: Any, args: dict[str, Any]) -> str:
        run_id = main_bot_workspace_run(ctx)
        if not run_id:
            run_id = _session_workspace_run(session)
        raw = args.get("path", "") if isinstance(args, dict) else ""
        if not isinstance(raw, str):
            raw = ""
        rel = raw.strip()
        rel = rel.removeprefix("file://")
        rel = rel.removeprefix("/workspace/")
        marker = f"/{run_id}/"
        if run_id and rel.startswith("/") and marker in rel:
            rel = rel[rel.rfind(marker) + len(marker) :]
        if not rel:
            raise RuntimeError("path is required")
        name = posixpath.basename(rel.replace("\\", "/"))
        ext = posixpath.splitext(name)[1].lower()
        mime_type = WORKSPACE_ATTACHMENT_TYPES.get(ext, "")
        if not mime_type:
            raise RuntimeError(
                "path 只能是文本文件（html、md、txt、log、py、csv、yaml、json、xml）；"
                "要给用户看页面效果，用 workbench_browser_screenshot 截图"
            )
        user = _attr(session, "user", "User", default=None)
        ctx = _with_request_user(ctx, user)
        invoke_raw = getattr(self, "invoke_run_workspace_file", None) or getattr(
            self, "invokeRunWorkspaceFile", None
        ) or (lambda c, r, rel: invoke_run_workspace_file(self, c, r, rel))
        result = await gh.await_maybe(invoke_raw(ctx, run_id, rel))
        status = int(_attr(result, "status", default=200) or 200)
        body = _attr(result, "body", default=b"")
        if isinstance(body, (bytes, bytearray)):
            body_text = bytes(body).decode("utf-8", errors="replace")
        else:
            body_text = str(body or "")
        if status < 200 or status >= 300:
            raise RuntimeError(_redact_result(body_text, user))
        try:
            data = json.loads(body_text)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        content = data.get("content", "") if isinstance(data, dict) else ""
        try:
            from .agent_tool_catalog import redact_authorization_values
            from .assistant_mcp import redact_assistant_secrets

            content = redact_authorization_values(redact_assistant_secrets(str(content), user))
        except Exception:
            content = str(content)
        deliverable = _role_deliverable(ctx)
        add_reply = getattr(session, "add_reply_file", None) or getattr(session, "addReplyFile", None)
        if callable(add_reply):
            await gh.await_maybe(add_reply(name, mime_type, content.encode("utf-8"), not deliverable))
        return _go_json(
            {
                "attached": name,
                "notice": "已附在本轮回复里，用户可在对话和产物栏打开；回复里提文件名即可，不要再给路径。",
            }
        )

    async def main_bot_workspace_lease(self, ctx: Any, session: Any, run_id: str) -> Any:
        return await main_bot_workspace_lease(self, ctx, session, run_id)

    async def invoke_main_bot_workspace(
        self,
        ctx: Any,
        session: Any,
        method: str,
        endpoint: str,
        body: Any,
        query: dict[str, str] | None = None,
    ) -> str:
        return await invoke_main_bot_workspace(self, ctx, session, method, endpoint, body, query)

    async def invoke_run_workspace_file(self, ctx: Any, run_id: str, rel: str) -> Any:
        return await invoke_run_workspace_file(self, ctx, run_id, rel)

    invokeMainBotWorkspace = invoke_main_bot_workspace
    invokeRunWorkspaceFile = invoke_run_workspace_file
    mainBotWorkspaceLease = main_bot_workspace_lease
    attachWorkspaceFile = attach_workspace_file
    callMainBotWorkspace = call_main_bot_workspace


async def _lookup_run(store: Any, run_id: str) -> Any:
    if store is None:
        return None
    runs = getattr(store, "runs", None)
    if runs is None:
        runs = store
    for name in ("run_state", "run", "get_run"):
        fn = getattr(runs, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(run_id))
    return None


def _zero_time(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in {"", "0001-01-01T00:00:00Z", "0001-01-01 00:00:00"}
    try:
        year = getattr(value, "year", None)
        if year == 1:
            return True
    except Exception:
        return False
    return False


def _with_main_bot_workspace(ctx: Any, run_id: str) -> Any:
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["mainBotWorkspaceRun"] = run_id
        return out
    try:
        ctx.main_bot_workspace_run = run_id
    except Exception:
        return ctx
    return ctx


def _try_json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def workspace_attachment_mime(path: str) -> str:
    name = posixpath.basename(str(path or "").replace("\\", "/"))
    return WORKSPACE_ATTACHMENT_TYPES.get(posixpath.splitext(name)[1].lower(), "")


# Kept for compatibility with the shared import set (used by future callers).
_ = re


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "WORKSPACE_ATTACHMENT_TYPES",
    "WORKSPACE_ATTACH_INTERNAL",
    "WORKSPACE_OPEN_TOOL_NAME",
    "WORKSPACE_PLATFORM_MODE_TOOL_NAME",
    "AssistantWorkspaceMixin",
    "MainBotWorkspaceError",
    "can_open_conversation_workspace",
    "invoke_main_bot_workspace",
    "invoke_run_workspace_file",
    "main_bot_workspace_lease",
    "main_bot_workspace_run",
    "main_bot_workspace_tools",
    "register_routes",
    "session_conversation_workspace",
    "session_workspace_run",
    "workspace_attachment_mime",
]