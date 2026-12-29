"""Personal knowledge-base connector tests."""

from __future__ import annotations

import json

import httpx
import pytest
from test_knowledge_helpers import (
    MemoryConnectorStore,
    is_app_err_kind,
    json_response,
    set_transport,
)

from hhcortex import apperr
from hhcortex.domain import constants as dc
from hhcortex.domain import models as dm
from hhcortex.knowledge import connector_common as cc
from hhcortex.knowledge.connector_notion import (
    NOTION_API_VERSION,
    NOTION_DEFAULT_BASE_URL,
    new_notion_factory,
)
from hhcortex.knowledge.executor import Executor
from hhcortex.knowledge.service import ConnectorInput, Service


@pytest.fixture(autouse=True)
def _reset_transport():
    yield
    cc.native_http_transport_factory = None


def test_notion_factory_default_endpoint():
    f = new_notion_factory()
    endpoint, _cfg, _secret = f.validate_and_normalize(
        "", dm.KnowledgeConnectorConfig(), dm.KnowledgeConnectorSecret(token="ntn_x"), False
    )
    assert endpoint == NOTION_DEFAULT_BASE_URL


async def test_siyuan_connector_auth_scope_and_evidence(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "siyuan-test-secret")
    raw_secret = "siyuan-super-secret-token-99"
    seen = {"method": "", "auth": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["auth"] = request.headers.get("Authorization", "")
        if seen["auth"] == "Token bad-token-leak":
            return json_response({"code": -1, "msg": "auth failed for bad-token-leak"})
        if seen["auth"] != "Token " + raw_secret:
            return httpx.Response(401, json={"code": -1, "msg": "unauthorized"})
        path = request.url.path
        if path == "/api/notebook/lsNotebooks":
            return json_response(
                {
                    "code": 0,
                    "msg": "",
                    "data": {
                        "notebooks": [
                            {"id": "nb-work", "name": "工作笔记", "closed": False},
                            {"id": "nb-private", "name": "私密日记", "closed": False},
                            {"id": "nb-closed", "name": "已关闭", "closed": True},
                        ]
                    },
                }
            )
        if path == "/api/filetree/listDocsByPath":
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "files": [{"id": "doc-1", "name": "架构规范.sy", "path": "/doc-1.sy"}]
                    },
                }
            )
        if path == "/api/search/fullTextSearchBlock":
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "blocks": [
                            {
                                "id": "blk-1",
                                "rootID": "doc-1",
                                "box": "nb-work",
                                "hPath": "/架构规范",
                                "markdown": "",
                                "content": "采用 <mark>Go 原生</mark> 只读架构",
                            },
                            {
                                "id": "blk-2",
                                "rootID": "doc-secret",
                                "box": "nb-private",
                                "hPath": "/私密计划",
                                "markdown": "未授权笔记本内容",
                            },
                        ]
                    },
                }
            )
        if path == "/api/block/getBlockInfo":
            payload = json.loads(request.content or b"{}")
            bid = payload.get("id", "")
            if bid == "doc-secret":
                return json_response(
                    {"code": 0, "data": {"box": "nb-private", "rootID": bid, "hPath": "/私密计划"}}
                )
            return json_response(
                {"code": 0, "data": {"box": "nb-work", "rootID": bid, "hPath": "/架构规范"}}
            )
        if path == "/api/export/exportMdContent":
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "hPath": "/架构规范",
                        "content": "# 架构规范\n\nHHCortex 使用原生只读连接器。",
                    },
                }
            )
        return httpx.Response(404)

    set_transport(handler)
    svc = Service(MemoryConnectorStore(), new_id=lambda: "siyuan")
    ctx = None

    bad = await svc.check_connector(
        ctx,
        1,
        "",
        ConnectorInput(
            name="Bad SiYuan",
            type=dc.ConnectorTypeSiYuan,
            endpoint="https://127.0.0.1:6806",
            secret=dm.KnowledgeConnectorSecret(token="Token bad-token-leak"),
        ),
    )
    assert not bad.ok and "bad-token-leak" not in bad.error

    created = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            name="我的思源",
            type=dc.ConnectorTypeSiYuan,
            endpoint="https://127.0.0.1:6806",
            secret=dm.KnowledgeConnectorSecret(token="Bearer " + raw_secret),
        ),
    )
    res = await svc.check_connector(ctx, 1, created.id, None)
    assert res.ok and len(res.sources) == 2
    assert seen["method"] == "POST" and seen["auth"] == "Token " + raw_secret

    execu = Executor(svc)
    ref = dm.KnowledgeRef(
        connector_id=created.id, mode="allowlist", sources=["nb-work"]
    )
    _r, kb_text = await execu.execute_reference_tool(
        ctx, 1, ref, "list_knowledge_bases", {}, ""
    )
    assert "nb-work" in kb_text and "nb-private" not in kb_text

    search_read, search_text = await execu.execute_reference_tool(
        ctx, 1, ref, "search_knowledge", {"query": "只读"}, ""
    )
    assert "<mark>" not in search_text and "nb-private" not in search_text
    assert len(search_read.evidences) == 1
    assert search_read.evidences[0].document_id == "doc-1"

    read_res, read_text = await execu.execute_reference_tool(
        ctx, 1, ref, "read_document", {"knowledge_id": "doc-1"}, ""
    )
    assert "[[knowledge:" in read_text and read_res.evidences
    with pytest.raises(apperr.AppError) as exc:
        await execu.execute_reference_tool(
            ctx, 1, ref, "read_document", {"knowledge_id": "doc-secret"}, ""
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)


async def test_obsidian_self_signed_tls_auth_and_scope(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "obsidian-test-secret")
    api_key = "obsidian-key-xyz"
    hidden_read_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        auth = request.headers.get("Authorization", "")
        if path == "/":
            return json_response({"authenticated": auth == "Bearer " + api_key, "status": "OK"})
        if auth != "Bearer " + api_key:
            return httpx.Response(401)
        if path == "/vault/":
            return json_response(
                {
                    "files": [
                        "Projects/",
                        "Diary/",
                        "README.md",
                        ".obsidian/",
                        ".git/",
                        ".private.md",
                    ]
                }
            )
        if path == "/vault/Projects/":
            return json_response(
                {
                    "files": [
                        "arch.md",
                        ".hidden.md",
                        " .padded-hidden.md",
                        "nested/.secret.md",
                    ]
                }
            )
        if path == "/vault/Projects/arch.md":
            return httpx.Response(
                200,
                json={"content": "# Architecture\n\nLocal REST API read-only vault.", "tags": ["design"]},
                headers={"Content-Type": "application/vnd.olrapi.note+json"},
            )
        if path in (
            "/vault/.obsidian/secret.md",
            "/vault/Projects/.hidden.md",
            "/vault/Projects/nested/.secret.md",
        ):
            hidden_read_calls["n"] += 1
            return json_response({"content": "hidden credentials"})
        if path == "/search/simple/":
            return json_response(
                [
                    {
                        "filename": "Projects/arch.md",
                        "score": 0.95,
                        "matches": [{"context": "Local REST API read-only vault."}],
                    },
                    {
                        "filename": "Diary/secret.md",
                        "score": 0.99,
                        "matches": [{"context": "Private diary entry"}],
                    },
                    {
                        "filename": "Projects/.hidden.md",
                        "score": 0.98,
                        "matches": [{"context": "hidden credentials"}],
                    },
                    {
                        "filename": ".obsidian/secret.md",
                        "score": 0.97,
                        "matches": [{"context": "plugin credentials"}],
                    },
                ]
            )
        return httpx.Response(404)

    set_transport(handler)
    svc = Service(MemoryConnectorStore(), new_id=lambda: "obsidian")
    ctx = None

    with pytest.raises(apperr.AppError) as exc:
        await svc.create_connector(
            ctx,
            1,
            ConnectorInput(
                name="Public Obsidian",
                type=dc.ConnectorTypeObsidian,
                endpoint="https://example.com:27124",
                config=dm.KnowledgeConnectorConfig(
                    extra={"tlsInsecureSkipVerify": "true"}
                ),
                secret=dm.KnowledgeConnectorSecret(token=api_key),
            ),
        )
    assert "仅允许对本地或内网地址跳过自签名证书校验" in str(exc.value)

    unauth = await svc.check_connector(
        ctx,
        1,
        "",
        ConnectorInput(
            name="Unauth Obsidian",
            type=dc.ConnectorTypeObsidian,
            endpoint="https://127.0.0.1:27124",
            config=dm.KnowledgeConnectorConfig(extra={"tlsInsecureSkipVerify": "true"}),
            secret=dm.KnowledgeConnectorSecret(token="wrong-key"),
        ),
    )
    assert not unauth.ok and "鉴权未通过" in unauth.error

    created = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            name="Local Obsidian",
            type=dc.ConnectorTypeObsidian,
            endpoint="https://127.0.0.1:27124",
            config=dm.KnowledgeConnectorConfig(extra={"tlsInsecureSkipVerify": "true"}),
            secret=dm.KnowledgeConnectorSecret(token=api_key),
        ),
    )
    ok_res = await svc.check_connector(ctx, 1, created.id, None)
    assert ok_res.ok and len(ok_res.sources) == 3

    execu = Executor(svc)
    ref = dm.KnowledgeRef(connector_id=created.id, mode="allowlist", sources=["Projects"])
    _r, list_text = await execu.execute_reference_tool(
        ctx, 1, ref, "list_documents", {"knowledge_base_id": "Projects"}, ""
    )
    assert "Projects/arch.md" in list_text
    _r, search_text = await execu.execute_reference_tool(
        ctx, 1, ref, "search_knowledge", {"query": "vault"}, ""
    )
    assert "Projects/arch.md" in search_text and "Diary/secret.md" not in search_text
    for hidden in (
        ".obsidian/secret.md",
        "Projects/.hidden.md",
        "Projects/.padded-hidden.md",
        "Projects/nested/.secret.md",
    ):
        assert hidden not in list_text and hidden not in search_text

    read_rec, read_text = await execu.execute_reference_tool(
        ctx, 1, ref, "read_document", {"knowledge_id": "Projects/arch.md"}, ""
    )
    assert "Local REST API read-only vault." in read_text and len(read_rec.evidences) == 1
    with pytest.raises(apperr.AppError) as exc:
        await execu.execute_reference_tool(
            ctx, 1, ref, "read_document", {"knowledge_id": "Diary/secret.md"}, ""
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    all_ref = dm.KnowledgeRef(connector_id=created.id, mode="all")
    for hidden in (
        ".obsidian/secret.md",
        "Projects/.hidden.md",
        "Projects/nested/.secret.md",
    ):
        with pytest.raises(apperr.AppError) as exc:
            await execu.execute_reference_tool(
                ctx, 1, all_ref, "read_document", {"knowledge_id": hidden}, ""
            )
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    assert hidden_read_calls["n"] == 0


async def test_notion_connector_headers_blocks_and_429_retry(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "notion-test-secret")
    token = "ntn_test_secret_123"
    search_calls = {"n": 0}
    seen = {"version": "", "auth": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["version"] = request.headers.get("Notion-Version", "")
        seen["auth"] = request.headers.get("Authorization", "")
        path = request.url.path
        if request.method == "GET" and path == "/v1/users/me":
            return json_response({"object": "user", "id": "bot-1"})
        if request.method == "POST" and path == "/v1/search":
            search_calls["n"] += 1
            if search_calls["n"] == 1:
                return httpx.Response(
                    429,
                    json={"message": "rate limited"},
                    headers={"Retry-After": "0"},
                )
            return json_response(
                {
                    "results": [
                        {
                            "object": "page",
                            "id": "11111111-1111-1111-1111-111111111111",
                            "url": "https://www.notion.so/root-page",
                            "parent": {"type": "workspace", "workspace": True},
                            "properties": {
                                "title": {
                                    "type": "title",
                                    "title": [{"plain_text": "研发手册"}],
                                }
                            },
                        }
                    ]
                }
            )
        if request.method == "GET" and path.startswith("/v1/pages/"):
            return json_response(
                {
                    "object": "page",
                    "id": "11111111-1111-1111-1111-111111111111",
                    "url": "https://www.notion.so/root-page",
                    "parent": {"type": "workspace", "workspace": True},
                    "properties": {
                        "title": {"type": "title", "title": [{"plain_text": "研发手册"}]}
                    },
                }
            )
        if request.method == "GET" and path.endswith("/children"):
            return json_response(
                {
                    "results": [
                        {
                            "id": "b1",
                            "type": "heading_1",
                            "heading_1": {"rich_text": [{"plain_text": "Overview"}]},
                        },
                        {
                            "id": "b2",
                            "type": "bulleted_list_item",
                            "bulleted_list_item": {"rich_text": [{"plain_text": "Item A"}]},
                        },
                        {
                            "id": "b3",
                            "type": "code",
                            "code": {
                                "language": "go",
                                "rich_text": [{"plain_text": "fmt.Println(1)"}],
                            },
                        },
                        {
                            "id": "b4",
                            "type": "quote",
                            "quote": {"rich_text": [{"plain_text": "Read only"}]},
                        },
                    ],
                    "has_more": False,
                }
            )
        return httpx.Response(404)

    set_transport(handler)
    svc = Service(MemoryConnectorStore(), new_id=lambda: "notion")
    ctx = None
    created = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            name="我的 Notion",
            type=dc.ConnectorTypeNotion,
            endpoint="",
            secret=dm.KnowledgeConnectorSecret(token=token),
        ),
    )
    res = await svc.check_connector(ctx, 1, created.id, None)
    assert res.ok and len(res.sources) == 1
    assert seen["version"] == NOTION_API_VERSION and seen["auth"] == "Bearer " + token
    assert search_calls["n"] >= 2

    execu = Executor(svc)
    ref = dm.KnowledgeRef(connector_id=created.id, mode="all")
    _r, read_text = await execu.execute_reference_tool(
        ctx,
        1,
        ref,
        "read_document",
        {"knowledge_id": "11111111111111111111111111111111"},
        "",
    )
    assert "[[knowledge:" in read_text
    json_part = read_text.split("\n证据引用编号")[0]
    payload = json.loads(json_part)
    content = payload["chunks"][0]["content"]
    for want in ("# Overview", "- Item A", "```go", "fmt.Println(1)", "> Read only"):
        assert want in content


async def test_feishu_connector_tat_cache_refresh_perm_error_and_citation(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "feishu-test-secret")
    app_secret = "feishu-app-secret-ultra-private"
    state = {"tat_calls": 0, "force_expired_once": False, "force_perm": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            state["tat_calls"] += 1
            body = json.loads(request.content or b"{}")
            if body.get("app_id") != "cli_test123" or body.get("app_secret") != app_secret:
                return json_response({"code": 10003, "msg": "invalid app_secret " + app_secret})
            tok = "t-first-tat" if state["tat_calls"] < 2 else "t-refreshed-tat"
            return json_response({"code": 0, "tenant_access_token": tok, "expire": 7200})
        if path == "/open-apis/wiki/v2/spaces":
            if state["force_expired_once"]:
                state["force_expired_once"] = False
                return json_response({"code": 99991663, "msg": "token expired"})
            if state["force_perm"]:
                return json_response({"code": 1770032, "msg": "no perm " + app_secret})
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {"space_id": "sp-eng", "name": "产研知识库", "description": "研发规范"},
                            {"space_id": "sp-hr", "name": "人事制度", "description": "HR"},
                        ],
                        "has_more": False,
                    },
                }
            )
        if path == "/open-apis/wiki/v2/spaces/sp-eng/nodes":
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "space_id": "sp-eng",
                                "node_token": "wikcnDeploy01",
                                "obj_token": "doxcnDeploy01",
                                "obj_type": "docx",
                                "title": "发布流程规范",
                                "obj_edit_time": "1730000000",
                                "has_child": False,
                            }
                        ],
                        "has_more": False,
                    },
                }
            )
        if path == "/open-apis/wiki/v2/spaces/get_node":
            if request.url.params.get("token") == "wikcnSecretHR":
                return json_response(
                    {
                        "code": 0,
                        "data": {
                            "node": {
                                "space_id": "sp-hr",
                                "node_token": "wikcnSecretHR",
                                "obj_token": "doxcnSecretHR",
                                "obj_type": "docx",
                                "title": "薪酬保密制度",
                            }
                        },
                    }
                )
            return json_response({"code": 0, "data": {}})
        if path == "/open-apis/docx/v1/documents/doxcnDeploy01/raw_content":
            return json_response(
                {"code": 0, "data": {"content": "发布前必须完成灰度验证与回滚演练。"}}
            )
        return httpx.Response(404)

    set_transport(handler)
    svc = Service(MemoryConnectorStore(), new_id=lambda: "feishu")
    ctx = None
    created = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            name="飞书知识库",
            type=dc.ConnectorTypeFeishu,
            endpoint="",
            config=dm.KnowledgeConnectorConfig(extra={"appId": "cli_test123"}),
            secret=dm.KnowledgeConnectorSecret(token=app_secret),
        ),
    )
    await svc.list_connector_sources(ctx, 1, created.id)
    await svc.list_connector_sources(ctx, 1, created.id)
    assert state["tat_calls"] == 1

    state["force_expired_once"] = True
    await svc.list_connector_sources(ctx, 1, created.id)
    assert state["tat_calls"] == 2

    execu = Executor(svc)
    ref = dm.KnowledgeRef(connector_id=created.id, mode="allowlist", sources=["sp-eng"])
    search_read, search_text = await execu.execute_reference_tool(
        ctx, 1, ref, "search_knowledge", {"query": "灰度验证"}, ""
    )
    assert len(search_read.evidences) == 1 and "[[knowledge:ev_" in search_text
    _r, read_text = await execu.execute_reference_tool(
        ctx, 1, ref, "read_document", {"knowledge_id": "wikcnDeploy01"}, ""
    )
    assert "[[knowledge:ev_" in read_text
    with pytest.raises(apperr.AppError) as exc:
        await execu.execute_reference_tool(
            ctx, 1, ref, "read_document", {"knowledge_id": "wikcnSecretHR"}, ""
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    state["force_perm"] = True
    with pytest.raises(Exception) as exc:
        await svc.list_connector_sources(ctx, 1, created.id)
    assert "成员设置" in str(exc.value)
    assert app_secret not in str(exc.value)