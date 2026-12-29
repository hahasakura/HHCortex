"""Dev server preview proxy under ``/devpreview/{runID}/{port}/``."""

from __future__ import annotations

import html
import json
import logging
import posixpath
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import gin_helpers as gh

logger = logging.getLogger(__name__)

DEV_SERVER_PATH_PREFIX = "/devpreview/"
DEV_SERVER_TIMEOUT = 90.0
DEV_SERVER_REQUEST_LIMIT = 8 << 20
DEV_SERVER_FILE_SEGMENT = "file"
DEV_SERVER_REWRITE_VERSION = "-af1"
DEV_SERVER_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
DEV_SERVER_PORT_ERROR_RE = re.compile(r"^端口 ([0-9]+) (上没有正在监听的开发服务器|的开发服务器响应超时)$")
RUNNER_PREVIEW_BUSY_MESSAGE = "预览转发繁忙，请稍后重试"
RUNNER_WORKSPACE_UNAVAILABLE_MESSAGE = "执行端工作区暂不可用，请稍后重试"

DEV_SERVER_REQUEST_HEADERS = frozenset(
    {
        "Accept",
        "Accept-Language",
        "Cache-Control",
        "Pragma",
        "Content-Type",
        "If-None-Match",
        "If-Modified-Since",
        "If-Match",
        "If-Unmodified-Since",
        "Range",
        "If-Range",
        "User-Agent",
        "Sec-Fetch-Dest",
        "Sec-Fetch-Mode",
        "Sec-Fetch-Site",
        "Sec-Fetch-User",
        "Sec-Ch-Ua",
        "Sec-Ch-Ua-Mobile",
        "Sec-Ch-Ua-Platform",
        "Upgrade-Insecure-Requests",
        "Purpose",
        "Sec-Purpose",
    }
)

DEV_SERVER_BLOCKED_X_HEADERS = (
    "X-Forwarded-",
    "X-Real-",
    "X-Client-",
    "X-Rio-",
    "X-Tai-",
    "X-Ext-",
    "X-Original-",
)

DEV_SERVER_DROPPED_RESPONSE_HEADERS = frozenset(
    {
        "Content-Length",
        "Content-Security-Policy",
        "Content-Security-Policy-Report-Only",
        "X-Frame-Options",
        "Strict-Transport-Security",
        "Clear-Site-Data",
        "Service-Worker-Allowed",
        "Referrer-Policy",
        "Set-Cookie",
        "Location",
        "Alt-Svc",
        "Access-Control-Allow-Origin",
        "Access-Control-Allow-Credentials",
    }
)


def canonical_header(name: str) -> str:
    return "-".join(part[:1].upper() + part[1:].lower() for part in str(name or "").split("-"))


def dev_server_prefix(run_id: str, port: int) -> str:
    return f"{DEV_SERVER_PATH_PREFIX}{run_id}/{int(port)}"


def parse_dev_server_path(escaped: str) -> tuple[str, int, str, bool, bool]:
    """Split /devpreview/{runID}/{port}/{rest}; rest keeps escaping."""
    if not isinstance(escaped, str) or not escaped.startswith(DEV_SERVER_PATH_PREFIX):
        return "", 0, "", False, False
    tail = escaped[len(DEV_SERVER_PATH_PREFIX) :]
    if "/" not in tail:
        return "", 0, "", False, False
    run_id, tail = tail.split("/", 1)
    if not DEV_SERVER_RUN_ID_RE.match(run_id):
        return "", 0, "", False, False
    if "/" in tail:
        raw_port, rest = tail.split("/", 1)
        slash = True
    else:
        raw_port, rest = tail, ""
        slash = False
    try:
        port = int(raw_port)
    except ValueError:
        return "", 0, "", False, False
    if port <= 0 or port > 65535 or str(port) != raw_port:
        return "", 0, "", False, False
    return run_id, port, rest, slash, True


def parse_dev_file_path(path: str) -> tuple[str, str, bool]:
    """Split /devpreview/{runID}/file/{path} of an unescaped request path."""
    if not isinstance(path, str) or not path.startswith(DEV_SERVER_PATH_PREFIX):
        return "", "", False
    tail = path[len(DEV_SERVER_PATH_PREFIX) :]
    if "/" not in tail:
        return "", "", False
    run_id, tail = tail.split("/", 1)
    if not DEV_SERVER_RUN_ID_RE.match(run_id):
        return "", "", False
    marker = DEV_SERVER_FILE_SEGMENT + "/"
    if not tail.startswith(marker):
        return "", "", False
    rest = tail[len(marker) :]
    if rest == "":
        return "", "", False
    cleaned = posixpath.normpath("/" + rest)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if rest.endswith("/") and cleaned != "/":
        cleaned += "/"
    return run_id, cleaned, True


def dev_server_etag(etag: str) -> str:
    if etag.endswith('"'):
        return etag[:-1] + DEV_SERVER_REWRITE_VERSION + '"'
    return etag + DEV_SERVER_REWRITE_VERSION


def dev_server_upstream_etags(values: list[str]) -> str:
    tags: list[str] = []
    for value in values or []:
        for raw_tag in str(value).split(","):
            tag = raw_tag.strip()
            quoted = tag.endswith('"')
            bare = tag[:-1] if quoted else tag
            if not bare.endswith(DEV_SERVER_REWRITE_VERSION):
                continue
            bare = bare[: -len(DEV_SERVER_REWRITE_VERSION)]
            if quoted:
                bare += '"'
            tags.append(bare)
    return ", ".join(tags)


def dev_server_blocked_x_header(key: str) -> bool:
    return any(key.startswith(prefix) for prefix in DEV_SERVER_BLOCKED_X_HEADERS)


def rewrite_dev_server_cookie(raw: str, prefix: str) -> str:
    from hhcortex.preview.devserver import dev_server_cookie_prefix

    parts = str(raw or "").split(";")
    cookie_prefix = dev_server_cookie_prefix(prefix)
    out: list[str] = [cookie_prefix + parts[0].strip()]
    for raw_attr in parts[1:]:
        attr = raw_attr.strip()
        if "=" in attr:
            name, value = attr.split("=", 1)
        else:
            name, value = attr, ""
        lowered = name.strip().lower()
        if lowered == "":
            continue
        if lowered == "domain":
            continue
        if lowered == "path":
            value = value.strip()
            if not value.startswith("/"):
                value = "/"
            if value != prefix and not value.startswith(prefix + "/"):
                value = prefix + value
            attr = "Path=" + value
        out.append(attr)
    return "; ".join(out)


def dev_server_error_message(lang: str, message: str, status: int) -> str:
    if lang != "en":
        return message
    if message == RUNNER_PREVIEW_BUSY_MESSAGE:
        return "The preview is busy. Try again shortly."
    match = DEV_SERVER_PORT_ERROR_RE.match(message)
    if match is not None:
        if match.group(2) == "上没有正在监听的开发服务器":
            return "No development server is listening on port " + match.group(1) + "."
        return "The development server on port " + match.group(1) + " timed out."
    if message.startswith("文件不存在："):
        return "File not found: " + message[len("文件不存在：") :]
    if message.startswith("目录下没有 index.html："):
        return "No index.html in directory: " + message[len("目录下没有 index.html：") :]
    from hhcortex.httpapi.language import english_error_message

    return english_error_message(message, status)


def dev_server_navigation(request: Request) -> bool:
    mode = gh.header(request, "sec-fetch-mode", "")
    if mode:
        return mode == "navigate"
    return request.method.upper() == "GET" and "text/html" in gh.header(request, "accept", "")


def _is_websocket_upgrade(request: Request) -> bool:
    return gh.header(request, "upgrade", "").lower() == "websocket"


def _request_headers(request: Request) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw_name, raw_value in request.scope.get("headers", []):
        name = raw_name.decode("latin-1") if isinstance(raw_name, bytes) else str(raw_name)
        value = raw_value.decode("latin-1") if isinstance(raw_value, bytes) else str(raw_value)
        out.append((name, value))
    return out


def _escaped_path(request: Request) -> str:
    raw_path = request.scope.get("raw_path")
    if isinstance(raw_path, (bytes, bytearray)):
        try:
            return bytes(raw_path).decode("latin-1")
        except Exception:
            pass
    path = getattr(getattr(request, "url", None), "path", "") or request.scope.get("path", "")
    return quote(path, safe="/%:@!$&'()*+,;=")


def _raw_query(request: Request) -> str:
    raw = request.scope.get("query_string", b"")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("latin-1")
    return str(raw or "")


def dev_server_stray_target(request: Request) -> tuple[str, bool]:
    path = _escaped_path(request)
    if path.startswith(DEV_SERVER_PATH_PREFIX) or _is_websocket_upgrade(request):
        return "", False
    referer = gh.header(request, "referer", "")
    if not referer:
        return "", False
    try:
        ref = urlsplit(referer)
    except ValueError:
        return "", False
    if not ref.netloc:
        return "", False
    run_id, port, _rest, _slash, ok = parse_dev_server_path(ref.path)
    if not ok:
        return "", False
    site = gh.header(request, "sec-fetch-site", "")
    if site == "same-origin":
        pass
    elif site == "":
        if ref.netloc.lower() != gh.header(request, "host", "").lower():
            return "", False
    else:
        return "", False
    target = dev_server_prefix(run_id, port) + path
    query = _raw_query(request)
    if query:
        target += "?" + query
    return target, True


def dev_server_request_header(request: Request, prefix: str, port: int) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    grouped: dict[str, list[str]] = {}
    for name, value in _request_headers(request):
        key = canonical_header(name)
        grouped.setdefault(key, []).append(value)
    for key, values in grouped.items():
        if key in DEV_SERVER_REQUEST_HEADERS:
            pass
        elif key == "Authorization":
            value = values[0] if values else ""
            if value == "" or value.lower().startswith("basic "):
                continue
        elif key.startswith("X-") and not dev_server_blocked_x_header(key):
            pass
        else:
            continue
        out[key] = list(values)
    local = f"http://localhost:{int(port)}"
    origin = gh.header(request, "origin", "")
    if origin:
        out["Origin"] = [local]
    referer = gh.header(request, "referer", "")
    if referer:
        try:
            ref = urlsplit(referer)
            ref_run, ref_port, rest, _slash, ok = parse_dev_server_path(ref.path)
            if ok and dev_server_prefix(ref_run, ref_port) == prefix:
                rewritten = local + "/" + rest
                if ref.query:
                    rewritten += "?" + ref.query
                out["Referer"] = [rewritten]
        except ValueError:
            pass
    if_none_match = grouped.get("If-None-Match", [])
    tags = dev_server_upstream_etags(if_none_match)
    if tags:
        out["If-None-Match"] = [tags]
    else:
        out.pop("If-None-Match", None)
    from hhcortex.preview.devserver import dev_server_cookie_prefix

    cookie_prefix = dev_server_cookie_prefix(prefix)
    cookies: list[str] = []
    for raw_cookie in _parse_cookies(request):
        name, value = raw_cookie
        if name.startswith(cookie_prefix) and len(name) > len(cookie_prefix):
            cookies.append(name[len(cookie_prefix) :] + "=" + value)
    if cookies:
        out["Cookie"] = ["; ".join(cookies)]
    return out


def _parse_cookies(request: Request) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for header in gh.header(request, "cookie", "").split("\n"):
        for part in header.split(";"):
            item = part.strip()
            if "=" not in item:
                continue
            name, value = item.split("=", 1)
            name = name.strip()
            if name:
                pairs.append((name, value.strip()))
    return pairs


def _header_values_from_response(res: Any) -> dict[str, list[str]]:
    header = getattr(res, "header", None)
    if header is None and isinstance(res, dict):
        header = res.get("header") or res.get("Header")
    grouped: dict[str, list[str]] = {}
    if isinstance(header, dict):
        for name, values in header.items():
            key = canonical_header(str(name))
            if isinstance(values, (list, tuple)):
                grouped.setdefault(key, []).extend(str(v) for v in values)
            elif values is not None:
                grouped.setdefault(key, []).append(str(values))
    return grouped


def _res_attr(res: Any, *names: str, default: Any = None) -> Any:
    if isinstance(res, dict):
        for name in names:
            if name in res:
                return res[name]
        return default
    for name in names:
        if hasattr(res, name):
            return getattr(res, name)
    return default


def _raw_response(status: int, body: bytes, headers: list[tuple[str, str]]) -> Response:
    response = Response(content=body, status_code=int(status))
    raw: list[tuple[bytes, bytes]] = []
    for name, value in headers:
        raw.append((name.encode("latin-1"), value.encode("latin-1")))
    response.raw_headers = raw
    return response


def dev_server_fail(status: int, message: str, retry: bool = False, *, request: Request) -> Response:
    from hhcortex.httpapi.language import request_language

    lang = request_language(request)
    message = dev_server_error_message(lang, message, status)
    headers = [("Content-Language", "zh-CN" if lang != "en" else "en"), ("Cache-Control", "no-store")]
    if not dev_server_navigation(request):
        headers.append(("Content-Type", "text/plain; charset=utf-8"))
        return _raw_response(status, message.encode("utf-8"), headers)
    zh = lang != "en"
    refresh = ""
    hint = ""
    if retry:
        refresh = '<meta http-equiv="refresh" content="3">'
        hint_text = (
            "页面每 3 秒自动重试；让 Agent 启动开发服务器后这里会自动打开。"
            if zh
            else "This page retries every three seconds and opens when the agent starts the development server."
        )
        hint = f'<p class="hint">{hint_text}</p>'
    title = "开发服务器预览" if zh else "Development preview"
    page = (
        f'<!doctype html><html lang="{"zh-CN" if zh else "en"}">'
        '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{refresh}<title>{title}</title>"
        '<style>body{margin:0;min-height:100vh;display:grid;place-items:center;'
        'font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#3b3f45;'
        "background:#f7f8fa}@media(prefers-color-scheme:dark){body{color:#d7dae0;background:#1d1f23}}"
        "main{max-width:420px;padding:24px;text-align:center}.hint{opacity:.65;font-size:13px}"
        "</style></head><body><main>"
        f"<p>{html.escape(message, quote=False)}</p>{hint}</main></body></html>"
    )
    headers.append(("Content-Type", "text/html; charset=utf-8"))
    return _raw_response(status, page.encode("utf-8"), headers)


def write_dev_server_response(res: Any, prefix: str, port: int) -> Response:
    from hhcortex.preview import devserver as preview_dev

    grouped = _header_values_from_response(res)
    out: list[tuple[str, str]] = []
    for key, values in grouped.items():
        if key in DEV_SERVER_DROPPED_RESPONSE_HEADERS:
            continue
        for value in values:
            out.append((key, value))
    for key, values in grouped.items():
        if key == "Location":
            if values:
                out.append(("Location", preview_dev.rewrite_dev_server_location(values[0], prefix, int(port))))
        elif key == "Set-Cookie":
            for value in values:
                out.append(("Set-Cookie", rewrite_dev_server_cookie(value, prefix)))
    etag = next((value for key, value in out if key.lower() == "etag"), "")
    if etag:
        out = [(key, dev_server_etag(value) if key.lower() == "etag" else value) for key, value in out]
    out.append(("Referrer-Policy", "same-origin"))
    out.append(("X-Content-Type-Options", "nosniff"))
    body = _res_attr(res, "body", default=b"") or b""
    if isinstance(body, str):
        body = body.encode("utf-8")
    body = bytes(body)
    encoding = next((value for key, value in out if key.lower() == "content-encoding"), "")
    content_type = next((value for key, value in out if key.lower() == "content-type"), "")
    if not encoding:
        media = content_type.split(";", 1)[0].strip().lower()
        if media in ("text/html", "application/xhtml+xml"):
            body = preview_dev.rewrite_dev_server_html(body, prefix, int(port))
        elif media in (
            "text/javascript",
            "application/javascript",
            "application/x-javascript",
            "text/ecmascript",
            "application/ecmascript",
        ):
            body = preview_dev.rewrite_dev_server_script(body, prefix)
        elif media == "text/css":
            body = preview_dev.rewrite_dev_server_css(body, prefix)
    out = [(key, value) for key, value in out if key.lower() != "content-length"]
    out.append(("Content-Length", str(len(body))))
    status = int(_res_attr(res, "status", default=0) or 0)
    if status < 100 or status > 999:
        status = 502
    return _raw_response(status, body, out)


class BrowserDevServerMixin:
    # -- middleware ----------------------------------------------------------

    def dev_server_host(self) -> Any:
        handler = self

        def factory(app: Any) -> Any:
            return _DevServerHostASGI(app, handler)

        return factory

    async def devpreview_route(self, request: Request) -> Response:
        result = await self.handle_devpreview_request(request)
        if result is None:
            return gh.not_found_text()
        return result

    async def handle_devpreview_request(self, request: Request) -> Response | None:
        path = getattr(getattr(request, "url", None), "path", "") or request.scope.get("path", "")
        if not isinstance(path, str):
            path = str(path)
        unescaped = path
        try:
            unescaped = unquote(path)
        except Exception:
            pass
        run_id, file_path, ok = parse_dev_file_path(unescaped)
        if ok:
            return await self.serve_dev_file(request, run_id, file_path)
        escaped = _escaped_path(request)
        run_id, port, rest, slash, ok = parse_dev_server_path(escaped)
        if not ok:
            target, stray = dev_server_stray_target(request)
            if stray:
                return Response(status_code=307, headers={"location": target})
            return None
        if not slash:
            target = dev_server_prefix(run_id, port) + "/"
            query = _raw_query(request)
            if query:
                target += "?" + query
            return Response(status_code=302, headers={"location": target})
        return await self.proxy_dev_server(request, run_id, port, "/" + rest)

    # -- proxy ---------------------------------------------------------------

    async def proxy_dev_server(self, request: Request, run_id: str, port: int, path: str) -> Response:
        if _is_websocket_upgrade(request):
            return dev_server_fail(
                501,
                "开发服务器的实时连接（如热更新）暂不支持，修改代码后请刷新页面",
                False,
                request=request,
            )
        run, run_response = await self.dev_server_run(request, run_id)
        if run_response is not None:
            return run_response
        raw = await request.body()
        if len(raw) > DEV_SERVER_REQUEST_LIMIT:
            return dev_server_fail(413, "请求体过大", False, request=request)
        prefix = dev_server_prefix(run_id, port)
        target = path
        query = _raw_query(request)
        if query:
            target += "?" + query
        req = _make_browser_request(
            "http",
            http={
                "port": int(port),
                "method": request.method.upper(),
                "path": target,
                "header": dev_server_request_header(request, prefix, port),
                "body": raw,
            },
        )
        res, fail = await self.dev_server_fetch(request, run, req, "开发服务器暂不可用")
        if fail is not None:
            return fail
        return write_dev_server_response(res, prefix, port)

    async def dev_server_run(self, request: Request, run_id: str) -> tuple[Any, Response | None]:
        run = await self.repo_run_state(run_id)
        if run is None:
            return None, dev_server_fail(404, "运行不存在", False, request=request)
        user = await self.request_user(request, False)
        if user is None:
            return None, dev_server_fail(401, "请先登录平台", False, request=request)
        if not await self.can_control(request, run, int(getattr(user, "id", 0) or 0)):
            return None, dev_server_fail(403, "无权访问该任务的开发服务器", False, request=request)
        self.touch_workspace(getattr(run, "id", run_id))
        return run, None

    async def dev_server_call(self, ctx: Any, run: Any, req: Any) -> tuple[dict[str, Any], str]:
        if not getattr(req, "ensure", False) and getattr(self, "runner_controls", None) is not None:
            controls = self.runner_controls
            tunnel = None
            for name in ("preview_tunnel", "previewTunnel"):
                method = getattr(controls, name, None)
                if callable(method):
                    try:
                        tunnel = await gh.await_maybe(method(getattr(run, "execution_context", None)))
                    except TypeError:
                        try:
                            tunnel = await gh.await_maybe(method(run))
                        except Exception:
                            tunnel = None
                    except Exception:
                        tunnel = None
                    break
            if tunnel is not None:
                try:
                    from .browser import engine_attr

                    request = await engine_attr(
                        self, ("browser_workspace_request", "BrowserWorkspaceRequest"), run, req
                    )
                except Exception as exc:
                    return {"available": False, "reason": str(exc)}, ""
                try:
                    result = await gh.await_maybe(tunnel.request(ctx, request))
                    state, op_err, err = (result if isinstance(result, tuple) and len(result) == 3 else (result, "", None))
                    if err is None:
                        return _state_dict(state), str(op_err or "")
                    message = str(err)
                    if message == RUNNER_PREVIEW_BUSY_MESSAGE:
                        return _state_dict(state), message
                    if RUNNER_WORKSPACE_UNAVAILABLE_MESSAGE not in message:
                        return _state_dict(state), "浏览器所在执行端不可达：" + message
                except Exception as exc:
                    message = str(exc)
                    if message == RUNNER_PREVIEW_BUSY_MESSAGE:
                        return {}, message
                    if RUNNER_WORKSPACE_UNAVAILABLE_MESSAGE not in message:
                        return {}, "浏览器所在执行端不可达：" + message
        payload, op_err = await self.dispatch(ctx, run, req)
        return _state_dict(payload), op_err

    async def dev_server_fetch(
        self, request: Request, run: Any, req: Any, unavailable: str
    ) -> tuple[Any, Response | None]:
        state, op_err = await self.dev_server_call(request, run, req)
        http_res = state.get("http")
        available = bool(state.get("available"))
        if http_res is None and not available and op_err == "":
            _set_ensure(req, True)
            state, op_err = await self.dev_server_call(request, run, req)
            http_res = state.get("http")
        if op_err == RUNNER_PREVIEW_BUSY_MESSAGE:
            response = dev_server_fail(503, op_err, False, request=request)
            response.raw_headers = [*response.raw_headers, (b"retry-after", b"1")]
            return None, response
        if op_err:
            if "不支持的浏览器操作" in op_err:
                op_err = "执行机版本过旧，暂不支持原生预览，请升级执行机"
            return None, dev_server_fail(502, op_err, False, request=request)
        if http_res is None:
            reason = str(state.get("reason") or "").strip() or unavailable
            return None, dev_server_fail(502, reason, dev_server_navigation(request), request=request)
        return http_res, None

    # -- workspace files -----------------------------------------------------

    async def serve_dev_file(self, request: Request, run_id: str, file_path: str) -> Response:
        if request.method.upper() not in ("GET", "HEAD"):
            return dev_server_fail(405, "工作区文件只支持读取", False, request=request)
        run, run_response = await self.dev_server_run(request, run_id)
        if run_response is not None:
            return run_response
        req = _make_browser_request("file", file=file_path)
        res, fail = await self.dev_server_fetch(request, run, req, "工作区文件暂不可用")
        if fail is not None:
            return fail
        status = int(_res_attr(res, "status", default=0) or 0)
        if status == 301:
            target = _escaped_path(request) + "/"
            query = _raw_query(request)
            if query:
                target += "?" + query
            return Response(status_code=301, headers={"location": target})
        headers: list[tuple[str, str]] = []
        grouped = _header_values_from_response(res)
        if grouped.get("Content-Type"):
            headers.append(("Content-Type", grouped["Content-Type"][0]))
        headers.append(("Cache-Control", "no-cache"))
        headers.append(("Referrer-Policy", "same-origin"))
        headers.append(("X-Content-Type-Options", "nosniff"))
        if status < 100 or status > 999:
            status = 502
        body = _res_attr(res, "body", default=b"") or b""
        if isinstance(body, str):
            body = body.encode("utf-8")
        body = bytes(body)
        if status >= 400:
            from hhcortex.httpapi.language import request_language

            lang = request_language(request)
            message = dev_server_error_message(lang, body.decode("utf-8", errors="replace"), status)
            body = message.encode("utf-8")
            headers = [(key, value) for key, value in headers if key.lower() != "cache-control"]
            headers.append(("Content-Language", "zh-CN" if lang != "en" else "en"))
            headers.append(("Cache-Control", "no-store"))
        headers.append(("Content-Length", str(len(body))))
        if request.method.upper() == "HEAD":
            body = b""
        return _raw_response(status, body, headers)


class _DevServerHostASGI:
    def __init__(self, app: Any, handler: Any) -> None:
        self.app = app
        self.handler = handler

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or ""
        request = Request(scope, receive)
        handles = path.startswith(DEV_SERVER_PATH_PREFIX)
        stray_target = "", False
        if not handles:
            stray_target = dev_server_stray_target(request)
            handles = stray_target[1]
        if handles:
            response = await self.handler.handle_devpreview_request(request)
            if response is None:
                response = gh.not_found_text()
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


DevServerHostMiddleware = _DevServerHostASGI


def _state_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            decoded = json.loads(bytes(value).decode("utf-8", errors="replace"))
            return decoded if isinstance(decoded, dict) else {}
        except ValueError:
            return {}
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except ValueError:
            return {}
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        try:
            decoded = to_wire()
            return decoded if isinstance(decoded, dict) else {}
        except Exception:
            return {}
    if value is None:
        return {}

    class _Adapter(dict):
        def __init__(self, obj: Any) -> None:
            super().__init__()
            self._obj = obj

        def get(self, key: str, default: Any = None) -> Any:
            if key == "http":
                return getattr(self._obj, "http", None)
            if key == "available":
                return bool(getattr(self._obj, "available", False))
            if key == "reason":
                return getattr(self._obj, "reason", "")
            if key == "seq":
                return int(getattr(self._obj, "seq", 0) or 0)
            if key == "frame":
                return getattr(self._obj, "frame", "")
            return default

    return _Adapter(value)


def _make_browser_request(operation: str, *, http: dict[str, Any] | None = None, file: str = "") -> Any:
    try:
        from hhcortex.domain.models import BrowserHTTPRequest, BrowserRequest

        request = BrowserRequest(operation=operation, file=file)
        if http is not None:
            request.http = BrowserHTTPRequest(
                port=int(http.get("port") or 0),
                method=str(http.get("method") or ""),
                path=str(http.get("path") or ""),
                header={str(k): list(v) for k, v in (http.get("header") or {}).items()},
                body=http.get("body") or b"",
            )
        return request
    except Exception:

        class _Req:
            def __init__(self) -> None:
                self.operation = operation
                self.ensure = False
                self.http = http
                self.file = file

        return _Req()


def _set_ensure(req: Any, value: bool) -> None:
    try:
        req.ensure = value
    except Exception:
        if isinstance(req, dict):
            req["ensure"] = value


ParseDevServerPath = parse_dev_server_path
ParseDevFilePath = parse_dev_file_path
DevServerPrefix = dev_server_prefix
DevServerETag = dev_server_etag
DevServerUpstreamETags = dev_server_upstream_etags
RewriteDevServerCookie = rewrite_dev_server_cookie
DevServerErrorMessage = dev_server_error_message
devServerPathPrefix = DEV_SERVER_PATH_PREFIX
devServerTimeout = DEV_SERVER_TIMEOUT
devServerRequestLimit = DEV_SERVER_REQUEST_LIMIT
devServerFileSegment = DEV_SERVER_FILE_SEGMENT
devServerRewriteVersion = DEV_SERVER_REWRITE_VERSION
devServerRequestHeaders = DEV_SERVER_REQUEST_HEADERS
devServerBlockedXHeaders = DEV_SERVER_BLOCKED_X_HEADERS
devServerDroppedResponseHeaders = DEV_SERVER_DROPPED_RESPONSE_HEADERS
devServerPortError = DEV_SERVER_PORT_ERROR_RE

__all__ = [
    "DEV_SERVER_DROPPED_RESPONSE_HEADERS",
    "DEV_SERVER_PATH_PREFIX",
    "DEV_SERVER_PORT_ERROR_RE",
    "DEV_SERVER_REQUEST_LIMIT",
    "DEV_SERVER_RUN_ID_RE",
    "DEV_SERVER_TIMEOUT",
    "BrowserDevServerMixin",
    "DevServerETag",
    "DevServerErrorMessage",
    "DevServerHostMiddleware",
    "DevServerPrefix",
    "DevServerUpstreamETags",
    "ParseDevFilePath",
    "ParseDevServerPath",
    "RewriteDevServerCookie",
    "canonical_header",
    "dev_server_blocked_x_header",
    "dev_server_error_message",
    "dev_server_etag",
    "dev_server_navigation",
    "dev_server_prefix",
    "dev_server_request_header",
    "dev_server_stray_target",
    "dev_server_upstream_etags",
    "parse_dev_file_path",
    "parse_dev_server_path",
    "rewrite_dev_server_cookie",
    "write_dev_server_response",
]