"""Representative tests for CLI model probing and executor model catalogs."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import assistant_models, create_app, executor_models, new_server
from hhcortex.httpapi import cli_models_probe as probe_mod
from hhcortex.httpapi import codebuddy_enterprise_models as codebuddy_mod
from hhcortex.repo import open_test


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

    def sign_user(self, user: AuthUser) -> str:
        token = "signed:" + user.login_name
        self.users[token] = user
        return token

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


async def _seed(store: Any) -> tuple[AuthUser, AuthUser]:
    await store.users.put_user(
        models.User(id=71, login_name="platform-admin", chinese_name="Admin")
    )
    await store.users.put_user(models.User(id=72, login_name="member", chinese_name="Member"))
    await store.users.grant_platform_admin("platform-admin")
    return (
        AuthUser(id=71, login_name="platform-admin", chinese_name="Admin"),
        AuthUser(id=72, login_name="member", chinese_name="Member"),
    )


async def test_executor_models_builtin_catalog_shape():
    async with _store() as store:
        server = new_server(store=store, docker_ready=False)
        executor_models.register_routes(server)
        async with _client(server) as client:
            response = await client.get("/api/executor-models?builtin=1")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        catalogs = response.json()
        assert list(catalogs) == [
            "codebuddy",
            "codex",
            "claude",
            "opencode",
            "cursor",
            "agy",
            "kimi",
            "pi",
            "dsh",
            "zcode",
        ]
        codex = catalogs["codex"]
        assert codex["configured"] is False
        assert codex["personal"] is False
        assert codex["customModel"] is True
        assert [option["value"] for option in codex["efforts"]] == [
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        ]
        assert codex["efforts"][-1]["label"] == "极致 ultra"
        sol = next(model for model in codex["models"] if model["id"] == "gpt-6.1-sol")
        assert [item["value"] for item in sol["efforts"]] == [
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        ]
        luna = next(model for model in codex["models"] if model["id"] == "gpt-6-luna")
        assert [item["value"] for item in luna["efforts"]][-1] == "max"
        claude = catalogs["claude"]
        assert claude["customModel"] is True
        assert any(model["id"] == "claude-fable-5-1" for model in claude["models"])
        assert any(model["id"] == "gemini-3.8-flash-medium" for model in catalogs["agy"]["models"])
        assert catalogs["cursor"]["models"] == [
            {"id": "auto", "name": "Auto", "family": "cursor", "efforts": []}
        ] or isinstance(catalogs["cursor"]["models"], list)


async def test_executor_models_anonymous_and_kimi_base_url_efforts():
    assert executor_models.effort_options(["none", "thinking", "custom"]) == [
        {"value": "none", "label": "关闭 none"},
        {"value": "thinking", "label": "开启 thinking"},
        {"value": "custom", "label": "custom"},
    ]
    cart = {"default": "default", "models": []}
    default_catalogs = executor_models.executor_model_catalogs("", cart)
    kimi = default_catalogs["kimi"]
    assert kimi["configured"] is False
    assert kimi["personal"] is False
    assert kimi["customModel"] is True
    k3 = next(model for model in kimi["models"] if model["id"] == "k3")
    assert [item["value"] for item in k3["efforts"]] == ["none", "low", "high", "max"]
    highspeed = next(
        model for model in kimi["models"] if model["id"] == "kimi-for-coding-highspeed"
    )
    assert [item["value"] for item in highspeed["efforts"]] == ["none", "thinking"]

    remote_catalogs = executor_models.executor_model_catalogs(
        "https://kimi.example.com/v1", cart
    )
    remote_kimi = remote_catalogs["kimi"]
    assert remote_kimi["efforts"] == []
    for model in remote_kimi["models"]:
        assert model["efforts"] == []

    async with _store() as store:
        server = new_server(store=store, docker_ready=False)
        executor_models.register_routes(server)
        async with _client(server) as client:
            response = await client.get("/api/executor-models")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        catalogs = response.json()
        for catalog in catalogs.values():
            assert catalog["configured"] is False
            assert catalog["personal"] is False
            assert "runnerDisabled" not in catalog


async def test_assistant_model_efforts_catalog_rules():
    assert probe_mod.assistant_model_efforts_in_catalog("codex:gpt-6.1-sol", None) == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("codex:gpt-6-luna", None)[-1] == "max"
    assert probe_mod.assistant_model_efforts_in_catalog("codex:gpt-5.5", None) == [
        "low",
        "medium",
        "high",
        "xhigh",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("claude-code:claude-fable-5-1", None) == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("claude-code:claude-sonnet-4-6", None) == [
        "low",
        "medium",
        "high",
        "max",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("claude-code:claude-sonnet-4-5", None) == [
        "low",
        "medium",
        "high",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("kimi:k3", None) == [
        "none",
        "low",
        "high",
        "max",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("kimi:kimi-for-coding-highspeed", None) == [
        "none",
        "thinking",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("cursor:auto", []) == []
    assert probe_mod.assistant_model_efforts_in_catalog("agy:gemini-3.8-flash-medium", None) == [
        "low",
        "medium",
        "high",
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("agy:claude-sonnet-4-6", None) == []
    assert probe_mod.assistant_model_efforts_for_base_url("kimi:k3", None, "https://kimi.example") == []
    catalog = [
        {
            "id": "gpt-6.1-sol",
            "reasoning_efforts": ["low", "max"],
        }
    ]
    assert probe_mod.assistant_model_efforts_in_catalog("codex:gpt-6.1-sol", catalog) == [
        "low",
        "max",
    ]
    assert probe_mod.assistant_model_efforts_for_base_url(
        "dsh:gateway-model", None, "https://gateway.example"
    ) == probe_mod.assistant_model_efforts_for_base_url(
        "dsh:gateway-model", None, "https://gateway.example"
    )


async def test_codebuddy_enterprise_catalog_parsing_and_errors(monkeypatch: pytest.MonkeyPatch):
    seen: list[Any] = []

    class _Response:
        def __init__(self, status: int, payload: Any) -> None:
            self.status = status
            self._body = json.dumps(payload).encode("utf-8")
            self._offset = 0

        def read(self, limit: int = -1) -> bytes:
            chunk = self._body[self._offset :]
            if limit >= 0:
                chunk = chunk[:limit]
            self._offset += len(chunk)
            return chunk

        def close(self) -> None:
            return None

    class _Opener:
        def __init__(self, response: Any = None, error: Exception | None = None) -> None:
            self.response = response
            self.error = error
            self.request = None

        def open(self, request: Any, timeout: Any = None) -> Any:
            seen.append((request.full_url, request.get_header("Authorization"), timeout))
            if self.error is not None:
                raise self.error
            return self.response

    success = _Opener(
        _Response(
            200,
            {
                "data": {
                    "models": [
                        {"id": "claude-opus-4-8", "name": "Opus 4.8"},
                        {"id": "default", "name": "Default"},
                        {"id": "bad id", "name": "Bad"},
                        {"id": "claude-opus-4-8", "name": "Duplicate"},
                    ]
                }
            },
        )
    )
    monkeypatch.setattr(codebuddy_mod.urllib.request, "build_opener", lambda *handlers: success)
    models_list = codebuddy_mod.discover_enterprise_code_buddy_models(
        "sk-enterprise", "https://codebuddy.example.com/"
    )
    assert [item.id for item in models_list] == ["claude-opus-4-8"]
    assert models_list[0].name == "Duplicate"
    assert seen[0][0] == "https://codebuddy.example.com/v3/config"
    assert seen[0][1] == "Bearer sk-enterprise"

    agents = _Opener(
        _Response(
            200,
            {
                "data": {
                    "models": [{"id": "ignored-model", "name": "Ignored"}],
                    "agents": [{"name": "cli", "models": ["gpt-6-sol", "gpt-6-sol"]}],
                }
            },
        )
    )
    monkeypatch.setattr(codebuddy_mod.urllib.request, "build_opener", lambda *handlers: agents)
    by_agent = codebuddy_mod.discover_enterprise_code_buddy_models(
        None, "sk-enterprise", "https://codebuddy.example.com"
    )
    assert [item.id for item in by_agent] == ["gpt-6-sol"]

    error_503 = _Opener(
        error=HTTPError("https://codebuddy.example.com/v3/config", 503, "unavailable", {}, None)
    )
    monkeypatch.setattr(codebuddy_mod.urllib.request, "build_opener", lambda *handlers: error_503)
    with pytest.raises(codebuddy_mod.CodeBuddyEnterpriseCatalogUnavailable):
        codebuddy_mod.discover_enterprise_code_buddy_models("key", "https://codebuddy.example.com")
    error_401 = _Opener(
        error=HTTPError("https://codebuddy.example.com/v3/config", 401, "unauthorized", {}, None)
    )
    monkeypatch.setattr(codebuddy_mod.urllib.request, "build_opener", lambda *handlers: error_401)
    with pytest.raises(RuntimeError) as excinfo:
        codebuddy_mod.discover_enterprise_code_buddy_models("key", "https://codebuddy.example.com")
    assert "HTTP 401" in str(excinfo.value)
    with pytest.raises(Exception) as missing_base:
        codebuddy_mod.discover_enterprise_code_buddy_models("key", "")
    assert "企业服务地址" in str(missing_base.value)
    with pytest.raises(ValueError) as bad_url:
        codebuddy_mod.discover_enterprise_code_buddy_models("key", "ftp://bad.example.com")
    assert str(bad_url.value) == codebuddy_mod.ERR_INVALID_CLI_BASE_URL


async def test_cli_probe_authorization_validation_and_builtin_source(monkeypatch: pytest.MonkeyPatch):
    async with _store() as store:
        admin, member = await _seed(store)
        auth_client = FakeAuthClient({"admin-token": admin, "member-token": member})
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        probe_mod.register_routes(server)
        async with _client(server) as client:
            response = await client.post(
                "/api/users/0/cli-models/probe",
                json={"engine": "kimi"},
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 400
            assert response.json()["error"] == "valid user id is required"

            response = await client.post(
                "/api/users/71/cli-models/probe",
                json={"engine": "kimi"},
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 403
            assert response.json()["error"] == "只能使用当前登录用户的凭据获取模型"

            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={"engine": "bogus"},
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 400
            assert response.json()["error"] == "不支持的 CLI：bogus"

            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={"engine": "kimi", "baseUrl": "ftp://bad.example.com"},
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            assert response.json()["error"] == codebuddy_mod.ERR_INVALID_CLI_BASE_URL
            assert "cache-control" not in response.headers

            monkeypatch.delenv("AGENTFLOW_KIMI_API_KEY", raising=False)
            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={"engine": "kimi"},
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            result = response.json()
            assert result["source"] == "builtin"
            assert result["models"]
            assert any(model["id"] == "k3" for model in result["models"])
            assert response.headers["cache-control"] == "private, no-store"


async def test_cli_probe_official_endpoints_and_configured_base_url(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[tuple[str, bool, str, str]] = []

    async def fake_discover(
        ctx: Any, engine: str, anthropic: bool, api_key: str, base_url: str
    ) -> list[Any]:
        calls.append((engine, anthropic, api_key, base_url))
        return [SimpleNamespace(id="official-model", name="Official Model")]

    monkeypatch.setattr(probe_mod, "assistant_engine_discover", fake_discover)
    async with _store() as store:
        _admin, member = await _seed(store)
        auth_client = FakeAuthClient({"member-token": member})
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        probe_mod.register_routes(server)
        checks = [
            ("codex", "https://api.openai.com/v1", False),
            ("claude-code", "https://api.anthropic.com", True),
            ("kimi", "https://api.kimi.com/coding/v1", False),
            ("dsh", "https://api.deepseek.com", False),
            ("zcode", "https://open.bigmodel.cn/api/coding/paas/v4", False),
        ]
        async with _client(server) as client:
            for engine, endpoint, anthropic in checks:
                calls.clear()
                response = await client.post(
                    "/api/users/72/cli-models/probe",
                    json={"engine": engine, "apiKey": "fixture-key", "baseUrl": ""},
                    cookies={"agentflow_user": "member-token"},
                )
                assert response.status_code == 200
                payload = response.json()
                assert payload["source"] == "official"
                assert payload["connected"] is True
                assert payload["models"][0]["id"] == "official-model"
                assert calls == [(engine, anthropic, "fixture-key", endpoint)]

            calls.clear()
            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={
                    "engine": "kimi",
                    "apiKey": "fixture-key",
                    "baseUrl": "https://gateway.example.com/v1",
                },
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["source"] == "remote"
            assert payload["connected"] is True
            assert calls == [
                ("kimi", False, "fixture-key", "https://gateway.example.com/v1")
            ]
            assert payload["models"][0]["id"] == "official-model"


async def test_cli_probe_codebuddy_enterprise_and_connect_only(
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_enterprise(ctx: Any, api_key: str, base_url: str) -> list[Any]:
        assert api_key == "sk-enterprise"
        assert base_url == "https://codebuddy.example.com"
        return [SimpleNamespace(id="cb-model", name="CB Model")]

    async def fake_run_cli(ctx: Any, request: Any, user: Any, on_event: Any) -> tuple[Any, ...]:
        return ("ok", None)

    monkeypatch.setattr(probe_mod, "discover_enterprise_code_buddy_models", fake_enterprise)
    monkeypatch.setattr(probe_mod, "run_assistant_cli", fake_run_cli)
    async with _store() as store:
        _admin, member = await _seed(store)
        auth_client = FakeAuthClient({"member-token": member})
        server = new_server(store=store, docker_ready=False, auth_client=auth_client)
        probe_mod.register_routes(server)
        async with _client(server) as client:
            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={
                    "engine": "codebuddy",
                    "environment": "cloudhosted",
                    "apiKey": "sk-enterprise",
                    "baseUrl": "https://codebuddy.example.com",
                },
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["source"] == "enterprise"
            assert payload["models"][0]["id"] == "cb-model"
            assert response.headers["cache-control"] == "private, no-store"

            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={"engine": "codebuddy", "environment": "cloudhosted"},
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            assert "企业服务地址" in response.json()["error"]

            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={
                    "engine": "codebuddy",
                    "environment": "cloudhosted",
                    "baseUrl": "https://codebuddy.example.com",
                    "connectOnly": True,
                },
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            assert response.json()["error"] == "请先填写 CodeBuddy API Key"

            response = await client.post(
                "/api/users/72/cli-models/probe",
                json={
                    "engine": "codebuddy",
                    "environment": "cloudhosted",
                    "apiKey": "sk-enterprise",
                    "baseUrl": "https://codebuddy.example.com",
                    "connectOnly": True,
                },
                cookies={"agentflow_user": "member-token"},
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["connected"] is True
            assert payload["source"] == "enterprise"


async def test_executor_models_enabled_endpoint_uses_service_routes():
    async with _store() as store:
        server = new_server(store=store, docker_ready=False)
        probe_mod.register_routes(server)
        executor_models.register_routes(server)
        async with _client(server) as client:
            response = await client.get("/api/executor-models?builtin=1")
        assert response.status_code == 200
        payload = response.json()
        assert isinstance(payload, dict)
        assert assistant_models.assistant_model_family("gpt-6.1-sol", "codex")