"""HTTP API tests for the runs/runners/stream/dispatch lane.

Covers runner onboarding, management, task queue and long-poll claim, preview
uploads, SSE streaming and clarify job endpoints.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import constants, models
from hhcortex.httpapi import (
    clarify_jobs,
    create_app,
    dispatch,
    domain_registry,
    new_server,
    runners,
    stream,
)
from hhcortex.httpapi import gin_helpers as gh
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

    def config(self) -> dict[str, Any]:
        return dict(self._config)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENTFLOW_AUTH_REQUIRED",
        "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN",
        "AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT",
        "AGENTFLOW_RUNNER_DB_POLL_INTERVAL",
        "AGENTFLOW_PREVIEW_LOCAL_LOGIN",
    ):
        monkeypatch.delenv(name, raising=False)


async def _seed_users(store: Any) -> FakeAuthClient:
    await store.users.put_user(
        models.User(id=101, login_name="owner", chinese_name="Owner")
    )
    await store.users.put_user(
        models.User(id=102, login_name="member", chinese_name="Member")
    )
    await store.users.put_user(
        models.User(id=103, login_name="admin", chinese_name="Admin")
    )
    await store.users.grant_platform_admin("admin")
    return FakeAuthClient(
        {
            "owner-token": AuthUser(id=101, login_name="owner", chinese_name="Owner"),
            "member-token": AuthUser(id=102, login_name="member", chinese_name="Member"),
            "admin-token": AuthUser(id=103, login_name="admin", chinese_name="Admin"),
        }
    )


async def _seed_project(store: Any, project_id: str, owner_id: int) -> None:
    await store.projects.put_project(
        models.Project(
            id=project_id, name="Project " + project_id, owner_id=owner_id, members=[]
        )
    )


@asynccontextmanager
async def _env(
    *,
    auth_client: Any = None,
    engine: Any = None,
    with_stream: bool = True,
) -> AsyncIterator[tuple[Any, Any, httpx.AsyncClient]]:
    store = await open_test()
    try:
        server = new_server(
            store=store,
            engine=engine,
            auth_client=auth_client,
            docker_ready=False,
        )
        runners.register_routes(server)
        if with_stream:
            stream.register_routes(server)
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
        ) as client:
            yield store, server, client
    finally:
        await store.close()


def _headers(token: str) -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


async def _bind_runner(
    client: httpx.AsyncClient, owner_token: str, **body: Any
) -> dict[str, Any]:
    issued = await client.post(
        "/api/runners/bind-codes", headers=_headers(owner_token)
    )
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]
    payload: dict[str, Any] = {
        "name": "box",
        "os": "linux",
        "arch": "amd64",
        "version": "0.13.2",
        "maxConcurrency": 4,
    }
    payload.update(body)
    registered = await client.post(
        "/runners/register",
        headers={"X-Bootstrap-Token": code},
        json=payload,
    )
    assert registered.status_code == 200, registered.text
    data = registered.json()
    data["token"] = data["sessionToken"]
    data["auth"] = {"Authorization": "Bearer " + data["sessionToken"]}
    return data


async def _register_with_bootstrap(
    client: httpx.AsyncClient,
    token: str = "boot-secret",
    **body: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "platform-box",
        "os": "linux",
        "arch": "amd64",
        "version": "0.13.2",
        "maxConcurrency": 2,
    }
    payload.update(body)
    registered = await client.post(
        "/runners/register",
        headers={"X-Bootstrap-Token": token},
        json=payload,
    )
    assert registered.status_code == 200, registered.text
    data = registered.json()
    data["token"] = data["sessionToken"]
    data["auth"] = {"Authorization": "Bearer " + data["sessionToken"]}
    return data


async def test_runner_bind_code_register_list_and_session_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None

        anonymous = await client.post("/api/runners/bind-codes")
        assert anonymous.status_code == 401
        assert anonymous.json() == {"error": "请先登录后生成接入命令"}

        issued = await client.post(
            "/api/runners/bind-codes", headers=_headers("owner-token")
        )
        assert issued.status_code == 200, issued.text
        code = issued.json()["code"]
        assert code.startswith("bind-")
        assert set(issued.json()) == {"code", "expiresAt"}

        registered = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": code},
            json={
                "name": "  box  ",
                "os": " linux ",
                "arch": "amd64",
                "version": "0.13.2",
                "maxConcurrency": 99,
                "labels": ["a"],
                "runtimes": [
                    {"provider": "codex", "status": "online"},
                    {"provider": "codebuddy", "status": "online"},
                ],
            },
        )
        assert registered.status_code == 200, registered.text
        payload = registered.json()
        assert list(payload) == sorted(payload)
        assert payload["runnerId"].startswith("runner-")
        assert payload["sessionToken"].startswith("afr_")
        assert payload["heartbeatInterval"] == 30_000_000_000
        assert payload["leaseTTL"] == 120_000_000_000
        assert payload["runLimit"] == constants.DefaultRunnerRunLimit

        replay = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": code},
            json={"name": "box"},
        )
        assert replay.status_code == 401
        assert replay.json() == {
            "error": "绑定码无效、已使用或已过期：请在「个人 → 执行器」页面刷新后重新复制命令"
        }
        assert replay.headers.get("www-authenticate") == 'Bearer realm="AgentFlow Runner"'

        wrong = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": "not-a-code"},
            json={"name": "box"},
        )
        assert wrong.status_code == 401
        assert wrong.json() == {"error": "invalid bind token"}

        disabled = await client.post("/runners/register", json={"name": "box"})
        assert disabled.status_code == 503
        assert disabled.json() == {
            "error": "runner registration is disabled: set AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN on the server"
        }

        unauth_list = await client.get("/api/runners?projectId=p1")
        assert unauth_list.status_code == 401
        assert unauth_list.json() == {"error": "请先登录后查看执行机器"}

        listed = await client.get("/api/runners?mine=1", headers=_headers("owner-token"))
        assert listed.status_code == 200, listed.text
        items = listed.json()
        assert len(items) == 1
        runner = items[0]
        assert runner["id"] == payload["runnerId"]
        assert runner["name"] == "box"
        assert runner["maxConcurrency"] == 32
        assert "sessionToken" not in runner
        assert "sessionTokenHash" not in runner
        assert "sessionExpiresAt" not in runner
        runtimes = {item["provider"]: item for item in runner["runtimes"]}
        assert runtimes["codex"]["authMode"] == "local"
        assert runtimes["codebuddy"]["authMode"] == "personal"

        bad_heartbeat = await client.post(
            "/runners/heartbeat",
            headers={"Authorization": "Bearer afr_wrong"},
            json={"status": "online"},
        )
        assert bad_heartbeat.status_code == 401
        assert bad_heartbeat.json() == {"error": "invalid runner session"}
        assert (
            bad_heartbeat.headers.get("www-authenticate")
            == 'Bearer realm="AgentFlow Runner"'
        )

        heartbeat = await client.post(
            "/runners/heartbeat",
            headers={"Authorization": "Bearer " + payload["sessionToken"]},
            json={
                "status": "online",
                "runningTasks": 0,
                "maxConcurrency": 32,
                "version": "0.13.2",
            },
        )
        assert heartbeat.status_code == 200, heartbeat.text
        body = heartbeat.json()
        assert list(body) == sorted(body)
        assert body["ok"] is True
        assert body["runLimit"] == constants.DefaultRunnerRunLimit
        assert "serverTime" in body and "expiresAt" in body


async def test_runner_bootstrap_register_renew_and_runtime_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    reported = [
        models.RunnerRuntime(provider="codex", status="online"),
        models.RunnerRuntime(provider="claude-code", status="online"),
        models.RunnerRuntime(provider="codebuddy", status="online"),
    ]
    existing = [
        models.RunnerRuntime(
            provider=" Codex ", status="disabled", auth_mode="personal"
        )
    ]
    normalized = runners.normalizeRunnerRuntimes(reported, existing)
    assert normalized[0].status == "disabled"
    assert normalized[0].auth_mode == "personal"
    assert normalized[1].auth_mode == "local"
    assert normalized[2].auth_mode == "personal"

    async with _env() as (_store, _server, client):
        first = await _register_with_bootstrap(
            client,
            runnerId="ignored-missing",
            maxConcurrency=0,
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        assert first["runnerId"].startswith("runner-")
        assert "runLimit" not in first

        renewed = await _register_with_bootstrap(
            client,
            runnerId=first["runnerId"],
            name="renamed",
            maxConcurrency=64,
            runtimes=[
                {"provider": "codex", "status": "online", "authMode": "local"},
                {"provider": "codebuddy", "status": "online"},
            ],
        )
        assert renewed["runnerId"] == first["runnerId"]
        assert renewed["sessionToken"] != first["sessionToken"]

        listed = await client.get("/api/runners")
        assert listed.status_code == 200, listed.text
        items = listed.json()
        assert len(items) == 1
        assert items[0]["name"] == "renamed"
        assert items[0]["maxConcurrency"] == 32
        assert "sharedProjectIds" not in items[0]
        assert "loginModels" not in items[0]

        # Old session token no longer authenticates after renewal.
        stale = await client.post(
            "/runners/heartbeat",
            headers={"Authorization": "Bearer " + first["sessionToken"]},
            json={"status": "online"},
        )
        assert stale.status_code == 401


async def test_runner_default_get_and_set_management() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        await _seed_project(store, "p1", 101)

        missing_auth = await client.get("/api/runners/default")
        assert missing_auth.status_code == 401
        assert missing_auth.json() == {"error": "请先登录后管理执行机器"}

        default = await client.get(
            "/api/runners/default", headers=_headers("owner-token")
        )
        assert default.status_code == 200, default.text
        data = default.json()
        assert list(data) == sorted(data)
        assert data["runnerId"] == ""
        assert data["online"] is False
        assert data["cloudPool"] == {"configured": False, "online": 0}
        assert data["minRunnerVersion"] == "0.8.0"
        assert data["minPrivilegedSandboxRunnerVersion"] == "0.13.2"
        platform = data["platformRunner"]
        assert platform["name"] == constants.PlatformRunnerName
        assert platform["status"] == "offline"
        assert platform["canEditLimit"] is False
        assert platform["load"] == {
            "occupiedRuns": 0,
            "runningRuns": 0,
            "queuedRuns": 0,
        }

        project_default = await client.get(
            "/api/runners/default?projectId=p1", headers=_headers("owner-token")
        )
        assert project_default.status_code == 200
        project_data = project_default.json()
        assert list(project_data) == sorted(project_data)
        for key in ("personalRunnerId", "projectRunnerId", "projectRunnerMode"):
            assert key in project_data

        admin_default = await client.get(
            "/api/runners/default?projectId=p1", headers=_headers("admin-token")
        )
        assert admin_default.status_code == 200
        assert admin_default.json()["platformRunner"]["canEditLimit"] is True

        bad_mode = await client.put(
            "/api/runners/default",
            headers=_headers("owner-token"),
            json={"mode": "bogus"},
        )
        assert bad_mode.status_code == 400
        assert bad_mode.json() == {"error": "无效的项目执行模式"}

        mode_no_project = await client.put(
            "/api/runners/default",
            headers=_headers("owner-token"),
            json={"mode": "auto"},
        )
        assert mode_no_project.status_code == 400
        assert mode_no_project.json() == {"error": "仅支持按项目配置执行模式"}

        mode_and_runner = await client.put(
            "/api/runners/default?projectId=p1",
            headers=_headers("owner-token"),
            json={"mode": "auto", "runnerId": "r1"},
        )
        assert mode_and_runner.status_code == 400
        assert mode_and_runner.json() == {"error": "执行模式与指定执行机器只能选择一项"}

        owner_runner = await _bind_runner(client, "owner-token")
        member_runner = await _bind_runner(client, "member-token")

        chosen = await client.put(
            "/api/runners/default",
            headers=_headers("owner-token"),
            json={"runnerId": owner_runner["runnerId"]},
        )
        assert chosen.status_code == 200, chosen.text
        assert chosen.json() == {
            "message": "已设为默认执行机器，你的任务和沙箱将在这台机器上执行",
            "projectRunnerMode": "",
            "runnerId": owner_runner["runnerId"],
        }
        assert list(chosen.json()) == sorted(chosen.json())

        foreign = await client.put(
            "/api/runners/default",
            headers=_headers("owner-token"),
            json={"runnerId": member_runner["runnerId"]},
        )
        assert foreign.status_code == 403
        assert foreign.json() == {"error": "只能选择自己绑定的执行机器"}

        cleared = await client.put(
            "/api/runners/default",
            headers=_headers("owner-token"),
            json={"runnerId": ""},
        )
        assert cleared.status_code == 200
        assert cleared.json() == {
            "message": "已切回云端执行",
            "projectRunnerMode": "",
            "runnerId": "",
        }

        auto = await client.put(
            "/api/runners/default?projectId=p1",
            headers=_headers("owner-token"),
            json={"mode": "auto"},
        )
        assert auto.status_code == 200, auto.text
        assert auto.json()["message"] == "已开启此项目 LOOP 自动分配"
        assert auto.json()["projectRunnerMode"] == "auto"

        platform_mode = await client.put(
            "/api/runners/default?projectId=p1",
            headers=_headers("owner-token"),
            json={"mode": "platform"},
        )
        assert platform_mode.status_code == 200
        assert platform_mode.json()["message"] == "已设为此项目使用平台执行机器"
        assert platform_mode.json()["projectRunnerMode"] == "platform"

        shared = await client.put(
            f"/api/runners/{owner_runner['runnerId']}/shared-projects",
            headers=_headers("owner-token"),
            json={"projectIds": ["p1"]},
        )
        assert shared.status_code == 200, shared.text
        project_runner = await client.put(
            "/api/runners/default?projectId=p1",
            headers=_headers("owner-token"),
            json={"runnerId": owner_runner["runnerId"]},
        )
        assert project_runner.status_code == 200, project_runner.text
        assert project_runner.json()["message"] == "已设为你在此项目的默认执行机器"

        denied = await client.put(
            "/api/runners/default?projectId=p1",
            headers=_headers("owner-token"),
            json={"runnerId": member_runner["runnerId"]},
        )
        assert denied.status_code == 403
        assert denied.json() == {
            "error": "执行机器未向该项目共享，或你没有该项目的执行权限"
        }

        cleared_project = await client.put(
            "/api/runners/default?projectId=p1",
            headers=_headers("owner-token"),
            json={"runnerId": ""},
        )
        assert cleared_project.status_code == 200
        assert cleared_project.json()["message"] == "已清除此项目的默认执行机器"


async def test_runner_name_shared_projects_and_remove() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        await _seed_project(store, "p1", 101)
        await _seed_project(store, "p2", 102)
        owner_runner = await _bind_runner(client, "owner-token")
        member_runner = await _bind_runner(client, "member-token")
        runner_id = owner_runner["runnerId"]

        unauth_name = await client.put(
            f"/api/runners/{runner_id}/name", json={"name": "x"}
        )
        assert unauth_name.status_code == 401

        for bad_name in ("   ", "a\x01b", "x" * 121):
            resp = await client.put(
                f"/api/runners/{runner_id}/name",
                headers=_headers("owner-token"),
                json={"name": bad_name},
            )
            assert resp.status_code == 400, bad_name
            assert resp.json() == {
                "error": "执行机器名称须为 1 到 120 个字符，且不能包含控制字符"
            }

        renamed = await client.put(
            f"/api/runners/{runner_id}/name",
            headers=_headers("owner-token"),
            json={"name": "  新名字  "},
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json() == {"name": "新名字"}

        missing_ids = await client.put(
            f"/api/runners/{runner_id}/shared-projects",
            headers=_headers("owner-token"),
            json={},
        )
        assert missing_ids.status_code == 400
        assert missing_ids.json() == {
            "error": "请提供 projectIds，空数组表示取消共享"
        }

        null_ids = await client.put(
            f"/api/runners/{runner_id}/shared-projects",
            headers=_headers("owner-token"),
            json={"projectIds": None},
        )
        assert null_ids.status_code == 400

        denied = await client.put(
            f"/api/runners/{runner_id}/shared-projects",
            headers=_headers("owner-token"),
            json={"projectIds": ["p2"]},
        )
        assert denied.status_code == 403
        assert denied.json() == {"error": "只能共享给你有写权限的项目"}

        shared = await client.put(
            f"/api/runners/{runner_id}/shared-projects",
            headers=_headers("owner-token"),
            json={"projectIds": ["p1"]},
        )
        assert shared.status_code == 200, shared.text
        assert shared.json() == {"ok": True}

        missing_remove = await client.delete(
            "/api/runners/runner-missing", headers=_headers("owner-token")
        )
        assert missing_remove.status_code == 200
        assert missing_remove.json() == {"ok": True}

        foreign_remove = await client.delete(
            f"/api/runners/{member_runner['runnerId']}",
            headers=_headers("owner-token"),
        )
        assert foreign_remove.status_code == 403
        assert foreign_remove.json() == {"error": "只能移除自己绑定的执行机器"}

        online_remove = await client.delete(
            f"/api/runners/{runner_id}", headers=_headers("owner-token")
        )
        assert online_remove.status_code == 409
        assert online_remove.json() == {
            "error": "机器在线，请先在该机器上执行卸载命令，或停止后再移除"
        }

        disconnect = await client.post(
            "/api/runners/disconnect", headers=owner_runner["auth"]
        )
        assert disconnect.status_code == 200
        assert disconnect.json() == {"ok": True}

        removed = await client.delete(
            f"/api/runners/{runner_id}", headers=_headers("owner-token")
        )
        assert removed.status_code == 200
        assert removed.json() == {"ok": True}

        listed = await client.get("/api/runners?mine=1", headers=_headers("owner-token"))
        assert listed.status_code == 200
        assert listed.json() == []


async def test_runner_run_limit_platform_limit_and_runtime_status() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        owner_runner = await _bind_runner(
            client,
            "owner-token",
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        member_runner = await _bind_runner(
            client,
            "member-token",
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        runner_id = owner_runner["runnerId"]

        unauth_limit = await client.put(
            f"/api/runners/{runner_id}/run-limit", json={"runLimit": 1}
        )
        assert unauth_limit.status_code == 401

        for payload in ({}, {"runLimit": -1}, {"runLimit": "many"}):
            resp = await client.put(
                f"/api/runners/{runner_id}/run-limit",
                headers=_headers("owner-token"),
                json=payload,
            )
            assert resp.status_code == 400, payload
            assert resp.json() == {"error": "runLimit 需为非负整数，0 表示不限制"}

        unknown = await client.put(
            "/api/runners/runner-missing/run-limit",
            headers=_headers("owner-token"),
            json={"runLimit": 1},
        )
        assert unknown.status_code == 404
        assert unknown.json() == {"error": "执行机器不存在"}

        denied = await client.put(
            f"/api/runners/{runner_id}/run-limit",
            headers=_headers("member-token"),
            json={"runLimit": 1},
        )
        assert denied.status_code == 403
        assert denied.json() == {"error": "只能设置自己绑定的执行机器"}

        updated = await client.put(
            f"/api/runners/{runner_id}/run-limit",
            headers=_headers("owner-token"),
            json={"runLimit": 3},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["runLimit"] == 3
        heartbeat = await client.post(
            "/runners/heartbeat",
            headers=owner_runner["auth"],
            json={
                "status": "online",
                "runtimes": [{"provider": "codex", "status": "online"}],
            },
        )
        assert heartbeat.status_code == 200
        assert heartbeat.json()["runLimit"] == 3

        platform_denied = await client.put(
            "/api/runners/platform/run-limit",
            headers=_headers("member-token"),
            json={"runLimit": 4},
        )
        assert platform_denied.status_code == 403
        assert platform_denied.json() == {"error": "只有平台管理员可以执行该操作"}

        platform_bad = await client.put(
            "/api/runners/platform/run-limit",
            headers=_headers("admin-token"),
            json={"runLimit": -2},
        )
        assert platform_bad.status_code == 400
        assert platform_bad.json() == {"error": "runLimit 需为非负整数，0 表示不限制"}

        platform_ok = await client.put(
            "/api/runners/platform/run-limit?projectId=p1",
            headers=_headers("admin-token"),
            json={"runLimit": 4},
        )
        assert platform_ok.status_code == 200, platform_ok.text
        status = platform_ok.json()
        assert status["runLimit"] == 4
        assert status["canEditLimit"] is True

        # Runtime status management.
        bad_fields = await client.put("/api/runners/runtimes", json={})
        assert bad_fields.status_code == 400
        assert bad_fields.json() == {"error": "runnerId 和 provider 不能为空"}

        no_state = await client.put(
            "/api/runners/runtimes",
            json={"runnerId": runner_id, "provider": "codex"},
        )
        assert no_state.status_code == 400
        assert no_state.json() == {"error": "status 和 authMode 至少提供一个"}

        runtime_unauth = await client.put(
            "/api/runners/runtimes",
            json={"runnerId": runner_id, "provider": "codex", "status": "disabled"},
        )
        assert runtime_unauth.status_code == 401

        runtime_unknown = await client.put(
            "/api/runners/runtimes",
            headers=_headers("owner-token"),
            json={
                "runnerId": "runner-missing",
                "provider": "codex",
                "status": "disabled",
            },
        )
        assert runtime_unknown.status_code == 404

        runtime_foreign = await client.put(
            "/api/runners/runtimes",
            headers=_headers("member-token"),
            json={
                "runnerId": runner_id,
                "provider": "codex",
                "status": "disabled",
            },
        )
        assert runtime_foreign.status_code == 403
        assert runtime_foreign.json() == {"error": "只能管理自己绑定的执行机器"}

        runtime_ok = await client.put(
            "/api/runners/runtimes",
            headers=_headers("owner-token"),
            json={
                "runnerId": runner_id,
                "provider": "codex",
                "status": "disabled",
                "authMode": "personal",
            },
        )
        assert runtime_ok.status_code == 200, runtime_ok.text
        runtime = runtime_ok.json()["runtimes"][0]
        assert runtime["status"] == "disabled"
        assert runtime["authMode"] == "personal"

        runtime_invalid = await client.put(
            "/api/runners/runtimes",
            headers=_headers("owner-token"),
            json={
                "runnerId": runner_id,
                "provider": "codex",
                "status": "bogus",
            },
        )
        assert runtime_invalid.status_code == 400
        assert "invalid runtime status" in runtime_invalid.json()["error"]

        # Runtime connectivity probe validation.
        probe_unauth = await client.post(
            "/api/runners/runtimes/test",
            json={"runnerId": runner_id, "provider": "codex"},
        )
        assert probe_unauth.status_code == 401
        assert probe_unauth.json() == {"error": "请先登录后测试执行机器"}

        probe_unsupported = await client.post(
            "/api/runners/runtimes/test",
            headers=_headers("owner-token"),
            json={"runnerId": runner_id, "provider": "bogus-cli"},
        )
        assert probe_unsupported.status_code == 400
        assert probe_unsupported.json() == {"error": "不支持的 CLI"}

        probe_unknown = await client.post(
            "/api/runners/runtimes/test",
            headers=_headers("owner-token"),
            json={"runnerId": "runner-missing", "provider": "codex"},
        )
        assert probe_unknown.status_code == 404

        probe_foreign = await client.post(
            "/api/runners/runtimes/test",
            headers=_headers("member-token"),
            json={"runnerId": runner_id, "provider": "codex"},
        )
        assert probe_foreign.status_code == 403
        assert probe_foreign.json() == {"error": "只能测试自己绑定的执行机器"}

        await client.post("/api/runners/disconnect", headers=owner_runner["auth"])
        probe_offline = await client.post(
            "/api/runners/runtimes/test",
            headers=_headers("owner-token"),
            json={"runnerId": runner_id, "provider": "codex"},
        )
        assert probe_offline.status_code == 409
        assert probe_offline.json() == {"error": "执行机器离线，请启动 Runner 后重试"}
        assert member_runner["runnerId"] != runner_id


async def test_runner_tasks_admin_create_list_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "1")
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None

        denied = await client.get(
            "/api/runners/tasks", headers=_headers("member-token")
        )
        assert denied.status_code == 403
        assert denied.json() == {"error": "只有平台管理员可以直接管理执行机器任务"}
        anonymous = await client.get("/api/runners/tasks")
        assert anonymous.status_code == 401

        missing_provider = await client.post(
            "/api/runners/tasks",
            headers=_headers("admin-token"),
            json={"prompt": "hello"},
        )
        assert missing_provider.status_code == 400
        assert missing_provider.json() == {"error": "provider 不能为空"}

        missing_prompt = await client.post(
            "/api/runners/tasks",
            headers=_headers("admin-token"),
            json={"provider": "codex", "prompt": "   "},
        )
        assert missing_prompt.status_code == 400
        assert missing_prompt.json() == {"error": "prompt 不能为空"}

        long_prompt = "x" * 600
        created = await client.post(
            "/api/runners/tasks",
            headers=_headers("admin-token"),
            json={
                "provider": " codex ",
                "prompt": long_prompt,
                "workspace": " ws ",
                "maxAttempts": 99,
                "args": ["--flag"],
            },
        )
        assert created.status_code == 201, created.text
        task = created.json()
        assert task["id"].startswith("rt-")
        assert task["provider"] == "codex"
        assert task["prompt"] == long_prompt
        assert task["status"] == "queued"
        assert task["maxAttempts"] == 5
        assert task["args"] == ["--flag"]

        listed = await client.get(
            "/api/runners/tasks", headers=_headers("admin-token")
        )
        assert listed.status_code == 200, listed.text
        items = listed.json()
        assert len(items) == 1
        assert len(items[0]["prompt"]) == 515
        assert items[0]["prompt"].endswith("...")

        canceled = await client.post(
            f"/api/runners/tasks/{task['id']}/cancel",
            headers=_headers("admin-token"),
        )
        assert canceled.status_code == 200
        assert canceled.json() == {"ok": True}

        after_cancel = await client.get(
            "/api/runners/tasks", headers=_headers("admin-token")
        )
        assert after_cancel.status_code == 200
        assert after_cancel.json()[0]["status"] == "canceled"


async def test_runner_task_claim_preflight_and_long_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        runner = await _bind_runner(
            client,
            "owner-token",
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        auth = runner["auth"]

        unauth = await client.post(
            "/runners/tasks/claim", json={"availableRuntimes": ["codex"]}
        )
        assert unauth.status_code == 401
        assert unauth.headers.get("www-authenticate") == 'Bearer realm="AgentFlow Runner"'

        empty = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": []},
        )
        assert empty.status_code == 400
        assert empty.json() == {"error": "availableRuntimes 不能为空"}

        no_work = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["codex"], "noWait": True},
        )
        assert no_work.status_code == 204
        assert no_work.content == b""

        preflight_empty = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["codex"], "preflight": True, "noWait": True},
        )
        assert preflight_empty.status_code == 204

        created_task = await client.post(
            "/api/runners/tasks",
            json={"provider": "codex", "prompt": "run me"},
        )
        assert created_task.status_code == 201, created_task.text
        task_id = created_task.json()["id"]

        preflight_hit = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["codex"], "preflight": True, "noWait": True},
        )
        assert preflight_hit.status_code == 200, preflight_hit.text
        assert preflight_hit.json() == {"taskAvailable": True}

        claimed = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["codex"], "noWait": True},
        )
        assert claimed.status_code == 200, claimed.text
        bucket = claimed.json()
        assert bucket["task"]["id"] == task_id
        assert bucket["task"]["status"] == "leased"
        assert bucket["task"]["leaseOwner"] == runner["runnerId"]
        assert bucket["task"]["attempt"] == 1

        # Long poll wakes when a task is created by another request.
        monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "2s")
        monkeypatch.setenv("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "100ms")
        pending = asyncio.create_task(
            client.post(
                "/runners/tasks/claim",
                headers=auth,
                json={"availableRuntimes": ["codex"]},
            )
        )
        await asyncio.sleep(0.1)
        created_late = await client.post(
            "/api/runners/tasks",
            json={"provider": "codex", "prompt": "late task"},
        )
        assert created_late.status_code == 201
        late_response = await pending
        assert late_response.status_code == 200, late_response.text
        assert late_response.json()["task"]["prompt"] == "late task"

        # A short long poll returns 204 when no task arrives.
        monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "150ms")
        monkeypatch.setenv("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "50ms")
        timed_out = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["codex"]},
        )
        assert timed_out.status_code == 204


async def test_runner_task_lifecycle_events_and_control() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        runner_a = await _bind_runner(
            client,
            "owner-token",
            name="runner-a",
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        runner_b = await _bind_runner(
            client,
            "member-token",
            name="runner-b",
            runtimes=[{"provider": "codex", "status": "online"}],
        )

        created = await client.post(
            "/api/runners/tasks",
            json={
                "provider": "codex",
                "prompt": "targeted",
                "runnerId": runner_a["runnerId"],
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]

        invisible = await client.get(
            f"/api/runners/tasks/{task_id}", headers=runner_b["auth"]
        )
        assert invisible.status_code == 404
        assert invisible.content == b""
        visible = await client.get(
            f"/api/runners/tasks/{task_id}", headers=runner_a["auth"]
        )
        assert visible.status_code == 200
        assert visible.json()["id"] == task_id

        b_claim = await client.post(
            "/runners/tasks/claim",
            headers=runner_b["auth"],
            json={"availableRuntimes": ["codex"], "noWait": True},
        )
        assert b_claim.status_code == 204

        claimed = await client.post(
            "/runners/tasks/claim",
            headers=runner_a["auth"],
            json={"availableRuntimes": ["codex"], "noWait": True},
        )
        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["task"]["id"] == task_id

        after_lease_b = await client.get(
            f"/api/runners/tasks/{task_id}", headers=runner_b["auth"]
        )
        assert after_lease_b.status_code == 404

        start_foreign = await client.post(
            f"/runners/tasks/{task_id}/start", headers=runner_b["auth"]
        )
        assert start_foreign.status_code == 409
        assert start_foreign.json() == {"error": "task lease lost"}
        started = await client.post(
            f"/runners/tasks/{task_id}/start", headers=runner_a["auth"]
        )
        assert started.status_code == 200
        assert started.json() == {"ok": True}

        renew_foreign = await client.post(
            f"/runners/tasks/{task_id}/lease/renew", headers=runner_b["auth"]
        )
        assert renew_foreign.status_code == 409
        renewed = await client.post(
            f"/runners/tasks/{task_id}/lease/renew", headers=runner_a["auth"]
        )
        assert renewed.status_code == 200, renewed.text
        assert list(renewed.json()) == sorted(renewed.json())
        assert renewed.json()["desiredState"] == ""
        assert "leaseUntil" in renewed.json()

        empty_events = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=runner_a["auth"],
            json={"events": []},
        )
        assert empty_events.status_code == 200
        assert empty_events.json() == {"accepted": 0}

        too_many = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=runner_a["auth"],
            json={"events": [{"seq": n} for n in range(1, 502)]},
        )
        assert too_many.status_code == 400
        assert too_many.json() == {"error": "单批事件数量不能超过 500"}

        foreign_events = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=runner_b["auth"],
            json={"events": [{"seq": 1, "data": "x"}]},
        )
        assert foreign_events.status_code == 409
        assert foreign_events.json() == {"error": "task lease lost"}

        ingested = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=runner_a["auth"],
            json={"events": [{"seq": 1, "data": "one"}, {"seq": 2, "data": "two", "type": "stderr"}]},
        )
        assert ingested.status_code == 200, ingested.text
        assert ingested.json() == {"accepted": 2}
        duplicate = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=runner_a["auth"],
            json={"events": [{"seq": 1, "data": "one"}]},
        )
        assert duplicate.json() == {"accepted": 0}

        events_out = await client.get(
            f"/api/runners/tasks/{task_id}/events", headers=runner_a["auth"]
        )
        assert events_out.status_code == 200
        stored = events_out.json()
        assert [item["seq"] for item in stored] == [1, 2]
        assert stored[0]["type"] == "stdout"
        assert stored[1]["type"] == "stderr"
        assert all(item.get("ts") for item in stored)
        events_out_foreign = await client.get(
            f"/api/runners/tasks/{task_id}/events", headers=runner_b["auth"]
        )
        assert events_out_foreign.status_code == 404

        control = await client.get(
            f"/runners/tasks/{task_id}/control", headers=runner_a["auth"]
        )
        assert control.status_code == 200, control.text
        assert list(control.json()) == sorted(control.json())
        assert control.json()["desiredState"] == ""
        assert control.json()["leaseOwner"] == runner_a["runnerId"]
        assert control.json()["status"] == "running"
        control_foreign = await client.get(
            f"/runners/tasks/{task_id}/control", headers=runner_b["auth"]
        )
        assert control_foreign.status_code == 409

        complete_foreign = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=runner_b["auth"],
            json={"result": "nope"},
        )
        assert complete_foreign.status_code == 409
        completed = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=runner_a["auth"],
            json={"status": "failed", "exitCode": 2, "error": "boom", "result": "r"},
        )
        assert completed.status_code == 200, completed.text
        assert completed.json() == {"ok": True}

        final_task = await client.get(
            f"/api/runners/tasks/{task_id}", headers=runner_a["auth"]
        )
        assert final_task.status_code == 200
        final = final_task.json()
        assert final["status"] == "failed"
        assert final["exitCode"] == 2
        assert final["error"] == "boom"
        assert final["result"] == "r"

        again = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=runner_a["auth"],
            json={"result": "again"},
        )
        assert again.status_code == 409
        events_after = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=runner_a["auth"],
            json={"events": [{"seq": 3, "data": "late"}]},
        )
        assert events_after.status_code == 409


async def test_runner_task_complete_output_validation() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        runner = await _bind_runner(
            client,
            "owner-token",
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        created = await client.post(
            "/api/runners/tasks", json={"provider": "codex", "prompt": "p"}
        )
        task_id = created.json()["id"]
        claimed = await client.post(
            "/runners/tasks/claim",
            headers=runner["auth"],
            json={"availableRuntimes": ["codex"], "noWait": True},
        )
        assert claimed.status_code == 200

        many_artifacts = {f"a{n}": "x" for n in range(65)}
        resp = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=runner["auth"],
            json={"artifacts": many_artifacts},
        )
        assert resp.status_code == 400
        assert resp.json() == {"error": "单次最多上报 64 个产物文件"}

        resp = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=runner["auth"],
            json={"artifacts": {"big": "x" * ((1 << 20) + 1)}},
        )
        assert resp.status_code == 400
        assert resp.json() == {"error": "产物 big 超过 1MB 上传限制"}

        cases: list[tuple[dict[str, Any], str]] = [
            ({"recoveryState": "bogus"}, "未知的节点恢复状态"),
            (
                {"files": {"../escape": "x"}},
                f"产物路径 {gh.go_quote('../escape')} 不合法",
            ),
            (
                {"patches": {"../repo": "x"}},
                f"仓库目录 {gh.go_quote('../repo')} 不合法",
            ),
            (
                {"patches": {f"repo{n}": "x" for n in range(65)}},
                "单次最多上报 64 个仓库的变更清单",
            ),
            (
                {"recovered": ["a"] * 65},
                "单次最多上报 64 条收回记录",
            ),
            (
                {"fileErrors": {"a.txt": "m" * 2049}},
                "无效的产物错误报告",
            ),
            (
                {"tooLarge": ["../escape"]},
                f"产物路径 {gh.go_quote('../escape')} 不合法",
            ),
        ]
        for outputs, message in cases:
            resp = await client.post(
                f"/runners/tasks/{task_id}/complete",
                headers=runner["auth"],
                json={"outputs": outputs},
            )
            assert resp.status_code == 400, outputs
            assert resp.json() == {"error": message}, outputs

        ok = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=runner["auth"],
            json={"outputs": {"recoveryState": "none"}},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json() == {"ok": True}

        outputs = models.RunnerTaskOutputs(
            files={"big.txt": "x" * ((1 << 20) + 1)}
        )
        assert (
            runners.validateRunnerTaskOutputs(outputs)
            == "旧版行内产物 big.txt 超过 1 MiB 上传限制"
        )
        assert runners.validateRunnerTaskOutputs(None) == ""


async def test_runner_task_claim_rejects_unusable_sandbox_and_resolves_driver() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        runner = await _bind_runner(
            client,
            "owner-token",
            runtimes=[{"provider": "codex", "status": "online"}],
        )
        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-priv",
                provider="codex",
                prompt="p",
                status="queued",
                sandbox=models.RunnerSandboxSpec(
                    profile=models.SandboxProfile(privileged=True, driver="docker")
                ),
            )
        )
        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-limits",
                provider="codex",
                prompt="p",
                status="queued",
                sandbox=models.RunnerSandboxSpec(
                    profile=models.SandboxProfile(
                        driver="docker", cpu_millicores=100, memory_mib=128
                    )
                ),
            )
        )
        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-native",
                provider="codex",
                prompt="p",
                status="queued",
                sandbox=models.RunnerSandboxSpec(
                    profile=models.SandboxProfile(driver="native")
                ),
            )
        )

        rejected_claim = await client.post(
            "/runners/tasks/claim",
            headers=runner["auth"],
            json={"availableRuntimes": ["codex"], "noWait": True},
        )
        # rt-priv and rt-limits are rejected and completed while the loop keeps
        # going to lease the next usable task (rt-native).
        assert rejected_claim.status_code == 200, rejected_claim.text
        leased = rejected_claim.json()["task"]
        assert leased["id"] == "rt-native"
        assert leased["sandbox"]["profile"]["driver"] == "bwrap"
        priv = await store.runners.runner_task("rt-priv")
        limits = await store.runners.runner_task("rt-limits")
        assert priv is not None and priv.status == "failed"
        assert priv.error == constants.RunnerPrivilegedSandboxUpgradeMessage
        assert limits is not None and limits.status == "failed"
        assert limits.error == constants.RunnerDockerSandboxLimitsUpgradeMessage

        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-native-2",
                provider="codex",
                prompt="p",
                status="queued",
                sandbox=models.RunnerSandboxSpec(
                    profile=models.SandboxProfile(driver="native")
                ),
            )
        )
        headers = dict(runner["auth"])
        headers[constants.RunnerPrivilegedSandboxHeader] = "1"
        second_claim = await client.post(
            "/runners/tasks/claim",
            headers=headers,
            json={
                "availableRuntimes": ["codex"],
                "noWait": True,
                "supportsDockerSandboxLimits": True,
            },
        )
        assert second_claim.status_code == 200, second_claim.text
        second_task = second_claim.json()["task"]
        assert second_task["id"] == "rt-native-2"
        assert second_task["sandbox"]["profile"]["driver"] == "bwrap"

        resolved = runners.resolveRunnerTaskSandbox(
            models.RunnerTask(
                sandbox=models.RunnerSandboxSpec(
                    profile=models.SandboxProfile(driver="native")
                )
            ),
            "darwin",
        )
        assert resolved.sandbox.profile.driver == "seatbelt"


class FakePreviewService:
    def __init__(self, max_compressed: int = 8) -> None:
        self.max_compressed = max_compressed
        self.calls: list[tuple[str, str, str, bytes]] = []

    def config(self) -> Any:
        return SimpleNamespace(max_compressed=self.max_compressed)

    async def accept_upload(
        self, preview_id: str, runner_id: str, token: str, body: bytes, ctx: Any = None
    ) -> None:
        self.calls.append((preview_id, runner_id, token, bytes(body)))
        if len(body) > self.max_compressed:
            raise ValueError("preview archive too large")


async def test_runner_preview_content_upload_and_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    service = FakePreviewService(max_compressed=8)
    engine = SimpleNamespace(Preview=lambda: service)
    async with _env(engine=engine) as (_store, _server, client):
        runner = await _register_with_bootstrap(client)
        auth = runner["auth"]

        missing_token = await client.put(
            "/runners/previews/pv-1/content", headers=auth, content=b"abc"
        )
        assert missing_token.status_code == 401
        assert missing_token.json() == {"error": "preview upload token required"}

        uploaded = await client.put(
            "/runners/previews/pv-1/content",
            headers={**auth, "X-Preview-Upload-Token": "upload-token"},
            content=b"abc",
        )
        assert uploaded.status_code == 200, uploaded.text
        assert uploaded.json() == {"ok": True}
        assert service.calls == [
            ("pv-1", runner["runnerId"], "upload-token", b"abc")
        ]

        oversize_service = await client.put(
            "/runners/previews/pv-1/content",
            headers={**auth, "X-Preview-Upload-Token": "upload-token"},
            content=b"123456789",
        )
        assert oversize_service.status_code == 400
        assert oversize_service.json() == {"error": "preview archive too large"}

        way_too_large = await client.put(
            "/runners/previews/pv-1/content",
            headers={**auth, "X-Preview-Upload-Token": "upload-token"},
            content=b"x" * 20,
        )
        assert way_too_large.status_code == 400
        assert way_too_large.json() == {"error": gh.BODY_TOO_LARGE_MESSAGE}

        complete = await client.post(
            "/runners/previews/pv-1/complete", headers=auth, content=b"ignored"
        )
        assert complete.status_code == 200
        assert complete.json() == {"ok": True}

        complete_unauth = await client.post(
            "/runners/previews/pv-1/complete", content=b"ignored"
        )
        assert complete_unauth.status_code == 401

        unauth_content = await client.put(
            "/runners/previews/pv-1/content",
            headers={"X-Preview-Upload-Token": "upload-token"},
            content=b"abc",
        )
        assert unauth_content.status_code == 401


async def test_runner_preview_disabled_and_disconnect_deregister(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    async with _env() as (store, _server, client):
        runner = await _register_with_bootstrap(client)
        auth = runner["auth"]

        disabled = await client.put(
            "/runners/previews/pv-1/content",
            headers={**auth, "X-Preview-Upload-Token": "upload-token"},
            content=b"abc",
        )
        assert disabled.status_code == 404
        assert disabled.json() == {"error": "preview is not enabled"}

        disconnected = await client.post(
            "/api/runners/disconnect", headers=auth
        )
        assert disconnected.status_code == 200
        assert disconnected.json() == {"ok": True}
        stored = await store.runners.runner(runner["runnerId"])
        assert stored is not None and stored.status == "offline"

        deregistered = await client.post(
            "/runners/deregister", headers=auth
        )
        assert deregistered.status_code == 200
        assert deregistered.json() == {"ok": True}
        assert await store.runners.runner(runner["runnerId"]) is None
        stale = await client.post(
            "/runners/heartbeat", headers=auth, json={"status": "online"}
        )
        assert stale.status_code == 401


class FakeSubscriptionEngine:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.cancelled = 0

    async def subscribe(self, run_id: str) -> tuple[asyncio.Queue[Any], Any]:
        if run_id == "missing":
            raise ValueError("run not found")

        def cancel() -> None:
            self.cancelled += 1

        return self.queue, cancel


def _sample_run(revision: int) -> models.Run:
    return models.Run(
        id="run-1",
        workflow_id="wf-1",
        status="running",
        revision=revision,
        telemetry=[
            models.TelemetryEvent(sequence=1, name="a", message="m1"),
            models.TelemetryEvent(sequence=2, name="b", message="m2"),
        ],
        logs=[models.LogRecord(sequence=1, body="hello")],
        telemetry_sequence=2,
        log_sequence=1,
    )


async def test_stream_run_sse_frames_and_not_found() -> None:
    engine = FakeSubscriptionEngine()
    async with _env(engine=engine, with_stream=True) as (_store, _server, client):
        missing = await client.get("/api/runs/missing/stream")
        assert missing.status_code == 404
        assert missing.json() == {"error": "run not found"}

        engine.queue.put_nowait(_sample_run(2))
        engine.queue.put_nowait(None)
        response = await client.get("/api/runs/run-1/stream?after=1&logsAfter=0")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache, no-transform"
        assert response.headers["x-accel-buffering"] == "no"
        text = response.text
        assert text.startswith("id: 2\nevent: run\ndata: ")
        assert text.endswith("\n\n")
        data_line = text.split("data: ", 1)[1].strip()
        payload = json.loads(data_line)
        assert list(payload) == ["logDelta", "run", "telemetryDelta"]
        assert payload["run"]["id"] == "run-1"
        assert [item["sequence"] for item in payload["telemetryDelta"]] == [2]
        assert len(payload["logDelta"]) == 1
        assert payload["logDelta"][0]["body"] == "hello"
        assert payload["logDelta"][0]["specVersion"] == ""
        assert engine.cancelled == 1


async def test_stream_run_heartbeat_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream, "_SSE_PING_SECONDS", 0.02)
    engine = FakeSubscriptionEngine()
    async with _env(engine=engine, with_stream=True) as (_store, _server, client):
        pending = asyncio.create_task(client.get("/api/runs/run-1/stream"))
        await asyncio.sleep(0.08)
        engine.queue.put_nowait(None)
        response = await pending
        assert response.status_code == 200
        assert ": heartbeat\n\n" in response.text
        assert engine.cancelled == 1


async def test_stream_chat_clarify_validation_and_cancel() -> None:
    async with _env() as (store, _server, client):
        await _seed_project(store, "p1", 101)

        invalid_body = await client.post(
            "/api/chat-clarify", content=b"{bad", headers={"Content-Type": "application/json"}
        )
        assert invalid_body.status_code == 400

        missing_project = await client.post("/api/chat-clarify", json={})
        assert missing_project.status_code == 400
        assert missing_project.json() == {"error": "projectId is required"}

        unknown_project = await client.post(
            "/api/chat-clarify", json={"projectId": "missing"}
        )
        assert unknown_project.status_code == 400
        assert unknown_project.json() == {"error": "project not found"}

        attach_missing = await client.get("/api/chat-clarify")
        assert attach_missing.status_code == 400
        assert attach_missing.json() == {"error": "jobId is required"}

        attach_unknown = await client.get("/api/chat-clarify?jobId=composer-missing")
        assert attach_unknown.status_code == 404
        assert attach_unknown.json() == {"error": "没有正在进行的分析"}

        cancel_one = await client.post(
            "/api/chat-clarify/cancel", json={"jobId": "composer-missing"}
        )
        assert cancel_one.status_code == 200
        assert cancel_one.json() == {"cancelled": False}

        cancel_all = await client.post("/api/chat-clarify/cancel", json={})
        assert cancel_all.status_code == 200
        assert cancel_all.json() == {"cancelled": True}
        assert clarify_jobs.composer_job_key("composer-abc") == "composer:composer-abc"


async def test_dispatch_helpers_roundtrip() -> None:
    assert (
        dispatch.strip_url_credentials("https://user:pass@example.com/acme/repo.git")
        == "https://example.com/acme/repo.git"
    )
    description, clarification = dispatch.split_clarification_description(
        "需求描述\n\n## 慧核 澄清结论\n\n验收标准"
    )
    assert description == "需求描述"
    assert clarification == "验收标准"
    description, clarification = dispatch.split_clarification_description(
        "需求描述\n\n## HHCortex clarification conclusion\n\n旧版结论"
    )
    assert description == "需求描述"
    assert clarification == "旧版结论"
    assert dispatch.task_status_from_run("succeeded") == "completed"
    assert dispatch.task_status_from_run("waiting") == "running"
    assert dispatch.task_status_from_run("unknown") == ""
    assert dispatch.normalize_issue_base_branch(" feature/x ") == "feature/x"
    with pytest.raises(ValueError, match="工作分支名称无效"):
        dispatch.normalize_issue_base_branch("bad branch")
    repository = SimpleNamespace(default_branch="master", integrate_branch="develop")
    assert dispatch.issue_shared_branch("main", repository) is True
    assert dispatch.issue_shared_branch("feature/x", repository) is False


async def test_runners_and_stream_route_registration_and_shared_handlers() -> None:
    store = await open_test()
    try:
        server = new_server(store=store, docker_ready=False)
        domain_registry.register_all_routes(server)
        assert server._route_registration_errors == []
        assert server.runners is server.handlers["runners"]
        assert server.stream is server.handlers["stream"]
        assert server.stream.jobs is server.handlers["clarify_hub"]
        assert isinstance(server.stream.jobs, clarify_jobs.ClarifyHub)
        assert server.handlers["runners"] is runners.runners_handler(server)
        assert server.handlers["stream"] is stream.stream_handler(server)
        assert server.runners.runner_controls is server.runner_controls
        templates = {route.template for route in server._routes}
        for template in (
            "/api/runners",
            "/api/runners/tasks/claim",
            "/runners/connect",
            "/runners/preview/connect",
            "/runners/tasks/:id/control",
            "/runners/previews/:previewId/content",
            "/api/runs/:id/stream",
            "/api/chat-clarify",
        ):
            assert template in templates, template
    finally:
        await store.close()


async def test_runner_env_duration_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert runners.runnerLongPollTimeout() == runners.runnerLongPollDefault
    assert runners.runnerDBPollInterval() == runners.runnerDBPollDefault
    monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "45s")
    monkeypatch.setenv("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "500ms")
    assert runners.runnerLongPollTimeout() == 45.0
    assert runners.runnerDBPollInterval() == 0.5
    for invalid in ("0s", "10m", "garbage", "-5s"):
        monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", invalid)
        assert runners.runnerLongPollTimeout() == runners.runnerLongPollDefault
    monkeypatch.setenv("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "31s")
    assert runners.runnerDBPollInterval() == runners.runnerDBPollDefault
    ident = runners.random_id()
    assert len(ident) == 16
    plain, digest = runners.new_runner_session_token()
    assert plain.startswith("afr_")
    assert len(digest) == 64
    assert runners.constantTimeEqual("same", "same") is True
    assert runners.constantTimeEqual("same", "diff") is False
