"""Auth tests for session cookies, avatars and the SSO client."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from hhcortex.auth import (
    AuthUser,
    Client,
    Config,
    CredentialsNotConfiguredError,
    InvalidUsernameError,
    PhotoCache,
    PhotoNotFoundError,
    PhotoRequestError,
    avatar_url,
    generate_rio_headers,
    new_client_from_env,
    normalize_photo_spec,
    parse_signed_user,
    sanitize_username,
    sign_user,
)
from hhcortex.auth import client as auth_client
from hhcortex.auth import photo as auth_photo

# --- Session types ---


def test_sign_and_parse_round_trip():
    user = AuthUser(id=7, staff_id=3, login_name="alice", chinese_name="爱丽丝", dept_id=2, dept_name="平台")
    token = sign_user(user, "secret")
    b64_payload, signature = token.split(".")
    expected = hmac.new(b"secret", b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    assert signature == expected
    assert "=" not in b64_payload
    raw = base64.urlsafe_b64decode(b64_payload + "=" * (-len(b64_payload) % 4))
    payload = json.loads(raw)
    assert payload == {
        "id": 7,
        "staffId": 3,
        "loginName": "alice",
        "chineseName": "爱丽丝",
        "deptId": 2,
        "deptName": "平台",
        "isGuest": False,
        "authTime": "0001-01-01T00:00:00Z",
    }

    parsed = parse_signed_user(token, "secret")
    assert parsed.id == 7
    assert parsed.login_name == "alice"
    assert parsed.chinese_name == "爱丽丝"
    assert parsed.auth_time == "0001-01-01T00:00:00Z"
    assert parsed.is_platform_admin is False
    assert parsed.avatar_url == ""


def test_wire_omitempty_fields_and_go_escaping():
    user = AuthUser(
        id=1,
        login_name="a<b&c>",
        is_guest=True,
        is_platform_admin=True,
        auth_time="2026-12-19T10:00:00Z",
        avatar_url="/api/auth/photo/100/alice.png",
    )
    token = sign_user(user, "k")
    b64_payload, _ = token.split(".")
    raw = base64.urlsafe_b64decode(b64_payload + "=" * (-len(b64_payload) % 4)).decode("utf-8")
    assert "\\u003c" in raw and "\\u003e" in raw and "\\u0026" in raw
    assert json.loads(raw)["loginName"] == "a<b&c>"

    parsed = parse_signed_user(token, "k")
    assert parsed.is_guest is True
    assert parsed.is_platform_admin is True
    assert parsed.avatar_url == "/api/auth/photo/100/alice.png"
    assert parsed.to_wire()["isPlatformAdmin"] is True
    assert parsed.to_wire()["avatarUrl"] == "/api/auth/photo/100/alice.png"


def test_bad_tokens_and_nil_user():
    user = AuthUser(id=7, login_name="alice")
    token = sign_user(user, "secret")
    payload_part = token.split(".")[0]

    with pytest.raises(ValueError) as fmt:
        parse_signed_user("bad", "secret")
    assert str(fmt.value) == "invalid token format"

    with pytest.raises(ValueError) as fmt2:
        parse_signed_user(token + ".x", "secret")
    assert str(fmt2.value) == "invalid token format"

    with pytest.raises(ValueError) as sig:
        parse_signed_user(payload_part + ".bad", "secret")
    assert str(sig.value) == "invalid token signature"

    with pytest.raises(ValueError):
        parse_signed_user(token, "other-secret")

    with pytest.raises(ValueError) as nil:
        sign_user(None, "x")
    assert str(nil.value) == "user is nil"


# --- Avatar and photo helpers ---


def test_normalize_photo_spec():
    cases = [
        (0, 100), (-10, 100), (30, 48), (48, 48), (60, 48), (80, 100),
        (100, 100), (120, 100), (130, 150), (150, 150), (200, 150), (500, 500), (800, 500),
    ]
    for value, want in cases:
        assert normalize_photo_spec(value) == want


def test_normalize_photo_spec_boundaries_and_legacy():
    def legacy(spec: int) -> int:
        if spec <= 0:
            return 100
        if spec <= 48:
            return 48
        if spec <= 100:
            return 48 if spec <= 74 else 100
        if spec <= 150:
            return 100 if spec <= 125 else 150
        return 150 if spec <= 300 else 500

    for spec in range(-1000, 1001):
        assert normalize_photo_spec(spec) == legacy(spec)


def test_sanitize_username():
    good = {
        "zhangsan": "zhangsan",
        "  zhangsan.png  ": "zhangsan",
        "lisi.PNG": "lisi",
        "john.doe": "john.doe",
        "user-123_test": "user-123_test",
    }
    for raw, want in good.items():
        assert sanitize_username(raw) == want
    for raw in ("", "   ", "../admin", "admin/../../etc", "user;cat /etc/passwd", "user<script>", ".png", "../a", "a/b", "a b"):
        with pytest.raises(InvalidUsernameError):
            sanitize_username(raw)


def test_avatar_url():
    assert avatar_url("zhangsan", 100) == "/api/auth/photo/100/zhangsan.png"
    assert avatar_url("lisi.png", 48) == "/api/auth/photo/48/lisi.png"
    assert avatar_url("bad/user", 100) == ""
    assert avatar_url("../x", 100) == ""
    assert "/100/alice.png" in avatar_url("alice", 125)
    for spec in (-1, 1, 48, 74, 75, 125, 126, 300, 301):
        assert normalize_photo_spec(spec) in (48, 100, 150, 500)


def test_photo_cache_branches():
    cache = PhotoCache(ttl=0.001, max_size=2)
    cache.set("a", b"a", "image/png")
    cache.set("b", b"b", "image/png")
    cache.set("c", b"c", "image/png")
    data, ct, ok = cache.get("c")
    assert ok and data == b"c" and ct == "image/png"

    # Expire "c" and make sure get reports a miss.
    with cache._lock:
        cache._entries["c"].expire_at = time.time() - 1
    assert cache.get("c") == (b"", "", False)

    cache.set("d", b"d", "image/png")
    cache.set("e", b"e", "image/png")
    cache.set("f", b"f", "image/png")
    assert len(cache) <= 2
    cache.clear()
    assert len(cache) == 0

    nil_cache = None
    assert nil_cache is None
    assert PhotoCache().get("missing") == (b"", "", False)


# --- SSO client ---


def test_generate_rio_headers():
    headers = generate_rio_headers("test_paas", "test_secret_key", "1700000000", "4321")
    assert headers["x-rio-paasid"] == "test_paas"
    assert headers["x-rio-nonce"] == "4321"
    assert headers["x-rio-timestamp"] == "1700000000"
    expected = hashlib.sha256(b"1700000000test_secret_key43211700000000").hexdigest().upper()
    assert headers["x-rio-signature"] == expected

    client = Client(Config(paas_id="test_paas", app_token="test_secret_key"))
    live = client.generate_rio_headers()
    assert len(live["x-rio-timestamp"]) >= 10
    assert len(live["x-rio-nonce"]) == 4
    assert live["x-rio-signature"] == generate_rio_headers(
        "test_paas", "test_secret_key", live["x-rio-timestamp"], live["x-rio-nonce"]
    )["x-rio-signature"]


def test_config_defaults_and_session_secret(monkeypatch):
    client = Client(Config(paas_id="p"))
    assert client.cfg.auth_host == ""
    assert client.cfg.auth_uri == ""
    assert client.cfg.photo_uri == ""
    assert client.cfg.timeout == 5.0
    # Without app token, a unique process secret is used; cookies round-trip with it.
    assert client.cfg.session_secret == client.process_session_secret
    token = client.sign_user(AuthUser(id=3, login_name="alice"))
    assert client.parse_signed_user(token).id == 3

    # App token doubles as session secret when none is configured.
    derived = Client(Config(app_token="token-123"))
    assert derived.cfg.session_secret == "token-123"

    # Slashes are normalized on URIs and trimmed on host/photo.
    normalized = Client(
        Config(auth_host="https://sso.example.com/", auth_uri="sso/auth/", photo_uri="sso/photo/", timeout=2.5)
    )
    assert normalized.cfg.auth_host == "https://sso.example.com"
    assert normalized.cfg.auth_uri == "/sso/auth/"
    assert normalized.cfg.photo_uri == "/sso/photo"
    assert normalized.cfg.timeout == 2.5


def test_new_client_from_env(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SSO_PAAS_ID", "paas-env")
    monkeypatch.setenv("AGENTFLOW_SSO_APP_TOKEN", "token-env")
    monkeypatch.setenv("AGENTFLOW_SSO_AUTH_HOST", "https://sso.example.com/")
    monkeypatch.setenv("AGENTFLOW_SSO_AUTH_URI", "/auth")
    monkeypatch.setenv("AGENTFLOW_SSO_PHOTO_URI", "/photo")
    monkeypatch.setenv("AGENTFLOW_SSO_LOGIN_URL", "https://sso.example.com/signin")
    monkeypatch.setenv("AGENTFLOW_APP_DOMAIN", "lf.example.com")
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    client = new_client_from_env()
    assert client.cfg.paas_id == "paas-env"
    assert client.cfg.app_token == "token-env"
    assert client.cfg.auth_host == "https://sso.example.com"
    assert client.cfg.auth_uri == "/auth"
    assert client.cfg.photo_uri == "/photo"
    assert client.cfg.login_url == "https://sso.example.com/signin"
    assert client.cfg.app_domain == "lf.example.com"
    assert client.cfg.session_secret == "token-env"

    monkeypatch.setenv("SESSION_SECRET", "stable-secret")
    assert new_client_from_env().cfg.session_secret == "stable-secret"


def test_signed_get_headers_and_url_validation():
    client = Client(Config(paas_id="paas-1", app_token="token-1", auth_host="https://sso.example.com"))
    headers = client.build_signed_get_headers("https://sso.example.com/auth?code=x", "application/json")
    assert headers["Accept"] == "application/json"
    assert headers["x-rio-paasid"] == "paas-1"
    ts, nonce = headers["x-rio-timestamp"], headers["x-rio-nonce"]
    assert ts and len(nonce) == 4
    assert headers["x-rio-signature"] == generate_rio_headers("paas-1", "token-1", ts, nonce)["x-rio-signature"]

    with pytest.raises(ValueError):
        client.build_signed_get_headers("://bad url", "application/json")
    with pytest.raises(ValueError):
        client.build_signed_get_headers("http://bad host\x7f", "application/json")
    with pytest.raises(ValueError):
        client.build_signed_get_headers("", "application/json")


def _transport(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_exchange_code_success_and_signed_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["code"] = request.url.params.get("code")
        seen["paas"] = request.headers.get("x-rio-paasid")
        seen["signature"] = request.headers.get("x-rio-signature")
        seen["accept"] = request.headers.get("accept")
        seen["ts"] = request.headers.get("x-rio-timestamp")
        seen["nonce"] = request.headers.get("x-rio-nonce")
        assert seen["signature"] == generate_rio_headers("paas_ex", "token_ex", seen["ts"], seen["nonce"])["x-rio-signature"]
        return httpx.Response(200, json={
            "Ret": 0,
            "ErrCode": 0,
            "ErrMsg": "",
            "Data": {
                "StaffId": 12345,
                "LoginName": "example-maintainer",
                "ChineseName": "示例丙",
                "DeptId": 678,
                "DeptName": "技术工程事业群",
            },
        })

    async with _transport(handler) as http:
        client = Client(
            Config(paas_id="paas_ex", app_token="token_ex", auth_host="https://sso.example.com", auth_uri="/sso/access-token"),
            http_client=http,
        )
        user = await client.exchange_code("valid_code_123")
    assert seen["method"] == "GET"
    assert seen["code"] == "valid_code_123"
    assert seen["paas"] == "paas_ex"
    assert seen["accept"] == "application/json"
    assert user.is_guest is False
    assert user.staff_id == 12345
    assert user.login_name == "example-maintainer"
    assert user.chinese_name == "示例丙"
    assert user.dept_id == 678
    assert user.dept_name == "技术工程事业群"
    assert user.auth_time.endswith("Z")


async def test_exchange_code_degradation_cases():
    # Missing credentials fall back to guest.
    user = await Client(Config()).exchange_code("some_code")
    assert user.is_guest and user.chinese_name == "访客" and user.login_name == "guest"

    # Empty code falls back to guest.
    user = await Client(Config(paas_id="p", app_token="t")).exchange_code("")
    assert user.is_guest

    # Remote error falls back to guest.
    async with _transport(lambda r: httpx.Response(502, json={"Ret": 502, "ErrMsg": "gateway error"})) as http:
        client = Client(Config(paas_id="p", app_token="t", auth_host="https://sso.example.com"), http_client=http)
        user = await client.exchange_code("any_code")
    assert user.is_guest

    # Non-zero Ret falls back to guest.
    async with _transport(lambda r: httpx.Response(200, json={"Ret": 1001, "ErrMsg": "code expired"})) as http:
        client = Client(Config(paas_id="p", app_token="t", auth_host="https://sso.example.com"), http_client=http)
        user = await client.exchange_code("expired_code")
    assert user.is_guest

    # Invalid JSON falls back to guest.
    async with _transport(lambda r: httpx.Response(200, text="not json")) as http:
        client = Client(Config(paas_id="p", app_token="t", auth_host="https://sso.example.com"), http_client=http)
        user = await client.exchange_code("garbled")
    assert user.is_guest

    # Missing auth URI falls back to guest without a request.
    def fail(request):
        raise AssertionError("gateway must not be called")

    async with _transport(fail) as http:
        client = Client(Config(paas_id="app", app_token="token", auth_host="http://127.0.0.1:1"), http_client=http)
        user = await client.exchange_code("code")
    assert user.is_guest


async def test_exchange_code_chinese_name_falls_back_to_login_name():
    async with _transport(lambda r: httpx.Response(200, json={"Data": {"StaffId": 7, "LoginName": " alice "}})) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", auth_uri="/auth"),
            http_client=http,
        )
        user = await client.exchange_code("code-1")
    assert not user.is_guest
    assert user.login_name == "alice"
    assert user.chinese_name == "alice"
    assert user.staff_id == 7


def test_login_url():
    assert Client(Config(paas_id="app", app_token="token")).login_url("https://lf.example.com/") == "/login.html"
    assert Client(Config(paas_id="app", login_url="https://sso.example.com/signin")).login_url("https://lf.example.com/") == "/login.html"
    got = Client(Config(paas_id="app id", app_token="token", login_url="https://sso.example.com/signin")).login_url(
        "https://lf.example.com/#/x"
    )
    assert got == "https://sso.example.com/signin?oauth=true&appkey=app+id&url=https%3A%2F%2Flf.example.com%2F%23%2Fx"
    got = Client(Config(paas_id="app", app_token="token", login_url="https://sso.example.com/signin?tenant=a")).login_url(
        "https://lf.example.com/"
    )
    assert got.startswith("https://sso.example.com/signin?tenant=a&oauth=true&appkey=app&url=")
    got = Client(Config(paas_id="app", app_token="token", app_domain="lf.example.com", login_url="https://sso.example.com/signin")).login_url("")
    assert got.endswith("&url=http%3A%2F%2Flf.example.com%2F")


async def test_fetch_photo_success_cache_and_signed_request():
    calls = {"count": 0}
    fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR..."

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        assert request.method == "GET"
        assert request.url.path == "/sso/photo/100/zhangsan.png"
        assert request.headers.get("x-rio-paasid") == "test_paas"
        assert request.headers.get("x-rio-signature")
        assert request.headers.get("accept") == "image/png,image/*;q=0.8,*/*;q=0.5"
        return httpx.Response(200, content=fake_png, headers={"Content-Type": "image/png"})

    async with _transport(handler) as http:
        client = Client(
            Config(paas_id="test_paas", app_token="test_token", auth_host="https://sso.example.com", photo_uri="/sso/photo"),
            http_client=http,
        )
        data, ct = await client.fetch_photo("zhangsan", 100)
        assert data == fake_png and ct == "image/png"
        assert calls["count"] == 1

        data_cached, ct_cached = await client.fetch_photo("zhangsan.png", 100)
        assert data_cached == fake_png and ct_cached == "image/png"
        assert calls["count"] == 1

        client.clear_photo_cache()
        await client.fetch_photo("zhangsan", 100)
        assert calls["count"] == 2


async def test_fetch_photo_detects_content_type_and_errors():
    png = b"\x89PNG\r\n\x1a\n"

    async def not_found(request):
        return httpx.Response(404)

    async with _transport(not_found) as http:
        client = Client(
            Config(paas_id="test_paas", app_token="test_token", auth_host="https://sso.example.com", photo_uri="/sso/photo"),
            http_client=http,
        )
        with pytest.raises(PhotoNotFoundError) as err:
            await client.fetch_photo("unknown_user", 100)
        assert str(err.value) == "photo not found"

    # Missing credentials or path raise the sentinel error.
    with pytest.raises(CredentialsNotConfiguredError) as no_creds:
        await Client(Config()).fetch_photo("zhangsan", 100)
    assert str(no_creds.value) == "sso credentials not configured"
    with pytest.raises(CredentialsNotConfiguredError):
        await Client(Config(paas_id="test_paas", app_token="test_token", auth_host="https://sso.example.com")).fetch_photo(
            "zhangsan", 100
        )

    # Unexpected status and empty body.
    async with _transport(lambda r: httpx.Response(500, text="oops")) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", photo_uri="/photo"),
            http_client=http,
        )
        with pytest.raises(PhotoRequestError) as status_err:
            await client.fetch_photo("alice", 100)
        assert "unexpected status 500 from SSO photo: oops" in str(status_err.value)

    async with _transport(lambda r: httpx.Response(200, content=b"")) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", photo_uri="/photo"),
            http_client=http,
        )
        with pytest.raises(PhotoNotFoundError):
            await client.fetch_photo("alice", 100)

    # Text content type is replaced by sniffed PNG; non-image becomes image/png.
    async with _transport(lambda r: httpx.Response(200, content=png, headers={"Content-Type": "text/plain"})) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", photo_uri="/photo"),
            http_client=http,
        )
        _, ct = await client.fetch_photo("alice", 100)
        assert ct == "image/png"

    async with _transport(lambda r: httpx.Response(200, content=b"hello")) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", photo_uri="/photo"),
            http_client=http,
        )
        _, ct = await client.fetch_photo("bob", 100)
        assert ct == "image/png"

    with pytest.raises(InvalidUsernameError):
        await Client(Config()).fetch_photo("../bad", 100)


async def test_signed_request_build_failure_at_callers():
    client = Client(
        Config(paas_id="p", app_token="t", auth_host="http://bad host\x7f", auth_uri="/auth", photo_uri="/photo")
    )
    user = await client.exchange_code("code-1")
    assert user.is_guest

    with pytest.raises(PhotoRequestError) as err:
        await client.fetch_photo("alice", 100)
    assert "create photo request failed" in str(err.value)
    assert not isinstance(err.value, (PhotoNotFoundError, CredentialsNotConfiguredError))
    _, _, ok = client.photo_cache.get("100:alice")
    assert not ok


async def test_transport_failures_degrade():
    def broken(request):
        raise httpx.ConnectError("connection refused")

    async with _transport(broken) as http:
        client = Client(
            Config(paas_id="p", app_token="t", auth_host="https://sso.example.com", auth_uri="/auth", photo_uri="/photo"),
            http_client=http,
        )
        user = await client.exchange_code("code-1")
        assert user.is_guest
        with pytest.raises(PhotoRequestError) as err:
            await client.fetch_photo("alice", 100)
        assert "request SSO photo failed" in str(err.value)
        _, _, ok = client.photo_cache.get("100:alice")
        assert not ok


def test_fallback_guest_user_and_detect_content_type():
    from hhcortex.auth import fallback_guest_user

    guest = fallback_guest_user()
    assert guest.is_guest and guest.login_name == "guest" and guest.chinese_name == "访客"
    assert guest.auth_time.endswith("Z")
    assert auth_client.detect_content_type(b"\x89PNG\r\n\x1a\n") == "image/png"
    assert auth_client.detect_content_type(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert auth_client.detect_content_type(b"GIF89a") == "image/gif"
    assert auth_client.detect_content_type(b"RIFF1234WEBP") == "image/webp"
    assert auth_client.detect_content_type(b"BM1234") == "image/bmp"
    assert auth_client.detect_content_type(b"plain") == "application/octet-stream"
    assert auth_photo.normalize_photo_spec(0) == 100