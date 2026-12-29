"""Foundation tests: request auth context, admin writes and project access guards."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import Server, create_app
from hhcortex.httpapi import auth_context as ac
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi import project_access as pa
from hhcortex.repo import open_test


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser]) -> None:
        self.users = users

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user


def _request(
    path: str = "/api/items",
    *,
    method: str = "GET",
    headers: list[tuple[str, str]] | None = None,
    query: bytes = b"",
) -> Request:
    raw_headers = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or [])]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query,
        "headers": raw_headers,
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    return Request(scope)


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Server, client_address: tuple[str, int] = ("127.0.0.1", 1234)) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app, client=client_address)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


def test_env_flags_and_path_classification(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    assert ac.auth_required() is False
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    assert ac.auth_required() is True
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "1")
    assert ac.auth_required() is True
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "not-a-bool")
    assert ac.auth_required() is False

    monkeypatch.delenv("AGENTFLOW_SCHEDULER_ENABLED", raising=False)
    assert ac.scheduler_enabled() is True
    monkeypatch.setenv("AGENTFLOW_SCHEDULER_ENABLED", "false")
    assert ac.scheduler_enabled() is False
    monkeypatch.setenv("AGENTFLOW_SCHEDULER_ENABLED", "garbage")
    assert ac.scheduler_enabled() is True

    assert ac.is_knowledge_oauth_callback_path("/api/knowledge/oauth/callback")
    assert ac.is_knowledge_oauth_callback_path("/api/knowledge/oauth/feishu/callback")
    assert not ac.is_knowledge_oauth_callback_path("/api/knowledge/oauth//callback")
    assert not ac.is_knowledge_oauth_callback_path("/api/knowledge/oauth/feishu/callback/extra")
    assert not ac.is_knowledge_oauth_callback_path("/api/knowledge/documents")

    assert ac.is_runner_agent_path("/runners/health")
    assert ac.is_runner_agent_path("/api/runners/register")
    assert ac.is_runner_agent_path("/api/runners/tasks/t1/lease/renew")
    assert ac.is_runner_agent_path("/api/runners/tasks/t1")
    assert not ac.is_runner_agent_path("/api/runners/tasks/blobs/x")
    assert not ac.is_runner_agent_path("/api/runs/1")

    assert not ac.protected_access_path(ac.INSIGHT_INGEST_PATH)
    assert not ac.protected_access_path("/api/knowledge/oauth/callback")
    assert not ac.protected_access_path("/api/health")
    assert not ac.protected_access_path("/api/auth/photo/u1")
    assert not ac.protected_access_path("/api/auth/tokens")
    assert not ac.protected_access_path("/api/auth/tokens/t1")
    assert not ac.protected_access_path("/runners/register")
    assert ac.protected_access_path("/mcp")
    assert ac.protected_access_path("/api/issues")
    assert ac.protected_access_path("/api/projects")
    assert not ac.protected_access_path("/index.html")


def test_bearer_parsing_session_expiry_and_user_conversion():
    raw, ok = ac.bearer_token(_request(headers=[("Authorization", "Bearer secret-token")]))
    assert raw == "secret-token"
    assert ok is True
    raw, ok = ac.bearer_token(_request(headers=[("Authorization", "Basic abc")]))
    assert raw == "abc"
    assert ok is False
    raw, ok = ac.bearer_token(_request(headers=[("Authorization", "Bearer    ")]))
    assert ok is False
    raw, ok = ac.bearer_token(_request())
    assert raw == ""
    assert ok is False

    fresh = AuthUser(auth_time=datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    old = AuthUser(auth_time=(datetime.now(UTC) - timedelta(days=8)).isoformat().replace("+00:00", "Z"))
    zero = AuthUser(auth_time=ac.ZERO_TIME)
    assert not ac.auth_session_expired(fresh)
    assert ac.auth_session_expired(old)
    assert not ac.auth_session_expired(zero)
    assert not ac.auth_session_expired(AuthUser(auth_time="not-a-time"))

    stored = models.User(
        id=9,
        staff_id=3,
        login_name="alice",
        chinese_name="爱丽丝",
        dept_id=4,
        dept_name="研发",
        platform_role="admin",
        disabled_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    converted = ac.domain_user_to_auth(stored)
    assert converted.id == 9
    assert converted.staff_id == 3
    assert converted.login_name == "alice"
    assert converted.chinese_name == "爱丽丝"
    assert converted.dept_id == 4
    assert converted.dept_name == "研发"
    assert converted.is_guest is False
    assert converted.is_platform_admin is True
    assert converted.auth_time.endswith("Z")


async def test_request_user_cookie_token_refresh_and_disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AGENTFLOW_PREVIEW_LOCAL_LOGIN", raising=False)
    async with _store() as store:
        await store.users.put_user(models.User(id=101, login_name="alice", chinese_name="Alice Stored"))
        await store.users.put_user(models.User(id=102, login_name="bob"))
        now = datetime.now(UTC)
        token_raw = "token-cookie"
        digest = hashlib.sha256(token_raw.encode("utf-8")).hexdigest()
        await store.tokens.put_api_token(
            models.APIToken(
                id="tok-1",
                user_id=101,
                name="ci",
                prefix="tok",
                token_hash=digest,
                created_at=now,
            )
        )
        server = Server(
            store=store,
            register_service_routes=False,
            auth_client=FakeAuthClient(
                {
                    "cookie-ok": AuthUser(id=1, login_name="alice", chinese_name="Old"),
                    "cookie-guest": AuthUser(id=2, login_name="bob", is_guest=True),
                    "cookie-expired": AuthUser(
                        id=3,
                        login_name="alice",
                        auth_time=(now - timedelta(days=9)).isoformat().replace("+00:00", "Z"),
                    ),
                }
            ),
        )

        from_cookie = await ac.request_user(
            _request(headers=[("Cookie", "agentflow_user=cookie-ok")]),
            server=server,
        )
        assert from_cookie is not None
        assert from_cookie.id == 101
        assert from_cookie.chinese_name == "Alice Stored"
        assert await ac.is_platform_admin(
            _request(headers=[("Cookie", "agentflow_user=cookie-ok")]),
            server,
        ) is False

        from_bearer = await ac.request_user(
            _request(headers=[("Authorization", f"Bearer {token_raw}")]),
            server=server,
        )
        assert from_bearer is not None
        assert from_bearer.id == 101
        assert from_bearer.login_name == "alice"

        bad_bearer = await ac.request_user(
            _request(headers=[("Authorization", "Bearer unknown"), ("Cookie", "agentflow_user=cookie-ok")]),
            server=server,
        )
        assert bad_bearer is None

        assert await ac.request_user(_request(headers=[("Cookie", "agentflow_user=cookie-guest")]), server=server) is None
        assert (
            await ac.request_user(_request(headers=[("Cookie", "agentflow_user=cookie-expired")]), server=server)
            is None
        )
        assert await ac.request_user(_request(headers=[("Cookie", "agentflow_user=garbage")]), server=server) is None

        owner = await ac.interactive_token_owner(
            _request(headers=[("Cookie", "agentflow_user=cookie-ok")]),
            server,
        )
        assert owner is not None
        assert owner.id == 101
        assert await ac.interactive_token_owner(
            _request(headers=[("Authorization", f"Bearer {token_raw}")]),
            server,
        ) is None

        await store.users.set_user_disabled(102, True, "tester")
        await store.users.put_user(models.User(id=103, login_name="carol"))
        server.auth_client = FakeAuthClient({"cookie-bob": AuthUser(login_name="bob")})
        assert await ac.request_user(_request(headers=[("Cookie", "agentflow_user=cookie-bob")]), server=server) is None

        server.auth_client = FakeAuthClient({"cookie-carol": AuthUser(login_name="carol")})
        user = await ac.annotate_user(server, AuthUser(login_name="carol"))
        assert user.is_platform_admin is False
        await store.users.grant_platform_admin("carol")
        admin = await ac.annotate_user(server, AuthUser(login_name="carol"))
        assert admin.is_platform_admin is True


async def test_preview_local_auth_user(monkeypatch: pytest.MonkeyPatch):
    async with _store() as store:
        await store.users.put_user(models.User(id=55, login_name="preview-user", chinese_name="预览"))
        server = Server(store=store, register_service_routes=False)
        monkeypatch.setenv("AGENTFLOW_PREVIEW_LOCAL_LOGIN", "1")
        monkeypatch.setenv("AGENTFLOW_LOCAL_LOGIN_USER", "preview-user")
        monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "false")
        user = await ac.request_user(_request(), server=server)
        assert user is not None
        assert user.id == 55
        assert user.login_name == "preview-user"

        monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
        assert await ac.request_user(_request(), server=server) is None


async def test_write_origin_and_state_helpers():
    assert await ac.require_write_origin(_request(headers=[])) is not None
    assert await ac.require_write_origin(_request(headers=[("Authorization", "Bearer token")])) is None
    ok = await ac.require_write_origin(
        _request(headers=[("Origin", "http://testserver"), ("Host", "testserver")])
    )
    assert ok is None
    assert await ac.require_write_origin(
        _request(headers=[("Origin", "https://testserver"), ("Host", "testserver")])
    ) is None
    bad = await ac.require_write_origin(
        _request(headers=[("Origin", "http://evil.example"), ("Host", "testserver")])
    )
    assert bad is not None
    assert bad.status_code == 403
    assert bad.body == b'{"error":"invalid request origin"}'

    request = _request()
    ac.set_request_user(request, "user-object")
    assert ac.state_user(request.scope) == "user-object"
    assert ac.state_user(request) == "user-object"


async def test_auth_middleware_bearer_and_health_exemption(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        await store.users.put_user(models.User(id=201, login_name="dana"))
        server = Server(
            store=store,
            register_service_routes=False,
            auth_client=FakeAuthClient({"dana-token": AuthUser(login_name="dana")}),
        )

        async def _secret(request: Request):
            user = ac.state_user(request.scope)
            return gh.json_response({"login": getattr(user, "login_name", "")})

        server.get("/api/secret", _secret)
        server.get("/api/health", lambda request: gh.json_response({"ok": True}))
        server.get("/mcp", _secret)
        async with _client(server) as client:
            denied = await client.get("/api/secret")
            assert denied.status_code == 401
            assert denied.headers["www-authenticate"] == 'Bearer realm="AgentFlow"'
            assert denied.content == b'{"error":"authentication required"}'

            health = await client.get("/api/health")
            assert health.status_code == 200

            allowed = await client.get("/api/secret", cookies={"agentflow_user": "dana-token"})
            assert allowed.status_code == 200
            assert allowed.content == b'{"login":"dana"}'

            mcp_denied = await client.get("/mcp")
            assert mcp_denied.status_code == 401

            options = await client.options("/api/secret")
            assert options.status_code == 204


async def test_basic_auth_middleware_and_exemptions():
    server = Server(
        register_service_routes=False,
        basic_user="ops",
        basic_pass="s3cret",
    )

    async def _ping(request: Request):
        return gh.json_response({"ok": True})

    server.any("/api/ping", _ping)
    server.post("/api/insights/v1/ingest", _ping)
    server.get("/runners/register", _ping)
    server.post("/internal/agent-tools/call", _ping)
    server.post("/api/otel/v1/traces", _ping)

    async with _client(server) as client:
        denied = await client.get("/api/ping")
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"] == 'Basic realm="AgentFlow"'
        assert denied.content == b'{"error":"authentication required"}'

        wrong = await client.get("/api/ping", auth=httpx.BasicAuth("ops", "wrong"))
        assert wrong.status_code == 401

        good = await client.get("/api/ping", auth=httpx.BasicAuth("ops", "s3cret"))
        assert good.status_code == 200
        assert good.content == b'{"ok":true}'

        assert (await client.post("/api/insights/v1/ingest")).status_code == 200
        assert (await client.get("/runners/register")).status_code == 200
        assert (await client.post("/internal/agent-tools/call")).status_code == 200

        otel_loopback = await client.post("/api/otel/v1/traces")
        assert otel_loopback.status_code == 200

        malformed = await client.get(
            "/api/ping",
            headers={"Authorization": "Basic !!!not-base64"},
        )
        assert malformed.status_code == 401

    encoded = base64.b64encode(b"ops:s3cret").decode("ascii")
    async with _client(server, client_address=("10.0.0.5", 8080)) as remote:
        otel_remote = await remote.post("/api/otel/v1/traces")
        assert otel_remote.status_code == 401
        good_remote = await remote.get("/api/ping", headers={"Authorization": f"Basic {encoded}"})
        assert good_remote.status_code == 200


async def test_platform_admin_write_messages_and_language(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "false")
    server = Server(store=None, register_service_routes=False)
    denied = await ac.platform_admin_write(_request(), server)
    assert denied is not None
    assert denied.status_code == 403
    assert denied.body.decode("utf-8") == '{"error":"只有平台管理员可以执行该操作"}'

    denied_en = await ac.platform_admin_write(
        _request(headers=[("X-HHCortex-Language", "en")]),
        server,
    )
    assert denied_en is not None
    assert denied_en.body == b'{"error":"Only platform administrators can perform this action."}'


async def test_project_membership_visibility_and_guards(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        await store.projects.put_project(
            models.Project(
                id="p-restricted",
                name="Restricted",
                owner_id=301,
                members=[models.ProjectMember(user_id=302, role="viewer"), models.ProjectMember(user_id=303, role="editor")],
            )
        )
        await store.projects.put_project(models.Project(id="p-open", name="Open"))

        server = Server(
            store=store,
            register_service_routes=False,
            auth_client=FakeAuthClient(
                {
                    "owner-token": AuthUser(id=301, login_name="owner"),
                    "viewer-token": AuthUser(id=302, login_name="viewer"),
                    "editor-token": AuthUser(id=303, login_name="editor"),
                    "outsider-token": AuthUser(id=304, login_name="outsider"),
                }
            ),
        )

        async def _as(token: str) -> Request:
            return _request("/api/projects/p-restricted", headers=[("Cookie", f"agentflow_user={token}")])

        viewer = await _as("viewer-token")
        editor = await _as("editor-token")
        outsider = await _as("outsider-token")
        owner = await _as("owner-token")

        project = await store.projects.project("p-restricted")
        assert project is not None
        open_project = await store.projects.project("p-open")
        assert open_project is not None

        assert await pa.project_member_writes(store, "p-restricted", 301) is True
        assert await pa.project_member_writes(store, "p-restricted", 302) is False
        assert await pa.project_member_writes(store, "p-restricted", 303) is True
        assert await pa.project_member_writes(store, "p-restricted", 304) is False
        assert await pa.project_member_writes(store, "p-missing", 304) is True
        assert await pa.project_member_writes(store, "p-open", 304) is True

        assert await pa.project_writer_allowed(editor, server, "p-restricted", 303) is True
        assert await pa.project_writer_allowed(viewer, server, "p-restricted", 302) is False
        assert await pa.project_writer_allowed(outsider, server, "", 304) is True

        denied = await pa.require_project_writer(viewer, server, "p-restricted")
        assert denied is not None
        assert denied.status_code == 403
        assert denied.body.decode("utf-8") == f'{{"error":"{pa.PROJECT_WRITE_DENIED}"}}'
        assert await pa.require_project_writer(editor, server, "p-restricted") is None
        assert await pa.require_project_writer(outsider, server, "") is None

        assert await pa.project_read_allowed(viewer, server, project) is True
        assert await pa.project_read_allowed(outsider, server, project) is False
        assert await pa.project_read_allowed(outsider, server, open_project) is True
        assert await pa.require_project_reader(outsider, server, "p-restricted") is not None
        assert await pa.require_project_reader(viewer, server, "p-restricted") is None
        assert await pa.require_project_reader(outsider, server, "p-open", "p-missing") is None

        await store.users.put_user(models.User(id=305, login_name="admin"))
        await store.users.grant_platform_admin("admin")
        server.auth_client.users["admin-token"] = AuthUser(id=305, login_name="admin")
        admin = await _as("admin-token")
        assert await pa.require_project_writer(admin, server, "p-restricted") is None
        assert await pa.require_project_reader(admin, server, "p-restricted") is None
        assert await pa.require_platform_admin(outsider, server) is not None
        assert await pa.require_platform_admin(admin, server) is None

        allowed, restricted = await pa.visible_project_id_set(viewer, server)
        assert restricted is True
        assert allowed == {"p-restricted", "p-open"}
        allowed, restricted = await pa.visible_project_id_set(outsider, server)
        assert restricted is True
        assert allowed == {"p-open"}
        allowed, restricted = await pa.visible_project_id_set(admin, server)
        assert restricted is False
        assert allowed is None

        projects = await store.projects.projects()
        assert {p.id for p in await pa.filter_visible_projects(outsider, server, projects)} == {"p-open"}
        assert {p.id for p in await pa.filter_visible_projects(admin, server, projects)} == {
            "p-restricted",
            "p-open",
            "platform",
        }

        workflow = models.WorkflowDefinition(id="wf", project_id="p-restricted")
        assert pa.workflow_visible(workflow, {"p-restricted": True}, True) is True
        assert pa.workflow_visible(workflow, {"p-open": True}, True) is False
        assert pa.workflow_visible(workflow, None, False) is True
        assert pa.workflow_visible(models.WorkflowDefinition(id="g", project_id="p-restricted", generic=True), None, True)
        assert pa.workflow_visible(models.WorkflowDefinition(id="s", project_id="p-restricted", shared=True), None, True)
        assert pa.workflow_visible(models.WorkflowDefinition(id="e", project_id=""), None, True) is True

        run_with_ctx = models.Run(execution_context=models.TelemetryContext(project_id=" p-x "))
        assert pa.run_project_id(run_with_ctx, "issue-project") == "p-x"
        assert pa.run_project_id(models.Run(), " issue-project ") == "issue-project"
        assert pa.run_project_id(models.Run(), "  ") == ""

        assert await pa.asset_owner(store, "sandboxes", "generic-docker") == ("", True, True)
        assert await pa.asset_owner(store, "sandboxes", "missing") == ("", False, False)
        assert await pa.asset_owner(store, "rules", "") == ("", False, False)
        assert await pa.asset_owner(store, "unknown", "x") == ("", False, False)
        assert await pa.require_asset_writer(outsider, server, "p-restricted", True) is not None
        assert await pa.require_asset_writer(outsider, server, "p-restricted", False) is not None
        assert await pa.require_asset_writer(editor, server, "p-restricted", False) is None
        assert await pa.allow_stored_asset(outsider, server, "rules", "missing-rule") is None
        assert owner is not None


async def test_run_write_guard_middleware(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        await store.projects.put_project(
            models.Project(
                id="p-run",
                name="Run Project",
                owner_id=401,
                members=[models.ProjectMember(user_id=402, role="viewer")],
            )
        )
        await store.runs.put_run(
            models.Run(
                id="run-1",
                execution_context=models.TelemetryContext(project_id="p-run", responsible_user_id=401),
            )
        )
        await store.runs.put_run(models.Run(id="run-personal"))
        await store.issues.put_issue(models.Issue(id="issue-1", project_id="p-run"))
        await store.runs.put_run(
            models.Run(
                id="run-issue",
                execution_context=models.TelemetryContext(issue_id="issue-1"),
            )
        )
        server = Server(
            store=store,
            register_service_routes=False,
            auth_client=FakeAuthClient(
                {
                    "owner-token": AuthUser(id=401, login_name="owner"),
                    "viewer-token": AuthUser(id=402, login_name="viewer"),
                    "outsider-token": AuthUser(id=403, login_name="outsider"),
                }
            ),
        )

        async def _read_run(request: Request):
            return gh.json_response({"ok": True})

        async def _write_run(request: Request):
            return gh.json_response({"ok": True})

        server.get("/api/runs/:id", _read_run)
        server.post("/api/runs/:id/cancel", _write_run)
        server.get("/api/runs/:id/preview", _read_run)
        server.get("/api/runs/:id/unknown", _read_run)
        server.get("/api/sync/config", _read_run)
        server.put("/api/sync/config", _write_run)

        async with _client(server) as client:
            viewer_read = await client.get("/api/runs/run-1", cookies={"agentflow_user": "viewer-token"})
            assert viewer_read.status_code == 200

            outsider_read = await client.get("/api/runs/run-1", cookies={"agentflow_user": "outsider-token"})
            assert outsider_read.status_code == 403
            assert outsider_read.content == f'{{"error":"{pa.PROJECT_READ_DENIED}"}}'.encode()

            viewer_write = await client.post(
                "/api/runs/run-1/cancel",
                cookies={"agentflow_user": "viewer-token"},
            )
            assert viewer_write.status_code == 403
            assert viewer_write.content == f'{{"error":"{pa.PROJECT_WRITE_DENIED}"}}'.encode()

            owner_write = await client.post(
                "/api/runs/run-1/cancel",
                cookies={"agentflow_user": "owner-token"},
            )
            assert owner_write.status_code == 200

            issue_outsider = await client.get(
                "/api/runs/run-issue",
                cookies={"agentflow_user": "outsider-token"},
            )
            assert issue_outsider.status_code == 403

            missing = await client.get("/api/runs/missing", cookies={"agentflow_user": "outsider-token"})
            assert missing.status_code == 200

            personal_owner = await client.get(
                "/api/runs/run-personal",
                cookies={"agentflow_user": "owner-token"},
            )
            assert personal_owner.status_code == 403

            unknown_outsider = await client.get(
                "/api/runs/run-1/unknown",
                cookies={"agentflow_user": "outsider-token"},
            )
            assert unknown_outsider.status_code == 403

            sync_read = await client.get("/api/sync/config", cookies={"agentflow_user": "outsider-token"})
            assert sync_read.status_code == 200
            sync_write = await client.put("/api/sync/config", cookies={"agentflow_user": "outsider-token"})
            assert sync_write.status_code == 403
            viewer_sync = await client.put("/api/sync/config", cookies={"agentflow_user": "viewer-token"})
            assert viewer_sync.status_code == 403

async def test_speaker_project_writer_matches_project_membership(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        await store.projects.put_project(
            models.Project(
                id="p-speaker",
                name="Speaker",
                owner_id=501,
                members=[
                    models.ProjectMember(user_id=502, role="viewer"),
                    models.ProjectMember(user_id=503, role="editor"),
                ],
            )
        )
        await store.users.put_user(models.User(id=504, login_name="speaker-admin"))
        await store.users.grant_platform_admin("speaker-admin")
        await store.users.put_user(models.User(id=505, login_name="plain"))

        owner = models.User(id=501, login_name="owner")
        viewer = models.User(id=502, login_name="viewer")
        editor = models.User(id=503, login_name="editor")
        outsider = models.User(id=505, login_name="plain")
        admin = models.User(id=504, login_name="speaker-admin")

        assert await pa.speaker_project_writer(store, "p-speaker", owner, 501) is True
        assert await pa.speaker_project_writer(store, "p-speaker", viewer, 502) is False
        assert await pa.speaker_project_writer(store, "p-speaker", editor, 503) is True
        assert await pa.speaker_project_writer(store, "p-speaker", outsider, 505) is False
        assert await pa.speaker_project_writer(store, "p-speaker", admin, 504) is True
        assert await pa.speaker_project_writer(store, "", outsider, 505) is True
        assert await pa.speaker_project_writer(store, "p-missing", outsider, 505) is True
