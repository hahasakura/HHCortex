"""Platform release check, cache and endpoint tests."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import Server, create_app, new_server
from hhcortex.httpapi import platform_release as pr
from hhcortex.repo import open_test


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser]) -> None:
        self.users = users

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Server, **transport_kwargs: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app, **transport_kwargs)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


async def _seed_users(store: Any) -> tuple[AuthUser, AuthUser]:
    await store.users.put_user(models.User(id=71, login_name="release-admin"))
    await store.users.put_user(models.User(id=72, login_name="release-member"))
    await store.users.grant_platform_admin("release-admin")
    admin = AuthUser(id=71, login_name="release-admin")
    member = AuthUser(id=72, login_name="release-member")
    return admin, member


def test_platform_release_is_newer():
    cases = [
        ("v0.4.9", "v0.4.10", True),
        ("v0.4.10", "v0.4.10", False),
        ("v0.4.10-rc.2", "v0.4.10", True),
        ("v0.5.0-rc.1", "v0.4.10", False),
        ("v0.4.10", "v0.5.0-rc.1", False),
        ("main", "v0.4.10", False),
    ]
    for current, latest, want in cases:
        assert pr.platform_release_is_newer(current, latest) is want, (current, latest)


def test_is_stable_platform_release():
    assert pr.is_stable_platform_release("v1.2.3") is True
    assert pr.is_stable_platform_release("v1.2.3-rc.1") is False
    assert pr.is_stable_platform_release("main") is False
    assert pr.is_stable_platform_release("") is False


@pytest.mark.asyncio
async def test_fetch_platform_release():
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        assert request.headers.get("authorization", "") == ""
        assert request.headers.get("accept") == "application/vnd.github+json"
        if request.url.path == "/error":
            return httpx.Response(429)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://example.com/latest"})
        if request.url.path == "/draft":
            return httpx.Response(
                200, json={"tag_name": "v0.4.5", "published_at": "2026-12-02T15:00:00Z", "draft": True}
            )
        if request.url.path == "/prerelease":
            return httpx.Response(200, json={"tag_name": "v0.4.6-rc.1", "published_at": "2026-12-02T15:00:00Z"})
        if request.url.path == "/bad-date":
            return httpx.Response(200, json={"tag_name": "v0.4.5", "published_at": "not-a-date"})
        if request.url.path == "/no-date":
            return httpx.Response(200, json={"tag_name": "v0.4.5"})
        return httpx.Response(
            200,
            json={
                "tag_name": "v0.4.5",
                "published_at": "2026-12-02T15:00:00Z",
                "html_url": "https://example.com",
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, timeout=3.0) as client:
        got = await pr.fetch_platform_release(client, "https://api.github.test/latest")
        want = pr.PlatformRelease(
            version="v0.4.5",
            date="2026-12-02",
            url=pr.PLATFORM_GITHUB_RELEASE_PAGE + "v0.4.5",
        )
        assert got == want
        assert seen_headers[0].get("user-agent") == "HHCortex release check"

        assert await pr.fetch_platform_release(client, "https://api.github.test/error") == pr.PlatformRelease()
        assert await pr.fetch_platform_release(client, "https://api.github.test/redirect") == pr.PlatformRelease()
        assert await pr.fetch_platform_release(client, "https://api.github.test/draft") == pr.PlatformRelease()
        assert await pr.fetch_platform_release(client, "https://api.github.test/prerelease") == pr.PlatformRelease()
        assert await pr.fetch_platform_release(client, "https://api.github.test/bad-date") == pr.PlatformRelease()

        no_date = await pr.fetch_platform_release(client, "https://api.github.test/no-date")
        assert no_date == pr.PlatformRelease(
            version="v0.4.5",
            url=pr.PLATFORM_GITHUB_RELEASE_PAGE + "v0.4.5",
        )
        assert "date" not in no_date.to_wire()


class _HeldResponse:
    def __init__(self, status_code: int, content: bytes) -> None:
        self.status_code = status_code
        self.content = content


class _HeldClient:
    def __init__(self) -> None:
        self.started: asyncio.Queue[asyncio.Future[int]] = asyncio.Queue()
        self.endpoints: list[str] = []

    async def get(self, endpoint: str, **kwargs: Any) -> _HeldResponse:
        self.endpoints.append(endpoint)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[int] = loop.create_future()
        await self.started.put(fut)
        status = await fut
        return _HeldResponse(
            status,
            b'{"tag_name":"v0.4.5","published_at":"2026-12-02T15:00:00Z"}',
        )


async def _wait_for_cache_idle(cache: pr.PlatformReleaseCache) -> None:
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not cache.refreshing:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("background release check did not finish")


async def test_platform_release_notice_and_cache(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HHCORTEX_RELEASE_CHECK", "1")
    monkeypatch.setenv("HHCORTEX_OFFLINE", "0")
    monkeypatch.setenv("HHCORTEX_RELEASE_VERSION", "v0.4.3")

    client = _HeldClient()
    cache = pr.PlatformReleaseCache(client=client)
    monkeypatch.setattr(pr, "platformReleases", cache)

    async with _store() as store:
        admin, member = await _seed_users(store)
        server = new_server(
            store=store,
            docker_ready=False,
            auth_client=FakeAuthClient({"admin-token": admin, "member-token": member}),
            release_version="v0.4.3",
        )
        admin_cookies = {"agentflow_user": "admin-token"}
        member_cookies = {"agentflow_user": "member-token"}

        async with _client(server) as http:
            async def check(cookies: dict[str, str] | None, want: dict[str, Any]) -> None:
                response = await http.get("/api/platform/release", cookies=cookies)
                assert response.status_code == 200
                assert response.headers.get("cache-control") == "no-store"
                assert response.json() == want, (response.status_code, response.text)

            await check(None, {})
            await check(member_cookies, {})
            server.release_version = ""
            await check(admin_cookies, {})
            server.release_version = "v0.4.3"

            monkeypatch.setenv("HHCORTEX_RELEASE_CHECK", "0")
            await check(admin_cookies, {})
            monkeypatch.setenv("HHCORTEX_RELEASE_CHECK", "1")
            monkeypatch.setenv("HHCORTEX_OFFLINE", "1")
            await check(admin_cookies, {})
            monkeypatch.setenv("HHCORTEX_OFFLINE", "0")

            assert client.started.empty()

            await check(admin_cookies, {"checking": True})
            fut = await asyncio.wait_for(client.started.get(), 1.0)
            assert client.endpoints == [pr.PLATFORM_GITHUB_RELEASE_API]
            # The upstream response is held back while more requests use the API.
            await check(admin_cookies, {"checking": True})
            await check(member_cookies, {})
            fut.set_result(200)
            await _wait_for_cache_idle(cache)
            want = {
                "version": "v0.4.5",
                "date": "2026-12-02",
                "url": pr.PLATFORM_GITHUB_RELEASE_PAGE + "v0.4.5",
            }
            await check(admin_cookies, want)
            await check(member_cookies, {})
            server.release_version = "v0.4.6"
            await check(admin_cookies, {})

            # The previous release stays available during and after a failed refresh.
            server.release_version = "v0.4.3"
            cache.until = 0.0
            await check(admin_cookies, want)
            fut2 = await asyncio.wait_for(client.started.get(), 1.0)
            fut2.set_result(503)
            await _wait_for_cache_idle(cache)
            await check(admin_cookies, want)
            delay = cache.until - time.time()
            assert 14 * 60 < delay <= 15 * 60
            assert client.started.empty()
            assert len(client.endpoints) == 2