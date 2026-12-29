"""Platform Git HTTP host authorization."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase
from .ssh_host_trust import _is_duplicate_error, read_platform_git_host_revision

PLAIN_HTTP_SCHEME_ERROR = "请填写 HTTP Git 主机"


def plain_git_http_authority(raw: str) -> str:
    raw = (raw or "").strip()
    if "://" not in raw:
        if raw.count(":") > 1 and not raw.startswith("["):
            raw = "[" + raw + "]"
        raw = "http://" + raw
    from hhcortex.domain.https_host import parse_git_http_endpoint

    endpoint = parse_git_http_endpoint(raw)
    if endpoint.scheme != "http":
        raise ValueError(PLAIN_HTTP_SCHEME_ERROR)
    return endpoint.authority


class GitHTTPHostTrustHandlers(HandlerBase):
    """Git HTTP host-trust handler group."""

    @property
    def hosts_repo(self) -> Any:
        store = getattr(self.server, "store", None) or getattr(self.server, "repo", None)
        repo = getattr(store, "git_http_hosts", None) if store is not None else None
        return repo if repo is not None else store

    async def list(self, request: Request) -> Response:
        if not await ac.is_platform_admin(request, self.server):
            return gh.json_response(
                {"error": "只有平台管理员可以管理 Git HTTP 主机授权"}, 403
            )
        try:
            hosts = await gh.await_maybe(self.hosts_repo.list_platform_git_http_hosts())
        except Exception as exc:
            return gh.respond(exc)
        response = gh.json_response(list(hosts or []))
        response.headers["cache-control"] = "no-store"
        return response

    async def choices(self, request: Request) -> Response:
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录"}, 403)
        try:
            hosts = await gh.await_maybe(self.hosts_repo.list_platform_git_http_hosts())
        except Exception as exc:
            return gh.respond(exc)
        choices = [
            {"host": "http://" + str(getattr(host, "host", "") or ""), "platform": "other"}
            for host in (hosts or [])
        ]
        response = gh.json_response(choices)
        response.headers["cache-control"] = "no-store"
        return response

    async def save(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        try:
            data = await gh.decode_limit(request, None, 4 << 10)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        raw_host = data.get("host", "")
        if raw_host is None:
            raw_host = ""
        if not isinstance(raw_host, str):
            return gh.json_response({"error": "invalid request body"}, 400)
        try:
            host = plain_git_http_authority(raw_host)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        from hhcortex.repo.git_credentials import PlatformGitHTTPHost

        entry = PlatformGitHTTPHost(host=host)
        try:
            await gh.await_maybe(self.hosts_repo.create_platform_git_http_host(entry))
        except Exception as exc:
            if _is_duplicate_error(exc):
                return gh.json_response({"error": "该 HTTP Git 主机已授权"}, 409)
            return gh.respond(exc)
        response = gh.json_response(entry, 201)
        response.headers["etag"] = gh.go_quote(entry.revision)
        return response

    async def remove(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        path_host = str((request.path_params or {}).get("host", "") or "")
        try:
            host = plain_git_http_authority(path_host)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        revision, revision_error = read_platform_git_host_revision(request)
        if revision_error is not None:
            return revision_error
        from hhcortex.repo.git_credentials import GitHTTPHostChangedError

        try:
            await gh.await_maybe(
                self.hosts_repo.delete_platform_git_http_host(host, revision)
            )
        except GitHTTPHostChangedError:
            return gh.json_response(
                {
                    "code": "http_host_trust_changed",
                    "error": "主机授权已变更，请刷新后重试",
                },
                412,
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.empty_response(204)


def get_git_http_hosts_handlers(server: Any) -> GitHTTPHostTrustHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("git_http_hosts")
    if existing is None:
        existing = GitHTTPHostTrustHandlers(server)
        handlers["git_http_hosts"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_git_http_hosts_handlers(server)
    server.get("/api/platform/git-http-hosts", h.list)
    server.post("/api/platform/git-http-hosts", h.save)
    server.delete("/api/platform/git-http-hosts/:host", h.remove)
    server.get("/api/git-http-hosts", h.choices)


__all__ = [
    "PLAIN_HTTP_SCHEME_ERROR",
    "GitHTTPHostTrustHandlers",
    "get_git_http_hosts_handlers",
    "plain_git_http_authority",
    "register_routes",
]