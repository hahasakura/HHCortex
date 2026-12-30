"""Assistant conversation CRUD and session helpers."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import posixpath
import shutil
import time
from typing import Any

from . import gin_helpers as gh
from .assistant_preferences import current_user, handler_repo, repo_call


def _error_message(exc: BaseException, default: str) -> str:
    message = str(exc or "").strip()
    name = type(exc).__name__
    if message and not any(word in message.lower() for word in ("not found", "error", "failed", "invalid")):
        return message
    if "NotFound" in name:
        return default
    if "TitleLocked" in name:
        return ERR_SESSION_TITLE_LOCKED
    if "ProjectChanged" in name:
        return ERR_SESSION_PROJECT_CHANGED
    return message or default

ASSISTANT_RECENT_MESSAGES = 40
ASSISTANT_REQUEST_BODY_LIMIT = 32 << 20
assistant_recent_messages = ASSISTANT_RECENT_MESSAGES

ERR_SESSION_NOT_FOUND = "对话不存在"
ERR_SESSION_TITLE_LOCKED = "共享 LOOP 会话的名字由系统维护，不能手动修改"
ERR_SESSION_PROJECT_CHANGED = "会话所属项目已变更，请刷新后重试"
ERR_EXECUTION_LOCKED = "会话已经开始执行，不能更换执行机器"
ERR_SESSION_GENERATION_RUNNING = "生成期间不能改写会话"
ERR_SESSION_DELETE_RUNNING = "请先停止生成后删除会话"
ERR_SESSION_HISTORY_PARTIAL = "会话历史尚未加载完整，请稍候再试"
ERR_SESSION_ACTIVITY_CHANGED = "会话执行记录已更新，请重新打开后保存"
ERR_SHARED_SESSION_DELETE = "共享 LOOP 会话随运行保留，不能个人删除"
ERR_SHARED_SESSION_ARCHIVE = "共享 LOOP 会话不能个人归档"


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _trim(value: Any) -> str:
    return str(value or "").strip()


def _wire(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    fn = getattr(item, "to_wire", None)
    if callable(fn):
        return dict(fn())
    return dict(gh._wire_value(item))


def _params(request: Any) -> dict[str, Any]:
    state = getattr(request, "state", None)
    values = getattr(state, "path_params", None)
    if values:
        return dict(values)
    pp = getattr(request, "path_params", None)
    if isinstance(pp, dict):
        return dict(pp)
    scope = getattr(request, "scope", {}) or {}
    return dict(scope.get("path_params", {}) or {})


async def _sub(repo: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if repo is None:
        return default
    for target in (repo, getattr(repo, "assistant", None)):
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                return await gh.await_maybe(fn(*args))
    return default


async def _store_method(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    return await repo_call(handler, names, *args, default=default)


def assistant_session_base() -> str:
    override = _trim(os.environ.get("AGENTFLOW_ASSISTANT_SESSION_DIR", ""))
    if override:
        return override
    try:
        home = os.path.expanduser("~")
    except Exception:
        home = ""
    if not home or home == "~":
        home = os.environ.get("TEMP", "/tmp")
    return os.path.join(home, ".agentflow", "assistant")


def assistant_session_root(user_id: int) -> str:
    return os.path.join(assistant_session_base(), str(int(user_id or 0)))


def assistant_conversation_base() -> str:
    override = _trim(os.environ.get("AGENTFLOW_CONVERSATION_DIR", ""))
    if override:
        return override
    return assistant_session_base()


def assistant_conversation_root(user_id: int, session_id: str) -> str:
    import hashlib

    digest = hashlib.sha256(f"{int(user_id or 0)}/{session_id}".encode()).hexdigest()
    return os.path.join(assistant_conversation_base(), "conversations", digest)


def assistant_shared_session_root(session_id: str) -> str:
    import hashlib

    digest = hashlib.sha256(str(session_id or "").encode()).hexdigest()
    return os.path.join(assistant_conversation_base(), "shared", digest)


def assistant_cli_home(user_id: int) -> str:
    return os.path.join(assistant_session_root(user_id), "home")


def assistant_cli_workspace_for_user(user_id: int) -> str:
    return os.path.join(assistant_session_root(user_id), "ws")


def ensure_assistant_session_dirs(user_id: int) -> None:
    home = assistant_cli_home(user_id)
    for directory in (home, os.path.join(home, "tmp"), assistant_cli_workspace_for_user(user_id)):
        os.makedirs(directory, mode=0o700, exist_ok=True)


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    out: list[str] = []
    while value > 0:
        value, rem = divmod(value, 36)
        out.append(digits[rem])
    return "".join(reversed(out))


def new_assistant_session_id() -> str:
    return "af" + _base36(time.time_ns())


def assistant_record_id(value: str) -> str:
    ident = posixpath.basename(_trim(value))
    if ident in ("", ".", ".."):
        return ""
    return ident


def _clone_messages(value: Any) -> list[Any]:
    return list(value or [])


def _title_wire(session: Any) -> str:
    return str(_get(session, "title", default="") or "")


def format_assistant_history_for_prompt(
    messages: list[Any] | None, max_runes: int = 0, max_message_runes: int = 0, lang: Any = "zh"
) -> str:
    """Format transcript history for prompts in English or Chinese."""
    try:
        from .assistant_resume_recovery import (
            format_assistant_history_for_prompt as _format,
        )

        if max_runes <= 0:
            max_runes = 180000
        if max_message_runes <= 0:
            max_message_runes = 12000
        return _format(list(messages or []), max_runes, max_message_runes, lang)
    except Exception:
        kept = [_wire(message) for message in messages or []]
        text = gh.go_json_marshal(kept)
        return text


async def _put_session(repo: Any, user_id: int, session: Any, accepted_request: str = "") -> None:
    fn = getattr(repo, "put_assistant_session", None)
    if callable(fn):
        try:
            await gh.await_maybe(fn(user_id, session, accepted_request))
            return
        except TypeError:
            await gh.await_maybe(fn(user_id, session))
            return
    assistant = getattr(repo, "assistant", None)
    fn = getattr(assistant, "put_assistant_session", None) if assistant is not None else None
    if callable(fn):
        try:
            await gh.await_maybe(fn(user_id, session, accepted_request))
        except TypeError:
            await gh.await_maybe(fn(user_id, session))
        return
    raise OSError("invalid store")


async def save_assistant_conversation(store: Any, user_id: int, conversation: Any) -> None:
    if store is None:
        raise OSError("invalid store")
    ident = _trim(_get(conversation, "id", default=""))
    if ident == "":
        ident = new_assistant_session_id()
        try:
            conversation.id = ident
        except Exception:
            conversation["id"] = ident
    title = _trim(_get(conversation, "title", default=""))
    if title == "":
        for message in _get(conversation, "messages", default=[]) or []:
            if _get(message, "role", default="") == "user":
                content = _trim(_get(message, "content", default=""))
                if content != "":
                    title = content
                    break
        if title == "":
            title = "新对话"
    if len(title) > 36:
        title = title[:36] + "…"
    try:
        conversation.title = title
    except Exception:
        conversation["title"] = title
    await _put_session(store, user_id, conversation)


async def load_assistant_conversation(store: Any, user_id: int, ident: str) -> Any:
    if store is None:
        raise FileNotFoundError("store missing")
    item = await _sub(store, ("assistant_session", "AssistantSession"), user_id, ident, default=None)
    if item is None:
        raise FileNotFoundError("session missing")
    return item


async def load_assistant_conversation_recent(store: Any, user_id: int, ident: str, limit: int) -> tuple[Any, int]:
    if store is None:
        raise FileNotFoundError("store missing")
    result = await _sub(store, ("assistant_session_recent", "AssistantSessionRecent"), user_id, ident, limit, default=None)
    if result is None:
        raise FileNotFoundError("session missing")
    if isinstance(result, tuple):
        item = result[0]
        total = int(result[1]) if len(result) > 1 and result[1] is not None else len(_get(item, "messages", default=[]) or [])
        if item is None:
            raise FileNotFoundError("session missing")
        return item, total
    item = result
    return item, len(_get(item, "messages", default=[]) or [])


async def list_assistant_conversations(store: Any, user_id: int) -> list[Any]:
    if store is None:
        raise OSError("invalid store")
    items = await _sub(store, ("list_assistant_sessions", "ListAssistantSessions"), user_id, default=[])
    return list(items or [])


def assistant_cli_session_name(name: str, ident: str) -> bool:
    return name == ident or name.startswith(ident + ".")


def delete_assistant_cli_session(user_id: int, ident: str) -> None:
    if ident in ("", ".", ".."):
        return
    try:
        shutil.rmtree(assistant_conversation_root(user_id, ident), ignore_errors=True)
    except OSError:
        pass
    home = assistant_cli_home(user_id)
    for root in (
        os.path.join(home, ".codebuddy", "projects"),
        os.path.join(home, ".codebuddy", "sessions"),
    ):
        if not os.path.isdir(root):
            continue
        try:
            for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
                for name in list(dirs):
                    path = os.path.join(current, name)
                    if assistant_cli_session_name(name, ident):
                        shutil.rmtree(path, ignore_errors=True)
                        dirs.remove(name)
                for name in list(files):
                    if assistant_cli_session_name(name, ident):
                        try:
                            os.remove(os.path.join(current, name))
                        except OSError:
                            pass
        except OSError:
            continue


async def delete_assistant_conversation(store: Any, user_id: int, ident: str) -> None:
    clean = assistant_record_id(ident)
    if store is None or clean == "":
        raise FileNotFoundError("session missing")
    try:
        await _sub(store, ("delete_assistant_session", "DeleteAssistantSession"), user_id, clean)
    except Exception as exc:
        delete_assistant_cli_session(user_id, clean)
        raise FileNotFoundError("session missing") from exc
    delete_assistant_cli_session(user_id, clean)
    try:
        shutil.rmtree(assistant_shared_session_root(clean), ignore_errors=True)
    except OSError:
        pass


def assistant_session_includes_user(item: Any, user_id: int) -> bool:
    participants = _get(item, "participants", default=[]) or []
    if not participants:
        return int(_get(item, "user_id", "userID", 0) or 0) == int(user_id)
    for participant in participants:
        if int(_get(participant, "id", default=0) or 0) == int(user_id):
            return True
    return False


def sanitize_assistant_session_for_viewer(session: Any, viewer_id: int) -> Any:
    if int(_get(session, "user_id", "userID", 0) or 0) == int(viewer_id):
        return session
    try:
        if isinstance(session, dict):
            out = dict(session)
            out["knowledgeRefs"] = None
            return out
        import copy

        copied = copy.copy(session)
        copied.knowledge_refs = []
        return copied
    except Exception:
        return session


def visible_assistant_conversations(
    candidates: list[Any],
    user_id: int,
    shared_ids: dict[str, bool] | set[str],
    run_projects: dict[str, str],
    allowed_projects: dict[str, bool],
) -> list[Any]:
    seen: set[str] = set()
    out: list[Any] = []
    for item in candidates or []:
        ident = _trim(_get(item, "id", default=""))
        if ident in seen:
            continue
        seen.add(ident)
        if bool(_get(item, "shared", default=False)):
            project_id = _trim(_get(item, "project_id", "projectID", ""))
            run_id = _trim(_get(item, "run_id", "runID", ""))
            if ident in shared_ids and (
                project_id == "" or run_projects.get(run_id, "") != project_id or not allowed_projects.get(project_id, False)
            ):
                continue
        elif _trim(_get(item, "run_id", "runID", "")):
            shared_root_id = "run-" + _trim(_get(item, "run_id", "runID", ""))
            if shared_root_id in shared_ids:
                continue
        elif int(_get(item, "user_id", "userID", 0) or 0) != int(user_id) and not allowed_projects.get(
            _trim(_get(item, "project_id", "projectID", "")), False
        ):
            continue
        out.append(item)
    return out


async def validate_user_knowledge_refs(handler_or_deps: Any, user_id: int, refs: list[Any] | None) -> None:
    values = list(refs or [])
    if not values:
        return
    try:
        from hhcortex.domain.knowledge_ref import validate_knowledge_refs
    except Exception:
        validate_knowledge_refs = None
    if callable(validate_knowledge_refs):
        parsed = []
        for ref in values:
            if isinstance(ref, dict):
                try:
                    from hhcortex.domain.models import KnowledgeRef

                    ref = KnowledgeRef.from_wire(ref)
                except Exception:
                    pass
            parsed.append(ref)
        result = validate_knowledge_refs(parsed)
        if isinstance(result, Exception):
            raise result
    service = None
    if handler_or_deps is not None:
        for name in ("knowledge_service", "KnowledgeService"):
            fn = getattr(handler_or_deps, name, None)
            if callable(fn):
                try:
                    service = fn()
                except Exception:
                    service = None
                if service is not None:
                    break
        if service is None:
            deps = getattr(handler_or_deps, "deps", None)
            if deps is not None:
                fn = getattr(deps, "knowledge_service", None)
                if callable(fn):
                    try:
                        service = fn()
                    except Exception:
                        service = None
    if service is None:
        return
    for ref in values:
        connector_id = _trim(_get(ref, "connector_id", "connectorId", ""))
        fn = getattr(service, "get_connector", None)
        if not callable(fn):
            continue
        try:
            conn = fn(user_id, connector_id)
        except TypeError:
            conn = fn(user_id, connector_id)
        if conn is None or not bool(_get(conn, "enabled", default=False)):
            raise ValueError(f"所选知识库连接器 {connector_id} 不存在、已停用或不属于当前用户")


async def _project_allowed(handler: Any, request: Any, project_id: str, user_id: int) -> bool:
    if project_id == "":
        return False
    from .assistant_context import _project_allowed as context_allowed

    return await context_allowed(handler, request, project_id, user_id)


async def _is_platform_admin(handler: Any, request: Any) -> bool:
    try:
        from . import auth_context as ac

        return bool(await ac.is_platform_admin(request, getattr(handler, "server", None)))
    except Exception:
        return False


def _project_allows_user(project: Any, user_id: int, platform_admin: bool) -> bool:
    if platform_admin:
        return True
    owner = int(_get(project, "owner_id", "ownerID", 0) or 0)
    if owner == int(user_id):
        return True
    members = list(_get(project, "members", default=[]) or [])
    if owner == 0 and not members:
        return True
    for member in members:
        if int(_get(member, "user_id", "userID", 0) or 0) == int(user_id):
            return True
    return False


def _apply_session_fields(conv: Any, existing: Any, body: dict[str, Any]) -> Any:
    from hhcortex.domain.models import AssistantSession

    try:
        parsed = AssistantSession.from_wire(body)
    except Exception:
        import copy

        parsed = copy.deepcopy(existing) if existing is not None else AssistantSession()
    if "messages" not in body or body.get("messages") is None:
        if _get(existing, "id", default=""):
            parsed.messages = list(_get(existing, "messages", default=[]) or [])
        else:
            parsed.messages = []
    return parsed


class AssistantSessionMixin:
    async def list_sessions(self, request: Any) -> Any:
        current = await current_user(self, request)
        if current is None:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        user_id = int(getattr(current, "id", 0) or 0)
        message_query = _trim(gh.query(request, "messageQuery"))
        if message_query and (len(message_query) < 2 or len(message_query) > 120):
            return gh.json_response({"error": "搜索消息时请输入 2 至 120 个字符"}, 400)
        repo = handler_repo(self)
        try:
            items = await list_assistant_conversations(repo, user_id)
        except Exception:
            return gh.json_response({"error": "读取对话失败"}, 500)
        try:
            shared, project_chats = await _sub(
                repo, ("list_cross_user_assistant_sessions", "ListCrossUserAssistantSessions"), user_id, default=([], [])
            )
        except Exception:
            shared, project_chats = [], []
        shared_ids: set[str] = set()
        run_ids: list[str] = []
        project_ids: list[str] = []
        seen_runs: set[str] = set()
        seen_projects: set[str] = set()

        def add_project(pid: str) -> None:
            if pid and pid not in seen_projects:
                seen_projects.add(pid)
                project_ids.append(pid)

        for item in shared or []:
            sid = _trim(_get(item, "id", default=""))
            shared_ids.add(sid)
            rid = _trim(_get(item, "run_id", "runID", ""))
            if rid and rid not in seen_runs:
                seen_runs.add(rid)
                run_ids.append(rid)
            add_project(_trim(_get(item, "project_id", "projectID", "")))
        for item in project_chats or []:
            add_project(_trim(_get(item, "project_id", "projectID", "")))
        try:
            run_projects = await _sub(repo, ("run_project_ids", "RunProjectIDs"), run_ids, default={}) or {}
        except Exception:
            return gh.json_response({"error": "读取对话失败"}, 500)
        try:
            projects = await _sub(repo, ("project_memberships", "ProjectMemberships"), project_ids, default={}) or {}
        except Exception:
            return gh.json_response({"error": "读取对话失败"}, 500)
        allowed_projects: dict[str, bool] = {}
        if projects:
            platform_admin = await _is_platform_admin(self, request)
            for pid, project in dict(projects).items():
                allowed_projects[str(pid)] = _project_allows_user(project, user_id, platform_admin)
        candidates = list(items or []) + list(shared or []) + list(project_chats or [])
        out = visible_assistant_conversations(candidates, user_id, shared_ids, dict(run_projects or {}), allowed_projects)
        try:
            from .assistant_sop_designer import assistant_sessions_for_surface

            out = assistant_sessions_for_surface(
                out,
                _trim(gh.query(request, "surface")),
                _trim(gh.query(request, "workflowId")),
                _trim(gh.query(request, "projectId")),
                user_id,
            )
        except Exception:
            pass
        ids = [_trim(_get(item, "id", default="")) for item in out]
        try:
            statuses = await _sub(
                repo, ("assistant_generation_statuses", "AssistantGenerationStatuses"), user_id, ids, default={}
            ) or {}
        except Exception:
            statuses = {}
        from .assistant_unfinished import generation_executing_here

        for item in out:
            ident = _trim(_get(item, "id", default=""))
            try:
                item.generation_status = "idle"
                item.generation_id = ""
                item.unread = False
            except Exception:
                item["generationStatus"] = "idle"
            state = statuses.get(ident)
            if state is not None:
                status = _trim(_get(state, "status", default="")) or "idle"
                stale = bool(_get(state, "stale", default=False))
                gen_id = _trim(_get(state, "id", default=""))
                if stale and generation_executing_here(gen_id):
                    status = "running"
                try:
                    item.generation_status = status
                    item.generation_id = gen_id
                    item.unread = (
                        status == "completed"
                        and _get(state, "finished_at", "finishedAt", None) is not None
                        and not bool(_get(state, "seen", default=False))
                        and assistant_session_includes_user(item, user_id)
                    )
                except Exception:
                    pass
        issue_id = _trim(getattr(getattr(request, "state", None), "assistant_issue_id", ""))
        if issue_id:
            filtered = []
            for item in out:
                linked = _trim(_get(item, "issue_id", "issueID", "")) == issue_id
                if bool(_get(item, "shared", default=False)) and _trim(_get(item, "run_id", "runID", "")):
                    run = await _sub(repo, ("run_state", "RunState"), _trim(_get(item, "run_id", "runID", "")), default=None)
                    if run is not None:
                        execution = _get(run, "execution_context", "executionContext", None)
                        linked = _trim(_get(execution, "issue_id", "issueID", "")) == issue_id if execution else False
                if linked:
                    filtered.append(item)
            out = filtered
        if message_query:
            try:
                matches = await asyncio.wait_for(
                    _sub(repo, ("match_assistant_messages", "MatchAssistantMessages"), out, message_query, default={}) or {},
                    timeout=5.0,
                )
            except (TimeoutError, Exception):
                return gh.json_response({"error": "搜索会话消息失败，请重试"}, 500)
            out = [item for item in out if (matches or {}).get(_trim(_get(item, "id", default="")))]
        out.sort(key=lambda item: _updated_key(item), reverse=True)
        out = [self.sanitize_assistant_session_for_viewer(item, user_id) for item in out]
        try:
            from .assistant_session_runs import decorate_run_sessions

            decorated = await decorate_run_sessions(self, out)
        except Exception:
            decorated = [_wire(item) for item in out]
        return gh.json_response(decorated, 200)

    async def archive_session(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        ident = _trim(_params(request).get("id", ""))
        scope = await self.conversation_scope(request, ident, "", "", user.id)
        owner_id, err = (scope[0], scope[2] if len(scope) > 2 else None)
        if err is not None:
            return gh.json_response({"error": str(err)}, 403)
        repo = handler_repo(self)
        shared = await _sub(repo, ("shared_assistant_session", "SharedAssistantSession"), ident, default=None)
        if isinstance(shared, tuple):
            shared = shared[0] if len(shared) >= 2 and shared[0] is not None and shared[1] else None
        if shared is not None:
            return gh.json_response({"error": "共享 LOOP 会话不能个人归档"}, 403)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(body, dict):
            body = {}
        archived = body.get("archived")
        if archived is None:
            return gh.json_response({"error": "请提供归档状态"}, 400)
        try:
            await _sub(repo, ("set_assistant_session_archived", "SetAssistantSessionArchived"), owner_id, ident, bool(archived))
        except Exception as exc:
            return gh.json_response({"error": _error_message(exc, "会话不存在")}, 404)
        return gh.json_response({"ok": True}, 200)

    async def rename_session(self, request: Any) -> Any:
        current = await current_user(self, request)
        if current is None:
            return gh.json_response({"error": "请先登录"}, 401)
        ident = _trim(_params(request).get("id", ""))
        repo = handler_repo(self)
        session = await _sub(repo, ("assistant_session_metadata", "AssistantSessionMetadata"), ident, default=None)
        if session is None:
            return gh.json_response({"error": ERR_SESSION_NOT_FOUND}, 404)
        user_id = int(getattr(current, "id", 0) or 0)
        shared_session = bool(_get(session, "shared", default=False))
        project_session = False
        if not shared_session:
            try:
                from hhcortex.domain.assistant import project_shared_assistant_session

                project_session = bool(project_shared_assistant_session(session))
            except Exception:
                project_session = bool(_get(session, "project_id", "projectID", "")) and bool(_get(session, "shared", default=False))
        if not shared_session and not project_session and int(_get(session, "user_id", "userID", 0) or 0) != user_id:
            return gh.json_response({"error": ERR_SESSION_NOT_FOUND}, 404)
        if not await _project_allowed(self, request, _trim(_get(session, "project_id", "projectID", "")), user_id):
            return gh.json_response({"error": "无权修改此会话"}, 403)
        if shared_session:
            return gh.json_response({"error": ERR_SESSION_TITLE_LOCKED}, 403)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        title = _trim((body or {}).get("title", "") if isinstance(body, dict) else "")
        if title == "":
            return gh.json_response({"error": "请输入会话名称"}, 400)
        if len(title) > 128:
            return gh.json_response({"error": "会话名称最多 128 个字符"}, 400)
        try:
            await _sub(
                repo,
                ("set_assistant_session_title", "SetAssistantSessionTitle"),
                int(_get(session, "user_id", "userID", 0) or 0),
                _trim(_get(session, "id", default="")) or ident,
                _trim(_get(session, "project_id", "projectID", "")),
                title,
            )
        except Exception as exc:
            name = type(exc).__name__
            if "NotFound" in name:
                return gh.json_response({"error": _error_message(exc, ERR_SESSION_NOT_FOUND)}, 404)
            if "TitleLocked" in name:
                return gh.json_response({"error": _error_message(exc, ERR_SESSION_TITLE_LOCKED)}, 403)
            if "ProjectChanged" in name:
                return gh.json_response({"error": _error_message(exc, ERR_SESSION_PROJECT_CHANGED)}, 409)
            return gh.json_response({"error": "保存会话名称失败"}, 500)
        return gh.json_response({"title": title, "titleEdited": True}, 200)

    async def mark_session_read(self, request: Any) -> Any:
        current = await current_user(self, request)
        if current is None:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        ident = _trim(_params(request).get("id", ""))
        owner_id, _shared, _read_only, err = await self.conversation_read_scope(request, ident, int(getattr(current, "id", 0) or 0))
        if err is not None:
            return gh.json_response({"error": str(err)}, 403)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        generation_id = _trim((body or {}).get("generationId", "") if isinstance(body, dict) else "")
        if generation_id == "" or len(generation_id) > 64:
            return gh.json_response({"error": "请提供回复 ID"}, 400)
        repo = handler_repo(self)
        try:
            recorded = await _sub(
                repo,
                ("mark_assistant_session_read", "MarkAssistantSessionRead"),
                int(getattr(current, "id", 0) or 0),
                owner_id,
                ident,
                generation_id,
            )
        except Exception as exc:
            if "ReplyNotFound" in type(exc).__name__:
                return gh.json_response({"error": _error_message(exc, "回复不存在")}, 404)
            return gh.json_response({"error": "记录已读失败"}, 500)
        return gh.json_response({"ok": True, "recorded": bool(recorded)}, 200)

    async def session(self, request: Any) -> Any:
        current = await current_user(self, request)
        if current is None:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        ident = _trim(_params(request).get("id", ""))
        method = str(getattr(request, "method", "GET") or "GET").upper()
        if method == "GET":
            owner_id, shared, read_only, err = await self.conversation_read_scope(
                request, ident, int(getattr(current, "id", 0) or 0)
            )
        else:
            scope = await self.conversation_scope(request, ident, "", "", int(getattr(current, "id", 0) or 0))
            owner_id, shared, err = (scope[0], bool(scope[1]) if len(scope) > 1 else False, scope[2] if len(scope) > 2 else None)
            read_only = False
        if err is not None:
            return gh.json_response({"error": str(err)}, 403)
        if method == "GET":
            return await self._get_session(request, owner_id, ident, shared, read_only, current)
        if method == "PUT":
            return await self._put_session(request, owner_id, ident, shared, current)
        if method == "DELETE":
            return await self._delete_session(request, owner_id, ident, shared, current)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def _get_session(
        self, request: Any, owner_id: int, ident: str, shared: bool, read_only: bool, current: Any
    ) -> Any:
        repo = handler_repo(self)
        mode = _trim(gh.query(request, "view"))
        if mode == "activity":
            fn = getattr(self, "session_activity", None)
            if callable(fn):
                return await gh.await_maybe(fn(request, owner_id, ident))
            from .assistant_activity_view import session_activity

            return await session_activity(self, request, owner_id, ident)
        recent = mode == "recent"
        partial = False
        offset = 0
        if mode == "title":
            session_meta = await _sub(repo, ("assistant_session_metadata", "AssistantSessionMetadata"), ident, default=None)
            if session_meta is None or int(_get(session_meta, "user_id", "userID", 0) or 0) != int(owner_id):
                return gh.json_response({"error": ERR_SESSION_NOT_FOUND}, 404)
            try:
                from .assistant_session_runs import decorate_run_session_view

                header = await decorate_run_session_view(self, session_meta)
            except Exception:
                header = _wire(session_meta)
            return gh.json_response(
                {
                    "id": header.get("id", ""),
                    "title": header.get("title", ""),
                    "displayTitle": header.get("displayTitle", header.get("title", "")),
                    "titleEdited": bool(header.get("titleEdited", False)),
                    "titleGenerated": bool(header.get("titleGenerated", False)),
                },
                200,
            )
        try:
            if recent:
                item, total = await load_assistant_conversation_recent(repo, owner_id, ident, ASSISTANT_RECENT_MESSAGES)
            else:
                item = await load_assistant_conversation(repo, owner_id, ident)
                total = len(_get(item, "messages", default=[]) or [])
        except Exception:
            return gh.json_response({"error": ERR_SESSION_NOT_FOUND}, 404)
        messages = list(_get(item, "messages", default=[]) or [])
        partial = recent and total > len(messages)
        if partial:
            offset = total - len(messages)
        if not partial and not bool(_get(item, "shared", default=False)) and not read_only:
            materialize = getattr(self, "materialize_workspace_images", None)
            if callable(materialize):
                try:
                    gen, ok = await self.read_generation(owner_id, ident)
                    running = bool(ok and gen is not None and _get(gen, "status", default="") == "running")
                    changed = await gh.await_maybe(
                        materialize(owner_id, item, lambda: not running)
                    )
                    if changed:
                        saved = await _sub(
                            repo,
                            ("set_assistant_session_media", "SetAssistantSessionMedia"),
                            owner_id,
                            ident,
                            _get(item, "updated_at", "updatedAt", None),
                            list(_get(item, "messages", default=[]) or []),
                        )
                        if not saved:
                            q = getattr(self, "queue_conversation_attachments", None)
                            if callable(q):
                                await gh.await_maybe(q(item))
                        item = await load_assistant_conversation(repo, owner_id, ident)
                except Exception:
                    pass
        if recent or mode == "transcript":
            try:
                from .assistant_activity_view import preview_assistant_activity

                for message in _get(item, "messages", default=[]) or []:
                    preview_assistant_activity(message)
            except Exception:
                pass
        try:
            from .assistant_fork import fork_executor

            item.executor = await fork_executor(self, request, item, int(getattr(current, "id", 0) or 0))
        except Exception:
            pass
        item = self.sanitize_assistant_session_for_viewer(item, int(getattr(current, "id", 0) or 0))
        if read_only:
            payload = _wire(item)
            payload["readOnly"] = True
            project = await _sub(repo, ("project", "Project"), _trim(_get(item, "project_id", "projectID", "")), default=None)
            if project is not None and _trim(_get(project, "name", default="")):
                payload["projectName"] = _trim(_get(project, "name", default=""))
            if partial:
                payload["messagesPartial"] = True
            if offset:
                payload["messagesOffset"] = offset
            return gh.json_response(payload, 200)
        if shared:
            run_id = _trim(_get(item, "run_id", "runID", ""))
            if run_id:
                run = await _sub(repo, ("run_state", "RunState"), run_id, default=None)
                if run is not None:
                    execution = _get(run, "execution_context", "executionContext", None)
                    try:
                        item.issue_id = _trim(_get(execution, "issue_id", "issueID", "")) if execution else ""
                    except Exception:
                        pass
        try:
            from .assistant_session_runs import decorate_run_session_view

            view = await decorate_run_session_view(self, item)
        except Exception:
            view = _wire(item)
        if partial:
            view["messagesPartial"] = True
        if offset:
            view["messagesOffset"] = offset
        issue_id = _trim(_get(item, "issue_id", "issueID", ""))
        if issue_id and _trim(_get(item, "run_id", "runID", "")) == "" and not bool(_get(item, "shared", default=False)):
            available = await self.workbench_issue(_trim(_get(item, "project_id", "projectID", "")), issue_id) is not None
            if not available:
                view["issueUnavailable"] = True
        return gh.json_response(view, 200)

    async def _put_session(self, request: Any, owner_id: int, ident: str, shared: bool, current: Any) -> Any:
        repo = handler_repo(self)
        try:
            job, ok = await self.read_generation(owner_id, ident)
        except Exception:
            job, ok = None, False
        if ok and job is not None and _get(job, "status", default="") == "running":
            return gh.json_response({"error": ERR_SESSION_GENERATION_RUNNING}, 409)
        existing: Any = None
        try:
            existing = await load_assistant_conversation(repo, owner_id, ident)
        except Exception:
            from hhcortex.domain.models import AssistantSession

            existing = AssistantSession()
        try:
            body = await gh.decode_limit(request, limit=ASSISTANT_REQUEST_BODY_LIMIT)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(body, dict):
            body = {}
        approval_uid = int(body.get("approvalUserId", 0) or 0)
        if approval_uid != 0 and approval_uid != int(getattr(current, "id", 0) or 0):
            return gh.json_response({"error": "登录账号已变更，请刷新页面后重试"}, 409)
        if bool(body.get("messagesPartial", False)):
            return gh.json_response({"error": ERR_SESSION_HISTORY_PARTIAL}, 409)
        conv = _apply_session_fields(body, existing, body)
        try:
            from .assistant_activity_view import restore_assistant_activities

            if not restore_assistant_activities(conv.messages, _get(existing, "messages", default=[]) or []):
                return gh.json_response({"error": ERR_SESSION_ACTIVITY_CHANGED}, 409)
        except Exception:
            pass
        if _get(conv, "project_id", "projectID", "") == "":
            conv.project_id = _get(existing, "project_id", "projectID", "")
        existing_id = _trim(_get(existing, "id", default=""))
        if existing_id:
            conv.knowledge_refs = list(_get(existing, "knowledge_refs", "knowledgeRefs", []) or [])
        else:
            try:
                await validate_user_knowledge_refs(self, int(getattr(current, "id", 0) or 0), list(conv.knowledge_refs or []))
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        conv.knowledge_restricted = bool(_get(existing, "knowledge_restricted", "knowledgeRestricted", False)) or bool(
            conv.knowledge_refs
        )
        conv.runtime_mode = _trim(_get(existing, "runtime_mode", "runtimeMode", ""))
        existing_locked = bool(_get(existing, "execution_target_locked", "executionTargetLocked", False))
        conv.execution_target_locked = existing_locked
        existing_target = _get(existing, "execution_target", "executionTarget", None)
        if existing_id and existing_locked:
            requested_target = _get(conv, "execution_target", "executionTarget", None)
            if requested_target is not None and requested_target != existing_target:
                return gh.json_response({"error": ERR_EXECUTION_LOCKED}, 409)
            conv.execution_target = existing_target
        else:
            try:
                from .assistant_execution import draft_execution_target

                conv.execution_target = await self.new_execution_target(
                    int(getattr(current, "id", 0) or 0),
                    _trim(conv.project_id),
                    draft_execution_target(existing, _get(conv, "execution_target", "executionTarget", None)),
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        conv.source = _get(existing, "source", default="")
        conv.task_id = _get(existing, "task_id", "taskID", "")
        conv.workspace_run_id = _get(existing, "workspace_run_id", "workspaceRunID", "")
        if existing_id:
            conv.sandbox_profile_id = _get(existing, "sandbox_profile_id", "sandboxProfileID", "")
        elif _trim(_get(conv, "sandbox_profile_id", "sandboxProfileID", "")):
            try:
                profile = await _sub(
                    repo,
                    ("conversation_sandbox", "ConversationSandbox"),
                    _trim(conv.project_id),
                    _trim(_get(conv, "sandbox_profile_id", "sandboxProfileID", "")),
                )
                conv.sandbox_profile_id = _trim(_get(profile, "id", default=""))
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        conv.effort = _get(existing, "effort", default="")
        if "effort" in body and body.get("effort") is not None:
            conv.effort = str(body.get("effort") or "")
        if existing_id:
            conv.title_edited = False
        existing_title = _trim(_get(existing, "title", default=""))
        if existing_id and conv.title and conv.title != existing_title:
            try:
                from .assistant_title import assistant_prompt_title_matches

                matches = assistant_prompt_title_matches(existing, conv.title)
            except Exception:
                matches = False
            if bool(_get(existing, "title_generated", "titleGenerated", False)) and matches:
                conv.title = existing_title
                conv.title_generated = True
            else:
                conv.title_edited = True
        conv.id = assistant_record_id(ident)
        conv.shared = bool(_get(existing, "shared", default=False))
        user_id = int(getattr(current, "id", 0) or 0)
        if not conv.shared and _trim(conv.project_id):
            if not await _project_allowed(self, request, _trim(conv.project_id), user_id):
                return gh.json_response({"error": "无权绑定此项目"}, 403)
            existing_project = _trim(_get(existing, "project_id", "projectID", ""))
            if existing_id and existing_project and existing_project != _trim(conv.project_id):
                return gh.json_response({"error": "会话已绑定其他项目，请新建会话或创建分支"}, 409)
        if shared:
            try:
                from .assistant_shared import shared_receipt_update

                shared_receipt_update(existing, conv, user_id, _trim(getattr(current, "login_name", "")))
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 409)
            conv.run_id = _get(existing, "run_id", "runID", "")
            conv.project_id = _get(existing, "project_id", "projectID", "")
            if bool(_get(existing, "shared", default=False)):
                conv.title = existing_title
            conv.updated_at = None
        conv.updated_at = None
        if not conv.title:
            conv.title = existing_title
        if not conv.run_id:
            conv.run_id = _get(existing, "run_id", "runID", "")
        if existing_id:
            conv.project_credential_ids = list(_get(existing, "project_credential_ids", "projectCredentialIDs", []) or [])
        elif conv.project_credential_ids:
            try:
                from .assistant_project_credentials import validate_session_project_credentials

                ok, msg, status = await validate_session_project_credentials(self, request, conv, user_id)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 403)
            if not ok:
                return gh.json_response({"error": msg or "无权使用项目凭据"}, status or 403)
        try:
            from .assistant_fork import fork_executor

            old_executor = await fork_executor(self, request, existing, user_id)
        except Exception:
            old_executor = ""
        if not conv.executor:
            conv.executor = old_executor
        if existing_id:
            conv.issue_id = _get(existing, "issue_id", "issueID", "")
        else:
            try:
                issue_err = await self.validate_session_issue(request, _trim(conv.project_id), _trim(conv.issue_id), user_id)
            except Exception as exc:
                issue_err = str(exc)
            if issue_err:
                return gh.json_response({"error": issue_err}, 403)
        existing_messages = list(_get(existing, "messages", default=[]) or [])
        for i, message in enumerate(conv.messages or []):
            if i < len(existing_messages):
                message.author_id = int(_get(existing_messages[i], "author_id", "authorID", 0) or 0)
                message.author_name = _trim(_get(existing_messages[i], "author_name", "authorName", ""))
            elif _get(message, "role", default="") == "user":
                message.author_id = user_id
                message.author_name = _trim(getattr(current, "login_name", ""))
        if not conv.model:
            conv.model = _get(existing, "model", default="")
        try:
            from .assistant_fork import assistant_model_engine, assistant_request_model

            model = assistant_request_model(conv.executor, conv.model)
            engine, model_id = assistant_model_engine(model)
            old_model = assistant_request_model(old_executor, _get(existing, "model", default=""))
            old_engine, old_model_id = assistant_model_engine(old_model)
            effort_changed = conv.effort != _get(existing, "effort", default="")
        except Exception:
            engine, model_id, old_engine, old_model_id, effort_changed, model = "", "", "", "", False, ""
        if engine != old_engine or model_id != old_model_id or effort_changed:
            editor = await _sub(repo, ("user", "User"), user_id, default=None)
            if engine == "codebuddy":
                try:
                    chat_user = getattr(self, "assistant_chat_user", None)
                    if callable(chat_user):
                        editor = chat_user(editor)[0]
                except Exception:
                    pass
            try:
                runner = await self.assistant_login_runner(user_id, conv.execution_target, engine)
                await self.resolve_assistant_turn_model(request, editor, model, conv.effort, runner)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        try:
            if shared:
                await _sub(
                    repo,
                    ("put_shared_assistant_receipt", "PutSharedAssistantReceipt"),
                    owner_id,
                    conv,
                    existing,
                )
            else:
                await save_assistant_conversation(repo, owner_id, conv)
        except Exception as exc:
            name = type(exc).__name__
            if "ExecutionLocked" in name or "PersonalWorkspaceProject" in name:
                return gh.json_response({"error": _error_message(exc, ERR_EXECUTION_LOCKED)}, 409)
            return gh.json_response({"error": "保存对话失败"}, 500)
        try:
            stored = await load_assistant_conversation(repo, owner_id, conv.id)
        except Exception:
            return gh.json_response({"error": "保存对话失败"}, 500)
        try:
            payload = self.sanitize_assistant_session_for_viewer(stored, user_id)
            return gh.json_response(payload, 200)
        except Exception:
            return gh.json_response(_wire(stored), 200)

    async def _delete_session(self, request: Any, owner_id: int, ident: str, shared: bool, current: Any) -> Any:
        repo = handler_repo(self)
        if shared:
            project = await _sub(repo, ("project_assistant_session", "ProjectAssistantSession"), ident, default=None)
            if project is None:
                return gh.json_response({"error": ERR_SHARED_SESSION_DELETE}, 403)
        try:
            job, ok = await self.read_generation(owner_id, ident)
        except Exception:
            job, ok = None, False
        if ok and job is not None and _get(job, "status", default="") == "running":
            return gh.json_response({"error": ERR_SESSION_DELETE_RUNNING}, 409)
        try:
            delete = getattr(self, "delete_conversation", None)
            if callable(delete):
                await gh.await_maybe(delete(owner_id, ident))
            else:
                await delete_assistant_conversation(repo, owner_id, ident)
        except Exception:
            return gh.json_response({"error": ERR_SESSION_NOT_FOUND}, 404)
        return gh.json_response({"ok": True}, 200)

    async def session_knowledge(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        ident = _trim(_params(request).get("id", ""))
        scope = await self.conversation_scope(request, ident, "", "", int(getattr(user, "id", 0) or 0))
        owner_id, err = (scope[0], scope[2] if len(scope) > 2 else None)
        if err is not None:
            return gh.json_response({"error": str(err)}, 403)
        repo = handler_repo(self)
        session = await _sub(repo, ("assistant_session", "AssistantSession"), owner_id, ident, default=None)
        if session is None or _trim(_get(session, "run_id", "runID", "")):
            return gh.json_response({"error": "请选择普通对话"}, 400)
        if int(owner_id) != int(getattr(user, "id", 0) or 0):
            return gh.json_response({"error": "仅会话创建者可修改个人知识库引用"}, 403)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(body, dict) or "knowledgeRefs" not in body or body.get("knowledgeRefs") is None:
            return gh.json_response({"error": "缺少知识库引用列表"}, 400)
        refs = body.get("knowledgeRefs")
        if not isinstance(refs, list):
            return gh.json_response({"error": "缺少知识库引用列表"}, 400)
        try:
            await validate_user_knowledge_refs(self, int(getattr(user, "id", 0) or 0), refs)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        try:
            await _sub(
                repo,
                ("set_assistant_session_knowledge", "SetAssistantSessionKnowledge"),
                owner_id,
                ident,
                refs,
            )
        except Exception as exc:
            return gh.respond(exc)
        saved = await _sub(repo, ("assistant_session", "AssistantSession"), owner_id, ident, default=None)
        return gh.json_response(saved if saved is not None else session, 200)

    async def validate_user_knowledge_refs(self, user_id: int, refs: list[Any] | None) -> None:
        await validate_user_knowledge_refs(self, user_id, refs)

    listSessions = list_sessions
    archiveSession = archive_session
    renameSession = rename_session
    markSessionRead = mark_session_read
    sessionKnowledge = session_knowledge


def _updated_key(item: Any) -> float:
    value = _get(item, "updated_at", "updatedAt", None)
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC).timestamp()
        return value.timestamp()
    if isinstance(value, str) and value:
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.timestamp()
        except ValueError:
            return 0.0
    return 0.0


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            from .assistant import AssistantHandlers

            handler = AssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantSessionMixin):
    def __init__(self, server: Any = None) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None) if server is not None else None
        self.store = self.repo
        self.engine = getattr(server, "engine", None) if server is not None else None


def register_routes(server: Any) -> None:
    proxy = lambda method: _RouteProxy(server, method)
    server.add_route("GET", "/api/assistant/sessions", proxy("list_sessions"))
    server.add_route("POST", "/api/assistant/sessions/:id/archive", proxy("archive_session"))
    server.add_route("POST", "/api/assistant/sessions/:id/read", proxy("mark_session_read"))
    server.add_route("GET", "/api/assistant/sessions/:id", proxy("session"))
    server.add_route("PUT", "/api/assistant/sessions/:id", proxy("session"))
    server.add_route("DELETE", "/api/assistant/sessions/:id", proxy("session"))
    server.add_route("PUT", "/api/assistant/sessions/:id/knowledge", proxy("session_knowledge"))
    server.add_route("PUT", "/api/assistant/sessions/:id/title", proxy("rename_session"))


__all__ = [
    "ASSISTANT_RECENT_MESSAGES",
    "AssistantSessionMixin",
    "assistant_cli_home",
    "assistant_cli_session_name",
    "assistant_cli_workspace_for_user",
    "assistant_conversation_base",
    "assistant_conversation_root",
    "assistant_recent_messages",
    "assistant_record_id",
    "assistant_session_base",
    "assistant_session_includes_user",
    "assistant_session_root",
    "delete_assistant_cli_session",
    "delete_assistant_conversation",
    "ensure_assistant_session_dirs",
    "format_assistant_history_for_prompt",
    "list_assistant_conversations",
    "load_assistant_conversation",
    "load_assistant_conversation_recent",
    "new_assistant_session_id",
    "register_routes",
    "sanitize_assistant_session_for_viewer",
    "save_assistant_conversation",
    "validate_user_knowledge_refs",
    "visible_assistant_conversations",
]