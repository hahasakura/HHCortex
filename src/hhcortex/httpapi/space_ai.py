"""Space AI replies: prompts, internal API replay and generation settlement."""

from __future__ import annotations

import copy
import datetime as dt
import json
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh

SPACE_AI_TIMEOUT = dt.timedelta(minutes=20)
SPACE_AI_AUTHOR = "慧核 AI"

SPACE_DELIVERABLE_PROMPT = (
    "用户在云端网页里看这个会话，看不到服务器上的文件。页面、PPT、图片和文档必须调用 "
    "workbench_publish_artifact，把内容本身传进去，不要回复 /tmp、/data、/home 这类路径。"
    "可交互页面用 kind=prototype、format=html；幻灯片用 kind=ppt、format=markdown，"
    "每页之间用单独一行 --- 分隔；图片用 imageBase64（png、jpeg、gif 或 webp 的 base64 "
    "或 data URL）；已经公开的 https 页面用 kind=browser 和 url。发布后只告诉用户标题，"
    "侧边栏会打开。"
)
ENGLISH_SPACE_DELIVERABLE_PROMPT = (
    "Publish deliverable documents, spreadsheets, presentations, and pages through "
    "workbench_publish_artifact so the user can open them in the browser. "
    "Include the resulting artifact link."
)

_ZERO_AGE = dt.timedelta(days=365000)


def _now_utc_naive() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _naive_utc(value: Any) -> dt.datetime | None:
    if not isinstance(value, dt.datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _age_since(value: Any) -> dt.timedelta:
    when = _naive_utc(value)
    if when is None or when.year <= 1:
        return _ZERO_AGE
    age = _now_utc_naive() - when
    if age.total_seconds() < 0:
        return dt.timedelta(0)
    return age


def _language_of(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("code") or value.get("language") or ""
    if value is None:
        return "zh"
    text = str(getattr(value, "value", value) or "").strip().lower()
    if text.startswith("en"):
        return "en"
    return "zh"


def _locale_text(lang: str, zh: str, en: str) -> str:
    try:
        from hhcortex import locale as locale_mod

        return locale_mod.text(lang, zh, en)
    except Exception:
        return en if lang == "en" else zh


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


def with_space_deliverable(req: Any, prompt: str) -> str:
    space_id = str(_get(req, "space_id", "SpaceID", default="") or "").strip()
    if space_id == "":
        return prompt
    lang = _language_of(_get(req, "language", "Language", default=None))
    return prompt + "\n" + _locale_text(
        lang, SPACE_DELIVERABLE_PROMPT, ENGLISH_SPACE_DELIVERABLE_PROMPT
    )


def space_deliverable_suffix(session: Any) -> str:
    if session is None:
        return ""
    space_id = str(_get(session, "space_id", "SpaceID", default="") or "").strip()
    if space_id == "":
        return ""
    lang = "zh"
    try:
        from .agent_tool_session import session_language

        lang = _language_of(session_language(session))
    except Exception:
        lang = _language_of(_get(session, "language", "Language", default=""))
    return "\n" + _locale_text(
        lang, SPACE_DELIVERABLE_PROMPT, ENGLISH_SPACE_DELIVERABLE_PROMPT
    )


def api_error(raw: bytes | bytearray | str, fallback: str) -> str:
    try:
        text_raw = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        parsed = json.loads(text_raw)
    except Exception:
        return fallback
    if isinstance(parsed, dict):
        message = parsed.get("error")
        if isinstance(message, str) and message.strip() != "":
            return message
    return fallback


def indent(value: str) -> str:
    return "  " + value.replace("\n", "\n  ")


def lane_status_text(status: str) -> str:
    return {
        "running": "运行中",
        "waiting_approval": "等待审批",
        "succeeded": "已完成",
        "failed": "失败",
        "cancelled": "已取消",
        "pending": "排队中",
        "queued": "排队中",
    }.get(status, status)


def attachment_note(attachments: Any) -> str:
    items = list(attachments or [])
    if not items:
        return ""
    names = []
    for item in items:
        name = _get(item, "name", "Name", default="")
        names.append(str(name or ""))
    return "（附件：" + "、".join(names) + "）"


def _reply_dict(reply: Any) -> dict[str, Any]:
    if isinstance(reply, dict):
        return reply
    if isinstance(reply, (bytes, bytearray)):
        try:
            parsed = json.loads(reply.decode("utf-8"))
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(reply, str):
        try:
            parsed = json.loads(reply)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if reply is None:
        return {}
    return {
        "message": _get(reply, "message", "Message", default=""),
        "drafts": _get(reply, "drafts", "Drafts", default=[]),
    }


def _wire_any(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return _wire_any(to_wire())
    if isinstance(value, dict):
        return {str(key): _wire_any(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_any(item) for item in value]
    return value


class SpaceAIMixin:
    """AI turn dispatch and timeline settlement of spacesHandlers."""

    async def internal_call(
        self,
        request: Request,
        server: Any,
        method: str,
        path: str,
        body: Any,
    ) -> tuple[int, bytes]:
        try:
            raw = gh.go_json_marshal(body).encode("utf-8")
        except Exception:
            return 500, '{"error":"内部请求失败"}'.encode()
        split = urlsplit(path)
        path_only = split.path or "/"
        header_items: list[tuple[bytes, bytes]] = []
        for key, value in request.headers.items():
            lower = key.lower()
            if lower in ("content-length", "accept-encoding", "content-type"):
                continue
            try:
                header_items.append(
                    (lower.encode("latin-1"), str(value).encode("latin-1"))
                )
            except UnicodeEncodeError:
                header_items.append(
                    (lower.encode("latin-1"), str(value).encode("utf-8"))
                )
        header_items.append((b"content-type", b"application/json"))
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": getattr(request.url, "scheme", "http") or "http",
            "path": path_only,
            "raw_path": path_only.encode("utf-8"),
            "query_string": split.query.encode("utf-8"),
            "root_path": request.scope.get("root_path", ""),
            "headers": header_items,
            "client": request.scope.get("client") or ("127.0.0.1", 0),
            "server": request.scope.get("server") or ("localhost", 80),
            "app": request.scope.get("app"),
            "state": {},
        }
        for key in ("user", "auth_user", "session"):
            if key in request.scope:
                scope[key] = request.scope[key]
        current = ac.state_user(request.scope)
        if current is not None:
            ac.set_request_user(scope, current)
        sent = False

        async def receive() -> dict[str, Any]:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}

        inner = Request(scope, receive)
        try:
            from . import server as server_mod

            response = await server_mod._dispatch(inner, server)
        except Exception:
            return 500, '{"error":"内部请求失败"}'.encode()
        body_bytes = getattr(response, "body", b"") or b""
        return int(getattr(response, "status_code", 500) or 500), bytes(body_bytes)

    def _repo_for(self, server: Any) -> Any:
        store = self._store(server) if hasattr(self, "_store") else None
        return store

    async def _space_repo(self, server: Any, domain: str, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
        store = self._repo_for(server)
        target = getattr(store, domain, None) if store is not None else None
        if target is None:
            target = store
        if target is None:
            return default
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                return await gh.await_maybe(fn(*args))
        return default

    async def ask_ai(
        self,
        request: Request,
        server: Any,
        room: Any,
        space: Any,
        msg: Any,
        model: str,
        approval_mode: str,
        session_id: str,
    ) -> Any:
        from hhcortex.domain import constants, models
        from hhcortex.repo.assistant import assistant_record_id

        from .assistant_diagnostic_environment import new_assistant_session_id

        reply = models.ChatMessage(
            kind=constants.ChatKindAI,
            author=SPACE_AI_AUTHOR,
            thread_id=str(getattr(msg, "thread_id", "") or ""),
            ai_status=constants.AIStatusRunning,
            ai_requester_id=int(getattr(msg, "user_id", 0) or 0),
        )
        created = _naive_utc(getattr(msg, "created_at", None))
        if created is not None and created.year > 1:
            reply.created_at = created + dt.timedelta(milliseconds=1)
        session_id = assistant_record_id(session_id)
        if session_id == "" or len(session_id) > 64:
            session_id = new_assistant_session_id()
        rooms_handler = self._rooms_handler(server)
        user_id, _author = await rooms_handler.room_actor(request, server)
        prior: list[Any] = []
        saved = None
        try:
            saved = await self._space_repo(
                server, "assistant", ("assistant_session", "AssistantSession"),
                user_id, session_id, default=None,
            )
        except Exception:
            saved = None
        if saved is not None:
            for item in getattr(saved, "messages", None) or []:
                role = str(getattr(item, "role", "") or "")
                content_text = str(getattr(item, "content", "") or "")
                if role not in ("user", "assistant") or content_text.strip() == "":
                    continue
                if role == "user" and (
                    str(getattr(item, "trigger", "") or "") != ""
                    or str(getattr(item, "trigger_id", "") or "") != ""
                ):
                    continue
                copied = copy.copy(item)
                copied.attachments = []
                prior.append(copied)
        if len(prior) > 180:
            prior = prior[len(prior) - 180 :]
        content = await self.ai_prompt(server, room, space, msg)
        msg_attachments = list(getattr(msg, "attachments", None) or [])
        if prior:
            content = (
                f"会话里又有人发言。{getattr(msg, 'author', '')}：{getattr(msg, 'body', '')}"
                f"{attachment_note(msg_attachments)}\n"
                "请接着这个会话回复。需要写入平台时按当前审批模式处理：先问我就提交草稿，"
                f"帮我批准就直接调用写入工具由 AI 独立终审，完全访问就直接执行。{SPACE_DELIVERABLE_PROMPT}"
            )
        prior.append(
            models.AssistantMessage(
                role="user", content=content, attachments=msg_attachments
            )
        )
        conversation = [
            item.to_wire() if callable(getattr(item, "to_wire", None)) else item
            for item in prior
        ]
        payload = {
            "projectId": str(getattr(room, "project_id", "") or ""),
            "sessionId": session_id,
            "model": model,
            "approvalMode": approval_mode,
            "spaceId": str(getattr(room, "id", "") or ""),
            "messages": conversation,
        }
        status, raw = await self.internal_call(
            request, server, "POST", "/api/assistant/generations", payload
        )
        if status >= 400:
            reply.ai_status = constants.AIStatusFailed
            reply.ai_error = api_error(raw, f"AI 暂时不可用（HTTP {status}）")
        else:
            reply.ai_session_id = session_id
        try:
            stored = await self.post_message(server, room, reply)
        except Exception as exc:
            reply.ai_status = constants.AIStatusFailed
            reply.ai_error = str(exc)
            return reply
        return stored

    async def ai_prompt(
        self, server: Any, room: Any, space: Any, msg: Any
    ) -> str:
        from hhcortex.domain import constants

        parts: list[str] = []
        room_name = str(getattr(room, "name", "") or "")
        parts.append(
            f"你是会话「{room_name}」里的 AI 协作者。回答要具体、简洁，用中文；不确定就直说。\n"
        )
        requirement = await self.requirement_of(server, space)
        if requirement is not None:
            parts.append(
                f"\n这个会话关联了平台需求 #{requirement.get('number', 0)}"
                f"「{requirement.get('title', '')}」，状态 {requirement.get('status', '')}，"
                f"优先级 {requirement.get('priority', '')}。\n"
            )
            issue_id = str(requirement.get("id", "") or "")
            issue = await self._space_repo(
                server, "issues", ("issue", "Issue"), issue_id, default=None
            )
            if issue is not None and str(getattr(issue, "description", "") or "") != "":
                parts.append(
                    "需求描述：\n" + self._trim(getattr(issue, "description", ""), 2000) + "\n"
                )
        else:
            parts.append(
                "\n这个会话还没有关联需求。用户想正式推进时，建议 TA 点右侧「建需求」或输入 /建需求，不要替 TA 决定。\n"
            )
        summary = str(getattr(space, "summary", "") or "")
        if summary != "":
            parts.append("\n会话描述：\n" + self._trim(summary, 2000) + "\n")
        room_id = str(getattr(room, "id", "") or "")
        members = await self._space_repo(
            server, "spaces", ("space_members", "SpaceMembers"), room_id, default=[]
        )
        if members:
            line = "\n成员："
            member_parts: list[str] = []
            for member in members:
                name = str(getattr(member, "name", "") or "")
                title = str(getattr(member, "title", "") or "")
                if title != "":
                    name += "（" + title + "）"
                member_parts.append(name)
            line += "、".join(member_parts) + "\n"
            parts.append(line)
        artifacts = await self._space_repo(
            server, "spaces", ("space_artifacts", "SpaceArtifacts"), room_id, default=[]
        )
        if artifacts:
            parts.append("\n产物：\n")
            for artifact in artifacts:
                line = (
                    f"- [{getattr(artifact, 'kind', '')}] {getattr(artifact, 'title', '')} "
                    f"v{getattr(artifact, 'version', 0)}"
                )
                art_summary = str(getattr(artifact, "summary", "") or "")
                if art_summary != "":
                    line += "：" + self._trim(art_summary, 200)
                line += "\n"
                if str(getattr(artifact, "kind", "") or "") in ("doc", "api"):
                    body = self._trim(getattr(artifact, "body", ""), 3000)
                    if body != "":
                        line += indent(body) + "\n"
                parts.append(line)
        lanes = await self.lanes(server, room, space)
        if lanes:
            parts.append("\nLOOP：\n")
            for lane in lanes:
                line = (
                    f"- {lane.get('workflowName', '')}："
                    f"{lane_status_text(str(lane.get('status', '') or ''))}"
                )
                for node in lane.get("nodes") or []:
                    node_status = str(node.get("status", "") or "")
                    if node_status in ("running", "waiting_approval", "failed"):
                        line += (
                            f"，「{node.get('name', '')}」"
                            f"{lane_status_text(node_status)}"
                        )
                parts.append(line + "\n")
        history = await self._space_repo(
            server, "rooms", ("timeline_messages", "TimelineMessages"),
            room_id, str(getattr(msg, "thread_id", "") or ""), 30, default=[],
        )
        parts.append("\n最近的对话：\n")
        msg_id = str(getattr(msg, "id", "") or "")
        for item in history or []:
            kind = str(getattr(item, "kind", "") or "")
            if str(getattr(item, "id", "") or "") == msg_id:
                continue
            if kind not in (
                "text",
                constants.ChatKindAI,
                constants.ChatKindMilestone,
                constants.ChatKindDecision,
            ):
                continue
            if kind == constants.ChatKindAI and str(getattr(item, "ai_status", "") or "") != constants.AIStatusCompleted:
                continue
            parts.append(
                f"{getattr(item, 'author', '')}：{self._trim(getattr(item, 'body', ''), 600)}"
                f"{attachment_note(getattr(item, 'attachments', None))}\n"
            )
        parts.append(
            f"\n现在 {getattr(msg, 'author', '')} 对你说：\n{getattr(msg, 'body', '')}"
            f"{attachment_note(msg_attachments_of(msg))}\n\n{SPACE_DELIVERABLE_PROMPT}"
        )
        return "".join(parts)

    @staticmethod
    def _trim(value: Any, limit: int) -> str:
        from .rooms import room_trim

        return room_trim(value, limit)

    async def reconcile_ai(
        self, server: Any, room: Any, messages: list[Any]
    ) -> list[Any]:
        from hhcortex.domain import constants

        from .assistant_unfinished import read_assistant_generation

        store = self._repo_for(server)
        for message in messages:
            kind = str(getattr(message, "kind", "") or "")
            if kind != constants.ChatKindAI or str(getattr(message, "ai_status", "") or "") != constants.AIStatusRunning:
                continue
            owner_id = int(getattr(message, "ai_requester_id", 0) or 0)
            session_id = str(getattr(message, "ai_session_id", "") or "")
            generation, ok = await read_assistant_generation(store, owner_id, session_id)
            status = str(getattr(generation, "status", "") or "") if generation is not None else ""
            if not ok:
                if _age_since(getattr(message, "created_at", None)) > dt.timedelta(minutes=1):
                    message.ai_status = constants.AIStatusFailed
                    message.ai_error = "没有找到这次 AI 回复的记录"
                else:
                    continue
            elif status == "completed":
                reply = _reply_dict(getattr(generation, "reply", None))
                reply_message = reply.get("message", "")
                if not isinstance(reply_message, str):
                    reply_message = "" if reply_message is None else str(reply_message)
                drafts_raw = reply.get("drafts") or []
                drafts = [
                    _wire_any(draft)
                    for draft in drafts_raw
                ] if isinstance(drafts_raw, (list, tuple)) else []
                if drafts:
                    message.body = gh.go_json_marshal(
                        {"message": reply_message, "drafts": drafts}
                    )
                else:
                    message.body = reply_message.strip()
                if message.body.strip() == "":
                    message.body = "（AI 没有给出文字回复）"
                message.ai_status = constants.AIStatusCompleted
                message.ai_progress = ""
            elif status in ("failed", "cancelled"):
                from .rooms import fallback_name

                message.ai_status = constants.AIStatusFailed
                message.ai_error = fallback_name(
                    getattr(generation, "error", ""), "AI 回复失败"
                )
            elif _age_since(getattr(message, "created_at", None)) > SPACE_AI_TIMEOUT:
                message.ai_status = constants.AIStatusFailed
                message.ai_error = "AI 回复超时"
            else:
                events = getattr(generation, "events", None) or []
                message.ai_progress = f"已处理 {len(events)} 步"
                continue
            try:
                await self._space_repo(
                    server, "rooms", ("put_message", "PutMessage"), message, default=None
                )
            except Exception:
                pass
        return messages


def msg_attachments_of(msg: Any) -> Any:
    return getattr(msg, "attachments", None) or []


__all__ = [
    "ENGLISH_SPACE_DELIVERABLE_PROMPT",
    "SPACE_AI_AUTHOR",
    "SPACE_AI_TIMEOUT",
    "SPACE_DELIVERABLE_PROMPT",
    "SpaceAIMixin",
    "api_error",
    "attachment_note",
    "indent",
    "lane_status_text",
    "space_deliverable_suffix",
    "with_space_deliverable",
]