"""Studio static/SPA file serving with build metadata stamping."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
from datetime import date
from pathlib import Path

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from . import gin_helpers as gh

STUDIO_RELEASE_VERSION_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$")
STUDIO_ASSET_REF_RE = re.compile(r"""((?:href|src)=")(/[^"]+\.(?:js|css))(\?v=[^"]*)?(")""")
STUDIO_HASHED_CHAT_ASSET_RE = re.compile(r"^assets/[^/]+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+$")
DEFAULT_BUILD_COMMIT_FILE = "/app/hhcortex-commit"
DEFAULT_STATIC_SUBDIR = "web"


def default_static_root() -> Path:
    configured = os.environ.get("HHCORTEX_STATIC_ROOT", "").strip()
    if configured:
        return Path(configured)
    # src/hhcortex/httpapi/studio.py -> repository root
    return Path(__file__).resolve().parents[3] / DEFAULT_STATIC_SUBDIR


def studio_release_version() -> str:
    version = os.environ.get("HHCORTEX_RELEASE_VERSION", "").strip()
    if STUDIO_RELEASE_VERSION_RE.match(version):
        return version
    return ""


def studio_build_date() -> str:
    raw = os.environ.get("HHCORTEX_BUILD_DATE", "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            return ""
    return ""


def commit_source() -> str:
    raw = os.environ.get("HHCORTEX_COMMIT", "").strip()
    if raw:
        return raw
    path = os.environ.get("HHCORTEX_COMMIT_FILE", "").strip() or DEFAULT_BUILD_COMMIT_FILE
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def build_commit() -> tuple[str, str]:
    raw = commit_source().strip().lower()
    if len(raw) < 7 or len(raw) > 64:
        return "", ""
    for ch in raw:
        if not (("0" <= ch <= "9") or ("a" <= ch <= "f")):
            return "", ""
    return raw[:7], raw


def inject_build_commit(html: str) -> str:
    short, full = build_commit()
    if short == "" or "</body>" not in html:
        return html
    label = (
        "<style>.hhcortex-build{position:fixed;right:12px;bottom:8px;z-index:35;margin:0;"
        "font:11px/1 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.02em;"
        "color:#7c7c82;user-select:text}</style>"
        f'<span class="hhcortex-build" title="{gh.go_html_escape("镜像版本 " + full)}">'
        f"{gh.go_html_escape(short)}</span></body>"
    )
    return html.replace("</body>", label, 1)


def stamp_studio_index(static_root: Path | str, raw: bytes | str) -> bytes:
    html = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    root = Path(static_root)

    def _replace(match: re.Match[str]) -> str:
        prefix = match.group(1)
        ref = match.group(2)
        suffix = match.group(4)
        name = ref.lstrip("/")
        try:
            body = (root / name).read_bytes()
        except OSError:
            return match.group(0)
        digest = hashlib.sha256(body).hexdigest()[:16]
        return prefix + ref + "?v=" + digest + suffix

    html = STUDIO_ASSET_REF_RE.sub(_replace, html)
    domain = os.environ.get("AGENTFLOW_APP_DOMAIN", "").strip()
    if domain == "":
        domain = os.environ.get("APP_DOMAIN", "").strip()
    if domain != "" and "</head>" in html:
        tag = f'<meta name="agentflow-app-domain" content="{gh.go_html_escape(domain)}"></head>'
        html = html.replace("</head>", tag, 1)
    version = studio_release_version()
    if version != "":
        meta = f'<meta name="hhcortex-release-version" content="{version}"></head>'
        html = html.replace("</head>", meta, 1)
    build_date = studio_build_date()
    if build_date != "":
        meta = f'<meta name="hhcortex-build-date" content="{build_date}"></head>'
        html = html.replace("</head>", meta, 1)
    html = inject_build_commit(html)
    return html.encode("utf-8")


def _safe_join(root: Path, rel: str) -> Path | None:
    try:
        base = root.resolve()
        candidate = (base / rel).resolve()
        if candidate == base or base in candidate.parents:
            return candidate
        return None
    except OSError:
        return None


def _content_type(path: Path) -> str:
    guessed, _encoding = mimetypes.guess_type(str(path))
    if not guessed:
        return "application/octet-stream"
    if guessed.startswith("text/") and "charset=" not in guessed:
        return guessed + "; charset=utf-8"
    return guessed


def _serve_file(root: Path, rel: str, extra_headers: dict[str, str] | None = None) -> Response:
    target = _safe_join(root, rel)
    if target is None:
        return gh.not_found_text()
    if target.is_dir():
        index = target / "index.html"
        if index.is_file():
            target = index
        else:
            return gh.not_found_text()
    if not target.is_file():
        return gh.not_found_text()
    try:
        data = target.read_bytes()
    except OSError:
        return gh.not_found_text()
    headers = {"content-type": _content_type(target)}
    headers.update(extra_headers or {})
    return Response(content=data, status_code=200, headers=headers)


def _native_chat_root(static_root: Path) -> Path:
    return static_root / "native-chat"


def serve_studio_file(request: Request, static_root: Path | str | None = None) -> Response:
    root = Path(static_root) if static_root is not None else default_static_root()
    path = request.url.path
    chat_prefix = "/chatbot/"
    if path.startswith(chat_prefix):
        name = path[len(chat_prefix):]
        headers = {"cache-control": "no-store"}
        native = _native_chat_root(root)
        if STUDIO_HASHED_CHAT_ASSET_RE.match(name):
            target = _safe_join(native, name)
            if target is None or not target.is_file():
                return Response(
                    content=gh.TEXT_NOT_FOUND,
                    status_code=404,
                    headers={"content-type": "text/plain; charset=utf-8", "cache-control": "no-store"},
                )
            headers["cache-control"] = "public, max-age=31536000, immutable"
        return _serve_file(native, name, headers)
    if path == "/login.html":
        try:
            raw = (root / "login.html").read_text(encoding="utf-8")
        except OSError:
            return _serve_file(root, path.lstrip("/"))
        body = inject_build_commit(raw).encode("utf-8")
        return Response(
            content=body,
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-cache"},
        )
    if path in ("/", "/index.html", "/vscode.html"):
        name = "vscode.html" if path == "/vscode.html" else "index.html"
        target = root / name
        try:
            raw = target.read_bytes()
        except OSError:
            return _serve_file(root, path.lstrip("/") or "index.html")
        body = stamp_studio_index(root, raw)
        return Response(
            content=body,
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-cache"},
        )
    headers: dict[str, str] = {}
    if path.startswith("/extensions/agentflow-workspace/") or path in ("/vscode.js", "/vscode.css"):
        headers["cache-control"] = "no-store"
    rel = path.lstrip("/")
    if rel == "":
        rel = "index.html"
    target = _safe_join(root, rel)
    if target is not None and target.is_dir() and not path.endswith("/"):
        location = path + "/"
        query = request.url.query
        if query:
            location += "?" + query
        return RedirectResponse(location, status_code=301)
    return _serve_file(root, rel, headers)


__all__ = [
    "STUDIO_ASSET_REF_RE",
    "STUDIO_HASHED_CHAT_ASSET_RE",
    "build_commit",
    "commit_source",
    "default_static_root",
    "inject_build_commit",
    "serve_studio_file",
    "stamp_studio_index",
    "studio_build_date",
    "studio_release_version",
]