"""Shared business-domain permission helpers.

``canAdmin`` denotes management
authority, not authentication success: development mode intentionally grants
authority when authentication is disabled.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from . import auth_context as ac


def server_of(handler_or_server: Any) -> Any:
    server = getattr(handler_or_server, "server", None)
    return handler_or_server if server is None else server


def store_of(handler_or_server: Any) -> Any:
    server = server_of(handler_or_server)
    if server is None:
        return None
    return getattr(server, "store", None) or getattr(server, "repo", None)


def subrepo(handler_or_server: Any, name: str) -> Any:
    store = store_of(handler_or_server)
    return getattr(store, name, None) if store is not None else None


async def repo_call(
    handler_or_server: Any,
    subrepo_name: str,
    names: tuple[str, ...],
    *args: Any,
    default: Any = None,
) -> Any:
    obj = subrepo(handler_or_server, subrepo_name)
    return await ac._call(obj, names, *args, default=default)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def business_domain_identity(handler_or_server: Any, request: Any) -> tuple[int, bool]:
    """Resolve (userID, canAdmin) for business-domain endpoints."""
    server = server_of(handler_or_server)
    user = await ac.request_user(request, True, server)
    if not ac.auth_required():
        if user is not None:
            return int(getattr(user, "id", 0) or 0), True
        return 0, True
    if user is None:
        return 0, False
    return int(getattr(user, "id", 0) or 0), bool(await ac.is_platform_admin(request, server))


async def request_user_id(handler_or_server: Any, request: Any, *, allow_bearer: bool = True) -> int:
    user = await ac.request_user(request, allow_bearer, server_of(handler_or_server))
    if user is None:
        return 0
    return int(getattr(user, "id", 0) or 0)


def unwrap(value: Any) -> Any:
    """Unwrap value/optional tuples returned by collaborators."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0]
    return value


async def maybe_ok(value: Any) -> tuple[Any, bool]:
    """Normalize a possibly tuple-shaped lookup into (value, ok)."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0], value[1]
    if value is None:
        return None, False
    return value, True


__all__ = [
    "business_domain_identity",
    "maybe_ok",
    "now_utc",
    "repo_call",
    "request_user_id",
    "server_of",
    "store_of",
    "subrepo",
    "unwrap",
]