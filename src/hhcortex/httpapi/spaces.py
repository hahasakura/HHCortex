"""Workbench conversations (spaces): rooms carrying a requirement and artifacts."""

from __future__ import annotations

import copy
import datetime as dt
import email.utils
import stat
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from . import rooms
from .rooms import (
    _append_operation,
    _read_json,
    _store_of,
    fallback_name,
    new_chat_id,
    room_trim,
)
from .space_ai import SpaceAIMixin
from .space_artifacts import (
    SpaceArtifactsMixin,
    format_media_type,
    load_workbench_attachment,
    open_workbench_attachment,
    valid_workbench_attachment_id,
)
from .space_lanes import SpaceLanesMixin, wire_time

ISSUE_PRIORITIES = frozenset({"urgent", "high", "medium", "low"})


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _invalid_body() -> Response:
    return gh.json_response({"error": "invalid request body"}, 400)


def _str_field(raw: dict[str, Any], key: str) -> tuple[str | None, Response | None]:
    value = raw.get(key)
    if value is None:
        return "", None
    if not isinstance(value, str):
        return None, _invalid_body()
    return value, None


def _int_field(value: Any, default: int = 0) -> tuple[int | None, Response | None]:
    if value is None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, _invalid_body()
    return int(value), None


def _bool_field(value: Any, default: bool = False) -> tuple[bool | None, Response | None]:
    if value is None:
        return default, None
    if not isinstance(value, bool):
        return None, _invalid_body()
    return value, None


def _is_zero_time(value: Any) -> bool:
    return not isinstance(value, dt.datetime) or value.year <= 1


def _parse_int_query(value: str) -> int | None:
    text = value.strip()
    if text == "":
        return None
    if text[0] in "+-":
        digits = text[1:]
    else:
        digits = text
    if not digits.isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _member_wire(member: Any, roster_role: str) -> dict[str, Any]:
    wire = member.to_wire() if callable(getattr(member, "to_wire", None)) else {}
    if roster_role != "":
        wire["projectRole"] = roster_role
    return wire


def _thread_wire(thread: Any, count: int) -> dict[str, Any]:
    wire = thread.to_wire() if callable(getattr(thread, "to_wire", None)) else {}
    wire["count"] = int(count)
    return wire


def _requirement_wire(issue: Any) -> dict[str, Any]:
    return {
        "id": str(getattr(issue, "id", "") or ""),
        "number": int(getattr(issue, "number", 0) or 0),
        "title": str(getattr(issue, "title", "") or ""),
        "status": str(getattr(issue, "status", "") or ""),
        "priority": str(getattr(issue, "priority", "") or ""),
        "updatedAt": wire_time(getattr(issue, "updated_at", None)),
    }


def _artifact_without_body(artifact: Any) -> dict[str, Any]:
    wire = artifact.to_wire() if callable(getattr(artifact, "to_wire", None)) else {}
    wire.pop("body", None)
    return wire


class SpacesHandlers(SpaceAIMixin, SpaceArtifactsMixin, SpaceLanesMixin):
    """Handler group for workbench conversations, artifacts and lanes."""

    def __init__(self, server: Any) -> None:
        self.server = server

    @property
    def store(self) -> Any:
        return _store_of(self.server)

    def _store(self, server: Any = None) -> Any:
        target = server if server is not None else getattr(self, "server", None)
        store = _store_of(target)
        if store is not None:
            return store
        return getattr(self, "store", None)

    async def room_actor(self, request: Request, server: Any) -> tuple[int, str]:
        return await self._rooms_handler(server).room_actor(request, server)

    def _rooms_handler(self, server: Any) -> Any:
        handlers = getattr(server, "handlers", None)
        if isinstance(handlers, dict):
            existing = handlers.get("rooms")
            if existing is not None:
                return existing
        existing = getattr(server, "rooms_handler", None)
        if existing is not None:
            return existing
        return rooms.ensure_handler(server)

    async def _repo_call(
        self,
        server: Any,
        domain: str,
        names: tuple[str, ...],
        *args: Any,
        default: Any = None,
    ) -> Any:
        store = self._store(server)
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

    # -- shared space resolution -------------------------------------------

    async def load_space(
        self, request: Request, server: Any, write: bool
    ) -> tuple[Any, Any, Response | None]:
        room_id = str((request.path_params or {}).get("id") or "")
        room = await self._repo_call(
            server, "rooms", ("room", "Room"), room_id, default=None
        )
        if room is None:
            return None, None, gh.json_response({"error": "会话不存在"}, 404)
        denied = await self._rooms_handler(server).room_access(
            request, server, str(getattr(room, "project_id", "") or ""), write
        )
        if denied is not None:
            return room, None, denied
        return room, await self.space_for(server, room), None

    async def space_for(self, server: Any, room: Any) -> Any:
        from hhcortex.domain import models

        space = await self._repo_call(
            server, "spaces", ("space", "Space"), str(getattr(room, "id", "") or ""), default=None
        )
        if space is not None:
            return space
        return models.RequirementSpace(
            id=str(getattr(room, "id", "") or ""),
            project_id=str(getattr(room, "project_id", "") or ""),
            created_by=int(getattr(room, "created_by", 0) or 0),
            created_at=getattr(room, "created_at", None),
            updated_at=getattr(room, "updated_at", None),
        )

    async def save_space(self, server: Any, room: Any, space: Any) -> None:
        await self._repo_call(server, "spaces", ("put_space", "PutSpace"), space)
        await self._rooms_handler(server).touch_room(server, room)

    async def requirement_of(
        self, server: Any, space: Any
    ) -> dict[str, Any] | None:
        issue_id = str(getattr(space, "issue_id", "") or "")
        if issue_id == "":
            return None
        issue = await self._repo_call(
            server, "issues", ("issue", "Issue"), issue_id, default=None
        )
        if issue is None:
            return None
        return _requirement_wire(issue)

    async def post_message(self, server: Any, room: Any, msg: Any) -> Any:
        from hhcortex.domain import models

        if not isinstance(msg, models.ChatMessage):
            msg = copy.copy(msg)
        if str(getattr(msg, "id", "") or "") == "":
            msg.id = new_chat_id("msg")
        msg.room_id = str(getattr(room, "id", "") or "")
        if _is_zero_time(getattr(msg, "created_at", None)):
            msg.created_at = _now_utc()
        await self._repo_call(server, "rooms", ("put_message", "PutMessage"), msg)
        await self._rooms_handler(server).touch_room(server, room)
        return msg

    async def roster_index(self, server: Any, project_id: str) -> dict[int, Any]:
        roster = await self._rooms_handler(server).project_roster(server, project_id)
        out: dict[int, Any] = {}
        for member in roster or []:
            out[int(getattr(member, "user_id", 0) or 0)] = member
        return out

    async def view(self, server: Any, room: Any) -> dict[str, Any]:
        space = await self.space_for(server, room)
        requirement = await self.requirement_of(server, space)
        project = await self._repo_call(
            server,
            "projects",
            ("project", "Project"),
            str(getattr(room, "project_id", "") or ""),
            default=None,
        )
        project_name = str(getattr(project, "name", "") or "") if project is not None else ""
        roster = await self.roster_index(
            server, str(getattr(room, "project_id", "") or "")
        )
        members: list[dict[str, Any]] = []
        space_members = await self._repo_call(
            server,
            "spaces",
            ("space_members", "SpaceMembers"),
            str(getattr(room, "id", "") or ""),
            default=[],
        )
        for member in space_members or []:
            role_member = roster.get(int(getattr(member, "user_id", 0) or 0))
            role = str(getattr(role_member, "role", "") or "") if role_member is not None else ""
            members.append(_member_wire(member, role))
        artifacts_raw = await self._repo_call(
            server,
            "spaces",
            ("space_artifacts", "SpaceArtifacts"),
            str(getattr(room, "id", "") or ""),
            default=[],
        )
        artifacts = [_artifact_without_body(item) for item in artifacts_raw or []]
        counts = await self._repo_call(
            server,
            "rooms",
            ("thread_message_counts", "ThreadMessageCounts"),
            str(getattr(room, "id", "") or ""),
            default={},
        ) or {}
        thread_rows = await self._repo_call(
            server,
            "spaces",
            ("space_threads", "SpaceThreads"),
            str(getattr(room, "id", "") or ""),
            default=[],
        )
        threads = [
            _thread_wire(thread, int(counts.get(str(getattr(thread, "id", "") or ""), 0) or 0))
            for thread in thread_rows or []
        ]
        lanes = await self.lanes(server, room, space)
        signals = await self._repo_call(
            server,
            "rooms",
            ("room_signals", "RoomSignals"),
            [str(getattr(room, "id", "") or "")],
            default={},
        ) or {}
        signal = signals.get(str(getattr(room, "id", "") or ""))
        pending = int(getattr(signal, "pending_approvals", 0) or 0) if signal is not None else 0
        live_runs = int(getattr(signal, "live_runs", 0) or 0) if signal is not None else 0
        wire = space.to_wire() if callable(getattr(space, "to_wire", None)) else {}
        wire["title"] = str(getattr(room, "name", "") or "")
        if requirement is not None:
            wire["requirement"] = requirement
        if project_name != "":
            wire["projectName"] = project_name
        wire["members"] = members
        wire["artifacts"] = artifacts
        wire["threads"] = threads
        wire["lanes"] = lanes
        wire["pendingApprovals"] = pending
        wire["liveRuns"] = live_runs
        return wire

    # -- spaces collection --------------------------------------------------

    async def spaces(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        if method == "GET":
            project_id = gh.query(request, "projectId").strip()
            if project_id == "":
                return gh.json_response({"error": "projectId is required"}, 400)
            project = await self._repo_call(
                server, "projects", ("project", "Project"), project_id, default=None
            )
            if project is None:
                return gh.json_response({"error": "project not found"}, 404)
            denied = await self._rooms_handler(server).room_access(
                request, server, project_id, False
            )
            if denied is not None:
                return denied
            room_rows = await self._repo_call(
                server, "rooms", ("rooms", "Rooms"), project_id, default=[]
            )
            room_list = list(room_rows or [])
            ids = [str(getattr(room, "id", "") or "") for room in room_list]
            signals = await self._repo_call(
                server, "rooms", ("room_signals", "RoomSignals"), ids, default={}
            ) or {}
            out: list[dict[str, Any]] = []
            for room in room_list:
                space = await self.space_for(server, room)
                space.updated_at = getattr(room, "updated_at", None)
                requirement = await self.requirement_of(server, space)
                wire = space.to_wire() if callable(getattr(space, "to_wire", None)) else {}
                wire["title"] = str(getattr(room, "name", "") or "")
                if requirement is not None:
                    wire["requirement"] = requirement
                signal = signals.get(str(getattr(room, "id", "") or ""))
                if signal is not None:
                    signal_wire = signal.to_wire()
                    wire["pendingApprovals"] = int(signal_wire.get("pendingApprovals", 0) or 0)
                    wire["liveRuns"] = int(signal_wire.get("liveRuns", 0) or 0)
                    wire["lanes"] = int(signal_wire.get("lanes", 0) or 0)
                else:
                    wire["pendingApprovals"] = 0
                    wire["liveRuns"] = 0
                    wire["lanes"] = 0
                out.append(wire)
            return gh.json_response(out)
        if method == "POST":
            return await self.create_space(request, server)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def create_space(self, request: Request, server: Any) -> Response:
        from hhcortex.domain import constants, models

        raw, err = await _read_json(request)
        if err is not None:
            return err
        raw = raw or {}
        project_id, err_resp = _str_field(raw, "projectId")
        if err_resp is not None:
            return err_resp
        title, err_resp = _str_field(raw, "title")
        if err_resp is not None:
            return err_resp
        summary, err_resp = _str_field(raw, "summary")
        if err_resp is not None:
            return err_resp
        creator_title, err_resp = _str_field(raw, "creatorTitle")
        if err_resp is not None:
            return err_resp
        issue_id, err_resp = _str_field(raw, "issueId")
        if err_resp is not None:
            return err_resp
        project_id = (project_id or "").strip()
        title = (title or "").strip()
        summary = (summary or "").strip()
        issue_id = (issue_id or "").strip()
        members_raw = raw.get("members")
        members: list[tuple[int, str]] = []
        if members_raw is not None:
            if not isinstance(members_raw, list):
                return _invalid_body()
            for entry in members_raw:
                if not isinstance(entry, dict):
                    return _invalid_body()
                user_id, err_resp = _int_field(entry.get("userId"))
                if err_resp is not None:
                    return err_resp
                member_title, err_resp = _str_field(entry, "title")
                if err_resp is not None:
                    return err_resp
                members.append((int(user_id or 0), member_title or ""))
        if project_id == "" or title == "":
            return gh.json_response({"error": "请填写项目和会话标题"}, 400)
        if len(title) > 80:
            return gh.json_response({"error": "标题不能超过 80 个字"}, 400)
        if len(summary) > 4000:
            return gh.json_response({"error": "描述不能超过 4000 个字"}, 400)
        project = await self._repo_call(
            server, "projects", ("project", "Project"), project_id, default=None
        )
        if project is None:
            return gh.json_response({"error": "project not found"}, 400)
        rooms_handler = self._rooms_handler(server)
        denied = await rooms_handler.room_access(request, server, project_id, True)
        if denied is not None:
            return denied
        if issue_id != "":
            issue = await self._repo_call(
                server, "issues", ("issue", "Issue"), issue_id, default=None
            )
            if issue is None or str(getattr(issue, "project_id", "") or "") != project_id:
                return gh.json_response({"error": "需求不存在或不属于这个项目"}, 400)
            existing = await self._repo_call(
                server,
                "spaces",
                ("space_by_issue", "SpaceByIssue"),
                str(getattr(issue, "id", "") or ""),
                default=None,
            )
            if existing is not None:
                existing_room = await self._repo_call(
                    server,
                    "rooms",
                    ("room", "Room"),
                    str(getattr(existing, "id", "") or ""),
                    default=None,
                )
                if existing_room is not None:
                    return gh.json_response(await self.view(server, existing_room))
        roster = await self.roster_index(server, project_id)
        for member_id, _member_title in members:
            if member_id not in roster:
                return gh.json_response(
                    {"error": "只能邀请项目成员，请先把 TA 加入项目"}, 400
                )
        user_id, author = await rooms_handler.room_actor(request, server)
        room = models.ChatRoom(
            id=new_chat_id("room"),
            project_id=project_id,
            name=title,
            created_by=user_id,
        )
        try:
            await self._repo_call(server, "rooms", ("put_room", "PutRoom"), room)
        except Exception as exc:
            return gh.respond(exc)
        reloaded = await self._repo_call(
            server, "rooms", ("room", "Room"), room.id, default=None
        )
        if reloaded is not None:
            room = reloaded
        space = await self.space_for(server, room)
        space.summary = summary
        space.created_by = user_id
        space.issue_id = issue_id
        try:
            await self.save_space(server, room, space)
        except Exception as exc:
            return gh.respond(exc)
        if user_id > 0:
            name = author
            roster_member = roster.get(user_id)
            if roster_member is not None:
                name = str(getattr(roster_member, "name", "") or "")
            try:
                await self._repo_call(
                    server,
                    "spaces",
                    ("put_space_member", "PutSpaceMember"),
                    models.SpaceMember(
                        space_id=room.id,
                        user_id=user_id,
                        name=name,
                        title=room_trim(creator_title or "", 20),
                        added_by=user_id,
                    ),
                )
            except Exception:
                pass
        for member_id, member_title in members:
            if member_id == user_id:
                continue
            member = roster.get(member_id)
            if member is None:
                continue
            try:
                await self._repo_call(
                    server,
                    "spaces",
                    ("put_space_member", "PutSpaceMember"),
                    models.SpaceMember(
                        space_id=room.id,
                        user_id=member_id,
                        name=str(getattr(member, "name", "") or ""),
                        title=room_trim(member_title, 20),
                        added_by=user_id,
                    ),
                )
            except Exception:
                pass
        requirement = await self.requirement_of(server, space)
        if requirement is not None:
            try:
                await self.post_message(
                    server,
                    room,
                    models.ChatMessage(
                        user_id=user_id,
                        author=author,
                        kind=constants.ChatKindMilestone,
                        issue_id=requirement.get("id", ""),
                        issue_number=int(requirement.get("number", 0) or 0),
                        issue_title=requirement.get("title", ""),
                        body=(
                            f"为需求 #{requirement.get('number', 0)}"
                            f"「{requirement.get('title', '')}」开了这个会话"
                        ),
                    ),
                )
            except Exception:
                pass
        return gh.json_response(await self.view(server, room), 201)

    # -- single space -------------------------------------------------------

    async def space(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        room, space, denied = await self.load_space(request, server, method != "GET")
        if denied is not None:
            return denied
        if method == "GET":
            return gh.json_response(await self.view(server, room))
        if method == "PATCH":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            raw = raw or {}
            if "title" in raw and raw["title"] is not None:
                title_raw = raw["title"]
                if not isinstance(title_raw, str):
                    return _invalid_body()
                title = title_raw.strip()
                if title == "" or len(title) > 80:
                    return gh.json_response({"error": "标题需要 1 到 80 个字"}, 400)
                room.name = title
                try:
                    await self._repo_call(server, "rooms", ("put_room", "PutRoom"), room)
                except Exception as exc:
                    return gh.respond(exc)
            if "summary" in raw and raw["summary"] is not None:
                summary_raw = raw["summary"]
                if not isinstance(summary_raw, str):
                    return _invalid_body()
                if len(summary_raw) > 4000:
                    return gh.json_response({"error": "描述不能超过 4000 个字"}, 400)
                space.summary = summary_raw.strip()
            if "pinned" in raw and raw["pinned"] is not None:
                pinned_raw = raw["pinned"]
                if not isinstance(pinned_raw, bool):
                    return _invalid_body()
                space.pinned = pinned_raw
            try:
                await self.save_space(server, room, space)
            except Exception as exc:
                return gh.respond(exc)
            reloaded = await self._repo_call(
                server, "rooms", ("room", "Room"), room.id, default=None
            )
            if reloaded is not None:
                room = reloaded
            return gh.json_response(await self.view(server, room))
        return gh.json_response({"error": "method not allowed"}, 405)

    async def requirement(self, request: Request, server: Any) -> Response:
        from hhcortex.domain import constants, models

        room, space, denied = await self.load_space(request, server, True)
        if denied is not None:
            return denied
        existing = await self.requirement_of(server, space)
        if existing is not None:
            return gh.json_response(
                {"error": f"这个会话已经关联了需求 #{existing.get('number', 0)}"}, 409
            )
        raw, err = await _read_json(request)
        if err is not None:
            return err
        raw = raw or {}
        title, err_resp = _str_field(raw, "title")
        if err_resp is not None:
            return err_resp
        description, err_resp = _str_field(raw, "description")
        if err_resp is not None:
            return err_resp
        priority, err_resp = _str_field(raw, "priority")
        if err_resp is not None:
            return err_resp
        title = (title or "").strip()
        description = (description or "").strip()
        priority = priority or ""
        if title == "" or len(title) > 200:
            return gh.json_response({"error": "需求标题需要 1 到 200 个字"}, 400)
        if len(description) > 8000:
            return gh.json_response({"error": "需求描述不能超过 8000 个字"}, 400)
        if priority == "":
            priority = "medium"
        if priority not in ISSUE_PRIORITIES:
            return gh.json_response(
                {"error": "优先级只能是 urgent、high、medium 或 low"}, 400
            )
        rooms_handler = self._rooms_handler(server)
        user_id, author = await rooms_handler.room_actor(request, server)
        try:
            issue = await self.create_issue(
                server, room, title, description, priority, user_id, author
            )
        except Exception as exc:
            return gh.respond(exc)
        space.issue_id = str(getattr(issue, "id", "") or "")
        try:
            await self.save_space(server, room, space)
        except Exception as exc:
            return gh.respond(exc)
        try:
            await self.post_message(
                server,
                room,
                models.ChatMessage(
                    user_id=user_id,
                    author=author,
                    kind=constants.ChatKindMilestone,
                    issue_id=issue.id,
                    issue_number=int(getattr(issue, "number", 0) or 0),
                    issue_title=getattr(issue, "title", ""),
                    body=(
                        f"建了需求 #{int(getattr(issue, 'number', 0) or 0)}"
                        f"「{getattr(issue, 'title', '')}」"
                    ),
                ),
            )
        except Exception:
            pass
        return gh.json_response(await self.view(server, room), 201)

    async def create_issue(
        self,
        server: Any,
        room: Any,
        title: str,
        description: str,
        priority: str,
        user_id: int,
        author: str,
    ) -> Any:
        from hhcortex.domain import models

        issue = models.Issue(
            id=new_chat_id("iss"),
            project_id=str(getattr(room, "project_id", "") or ""),
            title=title,
            description=description,
            status="todo",
            priority=priority,
            kind="issue",
            source="local",
        )
        if user_id > 0:
            issue.assignee_user_id = user_id
        _append_operation(
            issue,
            models.IssueOperation(
                actor=author,
                actor_user_id=user_id,
                action="create",
                detail="从会话「" + str(getattr(room, "name", "") or "") + "」建需求",
            ),
        )
        await self._repo_call(server, "issues", ("put_issue", "PutIssue"), issue)
        stored = await self._repo_call(
            server, "issues", ("issue", "Issue"), issue.id, default=None
        )
        return stored if stored is not None else issue

    # -- members ------------------------------------------------------------

    async def members(self, request: Request, server: Any) -> Response:
        from hhcortex.domain import models

        method = request.method.upper()
        room, _space, denied = await self.load_space(request, server, method != "GET")
        if denied is not None:
            return denied
        roster = await self.roster_index(
            server, str(getattr(room, "project_id", "") or "")
        )
        if method == "GET":
            ids = sorted(roster.keys())
            roster_list = [
                roster[ident].to_wire() if callable(getattr(roster[ident], "to_wire", None)) else {}
                for ident in ids
            ]
            view = await self.view(server, room)
            return gh.json_response(
                {"members": view.get("members", []), "roster": roster_list}
            )
        if method == "POST":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            raw = raw or {}
            user_id_req, err_resp = _int_field(raw.get("userId"))
            if err_resp is not None:
                return err_resp
            title, err_resp = _str_field(raw, "title")
            if err_resp is not None:
                return err_resp
            assert user_id_req is not None
            member = roster.get(user_id_req)
            if member is None:
                return gh.json_response(
                    {"error": "只能邀请项目成员，请先把 TA 加入项目"}, 400
                )
            rooms_handler = self._rooms_handler(server)
            actor_id, author = await rooms_handler.room_actor(request, server)
            existing_members = await self._repo_call(
                server,
                "spaces",
                ("space_members", "SpaceMembers"),
                room.id,
                default=[],
            )
            existing = any(
                int(getattr(item, "user_id", 0) or 0) == user_id_req
                for item in existing_members or []
            )
            trimmed_title = room_trim(title or "", 20)
            try:
                await self._repo_call(
                    server,
                    "spaces",
                    ("put_space_member", "PutSpaceMember"),
                    models.SpaceMember(
                        space_id=room.id,
                        user_id=user_id_req,
                        name=str(getattr(member, "name", "") or ""),
                        title=trimmed_title,
                        added_by=actor_id,
                    ),
                )
            except Exception as exc:
                return gh.respond(exc)
            if not existing:
                body = "邀请了 " + str(getattr(member, "name", "") or "")
                if trimmed_title != "":
                    body += "（" + trimmed_title + "）"
                try:
                    from hhcortex.domain import constants

                    await self.post_message(
                        server,
                        room,
                        models.ChatMessage(
                            user_id=actor_id,
                            author=author,
                            kind=constants.ChatKindMilestone,
                            body=body,
                        ),
                    )
                except Exception:
                    pass
            return gh.json_response((await self.view(server, room)).get("members", []))
        if method == "DELETE":
            parsed = _parse_int_query(gh.query(request, "userId"))
            if parsed is None or parsed <= 0:
                return gh.json_response({"error": "userId is required"}, 400)
            try:
                await self._repo_call(
                    server,
                    "spaces",
                    ("delete_space_member", "DeleteSpaceMember"),
                    room.id,
                    parsed,
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response((await self.view(server, room)).get("members", []))
        return gh.json_response({"error": "method not allowed"}, 405)

    # -- threads ------------------------------------------------------------

    async def ensure_thread(
        self, request: Request, server: Any, room: Any, title: str, run_id: str
    ) -> tuple[Any, str]:
        from hhcortex.domain import models

        rooms_handler = self._rooms_handler(server)
        user_id, _author = await rooms_handler.room_actor(request, server)
        if run_id != "":
            existing = await self._repo_call(
                server,
                "spaces",
                ("space_run_thread", "SpaceRunThread"),
                room.id,
                run_id,
                default=None,
            )
            if existing is not None:
                return existing, ""
            dispatch = await self._repo_call(
                server,
                "rooms",
                ("dispatch_message", "DispatchMessage"),
                room.id,
                run_id,
                default=None,
            )
            if dispatch is None:
                return models.SpaceThread(), "这个运行不是从当前会话派发的"
            if title == "":
                title = fallback_name(
                    getattr(dispatch, "workflow_name", ""),
                    getattr(dispatch, "workflow_id", ""),
                )
        if title == "" or len(title) > 80:
            return models.SpaceThread(), "子线程标题需要 1 到 80 个字"
        thread = models.SpaceThread(
            id=new_chat_id("thr"),
            space_id=str(getattr(room, "id", "") or ""),
            title=title,
            run_id=run_id,
            created_by=user_id,
        )
        try:
            await self._repo_call(
                server, "spaces", ("put_space_thread", "PutSpaceThread"), thread
            )
        except Exception as exc:
            return thread, str(exc)
        return thread, ""

    async def threads(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        room, _space, denied = await self.load_space(request, server, method != "GET")
        if denied is not None:
            return denied
        if method == "GET":
            return gh.json_response((await self.view(server, room)).get("threads", []))
        if method == "POST":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            raw = raw or {}
            title, err_resp = _str_field(raw, "title")
            if err_resp is not None:
                return err_resp
            run_id, err_resp = _str_field(raw, "runId")
            if err_resp is not None:
                return err_resp
            message_id, err_resp = _str_field(raw, "messageId")
            if err_resp is not None:
                return err_resp
            title = title or ""
            run_id = run_id or ""
            message_id = message_id or ""
            trimmed_message_id = message_id.strip()
            if trimmed_message_id != "":
                origin = await self._repo_call(
                    server,
                    "rooms",
                    ("message", "Message"),
                    room.id,
                    trimmed_message_id,
                    default=None,
                )
                if origin is None or str(getattr(origin, "thread_id", "") or "") != "":
                    return gh.json_response(
                        {"error": "只能从主线消息开子线程"}, 400
                    )
                existing_threads = await self._repo_call(
                    server,
                    "spaces",
                    ("space_threads", "SpaceThreads"),
                    room.id,
                    default=[],
                )
                for item in existing_threads or []:
                    if str(getattr(item, "message_id", "") or "") == trimmed_message_id:
                        return gh.json_response(item)
                if title.strip() == "":
                    origin_body = str(getattr(origin, "body", "") or "")
                    title = room_trim(" ".join(origin_body.split()), 40)
            thread, err_text = await self.ensure_thread(
                request, server, room, title.strip(), run_id.strip()
            )
            if err_text != "":
                return gh.json_response({"error": err_text}, 400)
            if message_id != "" and str(getattr(thread, "run_id", "") or "") == "":
                thread.message_id = message_id.strip()
                try:
                    await self._repo_call(
                        server, "spaces", ("put_space_thread", "PutSpaceThread"), thread
                    )
                except Exception as exc:
                    return gh.respond(exc)
            return gh.json_response(thread)
        return gh.json_response({"error": "method not allowed"}, 405)

    # -- messages -----------------------------------------------------------

    async def messages(self, request: Request, server: Any) -> Response:
        from hhcortex.domain import models

        method = request.method.upper()
        room, space, denied = await self.load_space(request, server, method != "GET")
        if denied is not None:
            return denied
        thread_id = gh.query(request, "threadId").strip()
        if method == "GET":
            if thread_id != "":
                thread = await self._repo_call(
                    server,
                    "spaces",
                    ("space_thread", "SpaceThread"),
                    room.id,
                    thread_id,
                    default=None,
                )
                if thread is None:
                    return gh.json_response({"error": "子线程不存在"}, 404)
                history = await self._repo_call(
                    server,
                    "rooms",
                    ("timeline_messages", "TimelineMessages"),
                    room.id,
                    thread_id,
                    200,
                    default=[],
                )
                return gh.json_response(
                    await self.reconcile_ai(server, room, list(history or []))
                )
            messages = await self._repo_call(
                server,
                "rooms",
                ("timeline_messages", "TimelineMessages"),
                room.id,
                "",
                200,
                default=[],
            )
            synced = await self._rooms_handler(server).sync_room_runs(
                server, room, list(messages or [])
            )
            main = [
                item
                for item in synced
                if str(getattr(item, "thread_id", "") or "") == ""
            ]
            return gh.json_response(await self.reconcile_ai(server, room, main))
        if method == "POST":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            raw = raw or {}
            body, err_resp = _str_field(raw, "body")
            if err_resp is not None:
                return err_resp
            to_ai, err_resp = _bool_field(raw.get("toAi"))
            if err_resp is not None:
                return err_resp
            req_thread_id, err_resp = _str_field(raw, "threadId")
            if err_resp is not None:
                return err_resp
            model, err_resp = _str_field(raw, "model")
            if err_resp is not None:
                return err_resp
            approval_mode, err_resp = _str_field(raw, "approvalMode")
            if err_resp is not None:
                return err_resp
            ai_session_id, err_resp = _str_field(raw, "aiSessionId")
            if err_resp is not None:
                return err_resp
            attachments_raw = raw.get("attachments")
            attachment_ids: list[str] = []
            if attachments_raw is not None:
                if not isinstance(attachments_raw, list):
                    return _invalid_body()
                for entry in attachments_raw:
                    if not isinstance(entry, dict):
                        return _invalid_body()
                    ident, err_resp = _str_field(entry, "id")
                    if err_resp is not None:
                        return err_resp
                    attachment_ids.append(ident or "")
            body = (body or "").strip()
            if body == "" and len(attachment_ids) == 0:
                return gh.json_response({"error": "消息不能为空"}, 400)
            if len(attachment_ids) > 8:
                return gh.json_response(
                    {"error": "一条消息最多附加 8 个文件"}, 400
                )
            if len(body) > 4000:
                return gh.json_response({"error": "消息不能超过 4000 个字"}, 400)
            req_thread_id = (req_thread_id or "").strip()
            if req_thread_id != "":
                thread = await self._repo_call(
                    server,
                    "spaces",
                    ("space_thread", "SpaceThread"),
                    room.id,
                    req_thread_id,
                    default=None,
                )
                if thread is None:
                    return gh.json_response({"error": "子线程不存在"}, 404)
            rooms_handler = self._rooms_handler(server)
            user_id, author = await rooms_handler.room_actor(request, server)
            attachments: list[Any] = []
            for ident in attachment_ids:
                record, _path, load_err = load_workbench_attachment(user_id, ident)
                if (
                    user_id == 0
                    or load_err is not None
                    or record.project_id != str(getattr(room, "project_id", "") or "")
                ):
                    return gh.json_response(
                        {"error": "附件不存在或不属于当前用户和项目，请重新上传"}, 400
                    )
                attachments.append(record.to_assistant_attachment())
            message = models.ChatMessage(
                user_id=user_id,
                author=author,
                kind="text",
                body=body,
                thread_id=req_thread_id,
                to_ai=bool(to_ai),
                attachments=attachments,
            )
            try:
                message = await self.post_message(server, room, message)
            except Exception as exc:
                return gh.respond(exc)
            out: dict[str, Any] = {"message": message}
            if to_ai:
                out["reply"] = await self.ask_ai(
                    request,
                    server,
                    room,
                    space,
                    message,
                    (model or "").strip(),
                    (approval_mode or "").strip(),
                    (ai_session_id or "").strip(),
                )
            return gh.json_response(out, 201)
        return gh.json_response({"error": "method not allowed"}, 405)

    # -- attachment streaming ----------------------------------------------

    async def attachment(self, request: Request, server: Any) -> Response:
        room, _space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        attachment_id = str((request.path_params or {}).get("attachmentId") or "")
        if not valid_workbench_attachment_id(attachment_id):
            return gh.json_response({"error": "附件不存在"}, 404)
        message = await self._repo_call(
            server,
            "rooms",
            ("message_with_attachment", "MessageWithAttachment"),
            room.id,
            attachment_id,
            default=None,
        )
        if message is None:
            return gh.json_response({"error": "附件不在这个会话里"}, 404)
        record, handle, open_err = open_workbench_attachment(
            int(getattr(message, "user_id", 0) or 0), attachment_id
        )
        if open_err is not None or handle is None:
            return gh.json_response({"error": "附件不存在"}, 404)
        try:
            try:
                info = os_fstat(handle)
            except OSError:
                return gh.json_response({"error": "附件不存在"}, 404)
            if not stat.S_ISREG(info.st_mode) or record.project_id != str(
                getattr(room, "project_id", "") or ""
            ):
                return gh.json_response({"error": "附件不存在"}, 404)
            try:
                content = handle.read()
            except OSError:
                return gh.json_response({"error": "附件不存在"}, 404)
            mtime = info.st_mtime
        finally:
            try:
                handle.close()
            except OSError:
                pass
        disposition = "attachment"
        if (
            record.mime_type.startswith("image/")
            and record.mime_type != "image/svg+xml"
            and gh.query(request, "download") == ""
        ):
            disposition = "inline"
        headers = {
            "content-type": record.mime_type,
            "cache-control": "private, max-age=86400",
            "content-disposition": format_media_type(
                disposition, {"filename": record.name}
            ),
            "accept-ranges": "bytes",
            "last-modified": email.utils.formatdate(mtime, usegmt=True),
        }
        return Response(content=content, status_code=200, headers=headers)


def os_fstat(handle: Any) -> Any:
    import os

    return os.fstat(handle.fileno())


def ensure_handler(server: Any) -> SpacesHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("spaces")
    if isinstance(existing, SpacesHandlers):
        return existing
    attr = getattr(server, "spaces_handler", None)
    if isinstance(attr, SpacesHandlers):
        handlers["spaces"] = attr
        return attr
    handler = SpacesHandlers(server)
    handlers["spaces"] = handler
    try:
        server.spaces_handler = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> SpacesHandlers:
    handler = ensure_handler(server)
    rooms_handler = rooms.ensure_handler(server)
    server.get("/api/spaces", handler.spaces)
    server.post("/api/spaces", handler.spaces)
    server.get("/api/spaces/:id", handler.space)
    server.patch("/api/spaces/:id", handler.space)
    server.post("/api/spaces/:id/requirement", handler.requirement)
    server.get("/api/spaces/:id/messages", handler.messages)
    server.post("/api/spaces/:id/messages", handler.messages)
    server.get("/api/spaces/:id/members", handler.members)
    server.post("/api/spaces/:id/members", handler.members)
    server.delete("/api/spaces/:id/members", handler.members)
    server.get("/api/spaces/:id/threads", handler.threads)
    server.post("/api/spaces/:id/threads", handler.threads)
    server.get("/api/spaces/:id/artifacts", handler.artifacts)
    server.post("/api/spaces/:id/artifacts", handler.artifacts)
    server.get("/api/spaces/:id/artifacts/:artifactId", handler.artifact)
    server.put("/api/spaces/:id/artifacts/:artifactId", handler.artifact)
    server.delete("/api/spaces/:id/artifacts/:artifactId", handler.artifact)
    server.get("/api/spaces/:id/artifacts/:artifactId/raw", handler.artifact_raw)
    server.get(
        "/api/spaces/:id/artifacts/:artifactId/revisions", handler.artifact_revisions
    )
    server.get(
        "/api/spaces/:id/artifacts/:artifactId/revisions/:version",
        handler.artifact_revisions,
    )
    server.get("/api/spaces/:id/catalog", handler.catalog)
    server.get("/api/spaces/:id/attachments/:attachmentId", handler.attachment)
    server.get("/api/spaces/:id/lanes", handler.lane_list)
    server.get("/api/spaces/:id/lanes/:runId", handler.lane)
    server.post("/api/spaces/:id/sops", handler.start_sops)
    server.post("/api/spaces/:id/decisions", rooms_handler.decide)
    server.post("/api/spaces/:id/flows", handler.save_flow)
    server.get("/api/spaces/:id/usage", handler.usage)
    return handler


# Re-export helpers used by tests and sibling space modules.
__all__ = [
    "SpacesHandlers",
    "ensure_handler",
    "register_routes",
]