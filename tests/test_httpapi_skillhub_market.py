"""HTTP API SkillHub market tests.

Covers the local SkillHub Open API proxy: parameter whitelisting/normalization,
API key forwarding and redirect header stripping, upstream error/timeout mapping,
cached categories, detail/versions/files/preview/evaluation, install snapshot and
historical versions, conflicts, failed install cleanup, concurrent installs,
in-place updates preserving metadata, read-only sourced skills/source integrity,
and zip extraction rules.

These tests use local loopback ``ThreadingHTTPServer`` instances as fake SkillHub API and COS servers to exercise the real Python HTTP client without external network access.
"""

from __future__ import annotations

import asyncio
import io
import json
import stat
import threading
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
import pytest

from hhcortex.domain import assets, models
from hhcortex.httpapi import catalog, create_app, new_server, skill_files, skillhub_market
from hhcortex.httpapi.skillhub_client import (
    SkillhubError,
    new_skillhub_client,
    skillhub_user_key,
)
from hhcortex.repo import open_test


def _zip_bytes(entries: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in entries.items():
            info = zipfile.ZipInfo(path)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(
                info,
                content.encode("utf-8") if isinstance(content, str) else content,
            )
    return buffer.getvalue()


class _FakeSkillhub:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.latest: dict[str, str] = {}
        self.packages: dict[str, bytes] = {}
        self.files: dict[str, dict[str, bytes]] = {}
        self.fail_status: dict[str, int] = {}
        self.hits: dict[str, int] = {}
        self.queries: dict[str, dict[str, list[str]]] = {}
        self.headers: dict[str, dict[str, str]] = {}
        self.cos_headers: list[dict[str, str]] = []
        self.no_eval = False
        self.api_server = self._start(self._make_handler(self._serve_api))
        self.cos_server = self._start(self._make_handler(self._serve_cos))
        self.api_url = f"http://127.0.0.1:{self.api_server.server_address[1]}"
        self.cos_url = f"http://127.0.0.1:{self.cos_server.server_address[1]}"

    @staticmethod
    def _start(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def close(self) -> None:
        for server in (self.api_server, self.cos_server):
            server.shutdown()
            server.server_close()

    def _make_handler(self, callback: Any) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def do_GET(self) -> None:
                callback(self, fake)

        return Handler

    def publish(self, namespace: str, slug: str, version: str, entries: dict[str, Any]) -> None:
        key = namespace + "/" + slug
        raw_entries = {
            path: content.encode("utf-8") if isinstance(content, str) else bytes(content)
            for path, content in entries.items()
        }
        with self.lock:
            self.latest[key] = version
            self.packages[key + "@" + version] = _zip_bytes(raw_entries)
            self.files[key + "@" + version] = dict(raw_entries)

    def hit_count(self, path: str) -> int:
        with self.lock:
            return self.hits.get(path, 0)

    @staticmethod
    def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    @staticmethod
    def _send_bytes(handler: BaseHTTPRequestHandler, status: int, data: bytes) -> None:
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _serve_api(self, handler: BaseHTTPRequestHandler, fake: _FakeSkillhub) -> None:
        parsed = urlsplit(handler.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)
        headers = {key.lower(): value for key, value in handler.headers.items()}
        with fake.lock:
            fake.hits[path] = fake.hits.get(path, 0) + 1
            fake.queries[path] = query
            fake.headers[path] = headers
            forced = fake.fail_status.get(path, 0)
        if forced != 0:
            self._send_json(handler, forced, {"error": "forced"})
            return

        def qget(name: str, default: str = "") -> str:
            values = query.get(name)
            return values[0] if values else default

        namespace = qget("namespace") or "team"
        if path == "/api/skills":
            self._send_json(
                handler,
                200,
                {
                    "code": 0,
                    "data": {
                        "total": 1234,
                        "skills": [
                            {
                                "slug": "pdf-tools",
                                "name": "PDF 处理",
                                "description": "Read PDFs",
                                "description_zh": "读取 PDF",
                                "ownerName": "root",
                                "category": "office-efficiency",
                                "version": "1.3.0",
                                "downloads": 98000,
                                "stars": 412,
                                "labels": {"requires_api_key": "true"},
                                "namespace": {"handle": "team", "displayName": "PDF Team"},
                            },
                            {
                                "slug": "plain",
                                "name": "Plain",
                                "description": "English only",
                                "version": "0.1.0",
                                "labels": {"requires_api_key": False},
                                "namespace": {"handle": "solo"},
                            },
                        ],
                    },
                },
            )
            return
        if path == "/api/v1/categories":
            self._send_json(
                handler,
                200,
                {
                    "count": 2,
                    "items": [
                        {"key": "office-efficiency", "name": "办公效率", "active": True},
                        {"key": "gone", "name": "下线", "active": False},
                    ],
                },
            )
            return
        if path == "/api/v1/download":
            key = namespace + "/" + qget("slug")
            version = qget("version")
            with fake.lock:
                if version == "":
                    version = fake.latest.get(key, "")
                exists = key + "@" + version in fake.packages
            if not exists:
                self._send_json(handler, 404, {"error": "Version not found"})
                return
            target = (
                fake.cos_url
                + "/zip/"
                + quote(key + "@" + version, safe="-_.~")
                + "?q-signature=secret"
            )
            handler.send_response(302)
            handler.send_header("Location", target)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if path.startswith("/api/v1/skills/"):
            rest = path[len("/api/v1/skills/") :]
            slug, _, suffix = rest.partition("/")
            slug = unquote(slug)
            key = namespace + "/" + slug
            with fake.lock:
                latest = fake.latest.get(key)
                entries = dict(fake.files.get(key + "@" + qget("version", latest or ""), {}))
            if latest is None:
                self._send_json(handler, 404, {"error": "Skill not found"})
                return
            version = qget("version") or latest
            if suffix == "":
                self._send_json(
                    handler,
                    200,
                    {
                        "namespace": {"handle": namespace, "displayName": namespace},
                        "owner": {"displayName": "Owner " + namespace, "handle": namespace},
                        "latestVersion": {
                            "version": latest,
                            "changelog": "latest changes",
                            "createdAt": 1700000000000,
                        },
                        "skill": {
                            "slug": slug,
                            "displayName": "Display " + slug,
                            "summary": "summary en",
                            "summary_zh": "中文简介",
                            "category": "office-efficiency",
                            "stats": {"downloads": 10, "stars": 2, "versions": 2},
                        },
                    },
                )
                return
            if suffix == "versions":
                self._send_json(
                    handler,
                    200,
                    {
                        "versions": [
                            {
                                "version": latest,
                                "changelog": "new",
                                "createdAt": 2,
                                "securityReports": {
                                    "keen": {
                                        "status": "benign",
                                        "statusText": "安全，无风险",
                                        "reportUrl": "https://report.example/1",
                                    },
                                    "other": {
                                        "status": "suspicious",
                                        "statusText": "可疑",
                                        "reportUrl": "javascript:alert(1)",
                                    },
                                },
                            },
                            {"version": "1.0.0", "changelog": "Initial", "createdAt": 1},
                        ]
                    },
                )
                return
            if suffix == "files":
                file_list = [
                    {"path": path_name, "size": len(content), "sha256": "x"}
                    for path_name, content in sorted(entries.items())
                ]
                self._send_json(
                    handler,
                    200,
                    {"count": len(file_list), "files": file_list},
                )
                return
            if suffix == "file":
                file_path = qget("path")
                if file_path == "big.bin":
                    self._send_json(handler, 413, {"error": "File exceeds 1MB"})
                    return
                target = (
                    fake.cos_url
                    + "/file/"
                    + quote(key + "@" + version, safe="-_.~")
                    + "/"
                    + quote(file_path, safe="-_.~")
                )
                handler.send_response(302)
                handler.send_header("Location", target)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
            if suffix == "evaluation":
                if fake.no_eval:
                    self._send_json(handler, 404, {"error": "Evaluation not found"})
                    return
                self._send_json(
                    handler,
                    200,
                    {
                        "dimensions": {
                            "trust": {
                                "items": {
                                    "scan": {"score": 5, "userReason": "ok"}
                                }
                            }
                        },
                        "summary": "internal",
                        "userSummary": "整体良好",
                        "updatedAt": 1700000000000,
                    },
                )
                return
        self._send_json(handler, 404, {"error": "not found"})

    def _serve_cos(self, handler: BaseHTTPRequestHandler, fake: _FakeSkillhub) -> None:
        headers = {key.lower(): value for key, value in handler.headers.items()}
        with fake.lock:
            fake.cos_headers.append(headers)
        escaped_path = urlsplit(handler.path).path
        parts = escaped_path.lstrip("/").split("/", 2)
        parts = [unquote(part) for part in parts]
        if len(parts) < 2:
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        with fake.lock:
            if parts[0] == "zip":
                data = fake.packages.get(parts[1])
                if data is not None:
                    self._send_bytes(handler, 200, data)
                    return
            elif parts[0] == "file" and len(parts) == 3:
                content = fake.files.get(parts[1], {}).get(parts[2])
                if content is not None:
                    self._send_bytes(handler, 200, content)
                    return
        handler.send_response(404)
        handler.send_header("Content-Length", "0")
        handler.end_headers()


@asynccontextmanager
async def _skillhub_env(
    monkeypatch: pytest.MonkeyPatch, api_key: str = ""
) -> AsyncIterator[tuple[_FakeSkillhub, Any, Any, httpx.AsyncClient]]:
    fake = _FakeSkillhub()
    try:
        monkeypatch.setenv("SKILLHUB_BASE_URL", fake.api_url)
        monkeypatch.setenv("SKILLHUB_API_KEY", api_key)
        store = await open_test()
        try:
            await store.projects.put_project(
                models.Project(
                    id="other",
                    key="OTH",
                    name="数据中台",
                    workflow_id="requirement-development-production",
                )
            )
            server = new_server(store=store, docker_ready=False)
            catalog.register_routes(server)
            handler = skillhub_market.register_routes(server)
            app = create_app(server)
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
            ) as client:
                yield fake, store, handler, client
        finally:
            await store.close()
    finally:
        fake.close()


async def _install(client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
    return await client.post("/api/skillhub/install", json=body)


async def test_skillhub_list_whitelists_params_and_normalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "team-secret-key") as (
        fake,
        _store,
        _handler,
        client,
    ):
        response = await client.get(
            "/api/skillhub/skills?keyword=pdf&category=office-efficiency&sortBy=bogus&page=2&pageSize=500&evil=1"
        )
        assert response.status_code == 200, response.text
        assert "team-secret-key" not in response.text
        query = fake.queries["/api/skills"]

        def qget(key: str) -> str:
            return query.get(key, [""])[0]

        for key, want in {
            "keyword": "pdf",
            "category": "office-efficiency",
            "sortBy": "downloads",
            "order": "desc",
            "page": "2",
            "pageSize": "50",
        }.items():
            assert qget(key) == want, (key, qget(key), want, query)
        assert "evil" not in query
        assert fake.headers["/api/skills"].get("x-api-key") == "team-secret-key"
        body = response.json()
        assert body["total"] == 1234 and body["page"] == 2 and len(body["items"]) == 2
        first, second = body["items"]
        assert first["description"] == "读取 PDF"
        assert first["namespace"] == "team"
        assert first["ownerName"] == "PDF Team"
        assert first["labels"]["requires_api_key"] == "true"
        assert first["homepage"] == "https://skillhub.cn/skills/team/pdf-tools"
        assert second["description"] == "English only"
        assert second["labels"]["requires_api_key"] == "false"
        response = await client.get("/api/skillhub/skills?sortBy=score")
        assert response.status_code == 200
        assert fake.queries["/api/skills"].get("sortBy") == ["score"]
        assert fake.queries["/api/skills"].get("pageSize") == ["24"]


async def test_skillhub_without_api_key_sends_no_key_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, _store, _handler, client):
        response = await client.get("/api/skillhub/skills")
        assert response.status_code == 200
        assert "x-api-key" not in fake.headers["/api/skills"]


async def test_skillhub_client_user_key_and_redirect_header_stripping() -> None:
    fake = _FakeSkillhub()
    try:
        fake.publish("team", "pdf-tools", "1.3.0", {"SKILL.md": "# pdf"})
        client = new_skillhub_client(fake.api_url, "team-secret-key")
        key = skillhub_user_key(42, "alice")
        assert len(key) == 16
        assert key != skillhub_user_key(43, "alice")
        assert skillhub_user_key(0, "") == ""
        raw = await client.download("pdf-tools", "team", "1.3.0", key, 1 << 20)
        assert raw
        assert fake.headers["/api/v1/download"].get("x-client-user-id") == key
        assert len(fake.cos_headers) == 1
        for name in ("x-api-key", "x-client-user-id"):
            assert name not in fake.cos_headers[0], (name, fake.cos_headers[0])
    finally:
        fake.close()


async def test_skillhub_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, _store, handler, client):
        handler.client.retry_delay = 0.0
        for upstream, want, hits in (
            (404, 404, 1),
            (429, 429, 2),
            (500, 502, 2),
            (503, 502, 2),
        ):
            with fake.lock:
                fake.fail_status["/api/skills"] = upstream
                fake.hits["/api/skills"] = 0
            response = await client.get("/api/skillhub/skills")
            assert response.status_code == want, (upstream, response.status_code, response.text)
            message = str(response.json().get("error", ""))
            assert message != "" and "SkillHub" in message, message
            assert fake.hit_count("/api/skills") == hits, (upstream, fake.hit_count("/api/skills"))


async def test_skillhub_client_timeout_maps_to_504() -> None:
    class SlowHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            import time

            time.sleep(0.3)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = new_skillhub_client(
            f"http://127.0.0.1:{server.server_address[1]}", ""
        )
        client.timeout = 0.05
        client.retry_delay = 0.0
        with pytest.raises(SkillhubError) as excinfo:
            await client.category_list("")
        error = excinfo.value
        assert error.status == 504 and "超时" in error.message, (error.status, error.message)
    finally:
        server.shutdown()
        server.server_close()


async def test_skillhub_categories_cached_and_filtered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, _store, _handler, client):
        for _ in range(3):
            response = await client.get("/api/skillhub/categories")
            assert response.status_code == 200
            assert "办公效率" in response.text and "下线" not in response.text
        assert fake.hit_count("/api/v1/categories") == 1


async def test_skillhub_detail_versions_files_and_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, _store, _handler, client):
        fake.publish(
            "team",
            "pdf-tools",
            "1.3.0",
            {"SKILL.md": "# PDF\nhello", "bin.dat": b"\xff\xfe\x00"},
        )
        response = await client.get("/api/skillhub/skills/pdf-tools?namespace=team")
        assert response.status_code == 200, response.text
        detail = response.json()
        skill = detail["skill"]
        assert skill["summary"] == "中文简介"
        assert skill["namespace"] == "team"
        assert skill["homepage"] == "https://skillhub.cn/skills/team/pdf-tools"
        assert detail["latestVersion"]["version"] == "1.3.0"
        assert fake.queries["/api/v1/skills/pdf-tools"].get("namespace") == ["team"]

        response = await client.get(
            "/api/skillhub/skills/pdf-tools/versions?namespace=team"
        )
        versions = response.json()["versions"]
        assert len(versions) == 2
        reports = versions[0]["securityReports"]
        assert reports["keen"]["safe"] is True
        assert reports["keen"]["statusText"] == "安全，无风险"
        assert reports["keen"]["reportUrl"] == "https://report.example/1"
        assert reports["other"]["safe"] is False
        assert "reportUrl" not in reports["other"]
        assert "securityReports" not in versions[1]
        assert '"securityReports":null' not in response.text

        response = await client.get(
            "/api/skillhub/skills/pdf-tools/files?namespace=team&version=1.3.0"
        )
        assert response.status_code == 200 and "SKILL.md" in response.text
        response = await client.get(
            "/api/skillhub/skills/pdf-tools/file?namespace=team&version=1.3.0&path=SKILL.md"
        )
        preview = response.json()
        assert (
            response.status_code == 200
            and preview["previewable"] is True
            and preview["content"] == "# PDF\nhello"
        )
        assert fake.cos_url not in response.text and "signature" not in response.text
        response = await client.get(
            "/api/skillhub/skills/pdf-tools/file?namespace=team&path=big.bin"
        )
        preview = response.json()
        assert response.status_code == 200
        assert preview["previewable"] is False and "1MB" in str(preview["reason"])
        response = await client.get(
            "/api/skillhub/skills/pdf-tools/file?namespace=team&path=bin.dat"
        )
        assert response.json()["previewable"] is False
        for bad in (
            "/api/skillhub/skills/pdf-tools/file?path=../etc/passwd",
            "/api/skillhub/skills/pdf-tools?namespace=bad%20ns",
            "/api/skillhub/skills/pdf-tools/files?version=1.0%20rm",
        ):
            bad_response = await client.get(bad)
            assert bad_response.status_code == 400, (bad, bad_response.status_code)
        missing = await client.get("/api/skillhub/skills/missing?namespace=team")
        assert missing.status_code == 404


async def test_skillhub_evaluation_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, _store, _handler, client):
        fake.publish("team", "pdf-tools", "1.3.0", {"SKILL.md": "# pdf"})
        response = await client.get(
            "/api/skillhub/skills/pdf-tools/evaluation?namespace=team"
        )
        body = response.json()
        assert response.status_code == 200 and body["available"] is True
        assert body["userSummary"] == "整体良好" and body.get("dimensions") is not None
        with fake.lock:
            fake.no_eval = True
        response = await client.get(
            "/api/skillhub/skills/pdf-tools/evaluation?namespace=team"
        )
        assert response.status_code == 200 and response.json()["available"] is False


async def test_skillhub_install_snapshots_latest_and_historical_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, store, _handler, client):
        fake.publish(
            "team",
            "pdf-tools",
            "1.0.0",
            {"pdf-tools/SKILL.md": "# old", "pdf-tools/scripts/a.py": "print(1)"},
        )
        large_file = "x" * (2 << 20)
        fake.publish(
            "team",
            "pdf-tools",
            "1.3.0",
            {
                "SKILL.md": "# new",
                "scripts/a.py": "print(2)",
                "references/api.md": large_file,
            },
        )
        response = await _install(
            client,
            {"slug": "pdf-tools", "namespace": "team", "projectId": "platform"},
        )
        assert response.status_code == 201, response.text
        skill = response.json()
        assert skill["id"] == "pdf-tools"
        assert skill["name"] == "Display pdf-tools"
        assert skill["projectId"] == "platform"
        assert skill["description"] == "中文简介"
        assert len(skill["fileRefs"]) == 3
        source = skill["source"]
        assert (
            source["provider"] == "skillhub"
            and source["slug"] == "pdf-tools"
            and source["namespace"] == "team"
            and source["version"] == "1.3.0"
            and source.get("installedAt")
        )
        content = await store.catalog.skill_file_content("pdf-tools", "SKILL.md")
        assert content == b"# new"
        content = await store.catalog.skill_file_content("pdf-tools", "references/api.md")
        assert content == large_file.encode("utf-8")
        response = await _install(
            client,
            {
                "slug": "pdf-tools",
                "namespace": "team",
                "version": "1.0.0",
                "projectId": "other",
                "id": "pdf-legacy",
                "name": "旧版 PDF",
            },
        )
        assert response.status_code == 201, response.text
        legacy = response.json()
        assert legacy["source"]["version"] == "1.0.0"
        assert legacy["name"] == "旧版 PDF" and legacy["id"] == "pdf-legacy"
        assert await store.catalog.skill_file_content("pdf-legacy", "SKILL.md") is not None


async def test_skillhub_install_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, store, _handler, client):
        fake.publish("team", "pdf-tools", "1.3.0", {"SKILL.md": "# pdf"})
        await store.catalog.put_skill(
            models.SkillDefinition(id="taken", name="Taken", project_id="other")
        )
        response = await _install(
            client,
            {
                "slug": "pdf-tools",
                "namespace": "team",
                "projectId": "platform",
                "id": "taken",
            },
        )
        assert response.status_code == 409 and "数据中台" in response.text
        response = await _install(
            client,
            {"slug": "pdf-tools", "namespace": "team", "projectId": "platform"},
        )
        assert response.status_code == 201, response.text
        response = await _install(
            client,
            {
                "slug": "pdf-tools",
                "namespace": "team",
                "projectId": "platform",
                "id": "pdf-again",
            },
        )
        assert response.status_code == 409 and "已安装" in response.text
        for body in (
            {"slug": "pdf-tools", "projectId": ""},
            {"slug": "../x", "projectId": "platform"},
            {"slug": "pdf-tools", "projectId": "platform", "id": "bad id"},
            {"slug": "pdf-tools", "projectId": "platform", "version": "1.0;x"},
        ):
            bad = await _install(client, body)
            assert bad.status_code == 400, (body, bad.status_code, bad.text)
        unknown = await _install(client, {"slug": "pdf-tools", "projectId": "nope"})
        assert unknown.status_code == 404


async def test_skillhub_install_failures_leave_no_skill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, store, handler, client):
        handler.client.retry_delay = 0.0
        big = "x" * (int(assets.SkillFileMaxBytes) + 1)
        fake.publish(
            "team",
            "huge",
            "1.0.0",
            {"SKILL.md": "# huge", "assets/big.txt": big},
        )
        response = await _install(
            client, {"slug": "huge", "namespace": "team", "projectId": "platform"}
        )
        assert response.status_code == 422 and "10MB" in response.text
        assert await store.catalog.skill("huge") is None
        fake.publish("team", "flaky", "1.0.0", {"SKILL.md": "# flaky"})
        with fake.lock:
            fake.fail_status["/api/v1/download"] = 500
        response = await _install(
            client, {"slug": "flaky", "namespace": "team", "projectId": "platform"}
        )
        assert response.status_code == 502
        assert await store.catalog.skill("flaky") is None
        response = await _install(
            client, {"slug": "ghost", "namespace": "team", "projectId": "platform"}
        )
        assert response.status_code == 404


async def test_skillhub_concurrent_install_succeeds_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, store, _handler, client):
        fake.publish("team", "pdf-tools", "1.3.0", {"SKILL.md": "# pdf"})

        async def one(index: int) -> int:
            response = await _install(
                client,
                {
                    "slug": "pdf-tools",
                    "namespace": "team",
                    "projectId": "platform",
                    "id": f"pdf-{index}",
                },
            )
            return response.status_code

        statuses = await asyncio.gather(*(one(i) for i in range(4)))
        assert statuses.count(201) == 1, statuses
        assert statuses.count(409) == 3, statuses
        sourced = [
            skill
            for skill in await store.catalog.skills()
            if getattr(skill, "source", None) is not None
        ]
        assert len(sourced) == 1


async def test_skillhub_update_replaces_files_and_keeps_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, store, _handler, client):
        fake.publish(
            "team", "review", "1.0.0", {"SKILL.md": "# v1", "old.md": "gone soon"}
        )
        response = await _install(
            client,
            {
                "slug": "review",
                "namespace": "team",
                "projectId": "platform",
                "id": "my-review",
            },
        )
        assert response.status_code == 201, response.text
        installed_source = response.json()["source"]
        installed = await store.catalog.skill("my-review")
        assert installed is not None
        installed.name = "团队评审"
        installed.description = "自定义描述"
        installed.shared = True
        await store.catalog.put_skill(installed)
        await store.catalog.put_agent(
            models.AgentDefinition(
                id="reviewer",
                name="评审员",
                project_id="platform",
                skills=["my-review"],
                executor_id="codebuddy",
            )
        )
        fake.publish(
            "team", "review", "1.1.0", {"SKILL.md": "# v1.1", "new.md": "fresh"}
        )
        response = await client.post(
            "/api/skillhub/update", json={"skillId": "my-review"}
        )
        assert response.status_code == 200, response.text
        updated = response.json()
        source = updated["source"]
        assert (
            source["version"] == "1.1.0"
            and updated["name"] == "团队评审"
            and updated["description"] == "自定义描述"
            and updated["shared"] is True
        )
        assert source["installedAt"] == installed_source["installedAt"]
        assert source["updatedAt"] > installed_source["updatedAt"]
        paths = {ref["path"] for ref in updated["fileRefs"]}
        assert "new.md" in paths and "old.md" not in paths and len(paths) == 2
        agent = await store.catalog.agent("reviewer")
        assert agent is not None and agent.skills == ["my-review"]

        response = await client.post(
            "/api/skillhub/update",
            json={"skillId": "my-review", "version": "1.0.0"},
        )
        assert response.status_code == 200
        assert response.json()["source"]["version"] == "1.0.0"
        fake.publish(
            "team",
            "review",
            "2.0.0",
            {
                "SKILL.md": "# v2",
                "big.txt": "y" * (int(assets.SkillFileMaxBytes) + 1),
            },
        )
        response = await client.post(
            "/api/skillhub/update", json={"skillId": "my-review"}
        )
        assert response.status_code == 422
        after = await store.catalog.skill("my-review")
        assert after is not None and after.source.version == "1.0.0"
        content = await store.catalog.skill_file_content("my-review", "SKILL.md")
        assert content == b"# v1"
        await store.catalog.put_skill(
            models.SkillDefinition(id="hand-made", name="Hand", project_id="platform")
        )
        response = await client.post(
            "/api/skillhub/update", json={"skillId": "hand-made"}
        )
        assert response.status_code == 400
        response = await client.post("/api/skillhub/update", json={"skillId": "nope"})
        assert response.status_code == 404


async def test_skillhub_sourced_skill_is_read_only_and_source_tamper_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _skillhub_env(monkeypatch, "") as (fake, store, _handler, client):
        fake.publish("team", "pdf-tools", "1.3.0", {"SKILL.md": "# pdf"})
        response = await _install(
            client,
            {"slug": "pdf-tools", "namespace": "team", "projectId": "platform"},
        )
        assert response.status_code == 201
        files = {"files": ("SKILL.md", b"# hacked", "text/plain")}
        response = await client.post(
            "/api/skills/pdf-tools/files", files=files
        )
        assert response.status_code == 409 and "只读" in response.text
        response = await client.delete("/api/skills/pdf-tools/files/SKILL.md")
        assert response.status_code == 409
        response = await client.get("/api/skills/pdf-tools/files/SKILL.md")
        assert response.status_code == 200
        installed = await store.catalog.skill("pdf-tools")
        assert installed is not None
        response = await client.put(
            "/api/skills",
            json={
                "id": "pdf-tools",
                "name": "改名",
                "description": "新描述",
                "projectId": "platform",
            },
        )
        assert response.status_code == 409 and "只读" in response.text
        response = await client.put(
            "/api/skills",
            json={
                "id": "pdf-tools",
                "name": installed.name,
                "description": installed.description,
                "projectId": "platform",
                "source": {
                    "provider": "skillhub",
                    "slug": "evil",
                    "version": "9.9.9",
                },
            },
        )
        assert response.status_code == 200, response.text
        saved = await store.catalog.skill("pdf-tools")
        assert saved is not None
        assert (
            saved.name == installed.name
            and saved.source is not None
            and saved.source.slug == "pdf-tools"
            and saved.source.version == "1.3.0"
        )
        response = await client.put(
            "/api/skills",
            json={
                "id": "pdf-tools",
                "name": installed.name,
                "description": installed.description,
                "projectId": "platform",
                "shared": True,
            },
        )
        saved = await store.catalog.skill("pdf-tools")
        assert response.status_code == 200 and saved is not None
        assert saved.source is not None and saved.shared is True
        response = await client.put(
            "/api/skills",
            json={
                "id": "forged",
                "name": "Forged",
                "projectId": "platform",
                "source": {"provider": "skillhub", "slug": "x", "version": "1"},
            },
        )
        forged = await store.catalog.skill("forged")
        assert response.status_code == 200 and forged is not None
        assert forged.source is None
        response = await client.post(
            "/api/skills/forged/files",
            files={"files": ("SKILL.md", b"# mine", "text/plain")},
        )
        assert response.status_code == 200, response.text


def test_read_skill_zip_bytes_matches_upload_rules() -> None:
    files = skill_files.read_skill_zip_bytes(
        _zip_bytes(
            {
                "pkg/SKILL.md": "# a",
                "__MACOSX/pkg/._SKILL.md": "",
                "pkg/b/c.txt": "c",
            }
        ),
        "pkg.zip",
        None,
        assets.SkillFileMaxBytes,
    )
    paths = {item.path for item in files}
    assert "SKILL.md" in paths and "b/c.txt" in paths and len(paths) == 2
    with pytest.raises(ValueError) as excinfo:
        skill_files.read_skill_zip_bytes(
            b"not a zip", "bad.zip", None, assets.SkillFileMaxBytes
        )
    assert "bad.zip" in str(excinfo.value)