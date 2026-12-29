"""Every HTTP call runs through an in-process ``httpx.MockTransport`` installed by
monkeypatching ``httpx.AsyncClient`` in the gongfeng module; no external
network or Windows/POSIX-specific behavior is involved.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hhcortex import gongfeng
from hhcortex.gongfeng import (
    DEFAULT_TTL_SECONDS,
    MAX_RESPONSE_BYTES,
    REPOSITORY_SCOPE,
    Config,
    GongfengError,
    Token,
    _redact,
    _request,
    _request_token,
    _truncate,
    authorize_url,
    config_from_env,
    exchange,
    refresh,
    username,
)


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(gongfeng.httpx, "AsyncClient", factory)


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode("utf-8"))


async def test_do_returns_status_and_body(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(418, content=b"payload")

    _install_transport(monkeypatch, handler)
    status, body = await _request("GET", "https://git.example.test/x")
    assert status == 418
    assert body == b"payload"


async def test_do_limits_response_body(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1024))

    _install_transport(monkeypatch, handler)
    status, body = await _request("GET", "https://git.example.test/x")
    assert status == 200
    assert len(body) == MAX_RESPONSE_BYTES


async def test_do_wraps_connection_error(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _install_transport(monkeypatch, handler)
    with pytest.raises(GongfengError) as err:
        await _request("GET", "https://git.example.test/x")
    assert str(err.value).startswith("无法连接工蜂：")


async def test_gongfeng_oauth_responses(monkeypatch: pytest.MonkeyPatch):
    token_form: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            form = _form(request)
            token_form.clear()
            token_form.update(form)
            code = form.get("code", [""])[0]
            if code == "bad-json":
                return httpx.Response(200, content=b"{")
            if code == "missing":
                return httpx.Response(200, content=b'{"error":"denied"}')
            if form.get("refresh_token", [""])[0] == "http-error":
                return httpx.Response(400, content=b"secret")
            return httpx.Response(200, json={"access_token": "access", "expires_in": 60})
        if path == "/api/user":
            assert request.headers.get("Authorization") == "Bearer access"
            return httpx.Response(200, content=b'{"username":" alice "}')
        if path == "/api/bad":
            return httpx.Response(401, content=b"no")
        return httpx.Response(404, content=b"not found")

    _install_transport(monkeypatch, handler)
    cfg = Config(
        client_id="id",
        client_secret="secret",
        redirect_uri="https://app/cb",
        authorize_url="https://git.example.test/authorize",
        token_url="https://git.example.test/token",
        api_base="https://git.example.test/api",
    )
    url = authorize_url(cfg, "state")
    assert "scope=" in url and "state=state" in url
    token = await exchange(cfg, "ok")
    assert token.access_token == "access"
    assert "grant_type=authorization_code" in _encode_form(token_form)
    refreshed = await refresh(cfg, "refresh")
    assert refreshed.refresh_token == "refresh"
    user = await username(cfg, "access")
    assert user == " alice "
    for code in ("bad-json", "missing"):
        with pytest.raises(GongfengError):
            await exchange(cfg, code)
    with pytest.raises(GongfengError) as http_err:
        await refresh(cfg, "http-error")
    assert "secret" not in str(http_err.value)
    assert "***" in str(http_err.value)
    bad_cfg = replace(cfg, api_base="https://git.example.test/api/bad")
    with pytest.raises(GongfengError):
        await username(bad_cfg, "access")


def _encode_form(form: dict[str, list[str]]) -> str:
    from urllib.parse import urlencode

    return urlencode({key: values[0] for key, values in sorted(form.items())})


async def test_gongfeng_config_helpers(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_CLIENT_ID", " id ")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_CLIENT_SECRET", " secret ")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_REDIRECT_URI", " cb ")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_AUTHORIZE_URL", "")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_TOKEN_URL", "")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_API_BASE", "")
    cfg = config_from_env()
    assert not cfg.enabled()
    assert cfg.api_base == ""
    assert cfg.client_id == "id"

    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    cfg = config_from_env()
    assert cfg.enabled()
    assert cfg.client_id == "id"
    assert cfg.api_base == "https://git.review.test/api/v3"

    with pytest.raises(GongfengError):
        authorize_url(Config(), "x")
    bad_url = replace(cfg, authorize_url="://%")
    with pytest.raises(GongfengError):
        authorize_url(bad_url, "x")
    with pytest.raises(GongfengError):
        await _request_token(Config(), {})

    now = dt.datetime.fromtimestamp(100, tz=dt.UTC)
    assert Token().expiry(now) - now == dt.timedelta(seconds=DEFAULT_TTL_SECONDS)
    assert Token(expires_in=3).expiry(now) - now == dt.timedelta(seconds=3)
    assert _redact(Config(client_secret="secret"), "x secret y") == "x *** y"
    assert _truncate("  12345 ", 3) == "123"


def test_authorize_url_carries_app_and_scope():
    cfg = Config(
        client_id="app",
        client_secret="sec",
        redirect_uri="http://127.0.0.1:18767/api/auth/gongfeng/callback",
        authorize_url="https://git.example.com/oauth/authorize",
    )
    got = authorize_url(cfg, "state-1")
    assert got == (
        "https://git.example.com/oauth/authorize"
        "?client_id=app"
        "&redirect_uri=http%3A%2F%2F127.0.0.1%3A18767%2Fapi%2Fauth%2Fgongfeng%2Fcallback"
        "&response_type=code"
        "&scope=read_repository+write_repository"
        "&state=state-1"
    )
    query = parse_qs(urlsplit(got).query)
    assert query["scope"] == [REPOSITORY_SCOPE]
    assert "sec" not in got
    assert "client_secret" not in got


async def test_exchange_and_refresh(monkeypatch: pytest.MonkeyPatch):
    forms: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _form(request)
        forms.append(form)
        if form.get("grant_type", [""])[0] == "refresh_token":
            return httpx.Response(200, json={"access_token": "access-2", "expires_in": 100})
        return httpx.Response(
            200,
            json={
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_in": 7200,
                "token_type": "bearer",
            },
        )

    _install_transport(monkeypatch, handler)
    cfg = Config(
        client_id="app",
        client_secret="sec",
        redirect_uri="http://127.0.0.1/cb",
        token_url="https://git.example.test/token",
    )
    token = await exchange(cfg, "code-1")
    assert token.access_token == "access-1"
    assert token.refresh_token == "refresh-1"
    assert token.expires_in == 7200
    first_form = forms[0]
    assert first_form["grant_type"] == ["authorization_code"]
    assert first_form["code"] == ["code-1"]
    start = dt.datetime.fromtimestamp(0, tz=dt.UTC)
    assert token.expiry(start) - start == dt.timedelta(hours=2)

    next_token = await refresh(cfg, "refresh-1")
    assert next_token.access_token == "access-2"
    assert next_token.refresh_token == "refresh-1"
    assert forms[1]["grant_type"] == ["refresh_token"]
    assert forms[1]["refresh_token"] == ["refresh-1"]


async def test_oauth_callers_propagate_connection_error(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _install_transport(monkeypatch, handler)
    cfg = Config(
        client_id="id",
        client_secret="secret",
        redirect_uri="https://app/cb",
        authorize_url="https://git.example.test/authorize",
        token_url="https://git.example.test/token",
        api_base="https://git.example.test/api",
    )
    for call in (
        username(cfg, "access"),
        exchange(cfg, "code"),
        refresh(cfg, "refresh"),
    ):
        with pytest.raises(GongfengError) as err:
            await call
        assert str(err.value).startswith("无法连接工蜂：")


async def test_oauth_callers_reject_unusable_payloads(monkeypatch: pytest.MonkeyPatch):
    big = "y" * (MAX_RESPONSE_BYTES + 4096)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api-blank/user":
            return httpx.Response(200, content=b'{"username":"  "}')
        if path == "/api-badjson/user":
            return httpx.Response(200, content=b"{")
        if path == "/api-huge/user":
            return httpx.Response(200, content=('{"username":"' + big + '"}').encode("utf-8"))
        if path == "/token":
            form = _form(request)
            code = form.get("code", [""])[0]
            if code == "empty":
                return httpx.Response(200, content=b"{}")
            if code == "described":
                return httpx.Response(
                    200,
                    content=b'{"error":"denied","error_description":"bad secret for id"}',
                )
            if code == "huge-error":
                return httpx.Response(502, content=big.encode("utf-8"))
        return httpx.Response(404, content=b"not found")

    _install_transport(monkeypatch, handler)
    cfg = Config(
        client_id="id",
        client_secret="secret",
        redirect_uri="https://app/cb",
        authorize_url="https://git.example.test/authorize",
        token_url="https://git.example.test/token",
    )
    for api in ("/api-blank", "/api-badjson", "/api-huge"):
        c = replace(cfg, api_base="https://git.example.test" + api)
        with pytest.raises(GongfengError) as err:
            await username(c, "access")
        assert str(err.value) == "工蜂用户信息无法解析"

    with pytest.raises(GongfengError) as empty_err:
        await exchange(cfg, "empty")
    assert "响应里没有 access_token" in str(empty_err.value)

    with pytest.raises(GongfengError) as described_err:
        await exchange(cfg, "described")
    message = str(described_err.value)
    assert "bad *** for id" in message
    assert "denied" not in message

    with pytest.raises(GongfengError) as huge_err:
        await exchange(cfg, "huge-error")
    message = str(huge_err.value)
    assert message.startswith("工蜂令牌接口返回 HTTP 502：")
    assert len(message) <= 512