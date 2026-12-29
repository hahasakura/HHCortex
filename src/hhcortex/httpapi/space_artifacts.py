"""Space artifacts: publishing, revisions, raw rendering and workbench gateway."""

from __future__ import annotations

import base64
import binascii
import copy
import dataclasses
import datetime as dt
import json
import os
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .rooms import (
    _read_json,
    _store_of,
    new_chat_id,
    room_trim,
)

SPACE_ARTIFACT_FORMATS = frozenset(
    {"", "markdown", "html", "json", "text", "png", "jpeg", "gif", "webp"}
)
IMAGE_MEDIA_TYPES = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}
WORKBENCH_ATTACHMENT_COUNT = 8
WORKSPACE_ATTACH_INTERNAL = "workbench_workspace_attach"

_IMAGE_CSP = "default-src 'none'; img-src 'self'; frame-ancestors 'self'"
_HTML_CSP = (
    "sandbox allow-scripts allow-forms; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: https:; font-src data: https:; frame-ancestors 'self'"
)
_TEXT_CSP = "default-src 'none'; frame-ancestors 'self'"

_ATTACHMENT_DEFAULT_ERROR = "附件不存在"


@dataclasses.dataclass
class WorkbenchAttachmentRecord:
    """Workspace attachment upload record with its owning project."""

    id: str = ""
    name: str = ""
    mime_type: str = ""
    size: int = 0
    project_id: str = ""

    def to_assistant_attachment(self) -> Any:
        from hhcortex.domain import models

        return models.AssistantAttachment(
            id=self.id, name=self.name, mime_type=self.mime_type, size=self.size
        )


def workbench_attachment_dir(user_id: int) -> str:
    from .assistant_attachment_sweep import assistant_session_root

    return os.path.join(assistant_session_root(user_id), "attachments")


def valid_workbench_attachment_id(ident: str) -> bool:
    from .assistant_attachment_sweep import valid_workbench_attachment_id as _valid

    return _valid(ident)


def _safe_attachment_path(directory: str, name: str) -> str | None:
    try:
        root = os.path.realpath(directory)
        full = os.path.realpath(os.path.join(directory, name))
        if os.path.commonpath([root, full]) != root:
            return None
        return full
    except (OSError, ValueError):
        return None


def _record_from_payload(data: Any) -> WorkbenchAttachmentRecord:
    if not isinstance(data, dict):
        raise TypeError("attachment metadata is not an object")

    def pick(*names: str) -> Any:
        for name in names:
            if name in data:
                return data[name]
        return None

    ident = pick("id")
    name = pick("name")
    mime = pick("mimeType", "mime_type")
    size = pick("size")
    project = pick("projectId", "project_id")
    if size is None:
        size_int = 0
    elif isinstance(size, bool):
        raise ValueError("invalid attachment size")
    elif isinstance(size, int):
        size_int = size
    elif isinstance(size, float) and size.is_integer():
        size_int = int(size)
    else:
        raise ValueError("invalid attachment size")
    return WorkbenchAttachmentRecord(
        id=ident if isinstance(ident, str) else ("" if ident is None else str(ident)),
        name=name if isinstance(name, str) else ("" if name is None else str(name)),
        mime_type=mime if isinstance(mime, str) else ("" if mime is None else str(mime)),
        size=size_int,
        project_id=project if isinstance(project, str) else ("" if project is None else str(project)),
    )


def load_workbench_attachment(
    user_id: int, ident: str
) -> tuple[WorkbenchAttachmentRecord, str, Exception | None]:
    record = WorkbenchAttachmentRecord()
    if not valid_workbench_attachment_id(ident):
        return record, "", FileNotFoundError("attachment not found")
    directory = workbench_attachment_dir(int(user_id or 0))
    meta_path = _safe_attachment_path(directory, ident + ".json")
    bin_path = _safe_attachment_path(directory, ident + ".bin")
    if meta_path is None or bin_path is None:
        return record, "", FileNotFoundError("attachment not found")
    try:
        with open(meta_path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        return record, "", exc
    try:
        payload = json.loads(raw.decode("utf-8"))
        record = _record_from_payload(payload)
    except Exception as exc:
        return WorkbenchAttachmentRecord(), "", exc
    return record, bin_path, None


def open_workbench_attachment(
    user_id: int, ident: str
) -> tuple[WorkbenchAttachmentRecord, Any, Exception | None]:
    record, path, err = load_workbench_attachment(user_id, ident)
    if err is not None:
        return record, None, err
    try:
        handle = open(path, "rb")
    except OSError as exc:
        return record, None, exc
    return record, handle, None


def decode_artifact_image(body: Any) -> bytes:
    text = str(body or "").strip()
    if text.startswith("data:"):
        index = text.find(",")
        if index >= 0:
            text = text[index + 1 :]
    text = "".join(ch for ch in text if ch not in "\n\r \t")
    raw: bytes | None = None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        try:
            padded = text + "=" * (-len(text) % 4)
            raw = base64.b64decode(padded, validate=True)
        except (binascii.Error, ValueError):
            raw = None
    if not raw:
        raise ValueError("图片内容无法读取")
    return raw


def sniff_image_format(raw: bytes) -> str:
    if len(raw) >= 8 and raw.startswith(b"\x89PNG"):
        return "png"
    if len(raw) >= 3 and raw[0] == 0xFF and raw[1] == 0xD8:
        return "jpeg"
    if len(raw) >= 6 and raw.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(raw) >= 12 and raw[8:12] == b"WEBP":
        return "webp"
    return ""


def looks_like_local_path(value: Any) -> bool:
    text = str(value or "").strip()
    if text == "" or "\n" in text or len(text) > 500:
        return False
    return text.startswith(("/", "~/")) or ":\\" in text


def _is_token(value: str) -> bool:
    if value == "":
        return False
    separators = '()<>@,;:\\"/[]?='
    for ch in value:
        code = ord(ch)
        if code <= 0x20 or code >= 0x7F or ch in separators:
            return False
    return True


def _needs_encoding(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if (code < 0x20 or code > 0x7E) and ch != "\t":
            return True
    return False


def _percent_encode(value: str) -> str:
    safe = set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        "!#$&+-.^_`|~"
    )
    out: list[str] = []
    for byte in value.encode("utf-8"):
        ch = chr(byte)
        if ch in safe:
            out.append(ch)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def format_media_type(media_type: str, params: dict[str, str] | None = None) -> str:
    """Build a Content-Disposition value for the filename header."""
    out = media_type
    if params:
        for key in sorted(params):
            value = str(params[key])
            if _needs_encoding(value):
                out += "; " + key + "*=utf-8''" + _percent_encode(value)
            elif _is_token(value):
                out += "; " + key + "=" + value
            else:
                escaped = value.replace("\\", "\\\\").replace('"', '\\"')
                out += '; ' + key + '="' + escaped + '"'
    return out


def _parse_artifact_request(raw: dict[str, Any]) -> tuple[Any | None, Response | None]:
    import types

    def _check_str(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return ""
        if not isinstance(value, str):
            return None
        return value

    fields: dict[str, Any] = {}
    for key in ("kind", "title", "summary", "format", "body", "url"):
        value = _check_str(key)
        if value is None:
            return None, gh.json_response({"error": "invalid request body"}, 400)
        fields[key] = value
    base_version = raw.get("baseVersion")
    if base_version is None:
        base_version = 0
    elif isinstance(base_version, bool) or not isinstance(base_version, int):
        return None, gh.json_response({"error": "invalid request body"}, 400)
    announce = raw.get("announce")
    if announce is None:
        announce = False
    elif not isinstance(announce, bool):
        return None, gh.json_response({"error": "invalid request body"}, 400)
    return (
        types.SimpleNamespace(
            base_version=int(base_version),
            announce=bool(announce),
            **fields,
        ),
        None,
    )


def _store_for(handler: Any) -> Any:
    repo = getattr(handler, "repo", None)
    if repo is not None and not callable(repo):
        return repo
    store = getattr(handler, "store", None)
    if store is not None and not callable(store):
        return store
    server = getattr(handler, "server", None)
    if server is None:
        return None
    store_fn = getattr(handler, "_store", None)
    if callable(store_fn):
        return store_fn(server)
    return _store_of(server)


async def _repo_call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(*args))
    return default


def _mcp_result(text: str, is_error: bool) -> dict[str, Any]:
    try:
        from .knowledge_proxy import mcp_tool_text_result

        return mcp_tool_text_result(text, is_error)
    except Exception:
        body = text if text.endswith("\n") else text + "\n"
        return {"content": [{"text": body, "type": "text"}], "isError": bool(is_error)}


def _sorted_map_marshal(value: Any) -> str:
    def sort_value(item: Any) -> Any:
        if isinstance(item, dict):
            return {str(key): sort_value(item[key]) for key in sorted(item.keys(), key=str)}
        if isinstance(item, (list, tuple)):
            return [sort_value(entry) for entry in item]
        return item

    return gh.go_json_marshal(sort_value(value))


def publish_artifact_descriptor(session: Any, workspace: bool = False) -> Any:
    try:
        from .agent_tool_catalog import AgentToolDescriptor
    except Exception:

        class AgentToolDescriptor:  # type: ignore[no-redef]
            def __init__(self, **values: Any) -> None:
                for key, value in values.items():
                    setattr(self, key, value)

    space_id = getattr(session, "space_id", None)
    if space_id is None:
        space_id = getattr(session, "SpaceID", "")
    is_space = str(space_id or "").strip() != ""
    props: dict[str, Any] = {"title": {"type": "string"}}
    parts: list[str] = []
    if workspace:
        props["path"] = {
            "type": "string",
            "description": "工作区里的文本文件，相对工作区根目录",
        }
        parts.append(
            "传 path 把工作区里的文本文件（HTML demo、Markdown/文本报告、JSON、CSV 等，"
            "单个不超过 1MB）附在本轮回复里：HTML 在产物栏以沙箱方式可交互预览，其他文件"
            "可查看和下载。每轮最多 4 个；同名文件以最新内容为准，改完文件后重新发布即可。"
            "工作区地址只在工作区存活时能在侧栏「浏览器」页签打开，要让用户留存的文件就用它发布"
        )
    if is_space:
        props["kind"] = {
            "type": "string",
            "enum": ["doc", "prototype", "api", "diff", "report", "ppt", "browser", "file"],
        }
        props["format"] = {
            "type": "string",
            "enum": ["markdown", "html", "json", "text", "png", "jpeg", "gif", "webp"],
        }
        for key in ("body", "url", "summary", "imageBase64"):
            props[key] = {"type": "string"}
        parts.append(
            "不传 path 时把页面、PPT、图片或文档内容发布到当前会话侧边栏，用户看不到服务器"
            "磁盘路径：prototype+html 是可交互页面；ppt+markdown 用 --- 分页；图片传 "
            "imageBase64；browser 传 https url"
        )
    schema = _sorted_map_marshal(
        {"type": "object", "properties": props, "additionalProperties": False}
    ).encode("utf-8")
    description = "把产物交给用户。" + "。".join(parts) + "。"
    return AgentToolDescriptor(
        name="workbench_publish_artifact",
        description=description,
        input_schema=schema,
        kind="workbench",
    )


class SpaceArtifactsMixin:
    """Artifact routes and workbench publishing helpers of spacesHandlers."""

    async def artifacts(self, request: Request, server: Any) -> Response:
        room, _space, denied = await self.load_space(
            request, server, request.method.upper() != "GET"
        )
        if denied is not None:
            return denied
        method = request.method.upper()
        if method == "GET":
            items = await self._repo_call(
                server, "spaces", ("space_artifacts", "SpaceArtifacts"), room.id, default=[]
            )
            out: list[dict[str, Any]] = []
            for item in items or []:
                wire = item.to_wire() if callable(getattr(item, "to_wire", None)) else dict(item)
                wire.pop("body", None)
                out.append(wire)
            return gh.json_response(out)
        if method == "POST":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            req, parse_err = _parse_artifact_request(raw or {})
            if parse_err is not None:
                return parse_err
            from hhcortex.domain import models

            base = models.SpaceArtifact(id=new_chat_id("art"), space_id=room.id)
            return await self.write_artifact(request, server, room, base, req, 0, True)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def artifact(self, request: Request, server: Any) -> Response:
        room, _space, denied = await self.load_space(
            request, server, request.method.upper() != "GET"
        )
        if denied is not None:
            return denied
        artifact_id = str((request.path_params or {}).get("artifactId") or "")
        current = await self._repo_call(
            server, "spaces", ("space_artifact", "SpaceArtifact"), room.id, artifact_id, default=None
        )
        if current is None:
            return gh.json_response({"error": "产物不存在"}, 404)
        method = request.method.upper()
        if method == "GET":
            return gh.json_response(current)
        if method == "PUT":
            raw, err = await _read_json(request)
            if err is not None:
                return err
            req, parse_err = _parse_artifact_request(raw or {})
            if parse_err is not None:
                return parse_err
            if req.kind == "":
                req.kind = str(getattr(current, "kind", "") or "")
            return await self.write_artifact(
                request, server, room, current, req, req.base_version, req.announce
            )
        if method == "DELETE":
            try:
                await self._repo_call(
                    server,
                    "spaces",
                    ("delete_space_artifact", "DeleteSpaceArtifact"),
                    room.id,
                    str(getattr(current, "id", "") or ""),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response({"ok": True})
        return gh.json_response({"error": "method not allowed"}, 405)

    async def write_artifact(
        self,
        request: Request,
        server: Any,
        room: Any,
        base: Any,
        req: Any,
        base_version: int,
        announce: bool,
    ) -> Response:
        from hhcortex.domain import constants, models
        from hhcortex.domain.space import validate_space_artifact
        from hhcortex.repo.spaces import ArtifactConflictError

        if req.format not in SPACE_ARTIFACT_FORMATS:
            return gh.json_response(
                {"error": "format 只能是 markdown、html、json、text 或图片"}, 400
            )
        rooms_handler = self._rooms_handler(server)
        user_id, author = await rooms_handler.room_actor(request, server)
        item = copy.copy(base)
        item.kind = req.kind
        item.title = req.title.strip()
        item.summary = room_trim(req.summary.strip(), 500)
        item.format = req.format
        item.body = req.body
        item.url = req.url.strip()
        item.author_id = user_id
        item.author_name = author
        item.by_ai = False
        try:
            validate_space_artifact(item)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        try:
            saved = await self._repo_call(
                server,
                "spaces",
                ("put_space_artifact", "PutSpaceArtifact"),
                item,
                base_version,
            )
        except ArtifactConflictError as exc:
            return gh.json_response({"error": str(exc)}, 409)
        except Exception as exc:
            return gh.respond(exc)
        if saved is None:
            return gh.respond(ValueError("artifact save returned nothing"))
        if announce:
            verb = "发布了" if int(getattr(saved, "version", 0) or 0) <= 1 else "更新了"
            message = models.ChatMessage(
                user_id=user_id,
                author=author,
                kind=constants.ChatKindArtifact,
                artifact_id=str(getattr(saved, "id", "") or ""),
                artifact_version=int(getattr(saved, "version", 0) or 0),
                body=f"{verb}「{getattr(saved, 'title', '')}」v{int(getattr(saved, 'version', 0) or 0)}",
            )
            try:
                await self.post_message(server, room, message)
            except Exception:
                pass
        status = 201 if int(getattr(saved, "version", 0) or 0) == 1 else 200
        return gh.json_response(saved, status)

    async def artifact_revisions(self, request: Request, server: Any) -> Response:
        room, _space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        artifact_id = str((request.path_params or {}).get("artifactId") or "")
        version_raw = (request.path_params or {}).get("version")
        if version_raw is not None and str(version_raw) != "":
            if not _is_int_text(str(version_raw)):
                return gh.json_response({"error": "version 无效"}, 400)
            number = int(str(version_raw))
            item = await self._repo_call(
                server,
                "spaces",
                ("space_artifact_revision", "SpaceArtifactRevision"),
                room.id,
                artifact_id,
                number,
                default=None,
            )
            if item is None:
                return gh.json_response({"error": "版本不存在"}, 404)
            return gh.json_response(item)
        revisions = await self._repo_call(
            server,
            "spaces",
            ("space_artifact_revisions", "SpaceArtifactRevisions"),
            room.id,
            artifact_id,
            default=[],
        )
        return gh.json_response(list(revisions or []))

    async def artifact_raw(self, request: Request, server: Any) -> Response:
        room, _space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        artifact_id = str((request.path_params or {}).get("artifactId") or "")
        item = await self._repo_call(
            server, "spaces", ("space_artifact", "SpaceArtifact"), room.id, artifact_id, default=None
        )
        version_text = gh.query(request, "version").strip()
        if version_text != "" and _is_int_text(version_text):
            item = await self._repo_call(
                server,
                "spaces",
                ("space_artifact_revision", "SpaceArtifactRevision"),
                room.id,
                artifact_id,
                int(version_text),
                default=None,
            )
        if item is None:
            return gh.json_response({"error": "产物不存在"}, 404)
        base_headers = {
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
        }
        fmt = str(getattr(item, "format", "") or "")
        body = str(getattr(item, "body", "") or "")
        if fmt in IMAGE_MEDIA_TYPES:
            try:
                raw = decode_artifact_image(body)
            except Exception:
                headers = dict(base_headers)
                headers["content-type"] = "application/json; charset=utf-8"
                return gh.json_response(
                    {"error": "图片内容无法读取"}, 400, headers=headers
                )
            headers = dict(base_headers)
            headers["content-security-policy"] = _IMAGE_CSP
            headers["content-type"] = IMAGE_MEDIA_TYPES[fmt]
            return Response(content=raw, status_code=200, headers=headers)
        if fmt == "html":
            headers = dict(base_headers)
            headers["content-security-policy"] = _HTML_CSP
            headers["x-frame-options"] = "SAMEORIGIN"
            headers["content-type"] = "text/html; charset=utf-8"
            return Response(content=body.encode("utf-8"), status_code=200, headers=headers)
        headers = dict(base_headers)
        headers["content-security-policy"] = _TEXT_CSP
        headers["x-frame-options"] = "SAMEORIGIN"
        headers["content-type"] = "text/plain; charset=utf-8"
        return Response(content=body.encode("utf-8"), status_code=200, headers=headers)

    async def publish_workbench_artifact(
        self, session: Any, raw: Any
    ) -> tuple[dict[str, Any], Exception | None]:
        from hhcortex.domain import constants, models
        from hhcortex.domain.space import validate_space_artifact

        mode = getattr(session, "mode", None)
        if mode is None and session is not None:
            mode = getattr(session, "Mode", "")
        space_id = getattr(session, "space_id", None)
        if space_id is None and session is not None:
            space_id = getattr(session, "SpaceID", "")
        terminal_only = False
        if session is not None:
            checker = getattr(session, "terminal_tools_only", None)
            if callable(checker):
                terminal_only = bool(checker())
            else:
                terminal_only = bool(
                    getattr(session, "terminal_only", False)
                    or getattr(session, "TerminalOnly", False)
                )
        if (
            session is None
            or str(mode or "") != "assistant"
            or str(space_id or "").strip() == ""
            or terminal_only
        ):
            return _mcp_result("当前会话不能发布产物", True), None
        args = _artifact_args(raw)
        if args is None:
            return _mcp_result("参数不是 JSON", True), None
        store = _store_for(self)
        room_repo = getattr(store, "rooms", None) if store is not None else None
        if room_repo is None:
            room_repo = store
        spaces_repo = getattr(store, "spaces", None) if store is not None else None
        if spaces_repo is None:
            spaces_repo = store
        project_id = getattr(session, "project_id", None)
        if project_id is None:
            project_id = getattr(session, "ProjectID", "")
        room = await _repo_call(room_repo, ("room", "Room"), str(space_id or ""), default=None)
        if room is None or str(getattr(room, "project_id", "") or "") != str(project_id or ""):
            return _mcp_result("当前会话不存在，不能发布", True), None
        title = str(args.get("title") or "").strip()
        if title == "":
            return _mcp_result("需要标题", True), None
        body = str(args.get("body") or "")
        fmt = str(args.get("format") or "").strip()
        kind = str(args.get("kind") or "").strip()
        image_base64 = str(args.get("imageBase64") or "")
        url = str(args.get("url") or "")
        if image_base64.strip() != "":
            try:
                image = decode_artifact_image(image_base64)
            except Exception:
                return (
                    _mcp_result(
                        "imageBase64 不是有效的 png、jpeg、gif 或 webp", True
                    ),
                    None,
                )
            if len(image) > 700 << 10:
                return (
                    _mcp_result("图片不能超过 700 KB，侧边栏才能直接打开", True),
                    None,
                )
            sniffed = sniff_image_format(image)
            if sniffed == "":
                return _mcp_result("只接受 png、jpeg、gif 或 webp", True), None
            body = base64.b64encode(image).decode("ascii")
            fmt = sniffed
            if kind == "":
                kind = "file"
        elif looks_like_local_path(body) and url.strip() == "":
            return (
                _mcp_result(
                    "不要提交本机路径。把 HTML、Markdown 或图片内容本身传进来。", True
                ),
                None,
            )
        if kind == "":
            if url.strip() != "" and body.strip() == "":
                kind = "browser"
            else:
                kind = "doc"
        if fmt == "":
            if kind == "prototype":
                fmt = "html"
            else:
                fmt = "markdown"
        if fmt not in SPACE_ARTIFACT_FORMATS:
            return (
                _mcp_result("format 只能是 markdown、html、json、text 或图片", True),
                None,
            )
        user = getattr(session, "user", None)
        if user is None:
            user = getattr(session, "User", None)
        author = ""
        if user is not None:
            author = str(
                _attr(user, "chinese_name", "ChineseName") or ""
            ).strip()
            if author == "":
                author = str(_attr(user, "login_name", "LoginName") or "").strip()
        if author == "":
            from .space_ai import SPACE_AI_AUTHOR

            author = SPACE_AI_AUTHOR
        user_id = getattr(session, "user_id", None)
        if user_id is None:
            user_id = getattr(session, "UserID", 0)
        item = models.SpaceArtifact(
            id=new_chat_id("art"),
            space_id=str(getattr(room, "id", "") or ""),
            kind=kind,
            title=title,
            summary=room_trim(str(args.get("summary") or "").strip(), 500),
            format=fmt,
            body=body,
            url=url.strip(),
            author_id=int(user_id or 0),
            author_name=author,
            by_ai=True,
        )
        try:
            validate_space_artifact(item)
        except Exception as exc:
            return _mcp_result(str(exc), True), None
        try:
            saved = await _repo_call(
                spaces_repo,
                ("put_space_artifact", "PutSpaceArtifact"),
                item,
                0,
            )
        except Exception as exc:
            return _mcp_result(str(exc), True), None
        if saved is None:
            return _mcp_result("产物保存失败", True), None
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        message = models.ChatMessage(
            id=new_chat_id("msg"),
            room_id=str(getattr(room, "id", "") or ""),
            user_id=int(user_id or 0),
            author="慧核 AI",
            kind=constants.ChatKindArtifact,
            artifact_id=str(getattr(saved, "id", "") or ""),
            artifact_version=int(getattr(saved, "version", 0) or 0),
            body=f"发布了「{getattr(saved, 'title', '')}」",
            created_at=now,
        )
        try:
            await _repo_call(room_repo, ("put_message", "PutMessage"), message)
        except Exception:
            pass
        room.updated_at = now
        try:
            await _repo_call(room_repo, ("put_room", "PutRoom"), room)
        except Exception:
            pass
        preview = (
            "/api/spaces/"
            + str(getattr(room, "id", "") or "")
            + "/artifacts/"
            + str(getattr(saved, "id", "") or "")
            + "/raw"
        )
        text = (
            "已发布到当前会话，用户可以在侧边栏打开。\n"
            f"标题：{getattr(saved, 'title', '')}\n"
            f"类型：{getattr(saved, 'kind', '')}\n"
            f"预览：{preview}\n"
            "回复里只提标题，不要再给本机路径。"
        )
        return _mcp_result(text, False), None

    async def publish_artifact(
        self, ctx: Any, session: Any, raw: Any
    ) -> tuple[dict[str, Any], Exception | None]:
        args = _artifact_args(raw)
        path = ""
        if args is not None:
            path = str(args.get("path") or "")
        if path.strip() == "":
            return await self.publish_workbench_artifact(session, raw)
        runtime_mode = getattr(session, "runtime_mode", "") if session is not None else ""
        if runtime_mode == "" and session is not None:
            runtime_mode = getattr(session, "RuntimeMode", "")
        workspace_run = ""
        if session is not None:
            getter = getattr(session, "workspace_run", None)
            if callable(getter):
                workspace_run = str(getter() or "")
            else:
                workspace_run = str(
                    getattr(session, "workspace_run_id", "")
                    or getattr(session, "run_id", "")
                    or ""
                )
        if (
            session is None
            or runtime_mode != "workspace"
            or workspace_run == ""
        ):
            return (
                _mcp_result(
                    "path 只能在已打开的工作区里使用；先用 workbench_workspace_open 打开工作区",
                    True,
                ),
                None,
            )
        caller = getattr(self, "call_main_bot_workspace", None) or getattr(
            self, "callMainBotWorkspace", None
        )
        if not callable(caller):
            return _mcp_result("当前环境不支持工作区附件", True), None
        try:
            result = await gh.await_maybe(
                caller(ctx, session, WORKSPACE_ATTACH_INTERNAL, {"path": path})
            )
        except Exception as exc:
            return _mcp_result(str(exc), True), None
        if isinstance(result, tuple):
            text = result[0] if result else ""
            error = result[1] if len(result) > 1 else None
            if error:
                return _mcp_result(str(error), True), None
        else:
            text = result
        return _mcp_result(str(text or ""), False), None


def _attr(obj: Any, *names: str) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return ""
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return ""


def _artifact_args(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _is_int_text(value: str) -> bool:
    text = value.strip()
    if text == "":
        return False
    if text[0] in "+-":
        text = text[1:]
    return text.isdigit()


def _ensure_routes(server: Any) -> Any:
    from .spaces import ensure_handler

    return ensure_handler(server)


def register_routes(server: Any) -> Any:
    handler = _ensure_routes(server)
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
    return handler


__all__ = [
    "IMAGE_MEDIA_TYPES",
    "SPACE_ARTIFACT_FORMATS",
    "WORKBENCH_ATTACHMENT_COUNT",
    "WORKSPACE_ATTACH_INTERNAL",
    "SpaceArtifactsMixin",
    "WorkbenchAttachmentRecord",
    "decode_artifact_image",
    "format_media_type",
    "load_workbench_attachment",
    "looks_like_local_path",
    "open_workbench_attachment",
    "publish_artifact_descriptor",
    "register_routes",
    "sniff_image_format",
    "valid_workbench_attachment_id",
    "workbench_attachment_dir",
]