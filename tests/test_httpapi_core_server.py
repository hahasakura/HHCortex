"""Foundation tests: service-level endpoints, bootstrap, OTel and public settings."""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import HandlerBase, Server, create_app, new_server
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


class FakeEngine:
    def __init__(self) -> None:
        self.events: list[Any] | None = None
        self.calls = 0

    async def ingest_otlp_traces(self, events: list[Any]) -> None:
        self.calls += 1
        self.events = list(events)


async def _seed_users(store: Any) -> tuple[AuthUser, AuthUser]:
    await store.users.put_user(models.User(id=71, login_name="platform-admin"))
    await store.users.put_user(models.User(id=72, login_name="plain-member"))
    await store.users.grant_platform_admin("platform-admin")
    admin = AuthUser(id=71, login_name="platform-admin")
    member = AuthUser(id=72, login_name="plain-member")
    return admin, member


def _auth_users(admin: AuthUser, member: AuthUser) -> dict[str, AuthUser]:
    return {"admin-token": admin, "member-token": member}


async def test_health_ready_and_unavailable_reflect_database_ping():
    store = await open_test()
    server = new_server(store=store, docker_ready=False)
    try:
        async with _client(server) as client:
            health = await client.get("/api/health")
            assert health.status_code == 200
            assert health.headers["content-type"] == "application/json; charset=utf-8"
            expected = (f'{{"pid":{os.getpid()},"role":"api","status":"ok"}}').encode()
            assert health.content == expected
            assert (await client.get("/runners/health")).content == expected

            ready = await client.get("/api/health?ready=1")
            assert ready.status_code == 200
            assert ready.content == b'{"status":"ready"}'
            assert ready.headers["cache-control"] == "no-store"

            class _BrokenStore:
                async def ping(self) -> None:
                    raise RuntimeError("database closed")

            server.store = _BrokenStore()
            unavailable = await client.get("/api/health?ready=1")
            assert unavailable.status_code == 503
            assert unavailable.content == b'{"status":"unavailable"}'
            assert unavailable.headers["cache-control"] == "no-store"
            assert (await client.get("/api/health")).status_code == 200
    finally:
        await store.close()


async def test_server_constructible_without_store_engine_and_handler_base():
    server = new_server(docker_ready=False)
    assert server.store is None
    assert server.repo is None
    server.repo = "alias-store"
    assert server.store == "alias-store"
    server.store = None

    class _Handler(HandlerBase):
        pass

    handler = _Handler(server, dependency="value")
    assert handler.server is server
    assert handler.store is None
    assert handler.engine is None
    assert handler.dependency == "value"

    async with _client(server) as client:
        assert (await client.get("/api/health")).status_code == 200
        ready = await client.get("/api/health?ready=1")
        assert ready.status_code == 503
        assert ready.content == b'{"status":"unavailable"}'

        capabilities = await client.get("/api/capabilities")
        assert capabilities.status_code == 200
        body = capabilities.json()
        assert body["mcp"] == {"stdioCommand": "agentflow-mcp", "streamableHttp": "/mcp"}
        assert isinstance(body["operations"], list)
        assert capabilities.content.startswith(
            b'{"mcp":{"stdioCommand":"agentflow-mcp","streamableHttp":"/mcp"},"operations":['
        )

        public_url = await client.get("/api/platform/public-url")
        assert public_url.status_code == 403
        assert public_url.content.decode("utf-8") == '{"error":"只有平台管理员可以查看平台外部访问地址"}'

        release = await client.get("/api/platform/release")
        assert release.status_code == 200
        assert release.content == b"{}"
        assert release.headers["cache-control"] == "no-store"


async def test_openapi_observability_and_bind_cli_script(tmp_path):
    openapi_file = tmp_path / "openapi.yaml"
    openapi_file.write_bytes(b"openapi: 3.1.0\ninfo:\n  title: test\n")
    script = tmp_path / "bind-cli.sh"
    script.write_bytes(b"#!/bin/sh\necho bind\n")
    server = new_server(
        docker_ready=False,
        openapi_path=openapi_file,
        bind_script_path=script,
    )
    async with _client(server) as client:
        openapi = await client.get("/api/openapi.yaml")
        assert openapi.status_code == 200
        assert openapi.content == openapi_file.read_bytes()
        assert openapi.headers["content-type"] == "application/yaml; charset=utf-8"
        assert openapi.headers["cache-control"] == "public, max-age=300"

        spec = await client.get("/api/observability/spec")
        assert spec.status_code == 200
        assert spec.headers["content-type"] == "application/json; charset=utf-8"
        assert spec.json()["version"] == "agentflow.observability/v1"

        for path in ("/deploy/bind-cli.sh", "/runners/install.sh"):
            response = await client.get(path)
            assert response.status_code == 200
            assert response.content == script.read_bytes()
            assert response.headers["content-type"] == "text/x-shellscript; charset=utf-8"
            assert response.headers["cache-control"] == "no-store"

    missing = new_server(docker_ready=False, bind_script_path=tmp_path / "missing.sh")
    async with _client(missing) as client:
        response = await client.get("/deploy/bind-cli.sh")
        assert response.status_code == 404
        assert response.content == b""


async def test_bootstrap_payload_has_sorted_keys_and_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AGENTFLOW_SCHEDULER_ENABLED", raising=False)
    monkeypatch.delenv("AGENTFLOW_PUBLIC_URL", raising=False)
    monkeypatch.delenv("AGENTFLOW_CONTAINER_COMMAND", raising=False)
    async with _store() as store:
        server = new_server(store=store, docker_ready=False)
        async with _client(server) as client:
            response = await client.get("/api/bootstrap")
            assert response.status_code == 200
            data = response.json()
            expected_keys = [
                "agents",
                "assistantDefaults",
                "businessDomains",
                "capabilities",
                "executors",
                "gongfengHost",
                "mcpServers",
                "projects",
                "repositories",
                "rules",
                "sandboxes",
                "scheduleJobs",
                "schedulerEnabled",
                "skills",
                "sponsoredModel",
                "sponsoredModels",
                "storage",
                "syncConfig",
                "users",
                "workflows",
            ]
            assert list(data) == expected_keys
            assert data["capabilities"] == {"docker": False, "kubernetes": False}
            assert data["schedulerEnabled"] is True
            for key in (
                "agents",
                "businessDomains",
                "executors",
                "mcpServers",
                "projects",
                "repositories",
                "rules",
                "sandboxes",
                "scheduleJobs",
                "skills",
                "users",
                "workflows",
            ):
                assert isinstance(data[key], list)
            assert isinstance(data["assistantDefaults"], dict)
            assert isinstance(data["syncConfig"], dict)
            assert isinstance(data["storage"], dict)


async def test_otel_endpoint_loopback_traces_and_gzip_errors():
    engine = FakeEngine()
    server = new_server(engine=engine, docker_ready=False)
    async with _client(server) as client:
        ok = await client.post("/api/otel/v1/traces", content=b"")
        assert ok.status_code == 200
        assert ok.content == b"{}"
        assert engine.calls == 1
        assert engine.events == []

        slash = await client.post("/api/otel/v1/traces/", content=b"payload")
        assert slash.status_code == 200
        assert engine.calls == 2

        compressed = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        gz = await client.post(
            "/api/otel/v1/traces",
            content=compressed,
            headers={"Content-Encoding": "gzip"},
        )
        assert gz.status_code == 200
        assert engine.calls == 3

        bad = await client.post(
            "/api/otel/v1/traces",
            content=b"not-gzip",
            headers={"Content-Encoding": "gzip"},
        )
        assert bad.status_code == 400
        assert bad.content == b'{"error":"invalid gzip body"}'

        wrong_path = await client.post("/api/otel/v1/logs", content=b"")
        assert wrong_path.status_code == 404
        assert wrong_path.content == b"404 page not found\n"

    async with _client(server, client=("10.0.0.9", 1234)) as remote:
        denied = await remote.post("/api/otel/v1/traces", content=b"")
        assert denied.status_code == 403
        assert denied.content == b'{"error":"otel collector is loopback-only"}'


async def test_public_url_admin_flow_validation_and_origin():
    async with _store() as store:
        admin, member = await _seed_users(store)
        server = new_server(
            store=store,
            docker_ready=False,
            auth_client=FakeAuthClient(_auth_users(admin, member)),
            env_public_url="http://10.0.0.5:8090",
        )
        async with _client(server) as client:
            member_cookies = {"agentflow_user": "member-token"}
            admin_cookies = {"agentflow_user": "admin-token"}

            for method, body in (("GET", None), ("PUT", '{"value":"https://evil.example"}'), ("DELETE", None)):
                denied = await client.request(method, "/api/platform/public-url", content=body, cookies=member_cookies)
                assert denied.status_code == 403

            initial = await client.get("/api/platform/public-url", cookies=admin_cookies)
            assert initial.status_code == 200
            assert initial.headers["cache-control"] == "no-store"
            assert initial.content.decode("utf-8") == (
                '{"value":"http://10.0.0.5:8090","source":"env","stored":"",'
                '"envValue":"http://10.0.0.5:8090"}'
            )

            no_origin = await client.put(
                "/api/platform/public-url",
                json={"value": "https://hhcortex.example.com/"},
                cookies=admin_cookies,
            )
            assert no_origin.status_code == 403
            assert no_origin.content == b'{"error":"invalid request origin"}'

            origin = {"Origin": "http://testserver"}
            saved = await client.put(
                "/api/platform/public-url",
                json={"value": "https://hhcortex.example.com/"},
                cookies=admin_cookies,
                headers=origin,
            )
            assert saved.status_code == 200
            saved_body = saved.json()
            assert saved_body["value"] == "https://hhcortex.example.com"
            assert saved_body["source"] == "settings"
            assert saved_body["stored"] == "https://hhcortex.example.com"
            assert saved_body["envValue"] == "http://10.0.0.5:8090"
            assert saved_body["updatedBy"] == "platform-admin"
            assert saved_body["updatedAt"].endswith("Z")

            stored_settings = await store.platform_settings.platform_settings()
            assert stored_settings.public_url == "https://hhcortex.example.com"

            invalid_values = [
                "hhcortex.example.com",
                "ftp://hhcortex.example.com",
                "https://user:pass@hhcortex.example.com",
                "https://hhcortex.example.com?a=1",
                "https://hhcortex.example.com#x",
                "https://hhcortex.example.com/platform",
                "https://",
                "https://hhcortex.example.com:65536",
                "http://0.0.0.0:8090",
                "http://169.254.1.2:8090",
                "https://" + "a" * 520 + ".example.com",
            ]
            for value in invalid_values:
                rejected = await client.put(
                    "/api/platform/public-url",
                    json={"value": value},
                    cookies=admin_cookies,
                    headers=origin,
                )
                assert rejected.status_code == 400
                error_body = rejected.json()
                assert error_body["error"] != ""
            assert (await store.platform_settings.platform_settings()).public_url == "https://hhcortex.example.com"

            malformed = await client.put(
                "/api/platform/public-url",
                content=b"{",
                cookies=admin_cookies,
                headers={"Origin": "http://testserver", "Content-Type": "application/json"},
            )
            assert malformed.status_code == 400
            assert malformed.json()["error"] == "unexpected EOF"

            oversized = await client.put(
                "/api/platform/public-url",
                content=b'{"value":"' + b"a" * 5000 + b'"}',
                cookies=admin_cookies,
                headers={"Origin": "http://testserver", "Content-Type": "application/json"},
            )
            assert oversized.status_code == 400
            assert oversized.content.decode("utf-8") == '{"error":"http: request body too large"}'

            loopback = await client.put(
                "/api/platform/public-url",
                json={"value": "http://localhost:8090"},
                cookies=admin_cookies,
                headers=origin,
            )
            assert loopback.status_code == 200
            loopback_body = loopback.json()
            assert loopback_body["value"] == "http://localhost:8090"
            assert loopback_body["warning"] != ""

            no_delete_origin = await client.delete("/api/platform/public-url", cookies=admin_cookies)
            assert no_delete_origin.status_code == 403
            cleared = await client.delete(
                "/api/platform/public-url",
                cookies=admin_cookies,
                headers=origin,
            )
            assert cleared.status_code == 200
            cleared_body = cleared.json()
            assert cleared_body["value"] == "http://10.0.0.5:8090"
            assert cleared_body["source"] == "env"
            assert cleared_body["stored"] == ""
            assert cleared_body["updatedBy"] == "platform-admin"

            member_delete = await client.delete(
                "/api/platform/public-url",
                cookies=member_cookies,
                headers=origin,
            )
            assert member_delete.status_code == 403

            token_raw = "personal-api-token"
            digest = hashlib.sha256(token_raw.encode("utf-8")).hexdigest()
            await store.tokens.put_api_token(
                models.APIToken(
                    id="tok-admin",
                    user_id=71,
                    name="ci",
                    prefix="per",
                    token_hash=digest,
                    created_at=datetime.now(UTC),
                )
            )
            bearer_put = await client.put(
                "/api/platform/public-url",
                json={"value": "https://bearer.example.com"},
                headers={"Authorization": f"Bearer {token_raw}"},
            )
            assert bearer_put.status_code == 200
            assert bearer_put.json()["value"] == "https://bearer.example.com"
            assert bearer_put.json()["updatedBy"] == "platform-admin"


async def test_platform_release_requires_version_admin_and_allows_checker_hook(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("HHCORTEX_RELEASE_CHECK", raising=False)
    monkeypatch.delenv("HHCORTEX_OFFLINE", raising=False)
    async with _store() as store:
        admin, member = await _seed_users(store)
        server = new_server(
            store=store,
            docker_ready=False,
            auth_client=FakeAuthClient(_auth_users(admin, member)),
            release_version="v1.0.0",
        )
        calls: list[str] = []

        async def _checker(current: str) -> dict[str, str]:
            calls.append(current)
            return {"version": "v2.0.0", "date": "2026-01-01", "url": "https://example.test/release"}

        server.release_checker = _checker
        async with _client(server) as client:
            admin_response = await client.get(
                "/api/platform/release",
                cookies={"agentflow_user": "admin-token"},
            )
            assert admin_response.status_code == 200
            assert admin_response.headers["cache-control"] == "no-store"
            assert admin_response.json() == {
                "version": "v2.0.0",
                "date": "2026-01-01",
                "url": "https://example.test/release",
            }
            assert calls == ["v1.0.0"]

            member_response = await client.get(
                "/api/platform/release",
                cookies={"agentflow_user": "member-token"},
            )
            assert member_response.status_code == 200
            assert member_response.content == b"{}"
            assert calls == ["v1.0.0"]

            monkeypatch.setenv("HHCORTEX_RELEASE_CHECK", "0")
            disabled = await client.get(
                "/api/platform/release",
                cookies={"agentflow_user": "admin-token"},
            )
            assert disabled.content == b"{}"
            assert calls == ["v1.0.0"]

        no_version = new_server(store=store, docker_ready=False, release_version="", auth_client=server.auth_client)
        no_version.release_checker = _checker
        async with _client(no_version) as client:
            response = await client.get("/api/platform/release", cookies={"agentflow_user": "admin-token"})
            assert response.content == b"{}"
            assert calls == ["v1.0.0"]

    with_version_path = Path("unused")
    assert with_version_path.name == "unused"