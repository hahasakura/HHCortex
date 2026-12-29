"""Foundation tests: studio static assets, feature models, language and routing."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from hhcortex.httpapi import Server, create_app, language, studio
from hhcortex.httpapi import feature_model as fm
from hhcortex.httpapi import gin_helpers as gh


def _request(
    path: str = "/",
    *,
    method: str = "GET",
    headers: list[tuple[str, str]] | None = None,
    query: bytes = b"",
) -> Request:
    raw_headers = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or [])]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query,
        "headers": raw_headers,
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    return Request(scope)


def _client(server: Server) -> httpx.AsyncClient:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    )


def test_build_commit_validation_and_injection(monkeypatch: pytest.MonkeyPatch, tmp_path):
    commit_file = tmp_path / "commit"
    commit_file.write_text("ABCDEF0123456789abcdef0123456789abcdef01\n", encoding="utf-8")
    monkeypatch.delenv("HHCORTEX_COMMIT", raising=False)
    monkeypatch.setenv("HHCORTEX_COMMIT_FILE", str(commit_file))
    assert studio.commit_source() == "ABCDEF0123456789abcdef0123456789abcdef01"
    assert studio.build_commit() == ("abcdef0", "abcdef0123456789abcdef0123456789abcdef01")

    for raw in ("abc123", "zzzzzzz", "a" * 65, "abc-def"):
        monkeypatch.setenv("HHCORTEX_COMMIT", raw)
        assert studio.build_commit() == ("", "")
    monkeypatch.setenv("HHCORTEX_COMMIT", "")
    assert studio.build_commit() == ("abcdef0", "abcdef0123456789abcdef0123456789abcdef01")

    monkeypatch.setenv("HHCORTEX_COMMIT", "1234567")
    assert studio.build_commit() == ("1234567", "1234567")
    injected = studio.inject_build_commit("<html><body>hi</body></html>")
    assert 'class="hhcortex-build"' in injected
    assert ">1234567</span></body>" in injected
    assert 'title="镜像版本 1234567"' in injected
    assert studio.inject_build_commit("<html>no body tag</html>") == "<html>no body tag</html>"

    monkeypatch.setenv("HHCORTEX_COMMIT", "bad")
    assert studio.inject_build_commit("<html><body>hi</body></html>") == "<html><body>hi</body></html>"


def test_studio_metadata_validation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HHCORTEX_RELEASE_VERSION", "v1.2.3-rc.1")
    assert studio.studio_release_version() == "v1.2.3-rc.1"
    for raw in ("1.2.3", "v1.2", "v1.2.3+meta", "release"):
        monkeypatch.setenv("HHCORTEX_RELEASE_VERSION", raw)
        assert studio.studio_release_version() == ""

    monkeypatch.setenv("HHCORTEX_BUILD_DATE", "2026-12-22")
    assert studio.studio_build_date() == "2026-12-22"
    for raw in ("2026-2-1", "2026-12-22T00:00:00Z", "2026-13-40", "today"):
        monkeypatch.setenv("HHCORTEX_BUILD_DATE", raw)
        assert studio.studio_build_date() == ""


def test_stamp_studio_index_hashes_assets_and_injects_metadata(tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    (root / "app.js").write_bytes(b"console.log('app');")
    (root / "style.css").write_bytes(b"body{}")
    digest_js = hashlib.sha256(b"console.log('app');").hexdigest()[:16]
    digest_css = hashlib.sha256(b"body{}").hexdigest()[:16]
    raw = (
        "<html><head>"
        '<script src="/app.js"></script>'
        '<link rel="stylesheet" href="/style.css?v=old">'
        '<script src="/missing.js"></script>'
        "</head><body>hi</body></html>"
    )
    stamped = studio.stamp_studio_index(root, raw).decode("utf-8")
    assert f'src="/app.js?v={digest_js}"' in stamped
    assert f'href="/style.css?v={digest_css}"' in stamped
    assert 'src="/missing.js"' in stamped
    assert "?v=" not in stamped.split('src="/missing.js"')[1]


def test_stamp_studio_index_env_meta_and_build_marker(monkeypatch: pytest.MonkeyPatch, tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    monkeypatch.setenv("AGENTFLOW_APP_DOMAIN", 'app.example.com"<')
    monkeypatch.setenv("HHCORTEX_RELEASE_VERSION", "v2.0.0")
    monkeypatch.setenv("HHCORTEX_BUILD_DATE", "2026-12-22")
    monkeypatch.setenv("HHCORTEX_COMMIT", "abcdef123456")
    raw = b"<html><head></head><body>hi</body></html>"
    stamped = studio.stamp_studio_index(root, raw).decode("utf-8")
    assert '<meta name="agentflow-app-domain" content="app.example.com&#34;&lt;">' in stamped
    assert '<meta name="hhcortex-release-version" content="v2.0.0">' in stamped
    assert '<meta name="hhcortex-build-date" content="2026-12-22">' in stamped
    assert stamped.index("agentflow-app-domain") < stamped.index("hhcortex-release-version")
    assert stamped.index("hhcortex-release-version") < stamped.index("hhcortex-build-date")
    assert stamped.index("hhcortex-build-date") < stamped.index("</head>")
    assert ">abcdef1</span></body>" in stamped


def test_serve_studio_file_direct(tmp_path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "web"
    native = root / "native-chat"
    native.mkdir(parents=True)
    (root / "index.html").write_text(
        '<html><head><script src="/app.js"></script></head><body>index</body></html>',
        encoding="utf-8",
    )
    (root / "vscode.html").write_text("<html><head></head><body>vscode</body></html>", encoding="utf-8")
    (root / "login.html").write_text("<html><body>login</body></html>", encoding="utf-8")
    (root / "app.js").write_bytes(b"console.log(1);")
    (root / "docs").mkdir()
    (root / "docs" / "index.html").write_text("docs-index", encoding="utf-8")
    (native / "index.html").write_text("<html>chat</html>", encoding="utf-8")
    (native / "assets").mkdir()
    (native / "assets" / "main-abcdefgh.js").write_text("chat-js", encoding="utf-8")
    (root / "extensions" / "agentflow-workspace").mkdir(parents=True)
    (root / "extensions" / "agentflow-workspace" / "extension.js").write_text("ext", encoding="utf-8")
    monkeypatch.setenv("HHCORTEX_COMMIT", "1234567")

    root_response = studio.serve_studio_file(_request("/"), root)
    assert root_response.status_code == 200
    assert root_response.headers["cache-control"] == "no-cache"
    assert root_response.headers["content-type"] == "text/html; charset=utf-8"
    assert b"hhcortex-build" in root_response.body
    assert b"/app.js?v=" in root_response.body

    vscode = studio.serve_studio_file(_request("/vscode.html"), root)
    assert vscode.status_code == 200
    assert b"vscode" in vscode.body

    login = studio.serve_studio_file(_request("/login.html"), root)
    assert login.status_code == 200
    assert b"1234567" in login.body
    assert login.headers["cache-control"] == "no-cache"

    chat = studio.serve_studio_file(_request("/chatbot/"), root)
    assert chat.status_code == 200
    assert chat.body == b"<html>chat</html>"
    assert chat.headers["cache-control"] == "no-store"

    hashed = studio.serve_studio_file(_request("/chatbot/assets/main-abcdefgh.js"), root)
    assert hashed.status_code == 200
    assert hashed.body == b"chat-js"
    assert hashed.headers["cache-control"] == "public, max-age=31536000, immutable"

    missing_hashed = studio.serve_studio_file(_request("/chatbot/assets/main-missing1.js"), root)
    assert missing_hashed.status_code == 404
    assert missing_hashed.body == b"404 page not found\n"
    assert missing_hashed.headers["cache-control"] == "no-store"

    extension = studio.serve_studio_file(_request("/extensions/agentflow-workspace/extension.js"), root)
    assert extension.status_code == 200
    assert extension.headers["cache-control"] == "no-store"

    doc_redirect = studio.serve_studio_file(_request("/docs", query=b"q=1"), root)
    assert doc_redirect.status_code == 301
    assert doc_redirect.headers["location"] == "/docs/?q=1"

    docs_index = studio.serve_studio_file(_request("/docs/"), root)
    assert docs_index.status_code == 200
    assert docs_index.body == b"docs-index"

    traversal = studio.serve_studio_file(_request("/../secret.txt"), root)
    assert traversal.status_code == 404
    assert traversal.body == b"404 page not found\n"


async def test_static_spa_fallback_and_directory_redirect(tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("<html><head></head><body>app</body></html>", encoding="utf-8")
    (root / "assets").mkdir()
    (root / "assets" / "app.css").write_text("body{}", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "index.html").write_text("docs", encoding="utf-8")
    server = Server(static_root=root, register_service_routes=False)
    async with _client(server) as client:
        root_response = await client.get("/")
        assert root_response.status_code == 200
        assert root_response.text.startswith("<html>")
        assert root_response.headers["content-type"] == "text/html; charset=utf-8"

        asset = await client.get("/assets/app.css")
        assert asset.status_code == 200
        assert asset.text == "body{}"
        assert asset.headers["content-type"].startswith("text/css")

        docs = await client.get("/docs?tab=1")
        assert docs.status_code == 301
        assert docs.headers["location"] == "/docs/?tab=1"

        missing = await client.get("/missing")
        assert missing.status_code == 404
        assert missing.text == "404 page not found\n"

        api_missing = await client.get("/api/unknown")
        assert api_missing.status_code == 404
        assert api_missing.text == "404 page not found\n"


def test_language_error_translation_and_failure_localization():
    assert language.contains_han("请先登录") is True
    assert language.contains_han("Sign in") is False

    assert language.english_error_message("already english", 400) == "already english"
    assert language.english_error_message("", 400) == "The request could not be accepted. Check the form and try again."
    assert (
        language.english_error_message("请先在个人配置中配置 CodeBuddy API Key 后再使用 CodeBuddy 模型", 400)
        == "Configure your CodeBuddy API Key in personal settings to use this model."
    )
    assert language.english_error_message("某些未知中文错误", 401) == "Sign in to continue."
    assert (
        language.english_error_message("某些未知中文错误", 403)
        == "You do not have permission to perform this action."
    )
    assert language.english_error_message("某些未知中文错误", 404) == "The requested item could not be found."
    assert (
        language.english_error_message("某些未知中文错误", 409)
        == "The item or its dependencies have changed. Refresh and try again."
    )
    assert language.english_error_message("某些未知中文错误", 429) == "Too many requests. Try again in a moment."
    assert (
        language.english_error_message("某些未知中文错误", 503)
        == "The required service is unavailable. Try again in a moment."
    )
    assert (
        language.english_error_message("某些未知中文错误", 500)
        == "The operation could not be completed. Try again or contact your administrator."
    )

    @dataclass
    class Failure:
        code: str
        message: str
        suggestion: str

    original = Failure(code="CLI_NOT_INSTALLED", message="未安装 CLI", suggestion="请检查环境")
    assert language.localize_assistant_failure("zh", original) is original
    localized = language.localize_assistant_failure("en", original)
    assert localized is not original
    assert language.contains_han(localized.message) is False
    assert language.contains_han(localized.suggestion) is False
    assert localized.message == "The selected CLI is not installed on the execution machine."
    known = Failure(code="QUOTA_EXCEEDED", message="中文已被 locale 翻译", suggestion="确认后再试")
    translated = language.localize_assistant_failure("en", known)
    assert language.contains_han(translated.message) is False
    assert language.contains_han(translated.suggestion) is False
    unknown = Failure(code="UNKNOWN_CODE", message="未识别中文", suggestion="未识别建议")
    fallback = language.localize_assistant_failure("en", unknown)
    assert fallback.message == "The assistant could not complete this reply. See the diagnostic report for details."
    assert fallback.suggestion.startswith("Check any operations already completed")

    assert language.request_language(_request(headers=[("X-HHCortex-Language", "en")])) == "en"
    assert language.request_language(_request(headers=[("Accept-Language", "zh-CN")])) == "zh"


def test_feature_model_normalization_and_resolution(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AGENTFLOW_ASSISTANT_MODEL", raising=False)
    monkeypatch.delenv("AGENTFLOW_ASSISTANT_MODELS", raising=False)

    assert fm.assistant_model_engine("default") == ("codebuddy", "default")
    assert fm.assistant_model_engine("codex:gpt-6.1-sol") == ("codex", "gpt-6.1-sol")
    assert fm.assistant_model_engine("claude-code:claude-fable-5-1") == ("claude-code", "claude-fable-5-1")
    assert fm.assistant_model_has_engine_prefix("codex:gpt") is True
    assert fm.assistant_model_has_engine_prefix("gpt") is False
    assert fm.assistant_model_unspecified("default") is True
    assert fm.assistant_model_unspecified("codex:gpt") is False
    assert fm.code_buddy_is_default_model("default-model") is True

    assert fm.assistant_valid_engine_model("gpt-6.1-sol") is True
    for bad in ("", "-dash", "has space", "quote\"", "back`tick", "slash\\", "a" * 129):
        assert fm.assistant_valid_engine_model(bad) is False

    assert fm.assistant_engine_label("codex") == "Codex"
    assert fm.assistant_engine_label("claude-code") == "Claude Code"
    assert fm.assistant_engine_label("codebuddy") == "CodeBuddy"
    assert fm.assistant_engine_credential_field("codebuddy") == "codeBuddyApiKey"
    assert fm.assistant_engine_credential_field("codex") == "codexApiKey"
    assert fm.assistant_engine_credential_field("claude-code") == "claudeCodeApiKey"
    assert fm.assistant_engine_credential_field("opencode") == "agentCli.opencode"
    assert fm.assistant_engine_missing_key("codex") == "请先在个人配置中配置 Codex API Key 后再使用 Codex 模型"

    assert fm.normalize_feature_model("") == "default"
    assert fm.normalize_feature_model("gpt-5") == "gpt-5"
    assert fm.normalize_feature_model("codebuddy:gpt-5") == "codebuddy:gpt-5"
    assert fm.normalize_feature_model("codex:gpt-6.1-sol") == "codex:gpt-6.1-sol"
    for bad in ("-bad", "codex:has space", "codex:"):
        with pytest.raises(Exception) as exc:
            fm.normalize_feature_model(bad)
        assert str(exc.value) == fm.FEATURE_MODEL_ERROR

    catalog = fm.assistant_fixed_catalog()
    assert catalog == {"default": "default", "models": [{"id": "default", "name": "CLI 默认模型"}]}
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_MODEL", "model-a")
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_MODELS", "model-b, model-a, model-c")
    catalog = fm.assistant_fixed_catalog()
    assert catalog["default"] == "model-a"
    assert [m["id"] for m in catalog["models"]] == ["model-a", "model-b", "model-c"]
    assert fm.assistant_engine_builtin_models("codebuddy") == [
        {"id": "model-a", "name": "model-a"},
        {"id": "model-b", "name": "model-b"},
        {"id": "model-c", "name": "model-c"},
    ]
    monkeypatch.delenv("AGENTFLOW_ASSISTANT_MODEL", raising=False)
    monkeypatch.delenv("AGENTFLOW_ASSISTANT_MODELS", raising=False)
    assert fm.assistant_engine_builtin_models("codex") == [{"id": "gpt-6.1-sol", "name": "GPT-6.1 Sol"}]
    assert fm.assistant_engine_builtin_models("unknown") == []

    user = SimpleNamespace(
        codex_api_key="key-codex",
        codex_base_url="",
        claude_code_api_key="",
        claude_code_base_url="",
        code_buddy_api_key="",
        code_buddy_base_url="",
        codex_models=[{"id": "gpt-custom", "name": "Custom", "efforts": ["high"]}],
        claude_code_models=[],
        code_buddy_models=[],
        agent_cli_credentials={"opencode": {"api_key": "key-oc", "base_url": "https://oc", "models": []}},
        assistant_defaults=SimpleNamespace(executor="codex", model="gpt-default"),
    )
    options = {option["id"]: option for option in fm.assistant_engine_options(user, sponsored=True)}
    assert options["codebuddy"]["configured"] is True
    assert options["codebuddy"]["personal"] is False
    assert options["codex"]["configured"] is True
    assert options["opencode"]["configured"] is True
    assert options["claude-code"]["configured"] is False
    assert fm.assistant_engine_credential(user, "opencode") == ("key-oc", "https://oc")
    assert fm.assistant_engine_credential_field("opencode") == "agentCli.opencode"
    assert fm.assistant_saved_models(user, "codex")[0]["id"] == "gpt-custom"
    assert fm.assistant_saved_models(user, "codex")[0]["efforts"] == ["high"]

    assert fm.personal_default_model(user) == "codex:gpt-default"
    assert fm.feature_default_model(user, "codex") == "codex:gpt-default"
    assert fm.feature_default_model(user, "claude-code") == "claude-code:claude-fable-5-1"
    assert fm.feature_default_model(user, "codebuddy") == "codebuddy:default"
    assert fm.resolve_feature_model(user, "") == "codex:gpt-default"
    assert fm.resolve_feature_model(user, "codex:gpt-custom") == "codex:gpt-custom"
    assert fm.resolve_feature_model(user, "codex:default") == "codex:gpt-default"
    with pytest.raises(Exception) as exc:
        fm.resolve_feature_model(user, "claude-code:claude-fable-5-1")
    assert str(exc.value) == fm.assistant_engine_missing_key("claude-code")

    empty_user = SimpleNamespace(
        codex_api_key="",
        codex_base_url="",
        claude_code_api_key="",
        claude_code_base_url="",
        code_buddy_api_key="",
        code_buddy_base_url="",
        codex_models=[],
        claude_code_models=[],
        code_buddy_models=[],
        agent_cli_credentials={},
        assistant_defaults=SimpleNamespace(executor="", model=""),
    )
    with pytest.raises(Exception) as exc:
        fm.resolve_feature_model(empty_user, "")
    assert str(exc.value) == fm.FEATURE_CREDENTIALS_ERROR
    assert fm.personal_default_model(empty_user) == ""


async def test_route_matching_registration_ranking_and_handlers():
    server = Server(register_service_routes=False)

    async def _async_echo(request: Request, srv: Server) -> dict[str, object]:
        assert srv is server
        return {"path": request.url.path, "q": gh.query(request, "q")}

    def _sync_item(request: Request) -> dict[str, str]:
        return {"id": request.path_params.get("id", "")}

    def _wildcard(request: Request) -> bytes:
        return ("wild:" + request.path_params.get("path", "")).encode()

    async def _none(request: Request) -> None:
        return None

    async def _error(request: Request) -> None:
        raise gh.HTTPError(418, "短错误")

    async def _value_error(request: Request) -> None:
        raise ValueError("值错误")

    server.add_route("GET,POST", "/api/echo", _async_echo)
    server.get("/api/items/:id", _sync_item, name="item")
    server.get("/api/items/special", _sync_item, name="special")
    server.get("/files/*path", _wildcard)
    server.any("/api/none", _none)
    server.get("/api/error", _error)
    server.get("/api/value-error", _value_error)

    @server.get("/api/decorated")
    async def _decorated() -> dict[str, bool]:
        return {"decorated": True}

    assert server.match_route_path("GET", "/api/items/42") == ("/api/items/:id", {"id": "42"})
    assert server.match_route_path("GET", "/api/items/special") == ("/api/items/special", {})
    assert server.match_route_path("GET", "/files/a/b.txt") == ("/files/*path", {"path": "/a/b.txt"})
    assert server.match_route_path("POST", "/api/items/42") is None

    async with _client(server) as client:
        echo = await client.get("/api/echo?q=1")
        assert echo.status_code == 200
        assert echo.content == b'{"path":"/api/echo","q":"1"}'
        posted = await client.post("/api/echo")
        assert posted.status_code == 200

        item = await client.get("/api/items/42")
        assert item.content == b'{"id":"42"}'
        special = await client.get("/api/items/special")
        assert special.content == b'{"id":""}'
        wildcard = await client.get("/files/a/b.txt")
        assert wildcard.content == b"wild:/a/b.txt"

        none = await client.get("/api/none")
        assert none.status_code == 200
        assert none.content == b'{"ok":true}'
        erased = await client.delete("/api/none")
        assert erased.status_code == 200

        decorated = await client.get("/api/decorated")
        assert decorated.content == b'{"decorated":true}'

        http_error = await client.get("/api/error")
        assert http_error.status_code == 418
        assert http_error.content.decode("utf-8") == '{"error":"短错误"}'
        value_error = await client.get("/api/value-error")
        assert value_error.status_code == 400
        assert value_error.content.decode("utf-8") == '{"error":"值错误"}'

    late_server = Server(register_service_routes=False)
    app = create_app(late_server)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:

        async def _late(request: Request) -> dict[str, str]:
            return {"late": request.url.path}

        late_server.get("/api/late/:name", _late)
        response = await client.get("/api/late/added")
        assert response.status_code == 200
        assert response.content == b'{"late":"/api/late/added"}'