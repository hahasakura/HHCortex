"""HTTP API generic workflow template tests.

Documented gap / overlap:
- ``TestPlatformAdminsAPIIsConfigurable`` is covered by
  ``test_httpapi_auth_platform.py::test_users_credentials_and_platform_admins``.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_sandbox_support import FakeSandboxManager

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.engine import Engine
from hhcortex.httpapi import catalog, create_app, new_server, runs
from hhcortex.httpapi.mcp_market import mcp_install_id
from hhcortex.httpapi.server import _to_wire_dict
from hhcortex.repo import catalog as repo_catalog
from hhcortex.repo import open_test, opentest
from hhcortex.repo.users import UserCredentialUpdate
from hhcortex.runtime.sandbox_manager import new_manager

BACKEND = repo_catalog.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
PRODUCT = repo_catalog.GENERIC_PRODUCT_DELIVERY_WORKFLOW_ID
FRONTEND = repo_catalog.GENERIC_FRONTEND_DELIVERY_WORKFLOW_ID
MR_AGENT = repo_catalog.GENERIC_AGENT_MR
REVIEW_AGENT = repo_catalog.GENERIC_AGENT_REVIEW
CORE_RULE = repo_catalog.GENERIC_RULE_CORE
BACKEND_RULE = repo_catalog.GENERIC_RULE_BACKEND_PROFILE
DOCKER_SANDBOX = repo_catalog.GENERIC_DOCKER_SANDBOX_ID
CLONED_SKILLS = (
    repo_catalog.GENERIC_SKILL_CLARIFY_REQUIREMENTS,
    repo_catalog.GENERIC_SKILL_BRAINSTORMING,
    repo_catalog.GENERIC_SKILL_TECH_DESIGN,
    repo_catalog.GENERIC_SKILL_WRITING_PLANS,
    repo_catalog.GENERIC_SKILL_KNOWLEDGE_DISTILL,
)


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser] | None = None) -> None:
        self.users = dict(users or {})
        self._config: dict[str, Any] = {
            "session_secret": "test-secret",
            "app_domain": "",
            "auth_host": "",
            "app_token": "",
            "login_url": "",
        }

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user

    def config(self) -> dict[str, Any]:
        return dict(self._config)


def _headers(token: str = "owner-token") -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


def _auth_client_with(admin: bool = False) -> FakeAuthClient:
    users: dict[str, AuthUser] = {
        "owner-token": AuthUser(id=1, login_name="demo-owner", chinese_name="项目负责人")
    }
    if admin:
        users["admin-token"] = AuthUser(
            id=2,
            login_name="example-admin",
            chinese_name="Admin",
            is_platform_admin=True,
        )
        users["alice-token"] = AuthUser(
            id=3, login_name="alice", chinese_name="Alice"
        )
    return FakeAuthClient(users)


async def _seed_projects_and_mcps(store: Any) -> None:
    for project_id, key, name in (
        ("alpha", "ALPHA", "Alpha"),
        ("beta", "BETA", "Beta"),
    ):
        await store.projects.put_project(
            models.Project(id=project_id, key=key, name=name)
        )
        for market_id, item_name in (("61", "gongfeng"), ("70", "tapd")):
            await store.catalog.put_mcp_server(
                models.MCPServerDefinition(
                    id=mcp_install_id(market_id, "project", project_id),
                    name=item_name,
                    market_id=market_id,
                    scope="project",
                    project_id=project_id,
                    transport="http",
                    url="https://mcp.example.com/" + item_name,
                )
            )


@asynccontextmanager
async def _env(
    *,
    engine_factory: Any = None,
    auth_client: Any = None,
    with_runs: bool = False,
) -> AsyncIterator[tuple[Any, Any, httpx.AsyncClient]]:
    store = await open_test()
    engine: Any = None
    try:
        await opentest.seed_test_generic_templates(store)
        await _seed_projects_and_mcps(store)
        engine = engine_factory(store) if engine_factory is not None else None
        server = new_server(
            store=store,
            engine=engine,
            auth_client=auth_client,
            docker_ready=False,
        )
        catalog.register_routes(server)
        if with_runs:
            runs.register_routes(server)
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
        ) as client:
            yield store, server, client
    finally:
        if engine is not None:
            # The scheduler writes its settlement and then publishes the stream
            # view. Let it finish before closing the sqlite store so the test
            # cannot tear down the in-memory DB mid-publish.
            for task in list(getattr(engine, "_scheduler_tasks", set()) or ()):
                if task.done():
                    continue
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
                except (Exception, asyncio.CancelledError):
                    task.cancel()
        await store.close()


async def _workflow_row_exists(store: Any, workflow_id: str) -> bool:
    async with store.engine.connect() as conn:
        count = (
            await conn.execute(
                text("SELECT COUNT(*) FROM workflows WHERE id = :id"),
                {"id": workflow_id},
            )
        ).scalar()
    return int(count or 0) > 0


async def test_generic_template_is_listed_and_readonly() -> None:
    async with _env() as (store, _server, client):
        listed_resp = await client.get("/api/workflows")
        assert listed_resp.status_code == 200
        listed = listed_resp.json()
        generic = next((item for item in listed if item["id"] == BACKEND), None)
        assert generic is not None, listed
        seen_ids = {item["id"] for item in listed if item.get("generic")}
        for ident in (BACKEND, PRODUCT, FRONTEND):
            assert ident in seen_ids, (ident, seen_ids)
        assert generic["generic"] is True
        assert generic.get("projectId", "") == ""
        assert len(generic.get("requirements") or []) > 0
        mr_node = next(
            (node for node in generic.get("nodes", []) if node.get("id") == "mr"),
            None,
        )
        assert mr_node is not None and mr_node.get("type") == "agent"
        assert not await _workflow_row_exists(store, BACKEND)

        detail_resp = await client.get(f"/api/workflows/{BACKEND}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["id"] == BACKEND and detail["generic"] is True
        deleted = await client.delete(f"/api/workflows/{BACKEND}")
        assert deleted.status_code == 409
        saved = await client.put(
            "/api/workflows",
            json={
                "id": BACKEND,
                "name": "hijack",
                "sandboxProfileId": "test-native",
            },
        )
        assert saved.status_code == 409
        assert not await _workflow_row_exists(store, BACKEND)
        revisions = await client.get(f"/api/workflows/{BACKEND}/revisions")
        assert revisions.status_code == 200 and revisions.json() == []


async def test_adopted_template_roles_are_deletable_once_the_copy_is_gone() -> None:
    async with _env() as (store, _server, client):
        clone = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={
                "id": "alpha-backend-delivery",
                "name": "后端交付（复制）",
                "projectId": "alpha",
            },
        )
        assert clone.status_code == 201, clone.text
        agent = await store.catalog.agent(MR_AGENT)
        assert agent is not None and agent.project_id == "alpha"
        blocked = await client.delete(f"/api/agents/{MR_AGENT}")
        assert blocked.status_code == 409
        deleted_copy = await client.delete("/api/workflows/alpha-backend-delivery")
        assert deleted_copy.status_code in (204, 200)
        deleted_agent = await client.delete(f"/api/agents/{MR_AGENT}")
        assert deleted_agent.status_code == 204
        assert await store.catalog.generic_agent_by_id(MR_AGENT) is not None


async def test_generic_template_clone_uses_selected_sandbox() -> None:
    async with _env() as (store, _server, client):
        for profile in (
            models.SandboxProfile(
                id="project-native",
                name="Native",
                driver="native",
                project_id="alpha",
            ),
            models.SandboxProfile(
                id="shared-native",
                name="Shared native",
                driver="native",
                project_id="beta",
                shared=True,
            ),
            models.SandboxProfile(
                id="private-native",
                name="Private native",
                driver="native",
                project_id="beta",
            ),
        ):
            await store.catalog.put_sandbox(profile)
        path = f"/api/workflows/{BACKEND}/clone"
        for sandbox in ("missing", "private-native", "local", "project-native", "shared-native"):
            ident = "copy-" + sandbox
            body = {
                "id": ident,
                "name": ident,
                "projectId": "alpha",
                "sandboxProfileId": sandbox,
            }
            response = await client.post(path, json=body)
            if sandbox in ("missing", "private-native", "local"):
                assert response.status_code == 400, (sandbox, response.text)
                assert not await _workflow_row_exists(store, ident)
                continue
            assert response.status_code == 201, (sandbox, response.text)
            copied = response.json()
            assert copied["sandboxProfileId"] == sandbox


async def test_generic_template_clone_creates_project_roles_and_remaps_nodes() -> None:
    async with _env() as (store, _server, client):
        gongfeng = models.MCPServerDefinition(
            id=mcp_install_id("61", "project", "alpha"),
            name="Gongfeng MCP",
            scope="project",
            project_id="alpha",
            market_id="61",
            transport="http",
            url="https://mcp-gateway.example.com/gongfeng",
            headers={"Authorization": "Bearer tapd-token"},
        )
        await store.catalog.put_mcp_server(gongfeng)

        async def clone(ident: str, project_id: str = "alpha", name: str = "后端交付（复制）") -> Any:
            response = await client.post(
                f"/api/workflows/{BACKEND}/clone",
                json={
                    "id": ident,
                    "name": name,
                    "owner": "alpha-team",
                    "projectId": project_id,
                },
            )
            assert response.status_code == 201, response.text
            return response.json()

        copied = await clone("alpha-backend-delivery")
        assert copied["projectId"] == "alpha"
        assert not copied.get("generic") and not copied.get("shared")
        assert copied["status"] == "draft" and copied["version"] == 1
        assert copied["sandboxProfileId"] == DOCKER_SANDBOX
        assert len(copied.get("requirements") or []) > 0
        assert len(copied.get("nodes") or []) > 0
        remapped: dict[str, str] = {}
        for node in copied["nodes"]:
            if node.get("type") != "agent" or not node.get("agentId"):
                continue
            agent = await store.catalog.agent(node["agentId"])
            assert agent is not None, (node, "missing agent")
            assert agent.project_id == "alpha"
            remapped[node["agentId"]] = node["id"]
        assert remapped

        for ident in (CORE_RULE, BACKEND_RULE):
            rule = await store.catalog.rule(ident)
            assert rule is not None, ident
            assert rule.project_id == "alpha" and not rule.shared and rule.content != ""
        for ident in CLONED_SKILLS:
            skill = await store.catalog.skill(ident)
            assert skill is not None, ident
            assert skill.project_id == "alpha" and not skill.shared and skill.content == ""
            body = await store.catalog.skill_file_content(ident, "SKILL.md")
            assert body is not None and len(body) > 0, ident

        core_bindings = 0
        for agent in await store.catalog.agents():
            if agent.project_id != "alpha":
                continue
            if CORE_RULE in (agent.rules or []):
                core_bindings += 1
        assert core_bindings == 7

        mr_agent_id = next(
            (node["agentId"] for node in copied["nodes"] if node.get("id") == "mr"), ""
        )
        assert mr_agent_id != ""
        mr_agent = await store.catalog.agent(mr_agent_id)
        assert mr_agent is not None and gongfeng.id in (mr_agent.mcp_servers or [])

        agents_before = len(await store.catalog.agents())
        assert await store.catalog.agent(MR_AGENT) is not None
        await clone("alpha-backend-delivery-2")
        assert len(await store.catalog.agents()) == agents_before

        beta_copy = await clone("beta-backend-delivery", "beta", "后端交付（beta）")
        assert beta_copy["projectId"] == "beta"
        beta_gongfeng = await store.catalog.mcp_server(
            mcp_install_id("61", "project", "beta")
        )
        assert beta_gongfeng is not None
        assert beta_gongfeng.market_id == "61" and beta_gongfeng.project_id == "beta"
        beta_mr_agent_id = ""
        for node in beta_copy["nodes"]:
            if node.get("id") != "mr":
                continue
            beta_agent = await store.catalog.agent(node["agentId"])
            assert beta_agent is not None
            assert beta_agent.mcp_servers == [beta_gongfeng.id], beta_agent.mcp_servers
            beta_mr_agent_id = node["agentId"]
        assert beta_mr_agent_id == MR_AGENT + "-beta"
        assert await store.catalog.rule(CORE_RULE + "-beta") is not None

        beta_assets_before = (
            len(await store.catalog.agents())
            + len(await store.catalog.rules())
            + len(await store.catalog.skills())
        )
        await clone("beta-backend-delivery-2", "beta", "后端交付（beta 2）")
        beta_copy2_resp = await client.get("/api/workflows/beta-backend-delivery-2")
        assert beta_copy2_resp.status_code == 200
        for node in beta_copy2_resp.json()["nodes"]:
            if node.get("id") == "mr":
                assert node["agentId"] == beta_mr_agent_id
        assert (
            len(await store.catalog.agents())
            + len(await store.catalog.rules())
            + len(await store.catalog.skills())
            == beta_assets_before
        )

        missing_project = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={"id": "orphan", "name": "orphan"},
        )
        assert missing_project.status_code == 400
        ghost_project = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={"id": "ghost", "name": "ghost", "projectId": "ghost"},
        )
        assert ghost_project.status_code == 400


async def test_generic_template_id_cannot_be_taken_by_any_clone() -> None:
    async with _env() as (store, _server, client):
        saved = await client.put(
            "/api/workflows",
            json={
                "id": "regular-sop",
                "name": "普通 LOOP",
                "sandboxProfileId": "test-native",
                "projectId": "alpha",
                "nodes": [],
                "edges": [],
            },
        )
        assert saved.status_code == 200, saved.text
        clone_regular = await client.post(
            "/api/workflows/regular-sop/clone",
            json={"id": BACKEND, "name": "hijack", "projectId": "alpha"},
        )
        assert clone_regular.status_code == 409, clone_regular.text
        clone_template = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={"id": BACKEND, "name": "self", "projectId": "alpha"},
        )
        assert clone_template.status_code == 409
        detail_resp = await client.get(f"/api/workflows/{BACKEND}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["generic"] is True
        assert not await _workflow_row_exists(store, BACKEND)


async def test_generic_template_survives_legacy_colliding_row() -> None:
    async with _env() as (store, _server, client):
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id=BACKEND,
                name="历史同 ID LOOP",
                sandbox_profile_id="test-native",
                project_id="alpha",
                status="draft",
                version=1,
                nodes=[],
                edges=[],
            )
        )
        expected = await store.catalog.generic_template_by_workflow(BACKEND)
        assert expected is not None
        detail_resp = await client.get(f"/api/workflows/{BACKEND}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["generic"] is True and detail["name"] == expected.workflow.name
        listed = (await client.get("/api/workflows")).json()
        found = [item for item in listed if item["id"] == BACKEND]
        assert len(found) == 1 and found[0]["generic"] is True
        bootstrap = (await client.get("/api/bootstrap")).json()
        found_bootstrap = [
            item for item in bootstrap.get("workflows", []) if item["id"] == BACKEND
        ]
        assert len(found_bootstrap) == 1 and found_bootstrap[0]["generic"] is True
        assert await _workflow_row_exists(store, BACKEND)
        deleted = await client.delete(f"/api/workflows/{BACKEND}")
        assert deleted.status_code == 409


async def test_generic_template_runs_directly_by_reference(tmp_path: Path) -> None:
    async with _env(
        engine_factory=lambda store: Engine(store, new_manager(str(tmp_path / "ws"))),
        with_runs=True,
    ) as (store, server, client):
        project = await store.projects.project("alpha")
        project.owner_id = 1
        project.default_repository_id = "alpha-repo"
        await store.projects.put_project(project)
        await store.catalog.put_repository(
            models.Repository(
                id="alpha-repo",
                project_id="alpha",
                name="Repo",
                provider="gongfeng",
                clone_url="https://example.test/repo.git",
                default_branch="master",
            )
        )
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id=BACKEND,
                name="历史同 ID LOOP",
                sandbox_profile_id="test-native",
                project_id="alpha",
                status="draft",
                version=1,
                nodes=[],
                edges=[],
            )
        )
        engine = server.engine
        engine.configure_execution("template-admission-test", "", 0, False)
        path = f"/api/workflows/{BACKEND}/executor-requirements?projectId=alpha"
        requirements_resp = await client.get(path)
        assert requirements_resp.status_code == 200, requirements_resp.text
        requirements = requirements_resp.json()
        assert len(requirements) == 1
        assert not requirements[0].get("configured")
        assert requirements[0].get("kind", "") == ""

        run_input = {"workflowId": BACKEND, "input": "x", "projectId": "alpha"}
        await store.projects.put_project(
            models.Project(id="no-repo", name="No repository", owner_id=1)
        )
        pending_resp = await client.post(
            "/api/runs",
            json={"workflowId": BACKEND, "input": "x", "projectId": "no-repo"},
        )
        assert pending_resp.status_code == 201, pending_resp.text
        pending = pending_resp.json()
        assert not pending.get("repositories") and not pending.get("repository", {}).get(
            "repositoryId"
        )
        snapshot = pending["workflowSnapshot"]
        for node in snapshot["nodes"]:
            if node.get("type") != "agent":
                continue
            choice = (snapshot.get("executorDefaults") or {}).get(node["id"])
            assert choice is not None and choice.get("executor", "") == "", (
                node["id"],
                choice,
            )

        defaults = models.AssistantDefaults(
            executor="codex", model="fixture-model", effort="low"
        )
        await store.users.update_user_credentials(
            1,
            UserCredentialUpdate(
                codex_api_key="fixture-key",
                codex_base_url="http://127.0.0.1:1/v1",
                assistant_defaults=defaults,
            ),
        )
        requirements_resp = await client.get(path)
        assert requirements_resp.status_code == 200
        requirements = requirements_resp.json()
        assert len(requirements) == 1
        assert requirements[0] == {
            "kind": "codex",
            "name": "Codex",
            "configured": True,
        }, requirements

        run_resp = await client.post("/api/runs", json=run_input)
        assert run_resp.status_code == 201, run_resp.text
        run = run_resp.json()
        run_snapshot = run["workflowSnapshot"]
        assert run_snapshot["id"] == BACKEND and run_snapshot["generic"] is True
        assert run_snapshot["sandboxProfileId"] == DOCKER_SANDBOX
        for node in run_snapshot["nodes"]:
            if node.get("type") == "agent":
                assert run_snapshot.get("executorDefaults", {}).get(node["id"]) == (
                    _to_wire_dict(defaults)
                )
        assert run["executionContext"]["projectId"] == "alpha"
        assert run["repository"]["repositoryId"] == "alpha-repo"


async def test_generic_templates_and_copies_run_without_repository(
    tmp_path: Path,
) -> None:
    for index, ident in enumerate((PRODUCT, BACKEND, FRONTEND)):
        for clone in (False, True):
            async with _env(
                engine_factory=lambda store, n=index * 2 + int(clone): Engine(
                    store, FakeSandboxManager(str(tmp_path / f"sandbox-{n}"))
                ),
                with_runs=True,
            ) as (store, _server, client):
                project = await store.projects.project("alpha")
                project.owner_id = 1
                await store.projects.put_project(project)
                template = await store.catalog.generic_template_by_workflow(ident)
                assert template is not None
                template.workflow.sandbox_profile_id = "test-native"
                template.workflow.nodes = [
                    models.WorkflowNode(
                        id="deliver",
                        type="script",
                        name="Deliver",
                        script_language="shell",
                        script="printf '# Delivered\\n' > delivery.md",
                        max_attempts=1,
                        artifact_outputs=[
                            models.ArtifactContract(
                                name="delivery",
                                path="delivery.md",
                                required=True,
                            )
                        ],
                    )
                ]
                template.workflow.edges = []
                await store.catalog.put_generic_template(template)
                workflow_id = ident
                if clone:
                    copied_resp = await client.post(
                        f"/api/workflows/{ident}/clone",
                        json={"id": "alpha-copy", "name": "Copy", "projectId": "alpha"},
                    )
                    assert copied_resp.status_code == 201, copied_resp.text
                    workflow_id = copied_resp.json()["id"]
                run_resp = await client.post(
                    "/api/runs",
                    json={
                        "workflowId": workflow_id,
                        "input": "Run without a repository",
                        "projectId": "alpha",
                    },
                )
                assert run_resp.status_code == 201, run_resp.text
                run = run_resp.json()
                assert not run.get("repositories")
                assert not run.get("repository", {}).get("repositoryId")
                deadline = asyncio.get_running_loop().time() + 10.0
                while asyncio.get_running_loop().time() < deadline:
                    current = await store.runs.run_state(run["id"])
                    assert current is not None
                    if current.status == "succeeded":
                        assert len(current.artifacts or []) > 0
                        break
                    assert current.status != "failed", current
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("repository-free delivery did not finish")


async def test_generic_template_readopt_keeps_local_mcp_binding() -> None:
    async with _env() as (store, _server, client):
        async def clone(ident: str) -> Any:
            response = await client.post(
                f"/api/workflows/{BACKEND}/clone",
                json={"id": ident, "name": ident, "projectId": "alpha"},
            )
            assert response.status_code == 201, response.text
            return response.json()

        await clone("alpha-backend-delivery")
        mr_agent = await store.catalog.agent(MR_AGENT)
        assert mr_agent is not None
        assert mr_agent.mcp_servers == [mcp_install_id("61", "project", "alpha")]
        mr_agent.mcp_servers = ["custom-mcp"]
        import datetime as dt

        mr_agent.updated_at = dt.datetime.now(dt.UTC)
        await store.catalog.put_agent(mr_agent)
        await clone("alpha-backend-delivery-2")
        mr_agent = await store.catalog.agent(MR_AGENT)
        assert mr_agent is not None and mr_agent.mcp_servers == ["custom-mcp"]


async def test_generic_template_adopt_failure_keeps_assets_for_retry() -> None:
    async with _env() as (store, _server, client):
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id="conflicting-id",
                name="已有 LOOP",
                sandbox_profile_id="test-native",
                project_id="alpha",
                revision=5,
            )
        )
        failed = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={"id": "conflicting-id", "name": "x", "projectId": "alpha"},
        )
        assert failed.status_code == 400, failed.text
        assert await store.catalog.agent(MR_AGENT) is not None
        assert await store.catalog.rule(CORE_RULE) is not None
        assert await store.catalog.skill(repo_catalog.GENERIC_SKILL_TECH_DESIGN) is not None
        assets_after_failure = (
            len(await store.catalog.agents())
            + len(await store.catalog.rules())
            + len(await store.catalog.skills())
        )
        await store.catalog.delete_workflow("conflicting-id")
        retry = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={"id": "alpha-backend-delivery", "name": "x", "projectId": "alpha"},
        )
        assert retry.status_code == 201, retry.text
        assert (
            len(await store.catalog.agents())
            + len(await store.catalog.rules())
            + len(await store.catalog.skills())
            == assets_after_failure
        )
        assert await store.catalog.rule(CORE_RULE) is not None
        copied = retry.json()
        mr_agent_id = next(
            (node["agentId"] for node in copied["nodes"] if node.get("id") == "mr"), ""
        )
        assert mr_agent_id == MR_AGENT


async def test_generic_template_clone_then_edit_is_allowed() -> None:
    async with _env() as (store, _server, client):
        clone = await client.post(
            f"/api/workflows/{BACKEND}/clone",
            json={
                "id": "alpha-backend-delivery",
                "name": "后端交付",
                "projectId": "alpha",
            },
        )
        assert clone.status_code == 201, clone.text
        copied = clone.json()
        copied["description"] = "本地调整"
        saved_resp = await client.put("/api/workflows", json=copied)
        assert saved_resp.status_code == 200, saved_resp.text
        saved = saved_resp.json()
        assert saved["description"] == "本地调整"
        assert await store.catalog.workflow(copied["id"]) is not None


async def test_platform_admin_can_edit_generic_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "example-admin")
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "generic-admin-session-secret")
    async with _env(auth_client=_auth_client_with(admin=True)) as (store, _server, client):
        await store.users.put_user(
            models.User(login_name="example-admin", chinese_name="Robert")
        )
        admin = await store.users.user_by_login_name("example-admin")
        assert await store.users.is_platform_admin(admin.login_name)
        detail_resp = await client.get(
            f"/api/workflows/{BACKEND}", headers=_headers("admin-token")
        )
        assert detail_resp.status_code == 200, detail_resp.text
        detail = detail_resp.json()
        detail["description"] = "admin patched the platform template"
        saved_resp = await client.put(
            "/api/workflows", headers=_headers("admin-token"), json=detail
        )
        assert saved_resp.status_code == 200, saved_resp.text
        saved = saved_resp.json()
        assert saved["description"] == "admin patched the platform template"
        assert saved["generic"] is True
        assert not await _workflow_row_exists(store, BACKEND)
        got = await store.catalog.generic_template_by_workflow(BACKEND)
        assert got is not None and got.workflow.description == (
            "admin patched the platform template"
        )
        await store.users.put_user(
            models.User(login_name="alice", chinese_name="爱丽丝")
        )
        hijack = await client.put(
            "/api/workflows",
            headers=_headers("alice-token"),
            json={
                "id": BACKEND,
                "name": "hijack",
                "sandboxProfileId": "test-native",
            },
        )
        assert hijack.status_code == 409
        published_resp = await client.post(
            f"/api/workflows/{BACKEND}/publish",
            headers=_headers("admin-token"),
            json={},
        )
        assert published_resp.status_code == 200, published_resp.text
        published = published_resp.json()
        assert published["version"] >= 2
        first = published["nodes"][0]["id"]
        published["status"] = "draft"
        published["edges"] = list(published.get("edges") or []) + [
            {"source": first, "target": first}
        ]
        draft_resp = await client.put(
            "/api/workflows", headers=_headers("admin-token"), json=published
        )
        assert draft_resp.status_code == 200, draft_resp.text
        draft = draft_resp.json()
        bad_publish = await client.post(
            f"/api/workflows/{draft['id']}/publish",
            headers=_headers("admin-token"),
        )
        assert bad_publish.status_code == 400, bad_publish.text
        assert "workflow must be a DAG" in bad_publish.json().get("error", "")
        stored = await store.catalog.workflow(draft["id"])
        assert stored is not None
        assert stored.status == "draft"
        assert stored.revision == draft["revision"]
        assert stored.published_revision == draft["publishedRevision"]


async def test_put_generic_template_agent_requires_explicit_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "example-admin")
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "generic-admin-session-secret")
    async with _env(auth_client=_auth_client_with(admin=True)) as (_store, _server, client):
        path = f"/api/workflows/{BACKEND}/agents"
        role = models.AgentDefinition(
            id=REVIEW_AGENT,
            name="Review",
            executor_id="opencode",
            model="example-model",
        )
        saved_resp = await client.put(
            path, headers=_headers("admin-token"), json=role.to_wire()
        )
        assert saved_resp.status_code == 200, saved_resp.text
        saved = saved_resp.json()
        assert saved["model"] == role.model
        invalid = copy.deepcopy(saved)
        invalid["model"] = ""
        invalid_resp = await client.put(
            path, headers=_headers("admin-token"), json=invalid
        )
        assert invalid_resp.status_code == 400, invalid_resp.text
        assert "需要指定模型" in invalid_resp.json().get("error", "")
        resaved = await client.put(
            path, headers=_headers("admin-token"), json=saved
        )
        assert resaved.status_code == 200


async def test_generic_template_agents_are_not_the_current_project_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "example-admin")
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "generic-admin-session-secret")
    async with _env(auth_client=_auth_client_with(admin=True)) as (store, _server, client):
        await store.users.put_user(
            models.User(login_name="example-admin", chinese_name="Robert")
        )
        await store.catalog.put_agent(
            models.AgentDefinition(
                id=REVIEW_AGENT,
                name="SkillHub 独立评审",
                project_id="alpha",
                prompt="this is the project copy",
                version=3,
            )
        )
        listed_resp = await client.get(f"/api/workflows/{BACKEND}/agents")
        assert listed_resp.status_code == 200, listed_resp.text
        listed = listed_resp.json()
        review = next((item for item in listed if item["id"] == REVIEW_AGENT), None)
        assert review is not None
        assert review.get("projectId", "") == ""
        assert review["name"] != "SkillHub 独立评审"
        assert review["prompt"] != "this is the project copy"
        review["prompt"] = "platform-only review brief"
        saved_resp = await client.put(
            f"/api/workflows/{BACKEND}/agents",
            headers=_headers("admin-token"),
            json=review,
        )
        assert saved_resp.status_code == 200, saved_resp.text
        saved = saved_resp.json()
        assert saved["prompt"] == "platform-only review brief"
        assert saved.get("projectId", "") == ""
        project_copy = await store.catalog.agent(REVIEW_AGENT)
        assert project_copy is not None
        assert project_copy.prompt == "this is the project copy"
        await store.users.put_user(
            models.User(login_name="alice", chinese_name="爱丽丝")
        )
        denied = await client.put(
            f"/api/workflows/{BACKEND}/agents",
            headers=_headers("alice-token"),
            json=review,
        )
        assert denied.status_code == 409


async def test_put_deleted_workflow_is_rejected() -> None:
    async with _env() as (store, _server, client):
        created_resp = await client.put(
            "/api/workflows",
            json={
                "id": "deleted-sop",
                "name": "Issue修复·沙箱",
                "projectId": "alpha",
                "sandboxProfileId": "test-native",
            },
        )
        assert created_resp.status_code == 200, created_resp.text
        created = created_resp.json()
        await store.catalog.delete_workflow(created["id"])
        stale = await client.put(
            "/api/workflows",
            json={
                "id": created["id"],
                "name": created["name"],
                "status": "published",
                "version": 6,
                "revision": created["revision"],
                "sandboxProfileId": "test-native",
            },
        )
        assert stale.status_code == 409, stale.text
        assert not await _workflow_row_exists(store, created["id"])
        recreated_resp = await client.put(
            "/api/workflows",
            json={
                "id": created["id"],
                "name": "Recreated",
                "projectId": "alpha",
                "sandboxProfileId": "test-native",
            },
        )
        assert recreated_resp.status_code == 200, recreated_resp.text
        recreated = recreated_resp.json()
        assert recreated["revision"] == 1 and recreated["projectId"] == "alpha"


async def test_product_and_frontend_generic_templates_are_listed() -> None:
    async with _env() as (_store, _server, client):
        for ident in (PRODUCT, FRONTEND):
            detail_resp = await client.get(f"/api/workflows/{ident}")
            assert detail_resp.status_code == 200, detail_resp.text
            detail = detail_resp.json()
            assert detail["generic"] is True
            assert detail["id"] == ident
            assert len(detail.get("nodes") or []) > 0