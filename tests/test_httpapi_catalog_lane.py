"""HTTP API tests for the catalog lane's companion domains.

Covers rooms/spaces, schedule, SkillHub, MCP, notifications and the gate MCP
binary distribution endpoints.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from hhcortex.domain import models
from hhcortex.httpapi import (
    create_app,
    gate_mcp_binary,
    mcp,
    mcp_files,
    mcp_market,
    mcp_probe,
    new_server,
    notifications,
    rooms,
    schedule,
    skillhub_market,
    spaces,
)
from hhcortex.repo import open_test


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


async def _seed_project(store: Any, project_id: str = "p1") -> Any:
    await store.projects.put_project(
        models.Project(id=project_id, name="Project One", owner_id=1, members=[])
    )
    stored = await store.projects.project(project_id)
    return stored


def _register_all(server: Any) -> None:
    for module in (
        rooms,
        spaces,
        schedule,
        skillhub_market,
        mcp,
        mcp_files,
        mcp_market,
        mcp_probe,
        notifications,
    ):
        module.register_routes(server)


async def test_catalog_lane_rooms_crud_and_validation():
    async with _store() as store:
        await _seed_project(store)
        server = new_server(store=store, docker_ready=False)
        rooms.register_routes(server)
        async with _client(server) as client:
            missing_project = await client.get("/api/rooms?projectId=p1")
            assert missing_project.status_code == 200
            assert missing_project.json() == []

            no_project = await client.get("/api/rooms")
            assert no_project.status_code == 400
            assert no_project.json() == {"error": "projectId is required"}

            unknown_project = await client.get("/api/rooms?projectId=nope")
            assert unknown_project.status_code == 404
            assert unknown_project.json() == {"error": "project not found"}

            missing_room = await client.get("/api/rooms/missing")
            assert missing_room.status_code == 404
            assert missing_room.json() == {"error": "room not found"}

            bad_create = await client.post("/api/rooms", json={"projectId": "p1"})
            assert bad_create.status_code == 400
            assert bad_create.json() == {"error": "projectId and name are required"}

            created = await client.post(
                "/api/rooms", json={"projectId": "p1", "name": "Room A"}
            )
            assert created.status_code == 201, created.text
            room = created.json()
            assert room["projectId"] == "p1"
            assert room["name"] == "Room A"
            assert room["id"]

            listed = await client.get("/api/rooms?projectId=p1")
            assert [item["id"] for item in listed.json()] == [room["id"]]

            patched = await client.patch(
                f"/api/rooms/{room['id']}", json={"name": "Room B"}
            )
            assert patched.status_code == 200, patched.text
            assert patched.json()["name"] == "Room B"

            blank_name = await client.patch(
                f"/api/rooms/{room['id']}", json={"name": " "}
            )
            assert blank_name.status_code == 400


async def test_catalog_lane_spaces_surface_and_errors():
    async with _store() as store:
        await _seed_project(store)
        server = new_server(store=store, docker_ready=False)
        rooms.register_routes(server)
        spaces.register_routes(server)
        async with _client(server) as client:
            created = await client.post(
                "/api/rooms", json={"projectId": "p1", "name": "Space Room"}
            )
            assert created.status_code == 201
            room_id = created.json()["id"]

            missing_title = await client.post("/api/spaces", json={"projectId": "p1"})
            assert missing_title.status_code == 400
            assert missing_title.json() == {"error": "请填写项目和会话标题"}

            listed = await client.get("/api/spaces?projectId=p1")
            assert listed.status_code == 200
            bodies = listed.json()
            assert any(item["id"] == room_id for item in bodies)
            entry = next(item for item in bodies if item["id"] == room_id)
            assert entry["title"] == "Space Room"
            assert entry["projectId"] == "p1"

            missing = await client.get("/api/spaces/missing")
            assert missing.status_code == 404
            assert missing.json() == {"error": "会话不存在"}

            for suffix in ("artifacts", "lanes", "usage"):
                resp = await client.get(f"/api/spaces/missing/{suffix}")
                assert resp.status_code == 404, suffix
                assert resp.json() == {"error": "会话不存在"}

            messages = await client.get(f"/api/spaces/{room_id}/messages")
            assert messages.status_code == 200
            assert isinstance(messages.json(), list)


async def test_catalog_lane_schedule_surface():
    async with _store() as store:
        await _seed_project(store)
        server = new_server(store=store, docker_ready=False)
        schedule.register_routes(server)
        async with _client(server) as client:
            jobs = await client.get("/api/schedule-jobs?projectId=p1")
            assert jobs.status_code == 200
            assert jobs.json() == []

            bad_cron = await client.get("/api/schedule-jobs/cron-preview?cron=bad")
            assert bad_cron.status_code == 400
            assert bad_cron.json() == {
                "error": "cron 需为 5 段（分 时 日 月 周），例如 0 * * * *"
            }

            preview = await client.get(
                "/api/schedule-jobs/cron-preview?cron=0+*+*+*+*"
            )
            assert preview.status_code == 200, preview.text
            payload = preview.json()
            assert len(payload["next"]) == 3
            assert payload["timezone"] == "Asia/Shanghai"

            missing_job = await client.get(
                "/api/schedule-jobs/missing/publish-preview"
            )
            assert missing_job.status_code == 404
            assert missing_job.json() == {"error": "定时任务不存在"}

            executions = await client.get("/api/schedule-job-executions?projectId=p1")
            assert executions.status_code == 200
            assert executions.json() == []

            shared = await client.get("/api/shared-schedule-tasks")
            assert shared.status_code == 200
            assert shared.json() == []

            incomplete = await client.post("/api/schedule-jobs", json={"projectId": "p1"})
            assert incomplete.status_code == 400
            assert incomplete.json() == {"error": "触发任务必须选择默认 LOOP"}


async def test_catalog_lane_mcp_and_market_surface():
    async with _store() as store:
        await _seed_project(store)
        server = new_server(store=store, docker_ready=False)
        mcp.register_routes(server)
        mcp_files.register_routes(server)
        mcp_market.register_routes(server)
        mcp_probe.register_routes(server)
        async with _client(server) as client:
            servers = await client.get("/api/mcp-servers")
            assert servers.status_code == 200
            ids = [item["id"] for item in servers.json()]
            assert "github" in ids

            market = await client.get("/api/mcp-market")
            assert market.status_code == 200
            body = market.json()
            assert body["total"] >= 1
            assert any(item["id"] == "github" for item in body["items"])

            invalid_import = await client.post(
                "/api/mcp-servers/import", json={"id": ""}
            )
            assert invalid_import.status_code == 400
            assert (
                invalid_import.json()["error"]
                == "JSON 不是 MCP 对象、数组或 mcpServers 映射"
            )

            missing_delete = await client.delete("/api/mcp-servers?id=missing")
            assert missing_delete.status_code == 404
            assert missing_delete.json() == {"error": "MCP 不存在"}

            bad_scope = await client.post(
                "/api/mcp-market/install",
                json={"marketId": "github", "scope": "personal"},
            )
            assert bad_scope.status_code == 400
            assert (
                bad_scope.json()["error"]
                == "市场 MCP 只能添加到项目；个人范围请添加自定义 MCP"
            )

            missing_item = await client.post(
                "/api/mcp-market/install",
                json={"marketId": "nope", "scope": "project", "projectId": "p1"},
            )
            assert missing_item.status_code == 404
            assert missing_item.json() == {"error": "MCP 市场条目不存在"}

            custom_missing_id = await client.post(
                "/api/mcp-servers/custom",
                json={"scope": "project", "projectId": "p1"},
            )
            assert custom_missing_id.status_code == 400
            assert custom_missing_id.json() == {"error": "自定义 MCP 需要标识"}

            probe_anonymous = await client.post("/api/mcp-servers/missing/probe")
            assert probe_anonymous.status_code == 401
            assert probe_anonymous.json() == {"error": "请先登录后测试 MCP"}

            missing_files = await client.post(
                "/api/mcp-servers/missing/files",
                files={"files": ("a.txt", b"hi", "text/plain")},
            )
            assert missing_files.status_code == 404
            assert missing_files.json() == {"error": "MCP 不存在"}

            missing_file = await client.get("/api/mcp-servers/github/files/a.txt")
            assert missing_file.status_code == 404
            assert missing_file.json() == {"error": "file not found"}


async def test_catalog_lane_notifications_surface():
    async with _store() as store:
        await _seed_project(store)
        server = new_server(store=store, docker_ready=False)
        notifications.register_routes(server)
        async with _client(server) as client:
            missing_project = await client.get("/api/notification-bots")
            assert missing_project.status_code == 404
            assert missing_project.json() == {"error": "项目不存在"}

            bots = await client.get("/api/notification-bots?projectId=p1")
            assert bots.status_code == 200
            assert bots.json() == []

            deliveries = await client.get(
                "/api/notification-deliveries?projectId=p1"
            )
            assert deliveries.status_code == 200
            assert deliveries.json() == []

            bad_bot = await client.post(
                "/api/notification-bots", json={"projectId": "p1"}
            )
            assert bad_bot.status_code == 400
            assert (
                bad_bot.json()["error"] == "请填写有效的名称、应用标识和 Secret"
            )

            preview = await client.post(
                "/api/notification-preview", json={"projectId": "p1"}
            )
            assert preview.status_code == 400
            assert preview.json() == {"error": "请选择通知触发条件"}

            missing_tenant = await client.get(
                "/api/notification-bots/missing/tenant"
            )
            assert missing_tenant.status_code == 404
            assert missing_tenant.json() == {"error": "机器人不存在"}

            missing_test = await client.post(
                "/api/notification-bots/missing/test", json={}
            )
            assert missing_test.status_code == 404
            assert missing_test.json() == {"error": "机器人不存在"}


async def test_catalog_lane_skillhub_validation_without_network():
    async with _store() as store:
        await _seed_project(store)
        server = new_server(store=store, docker_ready=False)
        skillhub_market.register_routes(server)
        async with _client(server) as client:
            for path in (
                "/api/skillhub/skills/bad%20slug",
                "/api/skillhub/skills/bad%20slug/versions",
                "/api/skillhub/skills/bad%20slug/file",
            ):
                resp = await client.get(path)
                assert resp.status_code == 400, path
                assert resp.json() == {"error": "无效的 SkillHub 技能标识"}

            install_bad = await client.post(
                "/api/skillhub/install", json={"projectId": "p1"}
            )
            assert install_bad.status_code == 400
            assert install_bad.json() == {"error": "无效的 SkillHub 技能标识"}

            update_missing = await client.post(
                "/api/skillhub/update", json={"projectId": "p1"}
            )
            assert update_missing.status_code == 404
            assert update_missing.json() == {"error": "skill not found"}


async def test_catalog_lane_gate_mcp_binary_distribution(monkeypatch):
    async with _store() as store:
        server = new_server(store=store, docker_ready=False)
        gate_mcp_binary.register_routes(server)
        monkeypatch.setattr(gate_mcp_binary, "runner_source_root", lambda: "")
        monkeypatch.delenv("AGENTFLOW_GATE_MCP_BINARY", raising=False)
        async with _client(server) as client:
            bad_os = await client.get(
                "/runners/agentflow-gate-mcp?os=windows&arch=amd64"
            )
            assert bad_os.status_code == 400
            assert "unsupported os" in bad_os.json()["error"]

            bad_arch = await client.get(
                "/deploy/agentflow-gate-mcp?os=linux&arch=riscv"
            )
            assert bad_arch.status_code == 400
            assert "unsupported arch" in bad_arch.json()["error"]

            not_configured = await client.get(
                "/runners/agentflow-gate-mcp?os=linux&arch=amd64"
            )
            assert not_configured.status_code == 404
            assert "未配置 Gate MCP 二进制分发" in not_configured.json()["error"]