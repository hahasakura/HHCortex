"""Shared streaming HTTP helper for managed CLI metadata and vendor requests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

RedirectCheck = Callable[[httpx.Request, list[httpx.Request]], Any]


class RedirectRejected(Exception):
    """A redirect was refused by the caller's policy."""


async def open_response(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
    check_redirect: RedirectCheck | None = None,
) -> httpx.Response:
    """Send a request without automatically following redirects.

    Redirect responses are handled here so the ``check_redirect`` callback
    (which receives the candidate request and the previous request chain) can
    refuse insecure, cross-origin or excessive redirects before the next
    request is sent.  The returned response has an open stream; callers must
    read and close it.
    """

    current_method = method
    current_url = url
    history: list[httpx.Request] = []
    while True:
        kwargs: dict[str, Any] = {"headers": headers}
        if timeout is not None:
            kwargs["timeout"] = timeout
        request = client.build_request(current_method, current_url, **kwargs)
        response = await client.send(request, stream=True, follow_redirects=False)
        history.append(request)
        location = response.headers.get("location")
        if response.status_code in REDIRECT_STATUSES and location:
            await response.aclose()
            next_url = str(request.url.join(location))
            if response.status_code in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                current_method = "GET"
            next_kwargs: dict[str, Any] = {"headers": headers}
            if timeout is not None:
                next_kwargs["timeout"] = timeout
            preview = client.build_request(current_method, next_url, **next_kwargs)
            if check_redirect is not None:
                try:
                    result = check_redirect(preview, list(history))
                    if result is not None and hasattr(result, "__await__"):
                        await result
                except Exception as exc:
                    raise RedirectRejected(str(exc)) from exc
            current_url = next_url
            continue
        return response


async def read_limited(response: httpx.Response, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes so callers can detect oversize bodies."""

    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in response.aiter_bytes():
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                break
    finally:
        await response.aclose()
    return b"".join(chunks)


__all__ = ["RedirectRejected", "open_response", "read_limited"]