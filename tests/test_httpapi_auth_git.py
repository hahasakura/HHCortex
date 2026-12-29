"""Representative tests for Git host trust, user Git credentials and token verify."""

from __future__ import annotations

import base64
import json
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import create_app, git_http_hosts, git_https_hosts, git_ssh_keys, new_server, ssh_host_trust
from hhcortex.httpapi import git_http_credentials as creds_mod
from hhcortex.httpapi import git_token_verify as token_verify_mod
from hhcortex.repo import open_test
from hhcortex.repo.git_credentials import PlatformGitHTTPHost


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser] | None = None) -> None:
        self.users = dict(users or {})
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


def _headers(token: str) -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


def _ssh_key_material() -> tuple[str, str]:
    private = ed25519.Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    blob = (
        struct.pack(">I", len(b"ssh-ed25519"))
        + b"ssh-ed25519"
        + struct.pack(">I", len(public_raw))
        + public_raw
    )
    public_key = "ssh-ed25519 " + base64.b64encode(blob).decode("ascii") + " test@example"
    private_key = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode("ascii")
    return public_key, private_key


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        if isinstance(payload, (bytes, bytearray)):
            self.content = bytes(payload)
        elif payload is None:
            self.content = b"{}"
        else:
            self.content = json.dumps(payload).encode("utf-8")


class FakeHttpClient:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def get(self, url: str, headers: dict[str, str] | None = None) -> FakeResponse:
        self.calls.append(("GET", url, dict(headers or {})))
        return self.handler("GET", url, dict(headers or {}))

    async def request(
        self, method: str, url: str, headers: dict[str, str] | None = None
    ) -> FakeResponse:
        self.calls.append((method, url, dict(headers or {})))
        return self.handler(method, url, dict(headers or {}))

    async def aclose(self) -> None:
        return None


async def test_git_http_host_trust_lifecycle_and_revisions():
    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        git_http_hosts.register_routes(server)
        async with _client(server) as client:
            denied = await client.get(
                "/api/platform/git-http-hosts",
                headers=_headers("member-token"),
            )
            assert denied.status_code == 403
            assert denied.json()["error"] == "只有平台管理员可以管理 Git HTTP 主机授权"

            anon_choices = await client.get("/api/git-http-hosts")
            assert anon_choices.status_code == 403
            assert anon_choices.json()["error"] == "请先登录"

            choices = await client.get(
                "/api/git-http-hosts", headers=_headers("member-token")
            )
            assert choices.status_code == 200
            assert choices.json() == []
            assert choices.headers["cache-control"] == "no-store"

            invalid_scheme = await client.post(
                "/api/platform/git-http-hosts",
                json={"host": "https://git.example.com"},
                headers=_headers("admin-token"),
            )
            assert invalid_scheme.status_code == 400
            assert invalid_scheme.json()["error"] == git_http_hosts.PLAIN_HTTP_SCHEME_ERROR

            created = await client.post(
                "/api/platform/git-http-hosts",
                json={"host": "git.example.com:8080"},
                headers=_headers("admin-token"),
            )
            assert created.status_code == 201
            payload = created.json()
            assert payload["host"] == "git.example.com:8080"
            revision = payload["revision"]
            assert revision
            assert created.headers["etag"] == '"' + revision + '"'

            duplicate = await client.post(
                "/api/platform/git-http-hosts",
                json={"host": "http://git.example.com:8080"},
                headers=_headers("admin-token"),
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"] == "该 HTTP Git 主机已授权"

            choices = await client.get(
                "/api/git-http-hosts", headers=_headers("member-token")
            )
            assert choices.json() == [
                {"host": "http://git.example.com:8080", "platform": "other"}
            ]

            listed = await client.get(
                "/api/platform/git-http-hosts", headers=_headers("admin-token")
            )
            assert listed.status_code == 200
            assert listed.json()[0]["host"] == "git.example.com:8080"
            assert listed.headers["cache-control"] == "no-store"

            missing_if_match = await client.delete(
                "/api/platform/git-http-hosts/git.example.com:8080",
                headers=_headers("admin-token"),
            )
            assert missing_if_match.status_code == 412
            assert missing_if_match.json()["error"] == "请重新打开主机信任记录后再操作"

            stale = await client.delete(
                "/api/platform/git-http-hosts/git.example.com:8080",
                headers={"If-Match": '"stale"', **_headers("admin-token")},
            )
            assert stale.status_code == 412
            assert stale.json()["code"] == "http_host_trust_changed"

            removed = await client.delete(
                "/api/platform/git-http-hosts/git.example.com:8080",
                headers={
                    "If-Match": '"' + revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert removed.status_code == 204
            listed = await client.get(
                "/api/platform/git-http-hosts", headers=_headers("admin-token")
            )
            assert listed.json() == []


async def test_git_https_host_trust_preview_save_update_delete():
    async def lookup(_ctx: Any, network: str, host: str) -> list[str]:
        assert network == "ip"
        if host == "bad.example.com":
            raise OSError("dns failure")
        return ["8.8.8.8", "1.1.1.1"]

    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        git_https_hosts.register_routes(server)
        git_https_hosts.get_https_host_trust_handlers(server, lookup_ip=lookup)
        async with _client(server) as client:
            denied = await client.get(
                "/api/platform/git-https-hosts", headers=_headers("member-token")
            )
            assert denied.status_code == 403
            assert denied.json()["error"] == "只有平台管理员可以管理 Git HTTPS 主机授权"

            anon_choices = await client.get("/api/git-https-hosts")
            assert anon_choices.status_code == 403
            assert anon_choices.json()["error"] == "请先登录"

            preview = await client.post(
                "/api/platform/git-https-hosts/preview",
                json={"host": "git.example.com", "platform": "gitlab"},
                headers=_headers("admin-token"),
            )
            assert preview.status_code == 200
            assert preview.json() == {
                "host": "git.example.com",
                "platform": "gitlab",
                "addresses": ["1.1.1.1", "8.8.8.8"],
                "revision": "",
            }
            assert preview.headers["cache-control"] == "no-store"

            dns_failure = await client.post(
                "/api/platform/git-https-hosts/preview",
                json={"host": "bad.example.com", "platform": "github"},
                headers=_headers("admin-token"),
            )
            assert dns_failure.status_code == 502
            assert dns_failure.json()["error"] == git_https_hosts.DNS_LOOKUP_ERROR

            ipv6 = await client.post(
                "/api/platform/git-https-hosts/preview",
                json={
                    "host": "[2001:4860:4860::8888]",
                    "platform": "github",
                    "addresses": ["8.8.8.8"],
                },
                headers=_headers("admin-token"),
            )
            assert ipv6.status_code == 400
            assert ipv6.json()["error"] == git_https_hosts.IPV6_LITERAL_OWN_ONLY_ERROR

            missing_addresses = await client.post(
                "/api/platform/git-https-hosts/preview",
                json={"host": "git.example.com", "platform": "github", "addresses": []},
                headers=_headers("admin-token"),
            )
            assert missing_addresses.status_code == 400
            assert (
                missing_addresses.json()["error"]
                == git_https_hosts.ADDRESSES_REQUIRED_ERROR
            )

            created = await client.post(
                "/api/platform/git-https-hosts",
                json={
                    "host": "git.example.com",
                    "platform": "gitlab",
                    "addresses": ["8.8.8.8"],
                },
                headers=_headers("admin-token"),
            )
            assert created.status_code == 201
            entry = created.json()
            assert entry["host"] == "git.example.com"
            assert entry["platform"] == "gitlab"
            assert entry["addresses"] == ["8.8.8.8"]
            revision = entry["revision"]
            assert created.headers["etag"] == '"' + revision + '"'

            duplicate = await client.post(
                "/api/platform/git-https-hosts",
                json={
                    "host": "git.example.com",
                    "platform": "gitlab",
                    "addresses": ["8.8.8.8"],
                },
                headers=_headers("admin-token"),
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"] == "该 HTTPS 主机已登记，请更新现有授权"

            choices = await client.get(
                "/api/git-https-hosts", headers=_headers("member-token")
            )
            assert choices.json() == [{"host": "git.example.com", "platform": "gitlab"}]

            updated = await client.put(
                "/api/platform/git-https-hosts/git.example.com",
                json={"platform": "github", "addresses": ["8.8.4.4", "8.8.8.8"]},
                headers={
                    "If-Match": '"' + revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert updated.status_code == 200
            new_entry = updated.json()
            assert new_entry["platform"] == "github"
            assert new_entry["addresses"] == ["8.8.4.4", "8.8.8.8"]
            new_revision = new_entry["revision"]
            assert new_revision != revision

            stale_delete = await client.delete(
                "/api/platform/git-https-hosts/git.example.com",
                headers={
                    "If-Match": '"' + revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert stale_delete.status_code == 412
            assert stale_delete.json()["code"] == "https_host_trust_changed"

            removed = await client.delete(
                "/api/platform/git-https-hosts/git.example.com",
                headers={
                    "If-Match": '"' + new_revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert removed.status_code == 204
            choices = await client.get(
                "/api/git-https-hosts", headers=_headers("member-token")
            )
            assert choices.json() == []


async def test_git_ssh_host_trust_preview_and_revisions():
    public_key, _private_key = _ssh_key_material()
    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        ssh_host_trust.register_routes(server)
        async with _client(server) as client:
            denied = await client.get(
                "/api/platform/git-ssh-hosts", headers=_headers("member-token")
            )
            assert denied.status_code == 403
            assert denied.json()["error"] == "只有平台管理员可以管理 Git SSH 主机信任"

            bad_host = await client.post(
                "/api/platform/git-ssh-hosts/preview",
                json={"host": "", "publicKeys": public_key},
                headers=_headers("admin-token"),
            )
            assert bad_host.status_code == 400
            assert bad_host.json()["error"] == ssh_host_trust.SSH_HOST_ERROR

            preview = await client.post(
                "/api/platform/git-ssh-hosts/preview",
                json={"host": "git.example.com", "publicKeys": public_key},
                headers=_headers("admin-token"),
            )
            assert preview.status_code == 200
            data = preview.json()
            assert data["host"] == "git.example.com:22"
            assert data["revision"] == ""
            assert len(data["fingerprints"]) == 1
            assert data["fingerprints"][0].startswith("SHA256:")
            assert plain_key(data["publicKeys"]) == plain_key(public_key)
            assert preview.headers["cache-control"] == "no-store"

            both_sources = await client.post(
                "/api/platform/git-ssh-hosts/preview",
                json={
                    "host": "git.example.com",
                    "publicKeys": public_key,
                    "probe": {"runnerId": "runner-1"},
                },
                headers=_headers("admin-token"),
            )
            assert both_sources.status_code == 400
            assert (
                both_sources.json()["error"]
                == "请选择读取主机公钥或核对手动录入的公钥"
            )

            created = await client.post(
                "/api/platform/git-ssh-hosts",
                json={"host": "git.example.com", "publicKeys": public_key},
                headers=_headers("admin-token"),
            )
            assert created.status_code == 201
            entry = created.json()
            revision = entry["revision"]
            assert revision
            assert created.headers["etag"] == '"' + revision + '"'

            duplicate = await client.post(
                "/api/platform/git-ssh-hosts",
                json={"host": "git.example.com", "publicKeys": public_key},
                headers=_headers("admin-token"),
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"] == "该主机已登记，请更新现有记录"

            invalid_revision = await client.put(
                "/api/platform/git-ssh-hosts/git.example.com",
                json={"publicKeys": public_key},
                headers={"If-Match": "garbage", **_headers("admin-token")},
            )
            assert invalid_revision.status_code == 400
            assert invalid_revision.json()["error"] == "无效的主机信任记录版本"

            updated = await client.put(
                "/api/platform/git-ssh-hosts/git.example.com",
                json={"publicKeys": public_key},
                headers={
                    "If-Match": '"' + revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert updated.status_code == 200
            new_revision = updated.json()["revision"]
            assert new_revision != revision

            probe_on_save = await client.post(
                "/api/platform/git-ssh-hosts",
                json={
                    "host": "other.example.com",
                    "publicKeys": "",
                    "probe": {"runnerId": "runner-1"},
                },
                headers=_headers("admin-token"),
            )
            assert probe_on_save.status_code == 400
            assert probe_on_save.json()["error"] == "请先核对指纹，再提交公钥"

            stale = await client.delete(
                "/api/platform/git-ssh-hosts",
                params={"host": "git.example.com:22"},
                headers={
                    "If-Match": '"' + revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert stale.status_code == 412
            assert stale.json()["code"] == "ssh_host_trust_changed"

            removed = await client.delete(
                "/api/platform/git-ssh-hosts",
                params={"host": "git.example.com:22"},
                headers={
                    "If-Match": '"' + new_revision + '"',
                    **_headers("admin-token"),
                },
            )
            assert removed.status_code == 204
            listed = await client.get(
                "/api/platform/git-ssh-hosts", headers=_headers("admin-token")
            )
            assert listed.json() == []


def plain_key(value: str) -> str:
    return " ".join(value.split()[:2])


async def test_git_ssh_keys_owner_validation_and_delete():
    public_key, private_key = _ssh_key_material()
    del public_key
    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        git_ssh_keys.register_routes(server)
        async with _client(server) as client:
            invalid_id = await client.get(
                "/api/users/0/git-ssh-keys", headers=_headers("member-token")
            )
            assert invalid_id.status_code == 400
            assert invalid_id.json()["error"] == "valid user id is required"

            wrong_owner = await client.get(
                "/api/users/71/git-ssh-keys", headers=_headers("member-token")
            )
            assert wrong_owner.status_code == 403
            assert wrong_owner.json()["error"] == "只能管理当前登录用户的 Git SSH 密钥"

            listed = await client.get(
                "/api/users/72/git-ssh-keys", headers=_headers("member-token")
            )
            assert listed.status_code == 200
            assert listed.json() == []
            assert listed.headers["cache-control"] == "no-store"

            bad_name = await client.put(
                "/api/users/72/git-ssh-keys",
                json={
                    "id": "",
                    "host": "git.example.com",
                    "name": "",
                    "privateKey": private_key,
                },
                headers=_headers("member-token"),
            )
            assert bad_name.status_code == 400
            assert bad_name.json()["error"] == "请输入 1 到 80 个字符的密钥名称"

            missing_key = await client.put(
                "/api/users/72/git-ssh-keys",
                json={
                    "id": "",
                    "host": "git.example.com",
                    "name": "Work",
                    "privateKey": "",
                },
                headers=_headers("member-token"),
            )
            assert missing_key.status_code == 400
            assert missing_key.json()["error"] == "添加密钥时请粘贴私钥"

            saved = await client.put(
                "/api/users/72/git-ssh-keys",
                json={
                    "id": "",
                    "host": "git.example.com",
                    "name": "Work",
                    "privateKey": private_key,
                },
                headers=_headers("member-token"),
            )
            assert saved.status_code == 200
            keys = saved.json()
            assert len(keys) == 1
            assert keys[0]["name"] == "Work"
            assert keys[0]["host"] == "git.example.com:22"
            key_id = keys[0]["id"]
            assert keys[0] == {"id": key_id, "name": "Work", "host": "git.example.com:22"}

            duplicate = await client.put(
                "/api/users/72/git-ssh-keys",
                json={
                    "id": "",
                    "host": "git.example.com",
                    "name": "Duplicate",
                    "privateKey": private_key,
                },
                headers=_headers("member-token"),
            )
            assert duplicate.status_code == 409

            missing_update = await client.put(
                "/api/users/72/git-ssh-keys",
                json={
                    "id": "does-not-exist",
                    "host": "git.example.com",
                    "name": "Work",
                    "privateKey": private_key,
                },
                headers=_headers("member-token"),
            )
            assert missing_update.status_code == 404
            assert missing_update.json()["error"] == "此主机的密钥已不存在"

            removed = await client.delete(
                f"/api/users/72/git-ssh-keys/{key_id}",
                headers=_headers("member-token"),
            )
            assert removed.status_code == 200
            assert removed.json() == []


async def test_git_token_verify_scopes_github_and_gongfeng(
    monkeypatch: pytest.MonkeyPatch,
):
    assert token_verify_mod.missing_git_token_scopes(
        ["read_repository"], ["read_repository", "write_repository"]
    ) == ["write_repository"]
    assert token_verify_mod.missing_git_token_scopes([], ["read_repository"]) == []
    assert token_verify_mod.missing_git_token_scopes(
        ["read_repository", "write_repository"], ["read_repository", "write_repository"]
    ) == []

    requests_log: list[tuple[str, str, dict[str, str]]] = []

    def fake_factory(_timeout: float) -> Any:
        def handler(method: str, url: str, headers: dict[str, str]) -> FakeResponse:
            requests_log.append((method, url, headers))
            if url.endswith("/personal_access_tokens/self"):
                token = headers.get("PRIVATE-TOKEN", "")
                if token == "gf-partial":
                    return FakeResponse(
                        200,
                        {
                            "active": True,
                            "revoked": False,
                            "scopes": ["read_repository"],
                            "user": {"username": "gfuser"},
                        },
                    )
                if token == "gf-full":
                    return FakeResponse(
                        200,
                        {
                            "active": True,
                            "revoked": False,
                            "scopes": ["read_repository", "write_repository"],
                            "user": {"username": "gfuser"},
                        },
                    )
                if token == "gf-private":
                    return FakeResponse(404, {"message": "not found"})
                return FakeResponse(401, {"message": "unauthorized"})
            if url.endswith("/user"):
                token = headers.get("PRIVATE-TOKEN", "")
                if token == "gf-private":
                    return FakeResponse(
                        200, {"username": "gfuser", "private_token": "gf-private"}
                    )
                if token == "gf-full":
                    return FakeResponse(200, {"username": "gfuser"})
                auth = headers.get("Authorization", "")
                if auth == "Bearer token-ok":
                    return FakeResponse(200, {"login": "octocat"})
                if auth == "Bearer token-401":
                    return FakeResponse(401, {"message": "Bad credentials"})
                return FakeResponse(200, {"login": "gh-user"})
            raise AssertionError("unexpected url " + url)

        client = FakeHttpClient(handler)
        return client

    monkeypatch.setattr(token_verify_mod, "_client_factory", fake_factory)
    monkeypatch.setattr(
        token_verify_mod, "gongfeng_api_base", "https://gongfeng.example.com"
    )

    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        token_verify_mod.register_routes(server)
        async with _client(server) as client:
            invalid = await client.post(
                "/api/users/0/git-token/verify",
                json={"token": "x"},
                headers=_headers("member-token"),
            )
            assert invalid.status_code == 400
            assert invalid.json()["error"] == "valid user id is required"

            wrong_owner = await client.post(
                "/api/users/71/git-token/verify",
                json={"token": "x"},
                headers=_headers("member-token"),
            )
            assert wrong_owner.status_code == 403
            assert wrong_owner.json()["error"] == "只能校验当前登录用户的凭据"

            no_token = await client.post(
                "/api/users/72/git-token/verify",
                json={},
                headers=_headers("member-token"),
            )
            assert no_token.status_code == 200
            assert no_token.json() == {
                "valid": False,
                "error": "尚未配置 Git Token，请先在个人配置中填写",
            }

            ok = await client.post(
                "/api/users/72/git-token/verify",
                json={"token": "token-ok"},
                headers=_headers("member-token"),
            )
            assert ok.status_code == 200
            assert ok.json() == {"valid": True, "login": "octocat"}
            assert requests_log[-1][1] == "https://api.github.com/user"
            assert requests_log[-1][2]["Authorization"] == "Bearer token-ok"

            unauthorized = await client.post(
                "/api/users/72/git-token/verify",
                json={"token": "token-401"},
                headers=_headers("member-token"),
            )
            assert unauthorized.json() == {
                "valid": False,
                "error": "GitHub returned HTTP 401; check your token",
            }

            stored = await client.post(
                "/api/users/72/git-token/verify",
                json={"token": ""},
                headers=_headers("member-token"),
            )
            assert stored.json()["error"] == "尚未配置 Git Token，请先在个人配置中填写"

            partial = await token_verify_mod.verify_gongfeng_token("gf-partial")
            assert partial == {
                "valid": False,
                "login": "gfuser",
                "scopes": ["read_repository"],
                "missing": ["write_repository"],
            }
            full = await token_verify_mod.verify_gongfeng_token("gf-full")
            assert full == {
                "valid": True,
                "login": "gfuser",
                "scopes": ["read_repository", "write_repository"],
            }
            private = await token_verify_mod.verify_gongfeng_token("gf-private")
            assert private["valid"] is False
            assert "私人令牌" in private["error"]

            transport_failure = await client.post(
                "/api/users/72/git-token/verify",
                json={"token": "token-ok"},
                headers=_headers("member-token"),
            )
            assert transport_failure.status_code == 200


async def test_git_http_credentials_handlers_validation_and_verify(
    monkeypatch: pytest.MonkeyPatch,
):
    creds_mod.git_commit_identity_cache.reset()
    assert creds_mod.git_hub_commit_identity("github.com", 0, "alice", "", "") == (
        "alice",
        "alice@users.noreply.github.com",
    )
    assert creds_mod.git_hub_commit_identity(
        "github.com:443", 42, "alice", "Alice", ""
    ) == ("Alice", "42+alice@users.noreply.github.com")
    assert creds_mod.git_lab_commit_identity(
        "gluser", "", "", "public@example.com", "private@example.com"
    ) == ("gluser", "public@example.com")

    with pytest.raises(Exception) as bad_name:
        creds_mod.git_http_credential_from_input(
            {"host": "https://github.com", "name": "", "token": "ghp_abc"}
        )
    assert str(bad_name.value) == "请输入 1 到 80 个字符的凭据名称"
    with pytest.raises(Exception) as bad_token:
        creds_mod.git_http_credential_from_input(
            {"host": "https://github.com", "name": "GitHub", "token": "bad token"}
        )
    assert "访问令牌" in str(bad_token.value)
    with pytest.raises(Exception) as bad_username:
        creds_mod.git_http_credential_from_input(
            {
                "host": "https://github.com",
                "name": "GitHub",
                "username": "a:b",
                "token": "ghp_abc",
            }
        )
    assert "用户名" in str(bad_username.value)
    with pytest.raises(Exception) as bad_platform:
        creds_mod.git_http_credential_from_input(
            {
                "host": "https://gitlab.example.com",
                "name": "GL",
                "platform": "bogus",
                "token": "glpat",
            }
        )
    assert str(bad_platform.value) == "平台只能是 github、gitlab 或 other"

    decoded = creds_mod.decode_git_http_user_identity_detail(
        models.GitHTTPCredential(platform="github", host="github.com"),
        json.dumps({"login": "octocat", "id": 7, "name": "", "email": ""}).encode(),
    )
    assert decoded == ("octocat", "octocat", "7+octocat@users.noreply.github.com", False)
    gl_decoded = creds_mod.decode_git_http_user_identity_detail(
        models.GitHTTPCredential(platform="gitlab", host="gitlab.example.com"),
        json.dumps(
            {
                "username": "gluser",
                "name": "GL User",
                "commit_email": "",
                "public_email": "gl@example.com",
                "email": "",
            }
        ).encode(),
    )
    assert gl_decoded == ("gluser", "GL User", "gl@example.com", True)
    with pytest.raises(creds_mod.InvalidGitHostResponse):
        creds_mod.decode_git_http_user_identity_detail(
            models.GitHTTPCredential(platform="github"), b"not json"
        )

    verify_client = FakeHttpClient(
        lambda _method, url, _headers: (
            FakeResponse(
                200,
                {
                    "login": "octocat",
                    "id": 42,
                    "name": "Octo",
                    "email": "",
                },
            )
            if url.endswith("/user")
            else FakeResponse(
                200,
                [
                    {"email": "other@example.com", "primary": False, "verified": True},
                    {"email": "octo@example.com", "primary": True, "verified": True},
                ],
            )
        )
    )
    monkeypatch.setattr(
        creds_mod, "git_http_verify_client", lambda _lookup: verify_client
    )
    monkeypatch.setattr(
        token_verify_mod,
        "_client_factory",
        lambda _timeout: FakeHttpClient(
            lambda _method, url, _headers: FakeResponse(200, {"login": "octocat"})
        ),
    )

    async with _store() as store:
        _admin, _member, auth_client = await _seed(store)
        await store.git_http_hosts.create_platform_git_http_host(
            PlatformGitHTTPHost(host="git.internal:8080")
        )
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        creds_mod.register_routes(server)
        token_verify_mod.register_routes(server)
        async with _client(server) as client:
            invalid_id = await client.get(
                "/api/users/0/git-http-credentials",
                headers=_headers("member-token"),
            )
            assert invalid_id.status_code == 400
            assert invalid_id.json()["error"] == "valid user id is required"

            wrong_owner = await client.get(
                "/api/users/71/git-http-credentials",
                headers=_headers("member-token"),
            )
            assert wrong_owner.status_code == 403
            assert (
                wrong_owner.json()["error"] == "只能管理当前登录用户的 Git 访问令牌"
            )

            listed = await client.get(
                "/api/users/72/git-http-credentials",
                headers=_headers("member-token"),
            )
            assert listed.status_code == 200
            assert listed.json() == []
            assert listed.headers["cache-control"] == "no-store"

            bad_save = await client.put(
                "/api/users/72/git-http-credentials",
                json={"host": "https://github.com", "name": "", "token": "ghp_abc"},
                headers=_headers("member-token"),
            )
            assert bad_save.status_code == 400
            assert bad_save.json()["error"] == "请输入 1 到 80 个字符的凭据名称"

            missing_token = await client.put(
                "/api/users/72/git-http-credentials",
                json={"host": "https://github.com", "name": "GitHub", "token": ""},
                headers=_headers("member-token"),
            )
            assert missing_token.status_code == 400
            assert missing_token.json()["error"] == "添加凭据时请填写访问令牌"

            unauthorized_host = await client.put(
                "/api/users/72/git-http-credentials",
                json={
                    "host": "http://unknown.example.com",
                    "name": "Unknown",
                    "token": "secret",
                },
                headers=_headers("member-token"),
            )
            assert unauthorized_host.status_code == 403

            saved_http = await client.put(
                "/api/users/72/git-http-credentials",
                json={
                    "host": "http://git.internal:8080",
                    "name": "Internal",
                    "token": "secret",
                },
                headers=_headers("member-token"),
            )
            assert saved_http.status_code == 200
            http_creds = saved_http.json()
            assert len(http_creds) == 1
            assert http_creds[0]["host"] == "http://git.internal:8080"
            assert http_creds[0]["platform"] == "other"
            assert "token" not in http_creds[0]
            http_cred_id = http_creds[0]["id"]

            saved_github = await client.put(
                "/api/users/72/git-http-credentials",
                json={"host": "https://github.com", "name": "GitHub", "token": "ghp_abc"},
                headers=_headers("member-token"),
            )
            assert saved_github.status_code == 200
            github_creds = saved_github.json()
            assert len(github_creds) == 2
            github_cred = next(c for c in github_creds if c["host"] == "github.com")
            assert github_cred["platform"] == "github"
            assert github_cred["name"] == "GitHub"

            missing_verify = await client.post(
                "/api/users/72/git-http-credentials/missing/verify",
                headers=_headers("member-token"),
            )
            assert missing_verify.status_code == 404
            assert missing_verify.json() == {
                "valid": False,
                "error": "此主机的访问令牌已不存在",
            }

            verified = await client.post(
                f"/api/users/72/git-http-credentials/{github_cred['id']}/verify",
                headers=_headers("member-token"),
            )
            assert verified.status_code == 200
            assert verified.json() == {
                "valid": True,
                "login": "octocat",
                "commitName": "Octo",
                "commitEmail": "octo@example.com",
            }

            plain_mismatch = await client.post(
                f"/api/users/72/git-http-credentials/{http_cred_id}/verify",
                json={"repoUrl": "http://other.example.com:8080/group/repo.git"},
                headers=_headers("member-token"),
            )
            assert plain_mismatch.status_code == 200
            assert plain_mismatch.json() == {
                "valid": False,
                "error": "仓库地址必须与此令牌的 HTTP 主机和端口一致",
            }

            stored_token = await client.get(
                "/api/users/72/git-token/verify",
                headers=_headers("member-token"),
            )
            assert stored_token.status_code == 200
            assert stored_token.json() == {"valid": True, "login": "octocat"}

            deleted = await client.delete(
                f"/api/users/72/git-http-credentials/{github_cred['id']}",
                headers=_headers("member-token"),
            )
            assert deleted.status_code == 200
            assert all(c["host"] != "github.com" for c in deleted.json())
            assert deleted.headers["cache-control"] == "no-store"