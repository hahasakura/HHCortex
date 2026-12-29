"""Interactive browser-session resolution for API token administration."""

from __future__ import annotations

from starlette.requests import Request

from . import auth_context as ac


async def interactive_user(request: Request, server: object = None):
    """Resolve the browser-session actor; Bearer callers are never accepted.

    ``userAccessAuth`` attaches Bearer callers to the request state, so the
    token is rejected first and the cookie is resolved again instead of
    trusting the cached identity.
    """
    _raw, bearer = ac.bearer_token(request)
    if bearer:
        return None
    return await ac.request_user(request, False, server)


async def interactive_token_owner(request: Request, server: object = None):
    """Compatibility alias for the helper used by token handlers."""
    return await interactive_user(request, server)


__all__ = ["interactive_token_owner", "interactive_user"]