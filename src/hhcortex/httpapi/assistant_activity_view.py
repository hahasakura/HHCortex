"""Assistant activity view revisions and pages."""

from __future__ import annotations

import hashlib
from typing import Any

from . import gin_helpers as gh


def _get(obj: Any, name: str, camel: str | None = None, default: Any = "") -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _set(obj: Any, name: str, camel: str | None, value: Any) -> None:
    if isinstance(obj, dict):
        obj.pop(camel or "", None)
        obj[name] = value
        return
    setattr(obj, name, value)


def _marshal(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return gh.go_json_marshal(value).encode("utf-8")


def assistant_activity_ref(raw: bytes | bytearray | str) -> str:
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return hashlib.sha256(bytes(raw)).hexdigest()


def preview_assistant_activity(message: Any) -> None:
    if _get(message, "role", default="") != "assistant":
        return
    if _get(message, "activity_ref", "activityRef", "") != "":
        return
    activity = _get(message, "activity", default=None) or []
    if not activity:
        return
    raw = _marshal(activity)
    if len(raw) <= 8 << 10:
        return
    from hhcortex.domain.assistant import compact_assistant_activity

    preview = compact_assistant_activity(activity, 0)
    projected = _marshal(preview)
    if len(raw) - len(projected) < 4 << 10:
        return
    _set(message, "activity_ref", "activityRef", assistant_activity_ref(raw))
    _set(message, "activity", None, preview)


def restore_assistant_activities(messages: list[Any], stored: list[Any]) -> bool:
    for i, message in enumerate(messages):
        role = _get(message, "role", default="")
        content = _get(message, "content", default="")
        ref = _get(message, "activity_ref", "activityRef", "")
        if i < len(stored):
            previous = stored[i]
            stored_role = _get(previous, "role", default="")
            stored_ref = _get(previous, "activity_ref", "activityRef", "")
            stored_content = _get(previous, "content", default="")
        else:
            previous = None
            stored_role = ""
            stored_ref = ""
            stored_content = ""
        if i < len(stored) and role == "assistant" and stored_role == "assistant" and stored_ref != "":
            if ref != "" and ref != stored_ref:
                return False
            if ref != "" or content == stored_content:
                _set(message, "activity_ref", "activityRef", stored_ref)
                _set(message, "activity", None, _get(previous, "activity", default=None))
            continue
        if ref == "":
            continue
        if i >= len(stored) or role != "assistant" or stored_role != "assistant":
            return False
        stored_activity = _get(previous, "activity", default=None) or []
        raw = _marshal(stored_activity)
        if ref != assistant_activity_ref(raw):
            return False
        _set(message, "activity", None, stored_activity)
        _set(message, "activity_ref", "activityRef", "")
    return True


def _parse_int(value: str) -> int | None:
    text = value or ""
    if text == "":
        return None
    pos = 0
    if text[0] in "+-":
        pos = 1
    if pos >= len(text) or not text[pos:].isdigit():
        return None
    if pos == 1 and text[0] == "-" and text[1:] == "0":
        return 0
    try:
        return int(text, 10)
    except ValueError:
        return None


def _wire_events(events: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for event in events or []:
        to_wire = getattr(event, "to_wire", None)
        out.append(to_wire() if callable(to_wire) else gh._wire_value(event))
    return out


def _wire_page(page: Any) -> dict[str, Any]:
    to_wire = getattr(page, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    events = getattr(page, "events", None)
    if events is None and isinstance(page, dict):
        events = page.get("events", [])
    nxt = getattr(page, "next", None)
    if isinstance(page, dict) and "next" in page:
        nxt = page.get("next")
    out: dict[str, Any] = {"events": _wire_events(list(events or []))}
    if nxt is not None:
        out["next"] = nxt
    return out


async def _repo(handler: Any) -> Any:
    repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
    return getattr(repo, "assistant", repo) if repo is not None else None


async def session_activity(handler: Any, request: Any, owner_id: int, session_id: str) -> Any:
    index = _parse_int(gh.query(request, "index"))
    if index is None or index < 0:
        return gh.json_response({"error": "执行记录不存在"}, 404)
    repo = await _repo(handler)
    message = None
    if repo is not None:
        fn = getattr(repo, "assistant_activity_message", None)
        if callable(fn):
            message = await gh.await_maybe(fn(owner_id, session_id, index))
    if message is None:
        return gh.json_response({"error": "执行记录不存在"}, 404)
    ref = _get(message, "activity_ref", "activityRef", "")
    activity = _get(message, "activity", default=None) or []
    if ref == "":
        ref = assistant_activity_ref(_marshal(activity))
    if ref != gh.query(request, "ref"):
        return gh.json_response({"error": "执行记录已更新，请重新打开会话"}, 409)
    headers = {"Cache-Control": "no-store"}
    query_params = getattr(request, "query_params", {}) or {}
    if "cursor" in query_params:
        cursor = _parse_int(gh.query(request, "cursor"))
        if cursor is None or cursor < 0:
            return gh.json_response({"error": "执行记录游标无效"}, 400, headers)
        dispatch = gh.query(request, "dispatch")
        if _get(message, "activity_ref", "activityRef", "") == "":
            from hhcortex.domain.assistant import activity_belongs_to_dispatch

            events: list[Any] = []
            if cursor == 0:
                events = [event for event in activity if activity_belongs_to_dispatch(event, dispatch)]
            return gh.json_response(
                {"events": _wire_events(events)},
                200,
                headers,
            )
        page = await gh.await_maybe(repo.assistant_activity_page(session_id, ref, cursor, dispatch))
        if page is None:
            return gh.json_response({"error": "无法读取执行记录"}, 500, headers)
        page_events = getattr(page, "events", None)
        if page_events is None and isinstance(page, dict):
            page_events = page.get("events", [])
        if cursor == 0 and dispatch == "" and not page_events:
            return gh.json_response({"error": "执行记录不存在"}, 404, headers)
        return gh.json_response(_wire_page(page), 200, headers)
    if _get(message, "activity_ref", "activityRef", "") == "":
        return gh.json_response(_wire_events(activity), 200, headers)
    all_events: list[Any] = []
    cursor = 0
    while True:
        page = await gh.await_maybe(repo.assistant_activity_page(session_id, ref, cursor, ""))
        if page is None:
            return gh.json_response({"error": "无法读取执行记录"}, 500, headers)
        events = getattr(page, "events", None)
        if events is None and isinstance(page, dict):
            events = page.get("events", [])
        all_events.extend(list(events or []))
        nxt = getattr(page, "next", None)
        if isinstance(page, dict):
            nxt = page.get("next")
        if nxt is None:
            break
        cursor = int(nxt)
    if not all_events:
        return gh.json_response({"error": "执行记录不存在"}, 404, headers)
    return gh.json_response(_wire_events(all_events), 200, headers)


class AssistantActivityViewMixin:
    """Activity view helpers attached to AssistantHandlers."""

    async def session_activity(self, request: Any, owner_id: int, session_id: str) -> Any:
        return await session_activity(self, request, owner_id, session_id)


def register_routes(server: Any) -> None:
    """No standalone HTTP routes are owned by this helper module."""


__all__ = [
    "AssistantActivityViewMixin",
    "assistant_activity_ref",
    "preview_assistant_activity",
    "register_routes",
    "restore_assistant_activities",
    "session_activity",
]