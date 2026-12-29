"""HTTP API catalog and evaluation edge-case tests.

Covers catalog asset lifecycle, sandbox dependency/scope helpers, run eval
busy/apply/clone helpers, workspace path edge cases, notification preview and
management error branches, room decision validation/approval, catalog MCP and
generic template helpers, dispatch workflow selection errors, remaining catalog
reachable branches, closed repository error responses, schedule repository and
active align run helpers, and anonymous personal MCP clone protection.
"""

from __future__ import annotations

import asyncio
import copy
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from hhcortex.auth.types import AuthUser
from hhcortex.domain import constants, models
from hhcortex.httpapi import (
    auth_context as ac,
)
from hhcortex.httpapi import (
    auth_tokens,
    catalog,
    create_app,
    dispatch,
    generic_workflows,
    new_server,
    notifications,
    rooms,
    run_eval,
    run_workspace,
    runners,
    runs,
    schedule,
)
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi import server as server_module
from hhcortex.notification.provider import ProviderError
from hhcortex.repo import catalog as repo_catalog
from hhcortex.repo import open_test, opentest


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


def _owner_auth() -> AuthUser:
    return AuthUser(id=1, login_name="demo-owner", chinese_name="项目负责人")


def _owner_client(extra: dict[str, AuthUser] | None = None) -> FakeAuthClient:
    users = {"owner-token": _owner_auth()}
    if extra:
        users.update(extra)
    return FakeAuthClient(users)


def _headers(token: str = "owner-token") -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


def _request(
    method: str = "GET",
    path: str = "/",
    query: str = "",
    body: bytes = b"",
    *,
    headers: dict[str, str] | None = None,
    user: Any = None,
    path_params: dict[str, str] | None = None,
) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = [(b"content-type", b"application/json")]
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "root_path": "",
        "query_string": query.encode("utf-8"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
        "state": {},
    }
    if path_params:
        scope["path_params"] = dict(path_params)
    if user is not None:
        ac.set_request_user(scope, user)
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@asynccontextmanager
async def _env(
    *,
    engine: Any = None,
    auth_client: Any = None,
) -> AsyncIterator[tuple[Any, Any, httpx.AsyncClient]]:
    store = await open_test()
    try:
        server = new_server(
            store=store,
            engine=engine,
            auth_client=auth_client,
            docker_ready=False,
        )
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
        ) as client:
            yield store, server, client
    finally:
        await store.close()


class FakeExecutionEngine:
    def __init__(self) -> None:
        self.approved: list[tuple[str, str, str]] = []
        self.rejected: list[tuple[Any, ...]] = []

    def approve(self, run_id: str, node_id: str, reason: str = "") -> bool:
        self.approved.append((run_id, node_id, reason))
        return True

    def reject(self, run_id: str, *args: Any) -> bool:
        self.rejected.append((run_id, *args))
        return True

    def start_with_repositories_context(
        self, workflow_id: str, input_text: str, repositories: Any, execution: Any
    ) -> Any:
        del workflow_id, input_text, repositories, execution
        raise RuntimeError("workflow not found")


# ---------------------------------------------------------------------------
# Catalog asset lifecycle


async def test_catalog_asset_lifecycle() -> None:
    async with _env(auth_client=_owner_client()) as (store, server, client):
        catalog.register_routes(server)
        created = await client.post(
            "/api/repositories",
            headers=_headers(),
            json={
                "projectId": "platform",
                "repoUrl": "https://git.example.com/cvb/coverage.git",
            },
        )
        assert created.status_code == 200, created.text
        repositories = await store.catalog.repositories()
        repository_id = next(
            (
                item.id
                for item in repositories
                if getattr(item, "gongfeng_project_id", "") == "cvb/coverage"
            ),
            "",
        )
        assert repository_id != ""
        project = await store.projects.project("platform")
        project.default_repository_id = repository_id
        await store.projects.put_project(project)
        deleted_repo = await client.delete(
            "/api/repositories", params={"id": repository_id}, headers=_headers()
        )
        assert deleted_repo.status_code == 200, deleted_repo.text

        rule = models.RuleDefinition(
            id="cvb-r2-share-rule", name="Share rule", project_id="platform"
        )
        skill = models.SkillDefinition(
            id="cvb-r2-share-skill", name="Share skill", project_id="platform"
        )
        await store.catalog.put_rule(rule)
        await store.catalog.put_skill(skill)
        shared_agent = await client.put(
            "/api/agents",
            headers=_headers(),
            json={
                "id": "cvb-r2-shared-agent",
                "name": "Shared agent",
                "projectId": "platform",
                "executorId": "codebuddy",
                "shared": True,
                "rules": [rule.id],
                "skills": [skill.id],
            },
        )
        assert shared_agent.status_code == 200, shared_agent.text
        stored_rule = await store.catalog.rule(rule.id)
        assert stored_rule is not None and stored_rule.shared
        stored_skill = await store.catalog.skill(skill.id)
        assert stored_skill is not None and stored_skill.shared

        delete_agent = await client.put(
            "/api/agents",
            headers=_headers(),
            json={
                "id": "cvb-r2-delete-agent",
                "name": "Delete agent",
                "projectId": "platform",
                "executorId": "codebuddy",
            },
        )
        assert delete_agent.status_code == 200, delete_agent.text
        cloned = await client.post(
            "/api/agents/cvb-r2-delete-agent/clone",
            headers=_headers(),
            json={
                "id": "cvb-r2-cloned-agent",
                "name": "Clone",
                "projectId": "platform",
            },
        )
        assert cloned.status_code == 201, cloned.text
        deleted_agent = await client.delete(
            "/api/agents/cvb-r2-delete-agent", headers=_headers()
        )
        assert deleted_agent.status_code == 204, deleted_agent.text

        unused = models.RuleDefinition(
            id="cvb-r2-unused-rule", name="Unused", project_id="platform"
        )
        await store.catalog.put_rule(unused)
        deleted_rule = await client.delete(
            "/api/rules", params={"id": unused.id}, headers=_headers()
        )
        assert deleted_rule.status_code == 204, deleted_rule.text
        unshare_skill = await client.put(
            "/api/skills",
            headers=_headers(),
            json={
                "id": skill.id,
                "name": skill.name,
                "projectId": skill.project_id,
                "shared": False,
            },
        )
        assert unshare_skill.status_code == 409, unshare_skill.text

        await store.catalog.put_sandbox(
            models.SandboxProfile(
                id="cvb-r2-global-sandbox",
                name="Global sandbox",
                project_id="platform",
                driver="native",
            )
        )
        workflow = models.WorkflowDefinition(
            id="cvb-r2-global-flow",
            name="Global",
            project_id="platform",
            sandbox_profile_id="cvb-r2-global-sandbox",
        )
        await store.catalog.put_workflow(workflow)
        global_rule = models.RuleDefinition(
            global_=True,
            project_id="platform",
            workflow_ids=["", workflow.id, workflow.id],
        )
        await catalog.normalize_global_rule(store.catalog, global_rule)
        assert global_rule.workflow_ids == [workflow.id]
        with pytest.raises(ValueError):
            await catalog.normalize_global_rule(
                store.catalog,
                models.RuleDefinition(
                    global_=True, project_id="platform", workflow_ids=["missing"]
                ),
            )
        not_global = models.RuleDefinition(workflow_ids=["x"])
        await catalog.normalize_global_rule(store.catalog, not_global)
        assert not_global.workflow_ids == []
        await catalog.normalize_global_rule(store.catalog, None)


async def test_catalog_sandbox_dependency_and_scope_helpers() -> None:
    with_notifications = models.WorkflowDefinition(
        nodes=[
            models.WorkflowNode(
                notifications=[models.NotificationBinding(scope="node")]
            )
        ]
    )
    assert catalog.workflow_has_notifications(with_notifications)
    assert not catalog.workflow_has_notifications(models.WorkflowDefinition())
    filtered = catalog.filter_agents_for_project(
        [
            models.AgentDefinition(id="mine", project_id="platform"),
            models.AgentDefinition(id="shared", project_id="other", shared=True),
            models.AgentDefinition(id="private", project_id="other"),
            models.AgentDefinition(id="unowned"),
        ],
        "platform",
    )
    assert len(filtered) == 2
    assert {item.id for item in filtered} == {"mine", "shared"}


# ---------------------------------------------------------------------------
# Run eval helpers


async def test_run_eval_busy_apply_and_clone_helpers() -> None:
    async with _env(engine=FakeExecutionEngine()) as (store, server, _client):
        await store.users.put_user(
            models.User(id=101, login_name="eval-owner", code_buddy_api_key="key")
        )
        await store.catalog.put_sandbox(
            models.SandboxProfile(
                id="cvb-r2-eval-sandbox",
                name="Eval sandbox",
                project_id="platform",
                driver="native",
            )
        )
        run = models.Run(
            id="cvb-r2-eval-branches",
            workflow_id="cvb-r2-eval-flow",
            status="succeeded",
            execution_context=models.TelemetryContext(project_id="platform"),
            workflow_snapshot=models.WorkflowDefinition(
                id="cvb-r2-eval-flow",
                name="Eval flow",
                generic=True,
                sandbox_profile_id="cvb-r2-eval-sandbox",
                nodes=[
                    models.WorkflowNode(
                        id="node", type="agent", agent_id="cvb-r2-eval-agent"
                    )
                ],
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        active = models.RunEvalRecord(
            id="cvb-r2-active-eval",
            run_id=run.id,
            status=constants.RunEvalRunning,
        )
        await store.runs.put_run_eval(active)
        handler = runs.RunsHandlers(server)
        handler.eval_jobs = run_eval.RunEvalHub()
        handler.eval_jobs.jobs[run.id] = run_eval.RunEvalJob(run.id, "")
        request = _request(
            "POST",
            f"/runs/{run.id}/eval",
            user=AuthUser(id=101, login_name="eval-owner", chinese_name="Eval"),
            path_params={"id": run.id},
        )
        busy = await handler.start_run_eval(request)
        assert busy.status_code == 409, busy.body

        with pytest.raises(ValueError):
            await handler._ensure_project_workflow(models.Run(), "platform", "missing")
        cloned_workflow = await handler._ensure_project_workflow(
            run, "platform", run.workflow_id
        )
        assert "cvb-r2-eval-flow" in cloned_workflow.id
        assert not cloned_workflow.generic
        again = await handler._ensure_project_workflow(
            run, "platform", run.workflow_id
        )
        assert again.id == cloned_workflow.id
        with pytest.raises(ValueError):
            await handler._ensure_project_agent(run, "platform", "missing")
        agent = models.AgentDefinition(
            id="cvb-r2-eval-agent",
            name="Agent",
            project_id="other",
            shared=True,
            executor_id="codebuddy",
        )
        await store.catalog.put_agent(agent)
        cloned_agent = await handler._ensure_project_agent(
            run, "platform", agent.id
        )
        assert not cloned_agent.shared and cloned_agent.project_id == "platform"
        with pytest.raises(ValueError):
            await handler._apply_one_recommendation(
                run,
                "platform",
                models.RunEvalRecommendation(target="other", action="unknown"),
            )


# ---------------------------------------------------------------------------
# Workspace path edge cases


async def test_workspace_path_edge_cases(tmp_path: Path) -> None:
    root = tmp_path
    (root / "file.txt").write_bytes(b"text")
    (root / "dir").mkdir()
    link_created = False
    try:
        os.symlink("file.txt", root / "link")
        link_created = True
    except (OSError, NotImplementedError):
        link_created = False
    cases: list[tuple[str, bool]] = [
        ("/absolute", False),
        ("bad\x00path", False),
        ("../outside", False),
        (".env", False),
    ]
    if link_created:
        cases.append(("link", False))
    cases.extend([("file.txt", True), ("dir", False)])
    for path, want_dir in cases:
        _, _, err = run_workspace.resolve_workspace_path(str(root), path, want_dir)
        assert err is not None, path
    for path in (
        ".agentflow/private-home/x",
        ".agentflow/runtime/x",
        ".env.local",
        ".ssh/key",
        "id_rsa",
    ):
        assert run_workspace.workspace_path_sensitive(path), path
    assert not run_workspace.workspace_path_sensitive(".env.example")
    _, ok = run_workspace.safe_git_object_id("abcdef0")
    assert ok
    for ident in ("short", "abcdefg", "a" * 65):
        _, ok = run_workspace.safe_git_object_id(ident)
        assert not ok, ident
    for path in ("/absolute", "../outside", ".git/config", "bad\x00path"):
        _, err = run_workspace.workspace_logical_path(path)
        assert err is not None, path
    ctx = asyncio.Event()
    ctx.set()
    _, _, err = run_workspace.search_workspace(ctx, str(root), "text")
    assert err is not None


# ---------------------------------------------------------------------------
# Notifications


async def test_notification_preview_variants() -> None:
    async with _env(auth_client=_owner_client()) as (_store, server, client):
        notifications.register_routes(server)
        variants = [
            {
                "projectId": "platform",
                "binding": {
                    "scope": "run",
                    "events": ["succeeded"],
                    "template": "{{status}}",
                },
                "sourceType": "run",
            },
            {
                "projectId": "platform",
                "binding": {
                    "scope": "node",
                    "events": ["succeeded"],
                    "template": "{{status}}",
                },
                "sourceType": "schedule_job",
            },
            {
                "projectId": "platform",
                "binding": {
                    "scope": "node",
                    "events": ["succeeded"],
                    "template": "{{status}}",
                },
                "sourceType": "assistant_task",
            },
        ]
        for body in variants:
            response = await client.post(
                "/api/notification-preview", headers=_headers(), json=body
            )
            assert response.status_code == 200, response.text


async def test_catalog_environment_conflict_matrix() -> None:
    async with _env(auth_client=_owner_client()) as (store, server, client):
        catalog.register_routes(server)
        other = models.Project(id="cvb-r2-assets-other", name="Other")
        await store.projects.put_project(other)
        box = models.SandboxProfile(
            id="cvb-r2-assets-box",
            name="Box",
            project_id="platform",
            shared=True,
            driver="docker",
            dockerfile=models.SandboxDockerfile(content="FROM alpine\n"),
        )
        await store.catalog.put_sandbox(box)
        flow = models.WorkflowDefinition(
            id="cvb-r2-assets-flow",
            name="Flow",
            project_id="platform",
            sandbox_profile_id=box.id,
            shared=True,
        )
        await store.catalog.put_workflow(flow)
        for body in (
            {"id": box.id, "name": "Moved", "projectId": other.id},
            {
                "id": box.id,
                "name": box.name,
                "projectId": "platform",
                "shared": False,
            },
        ):
            response = await client.put(
                "/api/sandboxes", headers=_headers(), json=body
            )
            assert response.status_code == 409, (body, response.text)


async def test_notification_management_error_branches() -> None:
    async with _env(auth_client=_owner_client()) as (store, server, client):
        notifications.register_routes(server)
        created = await client.post(
            "/api/notification-bots",
            headers=_headers(),
            json={
                "projectId": "platform",
                "name": "Bot",
                "botId": "cvb-r2-errors",
                "secret": "secret",
                "enabled": True,
            },
        )
        assert created.status_code == 200, created.text
        bot_id = created.json()["id"]

        handler = notifications.NotificationHandlers(server)
        user = _owner_auth()
        unsupported_bots = await handler.bots(
            _request("PATCH", "/bots", user=user), server
        )
        assert unsupported_bots.status_code == 405
        unsupported_bot = await handler.bot(
            _request(
                "PATCH",
                f"/bots/{bot_id}",
                user=user,
                path_params={"id": bot_id},
            ),
            server,
        )
        assert unsupported_bot.status_code == 405

        immutable = await client.put(
            f"/api/notification-bots/{bot_id}",
            headers=_headers(),
            json={
                "projectId": "platform",
                "name": "Bot",
                "botId": "changed",
                "enabled": True,
            },
        )
        assert immutable.status_code == 400, immutable.text
        test_missing_target = await client.post(
            f"/api/notification-bots/{bot_id}/test", headers=_headers()
        )
        assert test_missing_target.status_code == 400, test_missing_target.text
        missing_delivery = await client.post(
            "/api/notification-deliveries/missing/retry",
            params={"projectId": "platform"},
            headers=_headers(),
        )
        assert missing_delivery.status_code == 404, missing_delivery.text

        plain = handler._provider_error_response(RuntimeError("context canceled"))
        assert plain.status_code == 502
        coded = handler._provider_error_response(ProviderError(404, "missing"))
        assert coded.status_code == 502 and "404" in coded.body.decode("utf-8")

        replaced = await client.put(
            f"/api/notification-bots/{bot_id}",
            headers=_headers(),
            json={
                "projectId": "platform",
                "name": "Bot updated",
                "botId": "cvb-r2-errors-new",
                "secret": "new-secret",
                "enabled": True,
            },
        )
        assert replaced.status_code == 200, replaced.text
        ownerless = models.NotificationBot(
            id="cvb-r2-ownerless",
            project_id="platform",
            name="Ownerless",
            bot_id="cvb-r2-ownerless",
            enabled=True,
        )
        await store.notifications.save_notification_bot(ownerless, "secret")
        ownerless_update = await client.put(
            f"/api/notification-bots/{ownerless.id}",
            headers=_headers(),
            json={
                "projectId": "platform",
                "name": ownerless.name,
                "botId": ownerless.bot_id,
                "enabled": True,
                "interactionEnabled": True,
            },
        )
        assert ownerless_update.status_code == 400, ownerless_update.text

        for method, path in (
            ("GET", "/api/notification-deliveries"),
            ("POST", "/api/notification-deliveries/missing/retry"),
        ):
            response = await client.request(
                method, path, params={"projectId": "missing"}, headers=_headers()
            )
            assert response.status_code == 404, (path, response.text)

        first = await client.post(
            "/api/notification-bots",
            headers=_headers(),
            json={
                "projectId": "platform",
                "name": "Interactive one",
                "botId": "cvb-r2-duplicate-interactive",
                "secret": "secret",
                "enabled": True,
                "interactionEnabled": True,
            },
        )
        assert first.status_code == 200, first.text
        second = await client.post(
            "/api/notification-bots",
            headers=_headers(),
            json={
                "projectId": "platform",
                "name": "Interactive two",
                "botId": "cvb-r2-duplicate-interactive",
                "secret": "secret",
                "enabled": True,
                "interactionEnabled": True,
            },
        )
        assert second.status_code == 409, second.text


# ---------------------------------------------------------------------------
# Rooms decisions


async def test_room_decision_validation() -> None:
    engine = FakeExecutionEngine()
    async with _env(engine=engine, auth_client=_owner_client()) as (
        store,
        server,
        client,
    ):
        rooms.register_routes(server)
        room = models.ChatRoom(
            id="cvb-r2-decision-room", project_id="platform", name="Decisions"
        )
        await store.rooms.put_room(room)

        async def check(path: str, body: dict[str, Any], want: int) -> None:
            response = await client.post(path, headers=_headers(), json=body)
            assert response.status_code == want, (path, response.status_code, response.text)

        await check("/api/rooms/missing/decisions", {}, 404)
        await check(f"/api/rooms/{room.id}/decisions", {}, 400)
        await check(
            f"/api/rooms/{room.id}/decisions",
            {"runId": "not-dispatched", "nodeId": "n", "action": "approve"},
            403,
        )

        missing_run = "cvb-r2-decision-missing-run"
        await store.rooms.put_message(
            models.ChatMessage(
                id="dispatch-missing",
                room_id=room.id,
                kind=constants.ChatKindDispatch,
                run_id=missing_run,
            )
        )
        await check(
            f"/api/rooms/{room.id}/decisions",
            {"runId": missing_run, "nodeId": "n", "action": "approve"},
            404,
        )

        not_waiting = models.Run(
            id="cvb-r2-decision-done",
            status="running",
            workflow_snapshot=models.WorkflowDefinition(
                nodes=[models.WorkflowNode(id="n", name="Node")]
            ),
            nodes={"n": models.NodeRun(status="succeeded")},
        )
        await store.runs.put_run(not_waiting)
        await store.rooms.put_message(
            models.ChatMessage(
                id="dispatch-done",
                room_id=room.id,
                kind=constants.ChatKindDispatch,
                run_id=not_waiting.id,
            )
        )
        await check(
            f"/api/rooms/{room.id}/decisions",
            {"runId": not_waiting.id, "nodeId": "n", "action": "approve"},
            409,
        )

        no_reject = models.Run(
            id="cvb-r2-decision-no-reject",
            status="waiting",
            workflow_snapshot=models.WorkflowDefinition(
                nodes=[models.WorkflowNode(id="n", name="Node")]
            ),
            nodes={"n": models.NodeRun(status="waiting_approval")},
        )
        await store.runs.put_run(no_reject)
        await store.rooms.put_message(
            models.ChatMessage(
                id="dispatch-no-reject",
                room_id=room.id,
                kind=constants.ChatKindDispatch,
                run_id=no_reject.id,
            )
        )
        await check(
            f"/api/rooms/{room.id}/decisions",
            {"runId": no_reject.id, "nodeId": "n", "action": "reject"},
            400,
        )

        rejectable = models.Run(
            id="cvb-r2-decision-reject",
            status="waiting",
            workflow_snapshot=models.WorkflowDefinition(
                nodes=[
                    models.WorkflowNode(id="work", name="Work"),
                    models.WorkflowNode(
                        id="approve",
                        name="Approve",
                        type="approval",
                        reject_to="work",
                    ),
                ]
            ),
            nodes={
                "work": models.NodeRun(status="succeeded"),
                "approve": models.NodeRun(status="waiting_approval"),
            },
        )
        await store.runs.put_run(rejectable)
        await store.rooms.put_message(
            models.ChatMessage(
                id="dispatch-reject",
                room_id=room.id,
                kind=constants.ChatKindDispatch,
                run_id=rejectable.id,
            )
        )
        await check(
            f"/api/rooms/{room.id}/decisions",
            {
                "runId": rejectable.id,
                "nodeId": "approve",
                "action": "reject",
                "reason": "redo",
            },
            200,
        )
        assert engine.rejected


async def test_room_decision_approve_success() -> None:
    engine = FakeExecutionEngine()
    async with _env(engine=engine, auth_client=_owner_client()) as (
        store,
        server,
        client,
    ):
        rooms.register_routes(server)
        room = models.ChatRoom(
            id="cvb-r2-approve-room", project_id="platform", name="Approval"
        )
        await store.rooms.put_room(room)
        run = models.Run(
            id="cvb-r2-approve-run",
            status="waiting",
            workflow_snapshot=models.WorkflowDefinition(
                id="flow",
                name="Flow",
                nodes=[
                    models.WorkflowNode(
                        id="approve", name="Approve", type="approval"
                    )
                ],
            ),
            nodes={
                "approve": models.NodeRun(
                    status="waiting_approval", attempt=1
                )
            },
        )
        await store.runs.put_run(run)
        await store.rooms.put_message(
            models.ChatMessage(
                id="cvb-r2-approve-dispatch",
                room_id=room.id,
                kind=constants.ChatKindDispatch,
                run_id=run.id,
                issue_id="issue",
                issue_title="Issue",
            )
        )
        response = await client.post(
            f"/api/rooms/{room.id}/decisions",
            headers=_headers(),
            json={
                "runId": run.id,
                "nodeId": "approve",
                "action": "approve",
                "reason": "looks good",
            },
        )
        assert response.status_code == 200, response.text
        assert engine.approved


# ---------------------------------------------------------------------------
# Catalog MCP / generic helpers


async def test_catalog_mcp_and_generic_helper_branches() -> None:
    async with _env(auth_client=_owner_client()) as (store, server, _client):
        user_id = 1
        handler = catalog.CatalogHandlers(server)
        definitions = [
            models.MCPServerDefinition(
                id="cvb-r2-mcp-same",
                name="Same",
                scope="project",
                project_id="platform",
                transport="http",
                url="https://example.test/same",
            ),
            models.MCPServerDefinition(
                id="cvb-r2-mcp-other",
                name="Other",
                scope="project",
                project_id="other",
                market_id="market-x",
                transport="http",
                url="https://example.test/other",
            ),
            models.MCPServerDefinition(
                id="cvb-r2-mcp-existing",
                name="Existing",
                scope="project",
                project_id="platform",
                market_id="market-x",
                transport="http",
                url="https://example.test/existing",
            ),
            models.MCPServerDefinition(
                id="cvb-r2-mcp-personal",
                name="Personal",
                scope="personal",
                owner_user_id=user_id,
                transport="http",
                url="https://example.test/personal",
            ),
        ]
        for definition in definitions:
            await store.catalog.put_mcp_server(definition)

        async def no_project_copy(_project_id: str) -> bool:
            return False

        got, err = await handler._clone_agent_mcp_servers(
            [
                "missing",
                definitions[0].id,
                definitions[1].id,
                definitions[3].id,
            ],
            "platform",
            user_id,
            no_project_copy,
        )
        assert err is None and got is not None and len(got) == 3
        _, anonymous_err = await handler._clone_agent_mcp_servers(
            [definitions[3].id], "platform", 0, no_project_copy
        )
        assert anonymous_err is not None

        existing = models.AgentDefinition(
            id="cvb-r2-upgrade-agent", project_id="platform"
        )
        await generic_workflows.upgrade_generic_template_agent(
            handler,
            existing,
            models.AgentDefinition(mcp_servers=["missing"]),
            "platform",
            constants_time(),
        )
        existing.mcp_servers = ["custom"]
        await generic_workflows.upgrade_generic_template_agent(
            handler,
            existing,
            models.AgentDefinition(mcp_servers=[definitions[0].id]),
            "platform",
            constants_time(),
        )
        assert existing.mcp_servers[0] == "custom"

        async def taken_a(candidate: str) -> bool:
            return candidate == "a"

        assert (
            await generic_workflows._pick_available_id(["a", "b"], taken_a)
            == "b"
        )
        attempts = 0

        async def taken_retry(_candidate: str) -> bool:
            nonlocal attempts
            attempts += 1
            return attempts < 4

        fallback_id = await generic_workflows._pick_available_id(
            ["a", "b"], taken_retry
        )
        assert fallback_id != "" and attempts >= 4
        assert (
            await generic_workflows.generic_template_sandbox(
                handler, "missing", "platform"
            )
            != ""
        )
        _, adopt_err = await generic_workflows.adopt_generic_workflow(
            handler,
            models.WorkflowDefinition(),
            "id",
            "name",
            "",
            "missing",
        )
        assert adopt_err is not None

        async def lookup(_ident: str) -> tuple[bool, bool]:
            return False, True

        async def refs(_ident: str) -> list[str]:
            return []

        async def del_fn(_ident: str) -> None:
            raise RuntimeError("context canceled")

        response = await handler._delete_catalog_asset(
            _request("DELETE", "/asset", query="id=x", user=_owner_auth()),
            "规则",
            "missing",
            lookup,
            refs,
            "角色",
            del_fn,
        )
        assert response.status_code == 400


def constants_time() -> Any:
    import datetime as dt

    return dt.datetime.now(dt.UTC)


# ---------------------------------------------------------------------------
# Dispatch workflow selection errors


async def test_dispatch_workflow_selection_errors() -> None:
    async with _env(engine=FakeExecutionEngine()) as (store, _server, _client):
        deps = dispatch.DispatchDeps(repo=store, engine=FakeExecutionEngine())
        with pytest.raises((gh.HTTPError, RuntimeError)):
            await dispatch.dispatch_issue(
                deps, dispatch.DispatchRequest(issue_id="missing")
            )
        base = models.Issue(
            project_id="platform",
            title="Dispatch",
            status="todo",
            assignee_user_id=1,
            source="cvb-unknown",
            kind="cvb-unknown",
        )
        no_workflow = copy.deepcopy(base)
        no_workflow.id = "cvb-r2-dispatch-no-flow"
        await store.issues.put_issue(no_workflow)
        with pytest.raises((gh.HTTPError, RuntimeError)):
            await dispatch.dispatch_issue(
                deps, dispatch.DispatchRequest(issue_id=no_workflow.id)
            )

        await store.catalog.put_sandbox(
            models.SandboxProfile(
                id="cvb-r2-dispatch-box",
                name="Box",
                project_id="platform",
                driver="native",
            )
        )
        fallback_id = repo_catalog.project_issue_workflow_id("platform")
        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id=fallback_id,
                name="Fallback",
                project_id="platform",
                sandbox_profile_id="cvb-r2-dispatch-box",
            )
        )
        fallback = copy.deepcopy(base)
        fallback.id = "cvb-r2-dispatch-fallback"
        fallback.repository_ids = ["missing-repository"]
        await store.issues.put_issue(fallback)
        with pytest.raises((gh.HTTPError, RuntimeError)):
            await dispatch.dispatch_issue(
                deps, dispatch.DispatchRequest(issue_id=fallback.id)
            )

        rerun = copy.deepcopy(base)
        rerun.id = "cvb-r2-dispatch-rerun"
        rerun.workflow_id = fallback_id
        await store.issues.put_issue(rerun)
        with pytest.raises(gh.HTTPError):
            await dispatch.dispatch_issue(
                deps,
                dispatch.DispatchRequest(issue_id=rerun.id, rerun=True),
            )

        project = models.Project(
            id="cvb-r2-dispatch-project",
            name="Dispatch project",
            owner_id=1,
        )
        await store.projects.put_project(project)
        workflow = models.WorkflowDefinition(
            id="cvb-r2-dispatch-flow",
            name="Flow",
            project_id=project.id,
            sandbox_profile_id="cvb-r2-dispatch-box",
        )
        await store.catalog.put_workflow(workflow)

        async def make_issue(ident: str) -> models.Issue:
            issue = models.Issue(
                id=ident,
                project_id=project.id,
                title=ident,
                status="todo",
                source="unknown",
                kind="unknown",
                repository_ids=["missing-repository"],
            )
            await store.issues.put_issue(issue)
            return issue

        bound = await make_issue("cvb-r2-dispatch-binding")
        bound.sop_bindings = [
            models.IssueSOPBinding(workflow_id=workflow.id)
        ]
        await store.issues.put_issue(bound)
        with pytest.raises(gh.HTTPError):
            await dispatch.dispatch_issue(
                deps, dispatch.DispatchRequest(issue_id=bound.id)
            )
        project.workflow_id = workflow.id
        await store.projects.put_project(project)
        project_fallback = await make_issue("cvb-r2-dispatch-project-flow")
        with pytest.raises(gh.HTTPError):
            await dispatch.dispatch_issue(
                deps, dispatch.DispatchRequest(issue_id=project_fallback.id)
            )


# ---------------------------------------------------------------------------
# Catalog remaining branches


async def test_catalog_remaining_reachable_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "example-admin")
    admin_auth = AuthUser(
        id=2,
        login_name="example-admin",
        chinese_name="Admin",
        is_platform_admin=True,
    )
    async with _env(auth_client=_owner_client({"admin-token": admin_auth})) as (
        store,
        server,
        client,
    ):
        catalog.register_routes(server)
        await opentest.seed_test_generic_templates(store)
        fallback_repo = await client.post(
            "/api/repositories",
            headers=_headers(),
            json={
                "projectId": "platform",
                "cloneUrl": "git@git.example.com:cvb/fallback.git",
            },
        )
        assert fallback_repo.status_code == 200, fallback_repo.text

        existing_agent = models.AgentDefinition(
            id="cvb-r2-existing-agent",
            name="Existing",
            project_id="platform",
            executor_id="codebuddy",
        )
        await store.catalog.put_agent(existing_agent)
        inherited_agent = await client.put(
            "/api/agents",
            headers=_headers(),
            json={
                "id": existing_agent.id,
                "name": "Existing updated",
                "projectId": "",
                "executorId": "codebuddy",
            },
        )
        assert inherited_agent.status_code == 200, inherited_agent.text
        detail = await client.get(
            f"/api/agents/{existing_agent.id}", headers=_headers()
        )
        assert detail.status_code == 200, detail.text

        await store.users.put_user(
            models.User(login_name="example-admin", chinese_name="Admin")
        )
        admin_user = await store.users.user_by_login_name("example-admin")
        admin_headers = _headers("admin-token")

        template = await store.catalog.generic_template_by_workflow(
            repo_catalog.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        assert template is not None
        missing_sandbox = copy.deepcopy(template.workflow)
        missing_sandbox.sandbox_profile_id = ""
        response = await client.put(
            "/api/workflows",
            headers=admin_headers,
            json=missing_sandbox.to_wire(),
        )
        assert response.status_code == 400, response.text
        missing_sandbox.sandbox_profile_id = "does-not-exist"
        response = await client.put(
            "/api/workflows",
            headers=admin_headers,
            json=missing_sandbox.to_wire(),
        )
        assert response.status_code == 400, response.text

        generic_id = repo_catalog.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        for payload, want in (
            (
                {
                    "id": "missing-role",
                    "name": "Missing",
                    "executorId": "unsupported",
                },
                400,
            ),
            ({"id": "missing-role", "name": "Missing"}, 404),
        ):
            response = await client.put(
                f"/api/workflows/{generic_id}/agents",
                headers=admin_headers,
                json=payload,
            )
            assert response.status_code == want, response.text
        agents_resp = await client.get(
            f"/api/workflows/{generic_id}/agents", headers=admin_headers
        )
        assert agents_resp.status_code == 200, agents_resp.text
        template = await store.catalog.generic_template_by_workflow(generic_id)
        assert template is not None and len(template.agents) > 0
        update = copy.deepcopy(template.agents[0])
        update.name += " updated"
        response = await client.put(
            f"/api/workflows/{generic_id}/agents",
            headers=admin_headers,
            json=update.to_wire(),
        )
        assert response.status_code == 200, response.text
        update.effort = "definitely-invalid"
        response = await client.put(
            f"/api/workflows/{generic_id}/agents",
            headers=admin_headers,
            json=update.to_wire(),
        )
        assert response.status_code == 400, response.text
        publish = await client.post(
            f"/api/workflows/{generic_id}/publish", headers=admin_headers
        )
        assert publish.status_code == 200, publish.text

        await store.catalog.put_sandbox(
            models.SandboxProfile(
                id="cvb-r2-notify-box",
                name="Notify",
                project_id="platform",
                driver="native",
            )
        )
        notify_bot = models.NotificationBot(
            id="cvb-r2-catalog-bot",
            project_id="platform",
            name="Catalog bot",
            bot_id="cvb-r2-catalog-bot",
            owner_id=admin_user.id,
            enabled=True,
            target=models.BotChat(id="chat", name="Chat"),
        )
        await store.notifications.save_notification_bot(notify_bot, "secret")
        notification_workflow = models.WorkflowDefinition(
            id="cvb-r2-notify-workflow",
            name="Notify",
            project_id="platform",
            sandbox_profile_id="cvb-r2-notify-box",
            nodes=[
                models.WorkflowNode(
                    id="n",
                    type="agent",
                    agent_id=existing_agent.id,
                    notifications=[
                        models.NotificationBinding(
                            bot_id=notify_bot.id, events=["succeeded"]
                        )
                    ],
                )
            ],
        )
        response = await client.put(
            "/api/workflows",
            headers=admin_headers,
            json=notification_workflow.to_wire(),
        )
        assert response.status_code == 200, response.text
        stored_notification = await store.catalog.workflow(
            notification_workflow.id
        )
        assert stored_notification is not None
        stored_notification.nodes[0].notifications = []
        response = await client.put(
            "/api/workflows",
            headers=admin_headers,
            json=stored_notification.to_wire(),
        )
        assert response.status_code == 200, response.text

        await store.catalog.put_workflow(
            models.WorkflowDefinition(
                id="cvb-r2-conflict-flow",
                name="Conflict",
                project_id="platform",
                sandbox_profile_id="cvb-r2-notify-box",
            )
        )
        stale = await store.catalog.workflow("cvb-r2-conflict-flow")
        assert stale is not None
        current = await store.catalog.workflow("cvb-r2-conflict-flow")
        assert current is not None
        current.name = "Current"
        await store.catalog.put_workflow(current)
        stale.name = "Stale"
        response = await client.put(
            "/api/workflows",
            headers=admin_headers,
            json=stale.to_wire(),
        )
        assert response.status_code == 409, response.text

        handler = catalog.CatalogHandlers(server)
        direct = await handler.repositories(
            _request("PATCH", "/repositories", user=_owner_auth())
        )
        assert direct.status_code == 200
        assert not await handler._shared_agent_references(
            store.catalog, "rule", "definitely-missing"
        )
        assert not await handler._shared_agent_references(
            store.catalog, "skill", "definitely-missing"
        )


# ---------------------------------------------------------------------------
# Closed repository errors


async def test_closed_repository_error_responses() -> None:
    auth_client = _owner_client()
    async with _env(engine=FakeExecutionEngine(), auth_client=auth_client) as (
        store,
        server,
        _client,
    ):
        catalog.register_routes(server)
        runs.register_routes(server)
        schedule.register_routes(server)
        runners.register_routes(server)
        auth_tokens.register_routes(server)
        await store.close()

        user = _owner_auth()
        cases = [
            ("DELETE", "/api/repositories", "id=any", b"", 400),
            ("GET", "/api/analytics", "", b"", 503),
            ("GET", "/api/runs", "", b"", 400),
            ("DELETE", "/api/schedule-jobs/id", "", b"", 400),
            (
                "POST",
                "/api/runners/tasks",
                "",
                b'{"provider":"mock","prompt":"prompt"}',
                500,
            ),
            ("POST", "/api/runners/tasks/id/cancel", "", b"", 500),
            (
                "POST",
                "/api/auth/tokens",
                "",
                b'{"name":"closed","expiresInDays":1}',
                500,
            ),
            ("GET", "/api/bootstrap", "", b"", 400),
        ]
        for method, path, query, body, want in cases:
            request = _request(
                method, path, query=query, body=body, user=user
            )
            response = await server_module._dispatch(request, server)
            assert response.status_code == want, (
                method,
                path,
                response.status_code,
                response.body[:200],
            )


# ---------------------------------------------------------------------------
# Schedule repository helpers


async def test_schedule_repository_and_active_run_helpers() -> None:
    async with _env(engine=FakeExecutionEngine()) as (store, server, _client):
        project = models.Project(
            id="cvb-r2-schedule-project", name="Schedule"
        )
        repository = models.Repository(
            id="cvb-r2-schedule-repo",
            project_id=project.id,
            name="Repo",
            default_branch="main",
            integrate_branch="develop",
        )
        project.default_repository_id = repository.id
        await store.projects.put_project(project)
        await store.catalog.put_repository(repository)
        handler = schedule.ScheduleHandlers(server)
        got = await handler.issue_repository(models.Issue(project_id=project.id))
        assert got is not None and got.id == repository.id
        assert (
            await handler.issue_repository(
                models.Issue(
                    project_id=project.id, repository_id="missing"
                )
            )
            is None
        )
        ctx = schedule.scheduled_repository_context(repository)
        assert ctx.base_branch == "develop" and ctx.default_branch == "main"
        assert not schedule.align_workflow_uses_platform_agent(
            models.WorkflowDefinition()
        )
        assert schedule.align_workflow_uses_platform_agent(
            models.WorkflowDefinition(
                nodes=[
                    models.WorkflowNode(
                        id="resolve",
                        type="agent",
                        agent_id=constants.BaselineAlignAgentID,
                    )
                ]
            )
        )
        active = models.Run(
            id="cvb-r2-align-active",
            workflow_id=constants.BaselineAlignWorkflowID,
            status="running",
            repository=models.RepositoryContext(
                repository_id=repository.id
            ),
            nodes={},
        )
        unrelated = models.Run(
            id="cvb-r2-align-unrelated",
            workflow_id="other",
            status="running",
            nodes={},
        )
        await store.runs.put_run(unrelated)
        await store.runs.put_run(active)
        found, active_id = await handler.active_align_run_id(repository.id)
        assert found and active_id == active.id
        await handler.cancel_stale_align_runs("")


# ---------------------------------------------------------------------------
# Anonymous personal MCP clone


async def test_catalog_anonymous_personal_mcp_clone() -> None:
    async with _env() as (store, server, client):
        catalog.register_routes(server)
        await store.projects.put_project(
            models.Project(id="cvb-r2-clone-target", name="Clone target")
        )
        server_def = models.MCPServerDefinition(
            id="cvb-r2-personal-clone",
            name="Personal",
            scope="personal",
            owner_user_id=999,
            transport="http",
            url="https://example.test/mcp",
        )
        await store.catalog.put_mcp_server(server_def)
        agent = models.AgentDefinition(
            id="cvb-r2-personal-agent",
            name="Personal agent",
            project_id="platform",
            executor_id="codebuddy",
            mcp_servers=[server_def.id],
        )
        await store.catalog.put_agent(agent)
        response = await client.post(
            f"/api/agents/{agent.id}/clone",
            json={
                "id": "cvb-r2-personal-copy",
                "name": "Copy",
                "projectId": "cvb-r2-clone-target",
            },
        )
        assert response.status_code == 401, response.text