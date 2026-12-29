"""Knowledge repository, secret CAS and usage tests."""

from __future__ import annotations

import datetime as dt
import json
import os
import time

import pytest

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo.knowledge import connector_config_equal, reset_prune_clock


@pytest.fixture(autouse=True)
def _fresh_prune_clock():
    reset_prune_clock()
    yield
    reset_prune_clock()


async def test_knowledge_connector_repo_owner_isolation() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        u1 = models.KnowledgeConnector(
            id="conn-u1",
            owner_user_id=101,
            name="Alice WeKnora",
            type=constants.ConnectorTypeWeKnora,
            endpoint="http://weknora-a:8080",
            config=models.KnowledgeConnectorConfig(timeout_sec=20),
            secret_enc="v1:sealed-alice",
            enabled=True,
        )
        u2 = models.KnowledgeConnector(
            id="conn-u2",
            owner_user_id=202,
            name="Bob MCP",
            type=constants.ConnectorTypeMCP,
            endpoint="http://mcp-b:9090/mcp",
            secret_enc="v1:sealed-bob",
            enabled=True,
        )
        await knowledge.put_knowledge_connector(u1)
        await knowledge.put_knowledge_connector(u2)

        list1 = await knowledge.list_knowledge_connectors(101) or []
        assert len(list1) == 1
        stored = list1[0]
        assert stored.id == "conn-u1"
        assert stored.secret_configured is True
        assert stored.secret_enc == "v1:sealed-alice"
        assert stored.config.timeout_sec == 20
        assert await knowledge.list_knowledge_connectors(999) == []

        assert await knowledge.get_knowledge_connector(101, "conn-u2") is None
        assert await knowledge.delete_knowledge_connector(101, "conn-u2") is False

        # Cross-user ID collision overwrite must be refused.
        hijack = models.KnowledgeConnector(
            id=u1.id,
            owner_user_id=202,
            name=u1.name,
            type=u1.type,
            endpoint=u1.endpoint,
            config=u1.config,
            secret_enc=u1.secret_enc,
            enabled=u1.enabled,
        )
        with pytest.raises(ValueError, match="belongs to another user"):
            await knowledge.put_knowledge_connector(hijack)

        # Same-owner update preserves created_at and clears the secret.
        created = (await knowledge.get_knowledge_connector(101, "conn-u1")).created_at
        u1.enabled = False
        u1.secret_enc = ""
        await knowledge.put_knowledge_connector(u1)
        updated = await knowledge.get_knowledge_connector(101, "conn-u1")
        assert updated is not None
        assert updated.enabled is False
        assert updated.secret_configured is False and updated.secret_enc == ""
        assert updated.created_at == created

        disabled = models.KnowledgeConnector(
            id="conn-u1-disabled",
            owner_user_id=101,
            name="Disabled Initially",
            type=constants.ConnectorTypeMCP,
            endpoint="http://disabled.local/mcp",
            enabled=False,
        )
        await knowledge.put_knowledge_connector(disabled)
        got = await knowledge.get_knowledge_connector(101, "conn-u1-disabled")
        assert got is not None and got.enabled is False
        await knowledge.delete_knowledge_connector(101, "conn-u1-disabled")

        assert await knowledge.delete_knowledge_connector(101, "conn-u1") is True
        assert await knowledge.get_knowledge_connector(101, "conn-u1") is None

        # A blank id is rejected with the expected error.
        with pytest.raises(ValueError, match="knowledge connector id is required"):
            await knowledge.put_knowledge_connector(
                models.KnowledgeConnector(owner_user_id=101)
            )
    finally:
        await st.close()


async def test_knowledge_connector_secret_cas() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        conn = models.KnowledgeConnector(
            id="cas-conn",
            owner_user_id=77,
            name="CAS",
            type=constants.ConnectorTypeMCP,
            endpoint="http://mcp.example.com/mcp",
            secret_enc="v1:old",
            enabled=True,
        )
        await knowledge.put_knowledge_connector(conn)

        assert (
            await knowledge.update_knowledge_connector_secret(
                77, "cas-conn", "v1:stale", "v1:new"
            )
            is False
        )
        got = await knowledge.get_knowledge_connector(77, "cas-conn")
        assert got is not None and got.secret_enc == "v1:old"

        assert (
            await knowledge.update_knowledge_connector_secret(
                77, "cas-conn", "v1:old", "v1:new"
            )
            is True
        )
        got = await knowledge.get_knowledge_connector(77, "cas-conn")
        assert got is not None
        assert got.secret_enc == "v1:new" and got.secret_configured is True
        assert got.name == "CAS" and got.endpoint == conn.endpoint

        # A wrong owner never updates.
        assert (
            await knowledge.update_knowledge_connector_secret(
                88, "cas-conn", "v1:new", "v1:hijack"
            )
            is False
        )
        latest = await knowledge.get_knowledge_connector(77, "cas-conn")
        assert latest is not None and latest.secret_enc == "v1:new"

        with pytest.raises(ValueError, match="knowledge connector id is required"):
            await knowledge.update_knowledge_connector_secret(77, "  ", "", "")
    finally:
        await st.close()


async def test_knowledge_connector_config_cas() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        conn = models.KnowledgeConnector(
            id="cas-config",
            owner_user_id=77,
            name="Config CAS",
            type=constants.ConnectorTypeMCP,
            endpoint="http://mcp.example.com/mcp",
            config=models.KnowledgeConnectorConfig(
                timeout_sec=20, extra={"oauthMode": "custom"}
            ),
            secret_enc="v1:old",
            enabled=True,
        )
        await knowledge.put_knowledge_connector(conn)
        current = await knowledge.get_knowledge_connector(77, "cas-config")
        assert current is not None
        expected = json.dumps(
            current.config.to_wire(), ensure_ascii=False, separators=(",", ":")
        )

        assert (
            await knowledge.update_knowledge_connector_config(
                77, "cas-config", '{"timeoutSec":1}', '{"timeoutSec":30}'
            )
            is False
        )
        got = await knowledge.get_knowledge_connector(77, "cas-config")
        assert got is not None and got.config.timeout_sec == 20

        nxt = json.dumps(
            models.KnowledgeConnectorConfig(
                timeout_sec=45,
                extra={
                    "oauthMode": "custom",
                    "oauthTokenUrl": "http://mcp.example.com/token",
                },
            ).to_wire(),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        assert (
            await knowledge.update_knowledge_connector_config(
                77, "cas-config", expected, nxt
            )
            is True
        )
        got = await knowledge.get_knowledge_connector(77, "cas-config")
        assert got is not None
        assert got.config.timeout_sec == 45
        assert got.config.extra["oauthTokenUrl"] == "http://mcp.example.com/token"
        assert got.name == conn.name
        assert got.endpoint == conn.endpoint
        assert got.secret_enc == "v1:old"

        # A missing row and a blank id never update.
        assert (
            await knowledge.update_knowledge_connector_config(77, "absent", "{}", "{}")
            is False
        )
        with pytest.raises(ValueError, match="knowledge connector id is required"):
            await knowledge.update_knowledge_connector_config(77, "  ", "{}", "{}")
    finally:
        await st.close()


def test_connector_config_equal_normalization() -> None:
    cases = [
        (
            "key order",
            '{"timeoutSec":20,"extra":{"oauthMode":"custom"}}',
            '{"extra":{"oauthMode":"custom"},"timeoutSec":20}',
            True,
        ),
        ("null and empty object", "null", "{}", True),
        ("missing body", "", "{}", True),
        (
            "empty collections",
            '{"extra":{},"defaultSources":[],"headers":{}}',
            "{}",
            True,
        ),
        ("value mismatch", '{"timeoutSec":20}', '{"timeoutSec":21}', False),
        ("type mismatch", '{"timeoutSec":20}', '{"timeoutSec":"20"}', False),
        (
            "extra value mismatch",
            '{"extra":{"oauthMode":"custom"}}',
            '{"extra":{"oauthMode":"auto"}}',
            False,
        ),
        ("invalid stored json", "{", "{}", False),
        ("invalid expected json", "{}", "{", False),
    ]
    for name, stored, expected, want in cases:
        assert connector_config_equal(stored, expected) is want, name


async def test_knowledge_usage_repo_counts_and_isolation() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        t1 = dt.datetime(2026, 11, 25, 10, 0, 0)
        t2 = t1 + dt.timedelta(minutes=1)

        await knowledge.record_knowledge_usage(
            101,
            models.KnowledgeUsageDelta(
                connector_id="conn-a",
                search=1,
                called_at=t1,
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="kb1",
                        source_name="研发规范",
                        document_id="doc-1",
                        title="部署指南",
                        search_hit=1,
                    ),
                    models.KnowledgeDocumentUsageDelta(
                        source_id="kb1",
                        source_name="研发规范",
                        document_id="doc-2",
                        title="排障手册",
                        search_hit=1,
                    ),
                ],
            ),
        )
        await knowledge.record_knowledge_usage(
            101,
            models.KnowledgeUsageDelta(
                connector_id="conn-a",
                read=1,
                called_at=t2,
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="kb1",
                        source_name="研发规范",
                        document_id="doc-1",
                        title="部署指南",
                        read=1,
                    )
                ],
            ),
        )
        await knowledge.record_knowledge_usage(
            101,
            models.KnowledgeUsageDelta(
                connector_id="conn-b", error=1, called_at=t2
            ),
        )
        await knowledge.record_knowledge_usage(
            202,
            models.KnowledgeUsageDelta(
                connector_id="conn-a",
                search=1,
                called_at=t2,
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="kb1",
                        document_id="doc-1",
                        title="Other User Doc",
                        search_hit=1,
                    )
                ],
            ),
        )

        conns101 = await knowledge.list_knowledge_connector_usage(101, "") or []
        assert len(conns101) == 2
        assert conns101[0].connector_id == "conn-a"
        assert conns101[0].call_count == 2
        assert conns101[0].search_count == 1
        assert conns101[0].read_count == 1
        assert conns101[0].document_hit_count == 3
        assert conns101[0].error_count == 0
        assert conns101[1].connector_id == "conn-b"
        assert conns101[1].call_count == 1 and conns101[1].error_count == 1

        docs101 = await knowledge.list_knowledge_document_usage(101, "", 10) or []
        assert len(docs101) == 2
        assert docs101[0].document_id == "doc-1"
        assert docs101[0].call_count == 2
        assert docs101[0].search_hit_count == 1
        assert docs101[0].read_count == 1

        conns202 = await knowledge.list_knowledge_connector_usage(202, "") or []
        assert len(conns202) == 1 and conns202[0].call_count == 1

        await knowledge.reset_knowledge_usage(101, "conn-b")
        left = await knowledge.list_knowledge_connector_usage(101, "") or []
        assert len(left) == 1 and left[0].connector_id == "conn-a"

        await knowledge.reset_knowledge_usage(101, "")
        assert await knowledge.list_knowledge_connector_usage(101, "") == []
        assert await knowledge.list_knowledge_document_usage(101, "", 10) == []
        kept = await knowledge.list_knowledge_connector_usage(202, "") or []
        assert len(kept) == 1 and kept[0].call_count == 1
    finally:
        await st.close()


async def test_knowledge_usage_events_callers_cited_and_filters() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)

        await knowledge.record_knowledge_usage(
            11,
            models.KnowledgeUsageDelta(
                read_id="read-sop-1",
                connector_id="conn-feishu",
                tool="search_knowledge",
                query="灰度发布",
                search=1,
                called_at=now - dt.timedelta(minutes=2),
                caller=models.KnowledgeUsageCaller(
                    kind=constants.KnowledgeCallerSOP,
                    workflow_id="wf-release",
                    workflow_name="发布交付 SOP",
                    run_id="run-100",
                    node_id="node-dev",
                    node_name="研发实现",
                    agent_id="agent-dev",
                    agent_name="后端架构师",
                    project_id="proj-1",
                ),
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="space-1",
                        source_name="研发空间",
                        document_id="doc-a",
                        title="灰度发布规范",
                        search_hit=1,
                    ),
                    models.KnowledgeDocumentUsageDelta(
                        source_id="space-1",
                        source_name="研发空间",
                        document_id="doc-b",
                        title="回滚手册",
                        search_hit=1,
                    ),
                ],
            ),
        )
        await knowledge.record_knowledge_usage(
            11,
            models.KnowledgeUsageDelta(
                read_id="read-chat-1",
                connector_id="conn-feishu",
                tool="read_document",
                query="doc-a",
                read=1,
                called_at=now - dt.timedelta(minutes=1),
                caller=models.KnowledgeUsageCaller(
                    kind=constants.KnowledgeCallerChat,
                    session_id="chat-1",
                    session_title="线上灰度排障",
                    project_id="proj-1",
                ),
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="space-1",
                        source_name="研发空间",
                        document_id="doc-a",
                        title="灰度发布规范",
                        read=1,
                    )
                ],
            ),
        )

        marks = [
            models.KnowledgeCitedDocMark(
                read_id="read-sop-1",
                connector_id="conn-feishu",
                source_id="space-1",
                document_id="doc-a",
            ),
            models.KnowledgeCitedDocMark(
                read_id="read-chat-1",
                connector_id="conn-feishu",
                source_id="space-1",
                document_id="doc-a",
            ),
        ]
        await knowledge.mark_knowledge_usage_cited(11, marks)
        # A repeat call is idempotent.
        await knowledge.mark_knowledge_usage_cited(11, marks)

        docs = await knowledge.list_knowledge_document_usage(11, "", 10) or []
        assert len(docs) == 2
        assert docs[0].document_id == "doc-a"
        assert docs[0].cited_count == 2
        assert len(docs[0].top_callers) == 2

        sop_page = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter(caller_kind="sop")
        )
        assert sop_page.total == 2 and len(sop_page.items) == 2
        role_page = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter(caller_kind="role")
        )
        assert role_page.total == 2
        chat_page = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter(caller_kind="chat")
        )
        assert chat_page.total == 1 and len(chat_page.items) == 1
        assert chat_page.items[0].cited is True
        assert chat_page.items[0].action == constants.KnowledgeUsageActionRead
        assert chat_page.items[0].caller.session_title == "线上灰度排障"
        assert chat_page.has_more is False

        doc_page = await knowledge.list_knowledge_usage_events(
            11,
            models.KnowledgeUsageEventFilter(document_id="doc-a", query="架构师"),
        )
        assert doc_page.total == 1
        assert doc_page.items[0].caller.workflow_name == "发布交付 SOP"
        assert doc_page.items[0].cited is True

        # Pagination keeps newest first.
        first = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter(limit=1)
        )
        assert first.total == 3 and len(first.items) == 1 and first.has_more is True
        second = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter(limit=1, offset=1)
        )
        assert second.total == 3 and len(second.items) == 1

        # The LIKE escape keeps literal wildcards literal.
        literal = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter(query="%")
        )
        assert literal.total == 0

        await knowledge.reset_knowledge_usage(11, "")
        after = await knowledge.list_knowledge_usage_events(
            11, models.KnowledgeUsageEventFilter()
        )
        assert after.total == 0 and after.items == []
    finally:
        await st.close()


async def test_knowledge_usage_prunes_old_events_and_caps_rows() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
        old = now - dt.timedelta(days=45)
        await knowledge.record_knowledge_usage(
            31,
            models.KnowledgeUsageDelta(
                connector_id="conn-a",
                search=1,
                called_at=old,
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="kb", document_id="old", search_hit=1
                    )
                ],
            ),
        )
        # Recording again prunes the 45-day-old event under the default window.
        await knowledge.record_knowledge_usage(
            31,
            models.KnowledgeUsageDelta(
                connector_id="conn-a",
                search=1,
                called_at=now,
                documents=[
                    models.KnowledgeDocumentUsageDelta(
                        source_id="kb", document_id="new", search_hit=1
                    )
                ],
            ),
        )
        page = await knowledge.list_knowledge_usage_events(
            31, models.KnowledgeUsageEventFilter()
        )
        assert page.total == 1
        assert page.items[0].document_id == "new"

        # A cap keeps only the newest boundary rows.
        for index in range(4):
            await knowledge.record_knowledge_usage(
                41,
                models.KnowledgeUsageDelta(
                    connector_id="conn-b",
                    search=1,
                    called_at=now + dt.timedelta(seconds=index),
                    documents=[
                        models.KnowledgeDocumentUsageDelta(
                            source_id="kb", document_id=f"doc-{index}", search_hit=1
                        )
                    ],
                ),
            )
        await knowledge.prune_knowledge_usage_events(41, now, 0, 2)
        page = await knowledge.list_knowledge_usage_events(
            41, models.KnowledgeUsageEventFilter()
        )
        assert page.total == 2
        assert [item.document_id for item in page.items] == ["doc-3", "doc-2"]

        with pytest.raises(ValueError, match="knowledge connector id is required"):
            await knowledge.record_knowledge_usage(
                41, models.KnowledgeUsageDelta(connector_id="  ")
            )
    finally:
        await st.close()

def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


async def test_knowledge_usage_counts_on_mysql() -> None:
    """The ON DUPLICATE KEY UPDATE counters must be atomic on MySQL too."""
    st = await repo.open_store(_dsn())
    owner = time.time_ns()
    try:
        knowledge = st.knowledge
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
        conn = models.KnowledgeConnector(
            id=f"mysql-conn-{owner}",
            owner_user_id=owner,
            name="MySQL",
            type=constants.ConnectorTypeMCP,
            endpoint="http://mcp.example.com/mcp",
            secret_enc="v1:old",
            enabled=True,
        )
        await knowledge.put_knowledge_connector(conn)
        for index in range(3):
            await knowledge.record_knowledge_usage(
                owner,
                models.KnowledgeUsageDelta(
                    read_id=f"read-{index}",
                    connector_id=conn.id,
                    search=1,
                    called_at=now + dt.timedelta(seconds=index),
                    documents=[
                        models.KnowledgeDocumentUsageDelta(
                            source_id="kb",
                            document_id="doc-a",
                            title="文档",
                            search_hit=1,
                        )
                    ],
                ),
            )
        usage = await knowledge.list_knowledge_connector_usage(owner, conn.id) or []
        assert len(usage) == 1
        assert usage[0].call_count == 3
        assert usage[0].search_count == 3
        assert usage[0].document_hit_count == 3

        docs = await knowledge.list_knowledge_document_usage(owner, conn.id, 10) or []
        assert len(docs) == 1 and docs[0].call_count == 3
        assert len(docs[0].top_callers) == 1

        assert (
            await knowledge.update_knowledge_connector_secret(
                owner, conn.id, "v1:old", "v1:new"
            )
            is True
        )
        assert (
            await knowledge.update_knowledge_connector_secret(
                owner, conn.id, "v1:old", "v1:hijack"
            )
            is False
        )

        page = await knowledge.list_knowledge_usage_events(
            owner, models.KnowledgeUsageEventFilter(query="%")
        )
        assert page.total == 0
        await knowledge.reset_knowledge_usage(owner, "")
        assert await knowledge.list_knowledge_connector_usage(owner, "") == []
    finally:
        async with st.engine.begin() as db_conn:
            from sqlalchemy import text

            for table in (
                "knowledge_usage_events",
                "knowledge_document_usage_counts",
                "knowledge_connector_usage_counts",
                "knowledge_connectors",
            ):
                await db_conn.execute(
                    text(f"DELETE FROM {table} WHERE owner_user_id = :owner"),
                    {"owner": owner},
                )
        await st.close()
