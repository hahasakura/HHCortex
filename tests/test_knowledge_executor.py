"""Evidence collection, executor and debug log tests."""

from __future__ import annotations

import json
import logging

import pytest
from test_knowledge_helpers import MemoryConnectorStore, is_app_err_kind

from hhcortex import apperr
from hhcortex.domain import models as dm
from hhcortex.knowledge import debug_log
from hhcortex.knowledge.connector import (
    CallResult,
    CheckResult,
    ConnectorError,
    ConnectorSpec,
    Registry,
    Source,
    SourceScope,
)
from hhcortex.knowledge.evidence import (
    arg_int,
    arg_string_list,
    extract_catalog_base_ids,
    extract_catalog_titles,
    extract_evidences,
    extract_evidences_with_rule,
)
from hhcortex.knowledge.executor import Executor
from hhcortex.knowledge.service import ConnectorInput, Service
from hhcortex.knowledge.tool_adapter import KnowledgeToolRule
from hhcortex.mcpclient import Tool


def test_extract_evidences_arrays_chunks_custom_rules_and_markdown():
    arr_json = json.dumps(
        [
            {
                "source_id": "conn-9::kb-1",
                "document_id": "doc-1",
                "title": "Doc 1",
                "start_line": 10,
                "end_line": 25,
            },
            {"document_id": "doc-2", "file_name": "b.md", "locator": "section 3"},
        ]
    )
    targets, evs, is_json, count = extract_evidences(arr_json, "default-conn")
    assert is_json and count == 2 and len(evs) == 2 and len(targets) == 2
    assert evs[0].connection_id == "conn-9" and evs[0].locator == "L10-L25"
    assert evs[1].locator == "section 3"

    collapsed_json = json.dumps(
        {
            "source_id": "kb-1",
            "document_id": "doc-7",
            "title": "Full Doc",
            "chunks": [{"chunk_index": 1}, {"chunk_index": 3}],
        }
    )
    _, col_evs, _, col_count = extract_evidences(collapsed_json, "c1")
    assert col_count == 2 and len(col_evs) == 1
    assert col_evs[0].locator == "#chunk-1..#chunk-3"
    _, empty_evs, _, empty_count = extract_evidences('{"document_id":"d","chunks":[]}', "c1")
    assert empty_count == 0 and empty_evs == []
    expanded = json.dumps(
        {
            "source_id": "kb-1",
            "chunks": [
                {"document_id": "d1", "chunk_index": 0},
                {"document_id": "d2", "chunk_index": 2},
            ],
        }
    )
    _, exp_evs, _, exp_count = extract_evidences(expanded, "c1")
    assert exp_count == 2 and len(exp_evs) == 2
    assert exp_evs[0].document_id == "d1" and exp_evs[1].locator == "#chunk-2"

    rule = KnowledgeToolRule(
        list_keys=["entries"],
        doc_id_keys=["custom_doc"],
        title_keys=["custom_title"],
        file_name_keys=["custom_file"],
        source_id_keys=["custom_src"],
    )
    nested = json.dumps(
        {
            "data": {
                "entries": [
                    {
                        "custom_src": "s1",
                        "custom_doc": "d9",
                        "custom_title": "T9",
                        "custom_file": "f9.md",
                    }
                ]
            }
        }
    )
    _, rule_evs, _, rule_count = extract_evidences_with_rule(nested, "c1", rule)
    assert rule_count == 1 and len(rule_evs) == 1
    assert rule_evs[0].source_id == "s1"
    assert rule_evs[0].document_id == "d9"
    assert rule_evs[0].file_name == "f9.md"

    md_raw = (
        "# 1. First Heading\n## 2) Sub Heading\n- **标题：** 架构总览\n"
        "- 文件：arch.md\n- [[knowledge:ev_1]] ignored"
    )
    md_targets, md_evs, md_is_json, _ = extract_evidences(md_raw, "c1")
    assert not md_is_json and md_evs == [] and len(md_targets) == 4
    assert md_targets[0] == "First Heading" and md_targets[3] == "arch.md"
    t_empty, _, _, c_empty = extract_evidences("   ", "c1")
    assert t_empty == [] and c_empty == -1

    titles = extract_catalog_titles(
        '{"knowledge_bases":[{"name":"KB1","description":"Core docs"}]}', 5
    )
    assert len(titles) == 1 and "KB1 (Core docs)" in titles[0]
    plain = extract_catalog_titles("- Item A\n2. Item B\n{skip}", 5)
    assert plain == ["Item A", "Item B"]
    base_ids = extract_catalog_base_ids(
        '{"knowledge_bases":[{"id":"kb-a"},{"id":"kb-a"},{"id":"kb-b"}]}', 5
    )
    assert base_ids == ["kb-a", "kb-b"]
    assert len(arg_string_list("a,b")) == 2
    assert arg_string_list("") == []
    assert arg_int(42, 0) == 42 and arg_int("bad", 7) == 7


class CatalogConnector:
    def __init__(self) -> None:
        self.typ = ""
        self.tool_list: list[Tool] = []
        self.sources: list[Source] = []
        self.text = ""
        self.err: Exception | None = None

    def type(self) -> str:
        return self.typ

    async def check(self, ctx=None) -> CheckResult:
        return CheckResult(ok=True)

    async def list_sources(self, ctx=None) -> list[Source]:
        if self.err is not None:
            raise self.err
        return list(self.sources)

    async def tools(self, ctx=None) -> list[Tool]:
        if self.err is not None:
            raise self.err
        return list(self.tool_list)

    async def call_tool(self, ctx, tool, args, scope: SourceScope) -> CallResult:
        if self.err is not None:
            raise self.err
        from hhcortex.domain import knowledge_ref

        return CallResult(
            status="命中",
            text=self.text,
            citeable=not knowledge_ref.is_knowledge_catalog_tool(tool),
        )


class CatalogFactory:
    def __init__(self, typ: str, conn: CatalogConnector) -> None:
        self.typ = typ
        self.conn = conn

    def meta(self) -> dm.ConnectorTypeMeta:
        return dm.ConnectorTypeMeta(type=self.typ, name=self.typ)

    def validate_and_normalize(self, endpoint, cfg, secret, _has_existing):
        return endpoint, cfg, secret

    def new(self, _spec: ConnectorSpec):
        self.conn.typ = self.typ
        return self.conn


async def test_executor_tool_may_write_disabled_and_catalog_branches(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "executor-test-secret")
    nil_exec = Executor(None)
    assert nil_exec.service() is None
    nil_exec.reset_catalog_cache_for_test()
    with pytest.raises(ConnectorError):
        await nil_exec.reference_tools(None, 1, dm.KnowledgeRef(connector_id="c", mode="all"))
    with pytest.raises(ConnectorError):
        await nil_exec.execute_reference_tool(
            None, 1, dm.KnowledgeRef(connector_id="c", mode="all"), "t", None, ""
        )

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

    docs = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(id="c-docs", name="Docs", type="docs_only", endpoint="https://a.example"),
    )
    src = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(id="c-src", name="Src", type="sources_only", endpoint="https://b.example"),
    )
    default = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(id="c-def", name="Def", type="default_only", endpoint="https://c.example"),
    )
    disabled = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            id="c-dis", name="Dis", type="default_only", endpoint="https://d.example", enabled=False
        ),
    )

    ref_docs = dm.KnowledgeRef(connector_id=docs.id, mode="all")
    assert not await execu.tool_may_write(ctx, 1, ref_docs, "")
    assert await execu.tool_may_write(ctx, 1, ref_docs, "write_doc")
    assert await execu.tool_may_write(
        ctx, 1, dm.KnowledgeRef(connector_id="missing", mode="all"), "delete_file"
    )

    with pytest.raises(apperr.AppError) as exc:
        await execu.execute_reference_tool(
            ctx,
            1,
            dm.KnowledgeRef(connector_id=disabled.id, mode="all"),
            "custom_search",
            None,
            "",
        )
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    cat_read, _cat_text = await execu.execute_reference_tool(
        ctx, 1, ref_docs, "list_documents", None, ""
    )
    assert cat_read.evidences == []

    read, text = await execu.execute_reference_tool(
        ctx,
        1,
        dm.KnowledgeRef(connector_id=default.id, mode="all"),
        "custom_search",
        None,
        "",
    )
    assert read.status == "命中"
    assert f"[[knowledge:{read.id}]]" in text

    catalog_xml = await execu.build_catalog_xml(
        ctx,
        1,
        [
            ref_docs,
            dm.KnowledgeRef(connector_id=src.id, mode="all"),
            dm.KnowledgeRef(connector_id=default.id, mode="all"),
        ],
        "all",
        None,
    )
    assert "Guide A" in catalog_xml and "Space X" in catalog_xml
    assert "Default Source" in catalog_xml
    assert "<bound_knowledge_bases>" in catalog_xml
    assert catalog_xml.endswith("</bound_knowledge_bases>")


def test_debug_log_redacts_secrets_and_records_filter_reasons(monkeypatch, caplog):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "debug-log-test-secret")
    monkeypatch.setenv("HHCORTEX_KNOWLEDGE_DEBUG", "true")
    secret = dm.KnowledgeConnectorSecret(token="super-secret-token-value")
    spec = ConnectorSpec(
        id="dbg",
        owner_user_id=1,
        name="Feishu Debug",
        type="mcp",
        endpoint="https://mcp.example.com",
        secret=secret,
    )
    with caplog.at_level(logging.INFO):
        debug_log.log_knowledge_mcp_tools(
            spec,
            3,
            1,
            ["feishu_mutate(readOnlyHint=false)", "feishu_write(destructiveHint)"],
            None,
        )
        debug_log.log_knowledge_debug_call(
            spec,
            "model_tool",
            "feishu_search",
            SourceScope(mode="all"),
            {"query": "Airtrain", "leak": "super-secret-token-value"},
            CallResult(
                status="命中",
                text='{"results":[{"title":"Airtrain.md"}]}',
                hits=1,
            ),
            None,
        )
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "knowledge-mcp-tools" in text
    assert "feishu_mutate(readOnlyHint=false)" in text
    assert "feishu_write(destructiveHint)" in text
    assert "knowledge-debug-call" in text
    assert '"query":"Airtrain"' in text
    assert "Airtrain.md" in text
    assert "super-secret-token-value" not in text