"""Additional auth type, signed-request and client behaviour tests.

Complements ``test_auth.py`` with scenarios not directly asserted there:

- ``User.ToDomain`` nil handling and nil ``PhotoCache`` branches: Python has no nil receiver, so the nil branch is exercised through unbound ``AuthUser.to_domain(None)`` and ``PhotoCache.get(None, ...)`` calls.
- Stricter URL rejection (whitespace or malformed host/port) and caller error classification; headers are built directly in Python.
- Code trimming and query escaping on the SSO gateway request plus RFC3339Nano-style ``authTime`` formatting.

All HTTP traffic runs through in-process ``httpx.MockTransport``; no external
network, MySQL or Docker is used.
"""

from __future__ import annotations

import datetime as dt
from urllib.parse import quote_plus

import httpx
import pytest

from hhcortex.auth import (
    AuthUser,
    Client,
    Config,
    PhotoCache,
    PhotoRequestError,
    generate_rio_headers,
)
from hhcortex.auth.client import _format_go_time


def test_auth_user_to_domain_matches_go_conversion():
    user = AuthUser(
        id=7,
        staff_id=3,
        login_name="alice",
        chinese_name="爱丽丝",
        dept_id=4,
        dept_name="平台",
    )
    converted = user.to_domain()
    assert converted.id == 7
    assert converted.staff_id == 3
    assert converted.login_name == "alice"
    assert converted.chinese_name == "爱丽丝"
    assert converted.dept_id == 4
    assert converted.dept_name == "平台"

    empty = AuthUser.to_domain(None)
    assert empty.id == 0
    assert empty.login_name == ""


def test_photo_cache_nil_receiver_branches():
    assert PhotoCache.get(None, "x") == (b"", "", False)
    PhotoCache.set(None, "x", b"x", "image/png")
    PhotoCache.clear(None)
    assert PhotoCache.get(None, "x") == (b"", "", False)


def test_go_time_format_matches_rfc3339_nano():
    assert _format_go_time(dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)) == "2026-01-02T03:04:05Z"
    assert (
        _format_go_time(dt.datetime(2026, 1, 2, 3, 4, 5, 120000, tzinfo=dt.UTC))
        == "2026-01-02T03:04:05.12Z"
    )
    assert (
        _format_go_time(dt.datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=dt.UTC))
        == "2026-01-02T03:04:05.123456Z"
    )


def test_signed_get_rejects_malformed_urls_matching_go_parser():
    client = Client(Config(paas_id="p", app_token="t", auth_host="https://sso.example.com"))
    for bad in (
        "http://bad host/auth",
        "https://?x",
        "https://[::1/auth",
        "https://sso.example.com:bad/auth",
    ):
        with pytest.raises(ValueError):
            client.build_signed_get_headers(bad, "application/json")

    headers = client.build_signed_get_headers("https://sso.example.com/auth?code=x", "image/png")
    assert headers["Accept"] == "image/png"
    assert headers["x-rio-signature"] == generate_rio_headers(
        "p", "t", headers["x-rio-timestamp"], headers["x-rio-nonce"]
    )["x-rio-signature"]


async def test_exchange_code_trims_code_and_escapes_query():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["query"] = request.url.query
        seen["code"] = request.url.params.get("code")
        return httpx.Response(200, json={"Data": {"StaffId": 7, "LoginName": "alice"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", auth_uri="/auth"),
            http_client=http,
        )
        user = await client.exchange_code("  a+b/c?d=e&f  ")

    assert not user.is_guest
    assert user.staff_id == 7
    assert seen["code"] == "a+b/c?d=e&f"
    assert seen["query"] == ("code=" + quote_plus("a+b/c?d=e&f")).encode("ascii")


async def test_exchange_code_whitespace_code_skips_gateway():
    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("gateway must not be called for a blank code")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", auth_uri="/auth"),
            http_client=http,
        )
        user = await client.exchange_code("   ")

    assert user.is_guest
    assert user.login_name == "guest"


async def test_fetch_photo_cache_key_uses_normalized_spec_and_username():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"Content-Type": "image/png"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", photo_uri="/photo"),
            http_client=http,
        )
        first = await client.fetch_photo(" Alice.PNG ", 120)
        second = await client.fetch_photo("Alice", 80)

    assert first == second
    assert calls == ["/photo/100/Alice.png"]


async def test_signed_request_build_failure_does_not_cache_photo():
    client = Client(
        Config(paas_id="p", app_token="t", auth_host="http://bad host", auth_uri="/auth", photo_uri="/photo")
    )
    user = await client.exchange_code("code-1")
    assert user.is_guest

    with pytest.raises(PhotoRequestError) as err:
        await client.fetch_photo("alice", 100)
    assert "create photo request failed" in str(err.value)
    assert client.photo_cache.get("100:alice") == (b"", "", False)