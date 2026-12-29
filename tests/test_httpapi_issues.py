"""HTTP API tests for the issues lane and issue sub-routes."""

from __future__ import annotations

import copy
import datetime as dt
import json
import struct
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import models
from hhcortex.httpapi import create_app, issues, new_server
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.issue_routes import (
    ClarificationSubmission,
    apply_clarification_submission,
    issueRoutes,
)
from hhcortex.repo import open_test

OWNER = AuthUser(id=1, login_name="demo-owner", chinese_name="项目负责人")


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser]) -> None:
        self.users = dict(users)
        self._config: dict[str, Any] = {
            "session_secret": "test-secret",
            "app_domain": "",
            "auth_host": "",
            "app_token": "",
            "login_url": "",
        }

    def config(self) -> dict[str, Any]:
        return dict(self._config)

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user


class FakeEngine:
    def __init__(self, store: Any = None) -> None:
        self.store = store
        self.started: list[tuple[str, str, str]] = []
        self.deleted: list[str] = []
        self.preflight_error: str | None = None

    async def start_with_repositories_context(
        self, workflow_id: str, input_text: str, repositories: list[Any], execution: Any
    ) -> models.Run:
        issue_id = str(getattr(execution, "issue_id", "") or "")
        self.started.append((workflow_id, input_text, issue_id))
        return models.Run(id=f"run-dispatch-{len(self.started)}", status="queued")

    async def supersede_issue_runs(self, issue_id: str, run_id: str) -> None:
        return None

    async def preflight_sop_run(
        self, ctx: Any, workflow_id: str, repositories: list[Any], execution: Any
    ) -> dict[str, Any]:
        if self.preflight_error:
            raise RuntimeError(self.preflight_error)
        return {"workflowId": workflow_id, "repositories": ["repo-a"]}

    async def delete_run(self, run_id: str) -> None:
        self.deleted.append(run_id)
        if self.store is not None:
            await self.store.runs.delete_run(run_id)


class FakeSync:
    def __init__(self, store: Any) -> None:
        self.store = store
        self.configured = False
        self.resynced: list[str] = []

    async def configure_with_store(self, cfg: Any, store: Any) -> None:
        self.configured = True

    async def resync_tapd_issue(self, store: Any, issue: Any) -> Any:
        self.resynced.append(issue.id)
        updated = copy.deepcopy(issue)
        updated.title = "Synced title"
        await store.issues.put_issue(updated)
        return updated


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


def _server(
    store: Any,
    *,
    engine: Any = None,
    sync: Any = None,
    auth_client: Any = None,
) -> Any:
    server = new_server(
        store=store,
        engine=engine,
        sync=sync,
        docker_ready=False,
        auth_client=auth_client,
    )
    issues.register_routes(server)
    return server


def _headers(token: str = "t") -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


async def _create(client: httpx.AsyncClient, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "projectId": "platform",
        "title": "Issue",
        "kind": "requirement",
    }
    body.update(fields)
    response = await client.post("/api/issues", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _png_bytes() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    raw = b"\x00\x00\x00\x00\x00"
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


async def test_issue_route_registration_is_idempotent_and_complete() -> None:
    async with _store() as store:
        server = new_server(store=store, docker_ready=False)
        issues.register_routes(server)
        count = len(server._routes)
        assert server.handlers["issues"] is server.issues
        issues.register_routes(server)
        assert len(server._routes) == count
        ordered = [route.template for route in server._routes]
        import_at = ordered.index("/api/issues/import-tapd")
        assert "POST" in server._routes[import_at].methods
        assert ordered.index("/api/issues") > import_at
        assert ordered.index("/api/issues/:id") > import_at
        templates = {route.template for route in server._routes}
        assert len(issueRoutes) == 17
        for path, route in issueRoutes.items():
            assert path in templates
            assert route.handle
            assert route.methods
        assert server.match_route_path("POST", "/api/issues/import-tapd")[0] == "/api/issues/import-tapd"
        assert server.match_route_path("GET", "/api/issues/issues-1")[0] == "/api/issues/:id"


async def test_issue_create_detail_and_audit_operation() -> None:
    async with _store() as store, _client(_server(store)) as client:
        created = await _create(client, title="New requirement", description="# Body")
        assert created["id"]
        assert created["projectId"] == "platform"
        assert created["number"] == 1
        assert created["title"] == "New requirement"
        assert created["description"] == "# Body"
        assert created["status"] == "backlog"
        assert created["priority"] == "medium"
        assert created["assigneeUserId"] == 1
        assert created["workflowId"] == "requirement-development-production"
        assert created["playbookId"] == "default"
        assert created["source"] == "local"
        assert created["deletionAllowed"] is True
        assert created["closureAllowed"] is True
        assert [op["action"] for op in created["operations"]] == ["create"]
        detail = await client.get(f"/api/issues/{created['id']}")
        assert detail.status_code == 200
        body = detail.json()
        assert list(body.keys()) == ["attachments", "comments", "images", "issue"]
        assert body["issue"]["id"] == created["id"]
        assert body["attachments"] == []
        assert body["comments"] == []
        assert body["images"] == []


async def test_issue_list_filters_and_pagination() -> None:
    async with _store() as store:
        await store.projects.put_project(
            models.Project(id="filter-proj", name="Filter Test Project", owner_id=0, members=[])
        )
        now = dt.datetime.now(dt.UTC)
        await store.issues.put_issue(
            models.Issue(
                id="iss-1",
                project_id="filter-proj",
                number=101,
                title="Plan alpha",
                status="backlog",
                assignee_user_id=42,
                created_at=now,
                updated_at=now,
            )
        )
        await store.issues.put_issue(
            models.Issue(
                id="iss-2",
                project_id="filter-proj",
                number=102,
                title="Plan beta",
                status="todo",
                created_at=now,
                updated_at=now,
            )
        )
        await store.issues.put_issue(
            models.Issue(
                id="iss-3",
                project_id="platform",
                number=103,
                title="Other project",
                status="backlog",
                assignee_user_id=42,
                created_at=now,
                updated_at=now,
            )
        )
        async with _client(_server(store)) as client:
            response = await client.get("/api/issues?projectId=filter-proj&assignee=42")
            assert response.status_code == 200
            assert [item["id"] for item in response.json()] == ["iss-1"]
            response = await client.get("/api/issues?projectId=filter-proj&assignee=unassigned")
            assert [item["id"] for item in response.json()] == ["iss-2"]
            response = await client.get("/api/issues?projectId=filter-proj&status=backlog")
            assert [item["id"] for item in response.json()] == ["iss-1"]
            response = await client.get("/api/issues?projectId=filter-proj&status=todo")
            assert [item["id"] for item in response.json()] == ["iss-2"]
            response = await client.get("/api/issues?projectId=filter-proj&q=alpha")
            assert [item["id"] for item in response.json()] == ["iss-1"]
            response = await client.get("/api/issues?projectId=filter-proj&limit=1&offset=1")
            assert response.status_code == 200
            page = response.json()
            assert list(page.keys()) == ["items", "total", "offset", "limit", "hasMore"]
            assert page["total"] == 2
            assert page["offset"] == 1
            assert page["limit"] == 1
            assert page["hasMore"] is False
            assert [item["id"] for item in page["items"]] == ["iss-1"]
            response = await client.get("/api/issues?limit=abc")
            assert response.status_code == 400
            assert response.json() == {"error": "limit 必须是整数"}
            response = await client.get("/api/issues?limit=1&offset=-1")
            assert response.status_code == 400
            assert response.json() == {"error": "offset 必须是非负整数"}


async def test_issue_update_merges_fields_and_preserves_audit() -> None:
    async with _store() as store, _client(_server(store)) as client:
        created = await _create(client, title="Old title", description="old desc")
        response = await client.put(
            "/api/issues",
            json={
                "id": created["id"],
                "projectId": "platform",
                "title": "New title",
                "description": "new desc",
                "operations": [{"action": "forged", "detail": "fake"}],
            },
        )
        assert response.status_code == 200
        updated = response.json()
        assert updated["title"] == "New title"
        assert updated["description"] == "new desc"
        assert updated["kind"] == "requirement"
        assert updated["workflowId"] == "requirement-development-production"
        assert updated["number"] == created["number"]
        actions = [op["action"] for op in updated["operations"]]
        assert actions[0] == "create"
        assert actions[-1] == "update"
        assert "forged" not in actions
    existing = models.Issue(
        id="i",
        project_id="p",
        title="旧标题",
        workflow_id="wf",
        base_branch="main",
        operations=[models.IssueOperation(action="create")],
    )
    merged = issues.merge_issue_edit(
        models.Issue(
            id="i",
            title="新标题",
            operations=[models.IssueOperation(action="forged")],
        ),
        existing,
    )
    assert merged.title == "新标题"
    assert merged.project_id == "p"
    assert merged.workflow_id == "wf"
    assert merged.base_branch == "main"
    assert [op.action for op in merged.operations] == ["create"]
    merged.operations[0].action = "mutated"
    assert existing.operations[0].action == "create"


async def test_issue_write_validates_manual_tapd_id() -> None:
    async with _store() as store, _client(_server(store)) as client:
        response = await client.post(
            "/api/issues",
            json={"projectId": "platform", "title": "Bad TAPD", "kind": "requirement", "tapdId": "12a"},
        )
        assert response.status_code == 400
        assert response.json() == {"error": "TAPD ID 只能包含数字"}
        response = await client.post(
            "/api/issues",
            json={
                "projectId": "platform",
                "title": "Synced TAPD",
                "kind": "requirement",
                "tapdId": "123",
                "source": "tapd",
            },
        )
        assert response.status_code == 400
        assert response.json() == {
            "error": "手动 TAPD ID 仅用于平台需求；同步单请使用原始外部 ID"
        }
        response = await client.post(
            "/api/issues",
            json={
                "projectId": "platform",
                "title": "Gongfeng",
                "kind": "requirement",
                "tapdId": "123",
                "syncTarget": "gongfeng",
            },
        )
        assert response.status_code == 400
        local = await _create(client, title="Local TAPD", tapdId="123")
        assert local["tapdId"] == "123"
    issues.validate_manual_tapd_id(models.Issue(), "")
    issues.validate_manual_tapd_id(models.Issue(tapd_id="123"), "local")
    with pytest.raises(gh.HTTPError) as excinfo:
        issues.validate_manual_tapd_id(models.Issue(tapd_id="12a"), "")
    assert excinfo.value.status == 400
    with pytest.raises(gh.HTTPError):
        issues.validate_manual_tapd_id(models.Issue(tapd_id="123", source="tapd"), "")
    with pytest.raises(gh.HTTPError):
        issues.validate_manual_tapd_id(models.Issue(tapd_id="123"), "gongfeng")


async def test_issue_create_with_image_and_serve_image() -> None:
    async with _store() as store, _client(_server(store)) as client:
        png = _png_bytes()
        payload = json.dumps(
            {"projectId": "platform", "title": "Has image", "description": "# H", "kind": "requirement"}
        )
        response = await client.post(
            "/api/issues",
            data={"issue": payload},
            files=[("images", ("checkout.png", png, "image/png"))],
        )
        assert response.status_code == 200, response.text
        issue_id = response.json()["id"]
        detail = await client.get(f"/api/issues/{issue_id}")
        images = detail.json()["images"]
        assert len(images) == 1
        assert images[0]["name"] == "checkout.png"
        image = await client.get(f"/api/issues/{issue_id}/images/{images[0]['id']}")
        assert image.status_code == 200
        assert image.headers["content-type"].startswith("image/png")
        assert image.content == png
        missing = await client.get(f"/api/issues/{issue_id}/images/does-not-exist")
        assert missing.status_code == 404
        assert missing.json() == {"error": "未找到需求图片"}
        bad = await client.post(
            "/api/issues",
            data={"issue": payload},
            files=[("images", ("bad.svg", b"<svg></svg>", "image/svg+xml"))],
        )
        assert bad.status_code == 400
        assert bad.json() == {"error": "图片格式须为 PNG、JPEG、WebP 或 GIF"}


async def test_issue_comment_requires_body_and_uses_authenticated_author(monkeypatch: Any) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        server = _server(store, auth_client=FakeAuthClient({"t": OWNER}))
        async with _client(server) as client:
            headers = _headers("t")
            await store.issues.put_issue(
                models.Issue(id="discussion-issue", project_id="platform", title="Discuss delivery", status="backlog")
            )
            path = "/api/issues/discussion-issue/comments"
            response = await client.post(path, json={"body": "  "}, headers=headers)
            assert response.status_code == 400
            assert response.json() == {"error": "请填写评论"}
            response = await client.post(
                path,
                json={"body": "  Acceptance reviewed. ", "authorId": "someone-else", "authorType": "agent"},
                headers=headers,
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["ok"] is True
            comment = payload["comment"]
            assert comment["body"] == "Acceptance reviewed."
            assert comment["authorType"] == "member"
            assert comment["authorId"] != "someone-else"
            assert "demo-owner" in comment["authorId"]
            assert "项目负责人" in comment["authorId"]
            assert comment["issueId"] == "discussion-issue"
            stored = await store.issues.comments("discussion-issue")
            assert len(stored) == 1
            assert stored[0].body == "Acceptance reviewed."
            detail = await client.get("/api/issues/discussion-issue", headers=headers)
            assert len(detail.json()["comments"]) == 1


async def test_issue_attachment_upload_list_preview_and_delete() -> None:
    async with _store() as store, _client(_server(store)) as client:
        payload = json.dumps(
            {"id": "iss-att-client", "projectId": "platform", "title": "With attachment", "kind": "requirement"}
        )
        response = await client.post(
            "/api/issues",
            data={"issue": payload},
            files=[("attachments", ("spec.md", b"# Spec\n", "text/markdown"))],
        )
        assert response.status_code == 200, response.text
        assert response.json()["id"] == "iss-att-client"
        detail = await client.get("/api/issues/iss-att-client")
        attachments = detail.json()["attachments"]
        assert len(attachments) == 1
        assert attachments[0]["name"] == "spec.md"
        refused = await client.post(
            "/api/issues",
            data={"issue": payload},
            files=[("attachments", ("spec.md", b"# Spec\n", "text/markdown"))],
        )
        assert refused.status_code == 400
        assert refused.json() == {"error": "附件只能随新需求一起保存到平台"}
        response = await client.post(
            "/api/issues/iss-att-client/attachments",
            files=[("attachments", ("notes.txt", b"hello attachment", "text/plain"))],
        )
        assert response.status_code == 201
        uploaded = response.json()
        assert len(uploaded) == 1
        assert uploaded[0]["name"] == "notes.txt"
        attachment_id = uploaded[0]["id"]
        response = await client.get("/api/issues/iss-att-client/attachments")
        assert response.status_code == 200
        assert {item["name"] for item in response.json()} == {"spec.md", "notes.txt"}
        response = await client.get(f"/api/issues/iss-att-client/attachments/{attachment_id}?preview=1")
        assert response.status_code == 200
        assert response.content == b"hello attachment"
        assert response.headers["content-type"].startswith("text/plain")
        response = await client.delete(f"/api/issues/iss-att-client/attachments/{attachment_id}")
        assert response.status_code == 204
        assert response.content == b""
        response = await client.get("/api/issues/iss-att-client/attachments")
        assert [item["name"] for item in response.json()] == ["spec.md"]
        response = await client.get("/api/issues/iss-att-client/attachments/missing")
        assert response.status_code == 404
        response = await client.post(
            "/api/issues/missing-issue/attachments",
            files=[("attachments", ("a.txt", b"x", "text/plain"))],
        )
        assert response.status_code == 404
        assert response.json() == {"error": "issue not found"}


async def test_issue_relations_and_cycle_validation() -> None:
    async with _store() as store:
        engine = FakeEngine(store)
        async with _client(_server(store, engine=engine)) as client:
            system = await _create(client, title="订单系统")
            login = await _create(client, title="登录", parentId=system["id"])
            response = await client.post(
                "/api/issues",
                json={
                    "projectId": "platform",
                    "kind": "requirement",
                    "title": "订单模块",
                    "parentId": system["id"],
                    "dependsOn": [login["id"], " ", login["id"]],
                    "autoDispatch": True,
                },
            )
            assert response.status_code == 200, response.text
            orders = response.json()
            assert orders["parentId"] == system["id"]
            assert orders["dependsOn"] == [login["id"]]
            assert orders["autoDispatch"] is True
            cycle = await client.put(
                "/api/issues",
                json={"id": login["id"], "dependsOn": [orders["id"]]},
            )
            assert cycle.status_code == 400
            assert "循环等待" in cycle.json()["error"]
            under = await client.put(
                "/api/issues",
                json={"id": system["id"], "parentId": orders["id"]},
            )
            assert under.status_code == 400
            assert "子需求下面" in under.json()["error"]
            edited = await client.put(
                "/api/issues",
                json={"id": orders["id"], "title": "订单模块 v2"},
            )
            assert edited.status_code == 200
            kept = edited.json()
            assert kept["parentId"] == system["id"]
            assert kept["dependsOn"] == [login["id"]]
            assert kept["autoDispatch"] is True
            blocked = await client.post(f"/api/issues/{orders['id']}/dispatch", json={})
            assert blocked.status_code == 409
            assert "前置需求未完成" in blocked.json()["error"]
            parent_blocked = await client.post(f"/api/issues/{system['id']}/dispatch", json={})
            assert parent_blocked.status_code == 409
            assert parent_blocked.json()["error"].startswith("子需求未完成：")
            cleared = await client.put(
                "/api/issues",
                json={
                    "id": orders["id"],
                    "parentId": "",
                    "dependsOn": [],
                    "autoDispatch": False,
                },
            )
            assert cleared.status_code == 200
            assert not cleared.json().get("parentId")
            assert cleared.json().get("dependsOn", []) == []
            assert not cleared.json().get("autoDispatch", False)
            stored_orders = await store.issues.issue(orders["id"])
            assert stored_orders.parent_id == ""
            assert stored_orders.depends_on == []
            assert stored_orders.auto_dispatch is False


async def test_clarification_submission_helpers_match_go_semantics() -> None:
    issue = models.Issue(id="i", project_id="p", kind="requirement", description="原始描述")
    draft = apply_clarification_submission(issue, ClarificationSubmission(summary=" 草稿 "))
    assert draft.clarification.status == "in_progress"
    assert draft.clarification.summary == "草稿"
    assert draft.description == "原始描述"
    assert issue.clarification.status == ""
    with pytest.raises(gh.HTTPError) as excinfo:
        apply_clarification_submission(issue, ClarificationSubmission(ready=True))
    assert excinfo.value.status == 400
    final = apply_clarification_submission(issue, ClarificationSubmission(summary="结论", ready=True))
    assessment = final.clarification
    assert assessment.status == "ready"
    assert assessment.write_back_status == "pending"
    assert assessment.write_back_fingerprint
    assert "结论" in final.description
    assert final.description.startswith("原始描述")
    written = copy.deepcopy(final)
    written.clarification.write_back_status = "succeeded"
    retried = apply_clarification_submission(written, ClarificationSubmission(retry=True))
    assert retried.clarification.write_back_status == "succeeded"
    with pytest.raises(gh.HTTPError) as excinfo:
        apply_clarification_submission(issue, ClarificationSubmission(retry=True))
    assert excinfo.value.status == 400
    bug = models.Issue(id="b", kind="issue")
    out = apply_clarification_submission(bug, ClarificationSubmission(summary="复现步骤", ready=True))
    assert out.clarification.status == "ready"
    assert out.clarification.gated is False


async def test_issue_clarification_http_draft_retry_and_ready() -> None:
    async with _store() as store, _client(_server(store)) as client:
        created = await _create(client, title="Clarify", description="原始描述")
        issue_id = created["id"]
        response = await client.post(f"/api/issues/{issue_id}/clarification", json={"ready": True})
        assert response.status_code == 400
        assert response.json() == {"error": "clarification summary is required"}
        response = await client.post(f"/api/issues/{issue_id}/clarification", json={"summary": "草稿"})
        assert response.status_code == 200
        draft = response.json()
        assert draft["clarification"]["status"] == "in_progress"
        assert draft["clarification"]["summary"] == "草稿"
        assert draft["description"] == "原始描述"
        response = await client.post(f"/api/issues/{issue_id}/clarification", json={"retry": True})
        assert response.status_code == 200
        retried = response.json()
        assert retried["clarification"]["writeBackStatus"] == "skipped"
        assert "草稿" in retried["description"]
        assert retried["description"].startswith("原始描述")
        other = await _create(client, title="Final", description="初始")
        response = await client.post(
            f"/api/issues/{other['id']}/clarification",
            json={"summary": "结论", "ready": True},
        )
        assert response.status_code == 200
        final = response.json()
        assert final["clarification"]["status"] == "ready"
        assert final["clarification"]["summary"] == "结论"
        assert final["clarification"]["writeBackStatus"] == "skipped"
        assert final["description"].startswith("初始")
        assert "结论" in final["description"]


async def test_chat_clarify_and_cancel_without_stream() -> None:
    async with _store() as store, _client(_server(store)) as client:
        created = await _create(client, title="Chat clarify")
        issue_id = created["id"]
        response = await client.get(f"/api/issues/{issue_id}/chat-clarify")
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        response = await client.post(f"/api/issues/{issue_id}/chat-clarify", json={})
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        response = await client.post(f"/api/issues/{issue_id}/chat-clarify/cancel")
        assert response.status_code == 200
        assert response.json() == {"cancelled": False}


async def test_issue_close_and_reopen_lifecycle() -> None:
    async with _store() as store, _client(_server(store)) as client:
        created = await _create(client, title="Close me")
        issue_id = created["id"]
        response = await client.post(f"/api/issues/{issue_id}/close", json={})
        assert response.status_code == 200
        closed = response.json()
        assert closed["status"] == "closed"
        assert closed["closeSource"] == "manual"
        assert closed["automationState"] == "ignored"
        assert closed.get("deliveryState", "") == ""
        assert closed.get("deliveryMRState", "") == ""
        assert [op["action"] for op in closed["operations"]] == ["create", "close"]
        response = await client.post(f"/api/issues/{issue_id}/close", json={})
        assert response.status_code == 200
        assert [op["action"] for op in response.json()["operations"]] == ["create", "close"]
        response = await client.get("/api/issues?projectId=platform&status=closed")
        assert [item["id"] for item in response.json()] == [issue_id]
        response = await client.get("/api/issues?projectId=platform&status=done")
        assert issue_id not in [item["id"] for item in response.json()]
        response = await client.post(f"/api/issues/{issue_id}/reopen", json={})
        assert response.status_code == 200
        reopened = response.json()
        assert reopened["status"] == "todo"
        assert reopened.get("closeSource", "") == ""
        assert reopened.get("deliveryState", "") == ""
        assert [op["action"] for op in reopened["operations"]] == ["create", "close", "reopen"]
        response = await client.post(f"/api/issues/{issue_id}/reopen", json={})
        assert response.status_code == 409
        assert response.json() == {"error": "工作项尚未完成交付，无需重新打开"}


async def test_issue_close_rejects_active_work_and_settles_terminal_runs() -> None:
    async with _store() as store, _client(_server(store)) as client:
        for status in ("running", "waiting", "queued", "analyzing"):
            issue_id = f"close-{status}"
            clarification = (
                models.ClarificationAssessment(status="analyzing")
                if status == "analyzing"
                else models.ClarificationAssessment()
            )
            await store.issues.put_issue(
                models.Issue(
                    id=issue_id,
                    project_id="platform",
                    title=issue_id,
                    status="backlog",
                    clarification=clarification,
                )
            )
            if status == "queued":
                await store.tasks.put_task(
                    models.Task(id=f"{issue_id}-task", issue_id=issue_id, status="queued")
                )
            elif status != "analyzing":
                await store.runs.put_run(models.Run(id=f"{issue_id}-run", status=status))
                await store.tasks.put_task(
                    models.Task(
                        id=f"{issue_id}-task",
                        issue_id=issue_id,
                        run_id=f"{issue_id}-run",
                        status=status,
                    )
                )
            detail = await client.get(f"/api/issues/{issue_id}")
            assert detail.status_code == 200
            assert detail.json()["issue"]["closureAllowed"] is False
            response = await client.post(f"/api/issues/{issue_id}/close", json={})
            assert response.status_code == 409
            stored = await store.issues.issue(issue_id)
            assert stored.status == "backlog"
            assert stored.close_source == ""
        for status, task_status in (
            ("failed", "failed"),
            ("cancelled", "cancelled"),
            ("succeeded", "completed"),
        ):
            issue_id = f"close-{status}"
            await store.issues.put_issue(
                models.Issue(id=issue_id, project_id="platform", title=issue_id, status="backlog")
            )
            await store.runs.put_run(models.Run(id=f"{issue_id}-run", status=status))
            await store.tasks.put_task(
                models.Task(
                    id=f"{issue_id}-task",
                    issue_id=issue_id,
                    run_id=f"{issue_id}-run",
                    status=task_status,
                )
            )
            response = await client.post(f"/api/issues/{issue_id}/close", json={})
            assert response.status_code == 200, response.text
            stored = await store.issues.issue(issue_id)
            assert stored.status == "closed"
            assert stored.close_source == "manual"
        await store.issues.put_issue(
            models.Issue(id="close-settle", project_id="platform", title="settle", status="backlog")
        )
        await store.runs.put_run(models.Run(id="close-settle-run", status="succeeded"))
        await store.tasks.put_task(
            models.Task(
                id="close-settle-task",
                issue_id="close-settle",
                run_id="close-settle-run",
                status="running",
            )
        )
        response = await client.post("/api/issues/close-settle/close", json={})
        assert response.status_code == 200, response.text


async def test_delete_issue_blocked_by_clarification_then_deletes() -> None:
    async with _store() as store, _client(_server(store)) as client:
        await store.issues.put_issue(
            models.Issue(
                id="delete-api",
                project_id="platform",
                title="delete",
                status="backlog",
                clarification=models.ClarificationAssessment(status="analyzing"),
            )
        )
        for query in ("", "?force=true"):
            response = await client.delete("/api/issues/delete-api" + query)
            assert response.status_code == 409
            payload = response.json()
            assert payload["deletionBlock"]["code"] == "clarifying"
            assert payload["error"] == "正在澄清，请先停止澄清后再删除"
        stored = await store.issues.issue("delete-api")
        stored.clarification.status = ""
        await store.issues.put_issue(stored)
        response = await client.delete("/api/issues/delete-api")
        assert response.status_code == 204
        assert response.content == b""
        response = await client.get("/api/issues/delete-api")
        assert response.status_code == 404
        assert response.json() == {"error": "issue not found"}


async def test_delete_issue_history_requires_force_and_cleans_runs() -> None:
    async with _store() as store:
        engine = FakeEngine(store)
        async with _client(_server(store, engine=engine)) as client:
            await store.issues.put_issue(
                models.Issue(
                    id="force-del",
                    project_id="platform",
                    title="history",
                    status="backlog",
                    clarification=models.ClarificationAssessment(summary="summary"),
                )
            )
            await store.issues.put_comment(
                models.IssueComment(id="force-del-comment", issue_id="force-del", body="comment")
            )
            for run_id, status in (("force-del-failed", "failed"), ("force-del-cancelled", "cancelled")):
                await store.tasks.put_task(
                    models.Task(id=run_id, issue_id="force-del", run_id=run_id, status=status)
                )
                await store.runs.put_run(
                    models.Run(
                        id=run_id,
                        status=status,
                        execution_context=models.TelemetryContext(issue_id="force-del", task_id=run_id),
                    )
                )
            detail = await client.get("/api/issues/force-del")
            viewed = detail.json()["issue"]
            assert viewed["deletionAllowed"] is True
            assert viewed["deletionRequiresForce"] is True
            assert viewed.get("deletionBlock") is None
            listed = await client.get("/api/issues")
            assert len(listed.json()) == 1
            assert listed.json()[0]["deletionRequiresForce"] is True
            response = await client.delete("/api/issues/force-del")
            assert response.status_code == 409
            assert response.json() == {
                "deletionRequiresForce": True,
                "error": "需求已有执行记录或已完成，请确认强制删除",
            }
            await store.runs.put_run(
                models.Run(
                    id="force-del-waiting",
                    status="waiting",
                    execution_context=models.TelemetryContext(issue_id="force-del"),
                )
            )
            response = await client.delete("/api/issues/force-del?force=true")
            assert response.status_code == 409
            assert response.json()["deletionBlock"]["runId"] == "force-del-waiting"
            await store.runs.put_run(
                models.Run(
                    id="force-del-waiting",
                    status="cancelled",
                    execution_context=models.TelemetryContext(issue_id="force-del"),
                )
            )
            response = await client.delete("/api/issues/force-del?force=true")
            assert response.status_code == 204, response.text
            assert await store.issues.issue("force-del") is None
            assert await store.issues.comments("force-del") == []
            assert sorted(engine.deleted) == [
                "force-del-cancelled",
                "force-del-failed",
                "force-del-waiting",
            ]
            assert await store.runs.run("force-del-failed") is None
            assert await store.tasks.task("force-del-failed") is None


async def test_issue_dispatch_preflight_and_dispatch() -> None:
    async with _store() as store:
        engine = FakeEngine(store)
        async with _client(_server(store, engine=engine)) as client:
            created = await _create(client, title="Dispatch me")
            issue_id = created["id"]
            response = await client.post(f"/api/issues/{issue_id}/dispatch-preflight", json={})
            assert response.status_code == 200
            assert response.headers["cache-control"] == "private, no-store"
            payload = response.json()
            assert payload["workflowId"] == "requirement-development-production"
            assert payload["repositories"] == ["repo-a"]
            engine.preflight_error = "docker 不可用"
            response = await client.post(f"/api/issues/{issue_id}/dispatch-preflight", json={})
            assert response.status_code == 200
            assert response.json()["blocker"] == "docker 不可用"
            engine.preflight_error = None
            response = await client.post(
                f"/api/issues/{issue_id}/dispatch",
                json={"clarification": "x" * 16385},
            )
            assert response.status_code == 400
            assert response.json() == {
                "error": "clarification 不能超过 16384 字节，请只保留确认的结论和答复"
            }
            response = await client.post(f"/api/issues/{issue_id}/dispatch", json={})
            assert response.status_code == 201, response.text
            task = response.json()
            assert task["issueId"] == issue_id
            assert task["workflowId"] == "requirement-development-production"
            assert task["runId"] == "run-dispatch-1"
            assert task["status"] == "queued"
            assert task["dispatchMode"] == "primary"
            assert task["triggerOrigin"] == "manual"
            detail = await client.get(f"/api/issues/{issue_id}")
            assert detail.json()["issue"]["status"] == "in_progress"
            response = await client.post(f"/api/issues/{issue_id}/dispatch", json={})
            assert response.status_code == 409
            assert response.json() == {
                "error": "该需求的这条 LOOP 已经跑过，如需重新执行请明确选择重新运行"
            }
            response = await client.post(
                f"/api/issues/{issue_id}/dispatch",
                json={"rerun": True, "clarification": "补充"},
            )
            assert response.status_code == 201, response.text
            rerun = response.json()
            assert rerun["dispatchMode"] == "rerun"
            assert rerun["runId"] == "run-dispatch-2"
            assert len(engine.started) == 2


async def test_issue_sops_get_update_and_unknown_playbook() -> None:
    async with _store() as store:
        engine = FakeEngine(store)
        async with _client(_server(store, engine=engine)) as client:
            created = await _create(client, title="SOP issue")
            issue_id = created["id"]
            response = await client.get(f"/api/issues/{issue_id}/sops")
            assert response.status_code == 200
            payload = response.json()
            assert list(payload.keys()) == ["bindings", "playbookId", "playbooks"]
            assert payload["playbookId"] == "default"
            assert payload["playbooks"][0]["id"] == "default"
            assert payload["bindings"][0]["workflowId"] == "requirement-development-production"
            response = await client.put(
                f"/api/issues/{issue_id}/sops",
                json={"playbookId": "missing"},
            )
            assert response.status_code == 400
            assert response.json() == {"error": "未知的需求套餐"}
            response = await client.put(
                f"/api/issues/{issue_id}/sops",
                json={"bindings": [{"workflowId": "missing-workflow", "order": 1}]},
            )
            assert response.status_code == 400
            assert "不存在" in response.json()["error"]
            response = await client.put(
                f"/api/issues/{issue_id}/sops",
                json={"playbookId": "default"},
            )
            assert response.status_code == 200
            assert response.json()["playbookId"] == "default"
            response = await client.post(
                "/api/issues",
                json={
                    "projectId": "platform",
                    "title": "No SOP",
                    "kind": "requirement",
                    "sopMode": "none",
                },
            )
            assert response.status_code == 200, response.text
            no_sop = response.json()
            assert no_sop["sopMode"] == "none"
            assert not no_sop.get("workflowId")
            assert no_sop["automationState"] == "ignored"
            response = await client.post(f"/api/issues/{no_sop['id']}/dispatch", json={})
            assert response.status_code == 400
            assert response.json() == {"error": "该需求不使用 LOOP，请先选择要运行的 LOOP"}


async def test_issue_requirement_snapshot_and_resync_tapd() -> None:
    async with _store() as store:
        async with _client(_server(store)) as client:
            created = await _create(client, title="Requirement snapshot")
            response = await client.get(f"/api/issues/{created['id']}/requirement")
            assert response.status_code == 200
            snapshot = response.json()
            assert list(snapshot.keys()) == ["issue", "overall", "lanes", "stages"]
            assert snapshot["issue"]["id"] == created["id"]
            response = await client.get("/api/issues/missing/requirement")
            assert response.status_code == 404
            assert response.json() == {"error": "issue not found"}
            response = await client.post(f"/api/issues/{created['id']}/resync-tapd", json={})
            assert response.status_code == 400
            assert response.json() == {"error": "仅 TAPD 来源的需求支持重新同步"}
            await store.issues.put_issue(
                models.Issue(
                    id="tapd-existing",
                    project_id="platform",
                    title="TAPD ticket",
                    source="tapd",
                    external_ref=models.ExternalRef(source="tapd", external_id="123"),
                )
            )
            response = await client.post("/api/issues/tapd-existing/resync-tapd", json={})
            assert response.status_code == 400
            assert response.json() == {"error": "TAPD 同步未配置"}
        sync = FakeSync(store)
        async with _client(_server(store, sync=sync)) as client:
            response = await client.post("/api/issues/tapd-existing/resync-tapd", json={})
            assert response.status_code == 200, response.text
            updated = response.json()
            assert updated["title"] == "Synced title"
            assert [op["action"] for op in updated["operations"]] == ["resync-tapd"]
            assert updated["operations"][0]["detail"] == "从 TAPD 重新同步需求内容"
            assert sync.resynced == ["tapd-existing"]


async def test_issue_routes_enforce_project_permissions(monkeypatch: Any) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        await store.users.put_user(models.User(id=2, login_name="outsider"))
        await store.issues.put_issue(
            models.Issue(id="secure-issue", project_id="platform", title="Secure", status="backlog")
        )
        outsider = AuthUser(id=2, login_name="outsider")
        server = _server(
            store,
            auth_client=FakeAuthClient({"owner": OWNER, "outsider": outsider}),
        )
        async with _client(server) as client:
            response = await client.get("/api/issues/secure-issue")
            assert response.status_code == 401
            response = await client.get("/api/issues/secure-issue/images/missing")
            assert response.status_code == 401
            response = await client.get("/api/issues/secure-issue", headers=_headers("outsider"))
            assert response.status_code == 403
            assert response.json() == {
                "error": "只有项目成员、项目 Owner 或平台管理员可以查看该项目的内容"
            }
            response = await client.post(
                "/api/issues",
                json={"projectId": "platform", "title": "Forbidden", "kind": "requirement"},
                headers=_headers("outsider"),
            )
            assert response.status_code == 403
            assert response.json() == {
                "error": "只有项目成员、项目 Owner 或平台管理员可以修改该项目的内容"
            }
            response = await client.post(
                "/api/issues/secure-issue/close",
                json={},
                headers=_headers("outsider"),
            )
            assert response.status_code == 403
            response = await client.get("/api/issues/secure-issue", headers=_headers("owner"))
            assert response.status_code == 200
            response = await client.get("/api/issues", headers=_headers("outsider"))
            assert response.status_code == 200
            assert response.json() == []
            response = await client.post(
                "/api/issues",
                json={"projectId": "platform", "title": "Allowed", "kind": "requirement"},
                headers=_headers("owner"),
            )
            assert response.status_code == 200
            response = await client.patch("/api/issues/secure-issue", headers=_headers("owner"))
            assert response.status_code == 404
            assert response.headers["content-type"].startswith("text/plain")


async def test_import_tapd_validates_input() -> None:
    async with _store() as store, _client(_server(store)) as client:
        response = await client.post("/api/issues/import-tapd", json={})
        assert response.status_code == 400
        assert response.json() == {"error": "projectId and url are required"}
        response = await client.post(
            "/api/issues/import-tapd",
            json={"projectId": "platform", "url": "not-a-url"},
        )
        assert response.status_code == 400
        assert response.json() == {
            "error": "无法识别 TAPD 链接，请粘贴需求详情链接（可包含标题）"
        }
        response = await client.post(
            "/api/issues/import-tapd",
            json={
                "projectId": "missing",
                "url": "https://www.tapd.cn/123/prong/stories/view/456",
            },
        )
        assert response.status_code == 400
        assert response.json() == {"error": "project not found"}