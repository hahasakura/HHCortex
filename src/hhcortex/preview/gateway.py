"""Preview gateway: HTML/CSS/JS rewriting and HTTP serving."""

from __future__ import annotations

import datetime as dt
import email.utils
import html as html_mod
import mimetypes
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from ..domain import constants, repository_preview
from .archive import read_tar_zst_member, uses_history_api
from .devserver import (
    MAX_REWRITTEN_HTML,
    _go_json_string,
)
from .path import (
    ErrPreviewNotFound,
    parse_preview_path,
    preview_base_path,
    sanitize_archive_member,
)

_PACKAGE_DIR = Path(__file__).resolve().parent
PREVIEW_BACKEND_INTERCEPT_JS = (_PACKAGE_DIR / "backend_intercept.js").read_text(encoding="utf-8")
PREVIEW_HISTORY_SHIM_JS = (_PACKAGE_DIR / "history_shim.js").read_text(encoding="utf-8")

ROOT_ATTR_RE = re.compile(r"(?i)(\s(?:src|href|poster|action)\s*=\s*(['\"]))(/[^/][^'\"]*)")
JS_ROOT_ASSET_RE = re.compile(r"([`'\"])(/(?:assets|static|chunks|media|fonts|css|js|img|images)(?:/[^`'\"]*)?)")
REFERRER_META_RE = re.compile(r"""(?i)<meta\b[^>]*?\sname\s*=\s*(?:"referrer"|'referrer'|referrer\b)[^>]*>""")

_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".cjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "text/xml; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
}


def _mime_type_by_extension(ext: str) -> str:
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type("file" + ext)
    return guessed or ""


def backend_origin(raw: str) -> str:
    value = (raw or "").strip()
    if value == "":
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.hostname is None:
        return ""
    return parts.scheme + "://" + parts.netloc


def preview_csp(frame_ancestors: str, backend: str) -> str:
    ancestors = (frame_ancestors or "").strip()
    if ancestors == "":
        ancestors = "'self'"
    elif "'self'" not in ancestors:
        ancestors = "'self' " + ancestors
    connect = "'none'"
    origin = backend_origin(backend)
    if origin:
        connect = "'self' " + origin
    return (
        "sandbox allow-scripts allow-forms allow-modals allow-downloads allow-same-origin; "
        "frame-ancestors " + ancestors + "; base-uri 'self'; connect-src " + connect + "; form-action 'self'"
    )


def repository_preview_site(rel: str) -> str:
    root, _, rest = (rel or "").partition("/")
    if root != constants.RepositoryPreviewSitesDir:
        return ""
    segment, _, _ = rest.partition("/")
    if not segment.isdigit():
        return ""
    # strconv.Atoi accepts optional signs; n <= 0 rejected and canonical string match rejects leading zeros.
    try:
        n = int(segment, 10)
    except ValueError:
        return ""
    if n <= 0 or segment != str(n):
        return ""
    return root + "/" + segment


def insert_after_head_open(html: str, tag: str) -> tuple[str, bool]:
    lower = html.lower()
    idx = lower.find("<head>")
    if idx >= 0:
        at = idx + len("<head>")
        return html[:at] + tag + html[at:], True
    idx = lower.find("<head ")
    if idx >= 0:
        end = html.find(">", idx)
        if end >= 0:
            at = end + 1
            return html[:at] + tag + html[at:], True
    return html, False


def insert_before_head_close(html: str, tag: str) -> tuple[str, bool]:
    idx = html.lower().find("</head>")
    if idx >= 0:
        return html[:idx] + tag + html[idx:], True
    return html, False


def rewrite_referrer_meta(doc: str) -> str:
    return REFERRER_META_RE.sub('<meta name="referrer" content="same-origin">', doc)


def inject_base_tag(doc: str, prefix: str) -> str:
    if "<base" in doc.lower():
        return doc
    href = prefix or "/"
    if not href.endswith("/"):
        href += "/"
    escaped = html_mod.escape(href, quote=True)
    # HTML escaping escapes ' as &#39; and " as &#34;.
    escaped = escaped.replace("&#x27;", "&#39;").replace("&quot;", "&#34;")
    tag = '<base href="' + escaped + '">'
    out, ok = insert_after_head_open(doc, tag)
    if ok:
        return out
    return tag + doc


def inject_preview_viewport(doc: str) -> str:
    tag = "<style data-af-preview-viewport>html,body{height:100%;min-height:100%;margin:0}</style>"
    if "data-af-preview-viewport" in doc:
        return doc
    out, ok = insert_before_head_close(doc, tag)
    if ok:
        return out
    return tag + doc


def inject_preview_backend(doc: str, prefix: str, backend: str) -> str:
    backend = (backend or "").strip()
    if backend == "" or "data-af-preview-backend" in doc:
        return doc
    raw = _go_json_string(backend)
    prefix_json = _go_json_string(prefix.rstrip("/"))
    if "</script>" in PREVIEW_BACKEND_INTERCEPT_JS:
        return doc
    intercept = PREVIEW_BACKEND_INTERCEPT_JS.replace("__AF_PREFIX__", prefix_json, 1)
    tag = (
        "<script data-af-preview-backend>window.__AGENTFLOW_PREVIEW_BACKEND__="
        + raw
        + ";"
        + intercept
        + "</script>"
    )
    out, ok = insert_after_head_open(doc, tag)
    if ok:
        return out
    return tag + doc


def inject_preview_history(doc: str, prefix: str, routed: bool) -> str:
    prefix = (prefix or "").rstrip("/")
    if prefix == "" or "data-af-preview-history" in doc or "</script>" in PREVIEW_HISTORY_SHIM_JS:
        return doc
    prefix_json = _go_json_string(prefix)
    shim = PREVIEW_HISTORY_SHIM_JS.replace("__AF_PREFIX__", prefix_json).replace(
        "__AF_ROUTED__", "true" if routed else "false"
    )
    tag = "<script data-af-preview-history>" + shim + "</script>"
    out, ok = insert_before_head_close(doc, tag)
    if ok:
        return out
    return tag + doc


def rewrite_root_relative_refs(doc: str, prefix: str) -> str:
    if prefix == "":
        return doc

    def replace(match: re.Match[str]) -> str:
        ref = match.group(3)
        if ref.startswith(prefix + "/") or ref == prefix:
            return match.group(0)
        return match.group(1) + prefix + ref

    return ROOT_ATTR_RE.sub(replace, doc)


def rewrite_css_urls(text: str, prefix: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while True:
        j = text.find("url(", i)
        if j < 0:
            out.append(text[i:])
            break
        out.append(text[i : j + 4])
        k = j + 4
        while k < n and text[k] in (" ", "\t"):
            out.append(text[k])
            k += 1
        if k < n and text[k] in ("'", '"'):
            out.append(text[k])
            k += 1
        if k < n and text[k] == "/" and (k + 1 >= n or text[k + 1] != "/"):
            if not text[k:].startswith(prefix):
                out.append(prefix)
        i = k
    return "".join(out)


def rewrite_js_root_urls(text: str, prefix: str) -> str:
    if prefix == "" or len(text) > MAX_REWRITTEN_HTML:
        return text

    def replace(match: re.Match[str]) -> str:
        ref = match.group(2)
        if ref.startswith(prefix + "/") or ref == prefix:
            return match.group(0)
        return match.group(1) + prefix + ref

    return JS_ROOT_ASSET_RE.sub(replace, text)


def rewrite_preview_html(body: bytes, prefix: str, backend: str, routed: bool) -> bytes:
    if len(body) > MAX_REWRITTEN_HTML:
        return body
    doc = inject_base_tag(body.decode("utf-8", errors="replace"), prefix)
    doc = rewrite_referrer_meta(doc)
    doc = inject_preview_viewport(doc)
    doc = inject_preview_backend(doc, prefix, backend)
    doc = inject_preview_history(doc, prefix, routed)
    doc = rewrite_root_relative_refs(doc, prefix)
    doc = rewrite_css_urls(doc, prefix)
    return doc.encode("utf-8")


def bundle_key(preview) -> str:
    return preview.storage_key or preview.content_sha256


def accepts_html(request) -> bool:
    accept = _header(request, "Accept")
    return accept == "" or "text/html" in accept or "*/*" in accept


def _header(request, name: str) -> str:
    headers = getattr(request, "headers", None)
    if headers is None:
        return ""
    value = headers.get(name)
    if value is not None:
        return str(value)
    lowered = name.lower()
    for key, val in headers.items():
        if str(key).lower() == lowered:
            return str(val)
    return ""


def _request_method(request) -> str:
    return str(getattr(request, "method", "GET") or "GET").upper()


def _request_path(request) -> str:
    url = getattr(request, "url", None)
    if url is not None and hasattr(url, "path"):
        return url.path or "/"
    raw = str(getattr(request, "path", "/") or "/")
    return raw.split("?", 1)[0]


def _request_query(request) -> str:
    url = getattr(request, "url", None)
    if url is not None and hasattr(url, "query"):
        return url.query or ""
    raw = str(getattr(request, "path", "") or "")
    return raw.split("?", 1)[1] if "?" in raw else ""


def _request_host(request) -> str:
    host = _header(request, "Host")
    if host:
        return host
    url = getattr(request, "url", None)
    if url is not None:
        netloc = getattr(url, "netloc", "")
        return netloc or ""
    return ""


def _request_raw_path(request) -> str:
    # Starlette exposes decoded URL path; fall back to the raw scope path if available.
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and scope.get("path"):
        return str(scope["path"])
    return _request_path(request)


def is_navigation(request) -> bool:
    mode = _header(request, "Sec-Fetch-Mode")
    if mode != "":
        return mode == "navigate"
    return _request_method(request) in ("GET", "HEAD") and "text/html" in _header(request, "Accept")


class _MiniResponse:
    def __init__(
        self,
        body: bytes = b"",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        self.body = body
        self.status_code = status_code
        self.headers: dict[str, str] = dict(headers or {})
        if media_type and "content-type" not in {k.lower() for k in self.headers}:
            self.headers["content-type"] = media_type

    @property
    def status(self) -> int:
        return self.status_code


def _response(body: bytes = b"", status_code: int = 200, headers: dict[str, str] | None = None, request=None):
    try:
        from starlette.responses import Response

        return Response(content=body, status_code=status_code, headers=headers)
    except Exception:
        return _MiniResponse(body=body, status_code=status_code, headers=headers)


def _not_found():
    return _response(b"404 page not found\n", 404, {"Content-Type": "text/plain; charset=utf-8"})


def _redirect(location: str):
    return _response(b"", 302, {"Location": location})


def _plain_error(message: str, status: int):
    return _response((message + "\n").encode("utf-8"), status, {"Content-Type": "text/plain; charset=utf-8"})


def _utc_format_http_date(value: dt.datetime | None) -> str:
    if value is None:
        return ""
    if value.year <= 1:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return email.utils.format_datetime(value.astimezone(dt.UTC), usegmt=True)


class GatewayMixin:
    """Gateway methods mixed into preview.service.Service."""

    async def serve_http(self, request):
        raw_path = _request_path(request)
        token, rel, ok = parse_preview_path(raw_path)
        if not ok:
            return _not_found()
        prefix = preview_base_path(token)
        if raw_path.rstrip("/") == prefix and not raw_path.endswith("/"):
            return _redirect(prefix + "/")
        session, preview, ok = await self.lookup_session(token)
        if not ok:
            return _plain_error("preview session expired", 403)
        await self.renew_session(session)
        entry = preview.entry_file
        site = ""
        multi = repository_preview.run_preview_has_repository_sites(preview)
        if multi:
            site = repository_preview_site(rel)
        if site != "":
            prefix += "/" + site
            import posixpath

            entry = posixpath.join(site, entry)
            if rel == entry or (rel == site and not raw_path.endswith("/")):
                query = _request_query(request)
                location = prefix + "/"
                if query:
                    location += "?" + query
                return _redirect(location)
            if rel == site:
                rel = entry
        elif rel == "" or (not multi and raw_path.endswith("/")):
            rel = entry
        spa_fallback = preview.spa_fallback and (not multi or site != "")
        try:
            body, name = await self._member_bytes(request, preview, rel, entry, spa_fallback)
        except Exception:
            return _not_found()
        import posixpath

        ext = posixpath.splitext(name)[1].lower()
        modified = preview.updated_at
        backend = session.backend_url
        if site != "" and site in (preview.site_backends or {}):
            backend = preview.site_backends[site]
        try:
            if multi and name == preview.entry_file:
                from .picker import rewrite_repository_picker

                body = rewrite_repository_picker(body, prefix, entry)
                modified = None
            elif ext in (".html", ".htm"):
                routed = await self._routed_bundle(request, preview, site)
                body = rewrite_preview_html(body, prefix, backend, routed)
                if site != "":
                    modified = None
            elif ext == ".css":
                body = rewrite_css_urls(body.decode("utf-8", errors="replace"), prefix).encode("utf-8")
            elif ext in (".js", ".mjs", ".cjs"):
                body = rewrite_js_root_urls(body.decode("utf-8", errors="replace"), prefix).encode("utf-8")
        except Exception:
            return _not_found()
        headers = self.preview_headers(name, backend)
        return self._serve_content(request, name, modified, body, headers)

    def preview_headers(self, name: str, backend: str) -> dict[str, str]:
        import posixpath

        ext = posixpath.splitext(name)[1].lower()
        ctype = _mime_type_by_extension(ext) or "application/octet-stream"
        headers = {
            "Content-Type": ctype,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "Permissions-Policy": (
                "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=()"
            ),
            "Content-Security-Policy": preview_csp(self.cfg.frame_ancestors, backend),
            "Cache-Control": "no-cache",
        }
        if ext not in (".html", ".htm") and "." in name:
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return headers

    def preview_csp(self, backend: str) -> str:
        return preview_csp(self.cfg.frame_ancestors, backend)

    def _serve_content(self, request, name: str, modified, body: bytes, headers: dict[str, str]):
        with_meta = dict(headers)
        with_meta["Accept-Ranges"] = "bytes"
        if modified is not None:
            last_modified = _utc_format_http_date(modified)
            if last_modified:
                with_meta["Last-Modified"] = last_modified
                since = _header(request, "If-Modified-Since")
                if since:
                    try:
                        parsed = email.utils.parsedate_to_datetime(since)
                        if parsed is not None and parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=dt.UTC)
                        value = modified
                        if value.tzinfo is None:
                            value = value.replace(tzinfo=dt.UTC)
                        if value <= parsed:
                            return _response(b"", 304, {k: v for k, v in with_meta.items() if k not in ("Content-Type", "Content-Length")})
                    except (TypeError, ValueError):
                        pass
        range_header = _header(request, "Range")
        status = 200
        payload = body
        if range_header.startswith("bytes=") and "," not in range_header and len(body) > 0:
            spec = range_header[6:].strip()
            if "-" in spec:
                start_s, end_s = spec.split("-", 1)
                try:
                    if start_s == "":
                        length = int(end_s)
                        start = max(0, len(body) - length)
                        end = len(body) - 1
                    else:
                        start = int(start_s)
                        end = int(end_s) if end_s else len(body) - 1
                    if 0 <= start <= end < len(body):
                        payload = body[start : end + 1]
                        status = 206
                        with_meta["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
                    elif start >= len(body):
                        return _response(
                            b"",
                            416,
                            {"Content-Range": f"bytes */{len(body)}"},
                        )
                except ValueError:
                    pass
        if _request_method(request) == "HEAD":
            payload = b""
        return _response(payload, status, with_meta)

    async def stray_navigation_target(self, request) -> tuple[str, bool]:
        if not is_navigation(request):
            return "", False
        referer = _header(request, "Referer")
        try:
            ref = urlsplit(referer)
        except ValueError:
            return "", False
        if not ref.netloc:
            return "", False
        token, rel, ok = parse_preview_path(ref.path)
        if not ok:
            return "", False
        fetch_site = _header(request, "Sec-Fetch-Site")
        if fetch_site == "same-origin":
            pass
        elif fetch_site == "":
            ref_host = ref.netloc
            req_host = _request_host(request)
            if ref_host.lower() != req_host.lower() and ref_host.lower() != (self.cfg.public_host or "").lower():
                return "", False
        else:
            return "", False
        prefix = preview_base_path(token)
        site = repository_preview_site(rel)
        if site != "":
            _, p, ok = await self.lookup_session(token)
            if ok and repository_preview.run_preview_has_repository_sites(p):
                prefix += "/" + site
        target = prefix + quote(_request_raw_path(request), safe="/:@!$&'()*+,;=-._~%")
        query = _request_query(request)
        if query:
            target += "?" + query
        return target, True

    async def _member_bytes(self, request, preview, rel: str, entry: str, spa_fallback: bool):
        safe = sanitize_archive_member(rel)
        try:
            body = await self.read_member(preview, safe)
            return body, safe
        except FileNotFoundError:
            pass
        except ErrPreviewNotFound:
            pass
        if spa_fallback and safe != entry and accepts_html(request):
            try:
                body = await self.read_member(preview, entry)
                return body, entry
            except Exception:
                raise
        raise FileNotFoundError(safe)

    async def read_member(self, preview, name: str) -> bytes:
        key = bundle_key(preview)
        if key == "":
            raise FileNotFoundError(name)
        obj, _ = await self.store.open(key)
        try:
            return read_tar_zst_member(obj, name, self.limits())
        except FileNotFoundError:
            raise
        finally:
            close = getattr(obj, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass

    async def _routed_bundle(self, request, preview, site: str) -> bool:
        key = bundle_key(preview)
        cache_key = key + ":" + site
        with self.routed_mu:
            if cache_key in self.routed:
                return self.routed[cache_key]
        try:
            obj, _ = await self.store.open(key)
        except Exception:
            return True
        try:
            routed = uses_history_api(obj, self.limits(), site)
        except Exception:
            return True
        finally:
            close = getattr(obj, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
        with self.routed_mu:
            self.routed[cache_key] = routed
        return routed


RewritePreviewHTML = rewrite_preview_html
RewriteRootRelativeRefs = rewrite_root_relative_refs
RewriteCSSURLs = rewrite_css_urls
RewriteJSRootURLs = rewrite_js_root_urls
InjectBaseTag = inject_base_tag
InsertAfterHeadOpen = insert_after_head_open
InsertBeforeHeadClose = insert_before_head_close
RewriteReferrerMeta = rewrite_referrer_meta
InjectPreviewViewport = inject_preview_viewport
InjectPreviewBackend = inject_preview_backend
InjectPreviewHistory = inject_preview_history
BackendOrigin = backend_origin
RepositoryPreviewSite = repository_preview_site

__all__ = [
    "PREVIEW_BACKEND_INTERCEPT_JS",
    "PREVIEW_HISTORY_SHIM_JS",
    "BackendOrigin",
    "GatewayMixin",
    "InjectBaseTag",
    "InjectPreviewBackend",
    "InjectPreviewHistory",
    "InjectPreviewViewport",
    "InsertAfterHeadOpen",
    "InsertBeforeHeadClose",
    "RepositoryPreviewSite",
    "RewriteCSSURLs",
    "RewriteJSRootURLs",
    "RewritePreviewHTML",
    "RewriteReferrerMeta",
    "RewriteRootRelativeRefs",
    "accepts_html",
    "backend_origin",
    "bundle_key",
    "inject_base_tag",
    "inject_preview_backend",
    "inject_preview_history",
    "inject_preview_viewport",
    "insert_after_head_open",
    "insert_before_head_close",
    "is_navigation",
    "preview_csp",
    "repository_preview_site",
    "rewrite_css_urls",
    "rewrite_js_root_urls",
    "rewrite_preview_html",
    "rewrite_referrer_meta",
    "rewrite_root_relative_refs",
]
