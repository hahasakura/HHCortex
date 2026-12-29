"""Generic workflow template adoption and cloning."""

from __future__ import annotations

import copy
import datetime as dt
import time
from collections.abc import Awaitable, Callable
from typing import Any

from hhcortex import locale

from . import gin_helpers as gh
from . import mcp as mcp_module
from . import mcp_market


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _store_of(handler: Any) -> Any:
    store = getattr(handler, "store", None)
    if store is not None:
        return store
    server = getattr(handler, "server", None)
    if server is not None:
        return getattr(server, "store", None)
    return None


def _catalog(handler: Any) -> Any:
    store = _store_of(handler)
    return getattr(store, "catalog", None) if store is not None else None


def _projects(handler: Any) -> Any:
    store = _store_of(handler)
    return getattr(store, "projects", None) if store is not None else None


def _server_of(handler: Any) -> Any:
    return getattr(handler, "server", handler)


async def _lookup(catalog: Any, name: str, key: str) -> Any:
    if catalog is None:
        return None
    method = getattr(catalog, name, None)
    if not callable(method):
        return None
    return await gh.await_maybe(method(key))


async def adopt_generic_workflow(
    handler: Any,
    template: Any,
    id: str,
    name: str,
    owner: str,
    project_id: str,
    lang: str = locale.CHINESE,
) -> tuple[Any, Exception | None]:
    from hhcortex.domain import workflow as workflow_domain

    project_id = _trim(project_id)
    if project_id == "":
        return template, ValueError("通用模板必须复制到具体项目后才能使用")
    projects = _projects(handler)
    project = (
        await gh.await_maybe(projects.project(project_id))
        if projects is not None and callable(getattr(projects, "project", None))
        else None
    )
    if project is None:
        return template, ValueError("目标项目不存在，请刷新后重新选择")
    if not bool(getattr(template, "auto_select_sandbox", False)) and _trim(
        getattr(template, "sandbox_profile_id", "")
    ) == "":
        return template, ValueError(
            "当前项目没有可用沙箱，请先在「沙箱管理」创建或共享一个沙箱"
        )
    store = _store_of(handler)
    err = await mcp_market.ensure_default_project_mcps(store, project_id)
    if err is not None:
        return template, ValueError("安装默认 MCP: " + str(err))
    await mcp_module.configure_sync(_server_of(handler), store)
    agents, err = await clone_generic_template_agents(
        handler, template.id, project_id, lang
    )
    if err is not None:
        return template, err
    adopted = workflow_domain.localized_template(copy.deepcopy(template), lang)
    adopted.nodes = list(getattr(adopted, "nodes", None) or [])
    adopted.edges = list(getattr(template, "edges", None) or [])
    adopted.tags = list(getattr(template, "tags", None) or []) + [
        "generic-source:" + str(getattr(template, "id", "") or "")
    ]
    adopted.requirements = list(getattr(template, "requirements", None) or [])
    adopted.id = id
    adopted.name = name
    adopted.owner = owner
    adopted.project_id = project_id
    adopted.shared = False
    adopted.status = "draft"
    adopted.version = 1
    adopted.revision = 0
    adopted.source_template_version = getattr(template, "version", 0)
    adopted.generic = False
    if _trim(getattr(adopted, "sop_lane", "")) == "":
        adopted.sop_lane = workflow_domain.infer_sop_lane(template)
    adopted.created_at = None
    adopted.updated_at = None
    for node in adopted.nodes:
        agent_id = str(getattr(node, "agent_id", "") or "")
        if agent_id in agents:
            node.agent_id = agents[agent_id]
    catalog = _catalog(handler)
    try:
        await gh.await_maybe(catalog.put_workflow(adopted))
    except Exception as put_err:
        return template, put_err
    stored = await _lookup(catalog, "workflow", id)
    if stored is None:
        stored = adopted
    return stored, None


async def clone_generic_template_agents(
    handler: Any,
    workflow_id: str,
    project_id: str,
    lang: str = locale.CHINESE,
) -> tuple[dict[str, str] | None, Exception | None]:
    from hhcortex.domain import workflow as workflow_domain

    catalog = _catalog(handler)
    template = await _lookup(catalog, "generic_template_by_workflow", workflow_id)
    if template is None:
        return None, ValueError(f'generic template "{workflow_id}" not found')
    now = dt.datetime.now(dt.UTC)
    rule_remap, err = await clone_generic_template_rules(
        handler, list(getattr(template, "rules", None) or []), project_id, now, lang
    )
    if err is not None:
        return None, err
    skill_remap, err = await clone_generic_template_skills(
        handler, list(getattr(template, "skills", None) or []), project_id, now
    )
    if err is not None:
        return None, err
    remap: dict[str, str] = {}
    for source in list(getattr(template, "agents", None) or []):
        source_id = str(getattr(source, "id", "") or "")

        async def _agent_lookup(value: str) -> Any:
            return await _lookup(catalog, "agent", value)

        existing = await find_generic_project_clone(
            source_id,
            project_id,
            _agent_lookup,
            lambda a: str(getattr(a, "project_id", "") or ""),
        )
        if existing is not None:
            await upgrade_generic_template_agent(handler, existing, source, project_id, now)
            remap[source_id] = str(getattr(existing, "id", "") or "")
            continue
        agent = workflow_domain.localized_template_role(copy.deepcopy(source), lang)
        agent.id = await available_generic_agent_id(handler, source_id, project_id)
        agent.project_id = project_id
        agent.shared = False
        agent.version = 1
        agent.updated_at = now
        agent.mcp_servers = await resolve_generic_template_mcp(
            handler, list(getattr(agent, "mcp_servers", None) or []), project_id
        )
        agent.rules = remap_asset_ids(list(getattr(agent, "rules", None) or []), rule_remap)
        agent.skills = remap_asset_ids(list(getattr(agent, "skills", None) or []), skill_remap)
        try:
            await gh.await_maybe(catalog.put_agent(agent))
        except Exception as put_err:
            return None, put_err
        remap[source_id] = agent.id
    return remap, None


async def upgrade_generic_template_agent(
    handler: Any,
    existing: Any,
    source: Any,
    project_id: str,
    now: dt.datetime,
) -> None:
    if len(list(getattr(existing, "mcp_servers", None) or [])) > 0 or len(
        list(getattr(source, "mcp_servers", None) or [])
    ) == 0:
        return
    resolved = await resolve_generic_template_mcp(
        handler, list(getattr(source, "mcp_servers", None) or []), project_id
    )
    if len(resolved) == 0:
        return
    existing.mcp_servers = resolved
    existing.updated_at = now
    catalog = _catalog(handler)
    try:
        await gh.await_maybe(catalog.put_agent(existing))
    except Exception:
        pass


async def clone_generic_template_rules(
    handler: Any,
    sources: list[Any],
    project_id: str,
    now: dt.datetime,
    lang: str = locale.CHINESE,
) -> tuple[dict[str, str], Exception | None]:
    catalog = _catalog(handler)
    remap: dict[str, str] = {}
    for source in sources:
        source_id = str(getattr(source, "id", "") or "")

        async def _rule_lookup(value: str) -> Any:
            return await _lookup(catalog, "rule", value)

        existing = await find_generic_project_clone(
            source_id,
            project_id,
            _rule_lookup,
            lambda v: str(getattr(v, "project_id", "") or ""),
        )
        if existing is not None:
            remap[source_id] = str(getattr(existing, "id", "") or "")
            continue
        rule = copy.deepcopy(source)
        rule.name = locale.translate(lang, str(getattr(rule, "name", "") or ""))
        rule.description = locale.translate(
            lang, str(getattr(rule, "description", "") or "")
        )
        rule.content = locale.translate(lang, str(getattr(rule, "content", "") or ""))
        rule.id = await available_generic_rule_id(handler, source_id, project_id)
        rule.project_id = project_id
        rule.shared = False
        rule.updated_at = now
        try:
            await gh.await_maybe(catalog.put_rule(rule))
        except Exception as put_err:
            return remap, put_err
        remap[source_id] = rule.id
    return remap, None


async def clone_generic_template_skills(
    handler: Any,
    sources: list[Any],
    project_id: str,
    now: dt.datetime,
) -> tuple[dict[str, str], Exception | None]:
    catalog = _catalog(handler)
    remap: dict[str, str] = {}
    for source in sources:
        source_id = str(getattr(source, "id", "") or "")

        async def _skill_lookup(value: str) -> Any:
            return await _lookup(catalog, "skill", value)

        existing = await find_generic_project_clone(
            source_id,
            project_id,
            _skill_lookup,
            lambda v: str(getattr(v, "project_id", "") or ""),
        )
        if existing is not None:
            remap[source_id] = str(getattr(existing, "id", "") or "")
            continue
        skill = copy.deepcopy(source)
        skill.id = await available_generic_skill_id(handler, source_id, project_id)
        skill.project_id = project_id
        skill.shared = False
        skill.updated_at = now
        try:
            await gh.await_maybe(catalog.create_skill(skill))
        except Exception as create_err:
            return remap, create_err
        remap[source_id] = skill.id
    return remap, None


def remap_asset_ids(ids: list[str], remap: dict[str, str]) -> list[str]:
    if len(ids) == 0 or len(remap) == 0:
        return ids
    out: list[str] = []
    for asset_id in ids:
        out.append(remap.get(asset_id, asset_id))
    return out


def generic_asset_id_candidates(source_id: str, project_id: str) -> list[str]:
    return [source_id, source_id + "-" + project_id]


async def find_generic_project_clone(
    source_id: str,
    project_id: str,
    lookup: Callable[[str], Awaitable[Any]],
    owner_of: Callable[[Any], str],
) -> Any:
    for candidate in generic_asset_id_candidates(source_id, project_id):
        existing = await lookup(candidate)
        if existing is not None and owner_of(existing) == project_id:
            return existing
    return None


async def _pick_available_id(
    candidates: list[str],
    taken: Callable[[str], Awaitable[bool]],
) -> str:
    from .auth_tokens import random_id

    for candidate in candidates:
        if not await taken(candidate):
            return candidate
    source_id = candidates[0] if candidates else ""
    for _attempt in range(20):
        candidate = f"{source_id}-{random_id()[:6]}"
        if not await taken(candidate):
            return candidate
    return f"{source_id}-{time.time_ns()}"


async def available_generic_rule_id(handler: Any, source_id: str, project_id: str) -> str:
    catalog = _catalog(handler)

    async def taken(candidate: str) -> bool:
        return await _lookup(catalog, "rule", candidate) is not None

    return await _pick_available_id(
        generic_asset_id_candidates(source_id, project_id), taken
    )


async def available_generic_skill_id(handler: Any, source_id: str, project_id: str) -> str:
    catalog = _catalog(handler)

    async def taken(candidate: str) -> bool:
        return await _lookup(catalog, "skill", candidate) is not None

    return await _pick_available_id(
        generic_asset_id_candidates(source_id, project_id), taken
    )


async def available_generic_agent_id(handler: Any, source_id: str, project_id: str) -> str:
    catalog = _catalog(handler)

    async def taken(candidate: str) -> bool:
        return await _lookup(catalog, "agent", candidate) is not None

    return await _pick_available_id(
        generic_asset_id_candidates(source_id, project_id), taken
    )


async def resolve_generic_template_mcp(
    handler: Any,
    ids: list[str],
    project_id: str,
) -> list[str]:
    catalog = _catalog(handler)
    servers: list[Any] | None = None

    async def all_servers() -> list[Any]:
        nonlocal servers
        if servers is None:
            if catalog is not None and callable(getattr(catalog, "mcp_servers", None)):
                values = await gh.await_maybe(catalog.mcp_servers())
                servers = list(values or [])
            else:
                servers = []
        return servers

    out: list[str] = []
    for ident in ids:
        if await _lookup(catalog, "mcp_server", ident) is not None:
            out.append(ident)
            continue
        item = mcp_market.market_item(ident)
        if item is None:
            for server in await all_servers():
                if (
                    str(getattr(server, "project_id", "") or "") == project_id
                    and str(getattr(server, "scope", "") or "") == "project"
                ):
                    name = str(getattr(server, "name", "") or "")
                    lowered = name.lower()
                    if lowered == ident.lower() or lowered.startswith(ident.lower() + " "):
                        out.append(str(getattr(server, "id", "") or ""))
                        break
            continue
        for server in await all_servers():
            if (
                str(getattr(server, "scope", "") or "") != "project"
                or str(getattr(server, "project_id", "") or "") != project_id
                or str(getattr(server, "market_id", "") or "") == ""
            ):
                continue
            if mcp_market.same_market_item(
                str(getattr(server, "market_id", "") or ""), item.id
            ):
                out.append(str(getattr(server, "id", "") or ""))
                break
    return out


async def generic_template_sandbox(
    handler: Any,
    preferred: str,
    project_id: str,
) -> str:
    catalog = _catalog(handler)
    profile = await _lookup(catalog, "sandbox", preferred) if preferred != "" else None
    if profile is not None and (
        str(getattr(profile, "project_id", "") or "") == project_id
        or str(getattr(profile, "project_id", "") or "") == ""
        or bool(getattr(profile, "shared", False))
    ):
        return str(getattr(profile, "id", "") or "")
    sandboxes: list[Any] = []
    if catalog is not None and callable(getattr(catalog, "sandboxes", None)):
        sandboxes = list(await gh.await_maybe(catalog.sandboxes()) or [])
    for profile in sandboxes:
        if str(getattr(profile, "project_id", "") or "") == project_id:
            return str(getattr(profile, "id", "") or "")
    for profile in sandboxes:
        if bool(getattr(profile, "shared", False)) or str(
            getattr(profile, "project_id", "") or ""
        ) == "":
            return str(getattr(profile, "id", "") or "")
    return ""


__all__ = [
    "adopt_generic_workflow",
    "available_generic_agent_id",
    "available_generic_rule_id",
    "available_generic_skill_id",
    "clone_generic_template_agents",
    "clone_generic_template_rules",
    "clone_generic_template_skills",
    "find_generic_project_clone",
    "generic_asset_id_candidates",
    "generic_template_sandbox",
    "remap_asset_ids",
    "resolve_generic_template_mcp",
    "upgrade_generic_template_agent",
]