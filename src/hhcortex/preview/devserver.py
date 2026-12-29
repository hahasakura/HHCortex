"""Dev-server HTML/script/CSS rewriting."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

_PACKAGE_DIR = Path(__file__).resolve().parent
DEV_SERVER_INTERCEPT_JS = (_PACKAGE_DIR / "devserver_intercept.js").read_text(encoding="utf-8")

DEV_SERVER_SCRIPT_MAX = 16 << 20
MAX_REWRITTEN_HTML = 2 << 20

_DEV_SERVER_IMPORT_RE = re.compile(r"(\bfrom\s*|\bimport\s*\(?\s*)([\"'])(/[^/\"'\s][^\"'\s]*)([\"'])")
_DEV_SERVER_SCRIPT_RE = re.compile(r"(?is)(<script\b[^>]*>)(.*?)(</script>)")


def _rewrite_referrer_meta(html: str) -> str:
    from .gateway import rewrite_referrer_meta

    return rewrite_referrer_meta(html)


def _rewrite_root_relative_refs(html: str, prefix: str) -> str:
    from .gateway import rewrite_root_relative_refs

    return rewrite_root_relative_refs(html, prefix)


def _rewrite_css_urls(text: str, prefix: str) -> str:
    from .gateway import rewrite_css_urls

    return rewrite_css_urls(text, prefix)


def _inject_preview_history(html: str, prefix: str, routed: bool) -> str:
    from .gateway import inject_preview_history

    return inject_preview_history(html, prefix, routed)


def _insert_after_head_open(html: str, tag: str) -> tuple[str, bool]:
    from .gateway import insert_after_head_open

    return insert_after_head_open(html, tag)


def _go_json_string(value: str) -> str:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def rewrite_dev_server_imports(src: str, prefix: str) -> str:
    if prefix == "" or "/" not in src:
        return src

    def replace(match: re.Match[str]) -> str:
        if match.group(2) != match.group(4):
            return match.group(0)
        ref = match.group(3)
        if ref == prefix or ref.startswith(prefix + "/"):
            return match.group(0)
        return match.group(1) + match.group(2) + prefix + ref + match.group(4)

    return _DEV_SERVER_IMPORT_RE.sub(replace, src)


def rewrite_dev_server_html(body: bytes, prefix: str, port: int) -> bytes:
    if len(body) > MAX_REWRITTEN_HTML:
        return body
    prefix = prefix.rstrip("/")
    html = _rewrite_referrer_meta(body.decode("utf-8", errors="replace"))

    def rewrite_script(match: re.Match[str]) -> str:
        parts = match.groups()
        if len(parts) != 3 or "data-af-" in parts[0]:
            return match.group(0)
        return parts[0] + rewrite_dev_server_imports(parts[1], prefix) + parts[2]

    html = _DEV_SERVER_SCRIPT_RE.sub(rewrite_script, html)
    html = _rewrite_root_relative_refs(html, prefix)
    html = _rewrite_css_urls(html, prefix)
    html = inject_dev_server_intercept(html, prefix, port)
    html = _inject_preview_history(html, prefix, True)
    return html.encode("utf-8")


def rewrite_dev_server_script(body: bytes, prefix: str) -> bytes:
    if len(body) > DEV_SERVER_SCRIPT_MAX:
        return body
    prefix = prefix.rstrip("/")
    src = rewrite_dev_server_imports(body.decode("utf-8", errors="replace"), prefix)
    if "__vite__css" in src:
        src = _rewrite_css_urls(src, prefix)
    return src.encode("utf-8")


def rewrite_dev_server_css(body: bytes, prefix: str) -> bytes:
    if len(body) > DEV_SERVER_SCRIPT_MAX:
        return body
    return _rewrite_css_urls(body.decode("utf-8", errors="replace"), prefix.rstrip("/")).encode("utf-8")


def dev_server_cookie_prefix(prefix: str) -> str:
    out = ["af_"]
    for ch in (prefix or "").strip("/"):
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "-":
            out.append(ch)
        else:
            out.append("_")
    out.append("_")
    return "".join(out)


def inject_dev_server_intercept(html: str, prefix: str, port: int) -> str:
    if "data-af-dev-server" in html or "</script>" in DEV_SERVER_INTERCEPT_JS:
        return html
    prefix_json = _go_json_string(prefix)
    cookie_json = _go_json_string(dev_server_cookie_prefix(prefix))
    script = (
        DEV_SERVER_INTERCEPT_JS.replace("__AF_PREFIX__", prefix_json)
        .replace("__AF_PORT__", str(port))
        .replace("__AF_COOKIE__", cookie_json)
    )
    tag = "<script data-af-dev-server>" + script + "</script>"
    out, ok = _insert_after_head_open(html, tag)
    if ok:
        return out
    index = html.lower().find("<html")
    if index >= 0:
        end = html.find(">", index)
        if end >= 0:
            at = end + 1
            return html[:at] + tag + html[at:]
    return tag + html


def rewrite_dev_server_location(raw: str, prefix: str, port: int) -> str:
    raw = (raw or "").strip()
    prefix = prefix.rstrip("/")
    if raw == "":
        return raw
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    is_abs = bool(parsed.scheme) or raw.startswith("//")
    if is_abs or raw.startswith("//"):
        # urlsplit("//host/path") has netloc but no scheme.
        scheme = parsed.scheme or "http"
        hostname = (parsed.hostname or "").lower()
        local = hostname in ("localhost", "127.0.0.1", "0.0.0.0", "::1")
        try:
            port_value = parsed.port
        except ValueError:
            return raw
        effective_port = str(port_value) if port_value is not None else ("443" if scheme == "https" else "80")
        if not local or effective_port != str(port):
            return raw
        # Drop scheme/host/userinfo; keep path/query/fragment.
        path = parsed.path or ""
        query = parsed.query
        fragment = parsed.fragment
        if path != prefix and not path.startswith(prefix + "/"):
            path = prefix + path
        return urlunsplit(("", "", path, query, fragment))
    if not parsed.path.startswith("/"):
        return raw
    path = parsed.path
    if path != prefix and not path.startswith(prefix + "/"):
        path = prefix + path
    # A relative URL with query/fragment.
    return urlunsplit(("", "", path, parsed.query, parsed.fragment))


RewriteDevServerHTML = rewrite_dev_server_html
RewriteDevServerScript = rewrite_dev_server_script
RewriteDevServerCSS = rewrite_dev_server_css
DevServerCookiePrefix = dev_server_cookie_prefix
RewriteDevServerLocation = rewrite_dev_server_location

__all__ = [
    "DEV_SERVER_INTERCEPT_JS",
    "DEV_SERVER_SCRIPT_MAX",
    "DevServerCookiePrefix",
    "RewriteDevServerCSS",
    "RewriteDevServerHTML",
    "RewriteDevServerLocation",
    "RewriteDevServerScript",
    "dev_server_cookie_prefix",
    "inject_dev_server_intercept",
    "rewrite_dev_server_css",
    "rewrite_dev_server_html",
    "rewrite_dev_server_imports",
    "rewrite_dev_server_location",
    "rewrite_dev_server_script",
]