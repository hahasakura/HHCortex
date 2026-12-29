"""Core knowledge connector, usage, adapter and service endpoint tests."""

from __future__ import annotations

import ipaddress
import json
import time

import httpx
import pytest
from test_knowledge_helpers import (
    MemoryConnectorStore,
    MemoryUsageStore,
    is_app_err_kind,
    json_response,
    set_transport,
)

from hhcortex import apperr
from hhcortex.domain import models as dm
from hhcortex.knowledge import connector_common as cc
from hhcortex.knowledge import crypto, rules
from hhcortex.knowledge.connector import (
    ConnectorError,
    Registry,
    SourceScope,
    clip_text,
    normalize_header_map,
    truncate_runes,
)
from hhcortex.knowledge.connector_common import (
    NativeReadDocParams,
    build_read_document_result,
    extract_keyword_snippet,
    extract_read_doc_id,
    extract_search_kb_ids,
    is_always_blocked_ip,
    is_blocked_connector_ip,
    is_local_or_private_host,
    new_native_http_client,
    new_native_http_client_with_policy,
    normalize_extra_map,
    paginate_slice,
    parse_bool_extra,
    split_document_chunks,
    strip_token_prefix,
    validate_connector_endpoint_ip,
    validate_native_base_url,
)
from hhcortex.knowledge.evidence import extract_evidences_with_rule
from hhcortex.knowledge.service import ConnectorInput, Service, same_connector_endpoint
from hhcortex.knowledge.tool_adapter import (
    TOOL_ROLE_READ,
    enrich_read_evidences,
    resolve_knowledge_tool_rule,
)
from hhcortex.knowledge.usage import UsageCounter, with_usage_caller


def test_ssrf_ip_boundaries_and_local_host_detection(monkeypatch):
    always_blocked = [
        "169.254.169.254",
        "fe80::1",
        "100.64.0.1",
        "100.100.100.200",
        "198.18.0.1",
        "64:ff9b::1",
        "0.0.0.0",
        "224.0.0.1",
        "ff02::1",
    ]
    assert is_always_blocked_ip(None)
    for raw in always_blocked:
        ip = ipaddress.ip_address(raw)
        assert is_always_blocked_ip(ip)
        assert is_blocked_connector_ip(ip, True)
        assert is_blocked_connector_ip(ip, False)

    for raw in ("10.0.0.1", "172.16.0.1", "192.168.1.1", "fc00::1"):
        ip = ipaddress.ip_address(raw)
        assert not is_blocked_connector_ip(ip, True)
        assert is_blocked_connector_ip(ip, False)

    for raw in ("127.0.0.1", "::1"):
        ip = ipaddress.ip_address(raw)
        assert not is_blocked_connector_ip(ip, True)
        monkeypatch.setenv("HHCORTEX_KNOWLEDGE_OAUTH_INSECURE", "")
        assert is_blocked_connector_ip(ip, False)
        monkeypatch.setenv("HHCORTEX_KNOWLEDGE_OAUTH_INSECURE", "1")
        assert not is_blocked_connector_ip(ip, False)

    for raw in ("8.8.8.8", "93.184.216.34", "2001:4860:4860::8888"):
        ip = ipaddress.ip_address(raw)
        assert not is_blocked_connector_ip(ip, False)
        assert not is_blocked_connector_ip(ip, True)

    with pytest.raises(apperr.AppError) as exc:
        validate_connector_endpoint_ip("://bad", True, "MCP")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError):
        validate_connector_endpoint_ip("http://169.254.169.254/latest", True, "MCP")
    validate_connector_endpoint_ip("https://93.184.216.34/mcp", False, "MCP")

    cases = [
        ("", False),
        ("localhost:8080", True),
        ("host.docker.internal", True),
        ("[::1]:27124", True),
        ("192.168.1.5", True),
        ("169.254.169.254", False),
        ("example.com", False),
    ]
    for host, want in cases:
        assert is_local_or_private_host(host) is want


async def test_native_http_client_redirect_limit_and_validation(monkeypatch):
    with pytest.raises(apperr.AppError):
        new_native_http_client_with_policy(0, "://bad", False, True)
    with pytest.raises(apperr.AppError):
        new_native_http_client_with_policy(0, "http://169.254.169.254", False, True)
    with pytest.raises(apperr.AppError):
        new_native_http_client_with_policy(0, "https://example.com", True, True)
    client = new_native_http_client_with_policy(0, "https://127.0.0.1:27124", True, True)
    assert client.timeout == cc.NATIVE_DEFAULT_TIMEOUT
    assert client.allow_local_insecure_tls is True

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ok-1":
            return httpx.Response(302, headers={"Location": "/ok-2"})
        if request.url.path == "/ok-2":
            return httpx.Response(200, text="ok")
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        return httpx.Response(404)

    set_transport(handler)
    try:
        monkeypatch.setenv("HHCORTEX_KNOWLEDGE_OAUTH_INSECURE", "1")
        plain = new_native_http_client(5.0, "https://127.0.0.1:9000", False)
        resp = await plain.get("https://127.0.0.1:9000/ok-1")
        assert resp.status_code == 200
        assert resp.text == "ok"
        with pytest.raises(Exception, match="重定向次数超过"):
            await plain.get("https://127.0.0.1:9000/loop")
        await plain.close()
    finally:
        cc.native_http_transport_factory = None


def test_common_native_helpers_chunking_and_snippets():
    with pytest.raises(apperr.AppError):
        validate_native_base_url("", "", "Test")
    assert validate_native_base_url("https://kb.example.com/v1/#frag", "", "Test") == "https://kb.example.com/v1"

    assert strip_token_prefix("Token abc") == "abc"
    assert parse_bool_extra({"flag": "YES"}, "flag", False)
    assert not parse_bool_extra({"flag": "0"}, "flag", True)
    assert parse_bool_extra(None, "flag", True)
    assert normalize_extra_map({" ": "v", "k": " "}) is None

    assert extract_search_kb_ids({"sources": ["s1"]}) == ["s1"]
    assert extract_read_doc_id({"doc_id": "d-9"}) == "d-9"
    assert extract_read_doc_id(None) == ""

    assert split_document_chunks("  ", 10) == []
    huge_text = "Para1\r\n\r\nPara2\n\nLineA\nLineB\nVeryLongWord1234567890"
    chunks = split_document_chunks(huge_text, 10)
    assert len(chunks) >= 4

    res = build_read_document_result(
        NativeReadDocParams(
            connection_id="c-1",
            source_id="src-1",
            source_name="Docs",
            document_id="doc-1",
            file_name="guide.md",
            content="Alpha beta\n\nGamma delta",
            offset=-3,
            limit=100,
            query="alpha beta",
            extra_fields={"url": "https://example.com/guide"},
            started=time.monotonic(),
        )
    )
    assert res.hits == 1
    assert "https://example.com/guide" in res.text

    paged, total, page, ps = paginate_slice([1, 2, 3], 5, 0)
    assert (total, page, ps) == (3, 5, 20)
    assert paged == []

    assert extract_keyword_snippet("", "q", 10) == ""
    long_text = "a" * 40 + "TargetKeyword" + "b" * 40
    snip = extract_keyword_snippet(long_text, "targetkeyword", 20)
    assert snip.startswith("…") and snip.endswith("…") and "Target" in snip
    assert extract_keyword_snippet("short text", "missing", 5) == "short…"


def test_usage_rule_mcp_server_and_registry():
    rule = rules.usage_rule()
    assert rule.id == "agentflow-knowledge-usage"
    assert rule.priority == 50
    assert "[[knowledge:<id>]]" in rule.content

    default_def = rules.mcp_server_definition("https://host.example.com/", "", "", "", "tok-1")
    assert default_def.id == "agentflow-knowledge"
    assert default_def.url == "https://host.example.com" + rules.PROXY_PATH
    assert default_def.headers["Authorization"] == "Bearer tok-1"
    custom = rules.mcp_server_definition("https://host.example.com", "srv-9", "Custom", "Desc", "tok-2")
    assert (custom.id, custom.name, custom.description) == ("srv-9", "Custom", "Desc")

    reg = Registry()
    reg.register(None)
    assert reg.types() == []
    assert reg.factory("missing") is None

    empty_allow = SourceScope(mode="allowlist")
    with pytest.raises(ConnectorError):
        empty_allow.filter_ids(None)
    allow = SourceScope(mode="allowlist", sources=["s1", "s2"])
    assert allow.filter_ids(None) == ["s1", "s2"]
    with pytest.raises(ConnectorError):
        SourceScope(mode="allowlist", sources=["s1"]).filter_ids(["s2"])

    assert clip_text("  hello world  ", 5) == "hello…"
    assert truncate_runes("abcdef", 3) == "abc…"
    assert normalize_header_map({" ": "v"}) is None


def test_crypto_seal_open_and_cross_user_isolation(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "unit-test-master-secret")
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    secret = dm.KnowledgeConnectorSecret(
        auth_type="api_key",
        token="sk-secret-123",
        headers={"X-Custom": "val-999"},
    )
    sealed = crypto.seal_secret(11, "conn-1", secret)
    assert sealed.startswith(crypto.CONNECTOR_SECRET_PREFIX)
    assert "sk-secret-123" not in sealed
    opened = crypto.open_secret(11, "conn-1", sealed)
    assert opened.token == "sk-secret-123"
    assert opened.headers["X-Custom"] == "val-999"
    with pytest.raises(crypto.SecretError):
        crypto.open_secret(22, "conn-1", sealed)
    redacted = crypto.redact_secrets("Bearer sk-secret-123 / val-999", secret)
    assert "sk-secret-123" not in redacted and "val-999" not in redacted

    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "")
    monkeypatch.setenv("HHCORTEX_KNOWLEDGE_SECRET_KEY", "")
    monkeypatch.setenv("SESSION_SECRET", "")
    with pytest.raises(crypto.SecretError):
        crypto.seal_secret(11, "conn-1", secret)


async def test_usage_counter_ignores_probe_and_deduplicates_documents():
    store = MemoryUsageStore()
    import datetime as dt

    counter = UsageCounter(store)
    fixed_now = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.UTC)
    counter.now = lambda: fixed_now

    await counter.record_execution(
        None,
        7,
        dm.KnowledgeRead(origin="catalog_probe", server_id="conn-1", tool="list_documents"),
        None,
    )
    assert len(store.deltas) == 0

    await counter.record_execution(
        None,
        7,
        dm.KnowledgeRead(
            origin="model_tool",
            server_id="conn-1",
            tool="search_knowledge",
            evidences=[
                dm.KnowledgeEvidence(source_id="kb1", source_name="规范库", document_id="doc-1", title="架构文档"),
                dm.KnowledgeEvidence(source_id="kb1", source_name="规范库", document_id="doc-1", title="架构文档"),
                dm.KnowledgeEvidence(source_id="kb1", source_name="规范库", document_id="doc-2", file_name="faq.md"),
            ],
        ),
        None,
    )
    await counter.record_execution(
        None,
        7,
        dm.KnowledgeRead(
            origin="model_tool",
            server_id="conn-1",
            tool="read_document",
            read_full=True,
            targets=["doc-3"],
        ),
        None,
    )
    await counter.record_execution(
        None,
        7,
        dm.KnowledgeRead(origin="model_tool", server_id="conn-1", tool="read_document", read_full=True),
        RuntimeError("timeout"),
    )

    summary = await counter.summary(
        [dm.KnowledgeConnector(id="conn-1", name="我的知识库", type="weknora")], 7, "", 20
    )
    assert summary.total_calls == 3
    assert summary.total_document_calls == 3
    assert len(summary.connectors) == 1
    c = summary.connectors[0]
    assert (c.connector_name, c.connector_type) == ("我的知识库", "weknora")
    assert (c.call_count, c.search_count, c.read_count, c.error_count, c.document_hit_count) == (
        3,
        1,
        1,
        1,
        3,
    )
    assert len(summary.documents) == 3


async def test_usage_counter_caller_context_events_and_mark_cited():
    store = MemoryUsageStore()
    counter = UsageCounter(store)
    ctx = with_usage_caller(
        {},
        dm.KnowledgeUsageCaller(
            kind="sop",
            workflow_id="wf-1",
            workflow_name="需求交付",
            run_id="run-9",
            agent_id="dev",
            agent_name="研发角色",
        ),
    )
    read = dm.KnowledgeRead(
        id="read-xyz",
        origin="model_tool",
        server_id="conn-1",
        tool="search_knowledge",
        query="路由",
        evidences=[
            dm.KnowledgeEvidence(source_id="kb1", document_id="doc-1", title="路由规范", cited=True),
            dm.KnowledgeEvidence(source_id="kb1", document_id="doc-2", title="未引用文档", cited=False),
        ],
        cited=True,
    )
    await counter.record_execution(ctx, 7, read, None)
    await counter.mark_cited(ctx, 7, [read])

    assert len(store.cited) == 1
    assert store.cited[0][1].document_id == "doc-1"
    assert store.cited[0][1].read_id == "read-xyz"

    page = await counter.events(
        [dm.KnowledgeConnector(id="conn-1", name="飞书知识库", type="feishu")],
        7,
        dm.KnowledgeUsageEventFilter(),
    )
    assert page.total == 2 and len(page.items) == 2
    assert page.items[0].connector_name == "飞书知识库"
    assert page.items[0].caller.workflow_name == "需求交付"
    assert page.items[0].query == "路由"


def test_tool_adapter_enrich_and_custom_rules():
    read = dm.KnowledgeRead(
        id="r1",
        server_id="conn_1",
        tool="get_content",
        status="unstructured",
    )
    rule = resolve_knowledge_tool_rule(None, "get_content")
    enrich_read_evidences(read, "# 架构设计评审\n正文内容...", {"file_id": "abc_99"}, rule, None, "conn_1")
    assert len(read.evidences) == 1
    assert read.evidences[0].title == "架构设计评审"
    assert read.evidences[0].document_id == "abc_99"

    extra = {
        "tool_rules": json.dumps(
            [
                {"tool": "custom_read", "role": "read", "docIdArgs": ["page_key"]},
                {
                    "tool": "custom_search",
                    "role": "search",
                    "listKeys": ["entries"],
                    "docIdKeys": ["page_key"],
                    "titleKeys": ["page_title"],
                },
            ]
        )
    }
    custom_read = resolve_knowledge_tool_rule(extra, "custom_read")
    assert custom_read.role == TOOL_ROLE_READ
    custom_search = resolve_knowledge_tool_rule(extra, "custom_search")
    _, evs, is_json, count = extract_evidences_with_rule(
        '{"entries":[{"page_key":"pk_1","page_title":"自定义知识库文档"}]}',
        "conn_custom",
        custom_search,
    )
    assert is_json and count == 1 and len(evs) == 1
    assert evs[0].document_id == "pk_1"
    assert evs[0].title == "自定义知识库文档"


def test_same_connector_endpoint():
    cases = [
        ("", "", True),
        ("https://example.com/tenant/a?version=1", "https://example.com/tenant/a?version=1", True),
        (" https://example.com/tenant/a ", "https://example.com/tenant/a", True),
        ("HTTPS://EXAMPLE.COM/tenant/a", "https://example.com/tenant/a", True),
        ("https://example.com/tenant/a#one", "https://example.com/tenant/a#two", True),
        ("https://example.com/tenant/a", "http://example.com/tenant/a", False),
        ("https://example.com/tenant/a", "https://other.example.com/tenant/a", False),
        ("https://example.com/tenant/a", "https://example.com:8443/tenant/a", False),
        ("https://example.com/tenant/a", "https://example.com/tenant/b", False),
        ("https://example.com/tenant/%61", "https://example.com/tenant/a", False),
        ("https://example.com/tenant/a?tenant=one", "https://example.com/tenant/a?tenant=two", False),
        ("https://example.com/tenant/a?a=1&b=2", "https://example.com/tenant/a?b=2&a=1", False),
        ("https://example.com/tenant/a", "https://example.com/tenant/a?", False),
        ("", "https://example.com/tenant/a", False),
        ("://bad", "https://example.com/tenant/a", False),
    ]
    for a, b, want in cases:
        assert same_connector_endpoint(a, b) is want, (a, b)


async def test_saved_credentials_require_unchanged_endpoint(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "endpoint-test-secret")
    uid = 41
    endpoint = "https://example.com/tenant/a?version=1"

    async def new_service():
        store = MemoryConnectorStore()
        svc = Service(store, new_id=lambda: "endpoint_guard")
        conn = await svc.create_connector(
            None,
            uid,
            ConnectorInput(
                name="endpoint guard",
                type="mcp",
                endpoint=endpoint,
                secret=dm.KnowledgeConnectorSecret(token="saved-secret"),
            ),
        )
        return svc, conn.id

    svc, cid = await new_service()
    before = svc.store.items[cid]
    updated = await svc.update_connector(None, uid, cid, ConnectorInput(endpoint=endpoint))
    after = svc.store.items[cid]
    assert updated.secret_configured
    assert after.secret_enc == before.secret_enc

    for changed in (
        "https://example.com/tenant/b?version=1",
        "https://example.com/tenant/a?version=2",
        "https://example.com/tenant/a?version=1&",
    ):
        svc, cid = await new_service()
        with pytest.raises(apperr.AppError) as exc:
            await svc.update_connector(None, uid, cid, ConnectorInput(endpoint=changed))
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
        assert "重新填写凭据" in str(exc.value)
        saved = svc.store.items[cid]
        assert saved.endpoint == endpoint and saved.secret_configured and saved.secret_enc != ""

    svc, cid = await new_service()
    res = await svc.check_connector(
        None, uid, cid, ConnectorInput(endpoint="https://example.com/tenant/b?version=1")
    )
    assert not res.ok and "重新填写凭据" in res.error

    svc, cid = await new_service()
    updated = await svc.update_connector(
        None,
        uid,
        cid,
        ConnectorInput(endpoint="https://example.com/tenant/b?version=1", clear_secret=True),
    )
    saved = svc.store.items[cid]
    assert not updated.secret_configured and not saved.secret_configured and saved.secret_enc == ""


async def test_service_crud_nil_usage_and_check_overrides(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "service-crud-secret")
    store = MemoryConnectorStore()
    svc = Service(store, new_id=lambda: "conn_1")
    assert svc.usage is None
    assert svc.usage_counter() is None
    # A service without a store-side usage recorder does not crash summary.
    summary = await svc.usage_summary(1, "", 10)
    assert summary.total_calls == 0
    events = await svc.usage_events(1, dm.KnowledgeUsageEventFilter())
    assert events.total == 0 and events.items == []

    created = await svc.create_connector(
        None,
        1,
        ConnectorInput(name="Plain", type="mcp", endpoint="https://example.com/mcp"),
    )
    assert created.id == "mcp-conn_1"
    listed = await svc.list_connectors(1)
    assert [c.id for c in listed] == ["mcp-conn_1"]
    assert await svc.get_connector(2, "mcp-conn_1") is None
    with pytest.raises(apperr.AppError) as exc:
        await svc.create_connector(
            None,
            1,
            ConnectorInput(
                name="Dup", type="mcp", endpoint="https://example.com/mcp", id="mcp-conn_1"
            ),
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    with pytest.raises(apperr.AppError) as exc:
        await svc.create_connector(
            None,
            1,
            ConnectorInput(name="Bad", type="no_such_type", endpoint="https://example.com"),
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    await svc.delete_connector(1, "mcp-conn_1")
    assert await svc.get_connector(1, "mcp-conn_1") is None
    with pytest.raises(apperr.AppError) as exc:
        await svc.delete_connector(1, "mcp-conn_1")
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)
    with pytest.raises(apperr.AppError) as exc:
        await svc.update_connector(None, 1, "mcp-conn_1", ConnectorInput(name="x"))
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)


async def test_service_check_connector_http_override(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "service-check-secret")
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response({"success": True, "data": [{"id": "kb-1", "name": "KB One", "knowledge_count": 2}]})

    set_transport(handler)
    try:
        store = MemoryConnectorStore()
        svc = Service(store, new_id=lambda: "wk-1")
        conn = await svc.create_connector(
            None,
            1,
            ConnectorInput(
                name="WeKnora",
                type="weknora",
                endpoint="https://wk.example.com/api/v1",
                secret=dm.KnowledgeConnectorSecret(token="secret-key"),
            ),
        )
        assert conn.endpoint == "https://wk.example.com"
        res = await svc.check_connector(None, 1, conn.id, None)
        assert res.ok and len(res.sources) == 1 and res.sources[0].id == "kb-1"
        assert res.to_wire()["ok"] is True
    finally:
        cc.native_http_transport_factory = None