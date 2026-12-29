"""Service-level /mcp streamable HTTP endpoint and workspace-checkpoint route."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from hhcortex.domain import models
from hhcortex.httpapi import Server, create_app, new_server
from hhcortex.httpapi import mcp as mcp_module
from hhcortex.repo import open_test


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Server) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


class FakeCheckpointEngine:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[Any, str]] = []

    async def handle_workspace_checkpoint(self, request: Any, token: str) -> Any:
        self.calls.append((request, token))
        if self.error is not None:
            raise self.error
        return self.result


def _route_entries(server: Server) -> list[tuple[str, Any]]:
    entries: list[tuple[str, Any]] = []
    for route in server._routes:
        for method in route.methods:
            entries.append((method, route))
    return entries


async def test_mcp_routes_are_registered() -> None:
    async with _store() as store:
        server = new_server(store=store)
        mcp_module.register_routes(server)
        templates = {(method, route.template) for method, route in _route_entries(server)}
        assert any(path == "/mcp" for _method, path in templates)
        assert ("POST", "/internal/workspace-checkpoint") in templates


async def test_mcp_streamable_http_initialize_list_and_methods() -> None:
    async with _store() as store:
        server = new_server(store=store)
        mcp_module.register_routes(server)
        async with _client(server) as client:
            init = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                },
            )
            assert init.status_code == 200
            body = init.json()
            assert body["result"]["serverInfo"]["name"] == "agentflow-platform"
            assert init.headers["mcp-protocol-version"] == "2025-03-26"

            ping = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping"})
            assert ping.status_code == 200
            assert ping.json() == {"jsonrpc": "2.0", "id": 2, "result": {}}

            listing = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
            )
            assert listing.status_code == 200
            names = {tool["name"] for tool in listing.json()["result"]["tools"]}
            assert "agents_list" in names or "agents_delete" in names

            get_resp = await client.get("/mcp")
            assert get_resp.status_code == 405
            assert "POST" in (get_resp.headers.get("allow") or "")

            delete_resp = await client.delete("/mcp")
            assert delete_resp.status_code == 204
            assert delete_resp.content == b""

            parse_error = await client.post("/mcp", content=b"{bad json")
            assert parse_error.status_code == 400
            assert parse_error.json()["error"]["code"] == -32700


async def test_mcp_streamable_http_notifies_and_tool_call() -> None:
    async with _store() as store:
        server = new_server(store=store)
        mcp_module.register_routes(server)
        async with _client(server) as client:
            notification = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
            assert notification.status_code == 202

            call = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "nope_missing", "arguments": {}},
                },
            )
            assert call.status_code == 200
            payload = call.json()
            assert payload["id"] == 9
            assert "error" in payload or payload.get("result", {}).get("isError")


async def test_workspace_checkpoint_requires_engine_response() -> None:
    async with _store() as store:
        server = new_server(store=store)
        async with _client(server) as client:
            missing = await client.post("/internal/workspace-checkpoint", json={})
            assert missing.status_code == 500
            assert "engine does not support workspace checkpoints" in missing.text

        engine = FakeCheckpointEngine(result=(200, models.RunnerWorkspaceResponse(status=200)))
        server.engine = engine
        async with _client(server) as client:
            bad = await client.post("/internal/workspace-checkpoint", content=b"{bad json")
            assert bad.status_code == 400
            assert bad.text.strip() == "invalid request"

            ok = await client.post(
                "/internal/workspace-checkpoint",
                content=json.dumps({"runId": "run-1", "operation": "checkpoint"}).encode(),
                headers={"X-Agentflow-Control-Token": "tok"},
            )
            assert ok.status_code == 200
            payload = ok.json()
            assert payload["status"] == 200
            assert len(engine.calls) == 1
            assert engine.calls[0][1] == "tok"

        failure = FakeCheckpointEngine(result=(409, "workspace in use"))
        server.engine = failure
        async with _client(server) as client:
            denied = await client.post(
                "/internal/workspace-checkpoint",
                content=json.dumps({"runId": "run-1"}).encode(),
            )
            assert denied.status_code == 409
            assert denied.text.strip() == "workspace in use"
