"""MCP market catalog, custom MCP edit and default-install tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from hhcortex.domain import models
from hhcortex.httpapi import create_app, mcp, mcp_market, new_server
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


async def _assert_no_default_tracker_mcps(store: Any, project_id: str) -> None:
    for server in await store.catalog.mcp_servers():
        if server.project_id == project_id and server.market_id in ("61", "70"):
            raise AssertionError(f"public startup installed an enterprise MCP: {server!r}")


def test_mcp_install_id_separates_scope_and_owner() -> None:
    project = mcp_market.mcp_install_id("wiki", "project", "platform")
    personal = mcp_market.mcp_install_id("wiki", "personal", "2")
    assert project != personal
    assert project == "mcp-wiki-project-platform"
    assert personal == "mcp-wiki-personal-2"


def test_mcp_install_id_bounds_long_names_and_owners() -> None:
    name = "custom-name-" * 10
    owner = "project-" * 10
    one = mcp_market.mcp_install_id(name, "project", owner)
    assert len(one) == 64
    assert one == mcp_market.mcp_install_id(name, "project", owner)
    assert one != mcp_market.mcp_install_id(name, "project", owner + "other")
    assert one != mcp_market.mcp_install_id(name, "personal", owner)


def test_mcp_market_catalog_contains_only_public_services() -> None:
    assert len(mcp_market.mcp_market_items()) == 1
    item = mcp_market.market_item("github")
    assert item is not None
    assert item.url == "https://api.githubcopilot.com/mcp/"
    assert item.auth_type == "github-token"
    assert mcp_market.market_item("58") is None


async def test_mcp_market_search() -> None:
    async with _store() as store:
        server = new_server(store=store, engine=None, docker_ready=False)
        mcp_market.register_routes(server)
        async with _client(server) as client:
            response = await client.get("/api/mcp-market", params={"q": "github"})
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["source"] == "hhcortex-public"
            assert payload["total"] == len(mcp_market.mcp_market_items())
            assert len(payload["items"]) > 0
            assert any(item["id"] == "github" for item in payload["items"])

            all_response = await client.get("/api/mcp-market")
            assert all_response.status_code == 200, all_response.text
            all_payload = all_response.json()
            assert len(all_payload["items"]) == len(mcp_market.mcp_market_items())


async def test_mcp_market_install_alias_stores_canonical_id() -> None:
    async with _store() as store:
        await store.projects.put_project(models.Project(id="platform", name="Platform"))
        server = new_server(store=store, engine=None, docker_ready=False)
        mcp_market.register_routes(server)
        async with _client(server) as client:
            created = await client.post(
                "/api/mcp-market/install",
                json={"marketId": "github", "scope": "project", "projectId": "platform"},
            )
            assert created.status_code == 201, created.text
            saved = created.json()
            assert saved["marketId"] == "github"
            assert saved["name"] == "GitHub"

            conflict = await client.post(
                "/api/mcp-market/install",
                json={"marketId": "github", "scope": "project", "projectId": "platform"},
            )
            assert conflict.status_code == 409, conflict.text


async def test_ensure_default_project_mcps_is_idempotent() -> None:
    async with _store() as store:
        await store.projects.put_project(models.Project(id="onboard", name="Onboard"))
        err = await mcp_market.ensure_default_project_mcps(store, "onboard")
        assert err is None
        await _assert_no_default_tracker_mcps(store, "onboard")
        before = len(await store.catalog.mcp_servers())
        err = await mcp_market.ensure_default_project_mcps(store, "onboard")
        assert err is None
        assert len(await store.catalog.mcp_servers()) == before


async def test_new_backfills_default_mcps_on_existing_projects() -> None:
    async with _store() as store:
        await store.projects.put_project(models.Project(id="legacy", name="Legacy"))
        server = new_server(store=store, engine=None, docker_ready=False)
        assert server is not None
        err = await mcp_market.ensure_default_mcps_for_all_projects(store)
        assert err is None
        await _assert_no_default_tracker_mcps(store, "legacy")
        await _assert_no_default_tracker_mcps(store, "platform")


async def test_market_mcp_rejects_personal_scope() -> None:
    async with _store() as store:
        server = new_server(store=store, engine=None, docker_ready=False)
        mcp_market.register_routes(server)
        async with _client(server) as client:
            response = await client.post(
                "/api/mcp-market/install",
                json={"marketId": "github", "scope": "personal"},
            )
            assert response.status_code == 400, response.text


def test_visible_mcp_servers_for_user_hides_other_personal_items() -> None:
    items = [
        models.MCPServerDefinition(id="project", scope="project", project_id="p1"),
        models.MCPServerDefinition(id="mine", scope="personal", owner_user_id=2),
        models.MCPServerDefinition(id="other", scope="personal", owner_user_id=3),
    ]
    visible = mcp_market.visible_mcp_servers_for_user(items, 2, None)
    assert [item.id for item in visible] == ["project", "mine"]


async def test_update_custom_mcp_keeps_scope_and_clears_icon() -> None:
    async with _store() as store:
        original = models.MCPServerDefinition(
            id="custom",
            name="Old",
            scope="project",
            project_id="gslb",
            icon_url="https://broken.example/icon.svg",
            transport="http",
            url="https://old.example/mcp",
        )
        await store.catalog.put_mcp_server(original)
        server = new_server(store=store, engine=None, docker_ready=False)
        mcp.register_routes(server)
        async with _client(server) as client:
            response = await client.put(
                "/api/mcp-servers",
                json={
                    "id": "custom",
                    "name": "New",
                    "scope": "personal",
                    "ownerUserId": 99,
                    "projectId": "other",
                    "iconUrl": "https://bad.example/icon.svg",
                    "transport": "http",
                    "url": "https://new.example/mcp",
                },
            )
            assert response.status_code == 200, response.text
            saved = response.json()
            assert saved["name"] == "New"
            assert saved["scope"] == "project"
            assert saved["projectId"] == "gslb"
            assert saved.get("ownerUserId", 0) == 0
            assert saved.get("iconUrl", "") == ""


async def test_update_market_mcp_is_rejected() -> None:
    async with _store() as store:
        await store.catalog.put_mcp_server(
            models.MCPServerDefinition(
                id="market",
                name="Market",
                market_id="gongfeng",
                scope="project",
                project_id="platform",
                transport="http",
                url="https://example.com/mcp",
            )
        )
        server = new_server(store=store, engine=None, docker_ready=False)
        mcp.register_routes(server)
        async with _client(server) as client:
            response = await client.put(
                "/api/mcp-servers",
                json={
                    "id": "market",
                    "name": "Changed",
                    "transport": "http",
                    "url": "https://changed.example/mcp",
                },
            )
            assert response.status_code == 400, response.text


def test_mcp_market_icons_are_local_and_embedded() -> None:
    static_root = Path(__file__).resolve().parents[1] / "web"
    with_icon = 0
    for item in mcp_market.mcp_market_items():
        if item.icon_url.strip() == "":
            continue
        with_icon += 1
        assert item.icon_url.startswith("/mcp-icons/"), item.icon_url
        name = item.icon_url[len("/mcp-icons/") :]
        icon_path = static_root / "mcp-icons" / name
        assert icon_path.is_file(), str(icon_path)
    assert with_icon >= 1


async def test_mcp_market_install_carries_credential_kind() -> None:
    async with _store() as store:
        await store.projects.put_project(models.Project(id="platform", name="Platform"))
        catalog = mcp_market._catalog()
        original = list(catalog["items"])
        catalog["items"] = [
            *original,
            mcp_market.MCPMarketItem(
                {
                    "id": "corp-gateway",
                    "name": "Corp Gateway",
                    "url": "https://gateway.internal/mcp",
                    "transport": "http",
                    "authType": "credential",
                    "credentialKind": "corp-gateway",
                    "official": True,
                }
            ),
        ]
        try:
            server_def, created, err = await mcp_market.install_market_mcp(
                store, "corp-gateway", "platform"
            )
        finally:
            catalog["items"] = original
        assert err is None
        assert created is True
        assert server_def is not None
        assert server_def.auth_type == "credential"
        assert server_def.credential_kind == "corp-gateway"
        assert server_def.transport == "http"
