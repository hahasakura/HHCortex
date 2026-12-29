"""Assistant session fork and edit routes."""

from __future__ import annotations

import copy
import json
import os
import secrets
from datetime import UTC, datetime
from typing import Any

from . import gin_helpers as gh

FORK_BODY_LIMIT = 128 << 10
FORK_CONTENT_LIMIT = 64 << 10
WORKBENCH_ATTACHMENT_LIMIT = 10 << 20
SHARED_BRANCH_PREFIX = "sop-branch-"


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _get(obj: Any, *names: str, default: Any = None) -> Any:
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


def _truncate_runes(text: str, maximum: int) -> str:
    return text if len(text) <= maximum else text[:maximum]


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _parse_instant(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        dt = raw
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, tail = text.split(".", 1)
        digits = ""
        rest = ""
        for i, ch in enumerate(tail):
            if ch.isdigit():
                digits += ch
            else:
                rest = tail[i:]
                break
        text = head + ("." + digits[:6] if digits else "") + rest
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _same_instant(a: Any, b: Any) -> bool:
    left = _parse_instant(a)
    right = _parse_instant(b)
    if left is None or right is None:
        return left is None and right is None
    return left == right


def _is_zero_time(value: Any) -> bool:
    if value is None:
        return True
    parsed = _parse_instant(value)
    if parsed is None:
        return True
    return parsed.year <= 1


async def _repo_call(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    from .assistant_preferences import repo_call

    return await repo_call(handler, names, *args, default=default)


async def _load_session(handler: Any, owner_id: int, session_id: str) -> Any:
    value = await _repo_call(handler, ("assistant_session", "AssistantSession"), owner_id, session_id)
    if isinstance(value, tuple):
        return value[0] if value else None
    return value


async def _shared_session(handler: Any, session_id: str) -> Any:
    value = await _repo_call(
        handler, ("shared_assistant_session", "SharedAssistantSession"), session_id
    )
    if isinstance(value, tuple):
        return value[0] if value and value[1] else None
    return value


async def _project_session(handler: Any, session_id: str) -> Any:
    value = await _repo_call(
        handler, ("project_assistant_session", "ProjectAssistantSession"), session_id
    )
    if isinstance(value, tuple):
        return value[0] if value else None
    return value


async def _conversation_scope(
    handler: Any, request: Any, session_id: str, user_id: int
) -> tuple[int, bool]:
    from .assistant_preferences import _project_allowed

    shared = await _shared_session(handler, session_id)
    if shared is not None:
        run_id = str(_get(shared, "run_id", "RunID", default="") or "")
        run = await _repo_call(handler, ("run_state", "RunState"), run_id)
        run_project = ""
        execution = _get(run, "execution_context", "ExecutionContext", default=None)
        if execution is not None:
            run_project = str(_get(execution, "project_id", "ProjectID", default="") or "")
        project_id = str(_get(shared, "project_id", "ProjectID", default="") or "")
        if (
            project_id == ""
            or run is None
            or run_project != project_id
            or not await _project_allowed(handler, request, project_id, user_id)
        ):
            raise PermissionError("无权访问共享 LOOP 会话")
        return int(_get(shared, "user_id", "UserID", default=0) or 0), True
    project_session = await _project_session(handler, session_id)
    if project_session is not None:
        project_id = str(_get(project_session, "project_id", "ProjectID", default="") or "")
        if not await _project_allowed(handler, request, project_id, user_id):
            raise PermissionError(
                "你不是该项目的成员，只能查看这个会话；加入项目后才能继续聊"
            )
        return int(_get(project_session, "user_id", "UserID", default=0) or 0), True
    return int(user_id), False


async def _conversation_read_scope(
    handler: Any, request: Any, session_id: str, user_id: int
) -> tuple[int, bool, bool]:
    try:
        owner, shared = await _conversation_scope(handler, request, session_id, user_id)
    except PermissionError:
        project_session = await _project_session(handler, session_id)
        if project_session is not None:
            refs = _get(project_session, "knowledge_refs", "KnowledgeRefs", default=[]) or []
            restricted = bool(
                _get(project_session, "knowledge_restricted", "KnowledgeRestricted", default=False)
            )
            if len(refs) == 0 and not restricted:
                return int(_get(project_session, "user_id", "UserID", default=0) or 0), True, True
        raise
    return owner, shared, False


def _ensure_engine_helpers() -> tuple[Any, Any]:
    try:
        from .feature_model import assistant_model_engine, assistant_model_has_engine_prefix

        return assistant_model_engine, assistant_model_has_engine_prefix
    except Exception:
        pass
    try:
        from hhcortex.runtime import assistant_models as runtime_models

        return (
            runtime_models.assistant_model_engine,
            runtime_models.assistant_model_has_engine_prefix,
        )
    except Exception:
        pass

    def fallback_engine(model_id: str) -> tuple[str, str]:
        text = (model_id or "").strip()
        if ":" in text:
            head, rest = text.split(":", 1)
            return head.strip(), rest.strip()
        return "codebuddy", text

    def fallback_has_prefix(model_id: str) -> bool:
        text = (model_id or "").strip()
        return ":" in text and bool(text.split(":", 1)[1].strip())

    return fallback_engine, fallback_has_prefix


def assistant_model_engine(model_id: str) -> tuple[str, str]:
    engine, _ = _ensure_engine_helpers()
    return engine(model_id)


def assistant_model_has_engine_prefix(model_id: str) -> bool:
    _, has_prefix = _ensure_engine_helpers()
    return bool(has_prefix(model_id))


def _assistant_legacy_executor(executor: str) -> str:
    value = (executor or "").strip().lower()
    if value in ("codex",):
        return "codex"
    if value in ("claude", "claude-code"):
        return "claude"
    if value in ("", "codebuddy"):
        return ""
    return value


def assistant_conversation_engine(messages: list[Any], legacy_executor: str = "") -> str:
    legacy = _assistant_legacy_executor(legacy_executor)
    for message in reversed(list(messages or [])):
        if _get(message, "role", "Role", default="") != "assistant":
            continue
        if str(_get(message, "speaker_agent_id", "SpeakerAgentID", default="") or "") != "":
            continue
        model = str(_get(message, "model", "Model", default="") or "").strip()
        if model == "":
            continue
        if assistant_model_has_engine_prefix(model):
            return assistant_model_engine(model)[0]
        if legacy != "" and legacy != "codebuddy":
            return legacy
        return assistant_model_engine(model)[0]
    return ""


def assistant_request_model(executor: str, model: str) -> str:
    value = (model or "").strip()
    if assistant_model_has_engine_prefix(value):
        return value
    head = _assistant_legacy_executor(executor)
    if head == "codex":
        return "codex:" + value
    if head == "claude":
        return "claude:" + value
    raw = (executor or "").strip()
    if raw != "":
        return raw + ":" + value
    return value


def new_session_id() -> str:
    try:
        from .assistant_diagnostic_environment import new_assistant_session_id

        return new_assistant_session_id()
    except Exception:
        pass
    base = "0123456789abcdefghijklmnopqrstuvwxyz"
    count = int(datetime.now(UTC).timestamp() * 1_000_000_000)
    digits = ""
    if count == 0:
        digits = "0"
    while count > 0:
        count, rem = divmod(count, 36)
        digits = base[rem] + digits
    return "af" + digits


def sanitize_session_for_viewer(session: Any, viewer_id: int) -> Any:
    try:
        from .assistant_proposals import sanitize_session_for_viewer as sibling

        return sibling(session, viewer_id)
    except Exception:
        owner = int(_get(session, "user_id", "UserID", default=0) or 0)
        cloned = session if owner == viewer_id else copy.deepcopy(session)
        to_wire = getattr(cloned, "to_wire", None)
        if callable(to_wire):
            return to_wire()
        if isinstance(cloned, dict):
            return dict(cloned)
        return {}


def matches_fork_history(fork: Any, parent: Any) -> bool:
    parent_model = str(_get(parent, "model", "Model", default="") or "")
    fork_model = str(_get(fork, "model", "Model", default="") or "")
    fork_created = _get(fork, "created_at", "CreatedAt", "createdAt", default=None)
    parent_updated = _get(parent, "updated_at", "UpdatedAt", "updatedAt", default=None)
    if parent_model == fork_model and not _is_zero_time(fork_created):
        updated_at = _parse_instant(parent_updated)
        created_at = _parse_instant(fork_created)
        if updated_at is not None and created_at is not None and updated_at <= created_at:
            return True
    fork_messages = list(_get(fork, "messages", "Messages", default=[]) or [])
    parent_messages = list(_get(parent, "messages", "Messages", default=[]) or [])
    fork_index = int(_get(fork, "fork_message_index", "ForkMessageIndex", default=0) or 0)
    start = min(fork_index, len(fork_messages)) - 1
    for i in range(start, -1, -1):
        message = fork_messages[i]
        if _get(message, "role", "Role", default="") != "assistant":
            continue
        if str(_get(message, "speaker_agent_id", "SpeakerAgentID", default="") or "") != "":
            continue
        model = str(_get(message, "model", "Model", default="") or "")
        if model == "":
            continue
        if i >= len(parent_messages):
            return False
        other = parent_messages[i]
        if _get(other, "role", "Role", default="") != _get(message, "role", "Role", default=""):
            return False
        if str(_get(other, "speaker_agent_id", "SpeakerAgentID", default="") or "") != "":
            return False
        if str(_get(other, "model", "Model", default="") or "") != model:
            return False
        generation = str(_get(message, "generation_id", "GenerationID", default="") or "")
        if generation != "":
            return generation == str(_get(other, "generation_id", "GenerationID", default="") or "")
        message_created = _get(message, "created_at", "CreatedAt", "createdAt", default=None)
        other_created = _get(other, "created_at", "CreatedAt", "createdAt", default=None)
        if _is_zero_time(message_created):
            return False
        return _same_instant(message_created, other_created)
    return False


async def fork_executor(handler: Any, request: Any, session: Any, user_id: int) -> str:
    executor = str(_get(session, "executor", "Executor", default="") or "")
    if executor != "":
        return executor
    parent_id = str(_get(session, "parent_session_id", "ParentSessionID", "parentSessionId", default="") or "")
    if parent_id == "":
        return executor
    model = str(_get(session, "model", "Model", default="") or "")
    if assistant_model_has_engine_prefix(model):
        return assistant_model_engine(model)[0]
    session_id = str(_get(session, "id", "ID", default="") or "")
    root_id = str(_get(session, "root_session_id", "RootSessionID", "rootSessionId", default="") or "")
    for ident in (parent_id, root_id):
        if ident == "" or ident == session_id:
            continue
        try:
            owner, _, _ = await _conversation_read_scope(handler, request, ident, user_id)
        except PermissionError:
            continue
        parent = await _load_session(handler, owner, ident)
        if parent is None:
            continue
        if str(_get(parent, "project_id", "ProjectID", default="") or "") != str(
            _get(session, "project_id", "ProjectID", default="") or ""
        ):
            continue
        if str(_get(parent, "run_id", "RunID", default="") or "") != str(
            _get(session, "run_id", "RunID", default="") or ""
        ):
            continue
        if bool(_get(parent, "shared", "Shared", default=False)) != bool(
            _get(session, "shared", "Shared", default=False)
        ):
            continue
        if not matches_fork_history(session, parent):
            continue
        parent_executor = str(_get(parent, "executor", "Executor", default="") or "")
        if parent_executor != "":
            return parent_executor
        parent_model = str(_get(parent, "model", "Model", default="") or "")
        if assistant_model_has_engine_prefix(parent_model):
            return assistant_model_engine(parent_model)[0]
    return ""


def workbench_attachment_dir(user_id: int) -> str:
    try:
        from .assistant_workbench import workbench_attachment_dir as sibling

        return sibling(user_id)
    except Exception:
        from .assistant_attachment_sweep import assistant_session_root

        return os.path.join(assistant_session_root(user_id), "attachments")


def copy_fork_attachment(
    from_user: int, to_user: int, attachment_id: str, project: str
) -> Any:
    from hhcortex.domain import models

    try:
        from .assistant_workbench import open_workbench_attachment
    except Exception as exc:
        raise FileNotFoundError(attachment_id) from exc
    record, file_obj, error = open_workbench_attachment(from_user, attachment_id)
    if error is not None or file_obj is None:
        raise error or FileNotFoundError(attachment_id)
    try:
        if str(_get(record, "project_id", "ProjectID", default="") or "") != project:
            raise FileNotFoundError(attachment_id)
        data = file_obj.read(WORKBENCH_ATTACHMENT_LIMIT + 1)
    finally:
        close = getattr(file_obj, "close", None)
        if callable(close):
            close()
    if not isinstance(data, (bytes, bytearray)) or len(data) > WORKBENCH_ATTACHMENT_LIMIT:
        raise ValueError("attachment too large")
    new_id = secrets.token_hex(16)
    directory = workbench_attachment_dir(to_user)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with open(os.path.join(directory, new_id + ".bin"), "wb") as handle:
        handle.write(bytes(data))
    raw = _dumps(_record_json(record, new_id)).encode("utf-8")
    with open(os.path.join(directory, new_id + ".json"), "wb") as handle:
        handle.write(raw)
    return models.AssistantAttachment(
        id=new_id,
        name=str(_get(record, "name", "Name", default="") or ""),
        mime_type=str(_get(record, "mime_type", "MimeType", "mimeType", default="") or ""),
        size=len(data),
    )


def _record_json(record: Any, new_id: str) -> dict[str, Any]:
    return {
        "id": new_id,
        "name": str(_get(record, "name", "Name", default="") or ""),
        "mimeType": str(_get(record, "mime_type", "MimeType", "mimeType", default="") or ""),
        "size": int(_get(record, "size", "Size", default=0) or 0),
        "projectId": str(_get(record, "project_id", "ProjectID", "projectId", default="") or ""),
    }


def _attachment_wire(attachment: Any) -> dict[str, Any]:
    if isinstance(attachment, dict):
        return dict(attachment)
    to_wire = getattr(attachment, "to_wire", None)
    if callable(to_wire):
        return dict(to_wire())
    return {
        "id": _get(attachment, "id", "ID", default=""),
        "name": _get(attachment, "name", "Name", default=""),
        "mimeType": _get(attachment, "mime_type", "MimeType", "mimeType", default=""),
        "size": _get(attachment, "size", "Size", default=0),
    }


def _session_wire(session: Any) -> Any:
    if session is None:
        return None
    to_wire = getattr(session, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if isinstance(session, dict):
        return dict(session)
    return session


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method
        self._fallback: Any = None

    def _handler(self) -> Any:
        handlers = getattr(self.server, "handlers", None) or {}
        shared = getattr(self.server, "assistant", None) or handlers.get("assistant")
        if shared is not None and callable(getattr(shared, self.method, None)):
            return shared
        try:
            from .assistant import AssistantHandlers

            handler = AssistantHandlers(self.server)
            if callable(getattr(handler, self.method, None)):
                self._fallback = handler
                return handler
        except Exception:
            pass
        if self._fallback is None:
            self._fallback = _StandaloneAssistantHandlers(self.server)
        return self._fallback

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class AssistantForkMixin:
    """Fork and edit session routes attached to AssistantHandlers."""

    async def fork_session(self, request: Any) -> Any:
        from .assistant_preferences import current_user, lt

        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        session_id = str((request.path_params or {}).get("id") or "")
        user_id = int(getattr(user, "id", 0) or 0)
        try:
            owner, _ = await _conversation_scope(self, request, session_id, user_id)
        except PermissionError as exc:
            return gh.json_response({"error": str(exc)}, 403)
        source = await _load_session(self, owner, session_id)
        if source is None:
            return gh.json_response({"error": "原会话不存在"}, 404)
        try:
            body = await gh.decode(request, limit=FORK_BODY_LIMIT)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(body, dict):
            return gh.json_response({"error": "请求参数格式不正确"}, 400)
        raw_index = body.get("messageIndex")
        raw_content = body.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        messages = list(_get(source, "messages", "Messages", default=[]) or [])
        index = raw_index if isinstance(raw_index, int) and not isinstance(raw_index, bool) else None
        if (
            index is None
            or index < 0
            or index >= len(messages)
            or _get(messages[index], "role", "Role", default="") != "user"
            or content.strip() == ""
            or len(content) > FORK_CONTENT_LIMIT
        ):
            return gh.json_response({"error": "请选择用户消息并填写内容（最多 64 KB）"}, 400)
        updated_at = body.get("updatedAt")
        if not _same_instant(updated_at, _get(source, "updated_at", "UpdatedAt", "updatedAt", default=None)):
            return gh.json_response({"error": "原会话已更新，请重新打开后编辑"}, 409)
        try:
            from .assistant_native_approval import read_generation

            job = await read_generation(self, owner, session_id)
        except Exception:
            job = None
        if job is not None and str(_get(job, "status", "Status", default="")) == "running":
            return gh.json_response({"error": "请先停止原会话的生成，再创建分支"}, 409)
        source_message = messages[index]
        edited = copy.deepcopy(source_message)
        attachments = [_attachment_wire(item) for item in (_get(edited, "attachments", "Attachments", default=[]) or [])]
        edited_attachments: list[Any] = []
        source_author = int(_get(source_message, "author_id", "AuthorID", "authorId", default=0) or 0)
        attachment_owner = source_author if source_author != 0 else owner
        project_id = str(_get(source, "project_id", "ProjectID", "projectId", default="") or "")
        for item in attachments:
            if attachment_owner != user_id:
                try:
                    copied = copy_fork_attachment(
                        attachment_owner, user_id, str(item.get("id", "") or ""), project_id
                    )
                except Exception:
                    return gh.json_response({"error": "无法复制原消息附件"}, 400)
                edited_attachments.append(copied.to_wire() if hasattr(copied, "to_wire") else copied)
            else:
                edited_attachments.append(item)
        edited_content = content.strip()
        from hhcortex.domain import models

        edited = models.AssistantMessage(
            knowledge_reads=list(_get(source_message, "knowledge_reads", "KnowledgeReads", default=[]) or []),
            assets=list(_get(source_message, "assets", "Assets", default=[]) or []),
            run_ids=list(_get(source_message, "run_ids", "RunIDs", default=[]) or []),
            activity=list(_get(source_message, "activity", "Activity", default=[]) or []),
            trigger=str(_get(source_message, "trigger", "Trigger", default="") or ""),
            trigger_id=str(_get(source_message, "trigger_id", "TriggerID", default="") or ""),
            started_at=_get(source_message, "started_at", "StartedAt", default=None),
            created_at=datetime.now(UTC),
            author_id=user_id,
            author_name=str(getattr(user, "login_name", "") or ""),
            speaker_name="",
            speaker_agent_id="",
            model="",
            usage=None,
            role="user",
            content=edited_content,
            references=list(_get(source_message, "references", "References", default=[]) or []),
            attachments=edited_attachments,
            activity_ref=str(_get(source_message, "activity_ref", "ActivityRef", default="") or ""),
            unfinished="",
            generation_id="",
            failure=None,
        )
        prefix = [copy.deepcopy(message) for message in messages[:index]]
        for i, message in enumerate(prefix):
            if _get(message, "role", "Role", default="") != "assistant":
                continue
            raw_content = _get(message, "content", "Content", default="")
            try:
                value = json.loads(raw_content) if isinstance(raw_content, str) else raw_content
            except Exception:
                continue
            if not isinstance(value, dict):
                continue
            drafts = value.get("drafts")
            if not isinstance(drafts, list):
                continue
            for draft in drafts:
                if isinstance(draft, dict):
                    draft["inherited"] = True
            if drafts:
                prefix[i] = _replace_content(message, _dumps(value))
        executor = await fork_executor(self, request, source, user_id)
        source_model = str(_get(source, "model", "Model", default="") or "")
        if executor == "" and source_model != "":
            executor = assistant_model_engine(source_model)[0]
        knowledge_refs: list[Any] = []
        if owner == user_id:
            knowledge_refs = list(_get(source, "knowledge_refs", "KnowledgeRefs", default=[]) or [])
        title = lt(request, "分支", "Branch") + " · " + _truncate_runes(edited_content, 28)
        branch = models.AssistantSession(
            id=new_session_id(),
            user_id=user_id,
            project_id=project_id,
            issue_id=str(_get(source, "issue_id", "IssueID", "issueId", default="") or ""),
            model=source_model,
            effort=str(_get(source, "effort", "Effort", default="") or ""),
            executor=executor,
            messages=[*prefix, edited],
            shared=bool(_get(source, "shared", "Shared", default=False)),
            run_id=str(_get(source, "run_id", "RunID", "runId", default="") or ""),
            parent_session_id=session_id,
            root_session_id=str(_get(source, "root_session_id", "RootSessionID", "rootSessionId", default="") or ""),
            fork_message_index=index,
            knowledge_refs=knowledge_refs,
            knowledge_restricted=bool(
                _get(source, "knowledge_restricted", "KnowledgeRestricted", default=False)
            )
            or len(list(_get(source, "knowledge_refs", "KnowledgeRefs", default=[]) or [])) > 0,
            title=title,
        )
        if branch.root_session_id == "":
            branch.root_session_id = session_id
        if branch.shared:
            branch.id = SHARED_BRANCH_PREFIX + branch.id
        try:
            await _repo_call(
                self,
                ("create_assistant_session_branch", "CreateAssistantSessionBranch"),
                source,
                branch,
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        saved = await _load_session(self, user_id, branch.id)
        return gh.json_response(_session_wire(saved), 201)

    async def edit_session(self, request: Any) -> Any:
        from .assistant_preferences import current_user

        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        session_id = str((request.path_params or {}).get("id") or "")
        user_id = int(getattr(user, "id", 0) or 0)
        try:
            owner, _ = await _conversation_scope(self, request, session_id, user_id)
        except PermissionError as exc:
            return gh.json_response({"error": str(exc)}, 403)
        source = await _load_session(self, owner, session_id)
        if source is None:
            return gh.json_response({"error": "会话不存在"}, 404)
        try:
            body = await gh.decode(request, limit=FORK_BODY_LIMIT)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(body, dict):
            return gh.json_response({"error": "请求参数格式不正确"}, 400)
        raw_index = body.get("messageIndex")
        raw_content = body.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        messages = list(_get(source, "messages", "Messages", default=[]) or [])
        index = raw_index if isinstance(raw_index, int) and not isinstance(raw_index, bool) else None
        if (
            index is None
            or index < 0
            or index >= len(messages)
            or _get(messages[index], "role", "Role", default="") != "user"
            or content.strip() == ""
            or len(content) > FORK_CONTENT_LIMIT
        ):
            return gh.json_response({"error": "请选择用户消息并填写内容"}, 400)
        updated_at = body.get("updatedAt")
        if not _same_instant(updated_at, _get(source, "updated_at", "UpdatedAt", "updatedAt", default=None)):
            return gh.json_response({"error": "会话已更新，请重新打开后编辑"}, 409)
        source_message = messages[index]
        edited = copy.deepcopy(source_message)
        attachments = [
            _attachment_wire(item)
            for item in (_get(edited, "attachments", "Attachments", default=[]) or [])
        ]
        edited_attachments: list[Any] = []
        source_author = int(_get(source_message, "author_id", "AuthorID", "authorId", default=0) or 0)
        attachment_owner = source_author if source_author != 0 else owner
        project_id = str(_get(source, "project_id", "ProjectID", "projectId", default="") or "")
        for item in attachments:
            if attachment_owner != user_id:
                try:
                    copied = copy_fork_attachment(
                        attachment_owner, user_id, str(item.get("id", "") or ""), project_id
                    )
                except Exception:
                    return gh.json_response({"error": "无法复制消息附件"}, 400)
                edited_attachments.append(copied.to_wire() if hasattr(copied, "to_wire") else copied)
            else:
                edited_attachments.append(item)
        from hhcortex.domain import models

        edited = models.AssistantMessage(
            knowledge_reads=list(_get(source_message, "knowledge_reads", "KnowledgeReads", default=[]) or []),
            assets=list(_get(source_message, "assets", "Assets", default=[]) or []),
            run_ids=list(_get(source_message, "run_ids", "RunIDs", default=[]) or []),
            activity=list(_get(source_message, "activity", "Activity", default=[]) or []),
            trigger=str(_get(source_message, "trigger", "Trigger", default="") or ""),
            trigger_id=str(_get(source_message, "trigger_id", "TriggerID", default="") or ""),
            started_at=_get(source_message, "started_at", "StartedAt", default=None),
            created_at=datetime.now(UTC),
            author_id=user_id,
            author_name=str(getattr(user, "login_name", "") or ""),
            speaker_name=str(_get(source_message, "speaker_name", "SpeakerName", default="") or ""),
            speaker_agent_id=str(
                _get(source_message, "speaker_agent_id", "SpeakerAgentID", default="") or ""
            ),
            model=str(_get(source_message, "model", "Model", default="") or ""),
            usage=copy.deepcopy(_get(source_message, "usage", "Usage", default=None)),
            role=str(_get(source_message, "role", "Role", default="user") or "user"),
            content=content.strip(),
            references=list(_get(source_message, "references", "References", default=[]) or []),
            attachments=edited_attachments,
            activity_ref=str(_get(source_message, "activity_ref", "ActivityRef", default="") or ""),
            unfinished=str(_get(source_message, "unfinished", "Unfinished", default="") or ""),
            generation_id=str(_get(source_message, "generation_id", "GenerationID", default="") or ""),
            failure=_get(source_message, "failure", "Failure", default=None),
        )
        source.executor = await fork_executor(self, request, source, user_id)
        targets: list[Any] = []
        result_owner, result_id = owner, session_id
        shared = bool(_get(source, "shared", "Shared", default=False))
        parent_id = str(_get(source, "parent_session_id", "ParentSessionID", "parentSessionId", default="") or "")
        root_id = str(_get(source, "root_session_id", "RootSessionID", "rootSessionId", default="") or "")
        if shared and parent_id != "":
            main_session = await _shared_session(self, root_id)
            if main_session is None:
                return gh.json_response({"error": "主讨论不存在"}, 409)
            inherited = assistant_conversation_engine(messages[:index], source.executor)
            main_executor = await fork_executor(self, request, main_session, user_id)
            main_messages = list(_get(main_session, "messages", "Messages", default=[]) or [])
            main_engine = assistant_conversation_engine(main_messages, main_executor)
            main_model = str(_get(main_session, "model", "Model", default="") or "")
            if main_engine == "" and (main_executor != "" or main_model != ""):
                main_engine = assistant_model_engine(assistant_request_model(main_executor, main_model))[0]
            if inherited != "" and main_engine != "" and inherited != main_engine:
                return gh.json_response(
                    {"error": "分支与主讨论使用不同的 CLI，无法将分支消息编辑到主讨论"}, 409
                )
            targets.append(main_session)
            result_owner = int(_get(main_session, "user_id", "UserID", "userId", default=0) or 0)
            result_id = str(_get(main_session, "id", "ID", default="") or "")
        try:
            target = targets[0] if targets else None
            await _repo_call(
                self,
                ("replace_assistant_turn", "ReplaceAssistantTurn"),
                source,
                index,
                edited,
                *([target] if target is not None else []),
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        saved = await _load_session(self, result_owner, result_id)
        if saved is not None:
            saved.executor = await fork_executor(self, request, saved, user_id)
        return gh.json_response(sanitize_session_for_viewer(saved, user_id), 200)


def _replace_content(message: Any, content: str) -> Any:
    if isinstance(message, dict):
        updated = dict(message)
        updated["content"] = content
        return updated
    updated = copy.copy(message)
    if hasattr(updated, "content"):
        updated.content = content
    return updated


class _StandaloneAssistantHandlers(AssistantForkMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


def register_routes(server: Any) -> None:
    server.add_route(
        "POST", "/api/assistant/sessions/:id/fork", _RouteProxy(server, "fork_session")
    )
    server.add_route(
        "POST", "/api/assistant/sessions/:id/edit", _RouteProxy(server, "edit_session")
    )


__all__ = [
    "FORK_BODY_LIMIT",
    "FORK_CONTENT_LIMIT",
    "SHARED_BRANCH_PREFIX",
    "WORKBENCH_ATTACHMENT_LIMIT",
    "AssistantForkMixin",
    "assistant_conversation_engine",
    "assistant_model_engine",
    "assistant_model_has_engine_prefix",
    "assistant_request_model",
    "copy_fork_attachment",
    "fork_executor",
    "matches_fork_history",
    "new_session_id",
    "register_routes",
    "sanitize_session_for_viewer",
    "workbench_attachment_dir",
]