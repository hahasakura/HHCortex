"""Catalog HTTP handlers."""

from __future__ import annotations

import copy
import json
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from hhcortex import locale

from . import auth_context as ac
from . import catalog_runner_binding as crb
from . import generic_workflows as gw
from . import gin_helpers as gh
from . import mcp as mcp_module
from . import mcp_market, notifications
from . import project_access as pa
from . import rooms as rooms_module
from . import skill_files as sf
from .server import HandlerBase

err_personal_mcp_clone_requires_login = "复制包含个人 MCP 的角色前请先登录"

__all__ = [
    "CatalogHandlers",
    "catalog_asset_kind_label",
    "ensure_handler",
    "err_personal_mcp_clone_requires_login",
    "filter_agents_for_project",
    "filter_owned_by_project",
    "filter_project_catalog",
    "normalize_global_rule",
    "register_routes",
    "respond_workflow_save_error",
    "validate_catalog_agent_executor",
    "workflow_has_notifications",
]


# ---------- lazy imports of non-httpapi packages ----------


def _models_module() -> Any:
    from hhcortex.domain import models

    return models


def _workflow_domain() -> Any:
    from hhcortex.domain import workflow as workflow_domain

    return workflow_domain


def _project_domain() -> Any:
    from hhcortex.domain import project as project_domain

    return project_domain


def _user_domain() -> Any:
    from hhcortex.domain import user as user_domain

    return user_domain


def _assets_domain() -> Any:
    from hhcortex.domain import assets

    return assets


def _ids_domain() -> Any:
    from hhcortex.domain import ids

    return ids


def _preview_domain() -> Any:
    from hhcortex.domain import preview as preview_domain

    return preview_domain


def _preview_build_domain() -> Any:
    from hhcortex.domain import preview_build as preview_build_domain

    return preview_build_domain


def _knowledge_ref_domain() -> Any:
    from hhcortex.domain import knowledge_ref

    return knowledge_ref


def _clone_url_domain() -> Any:
    from hhcortex.domain import clone_url

    return clone_url


def _shared_schedule_domain() -> Any:
    from hhcortex.domain import shared_schedule

    return shared_schedule


def _constants_domain() -> Any:
    from hhcortex.domain import constants

    return constants


def _catalog_repo_module() -> Any:
    from hhcortex.repo import catalog as repo_catalog

    return repo_catalog


def _catalog_files_module() -> Any:
    from hhcortex.repo import catalog_files

    return catalog_files


def _mcp_batch_module() -> Any:
    from hhcortex.repo import mcp_batch

    return mcp_batch


def _gitwork() -> Any:
    from hhcortex import gitwork

    return gitwork


def _workflow_routing_engine() -> Any:
    from hhcortex.engine import workflow_routing

    return workflow_routing


def _agent_cli_runtime() -> Any:
    from hhcortex.runtime import agent_cli

    return agent_cli


def _server_module() -> Any:
    from hhcortex.httpapi import server as server_module

    return server_module


# ---------- decode helpers ----------


def _json_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "null"


def _decode_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise gh.HTTPError(
        400,
        f"json: cannot unmarshal {_json_kind(value)} into Go struct field .{key} of type string",
    )


def _decode_bool(data: dict[str, Any], key: str) -> bool:
    value = data.get(key)
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise gh.HTTPError(
        400,
        f"json: cannot unmarshal {_json_kind(value)} into Go struct field .{key} of type bool",
    )


async def _decode_object(request: Request) -> tuple[dict[str, Any], bytes]:
    raw = await gh._read_body_limited(request, gh.DEFAULT_JSON_BODY_LIMIT)
    data = gh.parse_json(raw)
    if data is None:
        return {}, raw
    if not isinstance(data, dict):
        raise gh.HTTPError(
            400,
            f"json: cannot unmarshal {_json_kind(data)} into Go value of type struct",
        )
    return data, raw


def _scan_skill_content(raw: bytes) -> tuple[int, int]:
    """Locate the top-level JSON member "content".

    Returns (encoded_bytes, consumed_offset) with the same length and input
    offset reported for the member.
    """
    n = len(raw)

    def skip_ws(pos: int) -> int:
        while pos < n and raw[pos] in (0x20, 0x09, 0x0D, 0x0A):
            pos += 1
        return pos

    def scan_string_end(start: int) -> int:
        pos = start + 1
        while pos < n:
            byte = raw[pos]
            if byte == 0x5C:  # backslash
                pos += 2
                continue
            if byte == 0x22:  # quote
                return pos + 1
            pos += 1
        return n

    def scan_value_end(start: int) -> int:
        if start >= n:
            return n
        byte = raw[start]
        if byte == 0x22:
            return scan_string_end(start)
        if byte in (0x7B, 0x5B):  # { or [
            depth = 0
            pos = start
            while pos < n:
                current = raw[pos]
                if current == 0x22:
                    pos = scan_string_end(pos)
                    continue
                if current in (0x7B, 0x5B):
                    depth += 1
                elif current in (0x7D, 0x5D):
                    depth -= 1
                    if depth == 0:
                        return pos + 1
                pos += 1
            return n
        pos = start
        while pos < n and raw[pos] not in (0x2C, 0x7D, 0x5D, 0x20, 0x09, 0x0D, 0x0A):
            pos += 1
        return pos

    pos = skip_ws(0)
    if pos >= n or raw[pos] != 0x7B:
        return 0, n
    encoded = 0
    consumed = n
    pos += 1
    while pos < n:
        pos = skip_ws(pos)
        if pos >= n:
            break
        byte = raw[pos]
        if byte == 0x7D:  # }
            pos += 1
            consumed = pos
            break
        if byte == 0x2C:  # ,
            pos += 1
            continue
        if byte != 0x22:
            pos += 1
            continue
        key_end = scan_string_end(pos)
        try:
            key = json.loads(raw[pos:key_end].decode("utf-8"))
        except Exception:
            key = ""
        after = skip_ws(key_end)
        if after < n and raw[after] == 0x3A:  # :
            value_start = skip_ws(after + 1)
            value_end = scan_value_end(value_start)
            if key == "content":
                encoded = value_end - value_start
            pos = value_end
            continue
        pos = key_end
    return encoded, consumed


async def _decode_skill_definition(request: Request) -> Any:
    from hhcortex.domain import assets, models

    wire_limit = gh.DEFAULT_JSON_BODY_LIMIT + 6 * assets.SkillFileMaxBytes + 2
    raw = await gh._read_body_limited(request, wire_limit)
    data = gh.parse_json(raw)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise gh.HTTPError(
            400,
            f"json: cannot unmarshal {_json_kind(data)} into Go value of type struct",
        )
    encoded_bytes, consumed_offset = _scan_skill_content(raw)
    text = ""
    if "content" in data:
        content = data.get("content")
        if content is None:
            text = ""
        elif not isinstance(content, str):
            raise gh.HTTPError(
                400,
                f"json: cannot unmarshal {_json_kind(content)} into Go struct field "
                "skillJSONContent.content of type string",
            )
        else:
            text = content
        if len(text.encode("utf-8")) > assets.SkillFileMaxBytes:
            raise gh.HTTPError(
                400,
                f"skill 文件 SKILL.md 超过 {assets.SkillFileMaxBytes >> 20}MB 限制",
            )
    if consumed_offset - encoded_bytes > gh.DEFAULT_JSON_BODY_LIMIT:
        raise gh.HTTPError(400, gh.BODY_TOO_LARGE_MESSAGE)
    payload = dict(data)
    payload["content"] = text
    skill = models.SkillDefinition.from_wire(payload)
    skill.content = text
    return skill


def _from_revision(payload: Any, model_cls: Any) -> Any:
    if isinstance(payload, dict):
        data = payload
    elif isinstance(payload, (bytes, bytearray)):
        data = json.loads(bytes(payload).decode("utf-8"))
    elif isinstance(payload, str):
        data = json.loads(payload)
    else:
        raise TypeError("invalid revision payload")
    if not isinstance(data, dict):
        raise TypeError("invalid revision payload")
    return model_cls.from_wire(data)


# ---------- module-level catalog helpers ----------


def validate_catalog_agent_executor(agent: Any) -> None:
    agent.executor_id = (getattr(agent, "executor_id", "") or "").strip()
    agent.model = (getattr(agent, "model", "") or "").strip()
    agent.effort = (getattr(agent, "effort", "") or "").strip()
    if agent.executor_id == "":
        if agent.model in ("", "default") and agent.effort == "":
            agent.model = ""
            return
        # Old API callers could pin a CodeBuddy model or effort using only its ID.
        agent.executor_id = "codebuddy"
    rc_mod = _catalog_repo_module()
    executor = rc_mod.built_in_executor(agent.executor_id)
    if executor is None:
        raise ValueError(f"不支持的 CLI：{agent.executor_id}")
    if _agent_cli_runtime().agent_cli_requires_explicit_model(
        executor.kind
    ) and agent.model in ("", "default"):
        raise ValueError(f"{executor.name} 需要指定模型")
    _user_domain().validate_agent_effort(agent.effort, executor.kind)


def filter_agents_for_project(agents: list[Any], project_id: str) -> list[Any]:
    out: list[Any] = []
    for agent in agents:
        owner = (getattr(agent, "project_id", "") or "").strip()
        if owner in ("", "platform") or owner == project_id or bool(getattr(agent, "shared", False)):
            out.append(agent)
    return out


def filter_project_catalog(
    items: list[Any], project_id: str, scope: Any
) -> list[Any]:
    out: list[Any] = []
    for item in items:
        owner, shared = scope(item)
        if owner == project_id or shared:
            out.append(item)
    return out


def filter_owned_by_project(
    items: list[Any], project_id: str, owner: Any
) -> list[Any]:
    out: list[Any] = []
    for item in items:
        if owner(item) == project_id:
            out.append(item)
    return out


def workflow_has_notifications(workflow: Any) -> bool:
    if len(getattr(workflow, "notifications", None) or []) > 0:
        return True
    for node in getattr(workflow, "nodes", None) or []:
        if len(getattr(node, "notifications", None) or []) > 0:
            return True
    return False


def catalog_asset_kind_label(kind: str, lang: str) -> str:
    if kind == "沙箱":
        return locale.text(lang, "沙箱", "sandbox")
    if kind == "规则":
        return locale.text(lang, "规则", "rule")
    if kind == "技能":
        return locale.text(lang, "技能", "skill")
    if kind == "角色":
        return locale.text(lang, "角色", "role")
    if kind == "流程":
        return locale.text(lang, "流程", "LOOP")
    return kind


async def normalize_global_rule(catalog: Any, rule: Any) -> None:
    if rule is None:
        return
    if not bool(getattr(rule, "global_", False)):
        rule.workflow_ids = []
        return
    seen: set[str] = set()
    ids: list[str] = []
    for raw in list(getattr(rule, "workflow_ids", None) or []):
        rule_id = str(raw or "").strip()
        if rule_id == "" or rule_id in seen:
            continue
        wf = await gh.await_maybe(catalog.workflow(rule_id))
        if wf is None:
            raise ValueError(f"LOOP {gh.go_quote(rule_id)} 不存在")
        if (
            not bool(getattr(wf, "generic", False))
            and getattr(wf, "project_id", "") != getattr(rule, "project_id", "")
            and not bool(getattr(wf, "shared", False))
        ):
            raise ValueError(f"LOOP {gh.go_quote(rule_id)} 不属于当前项目")
        seen.add(rule_id)
        ids.append(rule_id)
    rule.workflow_ids = ids


def respond_workflow_save_error(exc: BaseException) -> Response:
    message = str(exc)
    if "revision conflict" in message:
        return gh.json_response({"error": message}, 409)
    return gh.respond(exc)


def _normalize_repository_work_branch_naming(naming: Any) -> Any:
    wd = _workflow_domain()
    rc_mod = _catalog_repo_module()
    if naming.mode != "ai" or (getattr(naming, "executor_id", "") or "").strip() == "":
        return wd.work_branch_naming_normalize(naming)
    executor = rc_mod.built_in_executor(naming.executor_id)
    if executor is None:
        raise ValueError(f"AI 分支命名不支持执行器 {gh.go_quote(naming.executor_id)}")
    prefix, sep, rest = (getattr(naming, "model", "") or "").strip().partition(":")
    qualified = sep == ":"
    if qualified:
        model_executor = rc_mod.built_in_executor_for_kind(prefix)
        if model_executor is not None:
            if model_executor.kind != executor.kind:
                raise ValueError("模型 ID 与所选 CLI 不匹配")
            next_id, sep2, _tail = rest.strip().partition(":")
            if sep2 == ":" and rc_mod.built_in_executor_for_kind(next_id) is not None:
                raise ValueError("请填写模型的原始 ID")
            naming.model = rest
    return wd.work_branch_naming_normalize(naming)


async def _lookup_rule_shared(catalog: Any, rule_id: str) -> tuple[bool, bool]:
    item = await gh.await_maybe(catalog.rule(rule_id))
    if item is None:
        return False, False
    return bool(getattr(item, "shared", False)), True


async def _lookup_skill_shared(catalog: Any, skill_id: str) -> tuple[bool, bool]:
    item = await gh.await_maybe(catalog.skill(skill_id))
    if item is None:
        return False, False
    return bool(getattr(item, "shared", False)), True


async def _lookup_sandbox_shared(catalog: Any, sandbox_id: str) -> tuple[bool, bool]:
    item = await gh.await_maybe(catalog.sandbox(sandbox_id))
    if item is None:
        return False, False
    return bool(getattr(item, "shared", False)), True


class CatalogHandlers(HandlerBase):
    """Handler group for /api repositories, agents, rules, skills, sandboxes and workflows."""

    def _store(self) -> Any:
        store = getattr(self, "store", None)
        if store is None:
            store = getattr(getattr(self, "server", None), "store", None)
        return store

    def _catalog(self) -> Any:
        store = self._store()
        return getattr(store, "catalog", None) if store is not None else None

    def _projects(self) -> Any:
        store = self._store()
        return getattr(store, "projects", None) if store is not None else None

    def _users(self) -> Any:
        store = self._store()
        return getattr(store, "users", None) if store is not None else None

    def _evolution(self) -> Any:
        store = self._store()
        return getattr(store, "evolution", None) if store is not None else None

    def _runs(self) -> Any:
        store = self._store()
        return getattr(store, "runs", None) if store is not None else None

    def _issues(self) -> Any:
        store = self._store()
        return getattr(store, "issues", None) if store is not None else None

    def _project_credentials(self) -> Any:
        store = self._store()
        return getattr(store, "project_credentials", None) if store is not None else None

    def _route_template(self, request: Request) -> str:
        matcher = getattr(self.server, "match_route_path", None)
        if callable(matcher):
            try:
                found = matcher(request.method.upper(), request.url.path)
                if found:
                    return str(found[0])
            except Exception:
                return request.url.path
        return request.url.path

    async def _notifications_access(
        self, request: Request, project_id: str
    ) -> Response | None:
        handler = notifications.ensure_handler(self.server)
        denied = await handler.access(request, self.server, project_id, True)
        return denied if isinstance(denied, Response) else None

    # ---------- repositories ----------

    async def _can_manage_project_repositories(
        self, request: Request, project_id: str
    ) -> Response | None:
        if not ac.auth_required():
            return None
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        if await ac.is_platform_admin(request, self.server):
            return None
        projects = self._projects()
        project = (
            await gh.await_maybe(projects.project(project_id))
            if projects is not None
            else None
        )
        if project is not None:
            try:
                owner_id = int(getattr(project, "owner_id", 0) or 0)
                user_id = int(getattr(user, "id", 0) or 0)
            except Exception:
                owner_id, user_id = -1, 0
            if owner_id == user_id:
                return None
        return gh.json_response(
            {"error": "只有项目 Owner 或平台管理员可以管理项目仓库"}, 403
        )

    async def _save_repository(self, catalog: Any, v: Any) -> Response:
        projects = self._projects()
        project = (
            await gh.await_maybe(projects.project(v.project_id))
            if projects is not None
            else None
        )
        if project is None:
            return gh.json_response({"error": "project not found"}, 400)
        try:
            await gh.await_maybe(catalog.put_repository(v))
        except Exception as exc:
            return gh.respond(exc)
        models = _models_module()
        stored = await gh.await_maybe(catalog.repository(v.id))
        if stored is None:
            stored = models.Repository()
        return gh.json_response(_project_domain().public_repository(stored))

    async def repositories(self, request: Request) -> Response:
        catalog = self._catalog()
        method = request.method.upper()
        if method == "GET":
            repos = list(await gh.await_maybe(catalog.repositories()) or [])
            allowed, restricted = await pa.visible_project_id_set(request, self.server)
            if restricted:
                allowed_set = allowed or set()
                repos = [
                    r
                    for r in repos
                    if getattr(r, "project_id", "") == ""
                    or getattr(r, "project_id", "") in allowed_set
                ]
            return gh.json_response(_project_domain().public_repositories(repos))
        if method == "DELETE":
            repo_id = gh.query(request, "id").strip()
            if repo_id == "":
                return gh.json_response({"error": "id is required"}, 400)
            existing = await gh.await_maybe(catalog.repository(repo_id))
            if existing is not None:
                denied = await self._can_manage_project_repositories(
                    request, getattr(existing, "project_id", "")
                )
                if denied is not None:
                    return denied
            try:
                await gh.await_maybe(catalog.delete_repository(repo_id))
            except Exception as exc:
                return gh.respond(exc)
            projects = self._projects()
            if projects is not None:
                try:
                    project_items = list(await gh.await_maybe(projects.projects()) or [])
                except Exception:
                    project_items = []
                for project in project_items:
                    if getattr(project, "default_repository_id", "") == repo_id:
                        project.default_repository_id = ""
                        try:
                            await gh.await_maybe(projects.put_project(project))
                        except Exception:
                            pass
            return gh.json_response({"status": "deleted"})
        if method not in ("POST", "PUT"):
            return gh.empty_response(200)
        try:
            data, _raw = await _decode_object(request)
            repo_url = _decode_string(data, "repoUrl")
            raw_url = _decode_string(data, "url")
            preferred_present = (
                "preferredSandboxId" in data
                and data.get("preferredSandboxId") is not None
            )
            raw_pref = (
                _decode_string(data, "preferredSandboxId")
                if preferred_present
                else ""
            )
        except Exception as exc:
            return gh.respond(exc)
        models = _models_module()
        try:
            v = models.Repository.from_wire(data)
        except Exception as exc:
            return gh.respond(exc)
        if v.id == "":
            v.id = f"repo-{time.time_ns()}"
        v.id = (v.id or "").strip()
        v.project_id = (v.project_id or "").strip()
        v.name = (v.name or "").strip()
        v.gongfeng_project_id = (v.gongfeng_project_id or "").strip()
        v.default_branch = (v.default_branch or "").strip()
        v.web_url = (v.web_url or "").strip()
        v.clone_url = (v.clone_url or "").strip()
        v.integrate_branch = _workflow_domain().normalize_integrate_branch(
            v.integrate_branch
        )
        existing = await gh.await_maybe(catalog.repository(v.id))
        if existing is not None:
            denied = await self._can_manage_project_repositories(
                request, getattr(existing, "project_id", "")
            )
            if denied is not None:
                return denied
        denied = await self._can_manage_project_repositories(request, v.project_id)
        if denied is not None:
            return denied
        existing_project_id = (
            getattr(existing, "project_id", "") if existing is not None else ""
        )
        if preferred_present:
            v.preferred_sandbox_id = raw_pref.strip()
        elif existing is not None:
            v.preferred_sandbox_id = getattr(existing, "preferred_sandbox_id", "")
        if v.preferred_sandbox_id != "" and (
            preferred_present or v.project_id != existing_project_id
        ):
            try:
                profile = await gh.await_maybe(
                    catalog.conversation_sandbox(v.project_id, v.preferred_sandbox_id)
                )
            except Exception:
                return gh.json_response(
                    {"error": "请选择本项目或共享的非特权沙箱"}, 400
                )
            if profile is None or bool(getattr(profile, "privileged", False)):
                return gh.json_response(
                    {"error": "请选择本项目或共享的非特权沙箱"}, 400
                )
        if v.work_branch_naming is not None:
            try:
                v.work_branch_naming = _normalize_repository_work_branch_naming(
                    copy.deepcopy(v.work_branch_naming)
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        elif existing is not None:
            naming = getattr(existing, "work_branch_naming", None)
            v.work_branch_naming = copy.deepcopy(naming) if naming is not None else None
        if ac.auth_required() and not await ac.is_platform_admin(
            request, self.server
        ):
            v.local_path = ""
            ex = await gh.await_maybe(catalog.repository(v.id))
            if ex is not None:
                v.local_path = getattr(ex, "local_path", "")
        primary = repo_url.strip()
        if primary == "":
            primary = raw_url.strip()
        ssh_reference = primary
        if ssh_reference == "":
            ssh_reference = v.clone_url
        github_shorthand = primary != "" and primary.removeprefix(
            "git clone "
        ).startswith("github:")
        gitwork = _gitwork()
        if v.provider == "ssh" or (
            gitwork.IsSSHReference(ssh_reference) and not github_shorthand
        ):
            try:
                remote = gitwork.ParseSSHRemote(ssh_reference)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            if repo_url != "" and raw_url != "":
                try:
                    other = gitwork.ParseSSHRemote(raw_url)
                except Exception:
                    return gh.json_response({"error": "repoUrl 与 url 指向不同仓库"}, 400)
                if other.url != remote.url:
                    return gh.json_response({"error": "repoUrl 与 url 指向不同仓库"}, 400)
            if not _user_domain().valid_cli_base_url(v.web_url):
                return gh.json_response(
                    {"error": "仓库网页地址必须是无凭据的 HTTP(S) 地址"}, 400
                )
            v.provider = "ssh"
            v.clone_url = remote.url
            v.gongfeng_project_id = ""
            if v.name == "":
                path = getattr(remote, "path", "") or ""
                v.name = path[path.rfind("/") + 1 :].removesuffix(".git")
            if v.default_branch == "":
                v.default_branch = "main"
            return await self._save_repository(catalog, v)
        if ssh_reference.startswith("git clone "):
            reference = ssh_reference.removeprefix("git clone ")
            clone_command = True
        else:
            reference = ssh_reference
            clone_command = False
        reference = reference.strip().lower()
        plain_http = reference.startswith("http://")
        pj = _project_domain()
        _info, known_host = pj.parse_repository_url(ssh_reference)
        if (
            v.provider in ("https", "http")
            or (plain_http and clone_command)
            or (
                not known_host
                and (plain_http or reference.startswith("https://"))
            )
        ):
            try:
                remote, name = gitwork.GitHTTPRepositoryURL(ssh_reference)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            for candidate in (repo_url, raw_url, v.clone_url):
                if candidate == "":
                    continue
                try:
                    other, _other_name = gitwork.GitHTTPRepositoryURL(candidate)
                except Exception:
                    return gh.json_response(
                        {"error": "仓库地址与 cloneUrl 不一致"}, 400
                    )
                if other != remote:
                    return gh.json_response(
                        {"error": "仓库地址与 cloneUrl 不一致"}, 400
                    )
            if not _user_domain().valid_cli_base_url(v.web_url):
                return gh.json_response(
                    {"error": "仓库网页地址必须是不含凭据的 HTTP(S) 地址"}, 400
                )
            endpoint, _ok = gitwork.GitHTTPRemoteEndpoint(remote)
            if v.provider in ("https", "http") and v.provider != endpoint.scheme:
                return gh.json_response(
                    {"error": "仓库地址与所选 HTTP(S) 协议不一致"}, 400
                )
            v.provider = endpoint.scheme
            v.clone_url = remote
            v.gongfeng_project_id = ""
            if v.web_url == "":
                v.web_url = remote.removesuffix(".git")
            if v.name == "":
                v.name = name
            if v.default_branch == "":
                v.default_branch = "main"
            return await self._save_repository(catalog, v)
        parsed = None
        parsed_ok = False
        for candidate in (
            repo_url.strip(),
            raw_url.strip(),
            v.clone_url,
            v.web_url,
            v.gongfeng_project_id,
        ):
            info, ok = pj.parse_repository_url(candidate)
            if ok:
                parsed, parsed_ok = info, True
                break
        if primary != "":
            info, ok = pj.parse_repository_url(primary)
            if not ok:
                return gh.json_response(
                    {"error": "请填写完整的 GitHub、HTTP(S) 或 Git SSH 仓库地址"}, 400
                )
            if repo_url != "" and raw_url != "":
                other, other_ok = pj.parse_repository_url(raw_url)
                if not other_ok or other.project != info.project:
                    return gh.json_response(
                        {"error": "repoUrl 与 url 指向不同仓库"}, 400
                    )
            parsed, parsed_ok = info, True
            v.gongfeng_project_id = info.project
            v.web_url = info.web_url
            v.clone_url = info.clone_url
        if v.gongfeng_project_id != "":
            info1, ok1 = pj.parse_repository_url(v.gongfeng_project_id)
            if ok1:
                v.gongfeng_project_id = info1.project
            else:
                info2, ok2 = pj.parse_gongfeng_repo_url(v.gongfeng_project_id)
                if ok2 and not any(ch in v.gongfeng_project_id for ch in ":@"):
                    v.gongfeng_project_id = info2.project
                    if not parsed_ok:
                        parsed, parsed_ok = info2, True
                elif not v.gongfeng_project_id.startswith(
                    "github:"
                ) and not pj.is_safe_gongfeng_project_id(v.gongfeng_project_id):
                    return gh.json_response(
                        {"error": "仓库链接无法识别：请提供有效的 GitHub 仓库地址"}, 400
                    )
        if parsed_ok and parsed is not None:
            if v.gongfeng_project_id == "":
                v.gongfeng_project_id = parsed.project
            if v.web_url == "":
                v.web_url = parsed.web_url
            if v.clone_url == "":
                v.clone_url = parsed.clone_url
            if v.name == "":
                v.name = parsed.name
        if v.gongfeng_project_id != "":
            if v.web_url == "":
                v.web_url = (
                    "https://"
                    + pj.gongfeng_repository_host()
                    + "/"
                    + v.gongfeng_project_id
                )
            if v.clone_url == "":
                v.clone_url = v.web_url + ".git"
            if v.name == "":
                v.name = v.gongfeng_project_id[v.gongfeng_project_id.rfind("/") + 1 :]
        if v.project_id == "" or v.name == "" or v.gongfeng_project_id == "":
            return gh.json_response(
                {
                    "error": "请提供 projectId 和 GitHub 仓库地址 repoUrl，名称和仓库标识会自动识别"
                },
                400,
            )
        if v.gongfeng_project_id.startswith("github:"):
            v.provider = "github"
            if v.default_branch == "":
                v.default_branch = "main"
        if v.provider == "":
            v.provider = "gongfeng"
        if v.provider not in ("gongfeng", "github"):
            return gh.json_response({"error": "provider must be github or gongfeng"}, 400)
        if v.default_branch == "":
            v.default_branch = "master"
        cu = _clone_url_domain()
        if cu.url_has_credentials(v.web_url):
            return gh.json_response(
                {"error": "webUrl 不能包含账号、密码或 Token，请去掉 @ 前的部分"}, 400
            )
        if v.clone_url != "":
            if cu.url_has_credentials(v.clone_url):
                return gh.json_response(
                    {
                        "error": "cloneUrl 不能包含账号、密码或 Token，请去掉 @ 前的部分，并在个人配置中填写 Git Token"
                    },
                    400,
                )
            allow_local = (not ac.auth_required()) or await ac.is_platform_admin(
                request, self.server
            )
            try:
                gitwork.ValidateRemoteURL(v.clone_url, allow_local)
            except Exception as exc:
                return gh.json_response({"error": "cloneUrl 无效：" + str(exc)}, 400)
        return await self._save_repository(catalog, v)

    async def repository(self, request: Request) -> Response:
        params = request.path_params or {}
        repo_id = str(params.get("id") or "")
        catalog = self._catalog()
        repo = await gh.await_maybe(catalog.repository(repo_id))
        if repo is None:
            return gh.json_response({"error": "repository not found"}, 404)
        denied = await pa.require_project_reader(
            request, self.server, getattr(repo, "project_id", "")
        )
        if denied is not None:
            return denied
        return gh.json_response(_project_domain().public_repository(repo))

    # ---------- agents ----------

    async def _require_agent_writer(
        self, request: Request, agent: Any
    ) -> Response | None:
        if (getattr(agent, "project_id", "") or "").strip() == "":
            return await pa.require_platform_admin(request, self.server)
        return await pa.require_project_writer(
            request, self.server, getattr(agent, "project_id", "")
        )

    async def _shared_agent_references(
        self, catalog: Any, kind: str, asset_id: str
    ) -> bool:
        for agent in list(await gh.await_maybe(catalog.agents()) or []):
            if not bool(getattr(agent, "shared", False)):
                continue
            refs = (
                getattr(agent, "skills", None)
                if kind == "skill"
                else getattr(agent, "rules", None)
            )
            if asset_id in list(refs or []):
                return True
        return False

    async def _agent_names_referencing(
        self, catalog: Any, kind: str, asset_id: str
    ) -> list[str]:
        names: list[str] = []
        for agent in list(await gh.await_maybe(catalog.agents()) or []):
            refs = (
                getattr(agent, "skills", None)
                if kind == "skill"
                else getattr(agent, "rules", None)
            )
            if asset_id in list(refs or []):
                names.append(getattr(agent, "name", ""))
        return names

    async def _shared_schedule_references(self, kind: str, asset_id: str) -> bool:
        catalog = self._catalog()
        shared_schedule = _shared_schedule_domain()
        items = await gh.await_maybe(catalog.shared_schedule_tasks())
        for latest in list(items or []):
            if shared_schedule.shared_schedule_version_has_asset(
                latest, kind, asset_id
            ):
                return True
        return False

    async def _block_shared_schedule_unshare(
        self, kind: str, asset_id: str, conflict_message: str
    ) -> Response | None:
        try:
            referenced = await self._shared_schedule_references(kind, asset_id)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 500)
        if referenced:
            return gh.json_response({"error": conflict_message}, 409)
        return None

    async def _shared_workflow_uses_agent(self, agent: Any) -> bool:
        catalog = self._catalog()
        agent_id = getattr(agent, "id", "")
        for workflow in list(await gh.await_maybe(catalog.workflows()) or []):
            if not bool(getattr(workflow, "shared", False)) or bool(
                getattr(workflow, "generic", False)
            ):
                continue
            shadows = await gh.await_maybe(
                catalog.agent_shadows_template_outside(
                    agent, getattr(workflow, "project_id", "")
                )
            )
            if shadows:
                continue
            for node in getattr(workflow, "nodes", None) or []:
                if (
                    str(getattr(node, "type", "") or "") == "agent"
                    and (getattr(node, "agent_id", "") or "").strip() == agent_id
                ):
                    return True
        return False

    async def _shared_workflow_uses_sandbox(
        self, catalog: Any, sandbox_id: str
    ) -> bool:
        sandbox_id = str(sandbox_id).strip()
        canonical = sandbox_id
        profile = await gh.await_maybe(catalog.sandbox(sandbox_id))
        if profile is not None and str(getattr(profile, "id", "") or "").strip() != "":
            canonical = str(profile.id).strip()
        for workflow in list(await gh.await_maybe(catalog.workflows()) or []):
            if not bool(getattr(workflow, "shared", False)) or bool(
                getattr(workflow, "auto_select_sandbox", False)
            ):
                continue
            ref = str(getattr(workflow, "sandbox_profile_id", "") or "").strip()
            if (
                ref.casefold() == sandbox_id.casefold()
                or ref.casefold() == canonical.casefold()
            ):
                return True
        return False

    async def _workflow_names_referencing_sandbox(
        self, catalog: Any, sandbox_id: str
    ) -> list[str]:
        sandbox_id = str(sandbox_id).strip()
        canonical = sandbox_id
        profile = await gh.await_maybe(catalog.sandbox(sandbox_id))
        if profile is not None and str(getattr(profile, "id", "") or "").strip() != "":
            canonical = str(profile.id).strip()
        names: list[str] = []
        for workflow in list(await gh.await_maybe(catalog.workflows()) or []):
            if bool(getattr(workflow, "auto_select_sandbox", False)):
                continue
            ref = str(getattr(workflow, "sandbox_profile_id", "") or "").strip()
            if (
                ref.casefold() == sandbox_id.casefold()
                or ref.casefold() == canonical.casefold()
            ):
                names.append(getattr(workflow, "name", ""))
        return names

    async def _clone_agent_mcp_servers(
        self,
        ids: list[str],
        project_id: str,
        user_id: int,
        can_copy_project: Any,
    ) -> tuple[list[str] | None, BaseException | None]:
        catalog = self._catalog()
        store = self._store()
        mcp_batch = _mcp_batch_module()
        out: list[str] = []
        changes: list[Any] = []
        for mcp_id in ids:
            source = await gh.await_maybe(catalog.mcp_server(mcp_id))
            if source is None:
                continue
            scope = str(getattr(source, "scope", "") or "")
            if scope == "personal":
                if user_id <= 0:
                    return None, ValueError(err_personal_mcp_clone_requires_login)
                if int(getattr(source, "owner_user_id", 0) or 0) == user_id:
                    out.append(source.id)
                continue
            if scope == "project":
                if getattr(source, "project_id", "") == project_id:
                    out.append(source.id)
                    continue
            else:
                continue
            market_id = str(getattr(source, "market_id", "") or "")
            if market_id != "":
                servers = list(await gh.await_maybe(catalog.mcp_servers()) or [])
                found = None
                for existing in servers:
                    if (
                        str(getattr(existing, "scope", "") or "") == "project"
                        and getattr(existing, "project_id", "") == project_id
                        and str(getattr(existing, "market_id", "") or "") == market_id
                    ):
                        found = existing
                        break
                if found is not None:
                    out.append(found.id)
                    continue
            copyable = bool(await gh.await_maybe(can_copy_project(source.project_id)))
            if not copyable:
                if market_id != "":
                    installed, _ok, install_err = await mcp_market.install_market_mcp(
                        store, market_id, project_id
                    )
                    if install_err is None:
                        if installed is not None and installed.id not in out:
                            out.append(installed.id)
                    elif not (
                        isinstance(install_err, ValueError)
                        and str(install_err) == mcp_market.MCP_MARKET_ITEM_MISSING
                    ):
                        return None, install_err
                continue
            source = copy.deepcopy(source)
            install_key = mcp_market._install_id_key(self.server)
            source.id = await gh.await_maybe(
                mcp_market.destination_mcp_install_id(
                    store,
                    install_key,
                    "clone-" + str(source.id),
                    "project",
                    project_id,
                )
            )
            if source.id in out:
                continue
            if await gh.await_maybe(catalog.mcp_server(source.id)) is None:
                source.project_id = project_id
                source.owner_user_id = 0
                changes.append(mcp_batch.MCPServerChange(definition=source))
            out.append(source.id)
        if changes:
            try:
                await gh.await_maybe(catalog.save_mcp_servers(changes))
            except Exception as exc:
                return None, exc
        return out, None

    async def agents(self, request: Request) -> Response:
        lang = locale.request_language(request)
        catalog = self._catalog()
        method = request.method.upper()
        if method == "GET":
            agents = list(await gh.await_maybe(catalog.agents()) or [])
            project_id = gh.query(request, "projectId").strip()
            if project_id != "":
                agents = filter_agents_for_project(agents, project_id)
            if lang == locale.ENGLISH:
                server_module = _server_module()
                wd = _workflow_domain()
                localized: list[Any] = []
                for agent in agents:
                    if server_module._is_built_in_template_agent(agent):
                        agent = wd.localized_template_role(agent, lang)
                    localized.append(agent)
                agents = localized
            return gh.json_response(agents)
        if method == "PUT":
            models = _models_module()
            try:
                v = await gh.decode(request, models.AgentDefinition)
            except Exception as exc:
                return gh.respond(exc)
            if v.id == "":
                return gh.empty_response(200)
            v.id = (v.id or "").strip()
            v.project_id = (v.project_id or "").strip()
            existing = await gh.await_maybe(catalog.agent(v.id))
            existing_owner = (
                (getattr(existing, "project_id", "") or "").strip()
                if existing is not None
                else ""
            )
            existing_platform = existing is not None and existing_owner in ("", "platform")
            if existing is not None:
                if existing_platform:
                    denied = await pa.require_platform_admin(request, self.server)
                    if denied is not None:
                        return denied
                    # Platform-level generic roles always stay owned by the platform.
                    v.project_id = ""
                else:
                    if v.project_id == "platform":
                        v.project_id = ""
                    if v.project_id == "":
                        v.project_id = existing_owner
                    if existing_owner != "" and existing_owner != v.project_id:
                        return gh.json_response(
                            {
                                "error": locale.text(
                                    lang,
                                    "角色标识已被其他项目使用",
                                    "This role ID is already used by another project.",
                                )
                            },
                            409,
                        )
            else:
                if v.project_id == "platform":
                    v.project_id = ""
                try:
                    _ids_domain().validate_resource_id(v.id)
                except Exception as exc:
                    return gh.json_response(
                        {"error": locale.text(lang, "角色", "Role ") + str(exc)}, 400
                    )
            if v.project_id == "":
                # A role without projectId is a platform-level generic role (通用角色)
                # shared by every project; only platform administrators may maintain it.
                denied = await pa.require_platform_admin(request, self.server)
                if denied is not None:
                    return denied
                v.shared = bool(getattr(existing, "shared", False)) if existing is not None else False
            else:
                projects = self._projects()
                project = (
                    await gh.await_maybe(projects.project(v.project_id))
                    if projects is not None
                    else None
                )
                if project is None:
                    return gh.json_response({"error": "project not found"}, 404)
                denied = await pa.require_project_writer(
                    request, self.server, v.project_id
                )
                if denied is not None:
                    return denied
            try:
                validate_catalog_agent_executor(v)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            v.execution_runner_id = (v.execution_runner_id or "").strip()
            denied = await crb.validate_role_runner_binding(request, self, v)
            if denied is not None:
                return denied
            try:
                _workflow_domain().validate_verification_gates(v.verification)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            existing = await gh.await_maybe(catalog.agent(v.id))
            had_existing = existing is not None
            if had_existing and existing.shared and not v.shared:
                if await self._shared_workflow_uses_agent(existing):
                    return gh.json_response(
                        {
                            "error": locale.text(
                                lang,
                                "该角色仍被共享 LOOP 引用，不能取消共享",
                                "This role is still referenced by a shared LOOP and cannot be unshared.",
                            )
                        },
                        409,
                    )
                denied = await self._block_shared_schedule_unshare(
                    "agent",
                    v.id,
                    locale.text(
                        lang,
                        "该角色仍被共享任务引用，不能取消共享",
                        "This role is still referenced by a shared task and cannot be unshared.",
                    ),
                )
                if denied is not None:
                    return denied
            if v.version == 0:
                v.version = 1
            try:
                await gh.await_maybe(catalog.put_agent_with_sharing(v))
            except Exception as exc:
                return gh.respond(exc)
            if had_existing and existing.prompt != v.prompt:
                user = await ac.request_user(request, True, self.server)
                uid = int(getattr(user, "id", 0) or 0) if user is not None else 0
                evolution = self._evolution()
                if evolution is not None:
                    try:
                        from .evolution_sop import catalog_edit_source

                        source, note = catalog_edit_source()
                        await gh.await_maybe(
                            evolution.record_asset_edit(
                                "agent",
                                v.id,
                                existing.prompt,
                                v.prompt,
                                source,
                                note,
                                uid,
                            )
                        )
                    except Exception:
                        pass
            stored = await gh.await_maybe(catalog.agent(v.id))
            if stored is None:
                stored = models.AgentDefinition()
            return gh.json_response(stored)
        return gh.empty_response(200)

    async def agent(self, request: Request) -> Response:
        params = request.path_params or {}
        agent_id = str(params.get("id") or "")
        catalog = self._catalog()
        current = await gh.await_maybe(catalog.agent(agent_id))
        if current is None:
            return gh.json_response({"error": "agent not found"}, 404)
        method = request.method.upper()
        template = self._route_template(request)
        if method != "GET" and template != "/api/agents/:id/clone":
            denied = await self._require_agent_writer(request, current)
            if denied is not None:
                return denied
        models = _models_module()
        if template == "/api/agents/:id":
            if method == "DELETE":
                v = await gh.await_maybe(catalog.agent(agent_id))
                if v is None:
                    v = current
                if bool(getattr(v, "shared", False)):
                    return gh.json_response(
                        {"error": "共享状态的角色不能删除，请先取消共享"}, 409
                    )
                names = list(
                    await gh.await_maybe(catalog.workflow_names_using_agent(v)) or []
                )
                if names:
                    joined = ", ".join(str(name) for name in names)
                    return gh.json_response(
                        {
                            "error": f"角色仍被 {len(names)} 个流程引用（{joined}），请先解除引用"
                        },
                        409,
                    )
                try:
                    await gh.await_maybe(catalog.delete_agent(agent_id))
                except Exception as exc:
                    return gh.respond(exc)
                return gh.empty_response(204)
            v = await gh.await_maybe(catalog.agent(agent_id))
            if v is None:
                v = models.AgentDefinition()
            return gh.json_response(v)
        if template == "/api/agents/:id/revisions":
            revs = await gh.await_maybe(catalog.revisions("agent", agent_id))
            return gh.json_response(list(revs or []))
        if template == "/api/agents/:id/revisions/:rev":
            rev = await gh.await_maybe(catalog.revision(str(params.get("rev") or "")))
            if (
                rev is None
                or getattr(rev, "kind", "") != "agent"
                or getattr(rev, "entity_id", "") != agent_id
            ):
                return gh.json_response({"error": "agent revision not found"}, 404)
            return gh.json_response(rev)
        if template == "/api/agents/:id/revisions/:rev/restore":
            rev_id = str(params.get("rev") or "")
            rev = await gh.await_maybe(catalog.revision(rev_id))
            if (
                rev is None
                or getattr(rev, "kind", "") != "agent"
                or getattr(rev, "entity_id", "") != agent_id
            ):
                return gh.json_response({"error": "agent revision not found"}, 400)
            try:
                restored = _from_revision(
                    getattr(rev, "payload", None), models.AgentDefinition
                )
            except Exception:
                return gh.json_response({"error": "invalid agent revision"}, 400)
            restored.id = current.id
            restored.project_id = current.project_id
            denied = await crb.validate_role_runner_binding(request, self, restored)
            if denied is not None:
                return denied
            if bool(getattr(current, "shared", False)) and not bool(
                getattr(restored, "shared", False)
            ):
                if await self._shared_workflow_uses_agent(current):
                    return gh.json_response(
                        {"error": "该角色仍被共享 LOOP 引用，不能取消共享"}, 409
                    )
                denied = await self._block_shared_schedule_unshare(
                    "agent", agent_id, "该角色仍被共享任务引用，不能取消共享"
                )
                if denied is not None:
                    return denied
            try:
                stored = await gh.await_maybe(catalog.restore_agent_revision(rev_id))
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(stored)
        if template == "/api/agents/:id/clone":
            try:
                data, _raw = await _decode_object(request)
                req_id = _decode_string(data, "id")
                req_name = _decode_string(data, "name")
                req_project = _decode_string(data, "projectId")
            except Exception as exc:
                return gh.respond(exc)
            if req_id == "" or req_name == "":
                return gh.json_response({"error": "id and name are required"}, 400)
            if await gh.await_maybe(catalog.agent(req_id)) is None:
                try:
                    _ids_domain().validate_resource_id(req_id)
                except Exception as exc:
                    return gh.json_response({"error": "角色" + str(exc)}, 400)
            v = copy.deepcopy(current)
            target_project = req_project.strip()
            projects = self._projects()
            project = (
                await gh.await_maybe(projects.project(target_project))
                if projects is not None
                else None
            )
            if project is None:
                return gh.json_response({"error": "project not found"}, 404)
            denied = await pa.require_project_writer(
                request, self.server, target_project
            )
            if denied is not None:
                return denied
            taken = await gh.await_maybe(catalog.agent(req_id))
            if taken is not None:
                denied = await self._require_agent_writer(request, taken)
                if denied is not None:
                    return denied
            user = await ac.request_user(request, True, self.server)
            user_id = int(getattr(user, "id", 0) or 0) if user is not None else 0
            source_writable = await pa.project_writer_allowed(
                request, self.server, v.project_id, user_id
            )
            if not v.shared and not source_writable:
                source_project = (
                    await gh.await_maybe(projects.project(v.project_id))
                    if projects is not None
                    else None
                )
                is_member = False
                if source_project is not None and user_id > 0:
                    for member in getattr(source_project, "members", None) or []:
                        if int(getattr(member, "user_id", 0) or 0) == user_id:
                            is_member = True
                            break
                if source_project is None or user_id <= 0 or not is_member:
                    return gh.json_response(
                        {"error": "无权复制源项目中未共享的角色"}, 403
                    )
            if v.shared and source_writable:
                try:
                    await gh.await_maybe(catalog.share_agent_assets(v))
                except Exception as exc:
                    return gh.respond(exc)

            async def can_copy_project(pid: str) -> bool:
                proj = (
                    await gh.await_maybe(projects.project(pid))
                    if projects is not None
                    else None
                )
                if proj is None:
                    return False
                return await pa.project_writer_allowed(
                    request, self.server, pid, user_id
                )

            mcp_servers, err = await self._clone_agent_mcp_servers(
                list(getattr(v, "mcp_servers", None) or []),
                target_project,
                user_id,
                can_copy_project,
            )
            if err is not None:
                if str(err) == err_personal_mcp_clone_requires_login:
                    return gh.json_response({"error": str(err)}, 401)
                return await mcp_module.respond_mcp_write_error(err)
            v.id = req_id
            v.name = req_name
            if v.project_id != target_project:
                v.execution_runner_id = ""
            v.project_id = target_project
            v.mcp_servers = mcp_servers or []
            v.shared = False
            v.version = 1
            v.updated_at = None
            try:
                await gh.await_maybe(catalog.put_agent(v))
            except Exception as exc:
                return gh.respond(exc)
            stored = await gh.await_maybe(catalog.agent(v.id))
            if stored is None:
                stored = models.AgentDefinition()
            return gh.json_response(stored, 201)
        return gh.empty_response(404)

    # ---------- rules ----------

    async def rules(self, request: Request) -> Response:
        catalog = self._catalog()
        method = request.method.upper()
        if method == "GET":
            items = list(await gh.await_maybe(catalog.rules()) or [])
            project_id = gh.query(request, "projectId").strip()
            if project_id != "":
                items = filter_owned_by_project(
                    items, project_id, lambda item: getattr(item, "project_id", "")
                )
            return gh.json_response(items)
        if method == "DELETE":
            return await self._delete_catalog_asset(
                request,
                "规则",
                "rule not found",
                lambda rid: _lookup_rule_shared(catalog, rid),
                lambda rid: self._agent_names_referencing(catalog, "rule", rid),
                "角色",
                catalog.delete_rule,
            )
        if method == "PUT":
            models = _models_module()
            try:
                v = await gh.decode(request, models.RuleDefinition)
            except Exception as exc:
                return gh.respond(exc)
            v.id = (v.id or "").strip()
            v.project_id = (v.project_id or "").strip()
            if v.id == "" or v.name == "" or v.project_id == "":
                return gh.json_response(
                    {"error": "id, name and projectId are required"}, 400
                )
            projects = self._projects()
            project = (
                await gh.await_maybe(projects.project(v.project_id))
                if projects is not None
                else None
            )
            if project is None:
                return gh.json_response({"error": "project not found"}, 404)
            existing = await gh.await_maybe(catalog.rule(v.id))
            had_existing = existing is not None
            if (
                had_existing
                and getattr(existing, "project_id", "") != ""
                and getattr(existing, "project_id", "") != v.project_id
            ):
                return gh.json_response(
                    {"error": "rule id is already used by another project"}, 409
                )
            if (
                had_existing
                and bool(getattr(existing, "shared", False))
                and not v.shared
                and await self._shared_agent_references(catalog, "rule", v.id)
            ):
                return gh.json_response(
                    {"error": "该规则仍被共享角色引用，不能取消共享"}, 409
                )
            try:
                await normalize_global_rule(catalog, v)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                await gh.await_maybe(catalog.put_rule(v))
            except Exception as exc:
                return gh.respond(exc)
            if had_existing and existing.content != v.content:
                user = await ac.request_user(request, True, self.server)
                uid = int(getattr(user, "id", 0) or 0) if user is not None else 0
                evolution = self._evolution()
                if evolution is not None:
                    try:
                        from .evolution_sop import catalog_edit_source

                        source, note = catalog_edit_source()
                        await gh.await_maybe(
                            evolution.record_asset_edit(
                                "rule",
                                v.id,
                                existing.content,
                                v.content,
                                source,
                                note,
                                uid,
                            )
                        )
                    except Exception:
                        pass
            return gh.respond(None)
        return gh.empty_response(200)

    # ---------- skills ----------

    async def skills(self, request: Request) -> Response:
        catalog = self._catalog()
        method = request.method.upper()
        if method == "GET":
            items = list(await gh.await_maybe(catalog.skills()) or [])
            project_id = gh.query(request, "projectId").strip()
            if project_id != "":
                if gh.query(request, "includeShared") == "true":
                    items = filter_project_catalog(
                        items,
                        project_id,
                        lambda item: (
                            getattr(item, "project_id", ""),
                            bool(getattr(item, "shared", False)),
                        ),
                    )
                else:
                    items = filter_owned_by_project(
                        items, project_id, lambda item: getattr(item, "project_id", "")
                    )
            return gh.json_response(items)
        if method == "DELETE":
            return await self._delete_catalog_asset(
                request,
                "技能",
                "skill not found",
                lambda sid: _lookup_skill_shared(catalog, sid),
                lambda sid: self._agent_names_referencing(catalog, "skill", sid),
                "角色",
                catalog.delete_skill,
            )
        if method == "PUT":
            catalog_files = _catalog_files_module()
            try:
                v = await _decode_skill_definition(request)
            except Exception as exc:
                return gh.respond(exc)
            v.id = (v.id or "").strip()
            v.project_id = (v.project_id or "").strip()
            if v.id == "" or v.name == "" or v.project_id == "":
                return gh.json_response(
                    {"error": "id, name and projectId are required"}, 400
                )
            projects = self._projects()
            project = (
                await gh.await_maybe(projects.project(v.project_id))
                if projects is not None
                else None
            )
            if project is None:
                return gh.json_response({"error": "project not found"}, 404)
            existing = await gh.await_maybe(catalog.skill(v.id))
            if (
                existing is not None
                and getattr(existing, "project_id", "") != ""
                and getattr(existing, "project_id", "") != v.project_id
            ):
                return gh.json_response(
                    {"error": "skill id is already used by another project"}, 409
                )
            if (
                existing is not None
                and bool(getattr(existing, "shared", False))
                and not v.shared
            ):
                if await self._shared_agent_references(catalog, "skill", v.id):
                    return gh.json_response(
                        {"error": "该技能仍被共享角色或共享任务引用，不能取消共享"}, 409
                    )
                denied = await self._block_shared_schedule_unshare(
                    "skill", v.id, "该技能仍被共享角色或共享任务引用，不能取消共享"
                )
                if denied is not None:
                    return denied
            if existing is not None:
                source = getattr(existing, "source", None)
                if (
                    source is not None
                    and str(getattr(source, "provider", "") or "") == "skillhub"
                    and (v.name != existing.name or v.description != existing.description)
                ):
                    return gh.json_response(
                        {"error": "来自 SkillHub 的技能只读，名称和描述随版本更新，不能直接修改"},
                        409,
                    )
                v.file_refs = existing.file_refs
                v.files = existing.files
                v.content = existing.content
                v.source = existing.source
                try:
                    await gh.await_maybe(catalog.put_skill(v))
                except Exception as exc:
                    return gh.respond(exc)
                return gh.respond(None)
            v.files = None
            v.source = None
            v.file_refs = []
            try:
                await gh.await_maybe(catalog.create_skill(v))
            except catalog_files.SkillExistsError as exc:
                return gh.json_response({"error": str(exc)}, 409)
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        return gh.empty_response(200)

    async def _delete_catalog_asset(
        self,
        request: Request,
        kind: str,
        not_found: str,
        lookup: Any,
        refs: Any,
        ref_kind: str,
        del_fn: Any,
    ) -> Response:
        lang = locale.request_language(request)
        asset_id = gh.query(request, "id").strip()
        if asset_id == "":
            return gh.json_response({"error": "id is required"}, 400)
        shared, ok = await gh.await_maybe(lookup(asset_id))
        if not ok:
            return gh.json_response({"error": not_found}, 404)
        if kind == "沙箱" and (
            asset_id.casefold() == "local"
            or asset_id.casefold()
            == _catalog_repo_module().GENERIC_DOCKER_SANDBOX_ID.casefold()
        ):
            return gh.json_response(
                {
                    "error": locale.text(
                        lang,
                        f"内置沙箱 {asset_id} 不能删除",
                        f"Built-in sandbox {asset_id} cannot be deleted.",
                    )
                },
                409,
            )
        if shared:
            label = catalog_asset_kind_label(kind, lang)
            return gh.json_response(
                {
                    "error": locale.text(
                        lang,
                        f"共享状态的{label}不能删除，请先取消共享",
                        f"Shared {label} cannot be deleted. Unshare it first.",
                    )
                },
                409,
            )
        names = list(await gh.await_maybe(refs(asset_id)) or [])
        if names:
            label = catalog_asset_kind_label(kind, lang)
            ref_label = catalog_asset_kind_label(ref_kind, lang)
            joined = ", ".join(str(name) for name in names)
            message = locale.text(
                lang,
                f"{label}仍被 {len(names)} 个{ref_label}引用（{joined}），请先解除引用",
                f"This {label} is still referenced by {len(names)} {ref_label} "
                f"({joined}). Remove those references first.",
            )
            return gh.json_response({"error": message}, 409)
        try:
            await gh.await_maybe(del_fn(asset_id))
        except Exception as exc:
            return gh.respond(exc)
        return gh.empty_response(204)

    # ---------- skill files ----------

    async def skill_files(self, request: Request) -> Response:
        params = request.path_params or {}
        skill_id = str(params.get("id") or "").strip()
        catalog = self._catalog()
        skill = await gh.await_maybe(catalog.skill(skill_id))
        if skill is None:
            return gh.json_response({"error": "skill not found"}, 404)
        if getattr(skill, "source", None) is not None:
            return gh.json_response(
                {"error": "SkillHub 来源技能的文件只读，请使用更新"}, 409
            )
        try:
            form = await gh.await_maybe(
                sf.parse_multipart(request, sf.SKILL_UPLOAD_BODY_LIMIT)
            )
        except gh.HTTPError as exc:
            return gh.respond(exc)
        except Exception:
            return sf.parse_multipart_error()
        taken_text_files = getattr(skill, "files", None) or {}

        def precheck_taken(path: str) -> str | None:
            if path in taken_text_files:
                return f"路径 {path} 与文本附加文件冲突"
            return None

        assets = _assets_domain()
        try:
            inputs, _seen = await gh.await_maybe(
                sf.build_upload_inputs(
                    form,
                    max_file_bytes=assets.SkillFileMaxBytes,
                    precheck_taken=precheck_taken,
                )
            )
        except sf._ConflictError as exc:
            return gh.json_response({"error": sf.conflict_message(exc)}, 409)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            return gh.respond(exc)
        items = list(inputs or [])
        incoming_bytes = 0
        for item in items:
            content = getattr(item, "content", b"") or b""
            incoming_bytes += len(content)
        if len(taken_text_files) + len(items) > assets.SkillMaxFileCount:
            return gh.json_response(
                {"error": f"单个技能最多 {assets.SkillMaxFileCount} 个文件"}, 400
            )
        if incoming_bytes > assets.SkillTotalMaxBytes:
            return gh.json_response({"error": "单个技能文件总量超过 64MB 限制"}, 400)
        try:
            await gh.await_maybe(catalog.put_skill_files(skill_id, items))
        except Exception as exc:
            return gh.respond(exc)
        saved = await gh.await_maybe(catalog.skill(skill_id))
        if saved is None:
            saved = _models_module().SkillDefinition()
        return gh.json_response(saved)

    async def skill_file(self, request: Request) -> Response:
        params = request.path_params or {}
        skill_id = str(params.get("id") or "").strip()
        file_path = str(params.get("path") or "").removeprefix("/")
        catalog = self._catalog()
        skill = await gh.await_maybe(catalog.skill(skill_id))
        if skill is None:
            return gh.json_response({"error": "skill not found"}, 404)
        try:
            _assets_domain().validate_relative_file_path(file_path)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        method = request.method.upper()
        if method == "GET":
            content = await gh.await_maybe(
                catalog.skill_file_content(skill_id, file_path)
            )
            if content is None:
                return gh.json_response({"error": "file not found"}, 404)
            return sf.content_response(bytes(content), file_path)
        if method == "DELETE":
            if getattr(skill, "source", None) is not None:
                return gh.json_response(
                    {"error": "SkillHub 来源技能的文件只读，请使用更新"}, 409
                )
            try:
                await gh.await_maybe(catalog.delete_skill_file(skill_id, file_path))
            except Exception as exc:
                return gh.respond(exc)
            saved = await gh.await_maybe(catalog.skill(skill_id))
            if saved is None:
                saved = _models_module().SkillDefinition()
            return gh.json_response(saved)
        return gh.json_response({"error": "method not allowed"}, 405)

    # ---------- executors / sandboxes ----------

    async def executors(self, request: Request) -> Response:
        return gh.json_response(_catalog_repo_module().built_in_executors())

    async def _validate_environment_asset(
        self, asset_id: str, name: str, project_id: str, kind: str
    ) -> None:
        if asset_id == "" or (name or "").strip() == "" or project_id == "":
            raise ValueError(f"{kind} 需要 id、name 和 projectId")
        projects = self._projects()
        project = (
            await gh.await_maybe(projects.project(project_id))
            if projects is not None
            else None
        )
        if project is None:
            raise ValueError("项目不存在")

    async def sandboxes(self, request: Request) -> Response:
        lang = locale.request_language(request)
        catalog = self._catalog()
        method = request.method.upper()
        if method == "GET":
            items = list(await gh.await_maybe(catalog.sandboxes()) or [])
            project_id = gh.query(request, "projectId").strip()
            if project_id != "":
                items = filter_project_catalog(
                    items,
                    project_id,
                    lambda item: (
                        getattr(item, "project_id", ""),
                        bool(getattr(item, "shared", False)),
                    ),
                )
            return gh.json_response(items)
        if method == "DELETE":
            return await self._delete_catalog_asset(
                request,
                "沙箱",
                "sandbox not found",
                lambda sid: _lookup_sandbox_shared(catalog, sid),
                lambda sid: self._workflow_names_referencing_sandbox(catalog, sid),
                "流程",
                catalog.delete_sandbox,
            )
        if method == "PUT":
            models = _models_module()
            try:
                v = await gh.decode(request, models.SandboxProfile)
            except Exception as exc:
                return gh.respond(exc)
            v.id = (v.id or "").strip()
            v.project_id = (v.project_id or "").strip()
            try:
                reserved = bool(
                    await gh.await_maybe(catalog.is_reserved_sandbox_id(v.id))
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 500)
            existing = await gh.await_maybe(catalog.sandbox(v.id))
            if reserved:
                if v.project_id == "":
                    v.project_id = (
                        getattr(existing, "project_id", "")
                        if existing is not None
                        else ""
                    )
            else:
                try:
                    await self._validate_environment_asset(
                        v.id, v.name, v.project_id, "沙箱"
                    )
                except Exception as exc:
                    return gh.respond(exc)
            if (
                existing is not None
                and getattr(existing, "project_id", "") != ""
                and getattr(existing, "project_id", "") != v.project_id
            ):
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            "沙箱标识已被其他项目使用",
                            "This sandbox ID is already used by another project.",
                        )
                    },
                    409,
                )
            if not v.shared and (
                reserved
                or (
                    existing is not None
                    and bool(getattr(existing, "shared", False))
                    and await self._shared_workflow_uses_sandbox(catalog, v.id)
                )
            ):
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            "该沙箱仍被共享 LOOP 引用，不能取消共享",
                            "This sandbox is still referenced by a shared LOOP and cannot be unshared.",
                        )
                    },
                    409,
                )
            try:
                await gh.await_maybe(catalog.put_sandbox(v))
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        return gh.empty_response(200)

    # ---------- workflows ----------

    async def workflows(self, request: Request) -> Response:
        catalog = self._catalog()
        method = request.method.upper()
        if method == "GET":
            project_id = gh.query(request, "projectId").strip()
            needle = gh.query(request, "q").strip().lower()
            include_shared = gh.query(request, "includeShared") == "true"
            all_workflows = list(await gh.await_maybe(catalog.workflows()) or [])
            lang = locale.request_language(request)
            allowed, restricted = await pa.visible_project_id_set(request, self.server)
            projects = self._projects()
            server_module = _server_module()
            if not restricted and project_id == "" and needle == "":
                project_items = (
                    list(await gh.await_maybe(projects.projects()) or [])
                    if projects is not None
                    else []
                )
                return gh.json_response(
                    server_module._workflow_catalog_entries(
                        all_workflows, project_items, lang
                    )
                )
            allowed_map = (
                {pid: True for pid in (allowed or set())} if restricted else None
            )
            wd = _workflow_domain()
            out: list[Any] = []
            for wf in all_workflows:
                if not pa.workflow_visible(wf, allowed_map, restricted):
                    continue
                if (
                    project_id != ""
                    and getattr(wf, "project_id", "") != project_id
                    and not bool(getattr(wf, "generic", False))
                    and not (include_shared and bool(getattr(wf, "shared", False)))
                ):
                    continue
                view = wd.localized_template(wf, lang)
                hay = (
                    str(getattr(view, "id", "") or "")
                    + " "
                    + str(getattr(view, "name", "") or "")
                    + " "
                    + str(getattr(view, "description", "") or "")
                ).lower()
                if needle != "" and needle not in hay:
                    continue
                out.append(wf)
            project_items = (
                list(await gh.await_maybe(projects.projects()) or [])
                if projects is not None
                else []
            )
            return gh.json_response(
                server_module._workflow_catalog_entries(out, project_items, lang)
            )
        if method == "PUT":
            models = _models_module()
            try:
                v = await gh.decode(request, models.WorkflowDefinition)
            except Exception as exc:
                return gh.respond(exc)
            if v.id == "":
                return gh.empty_response(200)
            lang = locale.request_language(request)
            v.sharing = None
            needs_notification_access = len(v.notifications or []) > 0
            for node in v.nodes or []:
                if len(getattr(node, "notifications", None) or []) > 0:
                    needs_notification_access = True
            project_id = v.project_id
            previous_project_id = ""
            previous = await gh.await_maybe(catalog.workflow(v.id))
            if previous is not None:
                previous_project_id = getattr(previous, "project_id", "")
                if needs_notification_access or len(
                    getattr(previous, "notifications", None) or []
                ) > 0:
                    denied = await self._notifications_access(
                        request, previous_project_id
                    )
                    if denied is not None:
                        return denied
                if project_id == "":
                    project_id = previous_project_id
                if len(getattr(previous, "notifications", None) or []) > 0:
                    needs_notification_access = True
                for node in getattr(previous, "nodes", None) or []:
                    if len(getattr(node, "notifications", None) or []) > 0:
                        needs_notification_access = True
            if needs_notification_access:
                denied = await self._notifications_access(request, project_id)
                if denied is not None:
                    return denied
            denied = await pa.require_project_writer(
                request, self.server, v.project_id, previous_project_id
            )
            if denied is not None:
                return denied
            if v.status == "archived":
                prev = await gh.await_maybe(catalog.workflow(v.id))
                if prev is not None and bool(getattr(prev, "generic", False)):
                    return gh.json_response(
                        {"error": "平台通用模板不能归档"}, 409
                    )
                if prev is None or getattr(prev, "status", "") != "archived":
                    reason, err = await self._workflow_archive_blocker(
                        catalog, v.id, lang
                    )
                    if err is not None:
                        return gh.json_response({"error": str(err)}, 500)
                    if reason != "":
                        return gh.json_response({"error": reason}, 409)
            prev_shared = await gh.await_maybe(catalog.workflow(v.id))
            if (
                prev_shared is not None
                and bool(getattr(prev_shared, "shared", False))
                and not v.shared
            ):
                denied = await self._block_shared_schedule_unshare(
                    "sop", v.id, "该 LOOP 仍被共享任务引用，不能取消共享"
                )
                if denied is not None:
                    return denied
            pv = _preview_domain()
            preview_id = pv.preview_contract_selected_executor_id(v.preview)
            if (
                pv.preview_contract_static(v.preview)
                and preview_id != ""
                and _catalog_repo_module().built_in_executor(preview_id) is None
            ):
                return gh.json_response(
                    {"error": "前端预览使用了不支持的 CLI：" + preview_id}, 400
                )
            wd = _workflow_domain()
            try:
                wd.validate_workflow_preparation(v)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                _knowledge_ref_domain().validate_workflow_knowledge(v)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                wd.validate_workflow_metric_stages(v)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            denied = await self._validate_workflow_approvers(request, v)
            if denied is not None:
                return denied
            wr = _workflow_routing_engine()
            wr.normalize_workflow_routing_edge_ids(v)
            try:
                await gh.await_maybe(
                    wr.validate_workflow_routing_with_store(self._store(), v)
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            if v.id != _constants_domain().BaselineAlignWorkflowID:
                try:
                    wd.validate_workflow_reject_targets(v)
                except Exception as exc:
                    return gh.json_response({"error": str(exc)}, 400)
            denied = await self._validate_workflow_project_credentials(
                request, catalog, v
            )
            if denied is not None:
                return denied
            denied = await crb.validate_workflow_runner_bindings(request, self, v)
            if denied is not None:
                return denied
            template = await gh.await_maybe(catalog.generic_template_by_workflow(v.id))
            if template is not None:
                if not await ac.is_platform_admin(request, self.server):
                    return gh.json_response(
                        {"error": "通用模板为只读，请先复制到本项目再修改"}, 409
                    )
                denied = await self._require_workflow_sandbox(catalog, v)
                if denied is not None:
                    return denied
                try:
                    v2 = _preview_build_domain().attach_preview_build(
                        copy.deepcopy(v)
                    )
                except Exception as exc:
                    return gh.json_response({"error": str(exc)}, 400)
                try:
                    stored = await gh.await_maybe(
                        catalog.update_generic_workflow(v2)
                    )
                except Exception as exc:
                    return respond_workflow_save_error(exc)
                return gh.json_response(stored)
            try:
                await gh.await_maybe(catalog.validate_workflow_agent_scopes(v))
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                v = _preview_build_domain().attach_preview_build(copy.deepcopy(v))
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                await gh.await_maybe(catalog.validate_workflow_sharing(v))
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            if v.version == 0:
                v.version = 1
            if v.revision > 0:
                if await gh.await_maybe(catalog.workflow(v.id)) is None:
                    return gh.json_response(
                        {"error": f"workflow {v.id} not found"}, 409
                    )
            else:
                v.source_template_version = 0
            if v.shared:
                user = await ac.request_user(request, True, self.server)
                if user is not None:
                    name = (getattr(user, "chinese_name", "") or "").strip()
                    if name == "":
                        name = getattr(user, "login_name", "") or ""
                    v.sharing = models.WorkflowSharing(by=name)
            try:
                await gh.await_maybe(catalog.put_workflow(v))
            except Exception as exc:
                return respond_workflow_save_error(exc)
            stored = await gh.await_maybe(catalog.workflow(v.id))
            if stored is None:
                stored = models.WorkflowDefinition()
            return gh.json_response(stored)
        return gh.empty_response(200)

    async def _workflow_archive_blocker(
        self, catalog: Any, workflow_id: str, lang: str
    ) -> tuple[str, BaseException | None]:
        wd = _workflow_domain()
        projects = self._projects()
        project_items = (
            list(await gh.await_maybe(projects.projects()) or [])
            if projects is not None
            else []
        )
        for project in project_items:
            if getattr(project, "workflow_id", "") == workflow_id:
                return (
                    locale.text(
                        lang,
                        "该 LOOP 仍是项目默认流程，请先修改默认 LOOP",
                        "This LOOP is still a project's default workflow. "
                        "Change the default LOOP first.",
                    ),
                    None,
                )
            for playbook in wd.project_playbooks(project) or []:
                for binding in getattr(playbook, "bindings", None) or []:
                    if getattr(binding, "workflow_id", "") == workflow_id:
                        return (
                            locale.text(
                                lang,
                                "该 LOOP 仍被项目流程组合使用，请先解除绑定",
                                "This LOOP is still used by a project playbook. "
                                "Unbind it first.",
                            ),
                            None,
                        )
        issues = self._issues()
        issue_items = (
            list(await gh.await_maybe(issues.issues()) or [])
            if issues is not None
            else []
        )
        for issue in issue_items:
            if getattr(issue, "status", "") == "closed":
                continue
            if getattr(issue, "workflow_id", "") == workflow_id:
                return (
                    locale.text(
                        lang,
                        "该 LOOP 仍被未关闭的需求使用，请先解除绑定",
                        "This LOOP is still used by an open requirement. "
                        "Unbind it first.",
                    ),
                    None,
                )
            for binding in getattr(issue, "sop_bindings", None) or []:
                if getattr(binding, "workflow_id", "") == workflow_id:
                    return (
                        locale.text(
                            lang,
                            "该 LOOP 仍被未关闭的需求使用，请先解除绑定",
                            "This LOOP is still used by an open requirement. "
                            "Unbind it first.",
                        ),
                        None,
                    )
        for workflow in list(await gh.await_maybe(catalog.workflows()) or []):
            if getattr(workflow, "id", "") == workflow_id or getattr(
                workflow, "status", ""
            ) == "archived":
                continue
            for node in getattr(workflow, "nodes", None) or []:
                if (
                    str(getattr(node, "type", "") or "") == "sop"
                    and getattr(node, "sop_workflow_id", "") == workflow_id
                ):
                    return (
                        locale.text(
                            lang,
                            "该 LOOP 仍被其他 LOOP 的节点引用，请先解除引用",
                            "This LOOP is still referenced by a step in another LOOP. "
                            "Remove that reference first.",
                        ),
                        None,
                    )
        for job in list(await gh.await_maybe(catalog.schedule_jobs()) or []):
            if bool(getattr(job, "enabled", False)) and getattr(
                job, "workflow_id", ""
            ) == workflow_id:
                return (
                    locale.text(
                        lang,
                        "该 LOOP 仍有启用的自动派发，请先更新触发配置",
                        "This LOOP still has an enabled automatic dispatch trigger. "
                        "Update the trigger settings first.",
                    ),
                    None,
                )
        try:
            referenced = await self._shared_schedule_references("sop", workflow_id)
        except Exception as exc:
            return "", exc
        if referenced:
            return (
                locale.text(
                    lang,
                    "该 LOOP 仍被共享任务引用",
                    "This LOOP is still referenced by a shared task.",
                ),
                None,
            )
        return "", None

    async def _validate_workflow_project_credentials(
        self, request: Request, catalog: Any, wf: Any
    ) -> Response | None:
        ids = list(getattr(wf, "project_credential_ids", None) or [])
        if not ids:
            return None
        template = await gh.await_maybe(catalog.generic_template_by_workflow(wf.id))
        if template is not None or bool(getattr(wf, "generic", False)):
            return gh.json_response(
                {"error": "请复制通用模板到当前项目后绑定项目凭据"}, 400
            )
        user = await ac.request_user(request, True, self.server)
        projects = self._projects()
        project = (
            await gh.await_maybe(projects.project(wf.project_id))
            if projects is not None
            else None
        )
        platform_admin = await ac.is_platform_admin(request, self.server)
        user_id = int(getattr(user, "id", 0) or 0) if user is not None else 0
        use = False
        if project is not None:
            try:
                use = bool(
                    _project_domain().project_credential_access(
                        project, user_id, platform_admin
                    )[0]
                )
            except Exception:
                use = False
        if user is None or not use:
            return gh.json_response(
                {"error": "无权在该 LOOP 中绑定项目凭据"}, 403
            )
        credentials = self._project_credentials()
        if credentials is not None:
            try:
                await gh.await_maybe(
                    credentials.project_credential_variable_names(
                        wf.project_id, ids
                    )
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        return None

    async def _validate_workflow_approvers(
        self, request: Request, wf: Any
    ) -> Response | None:
        try:
            _project_domain().validate_workflow_approvers(wf)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        users = self._users()
        for node in getattr(wf, "nodes", None) or []:
            approvers = getattr(node, "approvers", None)
            if approvers is None:
                continue
            for uid in list(getattr(approvers, "user_ids", None) or []):
                found = (
                    await gh.await_maybe(users.user(uid))
                    if users is not None
                    else None
                )
                if found is None:
                    node_name = rooms_module.fallback_name(
                        getattr(node, "name", ""), getattr(node, "id", "")
                    )
                    return gh.json_response(
                        {
                            "error": f"「{node_name}」指定的确认人（用户 {uid}）不存在，请重新选择"
                        },
                        400,
                    )
        return None

    async def _require_workflow_sandbox(
        self, catalog: Any, wf: Any
    ) -> Response | None:
        if bool(getattr(wf, "auto_select_sandbox", False)):
            return None
        if (getattr(wf, "sandbox_profile_id", "") or "").strip() == "":
            return gh.json_response(
                {"error": "workflow sandboxProfileId is required"}, 400
            )
        profile = await gh.await_maybe(catalog.sandbox(wf.sandbox_profile_id))
        if profile is None:
            return gh.json_response({"error": "sandbox profile not found"}, 400)
        return None

    async def workflow(self, request: Request) -> Response:
        params = request.path_params or {}
        workflow_id = str(params.get("id") or "")
        catalog = self._catalog()
        v = await gh.await_maybe(catalog.workflow(workflow_id))
        if v is None:
            return gh.json_response({"error": "workflow not found"}, 404)
        method = request.method.upper()
        template = self._route_template(request)
        if (
            method == "GET" or template == "/api/workflows/:id/clone"
        ) and not bool(getattr(v, "generic", False)) and not bool(
            getattr(v, "shared", False)
        ):
            denied = await pa.require_project_reader(
                request, self.server, getattr(v, "project_id", "")
            )
            if denied is not None:
                return denied
        if method != "GET" and workflow_has_notifications(v):
            denied = await self._notifications_access(
                request, getattr(v, "project_id", "")
            )
            if denied is not None:
                return denied
        if method != "GET" and template != "/api/workflows/:id/clone":
            denied = await pa.require_project_writer(
                request, self.server, getattr(v, "project_id", "")
            )
            if denied is not None:
                return denied
        models = _models_module()
        lang = locale.request_language(request)
        if template == "/api/workflows/:id":
            if method == "GET":
                wd = _workflow_domain()
                localized = wd.localized_template(v, lang)
                entry = _server_module()._to_wire_dict(localized)
                if not isinstance(entry, dict):
                    entry = {}
                if bool(getattr(v, "shared", False)) and not bool(
                    getattr(v, "generic", False)
                ):
                    projects = self._projects()
                    source = (
                        await gh.await_maybe(
                            projects.project(getattr(v, "project_id", ""))
                        )
                        if projects is not None
                        else None
                    )
                    if source is not None and getattr(source, "archived_at", None) is None:
                        entry["sourceProjectName"] = getattr(source, "name", "")
                return gh.json_response(entry)
            if bool(getattr(v, "generic", False)):
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            "通用模板不可删除，平台管理员请直接保存修改",
                            "Built-in templates cannot be deleted. "
                            "Platform administrators can edit and save them directly.",
                        )
                    },
                    409,
                )
            runs_repo = self._runs()
            runs = (
                list(await gh.await_maybe(runs_repo.runs()) or [])
                if runs_repo is not None
                else []
            )
            for run in runs:
                if getattr(run, "workflow_id", "") == workflow_id and getattr(
                    run, "status", ""
                ) in ("running", "waiting"):
                    return gh.json_response(
                        {
                            "error": locale.text(
                                lang,
                                "该 LOOP 还有进行中的运行，请先终止后再删除",
                                "This LOOP still has active runs. "
                                "Stop them before deleting.",
                            )
                        },
                        409,
                    )
            issues_repo = self._issues()
            issues = (
                list(await gh.await_maybe(issues_repo.issues()) or [])
                if issues_repo is not None
                else []
            )
            bound = [
                getattr(issue, "id", "")
                for issue in issues
                if getattr(issue, "workflow_id", "") == workflow_id
                and getattr(issue, "status", "") != "closed"
            ]
            if bound:
                joined = ", ".join(str(item) for item in bound)
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            f"该 LOOP 仍被 {len(bound)} 个未关闭的 Issue 绑定（{joined}），请先改绑",
                            f"This LOOP is still bound to {len(bound)} open issues "
                            f"({joined}). Reassign them first.",
                        )
                    },
                    409,
                )
            try:
                await gh.await_maybe(catalog.delete_workflow(workflow_id))
            except Exception as exc:
                return gh.respond(exc)
            return gh.empty_response(204)
        if template == "/api/workflows/:id/revisions":
            revs = await gh.await_maybe(catalog.revisions("workflow", workflow_id))
            return gh.json_response(list(revs or []))
        if template == "/api/workflows/:id/revisions/:rev":
            rev = await gh.await_maybe(catalog.revision(str(params.get("rev") or "")))
            if rev is None or getattr(rev, "entity_id", "") != workflow_id:
                return gh.json_response({"error": "revision not found"}, 404)
            return gh.json_response(rev)
        if template == "/api/workflows/:id/revisions/:rev/restore":
            rev_id = str(params.get("rev") or "")
            rev = await gh.await_maybe(catalog.revision(rev_id))
            if rev is None or getattr(rev, "entity_id", "") != workflow_id:
                return gh.json_response({"error": "revision not found"}, 404)
            try:
                restored = _from_revision(
                    getattr(rev, "payload", None), models.WorkflowDefinition
                )
            except Exception:
                return gh.json_response(
                    {"error": "invalid workflow revision"}, 400
                )
            if workflow_has_notifications(restored):
                denied = await self._notifications_access(
                    request, getattr(v, "project_id", "")
                )
                if denied is not None:
                    return denied
            denied = await self._validate_workflow_project_credentials(
                request, catalog, restored
            )
            if denied is not None:
                return denied
            denied = await crb.validate_workflow_runner_bindings(
                request, self, restored
            )
            if denied is not None:
                return denied
            if bool(getattr(v, "shared", False)) and not bool(
                getattr(restored, "shared", False)
            ):
                denied = await self._block_shared_schedule_unshare(
                    "sop",
                    workflow_id,
                    locale.text(
                        lang,
                        "该 LOOP 仍被共享任务引用，不能取消共享",
                        "This LOOP is still referenced by a shared task and cannot be unshared.",
                    ),
                )
                if denied is not None:
                    return denied
            try:
                stored = await gh.await_maybe(
                    catalog.restore_workflow_revision(rev_id)
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(stored)
        if template == "/api/workflows/:id/executor-requirements":
            if not bool(getattr(v, "generic", False)):
                return gh.json_response(
                    {"error": "generic template not found"}, 404
                )
            user_id = 0
            project_id = gh.query(request, "projectId").strip()
            user = await ac.request_user(request, True, self.server)
            if user is not None:
                user_id = int(getattr(user, "id", 0) or 0)
            elif not ac.auth_required():
                projects = self._projects()
                project = (
                    await gh.await_maybe(projects.project(project_id))
                    if projects is not None
                    else None
                )
                if project is not None:
                    user_id = int(getattr(project, "owner_id", 0) or 0)
            engine_obj = self.engine or getattr(self.server, "engine", None)
            try:
                rows = await gh.await_maybe(
                    engine_obj.sop_executor_requirements(v, user_id, project_id)
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(
                rows, headers={"Cache-Control": "private, no-store"}
            )
        if template == "/api/workflows/:id/agents":
            tmpl = await gh.await_maybe(
                catalog.generic_template_by_workflow(workflow_id)
            )
            if tmpl is None:
                return gh.json_response(
                    {"error": "generic template not found"}, 404
                )
            if method == "GET":
                wd = _workflow_domain()
                agents = [
                    wd.localized_template_role(agent, lang)
                    for agent in list(getattr(tmpl, "agents", None) or [])
                ]
                return gh.json_response(agents)
            if not await ac.is_platform_admin(request, self.server):
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            "只有平台管理员可以编辑通用模板角色",
                            "Only platform administrators can edit built-in template roles.",
                        )
                    },
                    409,
                )
            try:
                agent = await gh.decode(request, models.AgentDefinition)
            except Exception as exc:
                return gh.respond(exc)
            denied = await crb.require_runner_binding(
                request,
                self,
                "",
                str(getattr(agent, "execution_runner_id", "") or ""),
                "",
            )
            if denied is not None:
                return denied
            try:
                validate_catalog_agent_executor(agent)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                _workflow_domain().validate_verification_gates(agent.verification)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                saved = await gh.await_maybe(
                    catalog.update_generic_agent(workflow_id, agent)
                )
            except Exception as exc:
                if "不属于" in str(exc):
                    return gh.json_response({"error": str(exc)}, 404)
                return gh.respond(exc)
            return gh.json_response(saved)
        if template == "/api/workflows/:id/publish":
            if getattr(v, "status", "") == "archived":
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            "请先恢复已归档的 LOOP",
                            "Restore the archived LOOP first.",
                        )
                    },
                    409,
                )
            denied = await self._validate_workflow_project_credentials(
                request, catalog, v
            )
            if denied is not None:
                return denied
            if v.id != _constants_domain().BaselineAlignWorkflowID:
                try:
                    _workflow_domain().validate_workflow_reject_targets(v)
                except Exception as exc:
                    return gh.json_response({"error": str(exc)}, 400)
            if bool(getattr(v, "generic", False)):
                if not await ac.is_platform_admin(request, self.server):
                    return gh.json_response(
                        {
                            "error": locale.text(
                                lang,
                                "通用模板为只读，请先复制到本项目再修改",
                                "Built-in templates are read-only. "
                                "Copy it to your project to edit.",
                            )
                        },
                        409,
                    )
                try:
                    stored = await gh.await_maybe(
                        catalog.publish_generic_workflow(workflow_id)
                    )
                except Exception as exc:
                    return gh.respond(exc)
                return gh.json_response(stored)
            try:
                stored = await gh.await_maybe(catalog.publish_workflow(workflow_id))
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(stored)
        if template == "/api/workflows/:id/clone":
            try:
                data, _raw = await _decode_object(request)
                req_id = _decode_string(data, "id")
                req_name = _decode_string(data, "name")
                req_owner = _decode_string(data, "owner")
                req_project = _decode_string(data, "projectId")
                req_sandbox = _decode_string(data, "sandboxProfileId")
                req_auto_select = _decode_bool(data, "autoSelectSandbox")
            except Exception as exc:
                return gh.respond(exc)
            if req_id == "" or req_name == "":
                return gh.json_response({"error": "id and name are required"}, 400)
            if (
                await gh.await_maybe(catalog.generic_template_by_workflow(req_id))
                is not None
            ):
                return gh.json_response(
                    {
                        "error": locale.text(
                            lang,
                            "该 ID 与平台通用模板冲突，请换一个 ID",
                            "This ID conflicts with a built-in platform template. "
                            "Choose a different ID.",
                        )
                    },
                    409,
                )
            req_project = req_project.strip()
            if req_project == "":
                req_project = (getattr(v, "project_id", "") or "").strip()
            taken = await gh.await_maybe(catalog.workflow(req_id))
            taken_project_id = (
                getattr(taken, "project_id", "") if taken is not None else ""
            )
            denied = await pa.require_project_writer(
                request, self.server, req_project, taken_project_id
            )
            if denied is not None:
                return denied
            v = copy.deepcopy(v)
            if req_auto_select:
                v.auto_select_sandbox = True
                v.sandbox_profile_id = ""
            elif req_sandbox != "":
                profile = await gh.await_maybe(catalog.sandbox(req_sandbox))
                if profile is None or not _project_domain().catalog_visible(
                    getattr(profile, "project_id", ""),
                    bool(getattr(profile, "shared", False)),
                    req_project,
                ):
                    return gh.json_response(
                        {
                            "error": locale.text(
                                lang,
                                "所选运行沙箱已不可用，请刷新后重新选择。",
                                "The selected sandbox is no longer available. "
                                "Refresh and pick another one.",
                            )
                        },
                        400,
                    )
                v.auto_select_sandbox = False
                v.sandbox_profile_id = getattr(profile, "id", "")
            elif bool(getattr(v, "generic", False)) and not bool(
                getattr(v, "auto_select_sandbox", False)
            ):
                v.sandbox_profile_id = await gh.await_maybe(
                    gw.generic_template_sandbox(
                        self, getattr(v, "sandbox_profile_id", ""), req_project
                    )
                )
            if bool(getattr(v, "generic", False)):
                stored, adopt_err = await gw.adopt_generic_workflow(
                    self, v, req_id, req_name, req_owner, req_project, lang
                )
                if adopt_err is not None:
                    return gh.respond(adopt_err)
                return gh.json_response(stored, 201)
            v.id = req_id
            v.name = req_name
            v.owner = req_owner
            if getattr(v, "project_id", "") != req_project:
                nodes = []
                for node in list(getattr(v, "nodes", None) or []):
                    node.execution_runner_id = ""
                    nodes.append(node)
                v.nodes = nodes
            v.project_id = req_project
            v.shared = False
            v.project_credential_ids = []
            v.status = "draft"
            v.version = 1
            v.revision = 0
            v.created_at = None
            v.updated_at = None
            try:
                await gh.await_maybe(catalog.put_workflow(v))
            except Exception as exc:
                return gh.respond(exc)
            stored = await gh.await_maybe(catalog.workflow(v.id))
            if stored is None:
                stored = v
            return gh.json_response(stored, 201)
        return gh.empty_response(404)


# ---------- handler instance / route registration ----------


def ensure_handler(server: Any) -> CatalogHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("catalog")
    if isinstance(existing, CatalogHandlers):
        return existing
    for attr_name in ("catalog_handler", "catalog_handlers"):
        attr = getattr(server, attr_name, None)
        if isinstance(attr, CatalogHandlers):
            handlers["catalog"] = attr
            return attr
    handler = CatalogHandlers(server)
    handlers["catalog"] = handler
    try:
        server.catalog_handler = handler
    except Exception:
        pass
    try:
        server.catalog_handlers = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> CatalogHandlers:
    handler = ensure_handler(server)
    server.get("/api/repositories", handler.repositories)
    server.post("/api/repositories", handler.repositories)
    server.put("/api/repositories", handler.repositories)
    server.delete("/api/repositories", handler.repositories)
    server.get("/api/repositories/:id", handler.repository)
    server.get("/api/agents", handler.agents)
    server.put("/api/agents", handler.agents)
    server.get("/api/agents/:id", handler.agent)
    server.delete("/api/agents/:id", handler.agent)
    server.get("/api/agents/:id/revisions", handler.agent)
    server.get("/api/agents/:id/revisions/:rev", handler.agent)
    server.post("/api/agents/:id/revisions/:rev/restore", handler.agent)
    server.post("/api/agents/:id/clone", handler.agent)
    server.get("/api/rules", handler.rules)
    server.put("/api/rules", handler.rules)
    server.delete("/api/rules", handler.rules)
    server.get("/api/skills", handler.skills)
    server.put("/api/skills", handler.skills)
    server.delete("/api/skills", handler.skills)
    server.post("/api/skills/:id/files", handler.skill_files)
    server.get("/api/skills/:id/files/*path", handler.skill_file)
    server.delete("/api/skills/:id/files/*path", handler.skill_file)
    server.get("/api/executors", handler.executors)
    server.get("/api/sandboxes", handler.sandboxes)
    server.put("/api/sandboxes", handler.sandboxes)
    server.delete("/api/sandboxes", handler.sandboxes)
    server.get("/api/workflows", handler.workflows)
    server.put("/api/workflows", handler.workflows)
    server.get("/api/workflows/:id", handler.workflow)
    server.delete("/api/workflows/:id", handler.workflow)
    server.get("/api/workflows/:id/revisions", handler.workflow)
    server.get("/api/workflows/:id/revisions/:rev", handler.workflow)
    server.post("/api/workflows/:id/revisions/:rev/restore", handler.workflow)
    server.post("/api/workflows/:id/publish", handler.workflow)
    server.get("/api/workflows/:id/agents", handler.workflow)
    server.put("/api/workflows/:id/agents", handler.workflow)
    server.get("/api/workflows/:id/executor-requirements", handler.workflow)
    server.post("/api/workflows/:id/clone", handler.workflow)
    return handler