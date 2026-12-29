"""Collaboration rooms and live room run projections."""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import hashlib
import secrets
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

ROOM_MAX_SOPS = 5
ROOM_RUN_WATCH_LIMIT = 12
ROOM_RUN_CACHE_SIZE = 512
ROOM_RUN_CACHE_FLOOR = 256


def _utc_now() -> dt.datetime:
    """Naive UTC matching the repository's ``time.Now().UTC()`` convention."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _naive_utc(value: Any) -> dt.datetime | None:
    if not isinstance(value, dt.datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _is_zero_time(value: Any) -> bool:
    when = _naive_utc(value)
    return when is None or when.year <= 1


def _random_id() -> str:
    return secrets.token_urlsafe(12)


def _base36(number: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if number == 0:
        return "0"
    negative = number < 0
    number = abs(number)
    out: list[str] = []
    while number:
        number, rem = divmod(number, 36)
        out.append(digits[rem])
    text = "".join(reversed(out))
    return "-" + text if negative else text


def new_chat_id(prefix: str) -> str:
    suffix = _random_id().replace("-", "").replace("_", "")
    return prefix + "-" + _base36(time.time_ns()) + "-" + suffix


def fallback_name(name: Any, ident: Any) -> str:
    text = str(name or "")
    if text.strip() != "":
        return text
    return str(ident or "")


def catalog_visible(owner_project: str, shared: bool, project_id: str) -> bool:
    try:
        from hhcortex.domain import project as project_domain

        return bool(project_domain.catalog_visible(owner_project, shared, project_id))
    except Exception:
        owner = (owner_project or "").strip()
        return owner == "" or owner == (project_id or "").strip() or bool(shared)


def terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status as _fn

        return bool(_fn(status))
    except Exception:
        return (status or "").strip() in ("succeeded", "failed", "cancelled")


def room_progress_id(*parts: str) -> str:
    digest = hashlib.sha1("\x00".join(parts).encode("utf-8")).hexdigest()
    return "prog-" + digest[:20]


def room_trim(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def first_time(*values: Any) -> dt.datetime:
    for value in values:
        when = _naive_utc(value)
        if when is not None and when.year > 1:
            return when
    return _utc_now()


def room_target(workflow_id: str, workflow_name: str, agent_id: str, agent_name: str) -> tuple[str, str, str]:
    if workflow_id != "" and agent_id != "":
        return (
            "both",
            workflow_id,
            "LOOP「" + fallback_name(workflow_name, workflow_id) + "」和角色「"
            + fallback_name(agent_name, agent_id) + "」",
        )
    if workflow_id != "":
        return ("sop", workflow_id, "LOOP「" + fallback_name(workflow_name, workflow_id) + "」")
    return ("role", agent_id, "角色「" + fallback_name(agent_name, agent_id) + "」")


def room_dispatch_target(workflow_ids: list[str], workflow_names: list[str]) -> tuple[str, str, str]:
    typ, ident, name = room_target(workflow_ids[0], workflow_names[0], "", "")
    if len(workflow_ids) > 1:
        quoted = [
            "「" + fallback_name(workflow_name, workflow_ids[index]) + "」"
            for index, workflow_name in enumerate(workflow_names)
        ]
        typ, name = "multi", "LOOP" + "、".join(quoted)
    return typ, ident, name


def room_reject_target(workflow: Any, node_id: str) -> str:
    for node in getattr(workflow, "nodes", None) or []:
        if getattr(node, "id", "") == node_id and str(getattr(node, "reject_to", "") or "").strip() != "":
            return str(getattr(node, "reject_to", "") or "")
    sources: list[str] = []
    for edge in getattr(workflow, "edges", None) or []:
        source = str(getattr(edge, "source", "") or "")
        if getattr(edge, "target", "") == node_id and source != node_id:
            sources.append(source)
    if not sources:
        return ""
    sources.sort()
    return sources[0]


@dataclasses.dataclass
class RoomIssueRequest:
    title: str = ""
    description: str = ""
    workflow_id: str = ""
    workflow_ids: list[str] = dataclasses.field(default_factory=list)
    agent_id: str = ""
    issue_id: str = ""


@dataclasses.dataclass
class RoomIssueResult:
    message: Any = None
    messages: list[Any] = dataclasses.field(default_factory=list)
    issue: Any = None
    task: Any = None
    tasks: list[Any] = dataclasses.field(default_factory=list)
    dispatch_error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out["message"] = self.message
        if self.messages:
            out["messages"] = list(self.messages)
        out["issue"] = self.issue
        if self.task is not None:
            out["task"] = self.task
        if self.tasks:
            out["tasks"] = list(self.tasks)
        if self.dispatch_error != "":
            out["dispatchError"] = self.dispatch_error
        return out


def room_workflow_ids(req: RoomIssueRequest) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in [req.workflow_id, *req.workflow_ids]:
        ident = str(raw or "").strip()
        if ident == "" or ident in seen:
            continue
        seen.add(ident)
        out.append(ident)
    return out


def actor_label(user: Any) -> tuple[str, int]:
    if user is None:
        return "", 0
    user_id = int(getattr(user, "id", 0) or 0)
    name = str(getattr(user, "login_name", "") or "").strip()
    chinese = str(getattr(user, "chinese_name", "") or "").strip()
    if name != "" and chinese != "":
        return name + "(" + chinese + ")", user_id
    if chinese != "":
        return chinese, user_id
    return name, user_id


def _store_of(server: Any) -> Any:
    if server is None:
        return None
    store = getattr(server, "store", None)
    if store is not None:
        return store
    return getattr(server, "repo", None)


def _subrepo(store: Any, name: str) -> Any:
    if store is None:
        return None
    return getattr(store, name, None)


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(*args))
    return default


def _rune_len(value: str) -> int:
    return len(value)


async def _read_json(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
    try:
        raw = await gh.decode(request)
    except gh.HTTPError as err:
        return None, gh.respond(err)
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, gh.json_response({"error": "invalid request body"}, 400)
    return raw, None


def _str_field(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _parse_issue_request(raw: dict[str, Any]) -> tuple[RoomIssueRequest | None, Response | None]:
    workflow_ids_raw = raw.get("workflowIds")
    workflow_ids: list[str] = []
    if workflow_ids_raw is not None:
        if not isinstance(workflow_ids_raw, list) or any(not isinstance(item, str) for item in workflow_ids_raw):
            return None, gh.json_response({"error": "invalid request body"}, 400)
        workflow_ids = list(workflow_ids_raw)
    return (
        RoomIssueRequest(
            title=_str_field(raw, "title"),
            description=_str_field(raw, "description"),
            workflow_id=_str_field(raw, "workflowId"),
            workflow_ids=workflow_ids,
            agent_id=_str_field(raw, "agentId"),
            issue_id=_str_field(raw, "issueId"),
        ),
        None,
    )


class _RoomRunCache:
    """Last RunView of runs that rooms are watching, keyed and invalidated by revision."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[int, Any]] = {}

    def get(self, ident: str, revision: int) -> Any | None:
        entry = self.entries.get(ident)
        if entry is None or entry[0] != revision:
            return None
        return entry[1]

    def put(self, ident: str, run: Any) -> None:
        if ident not in self.entries and len(self.entries) >= ROOM_RUN_CACHE_SIZE:
            for key in list(self.entries.keys()):
                del self.entries[key]
                if len(self.entries) < ROOM_RUN_CACHE_FLOOR:
                    break
        self.entries[ident] = (int(getattr(run, "revision", 0) or 0), run)


def _public_task(task: Any) -> Any:
    copied = copy.copy(task)
    try:
        from hhcortex.domain import project as project_domain

        repository = getattr(copied, "repository", None)
        if repository is not None:
            copied.repository = project_domain.public_repository_context(repository)
    except Exception:
        pass
    return copied


def _chat_message_copy(message: Any) -> Any:
    return copy.deepcopy(message)


def room_run_progress(message: Any, run: Any) -> None:
    snapshot = getattr(run, "workflow_snapshot", None)
    nodes = list(getattr(snapshot, "nodes", None) or [])
    message.run_status = str(getattr(run, "status", "") or "")
    message.run_total = len(nodes)
    message.run_completed = 0
    message.run_current = []
    run_nodes = getattr(run, "nodes", None) or {}
    for node in nodes:
        node_run = run_nodes.get(getattr(node, "id", ""))
        if node_run is None:
            continue
        status = str(getattr(node_run, "status", "") or "")
        if status == "succeeded":
            message.run_completed += 1
        elif status in ("running", "waiting_approval", "pending_input"):
            message.run_current.append(
                fallback_name(getattr(node, "name", ""), getattr(node, "id", ""))
            )


def room_approval_resolved(message: Any, run: Any) -> bool:
    node_run = (getattr(run, "nodes", None) or {}).get(getattr(message, "node_id", ""))
    return (
        node_run is None
        or str(getattr(node_run, "status", "") or "") != "waiting_approval"
        or int(getattr(node_run, "attempt", 0) or 0) != int(getattr(message, "attempt", 0) or 0)
        or terminal_run_status(str(getattr(run, "status", "") or ""))
    )


def room_run_messages(
    room: Any,
    dispatch: Any,
    run: Any,
    agent_name: Any,
) -> list[Any]:
    from hhcortex.domain import constants, models

    snapshot = getattr(run, "workflow_snapshot", None)
    run_id = str(getattr(run, "id", "") or "")
    wf_name = fallback_name(
        getattr(dispatch, "workflow_name", ""),
        fallback_name(
            getattr(snapshot, "name", "") if snapshot is not None else "",
            getattr(run, "workflow_id", ""),
        ),
    )
    base = models.ChatMessage(
        room_id=getattr(room, "id", ""),
        issue_id=getattr(dispatch, "issue_id", ""),
        issue_number=int(getattr(dispatch, "issue_number", 0) or 0),
        issue_title=getattr(dispatch, "issue_title", ""),
        run_id=run_id,
        workflow_id=getattr(run, "workflow_id", ""),
        workflow_name=wf_name,
    )
    out: list[Any] = []
    run_nodes = getattr(run, "nodes", None) or {}
    for node in getattr(snapshot, "nodes", None) or []:
        node_id = str(getattr(node, "id", "") or "")
        node_run = run_nodes.get(node_id)
        if node_run is None:
            continue
        author = "LOOP「" + wf_name + "」"
        agent_id = str(getattr(node, "agent_id", "") or "").strip()
        if getattr(node, "type", "") == "agent" and agent_id != "":
            name = agent_name(agent_id)
            if name != "":
                author = name
        msg = copy.deepcopy(base)
        msg.author = author
        msg.node_id = node_id
        msg.node_name = fallback_name(getattr(node, "name", ""), node_id)
        msg.node_status = str(getattr(node_run, "status", "") or "")
        attempt = int(getattr(node_run, "attempt", 0) or 0)
        msg.attempt = attempt
        status = msg.node_status
        if status == "succeeded":
            continue
        if status == "failed":
            msg.id = room_progress_id(run_id, node_id, "failed", str(attempt))
            msg.kind = constants.ChatKindProgress
            msg.body = "「" + msg.node_name + "」失败"
            error_text = room_trim(getattr(node_run, "error", ""), 280)
            if error_text != "":
                msg.body += "：" + error_text
            msg.created_at = first_time(
                getattr(node_run, "finished_at", None),
                getattr(node_run, "started_at", None),
                getattr(run, "updated_at", None),
            )
        elif status == "waiting_approval":
            msg.id = room_progress_id(run_id, node_id, "approval", str(attempt))
            msg.kind = constants.ChatKindApproval
            msg.author = "LOOP「" + wf_name + "」"
            msg.body = "「" + msg.node_name + "」等待审批，可以直接在群里批准"
            if room_reject_target(snapshot, node_id) != "":
                msg.body += "或打回"
            msg.created_at = first_time(
                getattr(node_run, "started_at", None), getattr(run, "updated_at", None)
            )
        else:
            continue
        out.append(msg)
    run_status = str(getattr(run, "status", "") or "")
    if terminal_run_status(run_status):
        msg = copy.deepcopy(base)
        msg.id = room_progress_id(run_id, "", "final", run_status)
        msg.kind = constants.ChatKindProgress
        msg.author = "LOOP「" + wf_name + "」"
        msg.node_status = run_status
        msg.body = {
            "succeeded": "运行完成",
            "failed": "运行失败",
            "cancelled": "运行已取消",
        }.get(run_status, "")
        msg.created_at = first_time(getattr(run, "updated_at", None))
        out.append(msg)
    floor = _naive_utc(getattr(dispatch, "created_at", None))
    for index, message in enumerate(out):
        created = _naive_utc(getattr(message, "created_at", None))
        if floor is not None and floor.year > 1 and (created is None or created <= floor):
            message.created_at = floor + dt.timedelta(milliseconds=index + 1)
        floor = _naive_utc(getattr(message, "created_at", None))
    return out


class RoomsHandlers:
    """Handler group for collaboration rooms and room-side run decisions."""

    def __init__(self, server: Any) -> None:
        self.server = server
        self.run_cache = _RoomRunCache()

    @property
    def store(self) -> Any:
        return _store_of(self.server)

    def _store(self, server: Any) -> Any:
        store = _store_of(server)
        return store if store is not None else self.store

    # -- access / identity --------------------------------------------------

    async def room_access(
        self, request: Request, server: Any, project_id: str, write: bool
    ) -> Response | None:
        current = await ac.request_user(request, True, server)
        if current is None:
            if ac.auth_required():
                return gh.json_response({"error": "authentication required"}, 401)
            return None
        if await ac.is_platform_admin(request, server):
            return None
        store = self._store(server)
        project = await _call(_subrepo(store, "projects"), ("project", "Project"), project_id, default=None)
        if project is None:
            return gh.json_response({"error": "project not found"}, 404)
        owner_id = int(getattr(project, "owner_id", 0) or 0)
        members = list(getattr(project, "members", None) or [])
        if owner_id <= 0 and len(members) == 0:
            return None
        _, user_id = actor_label(current)
        if user_id > 0 and owner_id == user_id:
            return None
        for member in members:
            if user_id > 0 and int(getattr(member, "user_id", 0) or 0) == user_id:
                role = str(getattr(member, "role", "") or "").strip().lower()
                if write and role == "viewer":
                    return gh.json_response({"error": "只读成员不能在群里发言或派单"}, 403)
                return None
        return gh.json_response({"error": "你不是该项目成员，不能访问协作群"}, 403)

    async def room_actor(self, request: Request, server: Any) -> tuple[int, str]:
        current = await ac.request_user(request, True, server)
        if current is None:
            return 0, "群成员"
        name, user_id = actor_label(current)
        if name == "":
            name = "群成员"
        return user_id, name

    async def project_roster(self, server: Any, project_id: str) -> list[Any]:
        from hhcortex.domain import models

        members: list[Any] = []
        store = self._store(server)
        project = await _call(_subrepo(store, "projects"), ("project", "Project"), project_id, default=None)
        if project is None:
            return members
        seen: set[int] = set()

        async def add(ident: int, role: str) -> None:
            if ident <= 0 or ident in seen:
                return
            user = await _call(_subrepo(store, "users"), ("user", "User"), ident, default=None)
            if user is None:
                return
            seen.add(ident)
            name = str(getattr(user, "login_name", "") or "").strip()
            chinese = str(getattr(user, "chinese_name", "") or "").strip()
            if chinese != "" and name != "":
                name = name + "(" + chinese + ")"
            elif chinese != "":
                name = chinese
            members.append(models.ChatMember(user_id=ident, name=name, role=role))

        await add(int(getattr(project, "owner_id", 0) or 0), "owner")
        for member in getattr(project, "members", None) or []:
            await add(int(getattr(member, "user_id", 0) or 0), str(getattr(member, "role", "") or ""))
        return members

    async def room_view(self, server: Any, room: Any) -> Any:
        from hhcortex.domain import models

        members = await self.project_roster(server, str(getattr(room, "project_id", "") or ""))
        return models.ChatRoomView(
            id=getattr(room, "id", ""),
            project_id=getattr(room, "project_id", ""),
            name=getattr(room, "name", ""),
            created_by=int(getattr(room, "created_by", 0) or 0),
            created_at=getattr(room, "created_at", None),
            updated_at=getattr(room, "updated_at", None),
            members=members,
        )

    async def room_views(self, server: Any, rooms: list[Any]) -> list[Any]:
        from hhcortex.domain import models

        rosters: dict[str, list[Any]] = {}
        out: list[Any] = []
        for room in rooms:
            project_id = str(getattr(room, "project_id", "") or "")
            members = rosters.get(project_id)
            if members is None:
                members = await self.project_roster(server, project_id)
                rosters[project_id] = members
            out.append(
                models.ChatRoomView(
                    id=getattr(room, "id", ""),
                    project_id=getattr(room, "project_id", ""),
                    name=getattr(room, "name", ""),
                    created_by=int(getattr(room, "created_by", 0) or 0),
                    created_at=getattr(room, "created_at", None),
                    updated_at=getattr(room, "updated_at", None),
                    members=members,
                )
            )
        return out

    async def touch_room(self, server: Any, room: Any) -> None:
        room.updated_at = _utc_now()
        try:
            await _call(_subrepo(self._store(server), "rooms"), ("put_room", "PutRoom"), room)
        except Exception:
            pass

    async def _room(self, server: Any, room_id: str) -> Any | None:
        return await _call(
            _subrepo(self._store(server), "rooms"), ("room", "Room"), room_id, default=None
        )

    # -- room routes --------------------------------------------------------

    async def rooms(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        if method == "GET":
            project_id = gh.query(request, "projectId").strip()
            if project_id == "":
                return gh.json_response({"error": "projectId is required"}, 400)
            store = self._store(server)
            project = await _call(
                _subrepo(store, "projects"), ("project", "Project"), project_id, default=None
            )
            if project is None:
                return gh.json_response({"error": "project not found"}, 404)
            denied = await self.room_access(request, server, project_id, False)
            if denied is not None:
                return denied
            rooms = await _call(
                _subrepo(store, "rooms"), ("rooms", "Rooms"), project_id, default=[]
            )
            return gh.json_response(await self.room_views(server, list(rooms or [])))
        if method == "POST":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            project_id = _str_field(raw, "projectId").strip()
            name = _str_field(raw, "name").strip()
            if project_id == "" or name == "":
                return gh.json_response({"error": "projectId and name are required"}, 400)
            store = self._store(server)
            project = await _call(
                _subrepo(store, "projects"), ("project", "Project"), project_id, default=None
            )
            if project is None:
                return gh.json_response({"error": "project not found"}, 400)
            if _rune_len(name) > 80:
                return gh.json_response({"error": "群名称不能超过 80 个字"}, 400)
            denied = await self.room_access(request, server, project_id, True)
            if denied is not None:
                return denied
            user_id, _author = await self.room_actor(request, server)
            from hhcortex.domain import models

            room = models.ChatRoom(
                id=new_chat_id("room"), project_id=project_id, name=name, created_by=user_id
            )
            try:
                await _call(_subrepo(store, "rooms"), ("put_room", "PutRoom"), room)
            except Exception as exc:
                return gh.respond(exc)
            stored = await self._room(server, room.id)
            return gh.json_response(await self.room_view(server, stored or room), 201)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def room(self, request: Request, server: Any) -> Response:
        room_id = str((request.path_params or {}).get("id") or "")
        room = await self._room(server, room_id)
        if room is None:
            return gh.json_response({"error": "room not found"}, 404)
        method = request.method.upper()
        if method == "GET":
            denied = await self.room_access(
                request, server, str(getattr(room, "project_id", "") or ""), False
            )
            if denied is not None:
                return denied
            return gh.json_response(await self.room_view(server, room))
        if method == "PATCH":
            denied = await self.room_access(
                request, server, str(getattr(room, "project_id", "") or ""), True
            )
            if denied is not None:
                return denied
            raw, err = await _read_json(request)
            if err is not None:
                return err
            name = _str_field(raw, "name").strip()
            if name == "":
                return gh.json_response({"error": "群名称不能为空"}, 400)
            if _rune_len(name) > 80:
                return gh.json_response({"error": "群名称不能超过 80 个字"}, 400)
            room.name = name
            store = self._store(server)
            try:
                await _call(_subrepo(store, "rooms"), ("put_room", "PutRoom"), room)
            except Exception as exc:
                return gh.respond(exc)
            stored = await self._room(server, room.id)
            return gh.json_response(await self.room_view(server, stored or room))
        return gh.json_response({"error": "method not allowed"}, 405)

    async def messages(self, request: Request, server: Any) -> Response:
        room_id = str((request.path_params or {}).get("id") or "")
        room = await self._room(server, room_id)
        if room is None:
            return gh.json_response({"error": "room not found"}, 404)
        method = request.method.upper()
        denied = await self.room_access(
            request, server, str(getattr(room, "project_id", "") or ""), method != "GET"
        )
        if denied is not None:
            return denied
        store = self._store(server)
        if method == "GET":
            messages = await _call(
                _subrepo(store, "rooms"), ("messages", "Messages"), room.id, 200, default=[]
            )
            synced = await self.sync_room_runs(server, room, list(messages or []))
            return gh.json_response(synced)
        if method == "POST":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            body = _str_field(raw, "body").strip()
            if body == "":
                return gh.json_response({"error": "消息不能为空"}, 400)
            if _rune_len(body) > 4000:
                return gh.json_response({"error": "消息不能超过 4000 个字"}, 400)
            user_id, author = await self.room_actor(request, server)
            from hhcortex.domain import models

            msg = models.ChatMessage(
                id=new_chat_id("msg"),
                room_id=room.id,
                user_id=user_id,
                author=author,
                kind="text",
                body=body,
                created_at=_utc_now(),
            )
            try:
                await _call(_subrepo(store, "rooms"), ("put_message", "PutMessage"), msg)
            except Exception as exc:
                return gh.respond(exc)
            await self.touch_room(server, room)
            return gh.json_response(msg, 201)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def create_issue(self, request: Request, server: Any) -> Response:
        if request.method.upper() != "POST":
            return gh.json_response({"error": "method not allowed"}, 405)
        room_id = str((request.path_params or {}).get("id") or "")
        room = await self._room(server, room_id)
        if room is None:
            return gh.json_response({"error": "room not found"}, 404)
        denied = await self.room_access(
            request, server, str(getattr(room, "project_id", "") or ""), True
        )
        if denied is not None:
            return denied
        raw, err = await _read_json(request)
        if err is not None:
            return err
        req, parse_err = _parse_issue_request(raw)
        if parse_err is not None:
            return parse_err
        result, dispatch_err = await self.dispatch_room_issue(request, server, room, req)
        if dispatch_err is not None:
            return dispatch_err
        return gh.json_response(result, 201)

    async def dispatch_room_issue(
        self, request: Request, server: Any, room: Any, req: RoomIssueRequest
    ) -> tuple[RoomIssueResult | None, Response | None]:
        if _rune_len(req.title) > 200 or _rune_len(req.description) > 8000:
            return None, gh.json_response({"error": "标题或描述过长"}, 400)
        req.title = req.title.strip()
        req.description = req.description.strip()
        workflow_ids = room_workflow_ids(req)
        if req.title == "" and req.issue_id.strip() == "":
            return None, gh.json_response({"error": "title is required"}, 400)
        if len(workflow_ids) == 0:
            return None, gh.json_response({"error": "请选择要派发的 LOOP"}, 400)
        if len(workflow_ids) > ROOM_MAX_SOPS:
            return None, gh.json_response(
                {"error": f"一次最多派给 {ROOM_MAX_SOPS} 条 LOOP"}, 400
            )
        store = self._store(server)
        catalog = _subrepo(store, "catalog")
        room_project_id = str(getattr(room, "project_id", "") or "")
        workflow_names: list[str] = []
        for ident in workflow_ids:
            wf = await _call(catalog, ("workflow", "Workflow"), ident, default=None)
            if wf is None or (
                not bool(getattr(wf, "generic", False))
                and not catalog_visible(
                    str(getattr(wf, "project_id", "") or ""),
                    bool(getattr(wf, "shared", False)),
                    room_project_id,
                )
            ):
                return None, gh.json_response({"error": "LOOP 不存在或不属于当前项目"}, 400)
            workflow_names.append(str(getattr(wf, "name", "") or ""))
        user_id, author = await self.room_actor(request, server)
        issue_id = req.issue_id.strip()
        if issue_id != "":
            existing = await _call(
                _subrepo(store, "issues"), ("issue", "Issue"), issue_id, default=None
            )
            if existing is None or str(getattr(existing, "project_id", "") or "") != room_project_id:
                return None, gh.json_response({"error": "需求不存在或不属于当前项目"}, 400)
            return await self.dispatch_to_issue(
                request,
                server,
                room,
                existing,
                req.description,
                workflow_ids,
                workflow_names,
                user_id,
                author,
            )
        from hhcortex.domain import models

        issue = models.Issue(
            id=new_chat_id("iss"),
            project_id=room_project_id,
            title=req.title,
            description=req.description,
            status="todo",
            priority="medium",
            kind="issue",
            source="local",
            workflow_id=workflow_ids[0],
        )
        if user_id > 0:
            issue.assignee_user_id = user_id
        _typ, _ident, target_name = room_dispatch_target(workflow_ids, workflow_names)
        _append_operation(
            issue,
            models.IssueOperation(
                actor=author,
                actor_user_id=user_id,
                action="create",
                detail="从协作群「" + str(getattr(room, "name", "") or "") + "」建单，派给" + target_name,
            ),
        )
        try:
            await _call(_subrepo(store, "issues"), ("put_issue", "PutIssue"), issue)
        except Exception as exc:
            return None, gh.respond(exc)
        stored = await _call(
            _subrepo(store, "issues"), ("issue", "Issue"), issue.id, default=None
        )
        return await self.dispatch_to_issue(
            request,
            server,
            room,
            stored or issue,
            req.description,
            workflow_ids,
            workflow_names,
            user_id,
            author,
        )

    async def dispatch_to_issue(
        self,
        request: Request,
        server: Any,
        room: Any,
        stored: Any,
        description: str,
        workflow_ids: list[str],
        workflow_names: list[str],
        user_id: int,
        author: str,
    ) -> tuple[RoomIssueResult | None, Response | None]:
        from hhcortex.domain import constants, models

        target_type, target_id, target_name = room_dispatch_target(workflow_ids, workflow_names)
        result = RoomIssueResult(issue=stored)
        base = models.ChatMessage(
            room_id=room.id,
            user_id=user_id,
            author=author,
            kind=constants.ChatKindDispatch,
            issue_id=stored.id,
            issue_number=int(getattr(stored, "number", 0) or 0),
            issue_title=getattr(stored, "title", ""),
            target_type=target_type,
            target_id=target_id,
            target_name=target_name,
        )
        messages: list[Any] = []
        errs: list[str] = []
        store = self._store(server)
        for index, wf_id in enumerate(workflow_ids):
            msg = _chat_message_copy(base)
            msg.id = new_chat_id("msg")
            msg.created_at = _utc_now()
            msg.lane = index
            msg.workflow_id = wf_id
            msg.workflow_name = workflow_names[index]
            if index == 0:
                msg.body = description
            try:
                task = await self._dispatch_issue(
                    request, server, stored.id, wf_id, user_id, str(getattr(stored, "project_id", "") or "")
                )
            except Exception as exc:
                msg.dispatch_error = str(exc)
                errs.append("「" + fallback_name(workflow_names[index], wf_id) + "」" + str(exc))
            else:
                msg.task_id = str(getattr(task, "id", "") or "")
                msg.run_id = str(getattr(task, "run_id", "") or "")
                result.tasks.append(_public_task(task))
                wf_name = workflow_names[index]

                def append_dispatch(current: Any, _wf_name: str = wf_name) -> None:
                    _append_operation(
                        current,
                        models.IssueOperation(
                            actor=author,
                            actor_user_id=user_id,
                            action="dispatch",
                            detail="协作群派发 LOOP「" + _wf_name + "」",
                        ),
                    )

                try:
                    await _call(
                        _subrepo(store, "issues"), ("patch_issue", "PatchIssue"), stored.id, append_dispatch
                    )
                except Exception:
                    pass
            messages.append(msg)
        if result.tasks:
            result.task = result.tasks[0]
            again = await _call(
                _subrepo(store, "issues"), ("issue", "Issue"), stored.id, default=None
            )
            if again is not None:
                result.issue = again
        result.dispatch_error = "；".join(errs)
        for msg in messages:
            try:
                await _call(_subrepo(store, "rooms"), ("put_message", "PutMessage"), msg)
            except Exception as exc:
                return None, gh.respond(exc)
        await self.touch_room(server, room)
        result.message = messages[0]
        result.messages = messages
        return result, None

    async def _dispatch_issue(
        self,
        request: Request,
        server: Any,
        issue_id: str,
        workflow_id: str,
        user_id: int,
        project_id: str,
    ) -> Any:
        from . import dispatch
        from .language import request_language

        deps = dispatch.DispatchDeps(
            repo=self._store(server),
            engine=getattr(server, "engine", None),
            sync=getattr(server, "sync", None),
            server=server,
        )
        req = dispatch.DispatchRequest(
            issue_id=issue_id,
            workflow_id=workflow_id,
            trigger_user_id=user_id,
            language=request_language(request),
        )
        task = await dispatch.dispatch_issue(
            None,
            req,
            store=deps.repo,
            engine=deps.engine,
            server=server,
        )
        if task is None:
            raise ValueError(f"dispatch of issue {issue_id} returned no task")
        return task

    # -- room run sync ------------------------------------------------------

    async def sync_room_runs(self, server: Any, room: Any, messages: list[Any]) -> list[Any]:
        from hhcortex.domain import constants

        live: dict[str, bool] = {}
        ids: list[str] = []
        watched = 0
        for message in reversed(messages):
            run_id = str(getattr(message, "run_id", "") or "")
            if run_id == "" or live.get(run_id):
                continue
            kind = str(getattr(message, "kind", "") or "")
            if (
                kind == constants.ChatKindDispatch
                and str(getattr(message, "run_final", "") or "") == ""
                and watched < ROOM_RUN_WATCH_LIMIT
            ):
                watched += 1
            elif kind == constants.ChatKindApproval and not bool(getattr(message, "resolved", False)):
                pass
            else:
                continue
            live[run_id] = True
            ids.append(run_id)
        if not ids:
            return messages
        store = self._store(server)
        runs_repo = _subrepo(store, "runs")
        revisions = await _call(runs_repo, ("run_revisions", "RunRevisions"), ids, default=None)
        if revisions is None:
            return messages
        runs: dict[str, Any] = {}
        changed: dict[str, bool] = {}
        for ident in ids:
            if ident not in revisions:
                continue
            revision = int(revisions.get(ident) or 0)
            cached = self.run_cache.get(ident, revision)
            if cached is not None:
                runs[ident] = cached
                continue
            run = await _call(runs_repo, ("run_view", "RunView"), ident, default=None)
            if run is None:
                continue
            self.run_cache.put(ident, run)
            runs[ident] = run
            changed[ident] = True
        known: set[str] = {str(getattr(m, "id", "") or "") for m in messages}
        agent_names: dict[str, str] = {}
        for run_item in runs.values():
            snapshot = getattr(run_item, "workflow_snapshot", None)
            for node in getattr(snapshot, "nodes", None) or []:
                agent_id = str(getattr(node, "agent_id", "") or "").strip()
                if getattr(node, "type", "") != "agent" or agent_id == "" or agent_id in agent_names:
                    continue
                agent = await _call(
                    _subrepo(store, "catalog"), ("agent", "Agent"), agent_id, default=None
                )
                agent_names[agent_id] = str(getattr(agent, "name", "") or "") if agent is not None else ""

        def agent_name_sync(agent_id: str) -> str:
            return agent_names.get(agent_id, "")

        added = False
        for message in messages:
            run_id = str(getattr(message, "run_id", "") or "")
            if not live.get(run_id):
                continue
            exists = run_id in revisions
            loaded = run_id in runs
            run = runs.get(run_id)
            kind = str(getattr(message, "kind", "") or "")
            if kind == constants.ChatKindDispatch:
                if str(getattr(message, "run_final", "") or "") != "":
                    continue
                if not loaded or run is None:
                    continue
                if changed.get(run_id):
                    generated = room_run_messages(room, message, run, agent_name_sync)
                    for msg in generated:
                        if getattr(msg, "id", "") in known:
                            continue
                        try:
                            await _call(
                                _subrepo(store, "rooms"),
                                ("put_message", "PutMessage"),
                                msg,
                            )
                        except Exception:
                            continue
                        known.add(getattr(msg, "id", ""))
                        added = True
                room_run_progress(message, run)
                if terminal_run_status(str(getattr(run, "status", "") or "")):
                    message.run_final = str(getattr(run, "status", "") or "")
                    message.run_current = []
                    try:
                        await _call(
                            _subrepo(store, "rooms"), ("put_message", "PutMessage"), message
                        )
                    except Exception:
                        pass
                    added = True
            elif kind == constants.ChatKindApproval:
                if bool(getattr(message, "resolved", False)):
                    continue
                if not exists or (loaded and run is not None and room_approval_resolved(message, run)):
                    message.resolved = True
                    message.can_reject = False
                    try:
                        await _call(
                            _subrepo(store, "rooms"), ("put_message", "PutMessage"), message
                        )
                    except Exception:
                        pass
                    continue
                if loaded and run is not None:
                    message.can_reject = (
                        room_reject_target(
                            getattr(run, "workflow_snapshot", None),
                            str(getattr(message, "node_id", "") or ""),
                        )
                        != ""
                    )
        if not added:
            return messages
        await self.touch_room(server, room)
        fresh = await _call(
            _subrepo(store, "rooms"), ("messages", "Messages"), room.id, 200, default=[]
        )
        fresh_list = list(fresh or [])
        for message in fresh_list:
            run = runs.get(str(getattr(message, "run_id", "") or ""))
            if run is None:
                continue
            kind = str(getattr(message, "kind", "") or "")
            if kind == constants.ChatKindDispatch and str(getattr(message, "run_final", "") or "") == "":
                room_run_progress(message, run)
            elif kind == constants.ChatKindApproval and not bool(getattr(message, "resolved", False)):
                if room_approval_resolved(message, run):
                    message.resolved = True
                    try:
                        await _call(
                            _subrepo(store, "rooms"), ("put_message", "PutMessage"), message
                        )
                    except Exception:
                        pass
                else:
                    message.can_reject = (
                        room_reject_target(
                            getattr(run, "workflow_snapshot", None),
                            str(getattr(message, "node_id", "") or ""),
                        )
                        != ""
                    )
        return fresh_list

    # -- room decisions -----------------------------------------------------

    async def decide(self, request: Request, server: Any) -> Response:
        room_id = str((request.path_params or {}).get("id") or "")
        room = await self._room(server, room_id)
        if room is None:
            return gh.json_response({"error": "room not found"}, 404)
        denied = await self.room_access(
            request, server, str(getattr(room, "project_id", "") or ""), True
        )
        if denied is not None:
            return denied
        raw, err = await _read_json(request)
        if err is not None:
            return err
        run_id = _str_field(raw, "runId").strip()
        node_id = _str_field(raw, "nodeId").strip()
        action = _str_field(raw, "action")
        reason = room_trim(_str_field(raw, "reason"), 1000)
        if run_id == "" or node_id == "" or action not in ("approve", "reject"):
            return gh.json_response(
                {"error": "runId、nodeId 和 action(approve/reject) 必填"}, 400
            )
        store = self._store(server)
        dispatch_msg = await _call(
            _subrepo(store, "rooms"), ("dispatch_message", "DispatchMessage"), room.id, run_id, default=None
        )
        if dispatch_msg is None:
            return gh.json_response({"error": "这个运行不是从当前群派发的"}, 403)
        run = await _call(
            _subrepo(store, "runs"), ("run_view", "RunView"), run_id, default=None
        )
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        node_run = (getattr(run, "nodes", None) or {}).get(node_id)
        if node_run is None or str(getattr(node_run, "status", "") or "") != "waiting_approval":
            return gh.json_response({"error": "这一步已经不在等待审批了"}, 409)
        from .runs import runs_handler

        runs_h = runs_handler(server)
        blocked = await runs_h._reject_blocked_issue_run(run_id)
        if blocked is not None:
            return blocked
        approver_denied = await runs_h.require_run_node_approver(request, run_id, node_id)
        if approver_denied is not None:
            return approver_denied
        node_name = node_id
        for node in getattr(getattr(run, "workflow_snapshot", None), "nodes", None) or []:
            if getattr(node, "id", "") == node_id:
                node_name = fallback_name(getattr(node, "name", ""), getattr(node, "id", ""))
        user_id, author = await self.room_actor(request, server)
        engine = getattr(server, "engine", None)
        body = ""
        if action == "approve":
            try:
                await _engine_call(
                    engine, ("approve", "Approve"), ((run_id, node_id, reason),)
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 409)
            body = "批准了「" + node_name + "」"
        else:
            target = room_reject_target(getattr(run, "workflow_snapshot", None), node_id)
            if target == "":
                return gh.json_response(
                    {
                        "error": "「"
                        + node_name
                        + "」前面没有可以打回的步骤，也没有配置打回目标，只能批准或到运行详情里取消"
                    },
                    400,
                )
            from hhcortex.domain import models

            reject_req = models.RejectRequest(node_id=node_id, target_id=target, reason=reason)
            try:
                await _engine_call(
                    engine,
                    ("reject", "Reject"),
                    (
                        (run_id, reject_req),
                        (run_id, node_id, target, reason),
                    ),
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 409)
            body = "打回了「" + node_name + "」"
        if reason != "":
            body += "：" + reason
        from hhcortex.domain import constants, models

        msg = models.ChatMessage(
            id=new_chat_id("msg"),
            room_id=room.id,
            user_id=user_id,
            author=author,
            kind=constants.ChatKindDecision,
            body=body,
            created_at=_utc_now(),
            issue_id=getattr(dispatch_msg, "issue_id", ""),
            issue_number=int(getattr(dispatch_msg, "issue_number", 0) or 0),
            issue_title=getattr(dispatch_msg, "issue_title", ""),
            run_id=run_id,
            node_id=node_id,
            node_name=node_name,
        )
        try:
            await _call(_subrepo(store, "rooms"), ("put_message", "PutMessage"), msg)
        except Exception as exc:
            return gh.respond(exc)
        await self.touch_room(server, room)
        return gh.json_response(msg)


async def _engine_call(engine: Any, names: tuple[str, ...], candidates: tuple[tuple[Any, ...], ...]) -> Any:
    if engine is None:
        raise AttributeError("engine is not configured")
    method = None
    for name in names:
        candidate = getattr(engine, name, None)
        if callable(candidate):
            method = candidate
            break
    if method is None:
        raise AttributeError("engine method not found: " + names[0])
    last_error: TypeError | None = None
    for args in candidates:
        try:
            return await gh.await_maybe(method(*args))
        except TypeError as exc:
            message = str(exc)
            if "positional argument" in message or "required" in message or "were given" in message:
                last_error = exc
                continue
            raise
    if last_error is not None:
        raise last_error
    return None


def _append_operation(issue: Any, operation: Any) -> None:
    action = str(getattr(operation, "action", "") or "").strip()
    if action == "":
        return
    operation.action = action
    if _is_zero_time(getattr(operation, "at", None)):
        operation.at = _utc_now()
    operations = list(getattr(issue, "operations", None) or [])
    operations.append(operation)
    if len(operations) > 200:
        operations = operations[len(operations) - 200 :]
    issue.operations = operations


def ensure_handler(server: Any) -> RoomsHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("rooms")
    if isinstance(existing, RoomsHandlers):
        return existing
    attr = getattr(server, "rooms_handler", None)
    if isinstance(attr, RoomsHandlers):
        handlers["rooms"] = attr
        return attr
    handler = RoomsHandlers(server)
    handlers["rooms"] = handler
    try:
        server.rooms_handler = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> RoomsHandlers:
    handler = ensure_handler(server)
    server.get("/api/rooms", handler.rooms)
    server.post("/api/rooms", handler.rooms)
    server.get("/api/rooms/:id", handler.room)
    server.patch("/api/rooms/:id", handler.room)
    server.get("/api/rooms/:id/messages", handler.messages)
    server.post("/api/rooms/:id/messages", handler.messages)
    server.post("/api/rooms/:id/issues", handler.create_issue)
    server.post("/api/rooms/:id/decisions", handler.decide)
    return handler


__all__ = [
    "ROOM_MAX_SOPS",
    "ROOM_RUN_CACHE_SIZE",
    "ROOM_RUN_WATCH_LIMIT",
    "RoomIssueRequest",
    "RoomIssueResult",
    "RoomsHandlers",
    "actor_label",
    "catalog_visible",
    "ensure_handler",
    "fallback_name",
    "first_time",
    "new_chat_id",
    "register_routes",
    "room_approval_resolved",
    "room_dispatch_target",
    "room_progress_id",
    "room_reject_target",
    "room_run_messages",
    "room_run_progress",
    "room_target",
    "room_trim",
    "room_workflow_ids",
    "terminal_run_status",
]