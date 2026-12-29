"""Tracker catalog and header helper tests."""

from __future__ import annotations

import pytest

from hhcortex.domain import models
from hhcortex.tracker import (
    Service,
    bearer_header,
    bind_project_owner_tracker_mcp,
    bind_project_user_tracker_mcp,
    bind_tracker_mcp,
    header_has,
    project_tracker_kind_match,
    same_mcp_host,
    tracker_display_name,
)
from tests.test_tracker_helpers import ProjectAuthFixture


def test_bind_tracker_mcp_prefers_catalog_headers_over_env_token():
    cfg = models.SyncConfig(
        gongfeng_mcpurl="https://mcp-gateway.example.com/gongfeng",
        tapdmcpurl="https://mcp-gateway.example.com/tapd/",
    )
    servers = [
        models.MCPServerDefinition(
            id="gongfeng-delivery",
            transport="http",
            url="https://mcp-gateway.example.com/gongfeng",
            headers={"Authorization": "Bearer catalog-pat"},
        )
    ]
    gf = bind_tracker_mcp("gongfeng", cfg, servers, "expired-env-token")
    assert gf.source == "catalog:gongfeng-delivery"
    assert gf.headers["Authorization"] == "Bearer catalog-pat"

    tapd = bind_tracker_mcp("tapd", cfg, servers, "expired-env-token")
    assert tapd.source == "catalog:gongfeng-delivery+tapd-url"
    assert tapd.url == cfg.tapdmcpurl
    assert tapd.headers["Authorization"] == "Bearer catalog-pat"


def test_bind_tracker_mcp_uses_dedicated_tapd_catalog():
    cfg = models.SyncConfig(tapdmcpurl="https://mcp-gateway.example.com/tapd/")
    servers = [
        models.MCPServerDefinition(
            id="gongfeng-delivery",
            transport="http",
            url="https://mcp-gateway.example.com/gongfeng",
            headers={"Authorization": "Bearer gf"},
        ),
        models.MCPServerDefinition(
            id="tapd-delivery",
            transport="http",
            url="https://mcp-gateway.example.com/tapd/",
            headers={"Authorization": "Bearer tapd"},
        ),
    ]
    got = bind_tracker_mcp("tapd", cfg, servers, "env")
    assert got.source == "catalog:tapd-delivery"
    assert got.headers["Authorization"] == "Bearer tapd"


def test_bind_tracker_mcp_falls_back_when_catalog_missing():
    cfg = models.SyncConfig(gongfeng_mcpurl="https://mcp-gateway.example.com/gongfeng")
    got = bind_tracker_mcp("gongfeng", cfg, None, "env-token")
    assert got.source == "env:AGENTFLOW_MCP_TOKEN"
    assert got.headers["Authorization"] == "Bearer env-token"
    got = bind_tracker_mcp("gongfeng", cfg, None, "")
    assert got.source == "none"
    assert got.headers.get("Authorization", "") == ""


def test_bind_project_owner_tracker_mcp_uses_only_target_project_credential():
    cfg = models.SyncConfig(gongfeng_mcpurl="https://fallback.example/gongfeng")
    servers = [
        models.MCPServerDefinition(
            id="mcp-gongfeng-project-a",
            market_id="gongfeng",
            project_id="a",
            scope="project",
            transport="http",
            url="https://a.example/gongfeng",
            headers={"Authorization": "Bearer token-a"},
        ),
        models.MCPServerDefinition(
            id="mcp-gongfeng-project-b",
            market_id="gongfeng",
            project_id="b",
            scope="project",
            transport="http",
            url="https://b.example/gongfeng",
            headers={"Authorization": "Bearer token-b"},
        ),
    ]
    got = bind_project_owner_tracker_mcp(
        "gongfeng", cfg, servers, "b", models.User(login_name="owner-b")
    )
    assert got.url == "https://b.example/gongfeng"
    assert got.headers["Authorization"] == "Bearer token-b"
    assert got.source == "project-owner:owner-b"


def test_bind_project_owner_tracker_mcp_rejects_configured_url_without_credential():
    cfg = models.SyncConfig(tapdmcpurl="https://mcp.example.com/tapd/")
    with pytest.raises(ValueError) as exc_info:
        bind_project_owner_tracker_mcp(
            "tapd", cfg, [], "dns", models.User(login_name="owner")
        )
    assert "TAPD MCP 未配置认证" in str(exc_info.value)


def test_bind_project_owner_tracker_mcp_uses_market_numeric_id():
    cfg = models.SyncConfig(tapdmcpurl="https://fallback.example/tapd")
    got = bind_project_owner_tracker_mcp(
        "tapd",
        cfg,
        [
            models.MCPServerDefinition(
                id="mcp-70-project-dns",
                market_id="70",
                name="TAPD MCP",
                project_id="dns",
                scope="project",
                transport="http",
                url="https://mcp.example.com/tapd/",
                headers={"Authorization": "Bearer tapd-token"},
            )
        ],
        "dns",
        models.User(login_name="owner"),
    )
    assert got.url == "https://mcp.example.com/tapd/"
    assert got.headers["Authorization"] == "Bearer tapd-token"


def test_bind_project_owner_tracker_mcp_requires_project_credential():
    with pytest.raises(ValueError) as exc_info:
        bind_project_owner_tracker_mcp(
            "gongfeng",
            models.SyncConfig(),
            [
                models.MCPServerDefinition(
                    id="mcp-61-project-dns",
                    market_id="61",
                    project_id="dns",
                    scope="project",
                    transport="http",
                    url="https://mcp.example.com/gongfeng",
                )
            ],
            "dns",
            models.User(login_name="owner"),
        )
    message = str(exc_info.value)
    assert "工蜂 MCP 未配置认证" in message
    assert "Owner owner" in message


async def test_service_resolves_different_credential_per_project():
    fixture = ProjectAuthFixture(
        projects={
            "a": models.Project(id="a", owner_id=1),
            "b": models.Project(id="b", owner_id=2),
        },
        users={
            1: models.User(id=1, login_name="owner-a"),
            2: models.User(id=2, login_name="owner-b"),
        },
        servers=[
            models.MCPServerDefinition(
                id="mcp-61-project-a",
                market_id="61",
                project_id="a",
                scope="project",
                transport="http",
                url="https://mcp.example.com/gongfeng",
                headers={"Authorization": "Bearer token-a"},
            ),
            models.MCPServerDefinition(
                id="mcp-61-project-b",
                market_id="61",
                project_id="b",
                scope="project",
                transport="http",
                url="https://mcp.example.com/gongfeng",
                headers={"Authorization": "Bearer token-b"},
            ),
        ],
    )
    svc = Service()
    await svc.configure_with_store(
        models.SyncConfig(gongfeng_mcpurl="https://mcp.example.com/gongfeng"),
        fixture,
    )
    client_a, _ = await svc.tracker_client_for_project("gongfeng", "a")
    client_b, _ = await svc.tracker_client_for_project("gongfeng", "b")
    assert client_a.header("Authorization") == "Bearer token-a"
    assert client_b.header("Authorization") == "Bearer token-b"


def test_header_has_cases():
    cases = [
        ("nil map", None, False),
        ("exact", {"Authorization": "Bearer x"}, True),
        ("lower case key", {"authorization": "Bearer x"}, True),
        ("padded key", {" Authorization ": "Bearer x"}, True),
        ("empty value", {"Authorization": ""}, False),
        ("blank value", {"Authorization": "  "}, False),
        ("other header", {"X-Token": "x"}, False),
        ("one of many", {"X-Token": "x", "AUTHORIZATION": "t"}, True),
    ]
    for name, headers, want in cases:
        assert header_has(headers, "Authorization") is want, name


def test_catalog_binding_helpers():
    servers = [
        models.MCPServerDefinition(
            id="z-tapd",
            name="tapd",
            transport="http",
            url="https://mcp.example/tapd",
            scope="project",
            project_id="p",
        ),
        models.MCPServerDefinition(
            id="gongfeng",
            transport="http",
            url="https://mcp.example/gf",
        ),
        models.MCPServerDefinition(
            id="ignored", transport="stdio", url="https://ignored"
        ),
    ]
    binding = bind_tracker_mcp("tapd", models.SyncConfig(), servers, "token")
    assert binding.url != ""
    assert header_has(binding.headers, "authorization")

    with pytest.raises(ValueError):
        bind_project_user_tracker_mcp(
            "tapd", models.SyncConfig(), servers, "p", models.User(), ""
        )
    servers[0].headers = {"Authorization": "Bearer pat"}
    got = bind_project_user_tracker_mcp(
        "tapd",
        models.SyncConfig(),
        servers,
        "p",
        models.User(login_name="u"),
        "Owner",
    )
    assert got.headers["Authorization"] == "Bearer pat"
    assert got.source == "project-user:u"

    for market in ("tapd", "tapd-delivery", "70"):
        assert project_tracker_kind_match(
            "tapd", models.MCPServerDefinition(market_id=market)
        )
    assert tracker_display_name("tapd") == "TAPD"
    assert tracker_display_name("x") == "工蜂"
    assert not same_mcp_host("bad", "https://x")
    assert same_mcp_host("https://EXAMPLE/a", "https://example/b")
    assert bearer_header(" bearer x ") == "bearer x"
    assert bearer_header("x") == "Bearer x"