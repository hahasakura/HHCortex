"""Additional knowledge connector and compatibility tests.

- Notion connector: factory, scope/ID normalization, block markdown, hierarchy/list/search/read pagination, error mapping and 429 retry.
- Feishu connector: factory, TAT/API error handling, wiki pagination, BFS tree, search scoring and document reads.
- Connector common paths: Docker fallback and client host validation.
- Evidence executor: citation suffix, catalog unavailable/cache, MCP factory validation/scope/error classification, SiYuan and Obsidian branches.
- Connector behaviour: proxy token sign/verify, WeKnora catalog scoping, read-only MCP filtering with custom registry extension, vendor adapters/allowlist.
- Tool adapter: Tencent Docs search to ``get_content`` evidence correlation.
- Legacy compatibility: artifact submission lifecycle and security boundaries.
- OAuth: secret redaction, token response shapes, entropy failure, callback redaction/rebase/fingerprint, lock lifecycle, discovery/DCR/auto-flow, 401 refresh and Feishu rotation concurrency, CAS/waiting refresh races.

Known gaps:
- Tests requiring a real local TCP/TLS listener (OAuth env-proxy bypass, TLS self-signed server behaviour) are skipped because the suite uses ``httpx.MockTransport`` only.
- The standalone SSRF-guarded ``DialContext`` entry point has no direct Python equivalent; host validation is exercised through ``NativeHTTPClient`` instead.
- The two-caller late-401 MCP race is covered at the ``ensure_valid_secret`` failed-token reuse layer rather than with concurrent transports.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import errno
import hashlib
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from test_knowledge_executor import CatalogConnector, CatalogFactory
from test_knowledge_helpers import (
    MemoryConnectorStore,
    is_app_err_kind,
    json_response,
    patch_mcp_transport,
    set_transport,
)
from test_knowledge_legacy import LegacyMemoryStore

from hhcortex import apperr
from hhcortex.domain import constants as dc
from hhcortex.domain import knowledge as domain_knowledge
from hhcortex.domain import models as dm
from hhcortex.knowledge import connector_common as cc
from hhcortex.knowledge import connector_mcp as mcp
from hhcortex.knowledge import crypto, oauth, oauth_discovery
from hhcortex.knowledge import legacy_compat as lc
from hhcortex.knowledge import service_oauth as so
from hhcortex.knowledge import token as ktoken
from hhcortex.knowledge.connector import (
    CallResult,
    CheckResult,
    ConnectorError,
    ConnectorSpec,
    Registry,
    Source,
    SourceScope,
    default_registry,
)
from hhcortex.knowledge.connector_feishu import (
    FEISHU_DEFAULT_BASE_URL,
    new_feishu_factory,
)
from hhcortex.knowledge.connector_notion import (
    NOTION_DEFAULT_BASE_URL,
    NOTION_MAX_RETRY_AFTER,
    _parse_notion_block,
    _parse_retry_after,
    new_notion_factory,
    normalize_notion_id,
    notion_blocks_to_markdown,
    notion_filter_scope_ids,
    notion_scope_allows,
)
from hhcortex.knowledge.connector_obsidian import (
    OBSIDIAN_ROOT_SOURCE_ID,
    clean_vault_rel_path,
    new_obsidian_factory,
)
from hhcortex.knowledge.connector_siyuan import new_siyuan_factory
from hhcortex.knowledge.connector_weknora import (
    WEKNORA_TOOL_SEARCH_KNOWLEDGE,
)
from hhcortex.knowledge.executor import (
    Executor,
    append_citation_suffix,
    knowledge_call_query_summary,
)
from hhcortex.knowledge.service import ConnectorInput, Service
from hhcortex.mcpclient import HTTPError, RPCError, Tool


@pytest.fixture(autouse=True)
def _reset_knowledge_http_transport():
    yield
    cc.native_http_transport_factory = None
    mcp._mcp_clients.clear()
    mcp._mcp_tools_cache.clear()
    mcp._mcp_tools_inflight.clear()
    mcp._mcp_semaphores.clear()


# --- Notion connector ---


async def test_notion_factory_validate_and_new():
    f = new_notion_factory()
    meta = f.meta()
    assert meta.type == dc.ConnectorTypeNotion and meta.supports_sub_sources

    ep, cfg, sec = f.validate_and_normalize(
        "",
        dm.KnowledgeConnectorConfig(
            timeout_sec=15,
            headers={" X-Trace ": " 1 ", "": "drop"},
            default_sources=[" page-a ", "page-a", ""],
            extra={" k ": " v ", "empty": "   "},
        ),
        dm.KnowledgeConnectorSecret(token="Bearer ntn_secret_1"),
        False,
    )
    assert ep == NOTION_DEFAULT_BASE_URL
    assert sec.token == "ntn_secret_1"
    assert sec.auth_type == dc.ConnectorAuthBearer
    assert cfg.default_sources == ["page-a"]
    assert cfg.headers == {"X-Trace": "1"}
    assert cfg.extra == {"k": "v"}

    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "",
            dm.KnowledgeConnectorConfig(),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    f.validate_and_normalize(
        "", dm.KnowledgeConnectorConfig(), dm.KnowledgeConnectorSecret(), True
    )

    for raw in (
        "ftp://api.notion.com",
        "https://api.notion\n.com",
        "https://user:pass@api.notion.com",
        "https://api.notion.com?foo=bar",
        "http://169.254.169.254",
        "http://100.100.100.200",
    ):
        with pytest.raises(apperr.AppError) as exc:
            f.validate_and_normalize(
                raw,
                dm.KnowledgeConnectorConfig(),
                dm.KnowledgeConnectorSecret(token="ntn_1"),
                False,
            )
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID), raw

    for bad_timeout in (-1, 301):
        with pytest.raises(apperr.AppError) as exc:
            f.validate_and_normalize(
                "",
                dm.KnowledgeConnectorConfig(timeout_sec=bad_timeout),
                dm.KnowledgeConnectorSecret(token="ntn_1"),
                False,
            )
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID), bad_timeout

    with pytest.raises(apperr.AppError) as exc:
        f.new(ConnectorSpec(endpoint="https://api.notion.com"))
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.new(
            ConnectorSpec(
                endpoint="ftp://bad",
                secret=dm.KnowledgeConnectorSecret(token="ntn_1"),
            )
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    conn = f.new(
        ConnectorSpec(
            id="notion-1",
            endpoint="https://api.notion.com/",
            config=dm.KnowledgeConnectorConfig(timeout_sec=12),
            secret=dm.KnowledgeConnectorSecret(token="Bearer ntn_abc"),
        )
    )
    assert conn.type() == dc.ConnectorTypeNotion
    assert conn.base_url == NOTION_DEFAULT_BASE_URL
    assert conn.http.timeout == 12.0
    tools = await conn.tools(None)
    assert len(tools) == 4


def test_notion_scope_and_id_normalization():
    assert (
        normalize_notion_id(" 11111111-2222-3333-4444-555555555555 ")
        == "11111111222233334444555555555555"
    )

    all_scope = SourceScope(mode="all")
    assert notion_scope_allows(all_scope, "any-id")
    ids = notion_filter_scope_ids(all_scope, ["AA-BB", "cc-dd"])
    assert ids == ["aabb", "ccdd"]

    empty_allowlist = SourceScope(mode="allowlist")
    assert not notion_scope_allows(empty_allowlist, "")
    assert not notion_scope_allows(empty_allowlist, "aa")
    with pytest.raises(apperr.AppError) as exc:
        notion_filter_scope_ids(empty_allowlist, None)
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    allow = SourceScope(
        mode="allowlist", sources=["11111111-1111-1111-1111-111111111111"]
    )
    assert notion_scope_allows(allow, "11111111111111111111111111111111")
    assert not notion_scope_allows(allow, "")
    assert not notion_scope_allows(allow, "22222222222222222222222222222222")
    expanded = notion_filter_scope_ids(allow, None)
    assert expanded == ["11111111111111111111111111111111"]
    with pytest.raises(apperr.AppError) as exc:
        notion_filter_scope_ids(
            allow, ["22222222-2222-2222-2222-222222222222"]
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)


def test_notion_blocks_to_markdown_all_types():
    assert _parse_notion_block("not-an-object") is None

    raw_blocks = [
        {"id": "b1", "type": "heading_1", "heading_1": {"rich_text": [{"plain_text": "H1"}]}},
        {"id": "b2", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "H2"}]}},
        {"id": "b3", "type": "heading_3", "heading_3": {"rich_text": [{"plain_text": "H3"}]}},
        {"id": "b3e", "type": "heading_3", "heading_3": {"rich_text": []}},
        {"id": "b4", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "Body text"}]}},
        {"id": "b4e", "type": "paragraph", "paragraph": {"rich_text": []}},
        {
            "id": "b5",
            "type": "bulleted_list_item",
            "bulleted_list_item": {"rich_text": [{"plain_text": "Bullet"}]},
        },
        {
            "id": "b6",
            "type": "numbered_list_item",
            "numbered_list_item": {"rich_text": [{"plain_text": "Step 1"}]},
        },
        {
            "id": "b7",
            "type": "to_do",
            "to_do": {"checked": True, "rich_text": [{"plain_text": "Done"}]},
        },
        {
            "id": "b8",
            "type": "to_do",
            "to_do": {"checked": False, "rich_text": [{"plain_text": "Todo"}]},
        },
        {"id": "b8bad", "type": "to_do", "to_do": "bad"},
        {"id": "b9", "type": "quote", "quote": {"rich_text": [{"plain_text": "Quoted"}]}},
        {"id": "b10", "type": "callout", "callout": {"rich_text": [{"plain_text": "Note"}]}},
        {
            "id": "b11",
            "type": "code",
            "code": {"language": "plain text", "rich_text": [{"plain_text": "echo hi"}]},
        },
        {"id": "b11bad", "type": "code", "code": "bad"},
        {
            "id": "b12",
            "type": "table_row",
            "table_row": {"cells": [[{"plain_text": "A|B"}], [{"plain_text": "C"}]]},
        },
        {"id": "b12e", "type": "table_row", "table_row": {"cells": []}},
        {"id": "b13", "type": "divider", "divider": {}},
        {"id": "b14", "type": "toggle", "toggle": {"rich_text": [{"plain_text": "Details"}]}},
        {"id": "b15", "type": "child_page", "child_page": {"title": "Sub Page"}},
        {"id": "b16", "type": "child_database", "child_database": {"title": "Tasks DB"}},
        {"id": "b16e", "type": "child_database", "child_database": {"title": ""}},
        {
            "id": "b17",
            "type": "bookmark",
            "bookmark": {"rich_text": [{"plain_text": "https://example.com"}]},
        },
    ]
    blocks = [_parse_notion_block(raw) for raw in raw_blocks]
    child = _parse_notion_block(
        {
            "id": "c1",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"plain_text": "Inner detail"}]},
        }
    )
    for blk in blocks:
        if blk is not None and blk["id"] == "b14":
            blk["children"] = [child]

    md = notion_blocks_to_markdown([b for b in blocks if b is not None], 0)
    for want in (
        "# H1",
        "## H2",
        "### H3",
        "Body text",
        "- Bullet",
        "1. Step 1",
        "- [x] Done",
        "- [ ] Todo",
        "> Quoted",
        "> Note",
        "```\necho hi\n```",
        "| A\\|B | C |",
        "---",
        "- Details\nInner detail",
        "- Sub Page",
        "- Tasks DB",
        "https://example.com",
    ):
        assert want in md, want


async def test_notion_hierarchy_list_search_read_and_pagination():
    token = "ntn_hier_secret"
    search_calls = {"n": 0}
    fail_page2 = {"on": False}

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        if method == "GET" and path == "/v1/users/me":
            return json_response({"object": "user", "id": "bot"})
        if method == "POST" and path == "/v1/search":
            search_calls["n"] += 1
            body = json.loads(request.content or b"{}")
            q = body.get("query", "")
            if q == "nothing":
                return json_response({"results": []})
            return json_response(
                {
                    "results": [
                        {
                            "object": "page",
                            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                            "url": "https://notion.so/root",
                            "parent": {"type": "workspace", "workspace": True},
                            "properties": {
                                "Name": {
                                    "type": "title",
                                    "title": [{"plain_text": "Root Engineering"}],
                                }
                            },
                        },
                        {
                            "object": "page",
                            "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                            "url": "https://notion.so/child",
                            "parent": {
                                "type": "page_id",
                                "page_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                            },
                            "properties": {
                                "Name": {
                                    "type": "title",
                                    "title": [{"plain_text": "Child Guide"}],
                                }
                            },
                        },
                        {
                            "object": "database",
                            "id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                            "url": "https://notion.so/db",
                            "parent": {
                                "type": "data_source_id",
                                "data_source_id": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                            },
                            "title": [{"plain_text": "Orphan DB"}],
                        },
                        {
                            "object": "page",
                            "id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                            "archived": True,
                            "parent": {"type": "workspace", "workspace": True},
                        },
                        {
                            "object": "page",
                            "id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
                            "in_trash": True,
                            "parent": {"type": "workspace", "workspace": True},
                        },
                    ]
                }
            )
        if method == "GET" and path == "/v1/pages/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":
            return json_response(
                {
                    "object": "page",
                    "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                    "url": "https://notion.so/child",
                    "parent": {
                        "type": "page_id",
                        "page_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    },
                    "properties": {
                        "Name": {
                            "type": "title",
                            "title": [{"plain_text": "Child Guide"}],
                        }
                    },
                }
            )
        if method == "GET" and path == "/v1/pages/archived-page":
            return json_response({"object": "page", "id": "archived-page", "archived": True})
        if method == "GET" and path == "/v1/blocks/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb/children":
            cur = request.url.params.get("start_cursor", "")
            if cur == "":
                return json_response(
                    {
                        "results": [
                            {
                                "id": "p1",
                                "type": "paragraph",
                                "has_children": True,
                                "paragraph": {
                                    "rich_text": [{"plain_text": "Page1 keyword"}]
                                },
                            },
                            {
                                "id": "cp",
                                "type": "child_page",
                                "has_children": True,
                                "child_page": {"title": "Nested Page"},
                            },
                        ],
                        "has_more": True,
                        "next_cursor": "cur-2",
                    }
                )
            if cur == "cur-2":
                if fail_page2["on"]:
                    return httpx.Response(500, json={"message": "page 2 failed"})
                return json_response(
                    {
                        "results": [
                            {
                                "id": "p2",
                                "type": "paragraph",
                                "paragraph": {
                                    "rich_text": [{"plain_text": "Page2 end"}]
                                },
                            }
                        ],
                        "has_more": False,
                    }
                )
        if method == "GET" and path == "/v1/blocks/p1/children":
            return json_response(
                {
                    "results": [
                        {
                            "id": "p1-sub",
                            "type": "bulleted_list_item",
                            "bulleted_list_item": {
                                "rich_text": [{"plain_text": "Indented child"}]
                            },
                        }
                    ],
                    "has_more": False,
                }
            )
        return httpx.Response(404)

    set_transport(handler)
    conn = new_notion_factory().new(
        ConnectorSpec(
            id="kc-notion",
            endpoint="https://notion.example.com",
            secret=dm.KnowledgeConnectorSecret(token=token),
        )
    )
    root_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    scope_root = SourceScope(mode="allowlist", sources=[root_id])

    res = await conn.call_tool(None, "list_knowledge_bases", {}, scope_root)
    assert res.status == dc.KnowledgeStatusHit and res.hits == 1
    assert "Root Engineering" in res.text and "Orphan DB" not in res.text
    calls_after_first = search_calls["n"]
    empty_res = await conn.call_tool(
        None,
        "list_knowledge_bases",
        {},
        SourceScope(mode="allowlist", sources=["0000"]),
    )
    assert empty_res.status == dc.KnowledgeStatusEmpty
    assert search_calls["n"] == calls_after_first

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "list_documents", {}, scope_root)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None,
            "list_documents",
            {"knowledge_base_id": "cccccccccccccccccccccccccccccccc"},
            scope_root,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    docs_res = await conn.call_tool(
        None,
        "list_documents",
        {
            "knowledge_base_id": root_id,
            "keyword": "child",
            "page": 1,
            "page_size": 5,
        },
        scope_root,
    )
    assert docs_res.hits == 1 and "Child Guide" in docs_res.text
    docs_empty = await conn.call_tool(
        None,
        "list_documents",
        {"knowledge_base_id": root_id, "keyword": "nonexistent"},
        scope_root,
    )
    assert docs_empty.status == dc.KnowledgeStatusEmpty

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "search_knowledge", {}, scope_root)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None,
            "search_knowledge",
            {
                "query": "guide",
                "knowledge_base_ids": ["cccccccccccccccccccccccccccccccc"],
            },
            scope_root,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    search_res = await conn.call_tool(
        None, "search_knowledge", {"query": "keyword", "limit": 100}, SourceScope(mode="all")
    )
    assert search_res.hits == 3 and "Page1 keyword" in search_res.text
    search_nothing = await conn.call_tool(
        None, "search_knowledge", {"query": "nothing"}, scope_root
    )
    assert search_nothing.status == dc.KnowledgeStatusEmpty

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "read_document", {}, scope_root)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None, "read_document", {"knowledge_id": "archived-page"}, scope_root
        )
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None,
            "read_document",
            {"knowledge_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
            SourceScope(
                mode="allowlist", sources=["cccccccccccccccccccccccccccccccc"]
            ),
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    read_res = await conn.call_tool(
        None,
        "read_document",
        {"knowledge_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
        scope_root,
    )
    assert "Indented child" in read_res.text and "Page2 end" in read_res.text

    fail_page2["on"] = True
    read_partial = await conn.call_tool(
        None,
        "read_document",
        {"knowledge_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
        scope_root,
    )
    assert "Page1 keyword" in read_partial.text

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "unknown_tool", None, scope_root)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)


async def test_notion_error_mapping_and_rate_limit():
    assert _parse_retry_after("2") == 2.0
    assert _parse_retry_after("99") == NOTION_MAX_RETRY_AFTER
    assert _parse_retry_after("bad") == 1.0

    secret_tok = "ntn_leak_guard_999"
    mode = {"m": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        m = mode["m"]
        if m == 1:
            return httpx.Response(401, json={"message": "bad token " + secret_tok})
        if m == 2:
            return httpx.Response(403, json={"message": "forbidden"})
        if m == 3:
            return httpx.Response(500, text="plain error containing " + secret_tok)
        if m == 4:
            return httpx.Response(200, content=b"{bad-json")
        if m == 5:
            return httpx.Response(
                429,
                json={"message": "slow down"},
                headers={"Retry-After": "5"},
            )
        if m == 6:
            if request.url.path == "/v1/users/me":
                return json_response({"id": "bot"})
            return httpx.Response(500, json={"message": "search broken " + secret_tok})
        return httpx.Response(404)

    set_transport(handler)
    conn = new_notion_factory().new(
        ConnectorSpec(
            id="kc-err",
            endpoint="https://notion.example.com",
            secret=dm.KnowledgeConnectorSecret(token=secret_tok),
        )
    )

    mode["m"] = 1
    with pytest.raises(apperr.AppError) as exc:
        await conn._do_json("GET", "/v1/users/me", None)
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    assert "Token 无效" in str(exc.value)
    chk = await conn.check(None)
    assert not chk.ok and secret_tok not in chk.error

    mode["m"] = 2
    with pytest.raises(apperr.AppError) as exc:
        await conn._do_json("GET", "/v1/users/me", None)
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    assert "Connections" in str(exc.value)

    mode["m"] = 3
    with pytest.raises(Exception) as exc_info:
        await conn._do_json("GET", "/v1/users/me", None)
    assert "Notion HTTP 500" in str(exc_info.value)
    assert secret_tok not in str(exc_info.value)

    mode["m"] = 4
    with pytest.raises(Exception, match="无法解析"):
        await conn._do_json("GET", "/v1/users/me", None)

    mode["m"] = 5
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            conn._do_json("GET", "/v1/users/me", None), timeout=0.05
        )

    mode["m"] = 6
    chk = await conn.check(None)
    assert not chk.ok and secret_tok not in chk.error


# --- Feishu connector ---


async def test_feishu_factory_validate_and_new():
    f = new_feishu_factory()
    meta = f.meta()
    assert meta.type == dc.ConnectorTypeFeishu and meta.supports_sub_sources

    ep, cfg, sec = f.validate_and_normalize(
        "",
        dm.KnowledgeConnectorConfig(
            timeout_sec=20, extra={"appId": " cli_123 "}
        ),
        dm.KnowledgeConnectorSecret(headers={"appSecret": "sec-in-header"}),
        False,
    )
    assert ep == FEISHU_DEFAULT_BASE_URL
    assert cfg.extra["appId"] == "cli_123"
    assert sec.headers["appSecret"] == "sec-in-header"

    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "",
            dm.KnowledgeConnectorConfig(
                timeout_sec=301, extra={"appId": "cli_1"}
            ),
            dm.KnowledgeConnectorSecret(token="sec"),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "",
            dm.KnowledgeConnectorConfig(),
            dm.KnowledgeConnectorSecret(token="sec"),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "",
            dm.KnowledgeConnectorConfig(extra={"appId": "cli_1"}),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    f.validate_and_normalize(
        "",
        dm.KnowledgeConnectorConfig(extra={"appId": "cli_1"}),
        dm.KnowledgeConnectorSecret(),
        True,
    )

    with pytest.raises(apperr.AppError) as exc:
        f.new(ConnectorSpec(endpoint=FEISHU_DEFAULT_BASE_URL))
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.new(
            ConnectorSpec(
                endpoint=FEISHU_DEFAULT_BASE_URL,
                config=dm.KnowledgeConnectorConfig(extra={"appId": "cli_1"}),
            )
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    conn = f.new(
        ConnectorSpec(
            id="fs-1",
            endpoint=FEISHU_DEFAULT_BASE_URL,
            config=dm.KnowledgeConnectorConfig(
                timeout_sec=25, extra={"appId": "cli_1"}
            ),
            secret=dm.KnowledgeConnectorSecret(headers={"appSecret": "sec-1"}),
        )
    )
    assert conn.type() == dc.ConnectorTypeFeishu
    assert conn.http.timeout == 25.0
    tools = await conn.tools(None)
    assert len(tools) == 4


async def test_feishu_tat_and_api_error_handling():
    app_secret = "fs-secret-leak-88"
    tat_tok = "tat-secret-leak-77"
    tat_mode = {"m": 0}
    api_mode = {"m": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            m = tat_mode["m"]
            if m == 1:
                return httpx.Response(500, text="boom " + app_secret)
            if m == 2:
                return httpx.Response(200, content=b"{bad-tat-json")
            if m == 3:
                return json_response(
                    {"code": 10003, "msg": "bad secret " + app_secret}
                )
            return json_response(
                {"code": 0, "tenant_access_token": tat_tok, "expire": 0}
            )
        m = api_mode["m"]
        if m == 1:
            return json_response({"code": 99991663, "msg": "always expired"})
        if m == 2:
            return json_response({"code": 131006, "msg": "no permission"})
        if m == 3:
            return httpx.Response(502, text="gateway fail " + tat_tok)
        if m == 4:
            return httpx.Response(200, content=b"{bad-api-json")
        if m == 5:
            return json_response({"code": 999, "msg": "biz error " + app_secret})
        if m == 6:
            return json_response({"code": 0, "data": "not-a-struct"})
        return httpx.Response(404)

    set_transport(handler)
    conn = new_feishu_factory().new(
        ConnectorSpec(
            id="fs-err",
            endpoint="https://feishu.example.com",
            config=dm.KnowledgeConnectorConfig(extra={"appId": "cli_err"}),
            secret=dm.KnowledgeConnectorSecret(token=app_secret),
        )
    )

    for m in (1, 2, 3):
        tat_mode["m"] = m
        with pytest.raises(Exception) as exc_info:
            await conn._get_tat(True)
        assert app_secret not in str(exc_info.value)
    tat_mode["m"] = 0

    tok = await conn._get_tat(True)
    assert tok == tat_tok
    assert conn._tat_expires_at - time.time() > 3600

    api_mode["m"] = 1
    with pytest.raises(Exception) as exc_info:
        await conn._do_api("GET", "/open-apis/wiki/v2/spaces")
    assert "code=99991663" in str(exc_info.value)
    api_mode["m"] = 2
    with pytest.raises(apperr.AppError) as exc:
        await conn._do_api("GET", "/open-apis/wiki/v2/spaces")
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    api_mode["m"] = 3
    chk = await conn.check(None)
    assert not chk.ok and tat_tok not in chk.error
    api_mode["m"] = 4
    with pytest.raises(Exception, match="无法解析"):
        await conn._do_api("GET", "/open-apis/wiki/v2/spaces")
    api_mode["m"] = 5
    with pytest.raises(Exception) as exc_info:
        await conn._do_api("GET", "/open-apis/wiki/v2/spaces")
    assert "code=999" in str(exc_info.value)
    assert app_secret not in str(exc_info.value)
    api_mode["m"] = 6
    with pytest.raises(Exception, match="数据解析失败"):
        await conn._do_api("GET", "/open-apis/wiki/v2/spaces")


async def test_feishu_wiki_pagination_bfs_tree_search_and_read_doc():
    app_secret = "fs-wiki-secret"
    space_nodes_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return json_response(
                {"code": 0, "tenant_access_token": "tat-ok", "expire": 7200}
            )
        if path == "/open-apis/wiki/v2/spaces":
            pt = request.url.params.get("page_token", "")
            if pt == "":
                return json_response(
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {"space_id": ""},
                                {
                                    "space_id": "sp-1",
                                    "name": "Architecture",
                                    "description": "Core",
                                },
                            ],
                            "has_more": True,
                            "page_token": "p2",
                        },
                    }
                )
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "items": [{"space_id": "sp-2", "name": ""}],
                        "has_more": False,
                    },
                }
            )
        if path == "/open-apis/wiki/v2/spaces/sp-1/nodes":
            space_nodes_calls["n"] += 1
            parent = request.url.params.get("parent_node_token", "")
            pt = request.url.params.get("page_token", "")
            if parent == "" and pt == "":
                return json_response(
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "node_token": "n-root",
                                    "obj_token": "d-root",
                                    "obj_type": "docx",
                                    "title": "Platform",
                                    "has_child": True,
                                    "obj_edit_time": "200",
                                }
                            ],
                            "has_more": True,
                            "page_token": "np2",
                        },
                    }
                )
            if parent == "" and pt == "np2":
                return json_response(
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "node_token": "n-root",
                                    "obj_token": "d-root",
                                    "obj_type": "docx",
                                    "title": "Duplicate",
                                },
                                {
                                    "node_token": "n-sheet",
                                    "obj_token": "s-1",
                                    "obj_type": "sheet",
                                    "title": "Sheet Metrics",
                                    "has_child": False,
                                    "obj_edit_time": "100",
                                },
                            ],
                            "has_more": False,
                        },
                    }
                )
            if parent == "n-root":
                return json_response(
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "node_token": "n-child",
                                    "obj_token": "d-child",
                                    "obj_type": "docx",
                                    "title": "Gateway",
                                    "has_child": False,
                                    "obj_edit_time": "300",
                                }
                            ],
                            "has_more": False,
                        },
                    }
                )
        if path == "/open-apis/wiki/v2/spaces/sp-2/nodes":
            return json_response(
                {"code": 0, "data": {"items": [], "has_more": False}}
            )
        if path == "/open-apis/docx/v1/documents/d-root/raw_content":
            return httpx.Response(500)
        if path == "/open-apis/docx/v1/documents/d-child/raw_content":
            return json_response(
                {
                    "code": 0,
                    "data": {"content": "Zero trust gateway routing guide."},
                }
            )
        if path == "/open-apis/docx/v1/documents/d-direct/raw_content":
            return json_response(
                {"code": 0, "data": {"content": "Direct docx content."}}
            )
        if path == "/open-apis/wiki/v2/spaces/get_node":
            return json_response({"code": 0, "data": {}})
        return httpx.Response(404)

    set_transport(handler)
    conn = new_feishu_factory().new(
        ConnectorSpec(
            id="fs-wiki",
            endpoint="https://feishu.example.com",
            config=dm.KnowledgeConnectorConfig(extra={"appId": "cli_wiki"}),
            secret=dm.KnowledgeConnectorSecret(token=app_secret),
        )
    )
    scope_sp1 = SourceScope(mode="allowlist", sources=["sp-1"])
    all_scope = SourceScope(mode="all")

    kbs_res = await conn.call_tool(None, "list_knowledge_bases", None, all_scope)
    assert kbs_res.hits == 2 and "sp-2" in kbs_res.text

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "list_documents", None, scope_sp1)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None, "list_documents", {"knowledge_base_id": "sp-2"}, scope_sp1
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    docs_res = await conn.call_tool(
        None,
        "list_documents",
        {"knowledge_base_id": "sp-1", "keyword": "platform / gateway"},
        scope_sp1,
    )
    assert docs_res.hits == 1 and "Platform / Gateway" in docs_res.text
    calls_before_cache = space_nodes_calls["n"]
    empty_docs = await conn.call_tool(
        None,
        "list_documents",
        {"knowledge_base_id": "sp-1", "keyword": "nope"},
        scope_sp1,
    )
    assert empty_docs.status == dc.KnowledgeStatusEmpty
    assert space_nodes_calls["n"] == calls_before_cache

    conn._space_nodes["expired-sp"] = (
        [
            {
                "node_token": "expired-tok",
                "obj_token": "expired-obj",
                "space_id": "expired-sp",
                "space_name": "",
                "path_title": "",
                "title": "",
                "obj_type": "",
                "obj_edit_time": "",
                "has_child": False,
            }
        ],
        time.time() - 60,
    )
    assert conn._lookup_cached_node("expired-tok") is None

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "search_knowledge", None, scope_sp1)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None,
            "search_knowledge",
            {"query": "x", "knowledge_base_ids": ["sp-2"]},
            scope_sp1,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    empty_search = await conn.call_tool(
        None,
        "search_knowledge",
        {"query": "x"},
        SourceScope(mode="allowlist", sources=["sp-missing"]),
    )
    assert empty_search.status == dc.KnowledgeStatusEmpty
    search_res = await conn.call_tool(
        None, "search_knowledge", {"query": "Platform", "limit": 2}, scope_sp1
    )
    assert search_res.hits == 2
    assert "Zero trust gateway routing guide." in search_res.text

    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "read_document", None, scope_sp1)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    short_hit = await conn.call_tool(
        None, "read_document", {"knowledge_id": "sp-1/d-child"}, scope_sp1
    )
    assert "Zero trust gateway routing guide." in short_hit.text
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None, "read_document", {"knowledge_id": "sp-2/d-child"}, scope_sp1
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(
            None, "read_document", {"knowledge_id": "sp-1/d-unknown"}, scope_sp1
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    direct_hit = await conn.call_tool(
        None, "read_document", {"knowledge_id": "d-direct"}, all_scope
    )
    assert "Direct docx content." in direct_hit.text
    with pytest.raises(apperr.AppError) as exc:
        await conn.call_tool(None, "bad_tool", None, all_scope)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)


# --- Connector host validation and Docker fallback ---


async def test_native_client_host_validation_and_docker_fallback(monkeypatch):
    assert not cc.is_connection_refused_err(None)
    assert not cc.is_connection_refused_err(RuntimeError("timeout"))
    assert cc.is_connection_refused_err(OSError(errno.ECONNREFUSED, "refused"))
    assert cc.is_connection_refused_err(RuntimeError("dial tcp: Connection Refused"))

    client = cc.new_native_http_client_with_policy(0, "https://example.com", False, False)
    with pytest.raises(apperr.AppError) as exc:
        client._validate_host("http://")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        client._validate_host("http://169.254.169.254/latest")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    monkeypatch.setenv("HHCORTEX_KNOWLEDGE_OAUTH_INSECURE", "")
    with pytest.raises(apperr.AppError) as exc:
        client._validate_host("http://127.0.0.1:80")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    monkeypatch.setenv("HHCORTEX_KNOWLEDGE_OAUTH_INSECURE", "1")
    client._validate_host("http://127.0.0.1:80")

    seen_hosts: list[str] = []
    seen_body = {"value": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        host = str(request.url).split("://", 1)[1].split("/", 1)[0]
        seen_hosts.append(host)
        if request.url.host in ("127.0.0.1", "localhost"):
            raise httpx.ConnectError("connection refused", request=request)
        seen_body["value"] = request.content.decode("utf-8")
        return httpx.Response(200, text="ok")

    set_transport(handler)
    monkeypatch.setattr(cc, "docker_env_check_hook", lambda: False)
    plain = cc.new_native_http_client(60.0, "http://127.0.0.1:6806", False)
    try:
        with pytest.raises(httpx.ConnectError):
            await plain.request("GET", "http://127.0.0.1:6806/ping")
    finally:
        await plain.close()

    monkeypatch.setattr(cc, "docker_env_check_hook", lambda: True)
    seen_hosts.clear()
    docker = cc.new_native_http_client(60.0, "http://127.0.0.1:6806", False)
    try:
        resp = await docker.request(
            "POST",
            "http://127.0.0.1:6806/api",
            content=b'{"hello":1}',
        )
        assert resp.status_code == 200
        assert seen_hosts == ["127.0.0.1:6806", "host.docker.internal:6806"]
        assert seen_body["value"] == '{"hello":1}'
    finally:
        await docker.close()

    seen_hosts.clear()
    local = cc.new_native_http_client(60.0, "http://localhost", False)
    try:
        resp = await local.request("GET", "http://localhost/ping")
        assert resp.status_code == 200
        assert seen_hosts == ["localhost", "host.docker.internal"]
    finally:
        await local.close()


# --- Evidence executor gaps ---


def test_mcp_connector_validation_scope_errors_and_retry():
    f = mcp.new_mcp_factory()
    meta = f.meta()
    assert meta.type == dc.ConnectorTypeMCP and meta.supports_sub_sources
    for bad in (
        "",
        "https://a\n.com",
        "ftp://a.com",
        "https://u:p@a.com",
        "http://169.254.169.254/mcp",
    ):
        with pytest.raises(apperr.AppError) as exc:
            f.validate_and_normalize(
                bad,
                dm.KnowledgeConnectorConfig(),
                dm.KnowledgeConnectorSecret(),
                False,
            )
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID), bad
    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "https://a.com/mcp",
            dm.KnowledgeConnectorConfig(timeout_sec=301),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "https://a.com/mcp",
            dm.KnowledgeConnectorConfig(extra={"oauthMode": "bogus"}),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "https://a.com/mcp",
            dm.KnowledgeConnectorConfig(
                extra={"oauthMode": "custom", "oauthTokenUrl": "javascript:1"}
            ),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    _, _, sec = f.validate_and_normalize(
        "https://a.com/mcp",
        dm.KnowledgeConnectorConfig(),
        dm.KnowledgeConnectorSecret(
            auth_type=dc.ConnectorAuthOAuth, headers={"X-Api": "1"}
        ),
        False,
    )
    assert sec.auth_type == dc.ConnectorAuthHeaders

    assert mcp.parse_sources_from_mcp_text("not-json") == []
    srcs = mcp.parse_sources_from_mcp_text(
        '{"spaces":[{"space_id":"sp1","space_name":"Space 1","knowledge_count":4}]}'
    )
    assert len(srcs) == 1 and srcs[0].id == "sp1" and srcs[0].doc_count == 4
    filtered = mcp.filter_mcp_sources_json(
        '{"sources":[{"id":"s1"},{"id":"s2"}]}',
        SourceScope(mode="allowlist", sources=["s1"]),
    )
    assert "s1" in filtered and "s2" not in filtered
    assert (
        mcp.filter_mcp_sources_json(
            "plain-text", SourceScope(mode="allowlist", sources=["s1"])
        )
        == "plain-text"
    )

    with pytest.raises(ValueError):
        mcp.apply_scope_to_mcp_args(
            Tool(name="kb_search"), None, SourceScope(mode="allowlist")
        )
    with pytest.raises(ValueError):
        mcp.apply_scope_to_mcp_args(
            Tool(name="kb_search"),
            {"space_id": "s2"},
            SourceScope(mode="allowlist", sources=["s1"]),
        )
    injected = mcp.apply_scope_to_mcp_args(
        Tool(
            name="search_spaces",
            input_schema=b'{"type":"object","properties":{"space_ids":{"type":"array"}}}',
        ),
        None,
        SourceScope(mode="allowlist", sources=["s1"]),
    )
    assert injected["space_ids"] == ["s1"]

    mc = mcp.MCPConnector(
        spec=ConnectorSpec(
            secret=dm.KnowledgeConnectorSecret(token="secret-abc")
        ),
        client=None,
        secret=dm.KnowledgeConnectorSecret(token="secret-abc"),
    )
    assert is_app_err_kind(mc._safe_error(TimeoutError()), apperr.Kind.UPSTREAM)
    assert is_app_err_kind(mc._safe_error(HTTPError(status_code=429)), apperr.Kind.UPSTREAM)
    assert is_app_err_kind(mc._safe_error(HTTPError(status_code=400)), apperr.Kind.INVALID)
    assert is_app_err_kind(
        mc._safe_error(RPCError(code=-32602, message="bad param")),
        apperr.Kind.INVALID,
    )
    got = mc._safe_error(RuntimeError("mcp tool failed: bad arg"))
    assert is_app_err_kind(got, apperr.Kind.UPSTREAM)
    assert "mcp tool failed" in str(got)
    got = mc._safe_error(RuntimeError("gateway HTTP 401: secret-abc"))
    assert is_app_err_kind(got, apperr.Kind.UPSTREAM)
    assert "secret-abc" not in str(got)

    assert not mcp._is_retryable_mcp_error(None)
    assert not mcp._is_retryable_mcp_error(asyncio.CancelledError())
    assert not mcp._is_retryable_mcp_error(HTTPError(status_code=400))
    assert mcp._is_retryable_mcp_error(HTTPError(status_code=503))
    assert mcp._is_retryable_mcp_error(RuntimeError("broken pipe"))
    assert mcp._mcp_retry_delay(
        0, HTTPError(status_code=429, retry_after="9")
    ) == 5.0
    assert (
        mcp.connector_max_concurrency(
            dm.KnowledgeConnectorConfig(extra={"max_concurrency": "50"})
        )
        == 16
    )


async def test_siyuan_and_obsidian_remaining_branches(monkeypatch):
    sf = new_siyuan_factory()
    with pytest.raises(apperr.AppError) as exc:
        sf.validate_and_normalize(
            "http://127.0.0.1:6806",
            dm.KnowledgeConnectorConfig(),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    sy_mode = {"m": 0}

    def sy_handler(request: httpx.Request) -> httpx.Response:
        m = sy_mode["m"]
        if m == 1:
            return httpx.Response(401)
        if m == 2:
            return httpx.Response(500, text="internal err")
        if m == 3:
            return httpx.Response(200, content=b"{bad-json")
        if m == 4:
            return json_response({"code": 42, "msg": "biz err"})
        path = request.url.path
        if path == "/api/notebook/lsNotebooks":
            return json_response(
                {"code": 0, "data": {"notebooks": [{"id": "nb-1", "name": "NB1"}]}}
            )
        if path == "/api/filetree/listDocsByPath":
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "files": [
                            {"id": "d1", "name": "Alpha.sy", "path": "/d1.sy"}
                        ]
                    },
                }
            )
        if path == "/api/search/fullTextSearchBlock":
            return json_response({"code": 0, "data": {"blocks": []}})
        return httpx.Response(404)

    set_transport(sy_handler)
    sy_conn = sf.new(
        ConnectorSpec(
            id="sy-1",
            endpoint="https://siyuan.example.com",
            secret=dm.KnowledgeConnectorSecret(token="sy-tok"),
        )
    )
    scope_nb1 = SourceScope(mode="allowlist", sources=["nb-1"])
    with pytest.raises(apperr.AppError) as exc:
        await sy_conn.call_tool(None, "list_documents", None, scope_nb1)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await sy_conn.call_tool(
            None,
            "list_documents",
            {"knowledge_base_id": "nb-2"},
            scope_nb1,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    list_res = await sy_conn.call_tool(
        None,
        "list_documents",
        {"knowledge_base_id": "nb-1", "keyword": "alpha"},
        scope_nb1,
    )
    assert list_res.hits == 1 and "Alpha" in list_res.text
    empty_search = await sy_conn.call_tool(
        None, "search_knowledge", {"query": "missing"}, scope_nb1
    )
    assert empty_search.status == dc.KnowledgeStatusEmpty
    for m in (1, 2, 3, 4):
        sy_mode["m"] = m
        chk = await sy_conn.check(None)
        assert not chk.ok

    of = new_obsidian_factory()
    with pytest.raises(apperr.AppError) as exc:
        of.validate_and_normalize(
            "http://127.0.0.1:27123",
            dm.KnowledgeConnectorConfig(),
            dm.KnowledgeConnectorSecret(),
            False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    for bad_path in ("", "a\\b.md", "a/../b.md", ".hidden.md", "notes/file.txt"):
        with pytest.raises(apperr.AppError) as exc:
            clean_vault_rel_path(bad_path)
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID), bad_path
    assert clean_vault_rel_path("README.md") == ("README.md", OBSIDIAN_ROOT_SOURCE_ID)

    def ob_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return json_response({"authenticated": True, "status": "OK"})
        if request.url.path == "/vault/":
            return json_response({"files": ["README.md", "Sub/"]})
        if request.url.path == "/vault/README.md":
            return httpx.Response(
                200,
                text="# Root Readme\n\nPlain markdown response.",
                headers={"Content-Type": "text/markdown"},
            )
        return httpx.Response(404)

    set_transport(ob_handler)
    ob_conn = of.new(
        ConnectorSpec(
            id="ob-1",
            endpoint="https://obsidian.example.com",
            secret=dm.KnowledgeConnectorSecret(token="ob-tok"),
        )
    )
    root_docs = await ob_conn.call_tool(
        None,
        "list_documents",
        {"knowledge_base_id": OBSIDIAN_ROOT_SOURCE_ID},
        SourceScope(mode="all"),
    )
    assert root_docs.hits == 1 and "README.md" in root_docs.text
    plain_read = await ob_conn.call_tool(
        None,
        "read_document",
        {"knowledge_id": "README.md"},
        SourceScope(mode="all"),
    )
    assert "Plain markdown response." in plain_read.text


async def test_executor_citation_catalog_cache_and_unavailable(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "executor-extra-secret")
    docs_conn = CatalogConnector()
    docs_conn.tool_list = [
        Tool(name="list_documents"),
        Tool(name="read_document"),
        Tool(name="write_doc", annotations=b'{"destructiveHint":true}'),
    ]
    docs_conn.text = '{"documents":[{"title":"Guide A"}]}'
    src_conn = CatalogConnector()
    src_conn.tool_list = [Tool(name="kb_list_sources")]
    src_conn.text = '{"sources":[{"name":"Space X"}]}'
    def_conn = CatalogConnector()
    def_conn.tool_list = [Tool(name="custom_search")]
    def_conn.sources = [Source(id="s-1", name="Default Source")]
    def_conn.text = "Unstructured plain answer without heading"

    reg = Registry()
    reg.register(CatalogFactory("docs_only", docs_conn))
    reg.register(CatalogFactory("sources_only", src_conn))
    reg.register(CatalogFactory("default_only", def_conn))
    svc = Service(MemoryConnectorStore(), new_id=lambda: "x", registry=reg)
    execu = Executor(svc)
    ctx = None
    c_docs = await svc.create_connector(
        ctx, 1, ConnectorInput(id="c-docs", name="Docs", type="docs_only", endpoint="https://a.example")
    )
    c_src = await svc.create_connector(
        ctx, 1, ConnectorInput(id="c-src", name="Src", type="sources_only", endpoint="https://b.example")
    )
    c_def = await svc.create_connector(
        ctx, 1, ConnectorInput(id="c-def", name="Def", type="default_only", endpoint="https://c.example")
    )
    c_dis = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            id="c-dis",
            name="Dis",
            type="default_only",
            endpoint="https://d.example",
            enabled=False,
        ),
    )
    un_read, un_text = await execu.execute_reference_tool(
        ctx,
        1,
        dm.KnowledgeRef(connector_id=c_def.id, mode="all"),
        "custom_search",
        {"query": "x" * 130},
        "",
    )
    assert f"[[knowledge:{un_read.id}]]" in un_text
    assert un_read.query.endswith("…")
    assert knowledge_call_query_summary(None) == ""

    suffixed = append_citation_suffix(
        "body",
        dm.KnowledgeRead(
            id="r1",
            evidences=[
                dm.KnowledgeEvidence(
                    id="ev_1",
                    source_name="TeamKB",
                    title="Architecture",
                    file_name="arch-spec.md",
                    locator="L1-L5",
                )
            ],
        ),
        "Conn",
    )
    assert "Architecture (arch-spec.md)" in suffixed
    assert "知识库「TeamKB」" in suffixed

    refs = [
        dm.KnowledgeRef(connector_id=c_docs.id, mode="all"),
        dm.KnowledgeRef(connector_id=c_src.id, mode="all"),
        dm.KnowledgeRef(connector_id=c_def.id, mode="allowlist", sources=["s-1"]),
        dm.KnowledgeRef(connector_id=c_dis.id, mode="all"),
    ]
    xml1 = await execu.build_catalog_xml(ctx, 1, refs, "chat", None)
    for want in ("Guide A", "Space X", "Default Source", "unavailable="):
        assert want in xml1, want
    xml2 = await execu.build_catalog_xml(ctx, 1, refs, "chat", None)
    assert xml2 == xml1
    execu.reset_catalog_cache_for_test()
    assert execu.catalog == {}


def test_domain_public_native_rest_and_proxy_token(monkeypatch):
    for typ in (
        dc.ConnectorTypeWeKnora,
        dc.ConnectorTypeObsidian,
        dc.ConnectorTypeNotion,
        dc.ConnectorTypeSiYuan,
        dc.ConnectorTypeFeishu,
    ):
        assert domain_knowledge.is_native_rest_connector_type(typ)
        pub = domain_knowledge.public_knowledge_connector(
            dm.KnowledgeConnector(
                type=typ,
                endpoint="https://user:pass@kb.example.com/base?secret=leak#frag",
            )
        )
        assert pub.endpoint == "https://kb.example.com/base"
    assert not domain_knowledge.is_native_rest_connector_type(dc.ConnectorTypeMCP)

    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "token-test-secret")
    now = 1700000000
    tok = ktoken.sign_proxy_token(
        ktoken.ProxyClaims(
            run_id="run-1",
            node_id="node-1",
            attempt=2,
            project_id="proj-1",
            user_id=88,
            agent_id="dev",
            ref=dm.KnowledgeRef(
                connector_id="kc-1", mode="allowlist", sources=["kb-a"]
            ),
        ),
        now=now,
    )
    claims = ktoken.verify_proxy_token(tok, now=now + 3600)
    assert claims.user_id == 88 and claims.attempt == 2
    assert claims.ref is not None and claims.ref.connector_id == "kc-1"
    with pytest.raises(ktoken.ProxyTokenError):
        ktoken.verify_proxy_token(tok, now=now + ktoken.PROXY_TOKEN_TTL + 1)
    with pytest.raises(ktoken.ProxyTokenError):
        ktoken.sign_proxy_token(ktoken.ProxyClaims(user_id=88), now=now)


# --- Tool adapter and MCP expectations ---


async def test_tencent_docs_search_and_get_content_correlation(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        def reply(result: Any) -> httpx.Response:
            return json_response({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "initialize":
            return reply({"protocolVersion": "2024-11-05", "capabilities": {}})
        if method == "notifications/initialized":
            return httpx.Response(200, json={})
        if method == "tools/list":
            return reply(
                {
                    "tools": [
                        {
                            "name": "manage.search_file",
                            "description": "Search Tencent Docs",
                            "inputSchema": {"type": "object"},
                        },
                        {
                            "name": "get_content",
                            "description": "Get Tencent Doc body",
                            "inputSchema": {"type": "object"},
                        },
                    ]
                }
            )
        if method == "tools/call":
            name = params.get("name", "")
            if name == "manage.search_file":
                return reply(
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "file_list": [
                                            {
                                                "file_id": "doc_td_123",
                                                "file_name": "研发发布流程规范.docx",
                                            },
                                            {
                                                "file_id": "doc_td_456",
                                                "file_name": "值班手册.md",
                                            },
                                        ]
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ]
                    }
                )
            if name == "get_content":
                return reply(
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": "1. 发布前必须完成灰度验证。\n2. 严禁周五晚间全量发布。",
                            }
                        ]
                    }
                )
        return httpx.Response(404)

    patch_mcp_transport(monkeypatch, handler)
    svc = Service(MemoryConnectorStore(), new_id=lambda: "conn_td")
    conn = await svc.create_connector(
        None,
        1,
        ConnectorInput(
            name="腾讯文档",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            config=dm.KnowledgeConnectorConfig(
                allowed_tools=["manage.search_file", "get_content"]
            ),
        ),
    )
    execu = Executor(svc)
    ref = dm.KnowledgeRef(connector_id=conn.id, mode="all")

    search_read, _ = await execu.execute_reference_tool_with_history(
        None,
        1,
        ref,
        "manage.search_file",
        {"query": "发布流程"},
        dc.KnowledgeCallOriginModelTool,
        None,
    )
    assert len(search_read.evidences) == 2
    assert search_read.evidences[0].document_id == "doc_td_123"
    assert search_read.evidences[0].file_name == "研发发布流程规范.docx"

    content_read, content_text = await execu.execute_reference_tool_with_history(
        None,
        1,
        ref,
        "get_content",
        {"file_id": "doc_td_123"},
        dc.KnowledgeCallOriginModelTool,
        [search_read],
    )
    assert content_read.read_full is True
    assert content_read.status == dc.KnowledgeStatusHit
    assert len(content_read.evidences) == 1
    ev = content_read.evidences[0]
    assert ev.document_id == "doc_td_123"
    assert ev.file_name == "研发发布流程规范.docx"
    assert f"[[knowledge:{ev.id}]]" in content_text
    assert "研发发布流程规范.docx" in content_text


class _CustomPlugConnector:
    def __init__(self, spec: ConnectorSpec) -> None:
        self.spec = spec

    def type(self) -> str:
        return "feishu_wiki"

    async def check(self, ctx: Any = None) -> CheckResult:
        return CheckResult(
            ok=True, connector_id=self.spec.id, tools=["search_wiki"]
        )

    async def list_sources(self, ctx: Any = None) -> list[Source]:
        return [Source(id="space-a", name="架构文档库")]

    async def tools(self, ctx: Any = None) -> list[Tool]:
        return [Tool(name="search_wiki", description="Search Feishu Wiki")]

    async def call_tool(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        if not scope.allows("space-a"):
            raise ConnectorError("out of scope")
        return CallResult(
            status=dc.KnowledgeStatusHit,
            text='{"summary":"OK"}',
            hits=1,
            citeable=True,
            targets=["架构总览.docx"],
            evidences=[
                dm.KnowledgeEvidence(
                    source_id="space-a",
                    source_name="架构文档库",
                    document_id="doc-9",
                    title="架构总览",
                    file_name="架构总览.docx",
                    locator="Section 2",
                )
            ],
        )


class _CustomPlugFactory:
    def meta(self) -> dm.ConnectorTypeMeta:
        return dm.ConnectorTypeMeta(
            type="feishu_wiki",
            name="飞书知识库",
            description="自定义扩展连接器测试",
            supports_sub_sources=True,
            default_auth_type=dc.ConnectorAuthOAuth,
            fields=[
                dm.ConnectorFieldSpec(
                    key="endpoint", label="空间地址", kind="url", required=True
                )
            ],
        )

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: dm.KnowledgeConnectorConfig,
        secret: dm.KnowledgeConnectorSecret,
        _has_existing_secret: bool,
    ) -> tuple[str, dm.KnowledgeConnectorConfig, dm.KnowledgeConnectorSecret]:
        return endpoint.strip(), cfg, secret

    def new(self, spec: ConnectorSpec) -> _CustomPlugConnector:
        return _CustomPlugConnector(spec)


async def test_mcp_read_only_filter_and_custom_registry_extension(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        def reply(result: Any) -> httpx.Response:
            return json_response({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "initialize":
            return reply({"protocolVersion": "2024-11-05"})
        if method == "notifications/initialized":
            return httpx.Response(200, json={})
        if method == "tools/list":
            return reply(
                {
                    "tools": [
                        {
                            "name": "kb_search",
                            "description": "Search",
                            "annotations": {"readOnlyHint": True},
                        },
                        {
                            "name": "kb_list_sources",
                            "description": "List",
                            "annotations": {"readOnlyHint": True},
                        },
                        {
                            "name": "kb_write_document",
                            "description": "Write",
                            "annotations": {
                                "destructiveHint": True,
                                "readOnlyHint": False,
                            },
                        },
                        {
                            "name": "arbitrary_mutation",
                            "description": "Mutate",
                        },
                    ]
                }
            )
        if method == "tools/call":
            name = params.get("name", "")
            payload = '{"sources":[{"id":"src-1","name":"研发规范"},{"id":"src-2","name":"私有草稿"}]}'
            if name == "kb_search":
                payload = (
                    '{"results":[{"source":"src-1","source_name":"研发规范","path":"guide.md",'
                    '"title":"规范","file_name":"guide.md","start_line":1,"end_line":10}]}'
                )
            return reply({"content": [{"type": "text", "text": payload}]})
        return httpx.Response(404)

    patch_mcp_transport(monkeypatch, handler)
    # Register default factories and the custom plugin through the public default registry.
    reg = default_registry()
    reg.register(_CustomPlugFactory())
    svc = Service(MemoryConnectorStore(), new_id=lambda: "ext", registry=reg)
    execu = Executor(svc)
    ctx = None

    types = svc.connector_types()
    assert len(types) == 7 and types[-1].type == "feishu_wiki"

    mcp_conn = await svc.create_connector(
        ctx,
        5,
        ConnectorInput(
            name="团队 MCP",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            secret=dm.KnowledgeConnectorSecret(token="mcp-tok"),
        ),
    )
    _meta, tools = await execu.reference_tools(
        ctx, 5, dm.KnowledgeRef(connector_id=mcp_conn.id, mode="all")
    )
    assert len(tools) == 3
    with pytest.raises(apperr.AppError) as exc:
        await execu.execute_reference_tool(
            ctx,
            5,
            dm.KnowledgeRef(connector_id=mcp_conn.id, mode="all"),
            "kb_write_document",
            None,
            "",
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    custom_conn = await svc.create_connector(
        ctx,
        5,
        ConnectorInput(
            name="我的飞书库",
            type="feishu_wiki",
            endpoint="https://feishu.example.com",
        ),
    )
    sources = await svc.list_connector_sources(ctx, 5, custom_conn.id)
    assert len(sources) == 1 and sources[0].id == "space-a"
    read, text = await execu.execute_reference_tool(
        ctx,
        5,
        dm.KnowledgeRef(
            connector_id=custom_conn.id, mode="allowlist", sources=["space-a"]
        ),
        "search_wiki",
        None,
        "",
    )
    assert "架构总览.docx" in text and len(read.evidences) == 1


async def test_mcp_allowed_tools_and_vendor_adapters(monkeypatch):
    last_retrieval_args = {"value": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        def reply(result: Any) -> httpx.Response:
            return json_response({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "initialize":
            return reply({"protocolVersion": "2024-11-05"})
        if method == "notifications/initialized":
            return httpx.Response(200, json={})
        if method == "tools/list":
            return reply(
                {
                    "tools": [
                        {
                            "name": "fetch-doc",
                            "description": "Fetch Feishu doc",
                            "annotations": {"readOnlyHint": False},
                        },
                        {
                            "name": "search-doc",
                            "description": "Search Feishu doc",
                            "annotations": {"readOnlyHint": False},
                        },
                        {
                            "name": "create-doc",
                            "description": "Create doc",
                            "annotations": {"readOnlyHint": False},
                        },
                        {
                            "name": "manage.search_file",
                            "description": "Search Tencent Docs",
                        },
                        {"name": "doc.delete_file", "description": "Delete Tencent Docs"},
                        {
                            "name": "ragflow_list_datasets",
                            "description": "List RAGFlow datasets",
                        },
                        {
                            "name": "ragflow_retrieval",
                            "description": "Retrieve chunks",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "question": {"type": "string"},
                                    "dataset_ids": {"type": "array"},
                                },
                            },
                        },
                    ]
                }
            )
        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            if name == "ragflow_list_datasets":
                payload = (
                    '{"datasets":[{"id":"ds-1","name":"星云网关","document_count":3},'
                    '{"id":"ds-2","name":"私有库","document_count":1}]}'
                )
            elif name == "ragflow_retrieval":
                last_retrieval_args["value"] = args
                payload = (
                    '{"chunks":[{"dataset_id":"ds-1","document_id":"doc-9",'
                    '"document_keyword":"01_星云网关_架构与规格.md","content":"管理端口为 18443"}]}'
                )
            else:
                payload = '{"ok":true}'
            return reply({"content": [{"type": "text", "text": payload}]})
        return httpx.Response(404)

    patch_mcp_transport(monkeypatch, handler)
    ids = iter(["v1", "v2", "v3"])
    svc = Service(MemoryConnectorStore(), new_id=lambda: next(ids))
    execu = Executor(svc)
    ctx = None

    feishu_conn = await svc.create_connector(
        ctx,
        9,
        ConnectorInput(
            name="飞书远程",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            config=dm.KnowledgeConnectorConfig(
                allowed_tools=["fetch-doc", "search-doc", "manage.search_file"]
            ),
        ),
    )
    _meta, tools = await execu.reference_tools(
        ctx, 9, dm.KnowledgeRef(connector_id=feishu_conn.id, mode="all")
    )
    assert len(tools) == 3
    for blocked in ("doc.delete_file", "create-doc"):
        with pytest.raises(apperr.AppError) as exc:
            await execu.execute_reference_tool(
                ctx,
                9,
                dm.KnowledgeRef(connector_id=feishu_conn.id, mode="all"),
                blocked,
                None,
                "",
            )
        assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    ragflow_conn = await svc.create_connector(
        ctx,
        9,
        ConnectorInput(
            name="RAGFlow",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            secret=dm.KnowledgeConnectorSecret(token="ragflow-key"),
        ),
    )
    sources = await svc.list_connector_sources(ctx, 9, ragflow_conn.id)
    assert len(sources) == 2
    assert sources[0].id == "ds-1" and sources[0].doc_count == 3
    ref = dm.KnowledgeRef(
        connector_id=ragflow_conn.id, mode="allowlist", sources=["ds-1"]
    )
    read, _ = await execu.execute_reference_tool(
        ctx, 9, ref, "ragflow_retrieval", {"question": "管理端口"}, ""
    )
    assert last_retrieval_args["value"]["dataset_ids"] == ["ds-1"]
    assert len(read.evidences) == 1
    assert read.evidences[0].source_id == "ds-1"
    assert read.evidences[0].file_name == "01_星云网关_架构与规格.md"


async def test_weknora_connector_read_only_scope_and_evidence():
    expected_key = "wk-user-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("X-API-Key") != expected_key:
            return httpx.Response(401, json={"error": "unauthorized " + expected_key})
        path = request.url.path
        if request.method == "GET" and path == "/api/v1/knowledge-bases":
            return json_response(
                {
                    "success": True,
                    "data": [
                        {"id": "kb-1", "name": "hhcortex-knowledge", "knowledge_count": 2},
                        {"id": "kb-2", "name": "team-docs", "knowledge_count": 1},
                    ],
                }
            )
        if (
            request.method == "POST"
            and path == "/api/v1/knowledge-bases/kb-2/hybrid-search"
        ):
            return json_response(
                {
                    "success": True,
                    "data": [
                        {
                            "id": "c-1",
                            "content": "demo-user",
                            "knowledge_id": "doc-2",
                            "chunk_index": 0,
                            "knowledge_title": "我是谁",
                            "knowledge_filename": "我是谁.md",
                            "score": 0.92,
                        }
                    ],
                }
            )
        if request.method == "GET" and path == "/api/v1/knowledge-bases/kb-2/knowledge":
            return json_response(
                {
                    "success": True,
                    "total": 1,
                    "data": [
                        {
                            "id": "doc-2",
                            "knowledge_base_id": "kb-2",
                            "title": "我是谁",
                            "file_name": "我是谁.md",
                        }
                    ],
                }
            )
        return httpx.Response(404)

    set_transport(handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "1")
    execu = Executor(svc)
    conn = await svc.create_connector(
        None,
        100,
        ConnectorInput(
            name="我的 WeKnora",
            type=dc.ConnectorTypeWeKnora,
            endpoint="https://wk.example.com/api/v1",
            secret=dm.KnowledgeConnectorSecret(token=expected_key),
        ),
    )
    assert conn.secret_enc == "" and conn.secret_configured
    assert conn.endpoint == "https://wk.example.com"

    check = await svc.check_connector(None, 100, conn.id, None)
    assert check.ok and len(check.sources) == 2 and len(check.tools) == 4
    assert await svc.list_connectors(200) == []
    other = await svc.check_connector(None, 200, conn.id, None)
    assert not other.ok

    ref = dm.KnowledgeRef(
        connector_id=conn.id, mode="allowlist", sources=["kb-2"]
    )
    with pytest.raises(apperr.AppError):
        await execu.execute_reference_tool(
            None,
            100,
            ref,
            WEKNORA_TOOL_SEARCH_KNOWLEDGE,
            {"query": "我是谁", "knowledge_base_ids": ["kb-1"]},
            "",
        )
    read, text = await execu.execute_reference_tool(
        None,
        100,
        ref,
        WEKNORA_TOOL_SEARCH_KNOWLEDGE,
        {"query": "我是谁"},
        "",
    )
    assert read.status == dc.KnowledgeStatusHit and len(read.evidences) == 1
    ev = read.evidences[0]
    assert ev.source_name == "team-docs"
    assert ev.file_name == "我是谁.md"
    assert ev.locator == "#chunk-0"
    assert ev.connection_id == conn.id
    assert "知识库「team-docs」 / 我是谁.md (#chunk-0)" in text
    assert f"[[knowledge:{ev.id}]]" in text

    catalog = await execu.build_catalog_xml(
        None,
        100,
        [ref],
        "chat",
        lambda c, tName: "kb_" + c.id + "__" + tName,
    )
    assert "kb-2" in catalog and "kb-1" not in catalog
    assert "我是谁.md" in catalog


# --- Legacy artifact lifecycle and security boundaries ---


async def test_legacy_artifact_submission_lifecycle_and_security():
    store = LegacyMemoryStore()
    fixed_now = dt.datetime(2026, 11, 27, 10, 0, 0, tzinfo=dt.UTC)
    seq = {"n": 0}

    def next_id() -> str:
        seq["n"] += 1
        return chr(ord("a") + seq["n"] - 1)

    svc = lc.LegacyService(store, new_id=next_id)
    svc.now = lambda: fixed_now

    store.runs["run-personal"] = dm.Run(
        id="run-personal",
        kind=dc.RunKindWorkspace,
        execution_context=dm.TelemetryContext(project_id=""),
    )
    store.runs["run-proj"] = dm.Run(
        id="run-proj",
        workflow_id="wf-1",
        execution_context=dm.TelemetryContext(project_id="proj-1", issue_id="iss-1"),
    )
    artifact = dm.Artifact(
        id="art-1",
        run_id="run-proj",
        node_id="node-doc",
        name=dc.KnowledgeArtifactBasename,
        content=(
            "---\n"
            'title: "Gateway Design"\n'
            "source: src-eng\n"
            "path: guides/gateway.md\n"
            "---\n\n"
            "Use mTLS for service calls."
        ),
    )
    store.artifacts[("run-proj", "art-1")] = artifact
    store.candidates = [
        dm.KnowledgeCandidate(artifact=artifact, project_id="proj-1")
    ]

    with pytest.raises(apperr.AppError) as exc:
        await svc.submit(
            lc.LegacySubmissionInput(run_id="run-personal", artifact_id="art-p"), "alice"
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    with pytest.raises(apperr.AppError) as exc:
        await svc.submit(
            lc.LegacySubmissionInput(run_id="run-missing", artifact_id="art-x"), "alice"
        )
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)
    with pytest.raises(apperr.AppError) as exc:
        await svc.submit(
            lc.LegacySubmissionInput(run_id="run-proj", artifact_id="art-missing"),
            "alice",
        )
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)

    original_run_header = store.run_header

    def fail_run_header(_run_id: str) -> Any:
        raise RuntimeError("db down")

    store.run_header = fail_run_header
    with pytest.raises(RuntimeError, match="db down"):
        await svc.submit(
            lc.LegacySubmissionInput(run_id="run-proj", artifact_id="art-1"), "alice"
        )
    store.run_header = original_run_header

    with pytest.raises(apperr.AppError) as exc:
        await svc.submit(lc.LegacySubmissionInput(content="   "), "alice")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    sub = await svc.submit(
        lc.LegacySubmissionInput(run_id="run-proj", artifact_id="art-1"), "alice"
    )
    assert (
        sub.title,
        sub.source,
        sub.path,
        sub.project_id,
        sub.issue_id,
        sub.workflow_id,
        sub.node_id,
    ) == (
        "Gateway Design",
        "src-eng",
        "guides/gateway.md",
        "proj-1",
        "iss-1",
        "wf-1",
        "node-doc",
    )
    cands = await svc.candidates("proj-1")
    assert len(cands) == 1 and cands[0].submission_id == sub.id

    with pytest.raises(apperr.AppError) as exc:
        await svc.submit(
            lc.LegacySubmissionInput(run_id="run-proj", artifact_id="art-1"), "alice"
        )
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)
    assert exc.value.fields.get("id") == sub.id

    rejected = await svc.reject(sub.id, "  needs detail  ", "reviewer")
    assert rejected.status == lc.KnowledgeSubmissionRejected
    assert rejected.review_note == "needs detail" and rejected.reviewed_by == "reviewer"
    edited = await svc.edit(
        sub.id,
        lc.LegacySubmissionEdit(
            title="Gateway Design v2",
            source="src-eng",
            path="guides\\gateway-v2.md",
            content="Updated mTLS notes.",
        ),
    )
    assert edited.status == lc.KnowledgeSubmissionPending
    assert edited.title == "Gateway Design v2" and edited.error == ""

    manual = await svc.submit(
        lc.LegacySubmissionInput(content="# Quick Note\n\nBody"), "alice"
    )
    assert manual.title == "Quick Note"
    assert len(await svc.submissions("proj-1", "")) == 1
    await svc.delete(manual.id)
    with pytest.raises(apperr.AppError) as exc:
        await svc.submission(manual.id)
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)

    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.UNAVAILABLE)
    store.settings = dm.KnowledgeSettings(
        enabled=True,
        url="https://kb.example.com/mcp",
        token="tok",
        write_enabled=False,
        project_sources={"proj-1": ["src-eng"]},
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    store.settings.write_enabled = True
    wrote = {"path": "", "content": ""}
    write_err = {"value": None}

    class StubClient:
        async def write_document(self, ctx, source, doc_path, content):
            wrote["path"] = doc_path
            wrote["content"] = content
            if write_err["value"] is not None:
                raise write_err["value"]
            return lc.LegacyWriteResult(
                source=source, path=doc_path, commit="commit-1"
            )

    svc.dial = lambda _settings: StubClient()

    await svc.edit(
        sub.id, lc.LegacySubmissionEdit(source="", path="guides/a.md")
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    await svc.edit(
        sub.id, lc.LegacySubmissionEdit(source="src-other", path="guides/a.md")
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    await svc.edit(
        sub.id, lc.LegacySubmissionEdit(source="src-eng", path="guides/bad.txt")
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    await svc.edit(
        sub.id,
        lc.LegacySubmissionEdit(
            title="Gateway Design v2",
            source="src-eng",
            path="guides\\gateway-v2.md",
        ),
    )
    write_err["value"] = RuntimeError("upstream disk full")
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    failed_item = await svc.submission(sub.id)
    assert failed_item.error == "upstream disk full"
    assert failed_item.status == lc.KnowledgeSubmissionPending

    write_err["value"] = None
    pub = await svc.publish(None, sub.id, "reviewer")
    assert pub.status == lc.KnowledgeSubmissionPublished
    assert pub.commit == "commit-1" and pub.error == ""
    assert pub.published_at == fixed_now
    assert wrote["path"] == "guides/gateway-v2.md"
    assert wrote["content"].startswith("# Gateway Design v2\n\n")

    with pytest.raises(apperr.AppError) as exc:
        await svc.edit(sub.id, lc.LegacySubmissionEdit(title="x"))
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)
    with pytest.raises(apperr.AppError) as exc:
        await svc.reject(sub.id, "no", "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)
    with pytest.raises(apperr.AppError) as exc:
        await svc.delete(sub.id)
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, sub.id, "reviewer")
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)


# --- OAuth gaps ---


class _FakeOAuthProvider:
    """In-process MCP gateway + OAuth AS double driven through MockTransport."""

    def __init__(self, base: str, *, omit_register_auth_method: bool = False) -> None:
        self.base = base.rstrip("/")
        self.omit_register_auth_method = omit_register_auth_method
        self.mcp_requests: list[dict[str, str]] = []
        self.resource_meta_hits = 0
        self.register_calls = 0
        self.token_calls = 0
        self.want_challenge = ""
        self.want_resource = ""
        self.want_redirect = ""
        self.token_basic_credentials: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/mcp":
            return self._serve_mcp(request)
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            self.resource_meta_hits += 1
            return json_response(
                {
                    "resource": self.base + "/mcp?company_from=xxx",
                    "authorization_servers": [self.base],
                    "scopes_supported": ["kb.read"],
                }
            )
        if path == "/.well-known/oauth-authorization-server":
            return json_response(
                {
                    "issuer": self.base,
                    "authorization_endpoint": self.base + "/authorize",
                    "token_endpoint": self.base + "/token",
                    "registration_endpoint": self.base + "/register",
                    "scopes_supported": ["kb.read"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                    "resource_indicators_supported": True,
                }
            )
        if path == "/register":
            body = json.loads(request.content or b"{}")
            self.register_calls += 1
            redirects = body.get("redirect_uris")
            if (
                not isinstance(redirects, list)
                or len(redirects) != 1
                or not str(redirects[0]).endswith("/api/knowledge/oauth/mcp/callback")
            ):
                return json_response({"error": "invalid_redirect_uri"}, status=400)
            payload: dict[str, Any] = {
                "client_id": "dcr-client",
                "client_secret": "dcr-secret",
            }
            if not self.omit_register_auth_method:
                payload["token_endpoint_auth_method"] = "client_secret_basic"
            return json_response(payload)
        if path == "/token":
            return self._serve_token(request)
        return httpx.Response(404)

    def _serve_mcp(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        method = body.get("method", "")
        req_id = body.get("id")
        query = request.url.query
        if isinstance(query, bytes):
            query = query.decode("utf-8")
        self.mcp_requests.append(
            {
                "method": method,
                "query": query,
                "auth": request.headers.get("authorization", ""),
                "session": request.headers.get("mcp-session-id", ""),
            }
        )
        auth = request.headers.get("authorization", "")
        if auth != "Bearer at-1":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer realm="mcp", resource_metadata="'
                        + self.base
                        + '/.well-known/oauth-protected-resource"'
                    )
                },
            )
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"protocolVersion": "2024-11-05"},
                },
                headers={
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": "sess-abc",
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if request.headers.get("mcp-session-id", "") != "sess-abc":
                return json_response({"error": "missing session"}, status=400)
            return json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "kb_search",
                                "description": "search",
                                "inputSchema": {"type": "object"},
                                "annotations": {"readOnlyHint": True},
                            }
                        ]
                    },
                }
            )
        if method == "tools/call":
            if request.headers.get("mcp-session-id", "") != "sess-abc":
                return json_response({"error": "missing session"}, status=400)
            text = json.dumps(
                {
                    "results": [
                        {
                            "source": "src-1",
                            "source_name": "规范",
                            "path": "a.md",
                            "title": "A",
                            "file_name": "a.md",
                            "start_line": 1,
                            "end_line": 3,
                        }
                    ]
                },
                ensure_ascii=False,
            )
            return json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}]},
                }
            )
        return httpx.Response(400)

    def _serve_token(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs((request.content or b"").decode("utf-8"))
        auth = request.headers.get("authorization", "")
        user = ""
        password = ""
        if auth.startswith("Basic "):
            decoded = base64.b64decode(auth[6:]).decode("utf-8", errors="replace")
            user, _, password = decoded.partition(":")
        if user != "dcr-client" or password != "dcr-secret":
            return json_response({"error": "invalid_client"}, status=401)
        if (
            form.get("grant_type", [""])[0] != "authorization_code"
            or form.get("code", [""])[0] != "code-1"
        ):
            return json_response({"error": "invalid_grant"}, status=400)
        verifier = form.get("code_verifier", [""])[0]
        digest = hashlib.sha256(verifier.encode("utf-8")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        if challenge != self.want_challenge:
            return json_response(
                {"error": "invalid_grant", "error_description": "pkce mismatch"},
                status=400,
            )
        if form.get("redirect_uri", [""])[0] != self.want_redirect:
            return json_response(
                {"error": "invalid_grant", "error_description": "redirect mismatch"},
                status=400,
            )
        if form.get("resource", [""])[0] != self.want_resource:
            return json_response(
                {"error": "invalid_target", "error_description": "resource mismatch"},
                status=400,
            )
        self.token_calls += 1
        return json_response(
            {
                "access_token": "at-1",
                "refresh_token": "rt-1",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        )


async def test_mcp_oauth_auto_flow_uses_discovery_dcr_and_session(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "knowledge-oauth-test-secret")
    monkeypatch.delenv("HHCORTEX_OAUTH_CIMD_ENABLED", raising=False)

    provider = _FakeOAuthProvider("https://provider.example.com")
    set_transport(provider.handle)
    patch_mcp_transport(monkeypatch, provider.handle)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "auto")
    endpoint = provider.base + "/mcp?company_from=xxx"
    connector = await svc.create_connector(
        None,
        7,
        ConnectorInput(
            name="团队 MCP",
            type=dc.ConnectorTypeMCP,
            endpoint=endpoint,
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": oauth.OAuthModeAuto}),
        ),
    )

    authorize_url, redirect_uri = await svc.start_oauth(
        None, 7, connector.id, "http://platform.example.com"
    )
    assert redirect_uri == "http://platform.example.com/api/knowledge/oauth/mcp/callback"
    parsed = urlsplit(authorize_url)
    query = parse_qs(parsed.query)
    assert parsed.path == "/authorize"
    assert query["response_type"][0] == "code"
    assert query["client_id"][0] == "dcr-client"
    assert query["code_challenge_method"][0] == "S256"
    challenge = query["code_challenge"][0]
    assert challenge != ""
    state = query["state"][0]
    assert 0 < len(state) < 120
    assert query["redirect_uri"][0] == redirect_uri
    assert query["resource"][0] == endpoint

    provider.want_challenge = challenge
    provider.want_resource = endpoint
    provider.want_redirect = redirect_uri
    assert await svc.complete_oauth_callback(None, "mcp", state, "code-1", "") == connector.id

    saved = store.items[connector.id]
    secret = crypto.open_secret(7, saved.id, saved.secret_enc)
    assert secret.token == "at-1" and secret.refresh_token == "rt-1"
    assert secret.oauth_client_id == "dcr-client"
    assert secret.oauth_client_secret == "dcr-secret"
    assert secret.oauth_token_url == provider.base + "/token"
    assert "company_from=xxx" in secret.oauth_resource
    expiry = oauth.parse_secret_expiry(secret.expires_at)
    assert expiry is not None and expiry > dt.datetime.now(dt.UTC)

    _meta, runtime = await svc.resolve_enabled_connector(7, connector.id)
    result = await runtime.call_tool(
        None, "kb_search", {"query": "x"}, SourceScope(mode="all")
    )
    assert result.status == dc.KnowledgeStatusHit

    saw_initialize = saw_tools_list = saw_call = False
    for req in provider.mcp_requests:
        if not req["auth"]:
            continue
        assert req["query"] == "company_from=xxx", req
        if req["method"] == "initialize":
            saw_initialize = True
        elif req["method"] == "tools/list":
            saw_tools_list = True
            assert req["session"] == "sess-abc"
            assert req["auth"] == "Bearer at-1"
        elif req["method"] == "notifications/initialized":
            assert req["session"] == "sess-abc"
        elif req["method"] == "tools/call":
            saw_call = True
            assert req["session"] == "sess-abc"
            assert req["auth"] == "Bearer at-1"
    assert saw_initialize and saw_tools_list and saw_call
    assert provider.resource_meta_hits > 0
    assert provider.register_calls == 1
    assert provider.token_calls == 1


async def test_mcp_oauth_401_refresh_retries_once(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "knowledge-oauth-401-secret")
    token_calls = {"n": 0}
    tools_calls = {"n": 0}
    call_auth: list[str] = []
    retry_auth: list[str] = []
    base = "https://provider-401.example.com"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            form = parse_qs((request.content or b"").decode("utf-8"))
            if (
                form.get("grant_type", [""])[0] != "refresh_token"
                or form.get("refresh_token", [""])[0] != "rt-1"
                or form.get("client_id", [""])[0] != "cid"
                or form.get("client_secret", [""])[0] != "csecret"
            ):
                return json_response({"error": "invalid_grant"}, status=400)
            token_calls["n"] += 1
            return json_response(
                {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600}
            )
        if path == "/mcp":
            body = json.loads(request.content or b"{}")
            method = body.get("method", "")
            req_id = body.get("id")
            if method == "initialize":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"protocolVersion": "2024-11-05"},
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Mcp-Session-Id": "s401",
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                return json_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "kb_search",
                                    "description": "search",
                                    "inputSchema": {"type": "object"},
                                    "annotations": {"readOnlyHint": True},
                                }
                            ]
                        },
                    }
                )
            if method == "tools/call":
                tools_calls["n"] += 1
                attempt = tools_calls["n"]
                auth = request.headers.get("authorization", "")
                if attempt == 1:
                    call_auth.append(auth)
                    return httpx.Response(
                        401,
                        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
                    )
                retry_auth.append(auth)
                text = json.dumps(
                    {
                        "results": [
                            {
                                "source": "s1",
                                "source_name": "规范",
                                "path": "a.md",
                                "title": "A",
                                "file_name": "a.md",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
                return json_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": text}]},
                    }
                )
        return httpx.Response(404)

    set_transport(handler)
    patch_mcp_transport(monkeypatch, handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "r401")
    expires_at = (
        dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        11,
        ConnectorInput(
            name="401 MCP",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-1",
                refresh_token="rt-1",
                expires_at=expires_at,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
                oauth_token_auth_method=oauth.OAuthAuthMethodPost,
            ),
        ),
    )
    _meta, runtime = await svc.resolve_enabled_connector(11, connector.id)
    result = await runtime.call_tool(
        None, "kb_search", {"query": "x"}, SourceScope(mode="all")
    )
    assert result.status == dc.KnowledgeStatusHit
    assert token_calls["n"] == 1
    assert call_auth == ["Bearer at-1"]
    assert retry_auth == ["Bearer at-2"]
    saved = store.items[connector.id]
    secret = crypto.open_secret(11, saved.id, saved.secret_enc)
    assert secret.token == "at-2" and secret.refresh_token == "rt-2"


def test_parse_token_response_shapes_and_secret_redaction(monkeypatch):
    top = oauth.parse_token_response(
        b'{"access_token":"at","refresh_token":"rt","expires_in":3600,"scope":"a b"}'
    )
    assert (top.access_token, top.refresh_token, top.expires_in, top.scope) == (
        "at",
        "rt",
        3600,
        "a b",
    )
    nested = oauth.parse_token_response(
        b'{"code":0,"data":{"access_token":"at2","refresh_token":"rt2","expires_in":7200}}'
    )
    assert (nested.access_token, nested.refresh_token, nested.expires_in) == (
        "at2",
        "rt2",
        7200,
    )
    for raw in (
        b'{"code":99991,"msg":"invalid refresh token"}',
        b'{"error":"invalid_grant","error_description":"expired"}',
        b'{"code":0}',
    ):
        with pytest.raises(RuntimeError):
            oauth.parse_token_response(raw)

    secret = dm.KnowledgeConnectorSecret(
        token="at-secret-value",
        refresh_token="rt-secret-value",
        oauth_client_secret="cs-secret-value",
        oauth_client_id="public-client-id",
    )
    text = (
        "Authorization: Bearer at-secret-value; refresh=rt-secret-value; "
        "client=cs-secret-value; access_token=at-secret-value; client_secret=cs-secret-value"
    )
    redacted = crypto.redact_secrets(text, secret)
    for leak in ("at-secret-value", "rt-secret-value", "cs-secret-value"):
        assert leak not in redacted
    err = oauth.oauth_upstream_error(
        RuntimeError("upstream rejected at-secret-value / rt-secret-value / cs-secret-value"),
        secret,
    )
    assert err is not None
    for leak in ("at-secret-value", "rt-secret-value", "cs-secret-value"):
        assert leak not in str(err)
    http_err = HTTPError(
        status_code=401,
        www_authenticate="Bearer leak-bearer",
        body='{"error":"invalid_token","access_token":"leak-at","refresh_token":"leak-rt","client_secret":"leak-cs"}',
    )
    for leak in ("leak-bearer", "leak-at", "leak-rt", "leak-cs"):
        assert leak not in str(http_err)


async def test_oauth_start_fails_closed_without_entropy(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-entropy")
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p1e")
    connector = await svc.create_connector(
        None,
        41,
        ConnectorInput(
            name="entropy",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": "https://mcp.example.com/token",
                    "oauthAuthorizeUrl": "https://mcp.example.com/authorize",
                    "oauthClientId": "cid",
                }
            ),
        ),
    )
    original = oauth.oauth_rand_reader
    monkeypatch.setattr(oauth, "oauth_rand_reader", lambda _n: b"")
    with pytest.raises(apperr.AppError) as exc:
        await svc.start_oauth(
            None, 41, connector.id, "http://platform.example.com"
        )
    assert is_app_err_kind(exc.value, apperr.Kind.UNAVAILABLE)
    assert not [
        p for p in svc.oauth_pending.values() if p.connector_id == connector.id
    ]
    monkeypatch.setattr(oauth, "oauth_rand_reader", original)
    await svc.start_oauth(None, 41, connector.id, "http://platform.example.com")


async def test_oauth_callback_rejects_changed_connector_endpoint(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p0-fingerprint")
    token_calls = {"n": 0}
    base = "https://provider-fp.example.com"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            token_calls["n"] += 1
            return json_response(
                {"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600}
            )
        return httpx.Response(404)

    set_transport(handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p0c")
    expires_at = (
        dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        23,
        ConnectorInput(
            name="P0 连接器",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp-a",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-old",
                refresh_token="rt-old",
                expires_at=expires_at,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
                oauth_token_auth_method=oauth.OAuthAuthMethodPost,
            ),
        ),
    )
    authorize_url, _ = await svc.start_oauth(
        None, 23, connector.id, "http://platform.example.com"
    )
    state = parse_qs(urlsplit(authorize_url).query)["state"][0]

    before = store.items[connector.id]
    edit_secret = crypto.open_secret(23, before.id, before.secret_enc)
    await svc.update_connector(
        None,
        23,
        connector.id,
        ConnectorInput(endpoint=base + "/mcp-b", secret=edit_secret),
    )
    with pytest.raises(so.OAuthCallbackError) as cb:
        await svc.complete_oauth_callback(None, "mcp", state, "code-1", "")
    assert cb.value.code == so.OAuthCallbackCodeConnectorChanged
    assert "oauth connector changed during authorization" in str(cb.value)
    assert token_calls["n"] == 0
    saved = store.items[connector.id]
    secret = crypto.open_secret(23, saved.id, saved.secret_enc)
    assert secret.token == "at-old" and secret.refresh_token == "rt-old"
    with pytest.raises(so.OAuthCallbackError):
        await svc.complete_oauth_callback(None, "mcp", state, "code-1", "")


async def test_oauth_callback_redacts_echoed_secrets(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-redact")
    recorded = {"verifier": ""}
    base = "https://provider-echo.example.com"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            form = parse_qs((request.content or b"").decode("utf-8"))
            verifier = form.get("code_verifier", [""])[0]
            code = form.get("code", [""])[0]
            recorded["verifier"] = verifier
            return json_response(
                {
                    "error": "invalid_grant",
                    "error_description": (
                        "rejected secret cs-echo-secret code "
                        + code
                        + " verifier "
                        + verifier
                    ),
                },
                status=400,
            )
        return httpx.Response(404)

    set_transport(handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p1f")
    connector = await svc.create_connector(
        None,
        42,
        ConnectorInput(
            name="redact",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                    "oauthClientId": "cid",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(oauth_client_secret="cs-echo-secret"),
        ),
    )
    authorize_url, _ = await svc.start_oauth(
        None, 42, connector.id, "http://platform.example.com"
    )
    state = parse_qs(urlsplit(authorize_url).query)["state"][0]
    auth_code = "code-echo-123"
    with pytest.raises(so.OAuthCallbackError) as cb:
        await svc.complete_oauth_callback(None, "mcp", state, auth_code, "")
    assert cb.value.code == so.OAuthCallbackCodeFailed
    verifier = recorded["verifier"]
    assert verifier != ""
    message = str(cb.value)
    for leak in ("cs-echo-secret", auth_code, verifier):
        assert leak not in message


async def test_oauth_connector_lock_lifecycle_and_release():
    svc = Service(MemoryConnectorStore(), new_id=lambda: "lock")
    key = svc.instance_key(1, "conn")
    lock1, _ = await svc._lock_acquire(key)
    assert key in svc._locks and svc._locks[key][1] == 1

    async def waiter() -> None:
        lock2, _ = await svc._lock_acquire(key)
        await svc._lock_release(key, lock2)

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert svc._locks[key][1] == 2
    await svc._lock_release(key, lock1)
    assert key in svc._locks and svc._locks[key][1] == 1
    await task
    assert key not in svc._locks


async def test_oauth_dcr_registration_survives_abandoned_callback(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-dcr-resume")
    monkeypatch.delenv("HHCORTEX_OAUTH_CIMD_ENABLED", raising=False)
    provider = _FakeOAuthProvider("https://provider-dcr.example.com")
    set_transport(provider.handle)
    patch_mcp_transport(monkeypatch, provider.handle)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p1a")
    connector = await svc.create_connector(
        None,
        31,
        ConnectorInput(
            name="DCR resume",
            type=dc.ConnectorTypeMCP,
            endpoint=provider.base + "/mcp?company_from=xxx",
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": oauth.OAuthModeAuto}),
        ),
    )
    first_url, _ = await svc.start_oauth(
        None, 31, connector.id, "http://platform.example.com"
    )
    assert provider.register_calls == 1
    saved = store.items[connector.id]
    secret = crypto.open_secret(31, saved.id, saved.secret_enc)
    assert secret.oauth_client_id == "dcr-client"
    assert secret.oauth_client_secret == "dcr-secret"
    assert secret.oauth_token_url == provider.base + "/token"
    assert secret.oauth_token_auth_method == oauth.OAuthAuthMethodBasic

    second_url, _ = await svc.start_oauth(
        None, 31, connector.id, "http://platform.example.com"
    )
    assert provider.register_calls == 1
    for raw in (first_url, second_url):
        query = parse_qs(urlsplit(raw).query)
        assert query["client_id"][0] == "dcr-client"


async def test_oauth_omitted_auth_method_falls_back_to_basic(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-basic-fallback")
    base = "https://provider-basic.example.com"
    state = {"token_calls": 0, "basics": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/mcp":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer resource_metadata="'
                        + base
                        + '/.well-known/oauth-protected-resource"'
                    )
                },
            )
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            return json_response(
                {"resource": base + "/mcp", "authorization_servers": [base]}
            )
        if path == "/.well-known/oauth-authorization-server":
            return json_response(
                {
                    "issuer": base,
                    "authorization_endpoint": base + "/authorize",
                    "token_endpoint": base + "/token",
                    "registration_endpoint": base + "/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                }
            )
        if path == "/register":
            return json_response(
                {"client_id": "basic-client", "client_secret": "basic-secret"}
            )
        if path == "/token":
            auth = request.headers.get("authorization", "")
            ok = auth.startswith("Basic ")
            user = password = ""
            if ok:
                decoded = base64.b64decode(auth[6:]).decode("utf-8", errors="replace")
                user, _, password = decoded.partition(":")
            state["token_calls"] += 1
            if ok:
                state["basics"].append(user + "|" + password)
            if not ok:
                return json_response(
                    {"error": "invalid_client", "error_description": "basic required"},
                    status=401,
                )
            return json_response(
                {"access_token": "at-basic", "refresh_token": "rt-basic", "expires_in": 3600}
            )
        return httpx.Response(404)

    set_transport(handler)
    patch_mcp_transport(monkeypatch, handler)
    store = MemoryConnectorStore()
    next_id = {"n": 0}

    def gen_id() -> str:
        next_id["n"] += 1
        return f"p1b{next_id['n']}"

    svc = Service(store, new_id=gen_id)
    connector = await svc.create_connector(
        None,
        32,
        ConnectorInput(
            name="basic fallback",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": oauth.OAuthModeAuto}),
        ),
    )
    authorize_url, _ = await svc.start_oauth(
        None, 32, connector.id, "http://platform.example.com"
    )
    state1 = parse_qs(urlsplit(authorize_url).query)["state"][0]
    await svc.complete_oauth_callback(None, "mcp", state1, "code-1", "")

    manual = await svc.create_connector(
        None,
        32,
        ConnectorInput(
            name="manual client",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeAuto,
                    "oauthClientId": "manual-client",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(oauth_client_secret="manual-secret"),
        ),
    )
    authorize_url2, _ = await svc.start_oauth(
        None, 32, manual.id, "http://platform.example.com"
    )
    state2 = parse_qs(urlsplit(authorize_url2).query)["state"][0]
    await svc.complete_oauth_callback(None, "mcp", state2, "code-1", "")

    assert state["token_calls"] == 2
    assert state["basics"] == ["basic-client|basic-secret", "manual-client|manual-secret"]


async def test_oauth_discovery_cache_follows_endpoint_change(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-discovery-cache")
    monkeypatch.delenv("HHCORTEX_OAUTH_CIMD_ENABLED", raising=False)
    provider_a = _FakeOAuthProvider("https://provider-a.example.com")
    provider_b = _FakeOAuthProvider("https://provider-b.example.com")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "provider-a.example.com":
            return provider_a.handle(request)
        return provider_b.handle(request)

    set_transport(handler)
    patch_mcp_transport(monkeypatch, handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p1d")
    connector = await svc.create_connector(
        None,
        34,
        ConnectorInput(
            name="cache move",
            type=dc.ConnectorTypeMCP,
            endpoint=provider_a.base + "/mcp",
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": oauth.OAuthModeAuto}),
        ),
    )
    first_url, _ = await svc.start_oauth(
        None, 34, connector.id, "http://platform.example.com"
    )
    assert urlsplit(first_url).hostname == "provider-a.example.com"
    a_hits, a_regs = provider_a.resource_meta_hits, provider_a.register_calls

    await svc.update_connector(
        None,
        34,
        connector.id,
        ConnectorInput(endpoint=provider_b.base + "/mcp", clear_secret=True),
    )
    second_url, _ = await svc.start_oauth(
        None, 34, connector.id, "http://platform.example.com"
    )
    assert urlsplit(second_url).hostname == "provider-b.example.com"
    assert provider_a.resource_meta_hits == a_hits
    assert provider_a.register_calls == a_regs
    assert provider_b.resource_meta_hits > 0


async def test_mcp_oauth_feishu_refresh_rotates_once_under_concurrency(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "knowledge-oauth-feishu-secret")
    base = "https://provider-feishu.example.com"
    state = {
        "token_calls": 0,
        "refresh_inputs": [],
        "uat_headers": [],
        "auth_headers": [],
        "current_at": "at-0",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            content_type = request.headers.get("content-type", "")
            try:
                body = json.loads(request.content or b"{}")
            except ValueError:
                return json_response({"code": 99991, "msg": "json body required"}, status=400)
            if not content_type.startswith("application/json") or body.get(
                "grant_type"
            ) != "refresh_token":
                return json_response(
                    {"code": 99991, "msg": "grant"}, status=400
                )
            refresh = str(body.get("refresh_token") or "")
            state["token_calls"] += 1
            n = state["token_calls"]
            state["refresh_inputs"].append(refresh)
            state["current_at"] = f"at-{n}"
            return json_response(
                {
                    "code": 0,
                    "access_token": f"at-{n}",
                    "refresh_token": f"rt-{n}",
                    "expires_in": 7200,
                }
            )
        if path == "/mcp":
            body = json.loads(request.content or b"{}")
            method = body.get("method", "")
            req_id = body.get("id")
            if method == "tools/call":
                state["uat_headers"].append(request.headers.get("x-lark-mcp-uat", ""))
                state["auth_headers"].append(request.headers.get("authorization", ""))
            if request.headers.get("x-lark-mcp-uat", "") != state["current_at"]:
                return httpx.Response(401)
            if method == "initialize":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"protocolVersion": "2024-11-05"},
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Mcp-Session-Id": "fs-session",
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                return json_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "kb_search",
                                    "description": "search",
                                    "inputSchema": {"type": "object"},
                                    "annotations": {"readOnlyHint": True},
                                }
                            ]
                        },
                    }
                )
            if method == "tools/call":
                text = json.dumps(
                    {
                        "results": [
                            {
                                "source": "s1",
                                "source_name": "飞书",
                                "path": "a.md",
                                "title": "A",
                                "file_name": "a.md",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
                return json_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": text}]},
                    }
                )
        return httpx.Response(404)

    set_transport(handler)
    patch_mcp_transport(monkeypatch, handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "fs")
    expires_at = (
        dt.datetime.now(dt.UTC) + dt.timedelta(seconds=10)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        9,
        ConnectorInput(
            name="飞书知识库",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModePreset,
                    "oauthPreset": "feishu",
                    "oauthTokenHeader": "X-Lark-MCP-UAT",
                    "oauthTokenPrefix": "",
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-0",
                refresh_token="rt-0",
                expires_at=expires_at,
                oauth_token_url=base + "/token",
                oauth_client_id="feishu-app",
                oauth_token_auth_method=oauth.OAuthAuthMethodJSON,
            ),
        ),
    )
    _meta, runtime = await svc.resolve_enabled_connector(9, connector.id)

    async def worker() -> None:
        result = await runtime.call_tool(
            None, "kb_search", {"query": "x"}, SourceScope(mode="all")
        )
        assert result.status == dc.KnowledgeStatusHit

    await asyncio.gather(*(worker() for _ in range(10)))
    assert state["token_calls"] == 1
    assert state["refresh_inputs"] == ["rt-0"]
    assert len(state["uat_headers"]) == 10
    assert all(h == "at-1" for h in state["uat_headers"])
    assert all(h == "" for h in state["auth_headers"])

    saved = store.items[connector.id]
    secret = crypto.open_secret(9, saved.id, saved.secret_enc)
    assert secret.token == "at-1" and secret.refresh_token == "rt-1"
    expiry = oauth.parse_secret_expiry(secret.expires_at)
    assert expiry is not None and expiry > dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)

    secret.expires_at = (
        dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    saved.secret_enc = crypto.seal_secret(9, saved.id, secret)
    store.put_knowledge_connector(saved)
    refreshed = await svc.ensure_valid_secret(None, 9, connector.id, False, "")
    assert refreshed.token == "at-2" and refreshed.refresh_token == "rt-2"
    assert state["token_calls"] == 2
    assert state["refresh_inputs"][1] == "rt-1"
    latest = store.items[connector.id]
    stored = crypto.open_secret(9, latest.id, latest.secret_enc)
    assert stored.token == "at-2" and stored.refresh_token == "rt-2"


async def test_oauth_ensure_valid_secret_waiting_races(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-expired-while-waiting")
    base = "https://provider-wait.example.com"
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            calls["n"] += 1
            return json_response(
                {"access_token": "at-refreshed", "refresh_token": "rt-refreshed", "expires_in": 3600}
            )
        return httpx.Response(404)

    set_transport(handler)
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p1w")
    expired = (
        dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        53,
        ConnectorInput(
            name="expired race",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="token-A",
                refresh_token="rt-A",
                expires_at=expired,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
                oauth_token_auth_method=oauth.OAuthAuthMethodPost,
            ),
        ),
    )
    key = svc.instance_key(53, connector.id)
    held, _ = await svc._lock_acquire(key)
    task = asyncio.create_task(svc.ensure_valid_secret(None, 53, connector.id, False, ""))
    await asyncio.sleep(0)
    saved = store.items[connector.id]
    other = crypto.open_secret(53, saved.id, saved.secret_enc)
    other.token = "token-B"
    other.expires_at = expired
    saved.secret_enc = crypto.seal_secret(53, saved.id, other)
    store.put_knowledge_connector(saved)
    await svc._lock_release(key, held)
    result = await task
    assert result.token == "at-refreshed"
    assert calls["n"] == 1

    # Another caller completes authorization while the lock is held; the fresh
    # token must be reused without trying to refresh.
    store2 = MemoryConnectorStore()
    svc2 = Service(store2, new_id=lambda: "p2w")
    connector2 = await svc2.create_connector(
        None,
        54,
        ConnectorInput(
            name="no refresh",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="token-A",
                expires_at=expired,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
            ),
        ),
    )
    key2 = svc2.instance_key(54, connector2.id)
    held2, _ = await svc2._lock_acquire(key2)
    task2 = asyncio.create_task(
        svc2.ensure_valid_secret(None, 54, connector2.id, False, "")
    )
    await asyncio.sleep(0)
    saved2 = store2.items[connector2.id]
    other2 = crypto.open_secret(54, saved2.id, saved2.secret_enc)
    other2.token = "token-authorized"
    other2.refresh_token = ""
    other2.expires_at = (
        dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    saved2.secret_enc = crypto.seal_secret(54, saved2.id, other2)
    store2.put_knowledge_connector(saved2)
    await svc2._lock_release(key2, held2)
    result2 = await task2
    assert result2.token == "token-authorized"


async def test_oauth_refresh_keeps_concurrent_connector_edits(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p0-refresh-vs-edit")
    base = "https://provider-edit.example.com"
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p0b")
    uid = 22
    expires_at = (
        dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        uid,
        ConnectorInput(
            name="P0 连接器",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-old",
                refresh_token="rt-old",
                expires_at=expires_at,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
                oauth_token_auth_method=oauth.OAuthAuthMethodPost,
            ),
        ),
    )
    new_name = "用户改名后的连接器"
    new_endpoint = base + "/mcp?company_from=edited"

    async def fake_refresh(_req: oauth.TokenRequest) -> oauth.TokenResponse:
        latest, ok = store.get_knowledge_connector(uid, connector.id)
        assert ok
        latest.name = new_name
        latest.endpoint = new_endpoint
        store.put_knowledge_connector(latest)
        return oauth.TokenResponse(
            access_token="at-refreshed", refresh_token="rt-refreshed", expires_in=3600
        )

    monkeypatch.setattr(so, "refresh_token", fake_refresh)
    secret = await svc.ensure_valid_secret(None, uid, connector.id, False, "")
    assert secret.token == "at-refreshed" and secret.refresh_token == "rt-refreshed"
    saved = store.items[connector.id]
    assert saved.name == new_name and saved.endpoint == new_endpoint
    opened = crypto.open_secret(uid, saved.id, saved.secret_enc)
    assert opened.token == "at-refreshed" and opened.refresh_token == "rt-refreshed"


async def test_oauth_refresh_does_not_clobber_concurrent_authorization(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p0-refresh-vs-auth")
    base = "https://provider-race.example.com"
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p0a")
    uid = 21
    expires_at = (
        dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        uid,
        ConnectorInput(
            name="P0 连接器",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                    "oauthClientId": "cid",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-old",
                refresh_token="rt-old",
                expires_at=expires_at,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
                oauth_token_auth_method=oauth.OAuthAuthMethodPost,
            ),
        ),
    )
    authorize_url, _ = await svc.start_oauth(
        None, uid, connector.id, "http://platform.example.com"
    )
    state = parse_qs(urlsplit(authorize_url).query)["state"][0]
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    calls = {"refresh": 0, "auth": 0}

    async def fake_refresh(_req: oauth.TokenRequest) -> oauth.TokenResponse:
        calls["refresh"] += 1
        refresh_started.set()
        await release_refresh.wait()
        return oauth.TokenResponse(
            access_token="at-refreshed", refresh_token="rt-refreshed", expires_in=3600
        )

    async def fake_exchange(_req: oauth.TokenRequest) -> oauth.TokenResponse:
        calls["auth"] += 1
        return oauth.TokenResponse(
            access_token="at-auth", refresh_token="rt-auth", expires_in=3600
        )

    monkeypatch.setattr(so, "refresh_token", fake_refresh)
    monkeypatch.setattr(so, "exchange_token", fake_exchange)

    refresh_task = asyncio.create_task(
        svc.ensure_valid_secret(None, uid, connector.id, False, "")
    )
    await refresh_started.wait()
    callback_task = asyncio.create_task(
        svc.complete_oauth_callback(None, "mcp", state, "code-1", "")
    )
    await asyncio.sleep(0)
    release_refresh.set()
    await refresh_task
    await callback_task

    saved = store.items[connector.id]
    secret = crypto.open_secret(uid, saved.id, saved.secret_enc)
    assert secret.token == "at-auth" and secret.refresh_token == "rt-auth"
    assert calls["refresh"] == 1 and calls["auth"] == 1


async def test_oauth_late_401_reuses_refreshed_token(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-late-401")
    base = "https://provider-late.example.com"
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p1c")
    uid = 33
    future = (
        dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    connector = await svc.create_connector(
        None,
        uid,
        ConnectorInput(
            name="late 401",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": base + "/token",
                    "oauthAuthorizeUrl": base + "/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-2",
                refresh_token="rt-2",
                expires_at=future,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
                oauth_client_secret="csecret",
                oauth_token_auth_method=oauth.OAuthAuthMethodPost,
            ),
        ),
    )

    async def fail_refresh(_req: oauth.TokenRequest) -> oauth.TokenResponse:
        raise AssertionError("late 401 must reuse refreshed token")

    monkeypatch.setattr(so, "refresh_token", fail_refresh)
    secret = await svc.ensure_valid_secret(None, uid, connector.id, True, "at-1")
    assert secret.token == "at-2" and secret.refresh_token == "rt-2"


async def test_oauth_start_rejects_rebase_after_endpoint_change(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p0-rebase-endpoint")
    monkeypatch.delenv("HHCORTEX_OAUTH_CIMD_ENABLED", raising=False)
    base = "https://provider-rebase.example.com"
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p0r")
    uid = 51
    connector = await svc.create_connector(
        None,
        uid,
        ConnectorInput(
            name="rebase",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": oauth.OAuthModeAuto}),
        ),
    )

    async def fake_discover(_ctx: Any, _saved: Any) -> so.DiscoveredOAuth:
        return so.DiscoveredOAuth(
            authorization_url=base + "/authorize",
            token_url=base + "/token",
            registration_url=base + "/register",
            token_auth_methods=["client_secret_basic"],
        )

    async def fake_register(
        _endpoint: str, _redirect: str, _name: str
    ) -> oauth_discovery.ClientRegistration:
        await svc.update_connector(
            None,
            uid,
            connector.id,
            ConnectorInput(endpoint=base + "/mcp?changed=1", clear_secret=True),
        )
        return oauth_discovery.ClientRegistration(
            client_id="dcr-client",
            client_secret="dcr-secret",
            token_endpoint_auth_method=oauth.OAuthAuthMethodBasic,
        )

    monkeypatch.setattr(svc, "_discover_oauth", fake_discover)
    monkeypatch.setattr(so, "register_client", fake_register)
    with pytest.raises(apperr.AppError) as exc:
        await svc.start_oauth(None, uid, connector.id, "http://platform.example.com")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    assert "oauth connector changed during authorization" in str(exc.value)

    saved = store.items[connector.id]
    secret = crypto.open_secret(uid, saved.id, saved.secret_enc)
    assert secret.oauth_client_id == "" and secret.oauth_client_secret == ""
    for key in ("oauthAuthorizeUrl", "oauthTokenUrl", "oauthClientId"):
        assert saved.config.extra.get(key, "") == ""
    assert not [
        p for p in svc.oauth_pending.values() if p.connector_id == connector.id
    ]


async def test_oauth_start_allows_concurrent_rename_during_dcr(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p0-rebase-rename")
    monkeypatch.delenv("HHCORTEX_OAUTH_CIMD_ENABLED", raising=False)
    base = "https://provider-rename.example.com"
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "p0rn")
    uid = 52
    connector = await svc.create_connector(
        None,
        uid,
        ConnectorInput(
            name="旧名",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": oauth.OAuthModeAuto}),
        ),
    )

    async def fake_discover(_ctx: Any, _saved: Any) -> so.DiscoveredOAuth:
        return so.DiscoveredOAuth(
            authorization_url=base + "/authorize",
            token_url=base + "/token",
            registration_url=base + "/register",
            token_auth_methods=["client_secret_basic"],
        )

    async def fake_register(
        _endpoint: str, _redirect: str, _name: str
    ) -> oauth_discovery.ClientRegistration:
        await svc.update_connector(
            None, uid, connector.id, ConnectorInput(name="授权期间改名")
        )
        return oauth_discovery.ClientRegistration(
            client_id="dcr-client",
            client_secret="dcr-secret",
            token_endpoint_auth_method=oauth.OAuthAuthMethodBasic,
        )

    monkeypatch.setattr(svc, "_discover_oauth", fake_discover)
    monkeypatch.setattr(so, "register_client", fake_register)
    await svc.start_oauth(None, uid, connector.id, "http://platform.example.com")
    saved = store.items[connector.id]
    assert saved.name == "授权期间改名"
    secret = crypto.open_secret(uid, saved.id, saved.secret_enc)
    assert secret.oauth_client_id == "dcr-client"
    assert secret.oauth_client_secret == "dcr-secret"
    assert saved.config.extra.get("oauthTokenUrl") == base + "/token"


async def test_oauth_start_config_write_keeps_concurrent_rename(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "p1-config-cas")

    class RenamingStore(MemoryConnectorStore):
        def update_knowledge_connector_config(
            self, owner_user_id: int, connector_id: str, expected: str, current: str
        ) -> bool:
            latest, ok = self.get_knowledge_connector(owner_user_id, connector_id)
            if ok:
                latest.name = "并发改名"
                self.put_knowledge_connector(latest)
            return super().update_knowledge_connector_config(
                owner_user_id, connector_id, expected, current
            )

    store = RenamingStore()
    svc = Service(store, new_id=lambda: "p1g")
    uid = 43
    connector = await svc.create_connector(
        None,
        uid,
        ConnectorInput(
            name="旧名称",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            config=dm.KnowledgeConnectorConfig(
                extra={
                    "oauthMode": oauth.OAuthModeCustom,
                    "oauthTokenUrl": "https://mcp.example.com/token",
                    "oauthAuthorizeUrl": "https://mcp.example.com/authorize",
                }
            ),
            secret=dm.KnowledgeConnectorSecret(
                oauth_client_id="cid", oauth_client_secret="csecret"
            ),
        ),
    )
    # The client id lives in the sealed secret only, so StartOAuth must add
    # oauthClientId to config_json and hit the config CAS.
    await svc.start_oauth(
        None, uid, connector.id, "http://platform.example.com"
    )
    saved = store.items[connector.id]
    assert saved.name == "并发改名"
    assert saved.endpoint == "https://mcp.example.com"
    assert saved.config.extra.get("oauthTokenUrl") != ""


# ---------------------------------------------------------------------------
# Remaining service CRUD and legacy MCP client scenarios
# ---------------------------------------------------------------------------


async def test_service_crud_update_disable_and_check_errors(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "svc-crud-extra-secret")
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "kc")
    ctx = None
    await svc.mark_usage_cited(ctx, 1, [])
    await svc.reset_usage(1, "")

    with pytest.raises(apperr.AppError) as exc:
        await svc.create_connector(
            ctx,
            1,
            ConnectorInput(
                name=" ",
                type=dc.ConnectorTypeMCP,
                endpoint="https://mcp.example.com",
            ),
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    created = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            id="kc-fixed",
            name="MCP One",
            type=dc.ConnectorTypeMCP,
            endpoint="https://mcp.example.com",
            secret=dm.KnowledgeConnectorSecret(token="tok-1"),
        ),
    )
    upd = await svc.update_connector(
        ctx,
        1,
        created.id,
        ConnectorInput(name="MCP Updated", clear_secret=True, enabled=False),
    )
    assert upd.secret_configured is False
    assert upd.enabled is False
    assert upd.name == "MCP Updated"
    with pytest.raises(apperr.AppError) as exc:
        await svc.resolve_enabled_connector(1, created.id)
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    chk = await svc.check_connector(ctx, 1, "", None)
    assert not chk.ok and chk.error != ""
    chk = await svc.check_connector(ctx, 1, "missing", None)
    assert not chk.ok and "不存在" in chk.error
    chk = await svc.check_connector(ctx, 1, "", ConnectorInput(type="nope"))
    assert not chk.ok
    # A saved connector with an inline override does not crash on validation.
    chk = await svc.check_connector(
        ctx,
        1,
        created.id,
        ConnectorInput(
            clear_secret=True, secret=dm.KnowledgeConnectorSecret(token="tok-2")
        ),
    )
    assert isinstance(chk.ok, bool)


async def test_legacy_check_sources_search_document_and_mcp_client(monkeypatch):
    api_token = "legacy-mcp-token-xyz"
    base = "https://legacy-mcp.example.com"
    state = {"last_auth": "", "bad_json": False, "upstream_err": False}

    def handler(request: httpx.Request) -> httpx.Response:
        state["last_auth"] = request.headers.get("authorization", "")
        if state["last_auth"] != "Bearer " + api_token:
            return httpx.Response(401)
        body = json.loads(request.content or b"{}")
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        def reply(result: Any) -> httpx.Response:
            return json_response({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "initialize":
            return reply({"protocolVersion": "2024-11-05"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return reply(
                {
                    "tools": [
                        {"name": "kb_list_sources"},
                        {"name": "kb_search"},
                        {"name": "kb_fetch"},
                        {"name": "kb_write_document"},
                    ]
                }
            )
        if method == "tools/call":
            if state["upstream_err"]:
                return httpx.Response(502)
            if state["bad_json"]:
                return reply(
                    {"content": [{"type": "text", "text": "{not-json"}]}
                )
            name = params.get("name", "")
            args = params.get("arguments") or {}
            payload = ""
            if name == "kb_list_sources":
                payload = json.dumps(
                    {
                        "sources": [
                            {"id": "src-eng", "name": "研发文档", "status": "ready", "doc_count": 10},
                            {"id": "src-sec", "name": "安全规范", "status": "ready", "doc_count": 2},
                        ]
                    },
                    ensure_ascii=False,
                )
            elif name == "kb_search":
                payload = json.dumps(
                    {
                        "query": args.get("query", ""),
                        "mode": "hybrid",
                        "results": [
                            {
                                "source": "src-eng",
                                "path": "guides/api.md",
                                "title": "API 规范",
                                "start_line": 1,
                                "end_line": 20,
                                "snippet": "Bearer auth",
                                "score": 0.9,
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            elif name == "kb_fetch":
                payload = json.dumps(
                    {
                        "source": "src-eng",
                        "path": "guides/api.md",
                        "start_line": 1,
                        "end_line": 2,
                        "line_count": 2,
                        "lines": [
                            {"number": 1, "text": "# API"},
                            {"number": 2, "text": "Details"},
                        ],
                    },
                    ensure_ascii=False,
                )
            elif name == "kb_write_document":
                payload = json.dumps(
                    {
                        "source": args.get("source", ""),
                        "path": args.get("path", ""),
                        "commit": "abc123",
                    },
                    ensure_ascii=False,
                )
            return reply({"content": [{"type": "text", "text": payload}]})
        return httpx.Response(404)

    patch_mcp_transport(monkeypatch, handler)
    lc.reset_legacy_clients_for_test()
    store = LegacyMemoryStore()
    svc = lc.LegacyService(store, new_id=lambda: "1")
    ctx = None

    chk = await svc.check(ctx, "", "")
    assert not chk.ok and chk.error != ""
    with pytest.raises(apperr.AppError) as exc:
        await svc.sources(ctx, "proj-1")
    assert is_app_err_kind(exc.value, apperr.Kind.UNAVAILABLE)
    with pytest.raises(apperr.AppError) as exc:
        await svc.search(ctx, "proj-1", "api", None)
    assert is_app_err_kind(exc.value, apperr.Kind.UNAVAILABLE)
    with pytest.raises(apperr.AppError) as exc:
        await svc.document(ctx, "proj-1", "src-eng", "guides/api.md", 1, 10)
    assert is_app_err_kind(exc.value, apperr.Kind.UNAVAILABLE)

    chk = await svc.check(ctx, base, "Bearer " + api_token)
    assert chk.ok and len(chk.sources) == 2 and len(chk.tools) == 4
    assert state["last_auth"] == "Bearer " + api_token

    await svc.update_settings(
        lc.LegacySettingsInput(
            enabled=True,
            url=base,
            token=api_token,
            default_sources=["src-eng", "src-sec"],
            project_sources={"proj-1": ["src-eng"]},
        ),
        "admin",
    )
    views = await svc.sources(ctx, "proj-1")
    assert len(views) == 2
    assert views[0].allowed and not views[1].allowed

    with pytest.raises(apperr.AppError) as exc:
        await svc.search(ctx, "proj-1", "   ", None)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await svc.search(ctx, "proj-1", "api", ["src-sec"])
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    search_out = await svc.search(ctx, "proj-1", "api", None)
    assert len(search_out.result.results) == 1
    assert search_out.sources == ["src-eng"]

    with pytest.raises(apperr.AppError) as exc:
        await svc.document(ctx, "proj-1", "", "a.md", 0, 0)
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await svc.document(ctx, "proj-1", "src-sec", "secret.md", 0, 0)
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
    doc = await svc.document(ctx, "proj-1", "src-eng", "guides/api.md", 1, 2)
    assert len(doc.lines) == 2 and doc.lines[0].text == "# API"

    state["bad_json"] = True
    with pytest.raises(apperr.AppError) as exc:
        await svc.document(ctx, "proj-1", "src-eng", "guides/api.md", 0, 0)
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    assert "无法解析" in str(exc.value)
    state["bad_json"] = False
    state["upstream_err"] = True
    chk = await svc.check(ctx, "", "")
    assert not chk.ok and chk.error != ""
    with pytest.raises(apperr.AppError) as exc:
        await svc.sources(ctx, "proj-1")
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    with pytest.raises(apperr.AppError) as exc:
        await svc.search(ctx, "proj-1", "api", None)
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)