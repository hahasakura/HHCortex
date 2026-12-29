"""Analytics filter, knowledge connector and reference graph tests."""

from __future__ import annotations

import pytest

from hhcortex.domain import analytics, evolution, knowledge, knowledge_legacy, knowledge_ref
from hhcortex.domain.models import (
    AgentDefinition,
    AnalyticsFilter,
    EvoAssetOverride,
    EvoAssetRef,
    EvoCanary,
    EvoProposal,
    EvoWatch,
    KnowledgeCitationSource,
    KnowledgeConnector,
    KnowledgeConnectorSecret,
    KnowledgeEvidence,
    KnowledgeRead,
    KnowledgeRef,
    KnowledgeSettings,
    RuleDefinition,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.user import DomainError

# --- Analytics filter ---


def test_analytics_filter_matches_project():
    cases = [
        ("unrestricted", AnalyticsFilter(), "p1", True),
        ("empty scope means no projects", AnalyticsFilter(project_ids=[]), "p1", False),
        ("in scope", AnalyticsFilter(project_ids=["p0", "p1"]), "p1", True),
        ("out of scope", AnalyticsFilter(project_ids=["p0"]), "p1", False),
        ("exact match only", AnalyticsFilter(project_ids=["P1"]), "p1", False),
        ("project id narrows", AnalyticsFilter(project_id="p0"), "p1", False),
        ("project id matches", AnalyticsFilter(project_id="p1"), "p1", True),
        ("project id still needs scope", AnalyticsFilter(project_id="p1", project_ids=["p0"]), "p1", False),
        ("project id and scope", AnalyticsFilter(project_id="p1", project_ids=["p1"]), "p1", True),
    ]
    for name, filter, id, want in cases:
        assert analytics.matches_project(filter, id) is want, name


def test_analytics_filter_matches_personal_scope():
    own_scope = AnalyticsFilter(project_ids=["p1"], personal_owner_id=7)
    assert analytics.matches_personal_session(own_scope, "p1", 8)
    assert analytics.matches_personal_session(own_scope, "", 7)
    assert not analytics.matches_personal_session(own_scope, "", 8)
    assert analytics.matches_personal_run(own_scope, "", True, 7)
    assert not analytics.matches_personal_run(own_scope, "", False, 7)
    assert not analytics.matches_personal_run(own_scope, "", True, 8)

    excluded = AnalyticsFilter(personal_owner_id=-1)
    assert not analytics.matches_personal_session(excluded, "", 7)
    assert not analytics.matches_personal_run(excluded, "", True, 7)
    assert analytics.matches_personal_session(excluded, "p1", 7)

    project_pinned = AnalyticsFilter(project_id="p1", personal_owner_id=7)
    assert not analytics.matches_personal_session(project_pinned, "", 7)
    assert not analytics.matches_personal_run(project_pinned, "", True, 7)


def test_analytics_filter_scope_nil_vs_empty():
    # ProjectIDs and PersonalOwnerID are server-resolved fields excluded from
    # JSON payloads: they never decode from JSON but keep the unset-vs-empty list
    # distinction.
    assert AnalyticsFilter.from_wire({}).project_ids is None
    assert AnalyticsFilter().project_ids is None
    assert AnalyticsFilter(project_ids=[]).project_ids == []
    assert AnalyticsFilter(project_ids=["p1"]).project_ids == ["p1"]
    assert not analytics.matches_project(AnalyticsFilter(project_ids=[]), "p1")
    assert analytics.matches_project(AnalyticsFilter(project_ids=None), "p1")


# --- Knowledge connector ---


def test_knowledge_connector_public_redaction():
    conn = KnowledgeConnector(
        id="conn-wk-1",
        owner_user_id=42,
        name="My WeKnora",
        type="weknora",
        endpoint="https://user:pass@weknora.example.com/api/v1?api_key=leak#frag",
        secret_enc="v1:super-secret-ciphertext",
        secret_configured=True,
        enabled=True,
    )
    pub = knowledge.public_knowledge_connector(conn)
    assert pub.secret_enc == ""
    assert pub.endpoint == "https://weknora.example.com/api/v1"
    assert conn.secret_enc == "v1:super-secret-ciphertext"
    import json

    raw = json.dumps(conn.to_wire())
    assert "super-secret-ciphertext" not in raw
    assert "secretEnc" not in raw

    mcp = KnowledgeConnector(
        id="conn-mcp-1",
        type="mcp",
        endpoint="https://alice:secret@mcp.example.com/mcp?tenant=t1",
    )
    assert knowledge.public_knowledge_connector(mcp).endpoint == "https://mcp.example.com/mcp?tenant=t1"


def test_knowledge_connector_secret_has_credential():
    assert not knowledge.has_credential(KnowledgeConnectorSecret())
    assert knowledge.has_credential(KnowledgeConnectorSecret(token="tok"))
    assert knowledge.has_credential(KnowledgeConnectorSecret(headers={"X-Api-Key": "k"}))
    assert knowledge.has_credential(KnowledgeConnectorSecret(auth_type="oauth", refresh_token="rt"))
    assert knowledge.has_credential(KnowledgeConnectorSecret(oauth_client_secret="cs"))
    assert not knowledge.has_credential(KnowledgeConnectorSecret(headers={"X": "  "}))


def test_native_rest_connector_type_and_endpoint_edges():
    assert knowledge.is_native_rest_connector_type(" WeKnora ")
    for typ in ("obsidian", "notion", "siyuan", "feishu"):
        assert knowledge.is_native_rest_connector_type(typ)
    assert not knowledge.is_native_rest_connector_type("mcp")
    assert not knowledge.is_native_rest_connector_type("")
    assert knowledge.public_connector_endpoint("  ", "weknora") == ""
    assert (
        knowledge.public_connector_endpoint("https://weknora.example.com/api?x=1#f", "weknora")
        == "https://weknora.example.com/api"
    )


# --- Knowledge legacy compatibility ---


def test_knowledge_settings_helpers():
    settings = KnowledgeSettings(
        enabled=True,
        url="https://kb.example.com",
        token=" secret ",
        default_sources=["default"],
        project_sources={"p1": ["p1-doc"]},
    )
    pub = knowledge_legacy.knowledge_settings_public(settings)
    assert pub.token == ""
    assert pub.token_configured
    assert settings.token == " secret "
    assert knowledge_legacy.knowledge_settings_ready(settings)
    assert not knowledge_legacy.knowledge_settings_ready(KnowledgeSettings(enabled=True, url="u"))
    assert knowledge_legacy.knowledge_sources_for_project(settings, " p1 ") == ["p1-doc"]
    assert knowledge_legacy.knowledge_sources_for_project(settings, "p2") == ["default"]
    assert not knowledge_legacy.knowledge_settings_ready(KnowledgeSettings(url="u", token="t"))


# --- Knowledge references ---


def test_workflow_knowledge_references():
    team = KnowledgeRef(connector_id="wk-personal-1", mode="allowlist", sources=["dns"])
    external = KnowledgeRef(connector_id="handbook", mode="all")
    cases = [
        ("legacy", "agent", None, True),
        ("two connectors", "agent", [team, external], True),
        (
            "any connector allowlist",
            "agent",
            [KnowledgeRef(connector_id="handbook", mode="allowlist", sources=["dns"])],
            True,
        ),
        ("duplicate", "agent", [team, team], False),
        ("empty allowlist", "agent", [KnowledgeRef(connector_id="wk-personal-1", mode="allowlist")], False),
        ("script", "script", [team], False),
    ]
    for _name, kind, refs, valid in cases:
        nodes = [WorkflowNode(type=kind, knowledge_refs=refs or [])]
        if valid:
            knowledge_ref.validate_workflow_knowledge(WorkflowDefinition(nodes=nodes))
        else:
            with pytest.raises(DomainError):
                knowledge_ref.validate_workflow_knowledge(WorkflowDefinition(nodes=nodes))


def test_knowledge_ref_unmarshal_legacy_mcp_server_id():
    ref = KnowledgeRef.from_wire({"mcpServerId": "legacy-conn", "mode": "allowlist", "sources": ["kb-1"]})
    assert ref.connector_id == "legacy-conn"
    assert ref.mode == "allowlist"
    assert ref.sources == ["kb-1"]
    modern = KnowledgeRef.from_wire({"connectorId": "new-conn", "mcpServerId": "ignored", "mode": "all"})
    assert modern.connector_id == "new-conn"


def test_mark_knowledge_read_cited_sources_and_strip_markers():
    read = KnowledgeRead(
        id="kr-1",
        server_id="agentflow-knowledge",
        tool="search_knowledge",
        status="命中",
        evidences=[
            KnowledgeEvidence(id="ev_code_only", title="代码样例.md"),
            KnowledgeEvidence(id="ev_out", title="端口规范.md"),
            KnowledgeEvidence(id="ev_art", title="发布手册.md"),
        ],
    )
    node_out = (
        "真实结论 [[knowledge:ev_out]]。\n\n```markdown\n示例格式 [[knowledge:ev_code_only]]\n```\n\n"
        "~~~text\n[[knowledge:ev_code_only]]\n~~~\n\n行内代码 `` [[knowledge:ev_code_only]] `` 不算引用。"
    )
    art = "交付物正文引用 [[knowledge:ev_out]] 和 [[knowledge:ev_art]]。"
    cited = knowledge_ref.mark_knowledge_read_cited_sources(
        read,
        [
            KnowledgeCitationSource(label="节点输出", content=node_out),
            KnowledgeCitationSource(label="reports/out.md", content=art),
        ],
    )
    assert cited and read.cited
    assert not read.evidences[0].cited and len(read.evidences[0].cited_in) == 0
    assert read.evidences[1].cited and read.evidences[1].cited_in == ["节点输出", "reports/out.md"]
    assert read.evidences[2].cited and read.evidences[2].cited_in == ["reports/out.md"]

    stripped = knowledge_ref.strip_knowledge_citation_markers(node_out)
    assert "[[knowledge:ev_out]]" not in stripped
    assert "[[knowledge:ev_code_only]]" in stripped
    assert "`` [[knowledge:ev_code_only]] ``" in stripped
    assert knowledge_ref.has_knowledge_citation_markers(node_out)
    assert not knowledge_ref.has_knowledge_citation_markers(stripped)


def test_validate_knowledge_refs_edges():
    cases = [
        ("nil refs", None, True),
        ("empty refs", [], True),
        ("all no sources", [KnowledgeRef(connector_id="conn-1", mode="all")], True),
        ("another all no sources", [KnowledgeRef(connector_id="handbook", mode="all")], True),
        ("allowlist", [KnowledgeRef(connector_id="conn-1", mode="allowlist", sources=["dns"])], True),
        ("empty connector id", [KnowledgeRef(connector_id="", mode="all")], False),
        ("whitespace connector id", [KnowledgeRef(connector_id=" ", mode="all")], False),
        ("leading space in connector id", [KnowledgeRef(connector_id=" handbook", mode="all")], False),
        ("trailing space in connector id", [KnowledgeRef(connector_id="handbook ", mode="all")], False),
        (
            "duplicate connector id",
            [KnowledgeRef(connector_id="conn-1", mode="all"), KnowledgeRef(connector_id="conn-1", mode="all")],
            False,
        ),
        ("invalid mode", [KnowledgeRef(connector_id="conn-1", mode="deny")], False),
        ("empty mode", [KnowledgeRef(connector_id="conn-1")], False),
        ("all with sources", [KnowledgeRef(connector_id="conn-1", mode="all", sources=["dns"])], False),
        ("allowlist without sources", [KnowledgeRef(connector_id="conn-1", mode="allowlist")], False),
        (
            "any connector allowlist",
            [KnowledgeRef(connector_id="handbook", mode="allowlist", sources=["dns"])],
            True,
        ),
        ("blank source", [KnowledgeRef(connector_id="conn-1", mode="allowlist", sources=[" "])], False),
        (
            "mixed blank source",
            [KnowledgeRef(connector_id="conn-1", mode="allowlist", sources=["dns", "  "])],
            False,
        ),
        ("multiple sources", [KnowledgeRef(connector_id="conn-1", mode="allowlist", sources=["dns", "api"])], True),
    ]
    for _name, refs, valid in cases:
        if valid:
            knowledge_ref.validate_knowledge_refs(refs)
        else:
            with pytest.raises(DomainError):
                knowledge_ref.validate_knowledge_refs(refs)


def test_validate_workflow_knowledge_agent_only():
    ref = KnowledgeRef(connector_id="conn-1", mode="all")
    cases = [
        ("agent with ref", WorkflowNode(type="agent", knowledge_refs=[ref]), True),
        ("agent without ref", WorkflowNode(type="agent"), True),
        ("script with ref", WorkflowNode(type="script", knowledge_refs=[ref]), False),
        ("approval with ref", WorkflowNode(type="approval", knowledge_refs=[ref]), False),
        ("sop with ref", WorkflowNode(type="sop", knowledge_refs=[ref]), False),
        ("script without ref", WorkflowNode(type="script"), True),
    ]
    for _name, node, valid in cases:
        wf = WorkflowDefinition(nodes=[node])
        if valid:
            knowledge_ref.validate_workflow_knowledge(wf)
        else:
            with pytest.raises(DomainError):
                knowledge_ref.validate_workflow_knowledge(wf)


def test_knowledge_tool_and_status_classification():
    for tool in ("list_knowledge_bases", "kb_list_sources", "list_documents", "kb_get_source", " list_documents "):
        assert knowledge_ref.is_knowledge_catalog_tool(tool)
    assert not knowledge_ref.is_knowledge_catalog_tool("search_knowledge")
    for tool in ("read_document", "kb_fetch", "get_content", "fetch-doc", "fetch_doc", "get_document", "read_page"):
        assert knowledge_ref.is_knowledge_read_tool(tool)
    assert not knowledge_ref.is_knowledge_read_tool("search_knowledge")
    for status in ("命中", "部分完成", "未知结构", "已返回"):
        assert knowledge_ref.is_knowledge_citable_status(status)
    for status in ("无匹配", "不可用", ""):
        assert not knowledge_ref.is_knowledge_citable_status(status)


def test_mark_knowledge_read_cited_variants():
    assert not knowledge_ref.mark_knowledge_read_cited(None, "[[knowledge:x]]")
    read = KnowledgeRead(id="call-1", status="无匹配", evidences=[KnowledgeEvidence(id="ev-1")])
    assert not knowledge_ref.mark_knowledge_read_cited(read, "[[knowledge:ev-1]]")
    read = KnowledgeRead(id="call-1", status="命中", evidences=[KnowledgeEvidence(id="ev-1")])
    assert knowledge_ref.mark_knowledge_read_cited(read, "call [[knowledge:call-1]]")
    assert read.cited and read.cited_in == []
    assert not read.evidences[0].cited
    assert knowledge_ref.mark_knowledge_read_cited(
        read, "ev [[knowledge:ev-1]] and call [[knowledge:call-1]]"
    )
    assert read.evidences[0].cited and read.evidences[0].cited_in == []
    assert knowledge_ref.strip_markdown_code("```\n[[knowledge:x]]\n```") == ""
    assert knowledge_ref.strip_inline_code_spans("a `x` b `` y ` z `` c") == "a   b   c"


# --- Evolution helpers ---


def test_evolution_helpers():
    assert evolution.is_evolution_replay(TelemetryContext(purpose="evolution_replay"))
    assert not evolution.is_evolution_replay(TelemetryContext(purpose="run"))
    assert evolution.content_hash("hello") == "2cf24dba5fb0a30e"
    assert evolution.valid_evo_asset_kind("agent")
    assert evolution.valid_evo_asset_kind("rule")
    assert not evolution.valid_evo_asset_kind("workflow")
    assert evolution.evo_asset_ref_key(EvoAssetRef(kind="agent", id="a1")) == "agent:a1"
    assert evolution.evo_asset_override_empty(EvoAssetOverride())
    assert not evolution.evo_asset_override_empty(EvoAssetOverride(agent_prompts={"a": "x"}))

    proposal = EvoProposal(asset_kind="rule", asset_id="r1", status="pending")
    assert evolution.evo_proposal_asset(proposal) == EvoAssetRef(kind="rule", id="r1")
    assert evolution.evo_proposal_open(proposal)
    assert evolution.evo_proposal_occupies_asset(proposal)
    assert not evolution.evo_proposal_trial_active(proposal)
    for status in ("drafting", "validating", "pending", "canary"):
        assert evolution.evo_proposal_open(EvoProposal(status=status))
    for status in ("released", "rejected", "failed", "rolled_back"):
        assert not evolution.evo_proposal_open(EvoProposal(status=status))

    trial = EvoProposal(status="canary", canary=EvoCanary(status="running"))
    assert evolution.evo_proposal_trial_active(trial)
    trial.canary.status = "passed"
    assert evolution.evo_proposal_trial_active(trial)
    trial.canary.status = "failed"
    assert not evolution.evo_proposal_trial_active(trial)
    assert not evolution.evo_proposal_trial_active(EvoProposal(status="canary"))
    assert not evolution.evo_proposal_trial_active(EvoProposal(status="pending", canary=EvoCanary(status="running")))

    released = EvoProposal(status="released", watch=EvoWatch(status="watching"))
    assert evolution.evo_proposal_occupies_asset(released)
    assert evolution.evo_watch_active(released.watch)
    released.watch.status = "degraded"
    assert evolution.evo_proposal_occupies_asset(released)
    released.watch.status = "ended"
    assert not evolution.evo_proposal_occupies_asset(released)
    assert not evolution.evo_watch_active(None)

    assert evolution.normalize_evo_level(-1) == 0
    assert evolution.normalize_evo_level(2) == 2
    assert evolution.normalize_evo_level(9) == 3
    policy = evolution.default_evo_sop_policy(" p1 ", " wf1 ")
    assert policy.project_id == "p1"
    assert policy.workflow_id == "wf1"
    assert not policy.enabled
    assert policy.preferences == ["tokens", "tools"]
    assert policy.batch_size == 10
    assert evolution.evo_agent_content(AgentDefinition(prompt="p")) == "p"
    assert evolution.evo_rule_content(RuleDefinition(content="c")) == "c"
    assert evolution.trim_evo_text("  short ", 10) == "short"
    assert evolution.trim_evo_text("汉" * 5, 2) == "汉汉…"