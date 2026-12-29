"""Foundation tests for middleware, error rewriting and trailing slashes."""

from __future__ import annotations

import httpx

from hhcortex.httpapi import Server, create_app
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.trailing_slash_compat import trailing_slash_entity


def _build_server() -> Server:
    server = Server(register_service_routes=False)

    async def _echo(request):
        return gh.json_response({"ok": True, "path": request.url.path})

    async def _zh_error(request):
        return gh.json_response({"z": 1, "error": "只有项目成员可以修改"}, 403)

    async def _cred_error(request):
        return gh.json_response({"error": "请先在个人配置中配置 CodeBuddy API Key 后再使用 CodeBuddy 模型"}, 400)

    async def _success(request):
        return gh.json_response({"error": "成功响应不重写"}, 200)

    async def _big(request):
        return gh.json_response({"data": "x" * 2000})

    async def _any(request):
        return gh.json_response({"data": "x" * 200})

    async def _html(request):
        return gh.text_response("<html>ok</html>", 200, "text/html; charset=utf-8")

    async def _js(request):
        return gh.text_response("console.log(1)", 200, "text/javascript; charset=utf-8")

    server.get("/api/echo", _echo)
    server.get("/api/zh-error", _zh_error)
    server.get("/api/cred-error", _cred_error)
    server.get("/api/success", _success)
    server.get("/api/big", _big)
    server.get("/api/stream", _big)
    server.get("/api/knowledge/documents/doc/preview", _big)
    server.any("/api/any-head", _any)
    server.get("/app.js", _js)
    server.get("/", _html)
    server.get("/chatbot/preview.html", _html)
    server.get("/vscode.html", _html)
    return server


def _client(server: Server | None = None) -> httpx.AsyncClient:
    app = create_app(server or _build_server())
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    )


async def test_security_headers_and_cache_controls():
    async with _client() as client:
        response = await client.get("/api/echo")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert response.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

        root = await client.get("/")
        assert root.headers["cache-control"] == "no-store"
        assert root.headers["x-frame-options"] == "DENY"

        js = await client.get("/app.js")
        assert js.headers["cache-control"] == "no-cache"
        immutable = await client.get("/app.js?v=release")
        assert immutable.headers["cache-control"] == "public, max-age=31536000, immutable"

        preview = await client.get("/chatbot/preview.html")
        assert preview.headers["x-frame-options"] == "SAMEORIGIN"
        assert preview.headers["content-security-policy"].startswith("sandbox allow-scripts;")

        vscode = await client.get("/vscode.html")
        assert vscode.headers["x-frame-options"] == "SAMEORIGIN"
        assert "'unsafe-eval'" in vscode.headers["content-security-policy"]


async def test_cors_same_origin_and_preflight_and_cross_origin_denied():
    async with _client() as client:
        same = await client.get("/api/echo", headers={"Origin": "http://testserver"})
        assert same.status_code == 200
        assert same.headers["access-control-allow-origin"] == "http://testserver"
        assert same.headers["access-control-allow-headers"] == "Content-Type"
        assert same.headers["access-control-allow-methods"] == "GET,PUT,POST,PATCH,DELETE,OPTIONS"
        vary = ", ".join(same.headers.get_list("vary"))
        assert "Origin" in vary
        assert "Accept-Language" in vary
        assert "Cookie" in vary
        assert "X-HHCortex-Language" in vary

        cross = await client.get("/api/echo", headers={"Origin": "http://evil.example"})
        assert cross.status_code == 403
        assert cross.content == b'{"error":"cross-origin request denied"}'

        preflight = await client.options("/api/echo", headers={"Origin": "http://testserver"})
        assert preflight.status_code == 204
        assert preflight.content == b""
        assert preflight.headers["access-control-allow-origin"] == "http://testserver"

        plain_options = await client.options("/api/echo")
        assert plain_options.status_code == 204
        assert "access-control-allow-origin" not in plain_options.headers

        denied_options = await client.options("/api/echo", headers={"Origin": "http://evil.example"})
        assert denied_options.status_code == 403
        assert denied_options.content == b'{"error":"cross-origin request denied"}'


async def test_gzip_compression_and_exclusions():
    async with _client() as client:
        response = await client.get("/api/big", headers={"Accept-Encoding": "gzip"})
        assert response.status_code == 200
        assert response.headers["content-encoding"] == "gzip"
        vary = ", ".join(response.headers.get_list("vary"))
        assert "Accept-Encoding" in vary
        assert "Accept-Language" in vary
        assert "content-length" not in response.headers
        assert response.content == b'{"data":"' + b"x" * 2000 + b'"}'

        plain = await client.get("/api/big", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers
        assert plain.content == b'{"data":"' + b"x" * 2000 + b'"}'

        head = await client.request("HEAD", "/api/any-head", headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in head.headers

        stream = await client.get("/api/stream", headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in stream.headers

        knowledge = await client.get("/api/knowledge/documents/doc/preview", headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in knowledge.headers

        sse = await client.get(
            "/api/big",
            headers={"Accept-Encoding": "gzip", "Accept": "text/event-stream"},
        )
        assert "content-encoding" not in sse.headers


async def test_language_headers_and_english_error_rewrite():
    async with _client() as client:
        chinese = await client.get("/api/zh-error")
        assert chinese.status_code == 403
        assert chinese.headers["content-language"] == "zh-CN"
        assert chinese.content.decode("utf-8") == '{"z":1,"error":"只有项目成员可以修改"}'

        english = await client.get(
            "/api/zh-error",
            headers={"X-HHCortex-Language": "en"},
        )
        assert english.status_code == 403
        assert english.headers["content-language"] == "en"
        assert english.content.decode("utf-8") == (
            '{"error":"You do not have permission to perform this action.","z":1}'
        )

        missing = await client.get(
            "/api/cred-error",
            headers={"X-HHCortex-Language": "en"},
        )
        assert missing.status_code == 400
        assert missing.content.decode("utf-8") == (
            '{"error":"Configure your CodeBuddy API Key in personal settings to use this model."}'
        )

        success = await client.get("/api/success", headers={"X-HHCortex-Language": "en"})
        assert success.status_code == 200
        assert success.content.decode("utf-8") == '{"error":"成功响应不重写"}'

        cookie_english = await client.get(
            "/api/zh-error",
            headers={"Cookie": "hhcortex_lang=en", "Accept-Language": "zh-CN"},
        )
        assert cookie_english.headers["content-language"] == "en"
        assert cookie_english.content.decode("utf-8").startswith('{"error":"You do not')

        explicit_zh = await client.get(
            "/api/zh-error",
            headers={"Cookie": "hhcortex_lang=en", "X-HHCortex-Language": "zh"},
        )
        assert explicit_zh.headers["content-language"] == "zh-CN"
        assert explicit_zh.content.decode("utf-8") == '{"z":1,"error":"只有项目成员可以修改"}'


def test_trailing_slash_entity_classification():
    assert trailing_slash_entity("users/") == "users"
    assert trailing_slash_entity("auth/tokens/") == "auth/tokens"
    assert trailing_slash_entity("auth/tokens/abc") == "auth/tokens"
    assert trailing_slash_entity("users/1/extra/") == "users"
    assert trailing_slash_entity("projects/") == "projects"


async def test_trailing_slash_compat_responses_and_route_errors():
    async with _client() as client:
        users_get = await client.get("/api/users/")
        assert users_get.status_code == 405
        assert users_get.content == b'{"error":"method not allowed"}'
        assert "allow" not in users_get.headers

        otel_post = await client.post("/api/otel/")
        assert otel_post.status_code == 404
        assert otel_post.content == b"404 page not found\n"
        assert otel_post.headers["content-type"] == "text/plain; charset=utf-8"

        tokens_delete = await client.delete("/api/auth/tokens/")
        assert tokens_delete.status_code == 401
        assert tokens_delete.content.decode("utf-8") == '{"error":"请先登录后管理个人 Token"}'

        wrong_method = await client.post("/api/echo")
        assert wrong_method.status_code == 405
        assert wrong_method.content == b'{"error":"method not allowed"}'
        assert "allow" not in wrong_method.headers

        missing = await client.get("/not-api/")
        assert missing.status_code == 404
        assert missing.content == b"404 page not found\n"