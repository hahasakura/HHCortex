"""MCP connector cache, retry, tool classification and semaphore tests."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from test_knowledge_helpers import MemoryConnectorStore, patch_mcp_transport

from hhcortex.domain import constants as dc
from hhcortex.domain import models as dm
from hhcortex.knowledge import connector_mcp as mcp
from hhcortex.knowledge.executor import Executor
from hhcortex.knowledge.service import ConnectorInput, Service
from hhcortex.mcpclient import Tool


async def test_mcp_tools_cache_retry_and_error_classification(monkeypatch):
    monkeypatch.setattr(mcp, "mcp_retry_base_delay", 0.01)
    list_calls = {"n": 0}
    search_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        req_id = body.get("id")
        method = body.get("method", "")

        def reply(result):
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": result},
                headers={"Content-Type": "application/json"},
            )

        if method == "initialize":
            return reply({"protocolVersion": "2025-06-18", "capabilities": {}})
        if method == "notifications/initialized":
            return httpx.Response(200, json={})
        if method == "tools/list":
            list_calls["n"] += 1
            return reply(
                {
                    "tools": [
                        {"name": "manage.search_file", "description": "Search"},
                        {"name": "get_content", "description": "Read"},
                    ]
                }
            )
        if method == "tools/call":
            name = (body.get("params") or {}).get("name", "")
            if name == "manage.search_file":
                search_calls["n"] += 1
                if search_calls["n"] == 1:
                    return httpx.Response(
                        429,
                        content=b'{"error":"rate limited"}',
                        headers={"Content-Type": "application/json"},
                    )
                return reply(
                    {
                        "content": [{"type": "text", "text": "ok"}],
                        "structuredContent": {
                            "file_list": [
                                {"file_id": "f1", "file_name": "发布指南.md"}
                            ]
                        },
                    }
                )
            if name == "get_content":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": "missing required field file_id",
                        },
                    },
                    headers={"Content-Type": "application/json"},
                )
        return httpx.Response(404)

    patch_mcp_transport(monkeypatch, handler)
    svc = Service(MemoryConnectorStore(), new_id=lambda: "opt")
    conn = await svc.create_connector(
        None,
        1,
        ConnectorInput(
            name="腾讯文档",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
        ),
    )
    execu = Executor(svc)
    ref = dm.KnowledgeRef(connector_id=conn.id, mode="all")

    read, _text = await execu.execute_reference_tool(
        None, 1, ref, "manage.search_file", {"query": "发布"}, ""
    )
    assert search_calls["n"] == 2
    assert len(read.evidences) == 1
    assert read.evidences[0].file_name == "发布指南.md"

    with pytest.raises(Exception) as exc:
        await execu.execute_reference_tool(None, 1, ref, "get_content", {}, "")
    assert "知识库工具参数错误" in str(exc.value)
    assert "file_id" in str(exc.value)
    assert list_calls["n"] == 1

    res = await svc.check_connector(None, 1, conn.id, None)
    assert res.ok
    assert list_calls["n"] == 2


async def test_mcp_tool_write_classification_and_client_reuse(monkeypatch):
    assert mcp.is_knowledge_tool_may_write(Tool(name="doc.delete_file"))
    assert mcp.is_knowledge_tool_may_write(Tool(name="updatePage"))
    assert not mcp.is_knowledge_tool_may_write(Tool(name="manage.search_file"))
    assert not mcp.is_knowledge_tool_may_write(Tool(name="get_content"))

    mcp._mcp_clients.clear()
    monkeypatch.setattr(mcp, "new_client", mcp.new_client)
    c1 = mcp.get_or_create_mcp_client(
        1,
        "conn_reuse",
        "http://example.invalid/mcp",
        {"Authorization": "Bearer tok1"},
        30.0,
    )
    c2 = mcp.get_or_create_mcp_client(
        1,
        "conn_reuse",
        "http://example.invalid/mcp",
        {"Authorization": "Bearer tok2"},
        30.0,
    )
    assert c1 is c2
    assert c2.header("Authorization") == "Bearer tok2"
    other = mcp.get_or_create_mcp_client(
        2,
        "conn_reuse",
        "http://example.invalid/mcp",
        {"Authorization": "Bearer tok_user2"},
        30.0,
    )
    assert other is not c1
    mcp._mcp_clients.clear()


async def test_mcp_slot_cancellation_isolation_concurrency_and_idempotent_release():
    mcp._mcp_semaphores.clear()
    baseline = len(mcp._mcp_semaphores)
    key = "u:901|slot-cancel|1"
    release = await mcp.acquire_connector_slot(None, 901, "slot-cancel", 1)
    entry = mcp._mcp_semaphores[key]
    assert entry["refs"] == 1

    task = asyncio.create_task(mcp.acquire_connector_slot(None, 901, "slot-cancel", 1))
    await asyncio.sleep(0)
    assert mcp._mcp_semaphores[key] is entry and entry["refs"] == 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mcp._mcp_semaphores[key] is entry and entry["refs"] == 1
    release()
    assert key not in mcp._mcp_semaphores
    assert len(mcp._mcp_semaphores) == baseline

    keys = [
        "u:910|shared-id|1",
        "u:911|shared-id|1",
        "u:910|other-id|1",
        "u:910|shared-id|2",
    ]
    releases = []
    for owner, connector, max_concur in [
        (910, "shared-id", 1),
        (911, "shared-id", 1),
        (910, "other-id", 1),
        (910, "shared-id", 2),
    ]:
        releases.append(
            await mcp.acquire_connector_slot(None, owner, connector, max_concur)
        )
    assert len(mcp._mcp_semaphores) == baseline + 4
    for key in reversed(keys):
        releases[keys.index(key)]()
        assert key not in mcp._mcp_semaphores
    assert len(mcp._mcp_semaphores) == baseline

    workers = 32
    max_concur = 4
    active = {"n": 0, "peak": 0}

    async def worker():
        rel = await mcp.acquire_connector_slot(None, 920, "slot-concurrent", max_concur)
        try:
            active["n"] += 1
            active["peak"] = max(active["peak"], active["n"])
            assert active["n"] <= max_concur
            await asyncio.sleep(0.001)
        finally:
            active["n"] -= 1
            rel()

    await asyncio.gather(*(worker() for _ in range(workers)))
    assert active["peak"] <= max_concur
    assert "u:920|slot-concurrent|4" not in mcp._mcp_semaphores
    assert len(mcp._mcp_semaphores) == baseline

    rel1 = await mcp.acquire_connector_slot(None, 930, "slot-idempotent", 2)
    rel2 = await mcp.acquire_connector_slot(None, 930, "slot-idempotent", 2)
    for _ in range(4):
        rel1()
    key2 = "u:930|slot-idempotent|2"
    entry2 = mcp._mcp_semaphores[key2]
    assert entry2["refs"] == 1 and entry2["sem"]._value == 1
    rel2()
    rel2()
    assert key2 not in mcp._mcp_semaphores
    assert len(mcp._mcp_semaphores) == baseline