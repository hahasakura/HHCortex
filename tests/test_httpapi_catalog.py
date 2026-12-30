"""HTTP API tests for the catalog lane (agents, rules, skills, sandboxes, workflows)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import catalog, create_app, new_server
from hhcortex.repo import open_test
from hhcortex.repo.catalog import GenericTemplate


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


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


async def _seed_project(store: Any, project_id: str = "p1", owner_id: int = 1) -> Any:
    project = models.Project(
        id=project_id, name="Project One", owner_id=owner_id, members=[]
    )
    await store.projects.put_project(project)
    stored = await store.projects.project(project_id)
    return stored if stored is not None else project


def _server(store: Any, auth_client: Any = None) -> Any:
    server = new_server(store=store, docker_ready=False, auth_client=auth_client)
    catalog.register_routes(server)
    return server


def _headers(token: str) -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


async def test_catalog_builtin_executors_and_seeded_lists():
    async with _store() as store:
        server = _server(store)
        async with _client(server) as client:
            executors = await client.get("/api/executors")
            assert executors.status_code == 200
            ids = [item["id"] for item in executors.json()]
            assert "codebuddy" in ids

            agents = await client.get("/api/agents")
            assert agents.status_code == 200
            assert any(item["id"] == "developer" for item in agents.json())

            for path in (
                "/api/repositories",
                "/api/rules",
                "/api/skills",
                "/api/sandboxes",
                "/api/workflows",
            ):
                resp = await client.get(path)
                assert resp.status_code == 200, path
                assert isinstance(resp.json(), list), path


async def test_catalog_repository_crud_validation_and_masking():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            missing = await client.get("/api/repositories/nope")
            assert missing.status_code == 404
            assert missing.json() == {"error": "repository not found"}

            no_id = await client.delete("/api/repositories")
            assert no_id.status_code == 400
            assert no_id.json() == {"error": "id is required"}

            invalid = await client.post(
                "/api/repositories",
                json={"projectId": "p1", "repoUrl": "not a repository url"},
            )
            assert invalid.status_code == 400
            assert "仓库地址" in invalid.json()["error"]

            mismatch = await client.post(
                "/api/repositories",
                json={
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/one",
                    "url": "https://github.com/acme/two",
                },
            )
            assert mismatch.status_code == 400
            assert mismatch.json() == {"error": "repoUrl 与 url 指向不同仓库"}

            created = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-1",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/demo",
                    "gitToken": "secret-token",
                },
            )
            assert created.status_code == 200
            body = created.json()
            assert body["id"] == "repo-1"
            assert body["name"] == "demo"
            assert body["provider"] == "github"
            assert body["gongfengProjectId"] == "github:acme/demo"
            assert body["cloneUrl"] == "https://github.com/acme/demo.git"
            assert body["defaultBranch"] == "main"
            assert "gitToken" not in body

            fetched = await client.get("/api/repositories/repo-1")
            assert fetched.status_code == 200
            assert fetched.json()["webUrl"] == "https://github.com/acme/demo"

            listed = await client.get("/api/repositories")
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()] == ["repo-1"]
            assert "gitToken" not in listed.json()[0]

            deleted = await client.delete("/api/repositories?id=repo-1")
            assert deleted.status_code == 200
            assert deleted.json() == {"status": "deleted"}

            gone = await client.get("/api/repositories/repo-1")
            assert gone.status_code == 404


async def test_catalog_repository_auth_owner_and_admin_permissions(monkeypatch):
    async with _store() as store:
        await store.users.put_user(
            models.User(id=1, login_name="owner", chinese_name="Owner")
        )
        await store.users.put_user(
            models.User(id=2, login_name="other", chinese_name="Other")
        )
        await store.users.put_user(
            models.User(id=3, login_name="root", chinese_name="Root")
        )
        await store.users.grant_platform_admin("root")
        await _seed_project(store, "p1", owner_id=1)
        await _seed_project(store, "p2", owner_id=2)
        auth_client = FakeAuthClient(
            {
                "owner-token": AuthUser(id=1, login_name="owner", chinese_name="Owner"),
                "other-token": AuthUser(id=2, login_name="other", chinese_name="Other"),
                "root-token": AuthUser(id=3, login_name="root", chinese_name="Root"),
            }
        )
        monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "1")
        server = _server(store, auth_client)
        async with _client(server) as client:
            anonymous = await client.post(
                "/api/repositories",
                json={"projectId": "p1", "repoUrl": "https://github.com/acme/demo"},
            )
            assert anonymous.status_code == 401

            denied = await client.post(
                "/api/repositories",
                json={"projectId": "p1", "repoUrl": "https://github.com/acme/demo"},
                headers=_headers("other-token"),
            )
            assert denied.status_code == 403
            assert (
                denied.json()["error"]
                == "只有项目 Owner 或平台管理员可以管理项目仓库"
            )

            owner_ok = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-owner",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/demo",
                },
                headers=_headers("owner-token"),
            )
            assert owner_ok.status_code == 200

            admin_ok = await client.put(
                "/api/repositories",
                json={
                    "id": "repo-admin",
                    "projectId": "p2",
                    "repoUrl": "https://github.com/acme/other",
                },
                headers=_headers("root-token"),
            )
            assert admin_ok.status_code == 200

            owner_view = await client.get(
                "/api/repositories", headers=_headers("owner-token")
            )
            assert owner_view.status_code == 200
            assert [item["id"] for item in owner_view.json()] == ["repo-owner"]


async def test_catalog_repository_work_branch_naming_and_sandbox_validation():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            bad_executor = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-n1",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/demo",
                    "workBranchNaming": {
                        "mode": "ai",
                        "executorId": "missing-cli",
                        "model": "m1",
                    },
                },
            )
            assert bad_executor.status_code == 400
            assert "AI 分支命名不支持执行器" in bad_executor.json()["error"]

            qualified_model = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-n2",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/demo",
                    "workBranchNaming": {
                        "mode": "ai",
                        "executorId": "codebuddy",
                        "model": "codebuddy:deepseek-v3",
                    },
                },
            )
            assert qualified_model.status_code == 200
            assert qualified_model.json()["workBranchNaming"]["model"] == "deepseek-v3"

            bad_model = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-n3",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/demo",
                    "workBranchNaming": {
                        "mode": "ai",
                        "executorId": "codebuddy",
                        "model": "codebuddy:codebuddy:deepseek-v3",
                    },
                },
            )
            assert bad_model.status_code == 400
            assert bad_model.json() == {"error": "请填写模型的原始 ID"}

            bad_sandbox = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-s1",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/demo",
                    "preferredSandboxId": "does-not-exist",
                },
            )
            assert bad_sandbox.status_code == 400
            assert bad_sandbox.json() == {"error": "请选择本项目或共享的非特权沙箱"}


async def test_catalog_rules_crud_filters_and_delete_conflicts():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            missing_fields = await client.put("/api/rules", json={"id": "r1"})
            assert missing_fields.status_code == 400
            assert (
                missing_fields.json()["error"] == "id, name and projectId are required"
            )

            created = await client.put(
                "/api/rules",
                json={
                    "id": "r1",
                    "name": "Rule One",
                    "projectId": "p1",
                    "content": "Always test",
                },
            )
            assert created.status_code == 200
            assert created.json() == {"ok": True}

            listed = await client.get("/api/rules?projectId=p1")
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()] == ["r1"]
            assert (await client.get("/api/rules?projectId=p2")).json() == []

            agent_put = await client.put(
                "/api/agents",
                json={
                    "id": "agent-r1",
                    "name": "Rule Agent",
                    "projectId": "p1",
                    "rules": ["r1"],
                },
            )
            assert agent_put.status_code == 200

            referenced = await client.delete("/api/rules?id=r1")
            assert referenced.status_code == 409
            assert "规则仍被 1 个角色引用" in referenced.json()["error"]

            updated = await client.put(
                "/api/rules",
                json={
                    "id": "r1",
                    "name": "Rule One",
                    "projectId": "p1",
                    "content": "Updated",
                    "shared": True,
                },
            )
            assert updated.status_code == 200

            shared_delete = await client.delete("/api/rules?id=r1")
            assert shared_delete.status_code == 409
            assert "共享状态的规则不能删除" in shared_delete.json()["error"]

            assert (await client.delete("/api/rules")).status_code == 400
            not_found = await client.delete("/api/rules?id=missing")
            assert not_found.status_code == 404
            assert not_found.json() == {"error": "rule not found"}


async def test_catalog_global_rule_workflow_validation():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            bad = await client.put(
                "/api/rules",
                json={
                    "id": "global-rule",
                    "name": "Global",
                    "projectId": "p1",
                    "global": True,
                    "workflowIds": ["nope"],
                },
            )
            assert bad.status_code == 400
            assert "不存在" in bad.json()["error"]

            wf = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-rule",
                    "name": "WF",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                },
            )
            assert wf.status_code == 200

            ok = await client.put(
                "/api/rules",
                json={
                    "id": "global-rule",
                    "name": "Global",
                    "projectId": "p1",
                    "global": True,
                    "workflowIds": ["wf-rule", "wf-rule", ""],
                },
            )
            assert ok.status_code == 200
            stored = (await client.get("/api/rules?projectId=p1")).json()
            entry = next(item for item in stored if item["id"] == "global-rule")
            assert entry["workflowIds"] == ["wf-rule"]


async def test_catalog_skills_crud_filters_content_handling_and_conflicts():
    async with _store() as store:
        await _seed_project(store, "p1")
        await _seed_project(store, "p2")
        server = _server(store)
        async with _client(server) as client:
            missing = await client.put("/api/skills", json={"id": "s1"})
            assert missing.status_code == 400
            assert missing.json()["error"] == "id, name and projectId are required"

            not_project = await client.put(
                "/api/skills",
                json={"id": "s0", "name": "S0", "projectId": "nope"},
            )
            assert not_project.status_code == 404
            assert not_project.json() == {"error": "project not found"}

            bad_type = await client.put(
                "/api/skills",
                json={"id": "s1", "name": "S1", "projectId": "p1", "content": 5},
            )
            assert bad_type.status_code == 400
            assert "cannot unmarshal" in bad_type.json()["error"]

            created = await client.put(
                "/api/skills",
                json={
                    "id": "s1",
                    "name": "Skill One",
                    "projectId": "p1",
                    "description": "d",
                    "content": "# Skill",
                    "shared": True,
                },
            )
            assert created.status_code == 200
            assert created.json() == {"ok": True}

            owned = await client.get("/api/skills?projectId=p1")
            assert owned.status_code == 200
            assert [item["id"] for item in owned.json()] == ["s1"]
            assert (await client.get("/api/skills?projectId=p2")).json() == []

            shared = await client.get("/api/skills?projectId=p2&includeShared=true")
            assert "s1" in [item["id"] for item in shared.json()]

            updated = await client.put(
                "/api/skills",
                json={
                    "id": "s1",
                    "name": "Skill Renamed",
                    "projectId": "p1",
                    "description": "d2",
                    "content": "ignored",
                    "shared": True,
                },
            )
            assert updated.status_code == 200
            detail = (await client.get("/api/skills?projectId=p1")).json()[0]
            assert detail["name"] == "Skill Renamed"
            assert [ref["path"] for ref in detail["fileRefs"]] == ["SKILL.md"]

            conflicting = await client.put(
                "/api/skills",
                json={
                    "id": "s1",
                    "name": "Skill Renamed",
                    "projectId": "p2",
                    "shared": True,
                },
            )
            assert conflicting.status_code == 409
            assert (
                conflicting.json()["error"]
                == "skill id is already used by another project"
            )

            shared_delete = await client.delete("/api/skills?id=s1")
            assert shared_delete.status_code == 409
            assert "共享状态的技能不能删除" in shared_delete.json()["error"]

            unshared = await client.put(
                "/api/skills",
                json={
                    "id": "s1",
                    "name": "Skill Renamed",
                    "projectId": "p1",
                    "description": "d2",
                },
            )
            assert unshared.status_code == 200
            delete_ok = await client.delete("/api/skills?id=s1")
            assert delete_ok.status_code == 204
            assert (await client.delete("/api/skills?id=missing")).status_code == 404


async def test_catalog_agents_crud_executor_validation_and_clone():
    async with _store() as store:
        await _seed_project(store, "p1")
        await _seed_project(store, "p2")
        server = _server(store)
        async with _client(server) as client:
            assert (await client.get("/api/agents/missing")).status_code == 404

            bad_cli = await client.put(
                "/api/agents",
                json={
                    "id": "a1",
                    "name": "Agent",
                    "projectId": "p1",
                    "executorId": "no-such-cli",
                },
            )
            assert bad_cli.status_code == 400
            assert bad_cli.json() == {"error": "不支持的 CLI：no-such-cli"}

            generic = await client.put(
                "/api/agents",
                json={"id": "generic-role", "name": "Generic Role"},
            )
            assert generic.status_code == 200
            assert generic.json().get("projectId", "") == ""
            assert generic.json().get("shared", False) is False

            created = await client.put(
                "/api/agents",
                json={
                    "id": "a1",
                    "name": "Agent One",
                    "projectId": "p1",
                    "prompt": "hello",
                    "rules": [],
                    "skills": [],
                },
            )
            assert created.status_code == 200
            body = created.json()
            assert body["id"] == "a1"
            assert body["version"] == 1
            assert body.get("executorId", "") == ""

            filtered = await client.get("/api/agents?projectId=p1")
            ids = [item["id"] for item in filtered.json()]
            assert "a1" in ids
            assert "reviewer" in ids
            # Platform-level generic roles are available to every project.
            assert "generic-role" in ids

            empty_put = await client.put("/api/agents", json={"name": "x"})
            assert empty_put.status_code == 200
            assert empty_put.content == b""

            clone_missing = await client.post(
                "/api/agents/a1/clone", json={"id": "a2"}
            )
            assert clone_missing.status_code == 400
            assert clone_missing.json() == {"error": "id and name are required"}

            cloned = await client.post(
                "/api/agents/a1/clone",
                json={"id": "a2", "name": "Agent Two", "projectId": "p2"},
            )
            assert cloned.status_code == 201
            clone_body = cloned.json()
            assert clone_body["id"] == "a2"
            assert clone_body["projectId"] == "p2"
            assert clone_body.get("shared", False) is False
            assert clone_body["version"] == 1

            deleted = await client.delete("/api/agents/a2")
            assert deleted.status_code == 204
            assert (await client.delete("/api/agents/a2")).status_code == 404


async def test_catalog_generic_role_permissions_workflow_binding_and_clone(monkeypatch):
    async with _store() as store:
        await store.users.put_user(
            models.User(id=1, login_name="owner", chinese_name="Owner")
        )
        await store.users.put_user(
            models.User(id=2, login_name="root", chinese_name="Root")
        )
        await store.users.grant_platform_admin("root")
        await _seed_project(store, "p1", owner_id=1)
        await _seed_project(store, "p2", owner_id=1)
        auth_client = FakeAuthClient(
            {
                "owner-token": AuthUser(id=1, login_name="owner", chinese_name="Owner"),
                "root-token": AuthUser(id=2, login_name="root", chinese_name="Root"),
            }
        )
        monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "1")
        server = _server(store, auth_client)
        async with _client(server) as client:
            denied = await client.put(
                "/api/agents",
                json={"id": "common-role", "name": "通用审查员"},
                headers=_headers("owner-token"),
            )
            assert denied.status_code == 403

            created = await client.put(
                "/api/agents",
                json={"id": "common-role", "name": "通用审查员", "prompt": "review"},
                headers=_headers("root-token"),
            )
            assert created.status_code == 200, created.text
            assert created.json().get("projectId", "") == ""
            assert created.json().get("shared", False) is False

            edit_denied = await client.put(
                "/api/agents",
                json={"id": "common-role", "name": "changed"},
                headers=_headers("owner-token"),
            )
            assert edit_denied.status_code == 403
            delete_denied = await client.delete(
                "/api/agents/common-role", headers=_headers("owner-token")
            )
            assert delete_denied.status_code == 403

            wf = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-common",
                    "name": "WF Common",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                    "nodes": [
                        {
                            "id": "n1",
                            "name": "Step",
                            "type": "agent",
                            "agentId": "common-role",
                        }
                    ],
                    "edges": [],
                },
                headers=_headers("owner-token"),
            )
            assert wf.status_code == 200, wf.text

            cloned = await client.post(
                "/api/agents/common-role/clone",
                json={"id": "common-copy", "name": "Copy", "projectId": "p2"},
                headers=_headers("owner-token"),
            )
            assert cloned.status_code == 201, cloned.text
            assert cloned.json()["projectId"] == "p2"

            listed = await client.get(
                "/api/agents?projectId=p1", headers=_headers("owner-token")
            )
            assert listed.status_code == 200
            assert "common-role" in [item["id"] for item in listed.json()]


async def test_catalog_agent_delete_referenced_and_revisions():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            await client.put(
                "/api/agents",
                json={
                    "id": "a1",
                    "name": "Agent One",
                    "projectId": "p1",
                    "shared": False,
                },
            )
            wf = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-a",
                    "name": "WF A",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                    "nodes": [
                        {"id": "n1", "name": "Step", "type": "agent", "agentId": "a1"}
                    ],
                    "edges": [],
                },
            )
            assert wf.status_code == 200, wf.text
            blocked = await client.delete("/api/agents/a1")
            assert blocked.status_code == 409
            assert "角色仍被 1 个流程引用（WF A）" in blocked.json()["error"]

            revisions = await client.get("/api/agents/a1/revisions")
            assert revisions.status_code == 200
            assert isinstance(revisions.json(), list)
            if revisions.json():
                rev = revisions.json()[0]["id"]
                rev_get = await client.get(f"/api/agents/a1/revisions/{rev}")
                assert rev_get.status_code == 200
                missing_rev = await client.get("/api/agents/a1/revisions/nope")
                assert missing_rev.status_code == 404
                assert missing_rev.json() == {"error": "agent revision not found"}
                restore = await client.post(
                    "/api/agents/a1/revisions/nope/restore"
                )
                assert restore.status_code == 400
                assert restore.json() == {"error": "agent revision not found"}


async def test_catalog_sandboxes_put_delete_and_builtin_protection():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            invalid = await client.put(
                "/api/sandboxes", json={"id": "sb1", "name": "SB1"}
            )
            assert invalid.status_code == 400
            assert invalid.json() == {"error": "沙箱 需要 id、name 和 projectId"}

            missing_project = await client.put(
                "/api/sandboxes",
                json={"id": "sb1", "name": "SB1", "projectId": "nope"},
            )
            assert missing_project.status_code == 400
            assert missing_project.json() == {"error": "项目不存在"}

            created = await client.put(
                "/api/sandboxes",
                json={"id": "sb1", "name": "SB1", "projectId": "p1", "driver": "native"},
            )
            assert created.status_code == 200
            assert created.json() == {"ok": True}

            listed = await client.get("/api/sandboxes?projectId=p1")
            assert "sb1" in [item["id"] for item in listed.json()]

            shared = await client.put(
                "/api/sandboxes",
                json={
                    "id": "sb1",
                    "name": "SB1",
                    "projectId": "p1",
                    "driver": "native",
                    "shared": True,
                },
            )
            assert shared.status_code == 200
            shared_delete = await client.delete("/api/sandboxes?id=sb1")
            assert shared_delete.status_code == 409
            assert "共享状态的沙箱不能删除" in shared_delete.json()["error"]

            reset = await client.put(
                "/api/sandboxes",
                json={"id": "sb1", "name": "SB1", "projectId": "p1", "driver": "native"},
            )
            assert reset.status_code == 200
            deleted = await client.delete("/api/sandboxes?id=sb1")
            assert deleted.status_code == 204
            assert (await client.delete("/api/sandboxes?id=sb1")).status_code == 404

            missing_id = await client.delete("/api/sandboxes")
            assert missing_id.status_code == 400
            assert missing_id.json() == {"error": "id is required"}


async def test_catalog_workflows_put_get_list_clone_and_delete():
    async with _store() as store:
        await _seed_project(store, "p1", owner_id=1)
        await _seed_project(store, "p2", owner_id=1)
        server = _server(store)
        async with _client(server) as client:
            empty = await client.put("/api/workflows", json={"name": "no id"})
            assert empty.status_code == 200
            assert empty.content == b""

            created = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-1",
                    "name": "Workflow One",
                    "projectId": "p1",
                    "description": "demo",
                    "status": "draft",
                    "autoSelectSandbox": True,
                    "nodes": [],
                    "edges": [],
                },
            )
            assert created.status_code == 200, created.text
            body = created.json()
            assert body["id"] == "wf-1"
            assert body["version"] == 1

            fetched = await client.get("/api/workflows/wf-1")
            assert fetched.status_code == 200
            assert fetched.json()["name"] == "Workflow One"

            filtered = await client.get("/api/workflows?projectId=p1&q=workflow")
            assert filtered.status_code == 200
            assert [item["id"] for item in filtered.json()] == ["wf-1"]
            no_match = await client.get("/api/workflows?projectId=p1&q=zzz")
            assert no_match.status_code == 200
            assert no_match.json() == []

            missing_clone = await client.post(
                "/api/workflows/wf-1/clone", json={"id": "wf-2"}
            )
            assert missing_clone.status_code == 400
            assert missing_clone.json() == {"error": "id and name are required"}

            cloned = await client.post(
                "/api/workflows/wf-1/clone",
                json={
                    "id": "wf-2",
                    "name": "Workflow Two",
                    "owner": "tester",
                    "projectId": "p2",
                },
            )
            assert cloned.status_code == 201, cloned.text
            clone_body = cloned.json()
            assert clone_body["id"] == "wf-2"
            assert clone_body["projectId"] == "p2"
            assert clone_body.get("shared", False) is False
            assert clone_body["status"] == "draft"

            revisions = await client.get("/api/workflows/wf-1/revisions")
            assert revisions.status_code == 200
            assert isinstance(revisions.json(), list)
            if revisions.json():
                rev_id = revisions.json()[0]["id"]
                assert (
                    await client.get(f"/api/workflows/wf-1/revisions/{rev_id}")
                ).status_code == 200
                assert (
                    await client.get("/api/workflows/wf-1/revisions/nope")
                ).json() == {"error": "revision not found"}

            published = await client.post("/api/workflows/wf-1/publish")
            assert published.status_code == 200, published.text
            assert published.json()["status"] == "published"

            deleted = await client.delete("/api/workflows/wf-1")
            assert deleted.status_code == 204
            assert (await client.get("/api/workflows/wf-1")).status_code == 404


async def test_catalog_workflow_archive_and_delete_blockers():
    async with _store() as store:
        project = await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            await client.put(
                "/api/workflows",
                json={
                    "id": "wf-default",
                    "name": "Default",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                },
            )
            project.workflow_id = "wf-default"
            await store.projects.put_project(project)
            archived = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-default",
                    "name": "Default",
                    "projectId": "p1",
                    "status": "archived",
                    "autoSelectSandbox": True,
                },
            )
            assert archived.status_code == 409
            assert (
                archived.json()["error"]
                == "该 LOOP 仍是项目默认流程，请先修改默认 LOOP"
            )

            project = await store.projects.project("p1")
            project.workflow_id = ""
            await store.projects.put_project(project)
            await client.put(
                "/api/workflows",
                json={
                    "id": "wf-other",
                    "name": "Other",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                    "nodes": [
                        {"id": "n1", "name": "Sub", "type": "agent"}
                    ],
                    "edges": [],
                },
            )
            issue = models.Issue(
                id="issue-1",
                project_id="p1",
                title="Open issue",
                status="open",
                workflow_id="wf-default",
            )
            await store.issues.put_issue(issue)
            deleted = await client.delete("/api/workflows/wf-default")
            assert deleted.status_code == 409
            assert (
                deleted.json()["error"]
                == "该 LOOP 仍被 1 个未关闭的 Issue 绑定（issue-1），请先改绑"
            )


async def test_catalog_repository_delete_clears_project_default_repository():
    async with _store() as store:
        project = await _seed_project(store, "p1", owner_id=1)
        server = _server(store)
        async with _client(server) as client:
            created = await client.post(
                "/api/repositories",
                json={
                    "id": "repo-default",
                    "projectId": "p1",
                    "repoUrl": "https://github.com/acme/default",
                },
            )
            assert created.status_code == 200
            project.default_repository_id = "repo-default"
            await store.projects.put_project(project)
            deleted = await client.delete("/api/repositories?id=repo-default")
            assert deleted.status_code == 200
            refreshed = await store.projects.project("p1")
            assert refreshed.default_repository_id == ""


async def _seed_generic_template(store: Any) -> None:
    template = GenericTemplate(
        workflow=models.WorkflowDefinition(
            id="tpl-1",
            name="模板一",
            description="模板描述",
            generic=True,
            auto_select_sandbox=True,
            nodes=[],
            edges=[],
        ),
        agents=[
            models.AgentDefinition(
                id="tpl-agent", name="模板角色", project_id="", prompt="hi"
            )
        ],
        rules=[],
        skills=[],
    )
    await store.catalog.put_generic_template(template)


async def test_catalog_generic_template_list_agents_and_readonly():
    async with _store() as store:
        await _seed_project(store, "p1")
        await _seed_generic_template(store)
        server = _server(store)
        async with _client(server) as client:
            listed = await client.get("/api/workflows")
            assert listed.status_code == 200
            entries = listed.json()
            assert [item["id"] for item in entries] == ["tpl-1"]
            assert entries[0]["generic"] is True

            searched = await client.get("/api/workflows?q=模板")
            assert [item["id"] for item in searched.json()] == ["tpl-1"]
            missed = await client.get("/api/workflows?q=zzz")
            assert missed.json() == []

            fetched = await client.get("/api/workflows/tpl-1")
            assert fetched.status_code == 200
            assert fetched.json()["generic"] is True

            agents = await client.get("/api/workflows/tpl-1/agents")
            assert agents.status_code == 200
            assert [item["id"] for item in agents.json()] == ["tpl-agent"]

            edit_agents = await client.put(
                "/api/workflows/tpl-1/agents",
                json={"id": "tpl-agent", "name": "Changed"},
            )
            assert edit_agents.status_code == 409
            assert (
                edit_agents.json()["error"] == "只有平台管理员可以编辑通用模板角色"
            )

            save = await client.put(
                "/api/workflows",
                json={
                    "id": "tpl-1",
                    "name": "Changed",
                    "projectId": "p1",
                    "autoSelectSandbox": True,
                },
            )
            assert save.status_code == 409
            assert (
                save.json()["error"] == "通用模板为只读，请先复制到本项目再修改"
            )

            publish = await client.post("/api/workflows/tpl-1/publish")
            assert publish.status_code == 409
            assert (
                publish.json()["error"] == "通用模板为只读，请先复制到本项目再修改"
            )

            delete = await client.delete("/api/workflows/tpl-1")
            assert delete.status_code == 409
            assert (
                delete.json()["error"]
                == "通用模板不可删除，平台管理员请直接保存修改"
            )


async def test_catalog_generic_template_clone_adopt():
    async with _store() as store:
        await _seed_project(store, "p1")
        await _seed_generic_template(store)
        server = _server(store)
        async with _client(server) as client:
            missing = await client.post(
                "/api/workflows/tpl-1/clone", json={"name": "Copy"}
            )
            assert missing.status_code == 400
            assert missing.json() == {"error": "id and name are required"}

            conflict = await client.post(
                "/api/workflows/tpl-1/clone",
                json={"id": "tpl-1", "name": "Copy", "projectId": "p1"},
            )
            assert conflict.status_code == 409
            assert (
                conflict.json()["error"]
                == "该 ID 与平台通用模板冲突，请换一个 ID"
            )

            cloned = await client.post(
                "/api/workflows/tpl-1/clone",
                json={"id": "my-copy", "name": "My Copy", "projectId": "p1"},
            )
            assert cloned.status_code == 201, cloned.text
            body = cloned.json()
            assert body["id"] == "my-copy"
            assert body["name"] == "My Copy"
            assert body["projectId"] == "p1"
            assert body["status"] == "draft"
            assert body["version"] == 1
            assert body.get("generic", False) is False
            assert "generic-source:tpl-1" in body["tags"]

            stored = await client.get("/api/workflows/my-copy")
            assert stored.status_code == 200
            assert stored.json()["name"] == "My Copy"


class _FakeEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str]] = []

    async def sop_executor_requirements(
        self, workflow: Any, user_id: int, project_id: str
    ) -> list[dict[str, Any]]:
        self.calls.append((workflow.id, user_id, project_id))
        return [{"executorId": "codebuddy", "reason": "template"}]


async def test_catalog_generic_template_executor_requirements():
    async with _store() as store:
        await _seed_project(store, "p1")
        await _seed_generic_template(store)
        engine = _FakeEngine()
        server = new_server(
            store=store, engine=engine, docker_ready=False, auth_client=None
        )
        catalog.register_routes(server)
        async with _client(server) as client:
            resp = await client.get(
                "/api/workflows/tpl-1/executor-requirements?projectId=p1"
            )
            assert resp.status_code == 200, resp.text
            assert resp.json() == [{"executorId": "codebuddy", "reason": "template"}]
            assert resp.headers["cache-control"] == "private, no-store"
            assert engine.calls == [("tpl-1", 1, "p1")]

            missing = await client.get(
                "/api/workflows/nope/executor-requirements?projectId=p1"
            )
            assert missing.status_code == 404
            assert missing.json() == {"error": "workflow not found"}

            await client.put(
                "/api/workflows",
                json={
                    "id": "wf-plain",
                    "name": "Plain",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                },
            )
            not_generic = await client.get(
                "/api/workflows/wf-plain/executor-requirements?projectId=p1"
            )
            assert not_generic.status_code == 404
            assert not_generic.json() == {"error": "generic template not found"}


async def test_catalog_workflow_validations_preview_sandbox_approver():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            bad_preview = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-bad-preview",
                    "name": "Bad",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                    "preview": {"enabled": True, "executorId": "no-cli"},
                },
            )
            assert bad_preview.status_code == 400
            assert (
                bad_preview.json()["error"] == "前端预览使用了不支持的 CLI：no-cli"
            )

            missing_sandbox = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-bad-sb",
                    "name": "Bad SB",
                    "projectId": "p1",
                    "status": "draft",
                    "sandboxProfileId": "",
                },
            )
            assert missing_sandbox.status_code == 400
            assert (
                missing_sandbox.json()["error"]
                == "workflow sandboxProfileId is required"
            )

            unknown_sandbox = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-bad-sb2",
                    "name": "Bad SB 2",
                    "projectId": "p1",
                    "status": "draft",
                    "sandboxProfileId": "nope",
                },
            )
            assert unknown_sandbox.status_code == 400
            assert unknown_sandbox.json() == {"error": "sandbox profile not found"}

            bad_approver = await client.put(
                "/api/workflows",
                json={
                    "id": "wf-approver",
                    "name": "Approver",
                    "projectId": "p1",
                    "status": "draft",
                    "autoSelectSandbox": True,
                    "nodes": [
                        {
                            "id": "n1",
                            "name": "Approve",
                            "type": "approval",
                            "approvers": {"userIds": [999]},
                        }
                    ],
                },
            )
            assert bad_approver.status_code == 400
            assert (
                bad_approver.json()["error"]
                == "「Approve」指定的确认人（用户 999）不存在，请重新选择"
            )


async def test_catalog_skill_content_and_body_limits():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            oversized_content = await client.put(
                "/api/skills",
                json={
                    "id": "s-big",
                    "name": "Big",
                    "projectId": "p1",
                    "content": "x" * (10 * 1024 * 1024 + 1),
                },
            )
            assert oversized_content.status_code == 400
            assert (
                oversized_content.json()["error"]
                == "skill 文件 SKILL.md 超过 10MB 限制"
            )

            oversized_body = await client.put(
                "/api/skills",
                json={
                    "id": "s-body",
                    "name": "Big Body",
                    "projectId": "p1",
                    "description": "x" * (2 * 1024 * 1024 + 10),
                },
            )
            assert oversized_body.status_code == 400
            assert oversized_body.json() == {"error": "http: request body too large"}

            valid_content = "y" * (1024 * 1024)
            created = await client.put(
                "/api/skills",
                json={
                    "id": "s-ok",
                    "name": "OK",
                    "projectId": "p1",
                    "content": valid_content,
                },
            )
            assert created.status_code == 200, created.text

            saved = await client.get("/api/skills?projectId=p1")
            entry = next(item for item in saved.json() if item["id"] == "s-ok")
            refs = entry["fileRefs"]
            assert refs[0]["path"] == "SKILL.md"
            assert refs[0]["size"] == 1024 * 1024


async def test_catalog_skill_files_upload_download_delete():
    async with _store() as store:
        await _seed_project(store, "p1")
        server = _server(store)
        async with _client(server) as client:
            await client.put(
                "/api/skills",
                json={
                    "id": "sf1",
                    "name": "Skill Files",
                    "projectId": "p1",
                    "content": "# Body",
                },
            )

            missing_skill = await client.post(
                "/api/skills/nope/files",
                files={"files": ("a.txt", b"hello", "text/plain")},
            )
            assert missing_skill.status_code == 404
            assert missing_skill.json() == {"error": "skill not found"}

            no_files = await client.post(
                "/api/skills/sf1/files", data={"note": "x"}
            )
            assert no_files.status_code == 400

            uploaded = await client.post(
                "/api/skills/sf1/files",
                files=[("files", ("hello.txt", b"hello world", "text/plain"))],
            )
            assert uploaded.status_code == 200, uploaded.text
            body = uploaded.json()
            paths = [ref["path"] for ref in body["fileRefs"]]
            assert paths == ["hello.txt"]

            raw = await client.get("/api/skills/sf1/files/hello.txt")
            assert raw.status_code == 200
            assert raw.content == b"hello world"
            assert raw.headers["content-type"] == "application/octet-stream"
            assert "attachment" in raw.headers["content-disposition"]

            missing_file = await client.get("/api/skills/sf1/files/nope.txt")
            assert missing_file.status_code == 404
            assert missing_file.json() == {"error": "file not found"}

            bad_path = await client.get("/api/skills/sf1/files/..%2Fescape.txt")
            assert bad_path.status_code in (400, 404)

            deleted = await client.delete("/api/skills/sf1/files/hello.txt")
            assert deleted.status_code == 200
            deleted_paths = [ref["path"] for ref in deleted.json().get("fileRefs", [])]
            assert "hello.txt" not in deleted_paths

            missing_delete = await client.delete("/api/skills/sf1/files/hello.txt")
            assert missing_delete.status_code == 200
            remaining = [
                ref["path"] for ref in missing_delete.json().get("fileRefs", [])
            ]
            assert "hello.txt" not in remaining