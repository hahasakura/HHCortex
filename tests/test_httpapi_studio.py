"""Studio static asset serving tests."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

from hhcortex.httpapi import Server, create_app, studio


def _client(static_root: Path | str | None = None) -> httpx.AsyncClient:
    server = Server(static_root=static_root, register_service_routes=False)
    app = create_app(server)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    )


def _sha16(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


async def test_studio_index_stamps_assets_with_content_hash() -> None:
    root = studio.default_static_root()
    js = (root / "app.js").read_bytes()
    css = (root / "observability.css").read_bytes()
    async with _client() as client:
        response = await client.get("/")
        assert response.status_code == 200
        html = response.text
    assert f"/app.js?v={_sha16(js)}" in html
    assert "/app.js?v=20260820s6" not in html
    assert "/app.js?v=20260820s5" not in html
    assert f'/observability.css?v={_sha16(css)}"' in html


async def test_studio_stylesheet_changes_invalidate_url_without_editing_index(tmp_path: Path) -> None:
    index = (
        '<html><head><link rel="stylesheet" '
        'href="/observability.css?v=20261031metrics2"></head></html>'
    )
    (tmp_path / "index.html").write_text(index, encoding="utf-8")
    previous_url = ""
    async with _client(tmp_path) as client:
        for css in (
            ".node-activity-inline{color:gray}",
            ".node-activity-inline.is-running{animation:shimmer 2.4s infinite}",
        ):
            (tmp_path / "observability.css").write_text(css, encoding="utf-8")
            url = "/observability.css?v=" + _sha16(css.encode("utf-8"))
            response = await client.get("/")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache"
            assert f'href="{url}"' in response.text
            assert "20261031metrics2" not in response.text
            assert url != previous_url
            asset = await client.get(url)
            assert asset.status_code == 200
            assert asset.text == css
            previous_url = url


async def test_studio_chatbot_cache_control(tmp_path: Path) -> None:
    immutable = "public, max-age=31536000, immutable"
    native = tmp_path / "native-chat"
    assets = native / "assets"
    assets.mkdir(parents=True)
    files = {
        "native-chat/index.html": b'<script src="/chatbot/assets/main-CiKeIPH5.js"></script>',
        "native-chat/preview.html": b"Preview",
        "native-chat/prompt-editor.js": b"Prompt editor",
        "native-chat/assets/main-CiKeIPH5.js": b"Main module",
        "native-chat/assets/ReferenceInput-DP7mt_8J.css": b".reference-input {}",
        "native-chat/assets/logo-XY0-1_qA.svg": b"<svg/>",
        "native-chat/assets/stable.js": b"Stable module",
    }
    for rel, data in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    cases = {
        "/chatbot/": "no-store",
        "/chatbot/preview.html": "no-store",
        "/chatbot/prompt-editor.js": "no-store",
        "/chatbot/assets/stable.js?v=manual": "no-store",
        "/chatbot/assets/main-CiKeIPH5.js": immutable,
        "/chatbot/assets/ReferenceInput-DP7mt_8J.css": immutable,
        "/chatbot/assets/logo-XY0-1_qA.svg": immutable,
    }
    async with _client(tmp_path) as client:
        for path, cache in cases.items():
            response = await client.get(path)
            assert response.status_code == 200, path
            assert response.headers["cache-control"] == cache, path
        missing = await client.get("/chatbot/assets/missing-AbCd1234.js")
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"


async def test_studio_vscode_page_stamps_assets_with_content_hash() -> None:
    root = studio.default_static_root()
    js = (root / "vscode.js").read_bytes()
    want = _sha16(js)
    async with _client() as client:
        response = await client.get("/vscode.html")
        assert response.status_code == 200
        html = response.text
        assert f"/vscode.js?v={want}" in html
        assert 'id="workbench"' in html
        assert response.headers["x-frame-options"] == "SAMEORIGIN"
        assert "frame-ancestors 'self'" in response.headers["content-security-policy"]


async def test_studio_index_injects_app_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_APP_DOMAIN", "hhcortex-test.example.com")
    async with _client() as client:
        response = await client.get("/")
        assert response.status_code == 200
        html = response.text
    want = '<meta name="agentflow-app-domain" content="hhcortex-test.example.com"></head>'
    assert want in html
    assert "<script>" not in html


async def test_studio_pages_show_short_build_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HHCORTEX_COMMIT", "60FC455aabbccddeeff001122334455667788990")
    files = {
        "index.html": '<html><head></head><body><div id="app"></div></body></html>',
        "login.html": '<html><body class="login-page"></body></html>',
        "vscode.html": '<html><body><div id="workbench"></div></body></html>',
    }
    for name, body in files.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    want = (
        'class="hhcortex-build" title="镜像版本 '
        '60fc455aabbccddeeff001122334455667788990">60fc455</span>'
    )
    async with _client(tmp_path) as client:
        for path in ("/", "/login.html", "/vscode.html"):
            response = await client.get(path)
            assert response.status_code == 200
            body = response.text
            assert want in body, path
            assert "<script>" not in body, path
            assert "position:fixed;right:12px;bottom:8px" in body


async def test_studio_pages_show_commit_baked_by_docker_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HHCORTEX_COMMIT", "")
    commit_file = tmp_path / "hhcortex-commit"
    commit_file.write_text(
        "60fc455aabbccddeeff001122334455667788990\n", encoding="utf-8"
    )
    monkeypatch.setenv("HHCORTEX_COMMIT_FILE", str(commit_file))
    (tmp_path / "index.html").write_text(
        "<html><body></body></html>", encoding="utf-8"
    )
    async with _client(tmp_path) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert ">60fc455</span>" in response.text


async def test_studio_pages_show_sha256_build_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HHCORTEX_COMMIT", "60fc455a" * 8)
    (tmp_path / "index.html").write_text(
        "<html><body></body></html>", encoding="utf-8"
    )
    async with _client(tmp_path) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert ">60fc455</span>" in response.text


async def test_studio_pages_omit_unsafe_or_missing_build_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HHCORTEX_COMMIT_FILE", str(tmp_path / "missing"))
    (tmp_path / "index.html").write_text(
        "<html><body></body></html>", encoding="utf-8"
    )
    async with _client(tmp_path) as client:
        for commit in ("", "60fc45", "<img src=x onerror=alert(1)>", "60fc455;rm", "not-a-sha"):
            monkeypatch.setenv("HHCORTEX_COMMIT", commit)
            response = await client.get("/")
            assert "hhcortex-build" not in response.text, commit
            assert "onerror" not in response.text, commit


async def test_studio_serves_gongfeng_oauth_done_page() -> None:
    async with _client() as client:
        response = await client.get("/gongfeng-oauth-done.html")
        page = response.text
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert "<script>" not in page
        assert '<script src="/gongfeng-oauth-done.js" defer></script>' in page
        for want in (
            "工蜂授权已完成",
            "可以关闭此页面回到原页面继续",
            'id="closePage"',
            "关闭页面",
            'href="/"',
            "打开平台",
        ):
            assert want in page, want
        script_response = await client.get("/gongfeng-oauth-done.js")
        script = script_response.text
        assert script_response.status_code == 200
        assert "javascript" in script_response.headers["content-type"]
        for want in (
            "new BroadcastChannel('agentflow-gongfeng-oauth')",
            "postMessage({type:'gongfeng-oauth-completed'})",
            "window.close()",
            "setTimeout(showManual,500)",
        ):
            assert want in script, want
        for leak in ("location.search", "location.hash", "code", "state", "token"):
            assert leak not in script, leak


async def test_studio_serves_site_icons() -> None:
    icons = {
        "/favicon.svg": "image/svg+xml",
        "/favicon.png": "image/png",
        "/favicon.ico": "image/",
        "/apple-touch-icon.png": "image/png",
    }
    async with _client() as client:
        for path, want_type in icons.items():
            response = await client.get(path + "?v=2")
            assert response.status_code == 200, path
            assert response.content, path
            assert response.headers["content-type"].startswith(want_type), path
        for page in ("/", "/vscode.html"):
            html = (await client.get(page)).text
            for link in (
                '<link rel="icon" type="image/svg+xml" href="/favicon.svg?v=',
                '<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=',
            ):
                assert link in html, (page, link)


async def test_studio_release_version_is_stamped_only_for_release_tags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "index.html").write_text(
        "<html><head></head><body></body></html>", encoding="utf-8"
    )
    async with _client(tmp_path) as client:
        for version in ("v0.4.1-rc.1", "", "main", "<img src=x onerror=alert(1)>"):
            monkeypatch.setenv("HHCORTEX_RELEASE_VERSION", version)
            body = (await client.get("/")).text
            want = version == "v0.4.1-rc.1"
            got = '<meta name="hhcortex-release-version" content="v0.4.1-rc.1">' in body
            assert got == want
            assert "onerror" not in body


def test_studio_stamps_build_date(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HHCORTEX_BUILD_DATE", "2026-12-02")
    got = studio.stamp_studio_index(
        tmp_path, "<html><head></head><body></body></html>"
    ).decode("utf-8")
    assert '<meta name="hhcortex-build-date" content="2026-12-02">' in got
