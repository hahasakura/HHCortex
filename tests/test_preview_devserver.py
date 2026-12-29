"""Preview devserver tests."""

from __future__ import annotations

from hhcortex.preview import (
    RewriteDevServerCSS,
    RewriteDevServerHTML,
    RewriteDevServerLocation,
    RewriteDevServerScript,
    dev_server_cookie_prefix,
    rewrite_dev_server_css,
    rewrite_dev_server_html,
    rewrite_dev_server_location,
    rewrite_dev_server_script,
)


def test_rewrite_dev_server_html() -> None:
    raw = (
        '<!doctype html><html><head><meta name="referrer" content="no-referrer">'
        '<script type="module" src="/@vite/client"></script></head>'
        '<body><img src="/logo.svg"></body></html>'
    )
    out = rewrite_dev_server_html(raw.encode(), "/devpreview/r/5173/", 5173).decode()
    intercept = out.find("<script data-af-dev-server>")
    assert intercept >= 0
    assert intercept < out.find('src="/devpreview/r/5173/@vite/client"')
    assert 'var root = "/devpreview/r/5173"' in out
    assert "String(5173)" in out
    assert "data-af-preview-history" in out
    assert 'content="same-origin"' in out
    assert 'src="/devpreview/r/5173/logo.svg"' in out
    assert 'src="/devpreview/r/5173/@vite/client"' in out
    assert "<base" not in out
    again = rewrite_dev_server_html(out.encode(), "/devpreview/r/5173", 5173).decode()
    assert again.count("data-af-dev-server") == 1


def test_rewrite_dev_server_module_specifiers() -> None:
    prefix = "/devpreview/r/5173"
    html = rewrite_dev_server_html(
        b'<head><script type="module">import { injectIntoGlobalHook } from "/@react-refresh";</script></head>',
        prefix,
        5173,
    ).decode()
    assert 'from "/devpreview/r/5173/@react-refresh"' in html

    js = (
        'import React from "/node_modules/.vite/deps/react.js?v=1";'
        'import "/src/a.css";import{x}from\'/src/x.ts\';'
        'const m = import ( "/src/lazy.tsx" );export * from "/src/re.ts";'
        'Array.from("/not/a/module");fetch("/api");importScripts("/sw.js");'
        'import "//cdn.example.com/a.js";import "./rel.js";'
        'import "/devpreview/r/5173/done.js";'
    )
    out = rewrite_dev_server_script(js.encode(), prefix).decode()
    for want in (
        'from "/devpreview/r/5173/node_modules/.vite/deps/react.js?v=1"',
        'import "/devpreview/r/5173/src/a.css"',
        "from'/devpreview/r/5173/src/x.ts'",
        'import ( "/devpreview/r/5173/src/lazy.tsx" )',
        'export * from "/devpreview/r/5173/src/re.ts"',
        'Array.from("/not/a/module")',
        'fetch("/api")',
        'importScripts("/sw.js")',
        'import "//cdn.example.com/a.js"',
        'import "./rel.js"',
        'import "/devpreview/r/5173/done.js"',
    ):
        assert want in out, (want, out)

    vite_css = rewrite_dev_server_script(
        b'const __vite__css = ".card{background:url(/bg.svg)}"', prefix
    ).decode()
    assert "url(/devpreview/r/5173/bg.svg)" in vite_css
    plain = rewrite_dev_server_script(b'const s = "url(/x)"', prefix).decode()
    assert plain == 'const s = "url(/x)"'
    css = rewrite_dev_server_css(b".a{background:url(/bg.svg)}", prefix).decode()
    assert css == ".a{background:url(/devpreview/r/5173/bg.svg)}"

    assert rewrite_dev_server_html == RewriteDevServerHTML
    assert rewrite_dev_server_script == RewriteDevServerScript
    assert rewrite_dev_server_css == RewriteDevServerCSS


def test_rewrite_dev_server_location() -> None:
    prefix = "/devpreview/r/5173"
    cases = {
        "/login?next=/a": prefix + "/login?next=/a",
        "http://localhost:5173/home#x": prefix + "/home#x",
        "http://127.0.0.1:5173": prefix,
        prefix + "/already": prefix + "/already",
        "http://localhost:3000/other": "http://localhost:3000/other",
        "https://sso.example.com/login": "https://sso.example.com/login",
        "relative/path": "relative/path",
    }
    for raw, want in cases.items():
        assert rewrite_dev_server_location(raw, prefix, 5173) == want
    assert rewrite_dev_server_location == RewriteDevServerLocation


def test_dev_server_cookie_prefix_separates_runs_on_one_port() -> None:
    a = dev_server_cookie_prefix("/devpreview/run-a/3000")
    b = dev_server_cookie_prefix("/devpreview/run-b/3000/")
    assert a == "af_devpreview_run-a_3000_"
    assert b == "af_devpreview_run-b_3000_"
    assert dev_server_cookie_prefix("/devpreview/r.x;y/file") == "af_devpreview_r_x_y_file_"
    html = rewrite_dev_server_html(
        b"<html><head></head><body></body></html>", "/devpreview/run-a/3000", 3000
    ).decode()
    assert 'var cookiePrefix = "af_devpreview_run-a_3000_"' in html
    assert "__AF_" not in html