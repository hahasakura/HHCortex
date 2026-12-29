"""Representative tests for auth, tokens, users, platform settings, sync and OAuth."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import (
    assistant_models,
    auth,
    auth_password,
    auth_register,
    auth_tokens,
    create_app,
    github_auth,
    gongfeng_oauth,
    new_server,
    platform_settings,
)
from hhcortex.httpapi import sync as sync_mod
from hhcortex.httpapi import users as users_mod
from hhcortex.repo import open_test


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser] | None = None) -> None:
        self.users = dict(users or {})
        self.exchange_users: dict[str, AuthUser] = {}
        self._config: dict[str, Any] = {
            "session_secret": "test-secret",
            "app_domain": "",
            "auth_host": "",
            "app_token": "",
            "login_url": "",
        }

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user

    def sign_user(self, user: AuthUser) -> str:
        token = "signed:" + user.login_name
        self.users[token] = user
        return token

    def exchange_code(self, code: str) -> AuthUser | None:
        return self.exchange_users.get(code)

    def config(self) -> dict[str, Any]:
        return dict(self._config)


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


async def _seed(store: Any) -> tuple[AuthUser, AuthUser, FakeAuthClient]:
    await store.users.put_user(
        models.User(id=71, login_name="platform-admin", chinese_name="Admin")
    )
    await store.users.put_user(
        models.User(id=72, login_name="member", chinese_name="Member")
    )
    await store.users.grant_platform_admin("platform-admin")
    admin = AuthUser(id=71, login_name="platform-admin", chinese_name="Admin")
    member = AuthUser(id=72, login_name="member", chinese_name="Member")
    auth_client = FakeAuthClient({"admin-token": admin, "member-token": member})
    return admin, member, auth_client


def _headers(token: str, *, origin: bool = True) -> dict[str, str]:
    headers = {"Cookie": "agentflow_user=" + token}
    if origin:
        headers["Origin"] = "http://testserver"
    return headers


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        if isinstance(payload, (bytes, bytearray)):
            self.content = bytes(payload)
        elif payload is None:
            self.content = b"{}"
        else:
            self.content = json.dumps(payload).encode("utf-8")


class FakeGithubClient:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> FakeResponse:
        self.calls.append((method, url, dict(headers or {}), content))
        return self.handler(method, url, dict(headers or {}), content)


async def test_auth_setup_register_password_current_photo_and_exchange(
    monkeypatch: pytest.MonkeyPatch,
):
    for name in (
        "AGENTFLOW_ALLOW_SIGNUP",
        "AGENTFLOW_LOCAL_LOGIN_USER",
        "AGENTFLOW_PREVIEW_LOCAL_LOGIN",
        "AGENTFLOW_AUTH_REQUIRED",
        "AGENTFLOW_TRUST_IDENTITY_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
    async with _store() as store:
        _admin, member, auth_client = await _seed(store)
        auth_client.exchange_users["good-code"] = AuthUser(
            id=0,
            login_name="exchange-user",
            chinese_name="Exchange",
            auth_time="2026-12-23T00:00:00Z",
        )
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        auth.register_routes(server)
        auth_password.register_routes(server)
        auth_register.register_routes(server)
        async with _client(server) as client:
            setup = await client.get("/api/auth/setup")
            assert setup.status_code == 200
            assert setup.json() == {"needsSetup": True, "signupEnabled": True}

            monkeypatch.setenv("AGENTFLOW_ALLOW_SIGNUP", "0")
            bootstrap_setup = await client.get("/api/auth/setup")
            assert bootstrap_setup.json() == {"needsSetup": True, "signupEnabled": True}
            monkeypatch.delenv("AGENTFLOW_ALLOW_SIGNUP", raising=False)

            bad_origin = await client.post(
                "/api/auth/register",
                json={"login": "newuser", "password": "password123"},
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["error"] == "invalid request origin"

            bad_login = await client.post(
                "/api/auth/register",
                json={"login": "a", "password": "password123"},
                headers={"Origin": "http://testserver"},
            )
            assert bad_login.status_code == 400
            assert "用户名需 2–64 位" in bad_login.json()["error"]

            bad_password = await client.post(
                "/api/auth/register",
                json={"login": "newuser", "password": "123"},
                headers={"Origin": "http://testserver"},
            )
            assert bad_password.status_code == 400
            assert "密码需" in bad_password.json()["error"]

            registered = await client.post(
                "/api/auth/register",
                json={"login": "newuser", "password": "password123"},
                headers={"Origin": "http://testserver"},
            )
            assert registered.status_code == 200
            payload = registered.json()
            assert payload["admin"] is True
            assert payload["user"]["loginName"] == "newuser"
            token = registered.cookies.get("agentflow_user")
            assert token == "signed:newuser"
            after_register_setup = await client.get("/api/auth/setup")
            assert after_register_setup.json() == {
                "needsSetup": False,
                "signupEnabled": True,
            }
            monkeypatch.setenv("AGENTFLOW_ALLOW_SIGNUP", "0")
            closed_setup = await client.get("/api/auth/setup")
            assert closed_setup.json() == {"needsSetup": False, "signupEnabled": False}
            closed_register = await client.post(
                "/api/auth/register",
                json={"login": "blocked", "password": "password123"},
                headers={"Origin": "http://testserver"},
            )
            assert closed_register.status_code == 403
            assert closed_register.json()["error"] == "自助注册已关闭，请联系管理员创建账号"
            monkeypatch.delenv("AGENTFLOW_ALLOW_SIGNUP", raising=False)
            assert "HttpOnly" in registered.headers.get("set-cookie", "")
            assert "SameSite=Lax" in registered.headers.get("set-cookie", "")

            duplicate = await client.post(
                "/api/auth/register",
                json={"login": "newuser", "password": "password123"},
                headers={"Origin": "http://testserver"},
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"] == "该用户名已被使用"

            password_bad_origin = await client.post(
                "/api/auth/password",
                json={"login": "newuser", "password": "password123"},
            )
            assert password_bad_origin.status_code == 403
            assert password_bad_origin.json()["error"] == "invalid request origin"

            wrong_password = await client.post(
                "/api/auth/password",
                json={"login": "newuser", "password": "wrong-password"},
                headers={"Origin": "http://testserver"},
            )
            assert wrong_password.status_code == 401
            assert wrong_password.json()["error"] == "Invalid username or password"

            logged_in = await client.post(
                "/api/auth/password",
                json={"login": "newuser", "password": "password123"},
                headers={"Origin": "http://testserver"},
            )
            assert logged_in.status_code == 200
            assert logged_in.json()["user"]["loginName"] == "newuser"
            assert logged_in.cookies.get("agentflow_user") == "signed:newuser"

            local_disabled = await client.get("/api/auth/local")
            assert local_disabled.json() == {"enabled": False}
            monkeypatch.setenv("AGENTFLOW_LOCAL_LOGIN_USER", "newuser")
            local_enabled = await client.get("/api/auth/local")
            assert local_enabled.json() == {"enabled": True}
            local_bad_origin = await client.post("/api/auth/local")
            assert local_bad_origin.status_code == 403
            local_login = await client.post(
                "/api/auth/local", headers={"Origin": "http://testserver"}
            )
            assert local_login.status_code == 200
            assert local_login.json()["user"]["loginName"] == "newuser"
            monkeypatch.delenv("AGENTFLOW_LOCAL_LOGIN_USER", raising=False)

            current = await client.get("/api/auth/current", headers=_headers(token))
            assert current.status_code == 200
            body = current.json()
            assert body["appDomain"] == ""
            assert body["authRequired"] is False
            assert body["user"]["loginName"] == "newuser"
            assert "loginUrl" not in body

            client.cookies.clear()
            guest = await client.get("/api/auth/current")
            guest_body = guest.json()
            assert guest_body["loginUrl"] == "/login.html"
            assert guest_body["appDomain"] == ""
            assert guest_body["user"]["isGuest"] is True

            logged_out = await client.post(
                "/api/auth/logout", headers={"Origin": "http://testserver"}
            )
            assert logged_out.status_code == 200
            assert logged_out.json()["user"]["isGuest"] is True
            assert "Max-Age=0" in logged_out.headers.get("set-cookie", "")

            photo = await client.get("/api/auth/photo/100/newuser")
            assert photo.status_code == 200
            assert photo.headers["content-type"].startswith("image/svg+xml")
            assert photo.headers["cache-control"] == "public, max-age=86400"
            assert "<svg" in photo.text
            photo_missing = await client.get("/api/auth/photo")
            assert photo_missing.status_code == 400
            assert photo_missing.json()["error"] == "username is required"

            exchange_missing = await client.get("/api/auth/exchange")
            assert exchange_missing.status_code == 400
            assert exchange_missing.json()["error"] == "code is required"
            exchanged = await client.get("/api/auth/exchange", params={"code": "good-code"})
            assert exchanged.status_code == 200
            exchange_body = exchanged.json()
            assert exchange_body["user"]["loginName"] == "exchange-user"
            assert exchanged.cookies.get("agentflow_user") == "signed:exchange-user"
            stored = await store.users.user_by_login_name("exchange-user")
            assert stored is not None
            assert stored.id > 0

            assert member.login_name == "member"


async def test_auth_tokens_create_list_reveal_revoke():
    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        auth_tokens.register_routes(server)
        async with _client(server) as client:
            unauthorized = await client.get("/api/auth/tokens")
            assert unauthorized.status_code == 401
            assert unauthorized.json()["error"] == "请先登录后管理个人 Token"

            empty_name = await client.post(
                "/api/auth/tokens",
                json={"name": "   "},
                headers=_headers("member-token", origin=False),
            )
            assert empty_name.status_code == 400
            assert empty_name.json()["error"] == "Token 名称不能为空"

            long_name = await client.post(
                "/api/auth/tokens",
                json={"name": "x" * 129},
                headers=_headers("member-token", origin=False),
            )
            assert long_name.status_code == 400
            assert long_name.json()["error"] == "Token 名称不能超过 128 个字符"

            bad_days = await client.post(
                "/api/auth/tokens",
                json={"name": "CI", "expiresInDays": 400},
                headers=_headers("member-token", origin=False),
            )
            assert bad_days.status_code == 400
            assert bad_days.json()["error"] == "有效期必须在 1 到 365 天之间"

            bad_days_type = await client.post(
                "/api/auth/tokens",
                json={"name": "CI", "expiresInDays": True},
                headers=_headers("member-token", origin=False),
            )
            assert bad_days_type.status_code == 400
            assert bad_days_type.json()["error"] == "invalid token request"

            empty_list = await client.get(
                "/api/auth/tokens", headers=_headers("member-token", origin=False)
            )
            assert empty_list.status_code == 200
            assert empty_list.json() == []

            created = await client.post(
                "/api/auth/tokens",
                json={"name": " CI token ", "expiresInDays": 30},
                headers=_headers("member-token", origin=False),
            )
            assert created.status_code == 201
            payload = created.json()
            metadata = payload["metadata"]
            plain = payload["token"]
            assert metadata["id"].startswith("tok-")
            assert metadata["name"] == "CI token"
            assert metadata["prefix"] == plain[:12]
            assert metadata["retrievable"] is True
            assert metadata["userId"] == 72
            assert plain.startswith("afp_")

            listed = await client.get(
                "/api/auth/tokens", headers=_headers("member-token", origin=False)
            )
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()] == [metadata["id"]]

            revealed = await client.post(
                f"/api/auth/tokens/{metadata['id']}/reveal",
                headers=_headers("member-token", origin=False),
            )
            assert revealed.status_code == 200
            assert revealed.json() == {"token": plain}

            revoked = await client.delete(
                f"/api/auth/tokens/{metadata['id']}",
                headers=_headers("member-token", origin=False),
            )
            assert revoked.status_code == 200
            assert revoked.json() == {"ok": True}

            revoked_again = await client.delete(
                f"/api/auth/tokens/{metadata['id']}",
                headers=_headers("member-token", origin=False),
            )
            assert revoked_again.status_code == 404
            assert revoked_again.json()["error"] == "Token 不存在或已撤销"

            reveal_revoked = await client.post(
                f"/api/auth/tokens/{metadata['id']}/reveal",
                headers=_headers("member-token", origin=False),
            )
            assert reveal_revoked.status_code == 404
            assert reveal_revoked.json()["error"] == "访问密钥不存在或已失效"


async def test_users_credentials_and_platform_admins():
    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        users_mod.register_routes(server)
        async with _client(server) as client:
            listing = await client.get("/api/users")
            assert listing.status_code == 200
            logins = [item["loginName"] for item in listing.json()]
            assert "platform-admin" in logins
            assert "member" in logins
            assert all("codexApiKey" not in item for item in listing.json())

            method_not_allowed = await client.get(
                "/api/users/72/credentials", headers=_headers("member-token")
            )
            assert method_not_allowed.status_code == 405
            assert method_not_allowed.json()["error"] == "method not allowed"

            wrong_owner = await client.put(
                "/api/users/71/credentials",
                json={"codexApiKey": "sk-test"},
                headers=_headers("member-token"),
            )
            assert wrong_owner.status_code == 403
            assert wrong_owner.json()["error"] == "只能配置当前登录用户的凭据"

            unknown_field = await client.put(
                "/api/users/72/credentials",
                json={"bogus": 1},
                headers=_headers("member-token"),
            )
            assert unknown_field.status_code == 400
            assert unknown_field.json()["error"] == 'json: unknown field "bogus"'

            invalid_url = await client.put(
                "/api/users/72/credentials",
                json={"codexBaseUrl": "ftp://bad.example.com"},
                headers=_headers("member-token"),
            )
            assert invalid_url.status_code == 400
            assert invalid_url.json()["error"] == users_mod.ERR_INVALID_CLI_BASE_URL

            default_model = await client.put(
                "/api/users/72/credentials",
                json={"assistantDefaults": {"executor": "codex", "model": "default"}},
                headers=_headers("member-token"),
            )
            assert default_model.status_code == 400
            assert default_model.json()["error"] == "请选择具体的默认模型"

            effort_without_model = await client.put(
                "/api/users/72/credentials",
                json={"assistantDefaults": {"executor": "codex", "effort": "high"}},
                headers=_headers("member-token"),
            )
            assert effort_without_model.status_code == 400
            assert effort_without_model.json()["error"] == "请先选择默认模型"

            bad_approval = await client.put(
                "/api/users/72/credentials",
                json={"assistantDefaults": {"executor": "codex", "approval": "bogus"}},
                headers=_headers("member-token"),
            )
            assert bad_approval.status_code == 400
            assert bad_approval.json()["error"] == "请选择有效的操作确认方式"

            key_without_site = await client.put(
                "/api/users/72/credentials",
                json={"codeBuddyApiKey": "sk-test"},
                headers=_headers("member-token"),
            )
            assert key_without_site.status_code == 400
            assert key_without_site.json()["error"] == "请选择签发 CodeBuddy API Key 的站点"

            updated = await client.put(
                "/api/users/72/credentials",
                json={"codexApiKey": "sk-test", "codeBuddyInternetEnvironment": "internal"},
                headers=_headers("member-token"),
            )
            assert updated.status_code == 200
            assert updated.json()["loginName"] == "member"
            stored = await store.users.user(72)
            assert stored.code_buddy_internet_environment == "internal"

            denied_admins = await client.get(
                "/api/platform/admins", headers=_headers("member-token")
            )
            assert denied_admins.status_code == 403
            assert denied_admins.json()["error"] == "只有平台管理员可以管理该名单"

            admins = await client.get(
                "/api/platform/admins", headers=_headers("admin-token")
            )
            assert admins.status_code == 200
            assert any(item["loginName"] == "platform-admin" for item in admins.json())

            missing_login = await client.put(
                "/api/platform/admins",
                json={"loginName": ""},
                headers=_headers("admin-token"),
            )
            assert missing_login.status_code == 400
            assert missing_login.json()["error"] == "loginName is required"

            bad_role = await client.put(
                "/api/platform/admins",
                json={"loginName": "member", "role": "bogus"},
                headers=_headers("admin-token"),
            )
            assert bad_role.status_code == 400
            assert bad_role.json()["error"] == "role 只支持 admin 或空（撤销）"

            granted = await client.put(
                "/api/platform/admins",
                json={"loginName": "member", "role": "admin"},
                headers=_headers("admin-token"),
            )
            assert granted.status_code == 200
            assert any(item["loginName"] == "member" for item in granted.json())

            revoked = await client.put(
                "/api/platform/admins",
                json={"loginName": "member", "role": ""},
                headers=_headers("admin-token"),
            )
            assert revoked.status_code == 200
            assert all(item["loginName"] != "member" for item in revoked.json())


async def test_platform_accounts_password_disable_and_shared_key(
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_discover(_ctx: Any, _environment: str, _api_key: str) -> list[Any]:
        return []

    monkeypatch.setattr(assistant_models, "discover_cli_models", fake_discover)
    if hasattr(assistant_models, "discover_code_buddy_models"):
        monkeypatch.setattr(assistant_models, "discover_code_buddy_models", fake_discover)
    assert platform_settings.shared_code_buddy_models(["a", "a", "b"]) == ["a", "b"]
    with pytest.raises(ValueError) as invalid_model:
        platform_settings.shared_code_buddy_models(["bad model"])
    assert str(invalid_model.value) == "模型 ID 格式不正确：bad model"
    with pytest.raises(ValueError) as empty_models:
        platform_settings.shared_code_buddy_models([])
    assert str(empty_models.value) == "请至少选择一个允许使用的模型"

    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        await store.users.put_user(models.User(id=80, login_name="sso-user"))
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        platform_settings.register_routes(server)
        async with _client(server) as client:
            denied = await client.get(
                "/api/platform/accounts", headers=_headers("member-token")
            )
            assert denied.status_code == 403
            assert denied.json()["error"] == "只有平台管理员可以查看成员账号"

            accounts = await client.get(
                "/api/platform/accounts", headers=_headers("admin-token")
            )
            assert accounts.status_code == 200
            body = accounts.json()
            assert body["signupEnabled"] is True
            member_account = next(
                item for item in body["accounts"] if item["loginName"] == "member"
            )
            assert isinstance(member_account["createdAt"], str)

            create_bad_origin = await client.post(
                "/api/platform/accounts",
                json={"loginName": "created", "password": "password123", "admin": False},
                headers=_headers("admin-token", origin=False),
            )
            assert create_bad_origin.status_code == 403

            invalid_login = await client.post(
                "/api/platform/accounts",
                json={"loginName": "x", "password": "password123"},
                headers=_headers("admin-token"),
            )
            assert invalid_login.status_code == 400
            assert "用户名需 2–64 位" in invalid_login.json()["error"]

            invalid_password = await client.post(
                "/api/platform/accounts",
                json={"loginName": "created", "password": "123"},
                headers=_headers("admin-token"),
            )
            assert invalid_password.status_code == 400
            assert "密码需" in invalid_password.json()["error"]

            created = await client.post(
                "/api/platform/accounts",
                json={"loginName": "created", "password": "password123", "admin": False},
                headers=_headers("admin-token"),
            )
            assert created.status_code == 201
            created_account = created.json()
            created_id = created_account["userId"]
            assert created_account["loginName"] == "created"
            assert created_account["admin"] is False
            assert created_account["password"] is True
            assert created_account["disabled"] is False
            assert isinstance(created_account["createdAt"], str)

            duplicate = await client.post(
                "/api/platform/accounts",
                json={"loginName": "created", "password": "password123"},
                headers=_headers("admin-token"),
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"] == "该用户名已被使用"

            invalid_id = await client.put(
                "/api/platform/accounts/0/password",
                json={"password": "newpassword123"},
                headers=_headers("admin-token"),
            )
            assert invalid_id.status_code == 400
            assert invalid_id.json()["error"] == "valid user id is required"

            missing_account = await client.put(
                "/api/platform/accounts/9999/password",
                json={"password": "newpassword123"},
                headers=_headers("admin-token"),
            )
            assert missing_account.status_code == 404
            assert missing_account.json()["error"] == "账号不存在"

            sso_account = await client.put(
                "/api/platform/accounts/80/password",
                json={"password": "newpassword123"},
                headers=_headers("admin-token"),
            )
            assert sso_account.status_code == 400
            assert "不是用户名密码账号" in sso_account.json()["error"]

            reset = await client.put(
                f"/api/platform/accounts/{created_id}/password",
                json={"password": "newpassword123"},
                headers=_headers("admin-token"),
            )
            assert reset.status_code == 200
            assert reset.json()["loginName"] == "created"

            missing_disabled = await client.put(
                f"/api/platform/accounts/{created_id}/disabled",
                json={},
                headers=_headers("admin-token"),
            )
            assert missing_disabled.status_code == 400
            assert missing_disabled.json()["error"] == "disabled is required"

            self_disable = await client.put(
                "/api/platform/accounts/71/disabled",
                json={"disabled": True},
                headers=_headers("admin-token"),
            )
            assert self_disable.status_code == 400
            assert self_disable.json()["error"] == "不能停用自己的账号"

            missing_disable = await client.put(
                "/api/platform/accounts/9999/disabled",
                json={"disabled": True},
                headers=_headers("admin-token"),
            )
            assert missing_disable.status_code == 404
            assert missing_disable.json()["error"] == "账号不存在"

            disabled = await client.put(
                f"/api/platform/accounts/{created_id}/disabled",
                json={"disabled": True},
                headers=_headers("admin-token"),
            )
            assert disabled.status_code == 200
            assert disabled.json()["disabled"] is True

            enabled = await client.put(
                f"/api/platform/accounts/{created_id}/disabled",
                json={"disabled": False},
                headers=_headers("admin-token"),
            )
            assert enabled.status_code == 200
            assert enabled.json()["disabled"] is False

            key_denied = await client.get(
                "/api/platform/codebuddy-key", headers=_headers("member-token")
            )
            assert key_denied.status_code == 403
            assert key_denied.json()["error"] == "只有平台管理员可以查看共享 Key"

            key_initial = await client.get(
                "/api/platform/codebuddy-key", headers=_headers("admin-token")
            )
            assert key_initial.status_code == 200
            assert key_initial.json()["configured"] is False
            assert isinstance(key_initial.json()["catalog"], list)

            bad_environment = await client.put(
                "/api/platform/codebuddy-key",
                json={
                    "internetEnvironment": "cloudhosted",
                    "apiKey": "sk-shared",
                    "models": ["claude-opus-4-8"],
                },
                headers=_headers("admin-token"),
            )
            assert bad_environment.status_code == 400
            assert (
                bad_environment.json()["error"]
                == platform_settings.ENVIRONMENT_ERROR_ZH
            )

            missing_key = await client.put(
                "/api/platform/codebuddy-key",
                json={"internetEnvironment": "", "apiKey": "", "models": ["claude-opus-4-8"]},
                headers=_headers("admin-token"),
            )
            assert missing_key.status_code == 400
            assert missing_key.json()["error"] == "请填写 CodeBuddy API Key"

            no_models = await client.put(
                "/api/platform/codebuddy-key",
                json={"internetEnvironment": "", "apiKey": "sk-shared", "models": []},
                headers=_headers("admin-token"),
            )
            assert no_models.status_code == 400
            assert no_models.json()["error"] == "请至少选择一个允许使用的模型"

            saved_key = await client.put(
                "/api/platform/codebuddy-key",
                json={
                    "internetEnvironment": "internal",
                    "apiKey": "sk-shared",
                    "models": ["claude-opus-4-8", "claude-opus-4-8"],
                },
                headers=_headers("admin-token"),
            )
            assert saved_key.status_code == 200
            key_body = saved_key.json()
            assert key_body["configured"] is True
            assert key_body["internetEnvironment"] == "internal"
            assert key_body["models"] == ["claude-opus-4-8"]

            cleared = await client.delete(
                "/api/platform/codebuddy-key", headers=_headers("admin-token")
            )
            assert cleared.status_code == 200
            assert cleared.json()["configured"] is False


class FakeSync:
    def __init__(self) -> None:
        self.logs_calls = 0
        self.configured: list[tuple[Any, Any]] = []
        self.start_calls = 0
        self.pull_calls = 0
        self.gongfeng_issues: list[Any] = []
        self.tapd_stories: list[Any] = []

    def configure_with_store(self, cfg: Any, store: Any) -> None:
        self.configured.append((cfg, store))

    async def start_auto_sync(self, store: Any) -> None:
        _ = store
        self.start_calls += 1

    async def pull_all(self, store: Any) -> None:
        _ = store
        self.pull_calls += 1

    def is_syncing(self) -> bool:
        return False

    async def logs(self) -> list[dict[str, Any]]:
        self.logs_calls += 1
        return [{"time": "2026-12-23T00:00:00Z", "status": "ok"}]

    async def create_gongfeng_issue(self, store: Any, issue: Any) -> Any:
        _ = store
        self.gongfeng_issues.append(issue)
        return issue

    async def create_tapd_story(self, store: Any, issue: Any) -> Any:
        _ = store
        self.tapd_stories.append(issue)
        return issue


async def test_sync_config_status_now_and_create():
    async with _store() as store:
        fake_sync = FakeSync()
        await store.projects.put_project(
            models.Project(
                id="p1",
                key="P1",
                name="Project",
                default_repository_id="repo-default",
            )
        )
        await store.issues.create_issue_with_assets(
            models.Issue(
                id="i1",
                project_id="p1",
                number=1,
                title="With TAPD",
                tapd_id="123",
            ),
            [],
            [],
        )
        await store.issues.create_issue_with_assets(
            models.Issue(id="i2", project_id="p1", number=2, title="Plain"),
            [],
            [],
        )
        server = new_server(
            store=store, sync=fake_sync, docker_ready=False
        )
        sync_mod.register_routes(server)
        async with _client(server) as client:
            config = await client.get("/api/sync/config")
            assert config.status_code == 200
            config_body = config.json()
            assert config_body["autoSyncIntervalSec"] == 300
            assert config_body["tapdWorkspaceId"] == ""
            assert config_body["tapdIterationId"] == ""

            updated = await client.put(
                "/api/sync/config",
                json={
                    "autoSyncEnabled": True,
                    "autoSyncIntervalSec": 0,
                    "tapdWorkspaceId": "workspace",
                    "tapdIterationId": "iteration",
                },
            )
            assert updated.status_code == 200
            updated_body = updated.json()
            assert updated_body["autoSyncEnabled"] is True
            assert updated_body["autoSyncIntervalSec"] == 300
            assert updated_body["tapdWorkspaceId"] == ""
            assert updated_body["tapdIterationId"] == ""
            assert fake_sync.start_calls == 1
            assert fake_sync.configured

            post_config = await client.post(
                "/api/sync/config",
                json={"autoSyncEnabled": False, "autoSyncIntervalSec": 600},
            )
            assert post_config.status_code == 200
            assert post_config.json()["autoSyncIntervalSec"] == 600

            now = await client.post("/api/sync/now")
            assert now.status_code == 200
            assert now.json() == {"status": "started", "syncing": True}

            logs = await client.get("/api/sync/logs")
            assert logs.status_code == 200
            assert logs.json() == [{"time": "2026-12-23T00:00:00Z", "status": "ok"}]

            status = await client.get("/api/sync/status")
            assert status.status_code == 200
            status_body = status.json()
            assert status_body["syncing"] is False
            assert status_body["config"]["autoSyncIntervalSec"] == 600
            assert status_body["logs"] == [
                {"time": "2026-12-23T00:00:00Z", "status": "ok"}
            ]

            missing = await client.post("/api/sync/create", json={})
            assert missing.status_code == 400
            assert missing.json()["error"] == "issueId and target are required"

            unknown_issue = await client.post(
                "/api/sync/create", json={"issueId": "missing", "target": "gongfeng"}
            )
            assert unknown_issue.status_code == 404
            assert unknown_issue.json()["error"] == "issue not found"

            bad_target = await client.post(
                "/api/sync/create", json={"issueId": "i2", "target": "bogus"}
            )
            assert bad_target.status_code == 400
            assert bad_target.json()["error"] == "target must be gongfeng or tapd"

            tapd_conflict = await client.post(
                "/api/sync/create", json={"issueId": "i1", "target": "tapd"}
            )
            assert tapd_conflict.status_code == 409
            assert "已手动关联 TAPD ID" in tapd_conflict.json()["error"]

            created = await client.post(
                "/api/sync/create", json={"issueId": "i2", "target": "gongfeng"}
            )
            assert created.status_code == 200
            assert created.json()["id"] == "i2"
            assert fake_sync.gongfeng_issues
            assert fake_sync.gongfeng_issues[0].repository_id == "repo-default"


async def test_github_auth_status_configure_device_poll_and_repositories(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("AGENTFLOW_GITHUB_CLIENT_ID", raising=False)
    calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def handler(
        method: str, url: str, headers: dict[str, str], content: bytes | None
    ) -> FakeResponse:
        calls.append((method, url, headers, content))
        if url == "https://github.com/login/device/code":
            return FakeResponse(
                200,
                {
                    "device_code": "dev-code",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://github.com/login/device",
                    "expires_in": 900,
                    "interval": 5,
                },
            )
        if url == "https://github.com/login/oauth/access_token":
            return FakeResponse(
                200,
                {"access_token": "gho_token", "token_type": "bearer", "scope": "repo"},
            )
        if url == "https://api.github.com/user":
            assert headers.get("Authorization") == "Bearer gho_token"
            return FakeResponse(200, {"login": "octocat", "id": 9})
        if url.startswith("https://api.github.com/user/repos"):
            assert headers.get("Authorization") == "Bearer gho_token"
            return FakeResponse(
                200,
                [
                    {
                        "full_name": "octocat/hello",
                        "html_url": "https://github.com/octocat/hello",
                        "default_branch": "main",
                        "private": False,
                    }
                ],
            )
        raise AssertionError("unexpected github request " + url)

    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        fake_client = FakeGithubClient(handler)
        handlers = github_auth.GithubHandlers(server, client=fake_client)
        server.handlers["github"] = handlers
        github_auth.register_routes(server)
        async with _client(server) as client:
            anon = await client.get("/api/auth/github")
            assert anon.status_code == 401
            assert anon.json()["error"] == "请先登录慧核，再连接 GitHub"
            assert anon.headers["cache-control"] == "no-store"

            member_status = await client.get(
                "/api/auth/github", headers=_headers("member-token", origin=False)
            )
            assert member_status.status_code == 200
            member_body = member_status.json()
            assert member_body == {
                "enabled": True,
                "canConfigure": False,
                "managed": False,
            }
            assert "clientId" not in member_body

            admin_status = await client.get(
                "/api/auth/github", headers=_headers("admin-token", origin=False)
            )
            assert admin_status.json() == {
                "enabled": True,
                "canConfigure": True,
                "managed": False,
                "clientId": github_auth.DEFAULT_GITHUB_CLIENT_ID,
            }

            member_configure = await client.put(
                "/api/auth/github/config",
                json={"clientId": "test-client-id-123"},
                headers=_headers("member-token"),
            )
            assert member_configure.status_code == 403
            assert member_configure.json()["error"] == "仅平台管理员可以配置 GitHub 授权应用"

            bad_origin = await client.put(
                "/api/auth/github/config",
                json={"clientId": "test-client-id-123"},
                headers=_headers("admin-token", origin=False),
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["error"] == "请求来源不允许"

            monkeypatch.setenv("AGENTFLOW_GITHUB_CLIENT_ID", "managed-client-id-1")
            managed_conflict = await client.put(
                "/api/auth/github/config",
                json={"clientId": "test-client-id-123"},
                headers=_headers("admin-token"),
            )
            assert managed_conflict.status_code == 409
            assert "环境变量管理" in managed_conflict.json()["error"]
            managed_status = await client.get(
                "/api/auth/github", headers=_headers("admin-token", origin=False)
            )
            assert managed_status.json()["managed"] is True
            assert managed_status.json()["clientId"] == "managed-client-id-1"
            monkeypatch.delenv("AGENTFLOW_GITHUB_CLIENT_ID", raising=False)

            invalid_config = await client.put(
                "/api/auth/github/config",
                json={"clientId": "bad"},
                headers=_headers("admin-token"),
            )
            assert invalid_config.status_code == 400
            assert "Client ID 格式不正确" in invalid_config.json()["error"]

            configured = await client.put(
                "/api/auth/github/config",
                json={"clientId": "test-client-id-123"},
                headers=_headers("admin-token"),
            )
            assert configured.status_code == 200
            assert configured.json() == {
                "enabled": True,
                "canConfigure": True,
                "managed": False,
                "clientId": "test-client-id-123",
            }
            assert configured.headers["cache-control"] == "no-store"

            device_bad_origin = await client.post(
                "/api/auth/github/device", headers=_headers("member-token", origin=False)
            )
            assert device_bad_origin.status_code == 403
            assert device_bad_origin.json()["error"] == "请求来源不允许"

            device = await client.post(
                "/api/auth/github/device", headers=_headers("member-token")
            )
            assert device.status_code == 200
            device_body = device.json()
            assert device_body["userCode"] == "ABCD-EFGH"
            assert device_body["verificationUri"] == "https://github.com/login/device"
            assert device_body["expiresIn"] == 900
            assert device_body["interval"] == 5
            flow_id = device_body["flowId"]
            assert flow_id
            assert device.headers["cache-control"] == "no-store"

            pending = await client.post(
                "/api/auth/github/poll",
                json={"flowId": flow_id},
                headers=_headers("member-token"),
            )
            assert pending.status_code == 200
            assert pending.json() == {"status": "pending", "interval": 5}

            invalid_flow = await client.post(
                "/api/auth/github/poll",
                json={"flowId": "bad-flow"},
                headers=_headers("member-token"),
            )
            assert invalid_flow.status_code == 400
            assert invalid_flow.json()["error"] == "授权已失效，请重新连接 GitHub"

            admin_repositories = await client.get(
                "/api/auth/github/repositories",
                headers=_headers("admin-token", origin=False),
            )
            assert admin_repositories.status_code == 400
            assert admin_repositories.json()["error"] == "请先连接 GitHub"

            handlers.grants[72].next = 0.0
            connected = await client.post(
                "/api/auth/github/poll",
                json={"flowId": flow_id},
                headers=_headers("member-token"),
            )
            assert connected.status_code == 200
            connected_body = connected.json()
            assert connected_body["status"] == "connected"
            assert connected_body["login"] == "octocat"
            assert connected_body["user"]["loginName"] == "member"
            device_calls = [
                call for call in calls if call[1] == "https://github.com/login/device/code"
            ]
            assert b"client_id=test-client-id-123" in (device_calls[0][3] or b"")
            token_calls = [
                call
                for call in calls
                if call[1] == "https://github.com/login/oauth/access_token"
            ]
            assert token_calls[0][3] is not None
            assert b"device_code=dev-code" in token_calls[0][3]

            bad_page = await client.get(
                "/api/auth/github/repositories",
                params={"page": "0"},
                headers=_headers("member-token", origin=False),
            )
            assert bad_page.status_code == 400
            assert bad_page.json()["error"] == "无效页码"
            bad_page_text = await client.get(
                "/api/auth/github/repositories",
                params={"page": "abc"},
                headers=_headers("member-token", origin=False),
            )
            assert bad_page_text.status_code == 400
            assert bad_page_text.json()["error"] == "无效页码"

            repositories = await client.get(
                "/api/auth/github/repositories",
                params={"page": "1"},
                headers=_headers("member-token", origin=False),
            )
            assert repositories.status_code == 200
            assert repositories.headers["cache-control"] == "no-store"
            assert repositories.json() == {
                "repositories": [
                    {
                        "full_name": "octocat/hello",
                        "html_url": "https://github.com/octocat/hello",
                        "default_branch": "main",
                        "private": False,
                    }
                ],
                "hasMore": False,
                "page": 1,
            }
            repo_calls = [
                call
                for call in calls
                if call[1].startswith("https://api.github.com/user/repos")
            ]
            assert "page=1" in repo_calls[0][1]
            assert "per_page=100" in repo_calls[0][1]


async def test_gongfeng_oauth_state_and_helper_functions(monkeypatch: pytest.MonkeyPatch):
    state = gongfeng_oauth.GongfengOAuthState(
        user_id=72, exp=2000000000, nonce="abc123", return_to="quick-access"
    )
    signed = gongfeng_oauth.sign_gongfeng_oauth_state(state, "secret")
    encoded, sig = signed.split(".", 1)
    assert encoded
    assert len(sig) == 64
    parsed = gongfeng_oauth.parse_gongfeng_oauth_state(signed, "secret")
    assert parsed.user_id == 72
    assert parsed.exp == 2000000000
    assert parsed.nonce == "abc123"
    assert parsed.return_to == "quick-access"
    assert state.to_wire() == {
        "uid": 72,
        "exp": 2000000000,
        "n": "abc123",
        "ret": "quick-access",
    }
    with pytest.raises(ValueError) as bad_secret:
        gongfeng_oauth.parse_gongfeng_oauth_state(signed, "wrong")
    assert str(bad_secret.value) == "invalid state"
    with pytest.raises(ValueError) as empty_secret:
        gongfeng_oauth.sign_gongfeng_oauth_state(state, " ")
    assert str(empty_secret.value) == gongfeng_oauth.ERR_NO_OAUTH_STATE_SECRET

    monkeypatch.delenv("AGENTFLOW_PREVIEW_LOCAL_LOGIN", raising=False)
    monkeypatch.delenv("AGENTFLOW_LOCAL_LOGIN_USER", raising=False)
    assert gongfeng_oauth.gongfeng_login_matches("Member", "member") is True
    assert gongfeng_oauth.gongfeng_login_matches("member", "other") is False
    monkeypatch.setenv("AGENTFLOW_LOCAL_LOGIN_USER", "member")
    assert gongfeng_oauth.gongfeng_login_matches("member", "other") is True
    monkeypatch.setenv("AGENTFLOW_PREVIEW_LOCAL_LOGIN", "1")
    assert gongfeng_oauth.gongfeng_login_matches("anyone", "other") is True

    cfg = SimpleNamespace(redirect_uri="https://gongfeng.example.com/oauth/callback")
    assert (
        gongfeng_oauth.gongfeng_oauth_return_url(cfg)
        == "https://gongfeng.example.com/gongfeng-oauth-done.html"
    )
    assert (
        gongfeng_oauth.gongfeng_oauth_return_url(SimpleNamespace(redirect_uri=""))
        == "/gongfeng-oauth-done.html"
    )
    page = gongfeng_oauth.gongfeng_oauth_page(400, "<title>", "msg")
    assert page.status_code == 400
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert b"&lt;title&gt;" in page.body


async def test_gongfeng_oauth_routes_start_callback_and_status(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("AGENTFLOW_PREVIEW_LOCAL_LOGIN", raising=False)
    monkeypatch.delenv("AGENTFLOW_LOCAL_LOGIN_USER", raising=False)

    config_state = {"enabled": False}
    current_username = {"value": "member"}

    class StubGongfeng:
        def config_from_env(self) -> Any:
            return SimpleNamespace(
                enabled=lambda: config_state["enabled"],
                redirect_uri="https://gongfeng.example.com/oauth/callback",
                api_base="https://gongfeng.example.com",
            )

        def authorize_url(self, _cfg: Any, state: str) -> str:
            return "https://gongfeng.example.com/oauth/authorize?state=" + state

        async def exchange(self, _cfg: Any, code: str) -> Any:
            assert code == "auth-code"
            return SimpleNamespace(
                access_token="gf-token",
                refresh_token="gf-refresh",
                expiry=lambda now: now,
            )

        async def username(self, _cfg: Any, token: str) -> str:
            assert token == "gf-token"
            return current_username["value"]

    stub = StubGongfeng()
    monkeypatch.setattr(gongfeng_oauth, "_gongfeng_module", lambda: stub)

    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        auth.register_routes(server)
        gongfeng_oauth.register_routes(server)
        async with _client(server) as client:
            status = await client.get("/api/auth/gongfeng")
            assert status.status_code == 200
            assert status.json()["enabled"] is False
            assert "host" in status.json()

            disabled_start = await client.get(
                "/api/auth/gongfeng/start", headers=_headers("member-token", origin=False)
            )
            assert disabled_start.status_code == 503
            assert disabled_start.headers["content-type"].startswith("text/html")
            assert "工蜂授权还没配好" in disabled_start.text

            config_state["enabled"] = True
            enabled_status = await client.get("/api/auth/gongfeng")
            assert enabled_status.json()["enabled"] is True

            anon_start = await client.get("/api/auth/gongfeng/start")
            assert anon_start.status_code == 401
            assert "请先登录" in anon_start.text

            started = await client.get(
                "/api/auth/gongfeng/start",
                params={"return": "quick-access"},
                headers=_headers("member-token", origin=False),
            )
            assert started.status_code == 302
            location = started.headers["location"]
            query = parse_qs(urlsplit(location).query)
            oauth_state = query["state"][0]
            parsed_state = gongfeng_oauth.parse_gongfeng_oauth_state(
                oauth_state, "test-secret"
            )
            assert parsed_state.user_id == 72
            assert parsed_state.return_to == "quick-access"

            callback_error = await client.get(
                "/api/auth/gongfeng/callback",
                params={"error": "<script>denied</script>"},
            )
            assert callback_error.status_code == 400
            assert "工蜂没有完成授权" in callback_error.text
            assert "&lt;script&gt;denied&lt;/script&gt;" in callback_error.text

            invalid_callback = await client.get(
                "/api/auth/gongfeng/callback", params={"state": "bad", "code": "c"}
            )
            assert invalid_callback.status_code == 400
            assert "授权已失效" in invalid_callback.text

            current_username["value"] = "someone-else"
            mismatch = await client.get(
                "/api/auth/gongfeng/callback",
                params={"state": oauth_state, "code": "auth-code"},
            )
            assert mismatch.status_code == 403
            assert "工蜂账号和当前登录人不一致" in mismatch.text

            current_username["value"] = "member"
            success = await client.get(
                "/api/auth/gongfeng/callback",
                params={"state": oauth_state, "code": "auth-code"},
            )
            assert success.status_code == 302
            assert (
                success.headers["location"]
                == "https://gongfeng.example.com/gongfeng-oauth-done.html"
            )
            stored = await store.users.user(72)
            assert stored.git_token == "gf-token"
            assert stored.gongfeng_refresh_token == "gf-refresh"

            old_state = gongfeng_oauth.sign_gongfeng_oauth_state(
                gongfeng_oauth.GongfengOAuthState(
                    user_id=72,
                    exp=int(time.time()) - 10,
                    nonce="old",
                ),
                "test-secret",
            )
            expired = await client.get(
                "/api/auth/gongfeng/callback",
                params={"state": old_state, "code": "auth-code"},
            )
            assert expired.status_code == 400
            assert "授权已失效" in expired.text