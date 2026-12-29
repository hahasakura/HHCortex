"""Preview gateway tests."""

from __future__ import annotations

import io
import json
import shutil
import subprocess

import pytest
from test_preview_support import FakeRequest, archive_of

from hhcortex.domain import models
from hhcortex.preview import (
    PREVIEW_HISTORY_SHIM_JS,
    Config,
    Limits,
    Service,
    backend_origin,
    inject_base_tag,
    rewrite_css_urls,
    rewrite_js_root_urls,
    rewrite_preview_html,
    rewrite_root_relative_refs,
)
from hhcortex.preview import gateway as gateway_mod

LIMITS = Limits(max_files=20, max_compressed=1 << 20, max_expanded=1 << 20)


def _history_shim_from(html: str) -> str:
    marker = "<script data-af-preview-history>"
    idx = html.find(marker)
    assert idx >= 0, f"history shim missing: {html}"
    body = html[idx + len(marker) :]
    end = body.find("</script>")
    assert end >= 0, f"history shim unterminated: {html}"
    return body[:end]


def test_rewrite_preview_html_injects_history_shim() -> None:
    got = rewrite_preview_html(
        b"<html><head><title>x</title></head><body>hi</body></html>",
        "/preview/tok",
        "https://api.example.com",
        True,
    ).decode()
    want = PREVIEW_HISTORY_SHIM_JS.replace("__AF_PREFIX__", '"/preview/tok"').replace(
        "__AF_ROUTED__", "true"
    )
    assert _history_shim_from(got) == want
    base = got.find('<base href="/preview/tok/">')
    at = got.find("<script data-af-preview-history>")
    assert base >= 0 and base <= at <= got.find("</head>")
    again = rewrite_preview_html(got.encode(), "/preview/tok", "", True).decode()
    assert again.count("data-af-preview-history") == 1
    static = rewrite_preview_html(
        b"<html><head></head><body></body></html>", "/preview/tok", "", False
    ).decode()
    assert "var routed = false;" in _history_shim_from(static)


def test_rewrite_preview_html_pins_referrer_policy() -> None:
    src = (
        '<html><head><meta name="referrer" content="no-referrer">'
        "<META content='origin' NAME='Referrer'>"
        "<meta name=referrer content=strict-origin>"
        '<meta name="description" content="referrer">'
        '<meta data-name="referrer" content="kept"></head><body></body></html>'
    )
    got = rewrite_preview_html(src.encode(), "/preview/tok", "", True).decode()
    assert got.count('<meta name="referrer" content="same-origin">') == 3
    for declared in ('content="no-referrer"', "content='origin'", "content=strict-origin"):
        assert declared not in got
    for kept in ('<meta name="description" content="referrer">', '<meta data-name="referrer" content="kept">'):
        assert kept in got


class CountingStore:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self.blobs = blobs
        self.opens: dict[str, int] = {}

    async def put(self, *_args, **_kwargs) -> None:
        return None

    async def open(self, key: str):
        self.opens[key] = self.opens.get(key, 0) + 1
        data = self.blobs.get(key)
        if data is None:
            raise FileNotFoundError(key)
        return io.BytesIO(data), None

    async def delete(self, *_args, **_kwargs) -> None:
        return None


async def test_routed_bundle_scans_each_archive_once() -> None:
    store = CountingStore(
        {
            "spa": archive_of(
                LIMITS,
                {
                    "index.html": '<script type="module" src="/assets/app.js"></script>',
                    "assets/app.js": 'history.pushState(null,"","/x")',
                },
            ),
            "static": archive_of(
                LIMITS,
                {"index.html": "<p>hi</p>", "assets/app.js": "console.log(1)"},
            ),
        }
    )
    svc = Service(
        None,
        store,
        Config(max_files=LIMITS.max_files, max_compressed=LIMITS.max_compressed, max_expanded=LIMITS.max_expanded),
    )
    req = FakeRequest("GET", "/preview/tok/")
    for _ in range(2):
        assert await svc._routed_bundle(req, models.RunPreview(storage_key="spa"), "") is True
        assert await svc._routed_bundle(req, models.RunPreview(content_sha256="static"), "") is False
    assert store.opens["spa"] == 1
    assert store.opens["static"] == 1
    assert await svc._routed_bundle(req, models.RunPreview(storage_key="gone"), "") is True


async def test_stray_navigation_target_returns_to_preview() -> None:
    svc = Service(None, None, Config(public_host="hhcortex.example.com"))
    token = "ab" * 16
    page = "https://hhcortex.example.com/preview/" + token + "/skills"

    def navigate(referer: str) -> dict[str, str]:
        return {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin", "Referer": referer}

    cases = [
        (
            "location.href to a root path",
            "GET",
            "/login?next=%2Fskills",
            "hhcortex.example.com",
            navigate(page),
            "/preview/" + token + "/login?next=%2Fskills",
        ),
        (
            "link to the site root",
            "GET",
            "/",
            "hhcortex.example.com",
            navigate(page),
            "/preview/" + token + "/",
        ),
        (
            "form post",
            "POST",
            "/api/login",
            "hhcortex.example.com",
            navigate(page),
            "/preview/" + token + "/api/login",
        ),
        (
            "plain HTTP without fetch metadata",
            "GET",
            "/plugins",
            "hhcortex.example.com",
            {
                "Accept": "text/html,application/xhtml+xml",
                "Referer": "http://hhcortex.example.com/preview/" + token + "/",
            },
            "/preview/" + token + "/plugins",
        ),
        (
            "proxy rewrote Host",
            "GET",
            "/plugins",
            "127.0.0.1:8080",
            {
                "Accept": "text/html",
                "Referer": "http://hhcortex.example.com/preview/" + token + "/",
            },
            "/preview/" + token + "/plugins",
        ),
        (
            "subresource",
            "GET",
            "/logo.png",
            "hhcortex.example.com",
            {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Site": "same-origin", "Referer": page},
            "",
        ),
        (
            "api call without fetch metadata",
            "GET",
            "/api/runs",
            "hhcortex.example.com",
            {"Accept": "application/json", "Referer": page},
            "",
        ),
        (
            "other site posing as a preview page",
            "GET",
            "/",
            "hhcortex.example.com",
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "cross-site",
                "Referer": "https://evil.example/preview/" + token + "/",
            },
            "",
        ),
        (
            "other host without fetch metadata",
            "GET",
            "/",
            "hhcortex.example.com",
            {"Accept": "text/html", "Referer": "http://evil.example/preview/" + token + "/"},
            "",
        ),
        (
            "platform page",
            "GET",
            "/",
            "hhcortex.example.com",
            navigate("https://hhcortex.example.com/#/runs/r1"),
            "",
        ),
        (
            "typed into the address bar",
            "GET",
            "/",
            "hhcortex.example.com",
            {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none"},
            "",
        ),
    ]
    for _name, method, target, host, headers, want in cases:
        req = FakeRequest(
            method,
            "http://" + host + target,
            headers=headers,
            host=host,
            scope_path=target.split("?", 1)[0],
        )
        got, ok = await svc.stray_navigation_target(req)
        assert (got, ok) == (want, bool(want)), _name


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_preview_history_shim_keeps_routes_under_preview_path() -> None:
    prefix = "/preview/" + "ab" * 16

    def shim(routed: bool) -> str:
        html = rewrite_preview_html(
            b"<html><head></head><body></body></html>", prefix, "", routed
        ).decode()
        return json.dumps(_history_shim_from(html))

    script = (
        """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const routedCode = """
        + shim(True)
        + """
const staticCode = """
        + shim(False)
        + """
const origin = 'https://hhcortex.test';
const prefix = '"""
        + prefix
        + """';
const other = '/preview/' + 'cd'.repeat(16);

function open(path, state, code = routedCode) {
  const listeners = [];
  const navigateListeners = [];
  const timers = [];
  const entries = [{ url: new URL(path, origin), state: state === undefined ? null : state }];
  let index = 0;
  const document = { baseURI: origin + prefix + '/' };
  const at = () => entries[index].url;
  const assigned = [];
  const replaced = [];
  const location = {
    get href() { return at().href; },
    get origin() { return at().origin; },
    get protocol() { return at().protocol; },
    get host() { return at().host; },
    get pathname() { return at().pathname; },
    get search() { return at().search; },
    get hash() { return at().hash; },
    assign(url) { assigned.push(new URL(url, document.baseURI).href); },
    replace(url) { replaced.push(new URL(url, document.baseURI).href); },
  };
  const target = url => {
    const next = new URL(String(url), document.baseURI);
    if (next.origin !== origin) throw new Error('SecurityError: ' + next.href);
    return next;
  };
  const history = {
    get state() { return structuredClone(entries[index].state); },
    pushState(state, title, url) {
      const next = url == null ? new URL(at()) : target(url);
      entries.splice(index + 1, entries.length, { url: next, state: structuredClone(state) });
      index++;
    },
    replaceState(state, title, url) {
      entries[index] = { url: url == null ? at() : target(url), state: structuredClone(state) };
    },
  };
  const window = {
    history, location,
    navigation: { addEventListener(type, fn) { if (type === 'navigate') navigateListeners.push(fn); } },
    addEventListener(type, fn, capture) { listeners.push({ type, fn, capture: !!capture }); },
  };
  const fire = async type => {
    for (const capture of [true, false]) {
      for (const l of listeners) {
        if (l.type !== type || l.capture !== capture) continue;
        l.fn({ type });
        for (let i = 0; i < 10; i++) await null;
      }
    }
  };
  const timer = (fn, ms) => (ms > 1000 ? timers.push(fn) : setTimeout(fn, ms));
  vm.runInNewContext(code, { window, document, URL, Promise, setTimeout: timer });
  return {
    window, history, location, fire, assigned, replaced,
    go(delta) { index += delta; return fire('popstate'); },
    elapse() { timers.splice(0).forEach(fn => fn()); },
    paths: () => entries.map(e => e.url.pathname + e.url.search + e.url.hash),
    click(attrs, init) {
      const link = {
        closest: () => link,
        getAttribute: name => (name in attrs ? attrs[name] : null),
        hasAttribute: name => name in attrs,
      };
      const ev = Object.assign({ button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, defaultPrevented: false, target: link, preventDefault() { ev.defaultPrevented = true; } }, init);
      for (const l of listeners) if (l.type === 'click') l.fn(ev);
      return ev.defaultPrevented;
    },
    navigate(url, init = {}) {
      const { sameDocument = false, ...rest } = init;
      const ev = Object.assign({ destination: { url: new URL(url, document.baseURI).href, sameDocument }, cancelable: true, formData: null, downloadRequest: null, navigationType: 'push', defaultPrevented: false, preventDefault() { ev.defaultPrevented = true; } }, rest);
      for (const fn of navigateListeners) fn(ev);
      return ev.defaultPrevented;
    },
  };
}
const settle = () => new Promise(resolve => setTimeout(resolve, 0));

(async () => {
  const tab = open(prefix + '/');
  assert.equal(tab.location.pathname, '/', 'router boots on its own root');
  tab.history.replaceState({ idx: 0 }, '');
  assert.equal(tab.location.pathname, '/');
  await settle();
  assert.equal(tab.location.pathname, prefix + '/');
  assert.deepEqual(tab.history.state, { idx: 0 });

  tab.history.pushState({ idx: 1 }, '', '/skills?tab=hot#top');
  assert.equal(tab.location.pathname, '/skills', 'router reads its own path right after the write');
  await settle();
  assert.deepEqual(tab.paths(), [prefix + '/', prefix + '/skills?tab=hot#top']);

  tab.history.replaceState({ current: '/skills' }, '', origin + '/skills?tab=hot#top');
  tab.history.pushState({ current: '/plugins' }, '', origin + '/plugins');
  await settle();
  assert.deepEqual(tab.paths(), [prefix + '/', prefix + '/skills?tab=hot#top', prefix + '/plugins']);

  let seen = '';
  tab.window.addEventListener('popstate', () => { seen = tab.location.pathname; });
  await tab.go(-1);
  assert.equal(seen, '/skills', 'popstate listeners see the app path');
  await settle();
  assert.equal(tab.location.pathname, prefix + '/skills');
  assert.deepEqual(tab.history.state, { current: '/skills' });
  await tab.go(-1);
  assert.equal(seen, '/');
  await settle();
  assert.equal(tab.location.pathname, prefix + '/');

  tab.history.pushState(null, '', prefix + '/kept');
  assert.equal(tab.location.pathname, prefix + '/kept');
  tab.history.pushState(null, '', 'relative');
  assert.equal(tab.location.pathname, prefix + '/relative');
  assert.throws(() => tab.history.pushState(null, '', 'https://elsewhere.test/x'), /SecurityError/);

  const redirect = open(prefix + '/');
  redirect.history.pushState(null, '', '/login');
  assert.equal(redirect.location.pathname, '/login');
  await settle();
  assert.deepEqual(redirect.paths(), [prefix + '/', prefix + '/login']);

  const late = open(prefix + '/skills?tab=hot#top', { idx: 2 });
  assert.equal(late.location.href, origin + '/skills?tab=hot#top', 'deep link boots on the app path');
  await late.fire('load');
  await settle();
  assert.equal(late.location.pathname, '/skills', 'a router started after load still reads its own path');
  late.history.replaceState({ idx: 2 }, '');
  await settle();
  assert.equal(late.location.href, origin + prefix + '/skills?tab=hot#top');
  assert.deepEqual(late.history.state, { idx: 2 });
  late.elapse();
  assert.equal(late.location.pathname, prefix + '/skills');

  const resumed = open(prefix + '/skills?tab=hot', { idx: 3 });
  assert.equal(resumed.location.pathname, '/skills', 'a router resuming its own state reads its own path');
  resumed.window.addEventListener('popstate', () => {});
  assert.equal(resumed.location.pathname, '/skills');
  await settle();
  assert.equal(resumed.location.href, origin + prefix + '/skills?tab=hot', 'listening for popstate ends the boot');
  assert.deepEqual(resumed.history.state, { idx: 3 });
  resumed.window.addEventListener('popstate', () => {});
  assert.equal(resumed.location.pathname, prefix + '/skills');

  const idle = open(prefix + '/skills');
  await idle.fire('load');
  idle.elapse();
  assert.equal(idle.location.pathname, prefix + '/skills', 'a router that never starts gives the address back');

  const page = open(prefix + '/about?x=1', null, staticCode);
  assert.equal(page.location.pathname, prefix + '/about', 'pages without a router keep their address');
  await page.fire('load');
  page.elapse();
  assert.equal(page.location.pathname, prefix + '/about');
  assert.equal(page.click({ href: '/contact' }), true);
  assert.deepEqual(page.assigned, [origin + prefix + '/contact']);

  const links = open(prefix + '/');
  assert.equal(links.click({ href: '/guide?x=1#h' }), true, 'the unprefixed address carries no usable Referer');
  assert.deepEqual(links.paths(), [prefix + '/'], 'the page leaves its own entry under the preview path');
  assert.equal(links.click({ href: '/plugins', rel: 'noopener noreferrer' }), true);
  assert.deepEqual(links.assigned, [origin + prefix + '/guide?x=1#h', origin + prefix + '/plugins']);
  for (const [why, attrs, init] of [
    ['router handled the click', { href: '/plugins' }, { defaultPrevented: true }],
    ['modifier click', { href: '/plugins' }, { ctrlKey: true }],
    ['new window', { href: '/plugins', target: '_blank' }],
    ['download', { href: '/report.csv', download: '' }],
    ['already under the preview path', { href: prefix + '/plugins' }],
    ['another preview', { href: other + '/' }],
    ['other origin', { href: 'https://elsewhere.test/' }],
    ['blob URL', { href: 'blob:' + origin + '/0f3c' }],
  ]) {
    assert.equal(links.click(attrs, init), !!(init && init.defaultPrevented), why);
  }
  assert.equal(links.assigned.length, 2);

  const scripted = open(prefix + '/');
  assert.equal(scripted.navigate('/login?next=%2F'), true, 'location.href while booting');
  assert.deepEqual(scripted.paths(), [prefix + '/'], 'the page leaves its own entry under the preview path');
  assert.equal(scripted.navigate('/signin', { navigationType: 'replace' }), true);
  assert.equal(scripted.navigate('/', { navigationType: 'reload' }), true);
  assert.deepEqual(scripted.assigned, [origin + prefix + '/login?next=%2F']);
  assert.deepEqual(scripted.replaced, [origin + prefix + '/signin', origin + prefix + '/']);
  for (const [why, url, init] of [
    ['history write', '/plugins', { sameDocument: true }],
    ['browser-initiated', '/plugins', { cancelable: false }],
    ['traversal', '/plugins', { navigationType: 'traverse' }],
    ['form post', '/api/login', { formData: {} }],
    ['download', '/report.csv', { downloadRequest: '' }],
    ['already under the preview path', prefix + '/plugins'],
    ['another preview', other + '/'],
    ['other origin', 'https://elsewhere.test/'],
    ['blob URL', 'blob:' + origin + '/0f3c'],
  ]) {
    assert.equal(scripted.navigate(url, init), false, why);
  }
  assert.equal(scripted.assigned.length + scripted.replaced.length, 3);
})().catch(err => { console.error(err); process.exit(1); });
"""
    )
    node = shutil.which("node")
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"history shim behaviour:\n{result.stdout}\n{result.stderr}"


# --- Preview gateway branches ---


def test_gateway_rewrite_branches() -> None:
    prefix = "/preview/token"
    html = (
        '<html><head data-x="1"><meta name=referrer content=no-referrer></head><body>'
        '<img src="/assets/a.png"><a href="/route">x</a>'
        "<style>.a{background:url( '/img/a.png')}</style></body></html>"
    )
    out = rewrite_preview_html(html.encode(), prefix, "https://api.example/path", False).decode()
    for want in (
        '<base href="/preview/token/">',
        'content="same-origin"',
        "data-af-preview-backend",
        "data-af-preview-history",
        "/preview/token/assets/a.png",
        "/preview/token/img/a.png",
    ):
        assert want in out
    assert inject_base_tag('<base href="/">x', prefix) == '<base href="/">x'
    assert inject_base_tag("plain", "").startswith('<base href="/">')
    large = b"x" * (gateway_mod.MAX_REWRITTEN_HTML + 1)
    assert rewrite_preview_html(large, prefix, "", False) == large
    css = rewrite_css_urls('url(//cdn/a) url("/already/a") url(/x)', prefix)
    assert "url(/preview/token/x)" in css
    assert "/preview/token//cdn" not in css
    js = rewrite_js_root_urls("\"/assets/a\" '/api/x'", prefix)
    assert '"/preview/token/assets/a"' in js
    assert "/preview/token/api" not in js
    assert rewrite_root_relative_refs('<img src="/a.png">', prefix) == '<img src="/preview/token/a.png">'


async def test_gateway_navigation_headers_and_csp() -> None:
    svc = Service(
        None,
        None,
        Config(public_host="public.example", frame_ancestors="https://parent.example"),
    )
    token = "a" * 32
    req_fetch = FakeRequest(
        "GET",
        "https://public.example/login?q=1",
        headers={
            "Referer": "https://public.example/preview/" + token + "/index.html",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
        },
        host="public.example",
        scope_path="/login",
    )
    req_bad = FakeRequest(
        "GET",
        "https://public.example/login",
        headers={
            "Referer": "https://public.example/preview/" + token + "/",
            "Sec-Fetch-Mode": "cors",
        },
        host="public.example",
        scope_path="/login",
    )
    req_post = FakeRequest(
        "POST",
        "http://public.example/login",
        headers={
            "Referer": "http://public.example/preview/" + token + "/",
            "Accept": "text/html",
        },
        host="public.example",
        scope_path="/login",
    )
    tests = [(req_fetch, True), (req_bad, False), (req_post, False)]
    for req, want_ok in tests:
        _target, ok = await svc.stray_navigation_target(req)
        assert ok is want_ok
    headers = svc.preview_headers("app.abc.js", "https://api.example/a")
    assert "https://api.example" in headers["Content-Security-Policy"]
    assert "immutable" in headers["Cache-Control"]
    assert backend_origin("file:///tmp/x") == ""
    assert svc.config().public_host == "public.example"