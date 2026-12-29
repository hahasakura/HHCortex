"""Knowledge connector tests for native REST connectors."""

from __future__ import annotations

import httpx
import pytest
from test_knowledge_helpers import is_app_err_kind, json_response, set_transport

from hhcortex import apperr
from hhcortex.domain import models as dm
from hhcortex.knowledge import connector_common as cc
from hhcortex.knowledge.connector import ConnectorSpec, SourceScope
from hhcortex.knowledge.connector_weknora import (
    WEKNORA_TOOL_LIST_DOCUMENTS,
    WEKNORA_TOOL_LIST_KNOWLEDGE_BASES,
    WEKNORA_TOOL_READ_DOCUMENT,
    WEKNORA_TOOL_SEARCH_KNOWLEDGE,
    _parse_weknora_error_message,
    _summarize_chunk_range,
    new_weknora_factory,
    validate_outbound_weknora_url,
)


def test_weknora_validate_url_factory():
    f = new_weknora_factory()
    meta = f.meta()
    assert meta.type == "weknora" and meta.supports_sub_sources
    assert validate_outbound_weknora_url(" https://weknora.example.com/api/v1/#frag ") == "https://weknora.example.com"

    for raw in (
        "",
        "http://weknora\n.example.com",
        "ftp://weknora.example.com",
        "http://",
        "http://user:pass@weknora.example.com",
        "http://weknora.example.com?debug=1",
        "http://weknora.example.com?",
        "http://169.254.169.254",
        "http://100.64.0.1",
    ):
        with pytest.raises(apperr.AppError) as exc:
            validate_outbound_weknora_url(raw)
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID), raw

    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "https://wk.example.com", dm.KnowledgeConnectorConfig(timeout_sec=301),
            dm.KnowledgeConnectorSecret(token="k"), False,
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        f.validate_and_normalize(
            "https://wk.example.com", dm.KnowledgeConnectorConfig(), dm.KnowledgeConnectorSecret(), False
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    f.validate_and_normalize(
        "https://wk.example.com", dm.KnowledgeConnectorConfig(), dm.KnowledgeConnectorSecret(), True
    )
    with pytest.raises(apperr.AppError) as exc:
        f.new(ConnectorSpec(endpoint="https://wk.example.com"))
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    conn = f.new(
        ConnectorSpec(
            id="wk-1",
            endpoint="https://wk.example.com/api/v1",
            config=dm.KnowledgeConnectorConfig(timeout_sec=18),
            secret=dm.KnowledgeConnectorSecret(token="Bearer api-key-1"),
        )
    )
    assert conn.type() == "weknora"
    assert conn.http.timeout == 18.0


def test_weknora_error_message_parsing():
    cases = [
        ("", "Bad Gateway"),
        ('{"error":"bad api key"}', "bad api key"),
        ('{"error":{"message":"nested msg"}}', "nested msg"),
        ('{"message":"top msg"}', "top msg"),
        ("upstream gateway error", "upstream gateway error"),
    ]
    for raw, want in cases:
        assert _parse_weknora_error_message(502, raw.encode()) == want


async def test_weknora_tools_search_partial_failure_pagination_and_read():
    api_key = "wk-secret-key-99"
    fail = {"kbs": False, "kb2": False, "all_search": False, "docs": False}
    meta_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if (
            request.headers.get("X-API-Key") != api_key
            or request.headers.get("X-Tenant-ID") != "tenant-7"
            or request.headers.get("X-Cfg") != "cfg-v"
        ):
            return httpx.Response(401)
        if request.method == "GET" and path == "/api/v1/knowledge-bases":
            if fail["kbs"]:
                return httpx.Response(500, json={"error": "down " + api_key})
            return json_response(
                {
                    "success": True,
                    "data": [
                        {"id": "kb-1", "name": "KB One", "knowledge_count": 2},
                        {"id": "kb-2", "name": "KB Two", "knowledge_count": 3},
                    ],
                }
            )
        if request.method == "POST" and path == "/api/v1/knowledge-bases/kb-1/hybrid-search":
            if fail["all_search"]:
                return httpx.Response(502)
            return json_response(
                {
                    "success": True,
                    "data": [
                        {"id": "c1", "content": "chunk one", "knowledge_id": "doc-1", "chunk_index": 2, "score": 0.7},
                        {"id": "c2", "content": "chunk zero", "knowledge_id": "doc-1", "chunk_index": 1, "score": 0.9},
                    ],
                }
            )
        if request.method == "POST" and path == "/api/v1/knowledge-bases/kb-2/hybrid-search":
            if fail["all_search"] or fail["kb2"]:
                return httpx.Response(500, text='{"message":"kb-2 error"}')
            return json_response(
                {
                    "success": True,
                    "data": [
                        {"id": "c3", "content": "kb2 hit", "knowledge_id": "doc-2", "chunk_index": 0, "score": 0.8}
                    ],
                }
            )
        if request.method == "GET" and path == "/api/v1/knowledge-bases/kb-1/knowledge":
            if fail["docs"]:
                return httpx.Response(502)
            if request.url.params.get("keyword") == "none":
                return json_response({"success": True, "total": 0, "data": None})
            return json_response(
                {
                    "success": True,
                    "total": 1,
                    "data": [
                        {"id": "doc-1", "knowledge_base_id": "kb-1", "title": "Spec", "file_name": "spec.md"}
                    ],
                }
            )
        if request.method == "GET" and path == "/api/v1/knowledge/doc-1":
            meta_calls["n"] += 1
            return json_response(
                {
                    "success": True,
                    "data": {"id": "doc-1", "knowledge_base_id": "kb-1", "title": "Spec", "file_name": "spec.md"},
                }
            )
        if request.method == "GET" and path == "/api/v1/chunks/doc-1":
            page = request.url.params.get("page")
            if page == "1":
                return json_response(
                    {
                        "success": True,
                        "total": 3,
                        "data": [
                            {"id": "c0", "content": "Alpha intro", "chunk_index": 0},
                            {"id": "c1", "content": "Beta Go Auth", "chunk_index": 1},
                        ],
                    }
                )
            if page == "2":
                return json_response(
                    {
                        "success": True,
                        "total": 3,
                        "data": [{"id": "c2", "content": "Gamma Go End", "chunk_index": 2}],
                    }
                )
            return json_response({"success": True, "total": 3, "data": []})
        return httpx.Response(404)

    set_transport(handler)
    try:
        conn = new_weknora_factory().new(
            ConnectorSpec(
                id="kc-wk",
                endpoint="https://wk.example.com",
                config=dm.KnowledgeConnectorConfig(
                    headers={"X-Cfg": "cfg-v"},
                    extra={"tenantId": "tenant-7"},
                ),
                secret=dm.KnowledgeConnectorSecret(token=api_key),
            )
        )
        all_scope = SourceScope(mode="all")

        fail["kbs"] = True
        chk = await conn.check(None)
        assert not chk.ok and api_key not in chk.error
        with pytest.raises(RuntimeError):
            await conn.call_tool(None, WEKNORA_TOOL_LIST_KNOWLEDGE_BASES, {}, all_scope)
        fail["kbs"] = False
        chk = await conn.check(None)
        assert chk.ok and len(chk.sources) == 2
        empty_kb = await conn.call_tool(
            None,
            WEKNORA_TOOL_LIST_KNOWLEDGE_BASES,
            {},
            SourceScope(mode="allowlist", sources=["missing"]),
        )
        assert empty_kb.status == "无匹配"

        with pytest.raises(apperr.AppError) as exc:
            await conn.call_tool(None, WEKNORA_TOOL_SEARCH_KNOWLEDGE, {}, all_scope)
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

        search_res = await conn.call_tool(
            None,
            WEKNORA_TOOL_SEARCH_KNOWLEDGE,
            {"query": "chunk", "knowledge_base_id": "kb-1", "limit": 1},
            all_scope,
        )
        assert search_res.hits == 1 and "chunk zero" in search_res.text

        fail["kb2"] = True
        partial = await conn.call_tool(
            None,
            WEKNORA_TOOL_SEARCH_KNOWLEDGE,
            {"query": "chunk", "sources": ["kb-1", "kb-2"]},
            all_scope,
        )
        assert partial.status == "部分完成" and partial.warning and partial.hits == 2
        fail["kb2"] = False

        fail["all_search"] = True
        with pytest.raises(apperr.AppError) as exc:
            await conn.call_tool(None, WEKNORA_TOOL_SEARCH_KNOWLEDGE, {"query": "chunk"}, all_scope)
        assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
        fail["all_search"] = False

        with pytest.raises(apperr.AppError) as exc:
            await conn.call_tool(None, WEKNORA_TOOL_LIST_DOCUMENTS, None, all_scope)
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
        with pytest.raises(apperr.AppError) as exc:
            await conn.call_tool(
                None,
                WEKNORA_TOOL_LIST_DOCUMENTS,
                {"knowledge_base_id": "kb-2"},
                SourceScope(mode="allowlist", sources=["kb-1"]),
            )
        assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)
        empty_docs = await conn.call_tool(
            None,
            WEKNORA_TOOL_LIST_DOCUMENTS,
            {"knowledge_base_id": "kb-1", "keyword": "none", "page": -1, "page_size": 999},
            all_scope,
        )
        assert empty_docs.status == "无匹配"
        fail["docs"] = True
        with pytest.raises(RuntimeError):
            await conn.call_tool(
                None, WEKNORA_TOOL_LIST_DOCUMENTS, {"knowledge_base_id": "kb-1"}, all_scope
            )
        fail["docs"] = False

        with pytest.raises(apperr.AppError) as exc:
            await conn.call_tool(None, WEKNORA_TOOL_READ_DOCUMENT, None, all_scope)
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
        read_res = await conn.call_tool(
            None,
            WEKNORA_TOOL_READ_DOCUMENT,
            {"path": "doc-1", "offset": 1, "limit": 2, "query": "go"},
            SourceScope(mode="allowlist", sources=["kb-1"]),
        )
        assert read_res.hits == 2 and len(read_res.evidences) == 1
        assert read_res.evidences[0].locator == "#chunk-1..#chunk-2"

        empty_read = await conn.call_tool(
            None,
            WEKNORA_TOOL_READ_DOCUMENT,
            {"knowledge_id": "doc-1", "offset": -1, "limit": 500, "query": "no-such-word"},
            all_scope,
        )
        assert empty_read.status == "无匹配" and meta_calls["n"] == 1

        assert _summarize_chunk_range([]) == ""
        assert _summarize_chunk_range([{"chunk_index": 5}]) == "#chunk-5"
        with pytest.raises(apperr.AppError) as exc:
            await conn.call_tool(None, "unknown", None, all_scope)
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    finally:
        cc.native_http_transport_factory = None


async def test_weknora_redirect_cross_origin_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})

    set_transport(handler)
    try:
        conn = new_weknora_factory().new(
            ConnectorSpec(
                id="wk-redirect",
                endpoint="https://wk.example.com",
                secret=dm.KnowledgeConnectorSecret(token="tok"),
            )
        )
        with pytest.raises(Exception, match="跨源重定向"):
            await conn.list_sources(None)
    finally:
        cc.native_http_transport_factory = None