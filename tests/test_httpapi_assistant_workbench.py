"""Tests for assistant_workbench."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from hhcortex.domain import models
from hhcortex.httpapi import assistant_workbench as wb
from hhcortex.httpapi import auth_context
from hhcortex.httpapi import server as server_module
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.space_artifacts import load_workbench_attachment
from hhcortex.repo import open_test

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000000020001e221bc330000000049454e44ae426082"
)


async def _auth_user(store: Any, login: str) -> Any:
    user = await store.users.user_by_login_name(login)
    return auth_context.domain_user_to_auth(user)


def _request(
    method: str = "GET",
    path: str = "/",
    query: str = "",
    body: bytes = b"",
    user: Any = None,
    path_params: dict[str, str] | None = None,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    raw_headers = list(headers or [])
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
        auth_context.set_request_user(scope, user)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def _multipart(fields: dict[str, str], filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = "----hhcortexworkbenchtests"
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
        ).encode()
        + data
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


async def _fixture(monkeypatch: Any, tmp_path: Any) -> tuple[Any, Any, Any, Any, Any]:
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(tmp_path))
    store = await open_test()
    try:
        await store.users.put_user(models.User(login_name="workbench-owner"))
        owner = await store.users.user_by_login_name("workbench-owner")
        await store.users.put_user(models.User(login_name="read-only-viewer"))
        viewer = await store.users.user_by_login_name("read-only-viewer")
        project = models.Project(
            id="workbench",
            name="Workbench",
            owner_id=owner.id,
            members=[models.ProjectMember(user_id=viewer.id, role="viewer")],
        )
        await store.projects.put_project(project)
        await store.runs.put_run(
            models.Run(
                id="viewer-run",
                status="waiting",
                execution_context=models.TelemetryContext(project_id="workbench"),
                workflow_snapshot=models.WorkflowDefinition(collaboration_mode="group"),
                nodes={},
            )
        )
        server = server_module.new_server(store)
        handler = AssistantHandlers(server)
        return store, owner, viewer, server, handler
    except Exception:
        await store.close()
        raise


def _json_response(response: Any) -> Any:
    return json.loads(response.body.decode("utf-8"))


# ---------------------------------------------------------------------------
# Pure helpers


def test_sort_assistant_references_orders_by_name_type_id() -> None:
    refs = [
        models.AssistantReference(type="skill", id="b", name="deploy"),
        models.AssistantReference(type="agent", id="z", name="deploy"),
        models.AssistantReference(type="skill", id="a", name="deploy"),
        models.AssistantReference(type="agent", id="x", name="build"),
    ]
    wb.sort_assistant_references(refs)
    assert [f"{r.name}/{r.type}/{r.id}" for r in refs] == [
        "build/agent/x",
        "deploy/agent/z",
        "deploy/skill/a",
        "deploy/skill/b",
    ]


def test_page_assistant_references_clamps_offset_and_reports_next() -> None:
    refs = [models.AssistantReference(id=chr(ord("a") + i)) for i in range(5)]
    cases = [
        (0, 2, "ab", 2),
        (2, 2, "cd", 4),
        (4, 2, "e", 0),
        (-3, 2, "ab", 2),
        (9, 2, "", 0),
        (0, 5, "abcde", 0),
    ]
    for offset, size, ids, next_offset in cases:
        page, nxt = wb.page_assistant_references(refs, offset, size)
        assert "".join(ref.id for ref in page) == ids
        assert nxt == next_offset


def test_workflow_kind_query_matches_loop_aliases() -> None:
    for query in ("sop", "sop", "loops", "loop", "\u6d41\u7a0b", "\u5de5\u4f5c\u6d41\u7a0b"):
        assert wb.workflow_kind_query(query.lower())
    assert not wb.workflow_kind_query("agent")
    assert wb.workflow_visible_to_project(
        models.WorkflowDefinition(id="g", generic=True), "workbench"
    )
    assert wb.workflow_visible_to_project(
        models.WorkflowDefinition(id="s", shared=True, project_id="other"), "workbench"
    )
    assert not wb.workflow_visible_to_project(
        models.WorkflowDefinition(id="p", project_id="other"), "workbench"
    )
    assert wb.workbench_project_allows_user(models.Project(), 99, False)
    assert not wb.workbench_project_allows_user(
        models.Project(owner_id=1), 2, False
    )


def test_pptx_becomes_in_chat_slides() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "ppt/slides/slide2.xml",
            "<p:sld><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>\u7b2c\u4e8c\u9875</a:t></a:r></a:p>"
            "<a:p><a:r><a:t>\u8981\u70b9</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            "<p:sld><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>\u5c01\u9762</a:t></a:r></a:p>"
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        )
    slides = wb.pptx_slides(buf.getvalue())
    assert slides == "\u5c01\u9762\n---\n\u7b2c\u4e8c\u9875\n\u8981\u70b9"
    got = wb.preview_slides_message(
        "PPT \u5df2\u4e0a\u4f20\u5230\u4f60\u7684\u8d44\u6599\u5e93\uff1a[\u70b9\u51fb\u6253\u5f00](https://www.workbuddy.cn/space/d/abc)",
        slides,
    )
    assert "workbuddy" not in got and "```slides" in got and "\u5c01\u9762" in got


def test_strip_local_media_paths_keeps_the_sentence() -> None:
    text = (
        "\u56fe\u7247\u5df2\u7ecf\u597d\u4e86\u3002\n"
        "**\u6587\u4ef6\u4f4d\u7f6e**\uff1a`/root/.agentflow/assistant/9101/ws/generated-images/"
        "A_modern_personal_website_home_2026-10-26T06-54-47.png`\n"
        "\u9700\u8981\u6211\u6539\u914d\u8272\u5417\uff1f"
    )
    got = wb.strip_local_media_paths(text)
    assert "/root/" not in got and "\u6587\u4ef6\u4f4d\u7f6e" not in got and "\u9700\u8981\u6211\u6539\u914d\u8272\u5417" in got
    assert "https" in wb.strip_local_media_paths("\u770b\u8fd9\u5f20 https://cdn.example.com/a.png")


def test_run_node_and_task_reference_helpers() -> None:
    run = models.Run(
        id="run-1",
        workflow_id="wf-1",
        status="running",
        workflow_snapshot=models.WorkflowDefinition(
            name="Workflow", nodes=[models.WorkflowNode(id="n", agent_id="agent-1")]
        ),
        execution_context=models.TelemetryContext(project_id="workbench", issue_id="issue-1"),
        nodes={},
        repositories=[models.RepositoryContext(repository_id="repo-1", name="Repo")],
    )
    assert wb.run_node_agent_id(run, "n") == "agent-1"
    assert wb.run_node_agent_id(run, "missing") == ""
    assert wb.task_workbench_reference_allowed(run, "agent", "agent-1")
    assert not wb.task_workbench_reference_allowed(run, "agent", "other")
    assert wb.task_workbench_reference_allowed(run, "run", "run-1")
    assert wb.task_workbench_reference_allowed(run, "sop", "wf-1")
    assert wb.task_workbench_reference_allowed(run, "issue", "issue-1")
    assert wb.task_workbench_reference_allowed(run, "repository", "repo-1")
    assert wb.sop_work_branches(
        models.Run(
            repositories=[
                models.RepositoryContext(
                    repository_id="r", name="repo", work_branch="feat/x"
                )
            ]
        )
    ) == "repo:feat/x"
    assert wb.equal_knowledge_ref_slice(
        [models.KnowledgeRef(connector_id="a", mode="all")],
        [models.KnowledgeRef(connector_id="a", mode="all")],
    )
    assert not wb.equal_knowledge_ref_slice(
        [models.KnowledgeRef(connector_id="a", mode="all")],
        [models.KnowledgeRef(connector_id="b", mode="all")],
    )


def test_transcript_attachment_owner_and_valid_attachment_id() -> None:
    session = models.AssistantSession(
        user_id=7,
        messages=[
            models.AssistantMessage(
                role="user", author_id=9, attachments=[models.AssistantAttachment(id="a1")]
            )
        ],
    )
    assert wb.transcript_attachment_owner(session, "a1") == (9, True)
    assert wb.transcript_attachment_owner(session, "missing") == (0, False)
    assert wb.valid_workbench_attachment_id("a" * 32)
    assert not wb.valid_workbench_attachment_id("../../etc/passwd")


# ---------------------------------------------------------------------------
# Routes and attachments


def test_register_routes_and_login_required_over_asgi() -> None:
    async def scenario() -> None:
        store = await open_test()
        try:
            server = server_module.new_server(store)
            wb.register_routes(server)
            templates = {route.template for route in server._routes}
            assert "/api/assistant/attachments" in templates
            assert "/api/assistant/attachments/:id" in templates
            assert "/api/assistant/references" in templates
            app = server_module.create_app(server)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                for method, url in (
                    ("get", "/api/assistant/references"),
                    ("post", "/api/assistant/attachments"),
                    ("get", "/api/assistant/attachments/missing"),
                ):
                    response = await getattr(client, method)(url)
                    assert response.status_code == 401
                    assert response.json().get("error") == "\u8bf7\u5148\u767b\u5f55"
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_attachments_reach_model_and_remain_private(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            owner_auth = await _auth_user(store, "workbench-owner")
            body, content_type = _multipart(
                {"projectId": "workbench"}, "../../design.png", PNG_1X1
            )
            request = _request(
                "POST",
                "/api/assistant/attachments",
                body=body,
                user=owner_auth,
                headers=[(b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode())],
            )
            response = await handler.upload_attachment(request)
            assert response.status_code == 201
            payload = _json_response(response)
            assert payload["name"] == "design.png"
            assert payload["mimeType"] == "image/png"
            assert payload["size"] == len(PNG_1X1)
            ident = payload["id"]
            _record, _path, err = load_workbench_attachment(owner.id, ident)
            assert err is None
            _record, _path, err = load_workbench_attachment(owner.id + 1, ident)
            assert err is not None
            _record, _path, err = load_workbench_attachment(owner.id, "../../etc/passwd")
            assert err is not None

            # Download roundtrip.
            download = _request(
                "GET",
                f"/api/assistant/attachments/{ident}",
                user=owner_auth,
                path_params={"id": ident},
            )
            downloaded = await handler.download_attachment(download)
            assert downloaded.status_code == 200
            assert downloaded.body == PNG_1X1
            assert downloaded.headers.get("x-content-type-options") == "nosniff"
            assert downloaded.headers.get("cache-control") == "private, no-cache"
            assert downloaded.headers.get("etag") == f'"{ident}"'

            # Missing attachment -> 404.
            missing = _request(
                "GET",
                "/api/assistant/attachments/missing",
                user=owner_auth,
                path_params={"id": "missing"},
            )
            missing_resp = await handler.download_attachment(missing)
            assert missing_resp.status_code == 404
            assert _json_response(missing_resp)["error"] == "\u9644\u4ef6\u4e0d\u5b58\u5728"

            # Unauthenticated -> 401.
            anonymous = _request("POST", "/api/assistant/attachments", body=b"")
            assert (await handler.upload_attachment(anonymous)).status_code == 401
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_upload_rejects_unfinished_downloads(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, _owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            owner_auth = await _auth_user(store, "workbench-owner")
            cases = [
                ("report.pdf.crdownload", 400),
                ("Archive.PART ", 400),
                ("metrics.partial", 400),
                ("export.download", 400),
                ("report.crdownload.md", 201),
            ]
            for filename, want in cases:
                body, content_type = _multipart(
                    {"projectId": "workbench"}, filename, b"Milestone document"
                )
                request = _request(
                    "POST",
                    "/api/assistant/attachments",
                    body=body,
                    user=owner_auth,
                    headers=[
                        (b"content-type", content_type.encode()),
                        (b"content-length", str(len(body)).encode()),
                    ],
                )
                response = await handler.upload_attachment(request)
                assert response.status_code == want, (filename, response.body)
                if want == 400:
                    assert "\u5c1a\u672a\u4e0b\u8f7d\u5b8c\u6210" in _json_response(response)["error"]
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_upload_download_edge_cases(monkeypatch: Any, tmp_path: Any) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            owner_auth = await _auth_user(store, "workbench-owner")
            body, content_type = _multipart(
                {"projectId": "workbench"}, "..\\note.txt", b"attachment body"
            )
            request = _request(
                "POST",
                "/api/assistant/attachments",
                body=body,
                user=owner_auth,
                headers=[
                    (b"content-type", content_type.encode()),
                    (b"content-length", str(len(body)).encode()),
                ],
            )
            response = await handler.upload_attachment(request)
            assert response.status_code == 201
            saved = _json_response(response)
            assert saved["name"] == "note.txt"
            assert saved["mimeType"] == "text/plain; charset=utf-8"

            download = _request(
                "GET",
                f"/api/assistant/attachments/{saved['id']}",
                user=owner_auth,
                path_params={"id": saved["id"]},
            )
            downloaded = await handler.download_attachment(download)
            assert downloaded.status_code == 200
            assert downloaded.body == b"attachment body"
            assert downloaded.headers.get("cache-control") == "private, no-store"

            # Unsupported project -> 403.
            forbidden = _request(
                "POST",
                "/api/assistant/attachments",
                body=body,
                user=await _auth_user(store, "read-only-viewer"),
                headers=[
                    (b"content-type", content_type.encode()),
                    (b"content-length", str(len(body)).encode()),
                ],
            )
            # Viewer is a member of workbench, so use a missing project instead.
            body2, ct2 = _multipart({"projectId": "missing"}, "a.txt", b"data")
            forbidden = _request(
                "POST",
                "/api/assistant/attachments",
                body=body2,
                user=owner_auth,
                headers=[(b"content-type", ct2.encode()), (b"content-length", str(len(body2)).encode())],
            )
            assert (await handler.upload_attachment(forbidden)).status_code == 403
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_upload_validations(monkeypatch: Any, tmp_path: Any) -> None:
    async def scenario() -> None:
        store, _owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            owner_auth = await _auth_user(store, "workbench-owner")
            # Empty file -> 400.
            body, content_type = _multipart({"projectId": "workbench"}, "empty.txt", b"")
            request = _request(
                "POST",
                "/api/assistant/attachments",
                body=body,
                user=owner_auth,
                headers=[
                    (b"content-type", content_type.encode()),
                    (b"content-length", str(len(body)).encode()),
                ],
            )
            response = await handler.upload_attachment(request)
            assert response.status_code == 400
            assert _json_response(response)["error"] == "\u4e0d\u80fd\u4e0a\u4f20\u7a7a\u6587\u4ef6"

            # Missing file field -> 400.
            boundary = "----emptyform"
            raw = (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"projectId\"\r\n\r\nworkbench\r\n"
                f"--{boundary}--\r\n"
            ).encode()
            request = _request(
                "POST",
                "/api/assistant/attachments",
                body=raw,
                user=owner_auth,
                headers=[
                    (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
                    (b"content-length", str(len(raw)).encode()),
                ],
            )
            response = await handler.upload_attachment(request)
            assert response.status_code == 400
            assert _json_response(response)["error"] == "\u8bf7\u9009\u62e9\u6587\u4ef6"
        finally:
            await store.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# References picker and context


def test_workbench_references_are_scoped_and_roles_become_subagents(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
        store, owner, viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            await store.catalog.put_agent(
                models.AgentDefinition(id="dev", name="\u5f00\u53d1", project_id="workbench", prompt="\u5206\u6790\u8bbe\u8ba1")
            )
            await store.catalog.put_agent(
                models.AgentDefinition(id="qa", name="\u6d4b\u8bd5", project_id="workbench", prompt="\u8865\u6d4b\u8bd5")
            )
            await store.projects.put_project(models.Project(id="private", name="Private", owner_id=999))
            await store.issues.put_issue(
                models.Issue(id="foreign", title="Private", project_id="private")
            )
            owner_auth = await _auth_user(store, "workbench-owner")
            viewer_auth = await _auth_user(store, "read-only-viewer")
            request = _request("POST", "/", user=owner_auth)
            req = SimpleNamespace(
                project_id="workbench",
                approval_mode="auto",
                run_id="",
                session_id="",
                language="zh",
                model="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="\u5148\u6d4b",
                        references=[models.AssistantReference(type="agent", id="qa")],
                        attachments=[],
                    ),
                    SimpleNamespace(role="assistant", content="\u597d", references=[], attachments=[]),
                    SimpleNamespace(
                        role="user",
                        content="\u5206\u6790",
                        references=[
                            models.AssistantReference(type="agent", id="dev", name="\u4f2a\u9020\u540d\u79f0"),
                            models.AssistantReference(type="agent", id="qa"),
                        ],
                        attachments=[],
                    ),
                ],
            )
            await handler.prepare_workbench_context(request, req, owner)
            assert len(req.roles) == 2
            assert "\u300c\u5f00\u53d1\u300d\u2192 role-dev" in req.context_text
            assert "\u300c\u6d4b\u8bd5\u300d\u2192 role-qa" in req.context_text
            assert req.messages[2].references[0].name == "\u5f00\u53d1"

            # Cross-project reference rejected.
            req.messages = req.messages[2:]
            req.messages[0].references = [models.AssistantReference(type="issue", id="foreign")]
            with pytest.raises(PermissionError):
                await handler.prepare_workbench_context(request, req, owner)

            # Non-member project rejected.
            req.project_id = "private"
            with pytest.raises(PermissionError):
                await handler.prepare_workbench_context(request, req, owner)

            # Viewer keeps read access but cannot prepare execution context.
            assert await handler.workbench_project_allowed(request, "workbench", viewer.id)
            viewer_req = SimpleNamespace(
                project_id="workbench",
                run_id="viewer-run",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[SimpleNamespace(role="user", content="modify", references=[], attachments=[])],
            )
            viewer_request = _request("POST", "/", user=viewer_auth)
            with pytest.raises(PermissionError):
                await handler.prepare_workbench_context(viewer_request, viewer_req, viewer)
            owner_req = SimpleNamespace(
                project_id="workbench",
                run_id="viewer-run",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[SimpleNamespace(role="user", content="modify", references=[], attachments=[])],
            )
            await handler.prepare_workbench_context(request, owner_req, owner)
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_run_context_is_not_changed_by_mention(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            for rid in ("one", "two"):
                await store.runs.put_run(
                    models.Run(
                        id=rid,
                        status="waiting",
                        execution_context=models.TelemetryContext(project_id="workbench"),
                        nodes={},
                    )
                )
            owner_auth = await _auth_user(store, "workbench-owner")
            request = _request("POST", "/", user=owner_auth)
            req = SimpleNamespace(
                project_id="workbench",
                run_id="one",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="\u5bf9\u7167",
                        references=[models.AssistantReference(type="run", id="two")],
                        attachments=[],
                    )
                ],
            )
            with pytest.raises(ValueError):
                await handler.prepare_workbench_context(request, req, owner)
            req.messages[0].references[0].id = "one"
            await handler.prepare_workbench_context(request, req, owner)
            assert req.run_id == "one"
            assert '"id":"one"' in req.context_text
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_references_global_scope_pages_sorted(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, _owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            owner_auth = await _auth_user(store, "workbench-owner")
            total = wb.WORKBENCH_REFERENCE_PAGE_SIZE + 5
            for i in range(total - 1, -1, -1):
                name = f"pagecase-{i:02d}"
                if i % 2 == 0:
                    await store.catalog.put_agent(
                        models.AgentDefinition(id=name, project_id="workbench", name=name)
                    )
                else:
                    await store.catalog.put_skill(
                        models.SkillDefinition(id=name, project_id="workbench", name=name)
                    )

            async def page(offset: int) -> tuple[list[str], int]:
                request = _request(
                    "GET",
                    "/api/assistant/references",
                    query=f"scope=all&q=pagecase&offset={offset}",
                    user=owner_auth,
                )
                response = await handler.workbench_references(request)
                assert response.status_code == 200
                data = _json_response(response)
                return [item["id"] for item in data["items"]], data["nextOffset"]

            first_items, next_offset = await page(0)
            expected_first = [f"pagecase-{i:02d}" for i in range(wb.WORKBENCH_REFERENCE_PAGE_SIZE)]
            assert first_items == expected_first
            assert next_offset == wb.WORKBENCH_REFERENCE_PAGE_SIZE
            last_items, last_next = await page(next_offset)
            assert last_items == [f"pagecase-{i:02d}" for i in range(wb.WORKBENCH_REFERENCE_PAGE_SIZE, total)]
            assert last_next == 0
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_references_kind_query_and_typed_lookup(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, _owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            owner_auth = await _auth_user(store, "workbench-owner")
            await store.projects.put_project(
                models.Project(id="other", name="Other", owner_id=store.users and 1)
            )
            owner = await store.users.user_by_login_name("workbench-owner")
            project = await store.projects.project("other")
            project.owner_id = owner.id
            await store.projects.put_project(project)
            for wf in (
                models.WorkflowDefinition(id="kind-backend", name="\u540e\u7aef\u4ea4\u4ed8", project_id="workbench"),
                models.WorkflowDefinition(id="kind-review", name="\u9700\u6c42\u8bc4\u5ba1", project_id="workbench"),
                models.WorkflowDefinition(id="kind-other", name="\u522b\u7684\u9879\u76ee\u4ea4\u4ed8", project_id="other"),
            ):
                await store.catalog.put_workflow(wf)
            await store.catalog.put_agent(
                models.AgentDefinition(id="kind-agent", project_id="workbench", name="\u8bc4\u5ba1\u89d2\u8272")
            )

            for query in ("SOP", "sop", "loops", "%E6%B5%81%E7%A8%8B", "%20Sop%20"):
                request = _request(
                    "GET",
                    "/api/assistant/references",
                    query=f"projectId=workbench&q={query}",
                    user=owner_auth,
                )
                response = await handler.workbench_references(request)
                assert response.status_code == 200
                refs = _json_response(response)
                assert all(ref["type"] == "sop" for ref in refs)
                ids = {ref["id"] for ref in refs}
                assert "kind-backend" in ids and "kind-review" in ids
                assert "kind-other" not in ids

            request = _request(
                "GET",
                "/api/assistant/references",
                query="projectId=workbench&type=agent&q=sop",
                user=owner_auth,
            )
            response = await handler.workbench_references(request)
            assert response.status_code == 200 and response.body == b"[]"

            for wf in (
                models.WorkflowDefinition(id="sop-lookup-1", name="\u540e\u7aef\u4ea4\u4ed8 LOOP", project_id="workbench"),
                models.WorkflowDefinition(id="sop-lookup-2", name="\u522b\u7684\u9879\u76ee LOOP", project_id="other"),
            ):
                await store.catalog.put_workflow(wf)
            await store.catalog.put_agent(
                models.AgentDefinition(id="sop-lookup-1-agent", project_id="workbench", name="\u540c\u540d\u524d\u7f00\u89d2\u8272")
            )

            async def lookup(typ: str, q: str) -> list[dict[str, Any]]:
                req = _request(
                    "GET",
                    "/api/assistant/references",
                    query=f"projectId=workbench&type={typ}&q={q}",
                    user=owner_auth,
                )
                resp = await handler.workbench_references(req)
                assert resp.status_code == 200
                return _json_response(resp)

            got = await lookup("sop", "sop-lookup-1")
            assert len(got) == 1 and got[0]["id"] == "sop-lookup-1"
            assert got[0]["name"] == "\u540e\u7aef\u4ea4\u4ed8 LOOP"
            assert await lookup("sop", "sop-lookup-2") == []
            got_agent = await lookup("agent", "sop-lookup-1")
            assert len(got_agent) == 1 and got_agent[0]["type"] == "agent"

            # Forbidden project and run scoping.
            viewer_auth = await _auth_user(store, "read-only-viewer")
            missing = _request(
                "GET", "/api/assistant/references", query="projectId=missing", user=viewer_auth
            )
            assert (await handler.workbench_references(missing)).status_code == 403
            bad_run = _request(
                "GET",
                "/api/assistant/references",
                query="projectId=workbench&runId=missing",
                user=owner_auth,
            )
            assert (await handler.workbench_references(bad_run)).status_code == 403
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_mentioned_sop_dispatch_guidance(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            await store.catalog.put_workflow(
                models.WorkflowDefinition(id="wf-kb-audit", name="\u77e5\u8bc6\u5e93\u9a8c\u6536 SOP", project_id="workbench")
            )
            owner_auth = await _auth_user(store, "workbench-owner")
            request = _request("POST", "/", user=owner_auth)
            req = SimpleNamespace(
                project_id="workbench",
                run_id="",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="\u6309 @\u77e5\u8bc6\u5e93\u9a8c\u6536 SOP \u6267\u884c\u4e00\u6b21\u9a8c\u6536",
                        references=[models.AssistantReference(type="sop", id="wf-kb-audit")],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, req, owner)
            for want in (
                "\u7528\u6237\u672c\u8f6e @ \u4e86 SOP",
                "wf-kb-audit",
                "runs_start",
                "\u4e25\u7981\u5728\u5f53\u524d\u5bf9\u8bdd\u5185\u76f4\u63a5\u4ee3\u8dd1 SOP",
            ):
                assert want in req.context_text, want

            await store.runs.put_run(
                models.Run(
                    id="run-active",
                    workflow_id="wf-kb-audit",
                    status="running",
                    execution_context=models.TelemetryContext(project_id="workbench"),
                    nodes={},
                )
            )
            run_req = SimpleNamespace(
                project_id="workbench",
                run_id="run-active",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="\u89e3\u91ca\u4e0b @\u77e5\u8bc6\u5e93\u9a8c\u6536 SOP",
                        references=[models.AssistantReference(type="sop", id="wf-kb-audit")],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, run_req, owner)
            assert "\u4e25\u7981\u5728\u5f53\u524d\u5bf9\u8bdd\u5185\u76f4\u63a5\u4ee3\u8dd1 SOP" not in run_req.context_text
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workbench_issue_bound_sop_guidance_and_visibility(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            await store.catalog.put_agent(
                models.AgentDefinition(id="agent-kb", name="\u9a8c\u6536\u5458", project_id="workbench")
            )
            await store.catalog.put_workflow(
                models.WorkflowDefinition(
                    id="wf-issue-bound",
                    name="\u77e5\u8bc6\u5e93\u9a8c\u6536sop",
                    project_id="workbench",
                    nodes=[
                        models.WorkflowNode(id="n1", name="\u9a8c\u6536\u8282\u70b9", type="agent", agent_id="agent-kb")
                    ],
                )
            )
            await store.catalog.put_workflow(
                models.WorkflowDefinition(id="wf-edge-visible", name="\u53ef\u89c1sop", project_id="workbench")
            )
            await store.catalog.put_workflow(
                models.WorkflowDefinition(id="wf-edge-foreign-private", name="\u5916\u9879\u76ee\u79c1\u6709sop", project_id="other-project")
            )
            for issue in (
                models.Issue(id="issue-bound", project_id="workbench", title="\u4e0a\u7ebf\u68c0\u67e5\u6e05\u5355", workflow_id="wf-issue-bound"),
                models.Issue(id="issue-edge-foreign-sop", project_id="workbench", title="\u7ed1\u5b9a\u5916\u9879\u76ee\u79c1\u6709SOP", workflow_id="wf-edge-foreign-private"),
                models.Issue(id="issue-edge-a", project_id="workbench", title="\u9700\u6c42A", workflow_id="wf-edge-visible"),
                models.Issue(id="issue-edge-b", project_id="workbench", title="\u9700\u6c42B", workflow_id="wf-edge-visible"),
            ):
                await store.issues.put_issue(issue)
            owner_auth = await _auth_user(store, "workbench-owner")
            request = _request("POST", "/", user=owner_auth)

            # workbenchReference exposes workflowId/workflowName for a visible bound SOP.
            canonical, text = await handler.accessible_workbench_reference(
                request, owner.id, models.AssistantReference(type="issue", id="issue-bound"), "workbench"
            )
            assert '"workflowId":"wf-issue-bound"' in text
            assert '"workflowName":"\u77e5\u8bc6\u5e93\u9a8c\u6536sop"' in text
            assert canonical.name == "\u4e0a\u7ebf\u68c0\u67e5\u6e05\u5355"

            # Foreign private SOP metadata must not leak.
            _canonical, foreign_text = await handler.accessible_workbench_reference(
                request,
                owner.id,
                models.AssistantReference(type="issue", id="issue-edge-foreign-sop"),
                "workbench",
            )
            assert "workflowId" not in foreign_text

            req = SimpleNamespace(
                project_id="workbench",
                run_id="",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="@\u4e0a\u7ebf\u68c0\u67e5\u6e05\u5355 \u6709\u4ec0\u4e48\u9700\u8981\u6ce8\u610f\u7684\u5730\u65b9",
                        references=[models.AssistantReference(type="issue", id="issue-bound")],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, req, owner)
            for want in (
                "\u7528\u6237\u672c\u8f6e @ \u7684\u9700\u6c42\u5df2\u7ed1\u5b9a SOP",
                "wf-issue-bound",
                "issues_dispatch",
            ):
                assert want in req.context_text, want

            # Same SOP also directly @-mentioned -> deduplicated direct SOP guidance.
            dup_req = SimpleNamespace(
                project_id="workbench",
                run_id="",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="@\u4e0a\u7ebf\u68c0\u67e5\u6e05\u5355 @\u77e5\u8bc6\u5e93\u9a8c\u6536sop",
                        references=[
                            models.AssistantReference(type="issue", id="issue-bound"),
                            models.AssistantReference(type="sop", id="wf-issue-bound"),
                        ],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, dup_req, owner)
            assert "\u7528\u6237\u672c\u8f6e @ \u4e86 SOP" in dup_req.context_text
            assert "\u7528\u6237\u672c\u8f6e @ \u7684\u9700\u6c42\u5df2\u7ed1\u5b9a SOP" not in dup_req.context_text

            # Foreign private SOP -> no workflow metadata, no guidance.
            foreign_req = SimpleNamespace(
                project_id="workbench",
                run_id="",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="@\u7ed1\u5b9a\u5916\u9879\u76ee\u79c1\u6709SOP",
                        references=[models.AssistantReference(type="issue", id="issue-edge-foreign-sop")],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, foreign_req, owner)
            assert "\u7528\u6237\u672c\u8f6e @ \u7684\u9700\u6c42\u5df2\u7ed1\u5b9a SOP" not in foreign_req.context_text

            # Two issues on the same SOP list the SOP once.
            dup_pair = SimpleNamespace(
                project_id="workbench",
                run_id="",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="@\u9700\u6c42A @\u9700\u6c42B",
                        references=[
                            models.AssistantReference(type="issue", id="issue-edge-a"),
                            models.AssistantReference(type="issue", id="issue-edge-b"),
                        ],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, dup_pair, owner)
            assert dup_pair.context_text.count("(id=wf-edge-visible)") == 1

            # Personal conversation -> no issue guidance.
            personal_req = SimpleNamespace(
                project_id="",
                run_id="",
                session_id="",
                language="zh",
                model="",
                approval_mode="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="@\u9700\u6c42A",
                        references=[models.AssistantReference(type="issue", id="issue-edge-a")],
                        attachments=[],
                    )
                ],
            )
            await handler.prepare_workbench_context(request, personal_req, owner)
            assert "\u7528\u6237\u672c\u8f6e @ \u7684\u9700\u6c42\u5df2\u7ed1\u5b9a SOP" not in personal_req.context_text
        finally:
            await store.close()

    asyncio.run(scenario())


class _FakeKnowledgeService:
    def __init__(self, connectors: list[Any]) -> None:
        self._connectors = connectors

    async def list_connectors(self, user_id: int) -> list[Any]:
        return list(self._connectors)


def test_resolve_mentioned_knowledge_refs_for_agent_and_sop(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            conn_a1 = SimpleNamespace(id="conn-a1", enabled=True)
            conn_a2 = SimpleNamespace(id="conn-a2", enabled=True)
            conn_foreign = SimpleNamespace(id="conn-foreign", enabled=True)
            handler.deps = SimpleNamespace(
                knowledgeSvc=_FakeKnowledgeService([conn_a1, conn_a2]),
                repo=store,
            )
            await store.catalog.put_agent(
                models.AgentDefinition(id="agent-kb", name="\u67b6\u6784\u5e08", project_id="workbench", knowledge_base=True)
            )
            await store.catalog.put_workflow(
                models.WorkflowDefinition(
                    id="wf-kb-union",
                    name="\u77e5\u8bc6\u5e93\u5de1\u68c0 SOP",
                    project_id="workbench",
                    nodes=[
                        models.WorkflowNode(
                            id="n1",
                            name="\u67b6\u6784\u8282\u70b9",
                            type="agent",
                            agent_id="agent-kb",
                            knowledge_refs=[
                                models.KnowledgeRef(connector_id=conn_a1.id, mode="allowlist", sources=["arch"]),
                                models.KnowledgeRef(connector_id=conn_foreign.id, mode="all"),
                            ],
                        )
                    ],
                )
            )
            session = models.AssistantSession(id="sess-1", project_id="workbench")
            await store.assistant.put_assistant_session(owner.id, session)

            # Plain message does not mount knowledge.
            refs_plain, changed_plain = await handler.resolve_mentioned_knowledge_refs(
                owner.id,
                "workbench",
                session,
                [SimpleNamespace(role="user", content="\u666e\u901a\u6d88\u606f\u4e0d\u5e26\u5f15\u7528", references=[])],
            )
            assert changed_plain is False and refs_plain == []

            # @SOP unions node ref with role KB toggle connectors.
            refs_sop, changed_sop = await handler.resolve_mentioned_knowledge_refs(
                owner.id,
                "workbench",
                session,
                [
                    SimpleNamespace(
                        role="user",
                        content="\u8bfb\u4e00\u4e0b @\u77e5\u8bc6\u5e93\u5de1\u68c0 SOP",
                        references=[models.AssistantReference(type="sop", id="wf-kb-union")],
                    )
                ],
            )
            assert changed_sop is True and len(refs_sop) == 2
            assert refs_sop[0].connector_id == conn_a1.id
            assert refs_sop[0].mode == "allowlist"
            assert refs_sop[0].sources == ["arch"]
            assert refs_sop[1].connector_id == conn_a2.id
            assert refs_sop[1].mode == "all"

            # Persisting sets KnowledgeRestricted.
            await store.assistant.set_assistant_session_knowledge(owner.id, session.id, refs_sop)
            saved_after = await store.assistant.assistant_session(owner.id, session.id)
            assert saved_after is not None and saved_after.knowledge_restricted
            assert len(saved_after.knowledge_refs) == 2

            # Clear stays cleared on plain message; @Agent mounts all owner connectors.
            await store.assistant.set_assistant_session_knowledge(owner.id, session.id, [])
            cleared = await store.assistant.assistant_session(owner.id, session.id)
            refs_clear, changed_clear = await handler.resolve_mentioned_knowledge_refs(
                owner.id,
                "workbench",
                cleared,
                [SimpleNamespace(role="user", content="\u624b\u52a8\u6e05\u7a7a", references=[])],
            )
            assert changed_clear is False and refs_clear == []
            refs_agent, changed_agent = await handler.resolve_mentioned_knowledge_refs(
                owner.id,
                "workbench",
                cleared,
                [
                    SimpleNamespace(
                        role="user",
                        content="\u8bf7 @\u67b6\u6784\u5e08 \u68c0\u7d22\u77e5\u8bc6\u5e93",
                        references=[models.AssistantReference(type="agent", id="agent-kb")],
                    )
                ],
            )
            assert changed_agent is True and len(refs_agent) == 2
            assert {ref.connector_id for ref in refs_agent} == {"conn-a1", "conn-a2"}

            # workbenchReference metadata exposes knowledgeBase / roleKnowledgeBase.
            _canonical, agent_text = await handler.accessible_workbench_reference(
                _request("GET", "/", user=await _auth_user(store, "workbench-owner")),
                owner.id,
                models.AssistantReference(type="agent", id="agent-kb"),
                "workbench",
            )
            assert '"knowledgeBase":true' in agent_text
            _canonical, sop_text = await handler.accessible_workbench_reference(
                _request("GET", "/", user=await _auth_user(store, "workbench-owner")),
                owner.id,
                models.AssistantReference(type="sop", id="wf-kb-union"),
                "workbench",
            )
            assert '"roleKnowledgeBase"' in sop_text
        finally:
            await store.close()

    asyncio.run(scenario())


def test_resolve_mentioned_knowledge_refs_for_issue_bound_sop(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            conn = SimpleNamespace(id="conn-issue", enabled=True)
            handler.deps = SimpleNamespace(
                knowledgeSvc=_FakeKnowledgeService([conn]),
                repo=store,
            )
            await store.catalog.put_agent(
                models.AgentDefinition(id="agent-issue-kb", name="\u77e5\u8bc6\u5e93\u9a8c\u6536\u5458", project_id="workbench")
            )
            await store.catalog.put_workflow(
                models.WorkflowDefinition(
                    id="wf-issue-bound",
                    name="\u77e5\u8bc6\u5e93\u9a8c\u6536sop",
                    project_id="workbench",
                    nodes=[
                        models.WorkflowNode(
                            id="n1",
                            name="\u9a8c\u6536\u8282\u70b9",
                            type="agent",
                            agent_id="agent-issue-kb",
                            knowledge_refs=[models.KnowledgeRef(connector_id=conn.id, mode="all")],
                        )
                    ],
                )
            )
            await store.catalog.put_workflow(
                models.WorkflowDefinition(
                    id="wf-edge-role-toggle",
                    name="\u89d2\u8272\u5168\u91cfsop",
                    project_id="workbench",
                    nodes=[
                        models.WorkflowNode(
                            id="n1",
                            name="\u9a8c\u6536",
                            type="agent",
                            agent_id="agent-issue-kb",
                        )
                    ],
                )
            )
            await store.catalog.put_agent(
                models.AgentDefinition(id="agent-edge-toggle", name="\u5168\u91cf\u9a8c\u6536\u5458", project_id="workbench", knowledge_base=True)
            )
            toggle_wf = await store.catalog.workflow("wf-edge-role-toggle")
            toggle_wf.nodes[0].agent_id = "agent-edge-toggle"
            await store.catalog.put_workflow(toggle_wf)
            for issue in (
                models.Issue(id="issue-bound", project_id="workbench", title="\u4e0a\u7ebf\u68c0\u67e5\u6e05\u5355", status="backlog", workflow_id="wf-issue-bound"),
                models.Issue(id="issue-unbound", project_id="workbench", title="\u672a\u7ed1\u5b9aSOP", status="backlog"),
                models.Issue(id="issue-foreign", project_id="other-project", title="\u5916\u9879\u76ee\u9700\u6c42", status="backlog", workflow_id="wf-issue-bound"),
                models.Issue(id="issue-edge-toggle", project_id="workbench", title="\u89d2\u8272\u5168\u91cf\u9700\u6c42", status="backlog", workflow_id="wf-edge-role-toggle"),
            ):
                await store.issues.put_issue(issue)
            session = models.AssistantSession(id="sess-issue", project_id="workbench")
            await store.assistant.put_assistant_session(owner.id, session)

            refs, changed = await handler.resolve_mentioned_knowledge_refs(
                owner.id,
                "workbench",
                session,
                [
                    SimpleNamespace(
                        role="user",
                        content="@\u4e0a\u7ebf\u68c0\u67e5\u6e05\u5355",
                        references=[models.AssistantReference(type="issue", id="issue-bound")],
                    )
                ],
            )
            assert changed is True and len(refs) == 1
            assert refs[0].connector_id == conn.id and refs[0].mode == "all"

            for issue_id in ("issue-unbound", "issue-foreign"):
                refs_none, changed_none = await handler.resolve_mentioned_knowledge_refs(
                    owner.id,
                    "workbench",
                    session,
                    [
                        SimpleNamespace(
                            role="user",
                            content="@\u9700\u6c42",
                            references=[models.AssistantReference(type="issue", id=issue_id)],
                        )
                    ],
                )
                assert changed_none is False and refs_none == []

            refs_toggle, changed_toggle = await handler.resolve_mentioned_knowledge_refs(
                owner.id,
                "workbench",
                session,
                [
                    SimpleNamespace(
                        role="user",
                        content="@\u89d2\u8272\u5168\u91cf\u9700\u6c42",
                        references=[models.AssistantReference(type="issue", id="issue-edge-toggle")],
                    )
                ],
            )
            assert changed_toggle is True and len(refs_toggle) == 1
            assert refs_toggle[0].connector_id == conn.id and refs_toggle[0].mode == "all"
        finally:
            await store.close()

    asyncio.run(scenario())


def test_workspace_turn_context_and_link_mentioned_issue(
    monkeypatch: Any, tmp_path: Any
) -> None:
    async def scenario() -> None:
        store, owner, _viewer, _server, handler = await _fixture(monkeypatch, tmp_path)
        try:
            await store.runs.put_run(
                models.Run(
                    id="ws-run",
                    kind="workspace",
                    status="running",
                    execution_context=models.TelemetryContext(
                        project_id="workbench", responsible_user_id=owner.id
                    ),
                    workflow_snapshot=models.WorkflowDefinition(sandbox_profile_id="default"),
                    nodes={},
                )
            )
            session = models.AssistantSession(
                id="ws-sess",
                user_id=owner.id,
                project_id="workbench",
                workspace_run_id="ws-run",
                own_workspace_run_ids=["ws-run"],
            )
            await store.assistant.put_assistant_session(owner.id, session)
            req = SimpleNamespace(
                session_id="ws-sess",
                project_id="workbench",
                language="zh",
                messages=[],
            )
            ctx = await handler.workspace_turn_context(req, owner)
            assert "\u672c\u5bf9\u8bdd\u5f53\u524d\u7ed1\u5b9a\u7684\u5de5\u4f5c\u533a\uff1a" in ctx
            assert "ws-run" in ctx
            assert "\u4ece\u8fd9\u91cc\u6d3e\u53d1 LOOP \u4f1a\u590d\u7528\u8be5\u5de5\u4f5c\u533a" in ctx

            # link_mentioned_issue persists the primary requirement.
            issue = models.Issue(
                id="issue-link", project_id="workbench", title="\u5173\u8054\u9700\u6c42", status="backlog"
            )
            await store.issues.put_issue(issue)
            link_sess = models.AssistantSession(id="link-sess", user_id=owner.id, project_id="workbench")
            await store.assistant.put_assistant_session(owner.id, link_sess)
            link_req = SimpleNamespace(
                session_id="link-sess",
                project_id="workbench",
                language="zh",
                linked_issue_id="",
                messages=[
                    SimpleNamespace(
                        role="user",
                        content="@\u5173\u8054\u9700\u6c42",
                        references=[models.AssistantReference(type="issue", id="issue-link")],
                        attachments=[],
                    )
                ],
            )
            note = await handler.link_mentioned_issue(link_req, owner)
            assert note == "\u9700\u6c42 issue-link \u5df2\u8bbe\u4e3a\u672c\u4f1a\u8bdd\u7684\u5173\u8054\u4e3b\u9700\u6c42\u3002"
            saved = await store.assistant.assistant_session(owner.id, "link-sess")
            assert saved is not None and saved.issue_id == "issue-link"
        finally:
            await store.close()

    asyncio.run(scenario())