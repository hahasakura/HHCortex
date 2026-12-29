"""Agent asset resolution for roles and workflow nodes."""

from __future__ import annotations

import copy
import inspect
from typing import Any

from hhcortex.domain.constants import (
    BaselineAlignAgentID,
    BaselineAlignWorkflowID,
    KnowledgeMCPServerID,
    PlatformMCPServerID,
    SOPKnowledgeLookupInstruction,
    SOPKnowledgeUsageRuleID,
)
from hhcortex.domain.models import (
    AgentAssetBundle,
    KnowledgeRef,
    MCPServerDefinition,
    RuleDefinition,
    SandboxProfile,
)
from hhcortex.domain.preview import is_preview_build_agent
from hhcortex.domain.preview_build import preview_build_agent


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _knowledge_service(engine: Any) -> tuple[Any, Any]:
    exec_ = None
    if hasattr(engine, "knowledge_executor"):
        exec_ = await _maybe_await(engine.knowledge_executor())
    if exec_ is None:
        exec_ = getattr(engine, "knowledge", None)
    if exec_ is None:
        return None, None
    service = getattr(exec_, "service", None)
    if callable(service):
        service = service()
    service = await _maybe_await(service)
    if service is None:
        service = exec_
    return exec_, service


class AssetsMixin:
    def platform_mcp_server(self) -> MCPServerDefinition:
        base = getattr(self, "platform_mcp_base", "") or ""
        token = getattr(self, "platform_mcp_token", "") or ""
        definition = MCPServerDefinition(
            id=PlatformMCPServerID,
            name="慧核平台",
            scope="project",
            description="慧核平台侧能力：需求、任务、运行、项目等平台操作以 MCP 工具提供",
            transport="http",
            url=base + "/mcp",
            timeout_sec=60,
        )
        if token != "":
            definition.headers = {"Authorization": "Bearer " + token}
        return definition

    async def knowledge_connector_mcp(self, claims) -> tuple[MCPServerDefinition, Any, bool]:
        ref = getattr(claims, "ref", None)
        if getattr(self, "repo", None) is None or ref is None or not (getattr(ref, "connector_id", "") or "").strip():
            return MCPServerDefinition(), None, False
        exec_, service = await _knowledge_service(self)
        if exec_ is None or service is None:
            return MCPServerDefinition(), None, False
        get_connector = getattr(service, "get_connector", None)
        if get_connector is None:
            return MCPServerDefinition(), None, False
        conn = await _maybe_await(get_connector(getattr(claims, "user_id", 0), ref.connector_id))
        if isinstance(conn, tuple):
            conn, ok = conn
            if not ok:
                return MCPServerDefinition(), None, False
        if conn is None or not getattr(conn, "enabled", False):
            return MCPServerDefinition(), None, False
        base = getattr(self, "platform_mcp_base", "") or ""
        try:
            from hhcortex.knowledge.token import sign_proxy_token

            token = sign_proxy_token(claims)
        except Exception:
            return MCPServerDefinition(), None, False
        server_id = KnowledgeMCPServerID + "-" + conn.id
        description = f"个人只读知识库连接器（{conn.type}）：{conn.name}"
        try:
            from hhcortex.knowledge.rules import mcp_server_definition

            definition = mcp_server_definition(base, server_id, conn.name, description, token)
        except Exception:
            definition = MCPServerDefinition(
                id=server_id,
                name=conn.name,
                scope="personal",
                description=description,
                transport="http",
                url=base.rstrip("/") + "/runners/knowledge/mcp",
                headers={"Authorization": "Bearer " + token},
                timeout_sec=60,
            )
        return definition, conn, True

    async def role_assets(self, agent, project_id: str, user_id: int) -> AgentAssetBundle:
        return await self.resolve_assets(agent, project_id, "", user_id)

    async def resolve_assets(
        self,
        agent,
        project_id: str,
        workflow_id: str,
        user_id: int,
    ) -> AgentAssetBundle:
        bundle = AgentAssetBundle()
        catalog = self.repo.catalog
        for rule_id in agent.rules or []:
            rule = await catalog.rule(rule_id)
            if rule is not None:
                if rule.project_id != project_id and not rule.shared:
                    template = await catalog.generic_rule_by_id(rule_id)
                    if template is not None:
                        bundle.rules.append(template)
                    continue
                bundle.rules.append(rule)
                continue
            template = await catalog.generic_rule_by_id(rule_id)
            if template is not None:
                bundle.rules.append(template)
        for skill_id in agent.skills or []:
            skill = await catalog.skill(skill_id)
            if skill is not None:
                if skill.project_id != project_id and not skill.shared:
                    template = await catalog.generic_skill_by_id(skill_id)
                    if template is not None:
                        bundle.skills.append(template)
                    continue
                if skill.file_refs:
                    contents = await catalog.skill_file_contents(skill.id)
                    if contents:
                        if bundle.skill_files is None:
                            bundle.skill_files = {}
                        bundle.skill_files[skill.id] = contents
                bundle.skills.append(skill)
                continue
            template = await catalog.generic_skill_by_id(skill_id)
            if template is not None:
                bundle.skills.append(template)
        for server_id in agent.mcp_servers or []:
            server = await catalog.mcp_server(server_id)
            if server is not None:
                if not role_mcp_server_visible(server, project_id, user_id):
                    continue
                bundle.mcp_servers.append(server)
                await self.load_mcp_files(bundle, server)
                continue
            market, ok = await self.project_market_mcp(server_id, project_id)
            if ok:
                bundle.mcp_servers.append(market)
        if agent.platform_mcp:
            bundle.mcp_servers.append(self.platform_mcp_server())
        if agent.knowledge_base:
            exec_, service = await _knowledge_service(self)
            injected = False
            if exec_ is not None and service is not None:
                list_connectors = getattr(service, "list_connectors", None)
                connectors = []
                if list_connectors is not None:
                    connectors = await _maybe_await(list_connectors(user_id)) or []
                for conn in connectors:
                    if not getattr(conn, "enabled", False):
                        continue
                    ref = KnowledgeRef(connector_id=conn.id, mode="all")
                    from hhcortex.knowledge.token import ProxyClaims

                    definition, _, ok = await self.knowledge_connector_mcp(
                        ProxyClaims(project_id=project_id, user_id=user_id, agent_id=agent.id, ref=ref)
                    )
                    if ok:
                        bundle.mcp_servers.append(definition)
                        injected = True
            if injected:
                try:
                    from hhcortex.knowledge.rules import usage_rule

                    bundle.rules.append(usage_rule())
                except Exception:
                    pass
        await self.append_workflow_global_rules(bundle, project_id, workflow_id)
        return bundle

    async def resolve_node_assets(self, ctx: Any, agent, run, wf_id: str, node) -> AgentAssetBundle:
        project = run.execution_context.project_id
        uid = run.execution_context.responsible_user_id
        exec_, service = await _knowledge_service(self)
        user_connectors: list[Any] = []
        if agent.knowledge_base and exec_ is not None and service is not None:
            list_connectors = getattr(service, "list_connectors", None)
            if list_connectors is not None:
                user_connectors = await _maybe_await(list_connectors(uid)) or []
        effective_refs = merge_node_and_role_knowledge_refs(
            run.execution_context.knowledge_refs,
            node.knowledge_refs or [],
            agent.knowledge_base,
            user_connectors,
        )
        agent_copy = copy.copy(agent)
        agent_copy.knowledge_base = False
        bundle = await self.resolve_assets(agent_copy, project, wf_id, uid)
        attempt = 0
        node_run = run.nodes.get(node.id) if isinstance(run.nodes, dict) else None
        if node_run is not None:
            attempt = node_run.attempt
        attached: list[MCPServerDefinition] = []
        attached_refs: list[KnowledgeRef] = []
        try:
            from hhcortex.knowledge.token import ProxyClaims
        except Exception:
            return bundle
        for ref in effective_refs:
            claims = ProxyClaims(
                project_id=project,
                user_id=uid,
                agent_id=agent.id,
                run_id=run.id,
                node_id=node.id,
                attempt=attempt,
                ref=ref,
            )
            server, _, ok = await self.knowledge_connector_mcp(claims)
            if not ok:
                continue
            bundle.mcp_servers.append(server)
            attached.append(server)
            attached_refs.append(ref)
        if attached:
            catalog_xml = ""
            if exec_ is not None:
                build_catalog = getattr(exec_, "build_catalog_xml", None)
                if build_catalog is None:
                    build_catalog = getattr(exec_, "BuildCatalogXML", None)
                if build_catalog is not None:
                    catalog_xml = await _maybe_await(
                        build_catalog(
                            ctx,
                            uid,
                            attached_refs,
                            "sop",
                            lambda conn, tool_name: "mcp__" + KnowledgeMCPServerID + "-" + conn.id + "__" + tool_name,
                        )
                    )
                    catalog_xml = catalog_xml or ""
            if catalog_xml == "":
                catalog_xml = fallback_sop_knowledge_catalog(attached)
            bundle.rules.append(
                RuleDefinition(
                    id=SOPKnowledgeUsageRuleID,
                    name="节点知识库使用规范",
                    description="SOP 节点执行前先核对并检索当前执行人绑定的个人知识库，引用附精准出处",
                    content=SOPKnowledgeLookupInstruction + "\n" + catalog_xml,
                    priority=60,
                )
            )
        return bundle

    async def append_workflow_global_rules(self, bundle: AgentAssetBundle, project_id: str, workflow_id: str) -> None:
        workflow_id = (workflow_id or "").strip()
        if workflow_id == "" or self is None or getattr(self, "repo", None) is None:
            return
        have = {rule.id for rule in bundle.rules}
        rules = await self.repo.catalog.rules()
        for rule in rules:
            if not getattr(rule, "global_", False):
                continue
            if rule.id in have:
                continue
            if rule.project_id != project_id and not rule.shared:
                continue
            if not rule_targets_workflow(rule, workflow_id):
                continue
            bundle.rules.append(rule)
            have.add(rule.id)

    async def project_market_mcp(self, market_id: str, project_id: str) -> tuple[MCPServerDefinition, bool]:
        market_id = (market_id or "").strip()
        if market_id == "" or (project_id or "").strip() == "":
            return MCPServerDefinition(), False
        servers = await self.repo.catalog.mcp_servers()
        for server in servers:
            if server.scope == "project" and server.project_id == project_id and project_market_mcp_matches(server, market_id):
                return server, True
        return MCPServerDefinition(), False

    async def resolve_script_mcp_assets(self, project_id: str, user_id: int) -> AgentAssetBundle:
        bundle = AgentAssetBundle()
        project_id = (project_id or "").strip()
        servers = await self.repo.catalog.mcp_servers()
        for server in servers:
            if server.scope == "project" and (server.project_id or "").strip() == project_id:
                bundle.mcp_servers.append(server)
                await self.load_mcp_files(bundle, server)
                continue
            if (
                server.scope == "personal"
                and server.owner_user_id == user_id
                and (server.market_id or "").strip() == ""
            ):
                bundle.mcp_servers.append(server)
                await self.load_mcp_files(bundle, server)
        return bundle

    async def load_mcp_files(self, bundle: AgentAssetBundle | None, server: MCPServerDefinition) -> None:
        if bundle is None or not server.file_refs:
            return
        contents = await self.repo.catalog.mcp_file_contents(server.id)
        if contents:
            if bundle.mcp_files is None:
                bundle.mcp_files = {}
            bundle.mcp_files[server.id] = contents


def knowledge_skipped_warning(agent, assets: AgentAssetBundle) -> str:
    if not agent.knowledge_base:
        return ""
    for server in assets.mcp_servers:
        if server.id == KnowledgeMCPServerID or server.id.startswith(KnowledgeMCPServerID + "-"):
            return ""
    return "角色开启了知识库，但当前执行人未配置已启用的个人知识库连接器（" + KnowledgeMCPServerID + "）"


def merge_node_and_role_knowledge_refs(
    run_override,
    node_refs,
    role_toggle: bool,
    user_connectors,
) -> list[KnowledgeRef]:
    if run_override is not None:
        return list(run_override)
    seen: set[str] = set()
    out: list[KnowledgeRef] = []
    for ref in node_refs or []:
        ident = (getattr(ref, "connector_id", "") or "").strip()
        if ident == "" or ident in seen:
            continue
        seen.add(ident)
        out.append(ref)
    if role_toggle:
        for conn in user_connectors or []:
            if not getattr(conn, "enabled", False) or conn.id in seen:
                continue
            seen.add(conn.id)
            out.append(KnowledgeRef(connector_id=conn.id, mode="all"))
    return out


def _xml_escape(value: str) -> str:
    return (
        (value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def fallback_sop_knowledge_catalog(servers: list[MCPServerDefinition]) -> str:
    out = ["<bound_knowledge_bases>\n"]
    for server in servers:
        sid = _xml_escape(server.id)
        out.append(f'  <kb id="{sid}" name="{_xml_escape(server.name)}" tools="mcp__{sid}__*">\n')
        desc = (server.description or "").strip()
        if desc != "":
            out.append(f"    <description>{_xml_escape(desc)}</description>\n")
        out.append("  </kb>\n")
    out.append("</bound_knowledge_bases>")
    return "".join(out)


def role_mcp_server_visible(server: MCPServerDefinition, project_id: str, user_id: int) -> bool:
    scope = server.scope or ""
    if scope == "":
        return False
    if scope == "project":
        return server.project_id == project_id
    if scope == "personal":
        return server.owner_user_id == user_id and server.market_id == ""
    return True


def rule_targets_workflow(rule, workflow_id: str) -> bool:
    for ident in rule.workflow_ids or []:
        if (ident or "").strip() == workflow_id:
            return True
    return False


async def workflow_agent(store, wf, agent_id: str):
    if is_preview_build_agent(agent_id):
        return preview_build_agent(wf.preview)
    catalog = store.catalog
    if wf.generic:
        template = await catalog.generic_template_by_workflow(wf.id)
        if template is not None:
            for role in template.agents or []:
                if role.id == agent_id:
                    return role
    agent = await catalog.agent(agent_id)
    if agent is not None:
        if await catalog.agent_shadows_template_outside(agent, wf.project_id):
            return await catalog.generic_agent_by_id(agent_id)
        if wf.id == BaselineAlignWorkflowID and agent_id == BaselineAlignAgentID:
            agent = copy.copy(agent)
            for node in wf.nodes or []:
                if node.type == "agent" and node.agent_id == agent_id and node.executor_id != "":
                    if agent.executor_id != node.executor_id:
                        agent.executor_id, agent.model, agent.effort = node.executor_id, "", ""
                    break
        return agent
    return await catalog.generic_agent_by_id(agent_id)


async def project_sandbox(store, preferred: str, project_id: str) -> tuple[SandboxProfile, bool]:
    profile = await store.catalog.sandbox(preferred)
    if profile is not None and (
        profile.project_id == project_id or profile.project_id == "" or profile.shared
    ):
        return profile, True
    profiles = await store.catalog.sandboxes()
    profiles = sorted(profiles, key=lambda item: item.id)
    for item in profiles:
        if item.project_id == project_id:
            return item, True
    for item in profiles:
        if item.project_id == "" or item.shared:
            return item, True
    return SandboxProfile(), False


def project_market_mcp_matches(server: MCPServerDefinition, ref: str) -> bool:
    ref = (ref or "").strip()
    market_id = (server.market_id or "").strip()
    if ref == "" or market_id == "":
        return False
    if market_id.casefold() == ref.casefold():
        return True
    url = (server.url or "").strip().rstrip("/").lower()
    return url.endswith("/" + ref.lower())


__all__ = [
    "AssetsMixin",
    "fallback_sop_knowledge_catalog",
    "knowledge_skipped_warning",
    "merge_node_and_role_knowledge_refs",
    "project_market_mcp_matches",
    "project_sandbox",
    "role_mcp_server_visible",
    "rule_targets_workflow",
    "workflow_agent",
]
