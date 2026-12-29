"""Trailing-slash compatibility for master-era /api subtree handlers."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

API_TRAILING_SLASH_405: dict[str, tuple[str, ...]] = {
    "users": ("GET", "POST", "PUT", "DELETE", "PATCH"),
    "repositories": ("POST", "PUT", "DELETE", "PATCH"),
    "projects": ("POST", "PUT", "DELETE", "PATCH"),
    "tasks": ("POST", "PUT", "DELETE", "PATCH"),
    "auth/tokens": ("GET", "POST", "PUT", "PATCH"),
    "otel": ("GET", "PUT", "DELETE", "PATCH"),
}


def trailing_slash_entity(rest: str) -> str:
    entity, sep, tail = rest.partition("/")
    if not sep or tail == "":
        return entity
    second, _sep2, _tail2 = tail.partition("/")
    if entity + "/" + second in API_TRAILING_SLASH_405:
        return entity + "/" + second
    return entity


async def master_trailing_slash_compat(request: Request, server: Any = None) -> Response | None:
    """Return the compatibility response when this path is a trailing slash API subtree."""
    path = request.url.path
    if not path.startswith("/api/") or not path.endswith("/"):
        return None
    entity = trailing_slash_entity(path[len("/api/"):])
    method = request.method.upper()
    if entity == "auth/tokens":
        if method != "DELETE":
            return gh.json_response({"error": "method not allowed"}, 405)
        user = await ac.request_user(request, False, server)
        if user is not None:
            return gh.json_response({"error": "Token ID 不能为空"}, 400)
        return gh.json_response({"error": "请先登录后管理个人 Token"}, 401)
    methods = API_TRAILING_SLASH_405.get(entity)
    if methods is not None and method in methods:
        return gh.json_response({"error": "method not allowed"}, 405)
    return gh.not_found_text()