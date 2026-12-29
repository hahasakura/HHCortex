"""HTTP API handler edge-case tests.

Covered here (applicable to the Python implementation):

* workbench image/deck materialization and attachment helpers
* approval draft helpers (secret stripping, branch normalization, project
  injection, review model selection, warning drafts)
* MCP market helpers and MCP import/file/server branches
* browser stream HTTP stub errors (missing run / anonymous)
* assistant notification parsing and due task tick (fake generation)
* native reply recovery, progress classification and bot access guards
* remote workspace editing/terminal/release over the runner control hub
* room run synchronization (dispatch progress and approval projection)
* space AI ask paths (failed / accepted generation dispatch)
* runner registration rotation, malformed request decode branches and task
  create/claim/start/events/complete
* studio/runner internal branches, workspace restore errors, long-poll client
  cancellation and runner workspace request cancellation

Documented gaps and intentional skips:

* Gateway-only agent tool MCP session endpoints are not present in Python.
* The generation HTTP route (``/api/assistant/generations``) is not present; the service calls generations internally.
* Workbench references and uploads are covered by ``tests/test_httpapi_assistant_workbench.py``.
* Clarify failure and queue branches are covered by ``tests/test_httpapi_clarify_jobs.py``.
* Catalog workflow branches are covered by ``tests/test_httpapi_catalog.py``; only stale-revision resurrection is covered here.
* The browser stream route is an HTTP-only stub returning 400 for non-upgrade requests; only the HTTP error branches are covered.
* The generation writer and cancelled-context branches do not exist in the scheduled task path. The scheduled tick delegates to ``execute_generation`` and never wires ``read_scheduled_turn``; fenced JSON and ``{"notification": ...}`` payloads are verified instead.
* Main-Bot browser helpers are gateway-only and not present in Python.
* Cross-project ``copy_fork_attachment`` errors are verified through ``assistant_fork.copy_fork_attachment``.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import json
import time
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from hhcortex.auth.types import AuthUser
from hhcortex.domain import constants, models
from hhcortex.httpapi import (
    assistant,
    assistant_fork,
    assistant_tasks,
    assistant_title,
    browser,
    catalog,
    create_app,
    mcp,
    mcp_files,
    mcp_market,
    new_server,
    rooms,
    run_workspace_edit,
    runner_ws,
    runners,
    runs,
    space_ai,
    spaces,
)
from hhcortex.httpapi import (
    assistant_approval as ap,
)
from hhcortex.httpapi import (
    assistant_workbench as wb,
)
from hhcortex.httpapi import (
    auth_context as ac,
)
from hhcortex.httpapi.assistant_attachment_sweep import assistant_session_root
from hhcortex.httpapi.assistant_session import assistant_cli_workspace_for_user
from hhcortex.httpapi.space_artifacts import load_workbench_attachment, open_workbench_attachment
from hhcortex.repo import open_test

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000000020001e221bc330000000049454e44ae426082"
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENTFLOW_AUTH_REQUIRED",
        "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN",
        "AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT",
        "AGENTFLOW_RUNNER_DB_POLL_INTERVAL",
        "AGENTFLOW_ASSISTANT_SESSION_DIR",
        "AGENTFLOW_RUNNER_BINARY",
        "AGENTFLOW_GATE_MCP_BINARY",
        "AGENTFLOW_PREVIEW_LOCAL_LOGIN",
    ):
        monkeypatch.delenv(name, raising=False)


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


async def _seed_users(store: Any) -> FakeAuthClient:
    await store.users.put_user(models.User(id=101, login_name="owner", chinese_name="Owner"))
    await store.users.put_user(models.User(id=102, login_name="member", chinese_name="Member"))
    await store.users.put_user(models.User(id=103, login_name="admin", chinese_name="Admin"))
    await store.users.grant_platform_admin("admin")
    return FakeAuthClient(
        {
            "owner-token": AuthUser(id=101, login_name="owner", chinese_name="Owner"),
            "member-token": AuthUser(id=102, login_name="member", chinese_name="Member"),
            "admin-token": AuthUser(id=103, login_name="admin", chinese_name="Admin"),
        }
    )


def _headers(token: str) -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


async def _bind_runner(client: httpx.AsyncClient, owner_token: str, **body: Any) -> dict[str, Any]:
    issued = await client.post("/api/runners/bind-codes", headers=_headers(owner_token))
    assert issued.status_code == 200, issued.text
    payload: dict[str, Any] = {
        "name": "box",
        "os": "linux",
        "arch": "amd64",
        "version": "0.13.2",
        "maxConcurrency": 4,
    }
    payload.update(body)
    registered = await client.post(
        "/runners/register",
        headers={"X-Bootstrap-Token": issued.json()["code"]},
        json=payload,
    )
    assert registered.status_code == 200, registered.text
    data = registered.json()
    data["token"] = data["sessionToken"]
    data["auth"] = {"Authorization": "Bearer " + data["sessionToken"]}
    return data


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
    raw_headers: list[tuple[bytes, bytes]] = []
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
async def _http_env(
    store_path: Path | None = None,
    *,
    auth_client: Any = None,
    engine: Any = None,
) -> AsyncIterator[tuple[Any, Any, httpx.AsyncClient]]:
    store = await open_test(store_path) if store_path is not None else await open_test()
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
    def __init__(self, runner_id: str = "") -> None:
        self.runner_id = runner_id

    def run_execution_runner(self, run: Any) -> str:
        del run
        return self.runner_id


def _quiet_hub() -> runner_ws.RunnerControlHub:
    hub = runner_ws.RunnerControlHub()
    hub.startup_grace = 0
    hub.reconnect_wait = 2.0
    hub.handover_drain = 1.0
    return hub


def _test_conn(runner_id: str, maxsize: int = 4) -> runner_ws.RunnerControlConn:
    conn = runner_ws.RunnerControlConn(runner_id)
    conn.send = asyncio.Queue(maxsize=maxsize)
    conn.done = asyncio.Event()
    return conn


def _register_conn(hub: runner_ws.RunnerControlHub, conn: runner_ws.RunnerControlConn) -> None:
    with hub.mu:
        old = hub.conns.get(conn.runner_id)
        hub.conns[conn.runner_id] = conn
        hub._signal_registered()
    if old is not None:
        old.close()


def _pptx_bytes(slides: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, xml in (slides or {"slide1.xml": "<a:p><a:r><a:t>Deck title</a:t></a:r></a:p>"}).items():
            zf.writestr(f"ppt/slides/{name}", xml)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Workbench images, decks and attachments


def test_workbench_images_decks_attachments(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(tmp_path))
    idle = lambda: True
    owner = 81001
    now = dt.datetime.now(dt.UTC)
    workspace = tmp_path / "image-workspace"
    image_dir = workspace / "generated-images"
    image_dir.mkdir(parents=True)
    (image_dir / "fresh.png").write_bytes(PNG_1X1)
    (image_dir / "not-image.png").write_bytes(b"plain")
    (image_dir / "ignore.txt").write_bytes(b"plain")

    images = wb.workspace_images_in(str(workspace), owner, now - dt.timedelta(minutes=1), now + dt.timedelta(minutes=1), "wb-p")
    assert len(images) == 1
    record, path, err = load_workbench_attachment(owner, images[0].id)
    assert err is None and record.project_id == "wb-p" and path.endswith(".bin")
    opened, file_obj, err = open_workbench_attachment(owner, images[0].id)
    assert err is None and opened.name == "fresh.png"
    file_obj.close()
    _, _, invalid_err = load_workbench_attachment(owner, "../bad")
    assert invalid_err is not None
    long_name = "x" * 250 + ".png"
    long_attachment = wb.save_workbench_image(owner, long_name, "image/png", PNG_1X1, "wb-p")
    assert len(long_attachment.name) == 240

    deck_root = tmp_path / "deck-root"
    deck_data = _pptx_bytes()
    (deck_root / "ws").mkdir(parents=True)
    (deck_root / "ws" / "deck.pptx").write_bytes(deck_data)
    deck = wb.workspace_decks_in(
        str(deck_root), owner, now - dt.timedelta(minutes=1), now + dt.timedelta(minutes=1)
    )
    assert len(deck["files"]) == 1 and deck["slides"] == "Deck title"
    missing = wb.workspace_decks_in(str(tmp_path / "missing"), owner, now, now)
    assert len(missing["files"]) == 0

    session_root = assistant_session_root(owner)
    (Path(session_root) / "ws").mkdir(parents=True, exist_ok=True)
    (Path(session_root) / "ws" / "talk.pptx").write_bytes(deck_data)
    message = models.AssistantMessage(
        role="assistant",
        content='{"message":"PPT 已完成","drafts":[]}',
        created_at=now,
    )
    assert wb.attach_workspace_deck(owner, message, {}, idle)
    assert len(message.attachments) == 1 and "```slides" in message.content
    assert not wb.attach_workspace_deck(owner, None, {}, idle)
    already = models.AssistantMessage(role="assistant", content="```slides\nx\n```")
    assert not wb.attach_workspace_deck(owner, already, {}, idle)

    auto_dir = Path(assistant_cli_workspace_for_user(owner)) / "generated-images"
    auto_dir.mkdir(parents=True, exist_ok=True)
    (auto_dir / "auto.png").write_bytes(PNG_1X1)
    conv = SimpleNamespace(
        project_id="wb-p",
        messages=[
            models.AssistantMessage(
                role="assistant",
                content='{"message":"saved /tmp/generated-images/auto.png","drafts":[]}',
                created_at=now,
            )
        ],
    )
    assert wb.materialize_workspace_images(owner, conv, idle)
    assert len(conv.messages[0].attachments) > 0
    assert "/tmp/generated-images" not in conv.messages[0].content
    assert not wb.materialize_workspace_images(owner, None, idle)

    copied = assistant_fork.copy_fork_attachment(owner, owner + 1, images[0].id, "wb-p")
    assert copied.id != images[0].id
    with pytest.raises(FileNotFoundError):
        assistant_fork.copy_fork_attachment(owner, owner + 1, images[0].id, "other")


# ---------------------------------------------------------------------------
# Approval draft helpers


class _ApprovalHandler:
    def __init__(self, repo: Any = None) -> None:
        self.repo = repo
        self.dispatched: list[tuple[str, dict[str, Any]]] = []
        self.review = None

    def dispatch_assistant_mcp_call(self, ctx: Any, user: Any, project_id: str, call: Any) -> Any:
        del ctx, user
        self.dispatched.append((call.tool, dict(call.arguments)))
        return {"id": call.tool, "projectId": project_id}


async def test_assistant_approval_draft_and_review_helpers() -> None:
    body = '{"id":"x","gitToken":"g","apiKey":"a","nested":{"password":"p"},"headers":{"Authorization":"Bearer x","X":"ok"}}'
    clean = assistant.strip_assistant_draft_secrets("repositories_save", body)
    assert "gitToken" not in clean and "apiKey" not in clean
    assert "password" not in clean and "Bearer" not in clean

    normalized = assistant.normalize_assistant_issue_branch_draft(
        "issues_save",
        '{"baseBranch":"main","repositoryBranches":{"a":"master","b":"dev"}}',
    )
    assert "main" not in normalized and "master" not in normalized
    parsed_branch = json.loads(normalized)
    assert parsed_branch["baseBranch"] == "" and parsed_branch["repositoryBranches"] == {"b": "dev"}

    injected = ap.inject_assistant_draft_project_id(
        "agents_save", '{"id":"agent"}', "p"
    )
    assert '"projectId":"p"' in injected and '"name":"agent"' in injected

    for tool in ("projects_save", "business_domains_save", "sync_config_save"):
        for raw in (
            '{"id":"okr","name":"OKR系统"}',
            '{"id":"okr","name":"OKR系统","projectId":"skillhub"}',
        ):
            got = ap.inject_assistant_draft_project_id(tool, raw, "skillhub")
            assert "projectId" not in got and '"id":"okr"' in got, (tool, raw, got)

    review_catalog = SimpleNamespace(
        models=[
            SimpleNamespace(id="bad", credits="n/a"),
            SimpleNamespace(id="free", credits="0x"),
            SimpleNamespace(id="cheap", credits="0.2×"),
            SimpleNamespace(id="expensive", credits="2"),
        ],
        default="",
    )
    assert assistant_title.assistant_approval_review_model(review_catalog) == "free"
    assert assistant_title._cheapest_review_model(review_catalog, True) == "cheap"
    models_list = assistant_title.assistant_approval_review_models(review_catalog)
    assert models_list == ["free", "cheap"]

    store = await open_test()
    try:
        handler = _ApprovalHandler(store)
        drafts = await ap.resolve_assistant_drafts(
            handler,
            {},
            models.User(),
            "p",
            [{"tool": "agents_delete", "body": '{"id":"missing"}'}],
            ap.ASSISTANT_APPROVAL_AUTO,
        )
        assert len(drafts) == 1
        assert len(drafts[0].get("warnings") or []) > 0
        assert not drafts[0].get("auto")
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# MCP market / import / files / server


async def test_market_and_workspace_mr_helpers() -> None:
    items = mcp_market.mcp_market_items()
    assert len(items) > 0
    item = items[0]
    assert item.name.lower() in mcp_market.mcp_market_search_text(item)
    assert len(mcp_market.filter_mcp_market(items, item.id)) > 0
    assert len(mcp_market.filter_mcp_market(items, "definitely-no-match")) == 0
    assert mcp_market.market_item("missing") is None
    assert mcp_market.same_market_item(item.id, item.id)

    visible = mcp_market.visible_mcp_servers_for_user(
        [
            models.MCPServerDefinition(id="project", scope="project"),
            models.MCPServerDefinition(id="mine", scope="personal", owner_user_id=7),
            models.MCPServerDefinition(id="other", scope="personal", owner_user_id=8),
        ],
        7,
        None,
    )
    assert len(visible) == 2
    icons = mcp_market.with_market_icons([models.MCPServerDefinition(market_id=item.id)])
    assert len(icons) == 1

    store = await open_test()
    try:
        project_id = "cva-market-p"
        await store.projects.put_project(models.Project(id=project_id, name="P"))
        _, _, err = await mcp_market.install_market_mcp(None, item.id, project_id)
        assert err is not None
        server_def, created, err = await mcp_market.install_market_mcp(store, item.id, project_id)
        assert err is None and created and server_def is not None
        _, created_again, err = await mcp_market.install_market_mcp(store, item.id, project_id)
        assert err is None and not created_again
        server = new_server(store=store, docker_ready=False)
        mcp_market.register_routes(server)
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity"},
        ) as client:
            market = await client.get("/api/mcp-market", params={"q": item.id})
            assert market.status_code == 200 and item.id in market.text
            missing = await client.post(
                "/api/mcp-market/install",
                json={"marketId": "missing", "scope": "project", "projectId": project_id},
            )
            assert missing.status_code == 404
    finally:
        await store.close()


async def test_mcp_import_rejects_repeated_ids() -> None:
    async with _http_env() as (store, server, client):
        project_id = "cva-mcp-dup-p"
        await store.projects.put_project(models.Project(id=project_id, name="P"))
        mcp.register_routes(server)
        existing = models.MCPServerDefinition(
            id="cva-dup-existing",
            name="Original",
            scope="project",
            project_id=project_id,
            transport="http",
            url="https://example.test/original",
        )
        await store.catalog.put_mcp_server(existing)

        def entry(ident: str, name: str, url: str) -> dict[str, Any]:
            return {
                "id": ident,
                "name": name,
                "transport": "http",
                "url": url,
                "scope": "project",
                "projectId": project_id,
            }

        cases = {
            "existing id": {
                "servers": [
                    entry("cva-dup-existing", "First", "https://example.test/first"),
                    entry("cva-dup-existing", "Second", "https://example.test/second"),
                ]
            },
            "new id": [
                entry("cva-dup-new", "First", "https://example.test/first"),
                entry("cva-dup-new", "Second", "https://example.test/second"),
            ],
            "case variants": [
                entry("cva-Dup-Case", "First", "https://example.test/first"),
                entry("cva-dup-case", "Second", "https://example.test/second"),
            ],
            "padded id": [
                entry("cva-dup-pad", "First", "https://example.test/first"),
                entry(" cva-dup-pad ", "Second", "https://example.test/second"),
            ],
        }
        for name, payload in cases.items():
            response = await client.post("/api/mcp-servers/import", json=payload)
            assert response.status_code == 400, (name, response.status_code, response.text)
            assert "第 2 项与第 1 项" in response.text

        stored = await store.catalog.mcp_server("cva-dup-existing")
        assert stored is not None and stored.name == "Original"
        assert stored.url == "https://example.test/original"
        for ident in ("cva-dup-new", "cva-dup-case", "cva-dup-pad"):
            assert await store.catalog.mcp_server(ident) is None

        distinct = [
            entry("cva-dup-a", "A", "https://example.test/a"),
            entry("cva-dup-b", "B", "https://example.test/b"),
        ]
        response = await client.post("/api/mcp-servers/import", json=distinct)
        assert response.status_code == 200, response.text
        assert '"imported":2' in response.text


async def test_mcp_import_files_and_server_branches() -> None:
    async with _http_env() as (store, server, client):
        project_id = "cva-r3-mcp-p"
        await store.projects.put_project(models.Project(id=project_id, name="P"))
        mcp.register_routes(server)
        mcp_files.register_routes(server)

        bad = await client.post(
            "/api/mcp-servers/import", content=b"{", headers={"Content-Type": "application/json"}
        )
        assert bad.status_code == 400
        invalid = await client.post(
            "/api/mcp-servers/import", json={"mcpServers": {"bad": {"transport": "invalid"}}}
        )
        assert invalid.status_code == 400
        imported = await client.post(
            "/api/mcp-servers/import",
            json={
                "mcpServers": {
                    "cva-r3-import": {
                        "name": "Imported",
                        "transport": "http",
                        "url": "https://example.test/mcp",
                        "scope": "project",
                        "projectId": project_id,
                    }
                }
            },
        )
        assert imported.status_code == 200, imported.text
        assert '"imported":1' in imported.text

        custom = models.MCPServerDefinition(
            id="cva-r3-files",
            name="Files",
            scope="project",
            project_id=project_id,
            transport="http",
            url="https://example.test/files",
        )
        await store.catalog.put_mcp_server(custom)

        async def upload(paths: list[str], names: list[str]) -> httpx.Response:
            multipart: list[tuple[str, Any]] = []
            for item in paths:
                multipart.append(("paths", (None, item)))
            for index, name in enumerate(names):
                multipart.append(
                    ("files", (name, ("content-" + chr(ord("a") + index)).encode(), "application/octet-stream"))
                )
            return await client.post(f"/api/mcp-servers/{custom.id}/files", files=multipart)

        ok = await upload(["src/a.txt"], ["a.txt"])
        assert ok.status_code == 200, ok.text
        content = await store.catalog.mcp_file_content(custom.id, "a.txt")
        assert content == b"content-a"
        mismatch = await upload(["one", "two"], ["a.txt"])
        assert mismatch.status_code == 400
        duplicate = await upload(["same.txt", "same.txt"], ["a.txt", "b.txt"])
        assert duplicate.status_code == 409, duplicate.text

        servers = await client.get("/api/mcp-servers")
        assert servers.status_code == 200 and custom.id in servers.text
        delete_missing = await client.delete("/api/mcp-servers", params={"id": "missing"})
        assert delete_missing.status_code == 404
        updated = await client.put(
            "/api/mcp-servers",
            json={
                "id": custom.id,
                "name": "Updated",
                "transport": "http",
                "url": "https://example.test/new",
            },
        )
        assert updated.status_code == 200 and "Updated" in updated.text


# ---------------------------------------------------------------------------
# Browser stream HTTP stub


async def test_browser_stream_http_errors() -> None:
    store = await open_test()
    try:
        await store.users.put_user(models.User(login_name="cva-r3-browser"))
        user = await store.users.user_by_login_name("cva-r3-browser")
        project_id = "cva-r3-browser-p"
        await store.projects.put_project(
            models.Project(id=project_id, name="P", owner_id=user.id)
        )
        run = models.Run(
            id="cva-r3-browser-run",
            status="running",
            execution_context=models.TelemetryContext(project_id=project_id),
            nodes={},
        )
        await store.runs.put_run(run)
        server = new_server(store=store, docker_ready=False)
        handler = browser.register_routes(server)
        missing = await handler.stream(
            _request("GET", "/stream/missing", path_params={"id": "missing"})
        )
        assert missing.status_code == 404
        anonymous = await handler.stream(
            _request("GET", f"/stream/{run.id}", path_params={"id": run.id})
        )
        assert anonymous.status_code == 401
        assert json.loads(anonymous.body) == {"error": "请先登录"}
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Assistant notification parsing / due task tick


async def test_assistant_task_notification_and_tick() -> None:
    fenced = 'summary\n\n```json\n{"summary":"S","body":"B"}\n```'
    payload, cleaned, ok = assistant_tasks.parse_notification_result(fenced)
    assert ok is True and cleaned == "summary"
    assert payload["summary"] == "S" and payload["body"] == "B"

    wrapped = '{"notification":{"summary":"NS","body":"NB"}}'
    payload2, cleaned2, ok2 = assistant_tasks.parse_notification_result(wrapped)
    assert ok2 is True and cleaned2 == wrapped
    assert payload2["summary"] == "NS" and payload2["body"] == "NB"

    # The legacy HTML-comment marker is not parsed by Python
    # (read_scheduled_turn is not wired in the task path either).
    _, _, comment_ok = assistant_tasks.parse_notification_result(
        'summary\n\n<!-- notification-result:{"title":"T","summary":"S","body":"B"} -->'
    )
    assert comment_ok is False

    store = await open_test()
    try:
        project_id = "cva-r3-task-p"
        await store.projects.put_project(models.Project(id=project_id, name="P"))
        await store.users.put_user(
            models.User(login_name="cva-r3-task", code_buddy_api_key="key")
        )
        user = await store.users.user_by_login_name("cva-r3-task")
        handler = assistant.AssistantHandlers(new_server(store=store))
        now = dt.datetime.now(dt.UTC)
        task = models.AssistantTask(
            id="cva-r3-due",
            name="Empty",
            prompt="P",
            project_id=project_id,
            enabled=True,
            interval_sec=60,
            last_run_at=now - dt.timedelta(minutes=2),
            last_status="idle",
        )
        await assistant_tasks.save_assistant_task(handler, user.id, task)
        calls: list[str] = []

        async def execute_generation(_ctx: Any, request: Any, current: Any) -> str:
            calls.append(str(request.get("prompt", "")))
            current.last_status = "ok"
            current.notification_result = "summary"
            current.last_message = "summary"
            return "summary"

        handler.execute_generation = execute_generation
        await handler.tick_assistant_tasks()
        due = await assistant_tasks.load_assistant_task(handler, user.id, "cva-r3-due")
        assert due.last_status == "ok" and due.notification_result != ""
        await handler.run_stored_assistant_task(user, due)
        assert len(calls) >= 2
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Assistant recovery / bot access


async def test_assistant_recovery_browser_and_bot_access() -> None:
    cases = [
        ('{"message":"hello","drafts":[]}', True, "hello"),
        ('prefix {"message":"embedded","drafts":[]} suffix', True, "embedded"),
        ('{"drafts":[]}', False, ""),
        (
            '{"message":"mcp__agentflow_session__submit_assistant_reply 参数如下","drafts":[]}',
            False,
            "",
        ),
        ("plain answer", True, "plain answer"),
        ("", False, ""),
    ]
    for raw, want_ok, text in cases:
        reply, ok = assistant.recover_native_assistant_reply(raw, "p")
        assert ok is want_ok, (raw, reply, ok)
        if ok:
            assert text in reply.message

    assert assistant.assistant_progress_only("稍等，我先检查", None)
    assert not assistant.assistant_progress_only("已完成检查", None)
    messages = [
        models.AssistantMessage(role="user", content="one"),
        models.AssistantMessage(role="assistant", content="a"),
        models.AssistantMessage(role="user", content="two"),
    ]
    assert assistant.last_assistant_user_content(messages) == "two"

    store = await open_test()
    try:
        handler = assistant.AssistantHandlers(new_server(store=store))
        bot = models.NotificationBot(
            id="cva-r3-bot",
            bot_id="bot",
            project_id="p",
            enabled=True,
            interaction_enabled=True,
        )
        with pytest.raises(RuntimeError) as exc_info:
            await handler.bot_execution_user(bot, "sender")
        assert "停用" in str(exc_info.value)
        await store.notifications.save_notification_bot(bot, "secret")
        with pytest.raises(RuntimeError) as exc_info:
            await handler.bot_execution_user(bot, "sender")
        assert "绑定" in str(exc_info.value)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Remote workspace editing


async def test_remote_workspace_editing() -> None:
    async with _http_env() as (store, server, client):
        auth_client = await _seed_users(store)
        server.auth_client = auth_client
        project_id = "platform"
        await store.projects.put_project(
            models.Project(id=project_id, name="Platform", owner_id=101)
        )
        runner_id = "cvb-r2-edit-runner"
        await store.runners.put_runner(
            models.Runner(id=runner_id, runner_version="9.0.0", status="online")
        )
        run = models.Run(
            id="cvb-r2-remote-edit",
            status="succeeded",
            nodes={},
            execution_context=models.TelemetryContext(
                project_id=project_id,
                responsible_user_id=101,
                execution_mode=constants.ExecutionModeRunner,
                execution_runner_id=runner_id,
            ),
        )
        await store.runs.put_run(run)
        await store.runs.acquire_workspace_editor(run.id, 101)

        server.engine = FakeExecutionEngine(runner_id)
        hub = _quiet_hub()
        conn = _test_conn(runner_id, maxsize=20)
        _register_conn(hub, conn)
        handler = runs.RunsHandlers(server, runner_controls=hub)
        server.handlers["runs"] = handler
        server.runs = handler
        run_workspace_edit.register_routes(server)
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity", "Content-Type": "application/json"},
        ) as edit_client:

            async def responder() -> None:
                while True:
                    message = await conn.send.get()
                    request_id = message.request_id
                    req = message.workspace_request
                    error = ""
                    payload: bytes = b""
                    terminal = getattr(req, "terminal", None)
                    terminal_data = getattr(terminal, "data", None)
                    if terminal is None and isinstance(terminal, dict):
                        terminal_data = terminal.get("data")
                    if getattr(req, "path", "") == "remote-error.txt":
                        error = "remote rejected"
                    elif getattr(req, "path", "") == "invalid-response.txt":
                        payload = b"{"
                    elif terminal_data == "fail":
                        error = "terminal rejected"
                    elif getattr(req, "operation", "") == "terminal":
                        payload = b'{"id":"terminal-one","ok":true}'
                    else:
                        payload = b'{"sha256":"remote-sha"}'
                    hub.resolve_workspace(
                        conn,
                        request_id,
                        models.RunnerWorkspaceResponse(error=error, payload=payload),
                    )

            responder_task = asyncio.create_task(responder())
            try:
                response = await edit_client.put(
                    f"/api/runs/{run.id}/workspace/file",
                    headers=_headers("owner-token"),
                    json={"path": "remote.txt", "content": "body"},
                )
                assert response.status_code == 200, response.text
                assert response.json() == {"sha256": "remote-sha"}
                response = await edit_client.put(
                    f"/api/runs/{run.id}/workspace/file",
                    headers=_headers("owner-token"),
                    json={"path": "remote-error.txt", "content": "body"},
                )
                assert response.status_code == 409, response.text
                response = await edit_client.put(
                    f"/api/runs/{run.id}/workspace/file",
                    headers=_headers("owner-token"),
                    json={"path": "invalid-response.txt", "content": "body"},
                )
                assert response.status_code == 409, response.text
                response = await edit_client.post(
                    f"/api/runs/{run.id}/workspace/terminal",
                    headers=_headers("owner-token"),
                    json={"operation": "input", "id": "terminal-one", "data": "fail"},
                )
                assert response.status_code == 409, response.text
                response = await edit_client.post(
                    f"/api/runs/{run.id}/workspace/terminal",
                    headers=_headers("owner-token"),
                    json={"operation": "input", "id": "terminal-one", "data": "echo hi\n"},
                )
                assert response.status_code == 200, response.text
                assert response.json() == {"id": "terminal-one", "ok": True}
                response = await edit_client.post(
                    f"/api/runs/{run.id}/workspace/release",
                    headers=_headers("owner-token"),
                )
                assert response.status_code == 200, response.text
            finally:
                responder_task.cancel()
                await asyncio.gather(responder_task, return_exceptions=True)
                conn.close()


# ---------------------------------------------------------------------------
# Room run synchronization


async def test_room_run_synchronization() -> None:
    store = await open_test()
    try:
        room = models.ChatRoom(id="cbv-r2-sync-room", project_id="platform", name="Sync room")
        await store.rooms.put_room(room)
        await store.catalog.put_agent(
            models.AgentDefinition(id="cvb-r2-sync-agent", name="Named Agent")
        )
        wf = models.WorkflowDefinition(
            name="Sync flow",
            nodes=[
                models.WorkflowNode(id="failed", name="Failure", type="agent", agent_id="cvb-r2-sync-agent"),
                models.WorkflowNode(id="approval", name="Approval", type="approval", reject_to="failed"),
            ],
        )
        run = models.Run(
            id="cvb-r2-sync-finished",
            workflow_id="flow",
            workflow_snapshot=wf,
            status="failed",
            nodes={
                "failed": models.NodeRun(status="failed", error="boom"),
                "approval": models.NodeRun(status="succeeded"),
            },
        )
        await store.runs.put_run(run)
        dispatch = models.ChatMessage(
            id="cvb-r2-sync-dispatch",
            room_id=room.id,
            kind=constants.ChatKindDispatch,
            run_id=run.id,
            workflow_name=wf.name,
            created_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
        )
        missing_approval = models.ChatMessage(
            id="cvb-r2-missing-approval",
            room_id=room.id,
            kind=constants.ChatKindApproval,
            run_id="missing-run",
            node_id="approval",
            attempt=1,
        )
        await store.rooms.put_message(dispatch)
        await store.rooms.put_message(missing_approval)

        server = new_server(store=store, docker_ready=False)
        handler = rooms.RoomsHandlers(server)
        got = await handler.sync_room_runs(
            server, room, await store.rooms.messages(room.id, 200)
        )
        assert len(got) >= 4

        waiting = models.Run(
            id="cvb-r2-sync-waiting",
            workflow_snapshot=wf,
            status="waiting",
            nodes={"approval": models.NodeRun(status="waiting_approval", attempt=2)},
        )
        await store.runs.put_run(waiting)
        approval = models.ChatMessage(
            id="cvb-r2-live-approval",
            room_id=room.id,
            kind=constants.ChatKindApproval,
            run_id=waiting.id,
            node_id="approval",
            attempt=2,
        )
        await store.rooms.put_message(approval)
        got = await handler.sync_room_runs(
            server, room, await store.rooms.messages(room.id, 200)
        )
        found = any(
            msg.id == approval.id and msg.can_reject and not msg.resolved for msg in got
        )
        assert found
        await handler.sync_room_runs(server, room, got)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Space AI start paths


async def test_space_ai_start_paths() -> None:
    store = await open_test()
    try:
        await store.users.put_user(models.User(id=101, login_name="ask-user", chinese_name="Ask"))
        await store.projects.put_project(
            models.Project(id="platform", name="Platform", owner_id=101)
        )
        room = models.ChatRoom(id="cbv-r2-ask-room", project_id="platform", name="Ask")
        await store.rooms.put_room(room)
        server = new_server(store=store, docker_ready=False)

        class _AskSpaces(spaces.SpacesHandlers):
            def __init__(self, srv: Any, status: int, response_text: str) -> None:
                super().__init__(srv)
                self._status = status
                self._response_text = response_text

            async def internal_call(
                self, request: Request, srv: Any, method: str, path: str, body: Any
            ) -> tuple[int, bytes]:
                del request, srv, method, path, body
                return self._status, self._response_text.encode("utf-8")

        auth_user = AuthUser(id=101, login_name="ask-user", chinese_name="Ask")
        header = {"Cookie": "agentflow_user=whatever"}
        server.auth_client = FakeAuthClient({"whatever": auth_user})

        async def call(status: int, response_text: str) -> models.ChatMessage:
            handler = _AskSpaces(server, status, response_text)
            request = _request("POST", "/ask", user=auth_user, headers=header)
            msg = models.ChatMessage(
                id="question",
                user_id=101,
                author="User",
                body="Help",
                created_at=dt.datetime.now(dt.UTC),
            )
            return await handler.ask_ai(
                request,
                server,
                room,
                models.RequirementSpace(id=room.id),
                msg,
                "model",
                "ask",
                "",
            )

        failed = await call(503, '{"error":"model unavailable"}')
        assert failed.kind == constants.ChatKindAI
        assert failed.author == space_ai.SPACE_AI_AUTHOR
        assert failed.ai_status == constants.AIStatusFailed
        assert "unavailable" in failed.ai_error
        accepted = await call(202, "{}")
        assert accepted.kind == constants.ChatKindAI
        assert accepted.ai_status == constants.AIStatusRunning
        assert accepted.ai_session_id != ""
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Runner registration / task flow / internal branches


async def test_runner_additional_success_and_decode_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _http_env() as (store, server, client):
        auth_client = await _seed_users(store)
        server.auth_client = auth_client
        with contextlib.suppress(Exception):
            server.schedule = None
        runners.register_routes(server)
        await store.users.put_user(models.User(id=104, login_name="runner-owner", chinese_name="Runner"))
        server.auth_client = FakeAuthClient(
            {
                "owner-token": AuthUser(id=101, login_name="owner", chinese_name="Owner"),
                "admin-token": AuthUser(id=103, login_name="admin", chinese_name="Admin"),
            }
        )
        bound = await _bind_runner(client, "owner-token")
        runner_id = bound["runnerId"]
        session_token = bound["sessionToken"]
        runner = await store.runners.runner(runner_id)
        assert runner is not None
        runner.owner_user_id = 101
        await store.runners.put_runner(runner)

        mine = await client.get("/api/runners", params={"mine": "1"}, headers=_headers("owner-token"))
        assert mine.status_code == 200, mine.text
        bind = await client.post("/api/runners/bind-codes", headers=_headers("owner-token"))
        assert bind.status_code == 200, bind.text
        issued = bind.json()
        assert issued.get("code")

        reregister = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": issued["code"]},
            json={
                "runnerId": runner_id,
                "name": "updated",
                "maxConcurrency": 0,
                "runtimes": [{"provider": "codebuddy", "status": "online"}],
            },
        )
        assert reregister.status_code == 200, reregister.text
        rotated = reregister.json()
        assert rotated["runnerId"] == runner_id
        assert rotated["sessionToken"] and rotated["sessionToken"] != session_token
        auth = {"Authorization": "Bearer " + rotated["sessionToken"]}

        preview = await client.post(
            "/runners/previews/anything/complete",
            headers=auth,
            content=b"ignored",
        )
        assert preview.status_code == 200, preview.text
        malformed = await client.post(
            "/runners/tasks/anything/complete",
            headers={**auth, "Content-Type": "application/json"},
            content=b"{",
        )
        assert malformed.status_code == 400

        monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
        malformed_requests = [
            ("PUT", f"/api/runners/{runner_id}/run-limit"),
            ("PUT", "/api/runners/default"),
            ("PUT", "/api/runners/runtimes"),
            ("POST", "/runners/heartbeat"),
            ("POST", "/runners/tasks/claim"),
            ("POST", "/api/runners/tasks"),
            ("POST", "/runners/register"),
        ]
        for method, path in malformed_requests:
            headers: dict[str, str] = {}
            if path == "/runners/register":
                headers = {"X-Bootstrap-Token": "boot-secret"}
            elif path.startswith("/api/"):
                headers = _headers("owner-token")
            else:
                headers = dict(auth)
            headers["Content-Type"] = "application/json"
            response = await client.request(method, path, headers=headers, content=b"{")
            assert response.status_code != 200, (path, response.status_code, response.text)

        created = await client.post(
            "/api/runners/tasks",
            headers=_headers("owner-token"),
            json={"provider": "mock", "prompt": "complete successfully", "runnerId": runner_id},
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]
        claim = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["mock"], "noWait": True},
        )
        assert claim.status_code == 200, claim.text
        started = await client.post(f"/runners/tasks/{task_id}/start", headers=auth, content=b"")
        assert started.status_code == 200, started.text
        events = await client.post(
            f"/runners/tasks/{task_id}/events",
            headers=auth,
            json={"events": []},
        )
        assert events.status_code == 200, events.text
        completed = await client.post(
            f"/runners/tasks/{task_id}/complete",
            headers=auth,
            json={"status": constants.RunnerTaskSuccess, "exitCode": 0, "result": "done"},
        )
        assert completed.status_code == 200, completed.text

        long_task = await client.post(
            "/api/runners/tasks",
            headers=_headers("owner-token"),
            json={"provider": "mock", "prompt": "p" * 600, "runnerId": runner_id},
        )
        assert long_task.status_code == 201, long_task.text
        listed = await client.get("/api/runners/tasks", headers=_headers("owner-token"))
        assert listed.status_code == 200, listed.text


async def test_catalog_stale_workflow_revision_conflict() -> None:
    async with _http_env() as (store, server, client):
        auth_client = await _seed_users(store)
        server.auth_client = auth_client
        await store.projects.put_project(
            models.Project(id="platform", name="Platform", owner_id=101)
        )
        sandbox_id = "cvb-r2-ops-sandbox"
        await store.catalog.put_sandbox(
            models.SandboxProfile(
                id=sandbox_id,
                name="Ops sandbox",
                project_id="platform",
                driver="native",
            )
        )
        catalog.register_routes(server)
        stale = {
            "id": "cvb-r2-deleted-stale",
            "name": "stale",
            "projectId": "platform",
            "sandboxProfileId": sandbox_id,
            "version": 1,
            "revision": 3,
        }
        response = await client.put(
            "/api/workflows", headers=_headers("owner-token"), json=stale
        )
        assert response.status_code == 409, response.text


async def test_close_remote_workspace_response_errors() -> None:
    store = await open_test()
    try:
        server = new_server(store=store, engine=FakeExecutionEngine("cvb-close-runner"), docker_ready=False)
        run = models.Run(
            id="cvb-r2-close-errors",
            status="succeeded",
            execution_context=models.TelemetryContext(
                execution_mode=constants.ExecutionModeRunner,
                execution_runner_id="cvb-close-runner",
            ),
        )
        hub = _quiet_hub()
        conn = _test_conn("cvb-close-runner", maxsize=2)
        _register_conn(hub, conn)
        handler = runs.RunsHandlers(server, runner_controls=hub)

        async def responder() -> None:
            message = await conn.send.get()
            hub.resolve_workspace(
                conn,
                message.request_id,
                models.RunnerWorkspaceResponse(error="cannot close"),
            )

        response_task = asyncio.create_task(responder())
        try:
            with pytest.raises(RuntimeError):
                await handler.close_workspace_terminals(
                    _request("POST", "/"), run, 101
                )
            await asyncio.wait_for(response_task, 1.0)
        finally:
            if not response_task.done():
                response_task.cancel()
                await asyncio.gather(response_task, return_exceptions=True)
            conn.close()
    finally:
        await store.close()


async def test_runner_workspace_request_cancellation() -> None:
    for close_connection in (False, True):
        hub = _quiet_hub()
        conn = _test_conn("runner", maxsize=1)
        _register_conn(hub, conn)
        try:
            ctx = asyncio.Event()
            task = asyncio.create_task(
                hub.request_workspace(
                    ctx,
                    conn.runner_id,
                    models.RunnerWorkspaceRequest(operation="info"),
                )
            )
            await asyncio.wait_for(conn.send.get(), 3.0)
            if close_connection:
                conn.done.set()
            else:
                ctx.set()
            with pytest.raises(
                (
                    runner_ws.RunnerWorkspaceContextCanceledError,
                    runner_ws.RunnerWorkspaceUnavailableError,
                )
            ):
                await asyncio.wait_for(task, 1.0)
        finally:
            conn.close()


async def test_runner_additional_internal_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _http_env() as (store, server, client):
        del client
        auth_client = await _seed_users(store)
        server.auth_client = auth_client
        handler = runners.runners_handler(server)
        anonymous = await handler.runners(_request("GET", "/api/runners", query="mine=1"))
        assert anonymous.status_code == 401
        assert json.loads(anonymous.body) == {"error": "请先登录后查看执行机器"}

        anonymous_issue = await handler.issue_runner_bind_code(
            _request("POST", "/bind")
        )
        assert anonymous_issue.status_code == 401
        assert json.loads(anonymous_issue.body) == {"error": "请先登录后生成接入命令"}

        assert handler.consume_runner_bind_code("invalid") == (0, False)
        handler.runner_bind_codes["bind-expired"] = runners.runnerBindCode(
            1, dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
        )
        assert handler.consume_runner_bind_code("bind-expired") == (0, False)
        handler.runner_bind_codes["bind-valid"] = runners.runnerBindCode(
            101, dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        )
        assert handler.consume_runner_bind_code("bind-valid") == (101, True)

        assert await handler.resolve_runner_registrant(_request("POST", "/runners/register")) == (0, False)
        monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "bootstrap")
        bootstrap_req = _request(
            "POST",
            "/runners/register",
            headers={"X-Bootstrap-Token": "bootstrap"},
        )
        assert await handler.resolve_runner_registrant(bootstrap_req) == (0, True)
        plain, digest = runners.new_runner_session_token()
        assert plain and digest
        bearer_req = _request(
            "POST",
            "/runners/register",
            headers={"Authorization": "Bearer bootstrap"},
        )
        assert await handler.resolve_runner_registrant(bearer_req) == (0, True)

        handler.runner_bind_codes["bind-cleanup"] = runners.runnerBindCode(
            1, dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
        )
        auth_req = _request(
            "POST",
            "/bind",
            user=AuthUser(id=101, login_name="owner", chinese_name="Owner"),
        )
        issued = await handler.issue_runner_bind_code(auth_req)
        assert issued.status_code == 200
        payload = json.loads(issued.body)
        assert payload["code"].startswith("bind-") and payload["expiresAt"]
        assert "bind-cleanup" not in handler.runner_bind_codes


async def test_workspace_remote_unavailable_and_restore_errors() -> None:
    async with _http_env() as (store, server, client):
        auth_client = await _seed_users(store)
        server.auth_client = auth_client
        await store.projects.put_project(
            models.Project(id="platform", name="Platform", owner_id=101)
        )
        runner_id = "cvb-r2-old-runner"
        await store.runners.put_runner(
            models.Runner(id=runner_id, runner_version="0.1.0", status="online")
        )
        run = models.Run(
            id="cvb-r2-unavailable-edit",
            status="succeeded",
            nodes={},
            execution_context=models.TelemetryContext(
                project_id="platform",
                execution_mode=constants.ExecutionModeRunner,
                execution_runner_id=runner_id,
            ),
        )
        await store.runs.put_run(run)
        await store.runs.acquire_workspace_editor(run.id, 101)
        server.engine = FakeExecutionEngine(runner_id)
        handler = runs.RunsHandlers(server)
        server.handlers["runs"] = handler
        server.runs = handler
        run_workspace_edit.register_routes(server)
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity", "Content-Type": "application/json"},
        ) as edit_client:
            response = await edit_client.put(
                f"/api/runs/{run.id}/workspace/file",
                headers=_headers("owner-token"),
                json={"path": "x.txt", "content": "x"},
            )
            assert response.status_code == 409, response.text
            response = await edit_client.post(
                f"/api/runs/{run.id}/workspace/terminal",
                headers=_headers("owner-token"),
                json={"operation": "input", "id": "x", "data": "x"},
            )
            assert response.status_code == 409, response.text

        await handler.prepare_run_activation_workspace(
            _request("POST", "/restore"), "missing"
        )
        await handler.prepare_run_activation_workspace(
            _request("POST", "/restore", headers={"Prefer": "respond-async"}), "missing"
        )
        with pytest.raises(LookupError):
            await handler.with_workspace_writer(
                _request("POST", "/"), "missing", 101, lambda locked: None
            )


async def test_runner_long_poll_client_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "5s")
    monkeypatch.setenv("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "1s")
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    async with _http_env() as (_store, server, client):
        runners.register_routes(server)
        registered = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": "boot-secret"},
            json={
                "name": "poll-box",
                "os": "linux",
                "arch": "amd64",
                "version": "0.13.2",
                "maxConcurrency": 2,
            },
        )
        assert registered.status_code == 200, registered.text
        session = registered.json()["sessionToken"]
        task = asyncio.create_task(
            client.post(
                "/runners/tasks/claim",
                headers={"Authorization": "Bearer " + session},
                json={"availableRuntimes": ["never-available"]},
            )
        )
        await asyncio.sleep(0.02)
        task.cancel()
        started = time.monotonic()
        results = await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), timeout=1.0
        )
        assert time.monotonic() - started < 1.0
        assert len(results) == 1