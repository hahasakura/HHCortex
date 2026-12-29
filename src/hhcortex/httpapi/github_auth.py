"""GitHub OAuth Device Flow endpoints."""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase

DEFAULT_GITHUB_CLIENT_ID = "Ov23liPWCuv7rBK2X6H0"
GITHUB_CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{10,80}$")
GITHUB_API_RESPONSE_LIMIT = 2 << 20


def _go_atoi(raw: str) -> int:
    value = raw or ""
    if re.match(r"^[+-]?[0-9]+$", value) is None:
        raise ValueError("invalid integer")
    number = int(value, 10)
    if number < -(1 << 63) or number > (1 << 63) - 1:
        raise ValueError("value out of range")
    return number


@dataclass
class GithubGrant:
    id: str = ""
    code: str = ""
    client_id: str = ""
    expires: float = 0.0
    next: float = 0.0
    interval: float = 0.0
    busy: bool = False


class _GitHubRequestError(RuntimeError):
    pass


class GithubHandlers(HandlerBase):
    """GitHub authorization handler group."""

    def __init__(self, server: Any, client: Any = None) -> None:
        super().__init__(server)
        self.client = client
        self.mu = threading.Lock()
        self.grants: dict[int, GithubGrant] = {}

    # -- repository collaborators ------------------------------------------

    @property
    def repo(self) -> Any:
        return getattr(self.server, "store", None) or getattr(self.server, "repo", None)

    async def _users_repo(self) -> Any:
        store = self.repo
        users = getattr(store, "users", None) if store is not None else None
        return users

    async def _client_id(self) -> str:
        managed = (os.environ.get("AGENTFLOW_GITHUB_CLIENT_ID", "") or "").strip()
        if managed != "":
            return managed
        users = await self._users_repo()
        method = getattr(users, "github_client_id", None) or getattr(
            users, "GitHubClientID", None
        )
        if not callable(method):
            raise RuntimeError("user store is unavailable")
        return str(await gh.await_maybe(method(DEFAULT_GITHUB_CLIENT_ID)) or "")

    # -- HTTP request helper -----------------------------------------------

    async def _send(
        self,
        method: str,
        endpoint: str,
        token: str,
        form: dict[str, str] | None,
    ) -> Any:
        headers = {"Accept": "application/json", "User-Agent": "HHCortex"}
        content: bytes | None = None
        if form is not None:
            from urllib.parse import urlencode

            content = urlencode(sorted(form.items())).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if token != "":
            headers["Authorization"] = "Bearer " + token
        owned = False
        client = self.client
        try:
            if client is None:
                client = httpx.AsyncClient(timeout=15.0, follow_redirects=False)
                owned = True
            try:
                request_fn = getattr(client, "request", None)
                if callable(request_fn):
                    pending = request_fn(method, endpoint, headers=headers, content=content)
                else:
                    send_fn = getattr(client, "send", None)
                    if not callable(send_fn):
                        raise TypeError("HTTP client is unavailable")
                    request = httpx.Request(method, endpoint, headers=headers, content=content)
                    pending = send_fn(request)
                response = await gh.await_maybe(pending)
            except Exception as exc:
                raise _GitHubRequestError("无法连接 GitHub，请稍后重试") from exc
            status = int(getattr(response, "status_code", 0) or 0)
            if status != 200:
                raise _GitHubRequestError(
                    f"GitHub 请求失败（HTTP {status}），请检查授权与组织访问策略"
                )
            try:
                body = getattr(response, "content", None)
                if callable(getattr(response, "aread", None)):
                    raw = await gh.await_maybe(response.aread())
                elif isinstance(body, (bytes, bytearray)):
                    raw = bytes(body)
                else:
                    text = getattr(response, "text", "")
                    raw = str(text).encode("utf-8")
            except Exception:
                raise _GitHubRequestError("GitHub 返回了无效响应") from None
            raw = raw[:GITHUB_API_RESPONSE_LIMIT]
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                raise _GitHubRequestError("GitHub 返回了无效响应") from None
            return data
        finally:
            if owned:
                try:
                    await client.aclose()
                except Exception:
                    pass

    async def _request(
        self,
        method: str,
        endpoint: str,
        token: str,
        form: dict[str, str] | None,
        *,
        expect_list: bool = False,
    ) -> Any:
        data = await self._send(method, endpoint, token, form)
        if expect_list:
            if data is None:
                return None
            if not isinstance(data, list):
                raise _GitHubRequestError("GitHub 返回了无效响应")
            out: list[dict[str, Any]] = []
            for item in data:
                if not isinstance(item, dict):
                    raise _GitHubRequestError("GitHub 返回了无效响应")
                full_name = item.get("full_name", "")
                html_url = item.get("html_url", "")
                default_branch = item.get("default_branch", "")
                private = item.get("private", False)
                if not isinstance(full_name, str) or not isinstance(html_url, str):
                    raise _GitHubRequestError("GitHub 返回了无效响应")
                if not isinstance(default_branch, str) or not isinstance(private, bool):
                    raise _GitHubRequestError("GitHub 返回了无效响应")
                out.append(
                    {
                        "full_name": full_name,
                        "html_url": html_url,
                        "default_branch": default_branch,
                        "private": private,
                    }
                )
            return out
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise _GitHubRequestError("GitHub 返回了无效响应")
        return data

    # -- current user / origin guard ---------------------------------------

    async def _current(self, request: Request) -> tuple[Response | None, int]:
        user = await ac.request_user(request, False, self.server)
        if (
            user is None
            or getattr(user, "is_guest", False)
            or int(getattr(user, "id", 0) or 0) <= 0
        ):
            return (
                gh.json_response({"error": "请先登录慧核，再连接 GitHub"}, 401),
                0,
            )
        if request.method.upper() != "GET":
            origin = request.headers.get("origin", "") or ""
            try:
                parsed = urlsplit(origin)
                valid = (
                    origin != ""
                    and parsed.scheme in ("http", "https")
                    and parsed.netloc != ""
                    and parsed.netloc == (request.headers.get("host", "") or "")
                )
            except ValueError:
                valid = False
            if not valid:
                return gh.json_response({"error": "请求来源不允许"}, 403), 0
        return None, int(getattr(user, "id", 0) or 0)

    # -- endpoints ---------------------------------------------------------

    async def _status(self, request: Request) -> Response:
        failed, _user_id = await self._current(request)
        if failed is not None:
            return failed
        try:
            client_id = await self._client_id()
        except Exception as exc:
            return gh.respond(exc)
        admin = await ac.is_platform_admin(request, self.server)
        managed = (os.environ.get("AGENTFLOW_GITHUB_CLIENT_ID", "") or "").strip() != ""
        result: dict[str, Any] = {
            "enabled": client_id != "",
            "canConfigure": bool(admin),
            "managed": managed,
        }
        if admin:
            result["clientId"] = client_id
        return gh.json_response(result)

    async def status(self, request: Request) -> Response:
        response = await self._status(request)
        response.headers["cache-control"] = "no-store"
        return response

    async def _configure(self, request: Request) -> Response:
        failed, _user_id = await self._current(request)
        if failed is not None:
            return failed
        if not await ac.is_platform_admin(request, self.server):
            return gh.json_response({"error": "仅平台管理员可以配置 GitHub 授权应用"}, 403)
        if (os.environ.get("AGENTFLOW_GITHUB_CLIENT_ID", "") or "").strip() != "":
            return gh.json_response(
                {"error": "此实例由环境变量管理，请在部署配置中修改 Client ID"}, 409
            )
        try:
            data = await gh.decode(request, None)
        except gh.HTTPError:
            return gh.json_response({"error": "请填写 GitHub OAuth App 的 Client ID"}, 400)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return gh.json_response({"error": "请填写 GitHub OAuth App 的 Client ID"}, 400)
        raw_client_id = data.get("clientId")
        if raw_client_id is None:
            raw_client_id = ""
        if not isinstance(raw_client_id, str):
            return gh.json_response({"error": "请填写 GitHub OAuth App 的 Client ID"}, 400)
        client_id = raw_client_id.strip()
        if client_id != "" and GITHUB_CLIENT_ID_PATTERN.fullmatch(client_id) is None:
            return gh.json_response(
                {"error": "Client ID 格式不正确；不要填写 Client Secret 或个人访问令牌"}, 400
            )
        try:
            users = await self._users_repo()
            method = getattr(users, "set_github_client_id", None) or getattr(
                users, "SetGitHubClientID", None
            )
            if not callable(method):
                raise RuntimeError("user store is unavailable")
            with self.mu:
                await gh.await_maybe(method(client_id))
                self.grants.clear()
        except Exception as exc:
            return gh.respond(exc)
        return await self._status(request)

    async def configure(self, request: Request) -> Response:
        response = await self._configure(request)
        response.headers["cache-control"] = "no-store"
        return response

    async def _start(self, request: Request) -> Response:
        failed, user_id = await self._current(request)
        if failed is not None:
            return failed
        try:
            client_id = await self._client_id()
        except Exception as exc:
            return gh.respond(exc)
        if client_id == "":
            return gh.json_response(
                {
                    "error": "请管理员配置 GitHub OAuth App 的 Client ID 并启用 Device Flow；用户无需申请 PAT"
                },
                503,
            )
        grant = GithubGrant(
            id=secrets.token_bytes(24).hex(),
            client_id=client_id,
            expires=time.monotonic() + 15 * 60,
            next=time.monotonic() + 10,
            busy=True,
        )
        try:
            current_client_id = await self._client_id()
            config_error = False
        except Exception:
            current_client_id = ""
            config_error = True
        with self.mu:
            if config_error or current_client_id != client_id:
                return gh.json_response({"error": "GitHub 应用配置已变更，请重新连接"}, 409)
            now = time.monotonic()
            for owner in list(self.grants):
                pending = self.grants.get(owner)
                if pending is not None and now > pending.expires:
                    del self.grants[owner]
            pending = self.grants.get(user_id)
            if (
                pending is not None
                and (pending.busy or now < pending.next)
            ) or len(self.grants) >= 1024:
                return gh.json_response({"error": "请稍后再发起授权"}, 429)
            grant.busy = True
            self.grants[user_id] = grant
        try:
            device = await self._request(
                "POST",
                "https://github.com/login/device/code",
                "",
                {"client_id": client_id, "scope": "repo"},
            )
        except Exception:
            device = {}
        with self.mu:
            if self.grants.get(user_id) is not grant:
                return gh.json_response({"error": "GitHub 应用配置已变更，请重新连接"}, 409)
            device_code = device.get("device_code", "")
            user_code = device.get("user_code", "")
            verification_uri = device.get("verification_uri", "")
            expires_in = device.get("expires_in", 0)
            interval = device.get("interval", 0)
            valid_ints = (
                isinstance(expires_in, int)
                and not isinstance(expires_in, bool)
                and isinstance(interval, int)
                and not isinstance(interval, bool)
            )
            if (
                not isinstance(device_code, str)
                or not isinstance(user_code, str)
                or not isinstance(verification_uri, str)
                or not valid_ints
                or device_code == ""
                or user_code == ""
                or expires_in <= 0
                or expires_in > 1800
                or verification_uri != "https://github.com/login/device"
            ):
                self.grants.pop(user_id, None)
                return gh.json_response(
                    {
                        "error": "无法开始 GitHub 授权，请检查 OAuth App 是否启用 Device Flow 或稍后重试"
                    },
                    502,
                )
            now = time.monotonic()
            grant.code = device_code
            grant.expires = now + float(expires_in)
            grant.interval = float(max(5, interval))
            grant.next = now + grant.interval
            grant.busy = False
            return gh.json_response(
                {
                    "flowId": grant.id,
                    "userCode": user_code,
                    "verificationUri": verification_uri,
                    "expiresIn": expires_in,
                    "interval": int(grant.interval),
                }
            )

    async def start(self, request: Request) -> Response:
        response = await self._start(request)
        response.headers["cache-control"] = "no-store"
        return response

    async def _poll(self, request: Request) -> Response:
        failed, user_id = await self._current(request)
        if failed is not None:
            return failed
        try:
            data = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid github poll request"}, 400)
        raw_flow_id = data.get("flowId")
        if raw_flow_id is None:
            raw_flow_id = ""
        if not isinstance(raw_flow_id, str):
            return gh.json_response({"error": "invalid github poll request"}, 400)
        flow_id = raw_flow_id

        with self.mu:
            grant = self.grants.get(user_id)
            now = time.monotonic()
            if grant is None or grant.id != flow_id or now > grant.expires:
                return gh.json_response(
                    {"error": "授权已失效，请重新连接 GitHub"}, 400
                )
        try:
            client_id: str | None = await self._client_id()
            config_error = False
        except Exception:
            client_id = None
            config_error = True
        with self.mu:
            grant = self.grants.get(user_id)
            if grant is None or grant.id != flow_id or now > grant.expires:
                return gh.json_response(
                    {"error": "授权已失效，请重新连接 GitHub"}, 400
                )
            if config_error or client_id != grant.client_id:
                self.grants.pop(user_id, None)
                return gh.json_response(
                    {"error": "GitHub 应用配置已变更，请重新连接"}, 409
                )
            if grant.busy or time.monotonic() < grant.next:
                return gh.json_response(
                    {"status": "pending", "interval": int(grant.interval)}
                )
            grant.busy = True
            grant.next = time.monotonic() + grant.interval

        result: dict[str, Any] = {}
        identity: dict[str, Any] = {}
        err: Exception | None = None
        try:
            result = await self._request(
                "POST",
                "https://github.com/login/oauth/access_token",
                "",
                {
                    "client_id": grant.client_id,
                    "device_code": grant.code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
            access_token = result.get("access_token", "")
            if not isinstance(access_token, str):
                raise _GitHubRequestError("GitHub 返回了无效响应")
            if access_token != "":
                identity = await self._request(
                    "GET",
                    "https://api.github.com/user",
                    access_token,
                    None,
                )
                login = identity.get("login", "")
                if not isinstance(login, str):
                    raise _GitHubRequestError("GitHub 返回了无效响应")
                if login == "":
                    raise _GitHubRequestError("GitHub 未返回账号信息")
        except Exception as exc:
            err = exc

        with self.mu:
            grant = self.grants.get(user_id)
            result_grant = grant
            if result_grant is not None:
                result_grant.busy = False
            now = time.monotonic()
            if result_grant is None or now > result_grant.expires:
                return gh.json_response(
                    {"error": "授权已失效，请重新连接 GitHub"}, 400
                )
        try:
            current_client_id: str | None = await self._client_id()
            config_error = False
        except Exception:
            current_client_id = None
            config_error = True
        with self.mu:
            if self.grants.get(user_id) is not result_grant or result_grant is None:
                return gh.json_response(
                    {"error": "授权已失效，请重新连接 GitHub"}, 400
                )
            if config_error or current_client_id != result_grant.client_id:
                self.grants.pop(user_id, None)
                return gh.json_response(
                    {"error": "GitHub 应用配置已变更，请重新连接"}, 409
                )
            if err is not None:
                return gh.json_response({"error": str(err)}, 502)
            access_token = result.get("access_token", "")
            if not isinstance(access_token, str):
                access_token = ""
            result_error = result.get("error", "")
            if not isinstance(result_error, str):
                result_error = ""
            expires_in = result.get("expires_in", 0)
            if isinstance(expires_in, bool) or not isinstance(expires_in, int):
                return gh.json_response({"error": "GitHub 返回了无效响应"}, 502)
            if result_error in ("authorization_pending", "slow_down"):
                if result_error == "slow_down":
                    result_grant.interval += 5
                result_grant.next = time.monotonic() + result_grant.interval
                return gh.json_response(
                    {"status": "pending", "interval": int(result_grant.interval)}
                )
            self.grants.pop(user_id, None)
            if access_token == "":
                return gh.json_response(
                    {"error": "GitHub 授权被拒绝或已过期，请重新连接"}, 400
                )
            if expires_in > 0:
                return gh.json_response(
                    {
                        "error": "当前仅支持非过期 OAuth 令牌，请管理员关闭 OAuth App 的令牌过期选项后重试"
                    },
                    400,
                )
            login = identity.get("login", "") if isinstance(identity, dict) else ""
            if not isinstance(login, str):
                login = ""

        users_repo = await self._users_repo()
        existing_id = ""
        try:
            list_creds = getattr(users_repo, "git_http_credentials", None)
            if not callable(list_creds):
                raise RuntimeError("git credential store is unavailable")
            credentials = await gh.await_maybe(list_creds(user_id))
            for credential in credentials or []:
                if getattr(credential, "host", "") == "github.com":
                    existing_id = str(getattr(credential, "id", "") or "")
                    break
            save = getattr(users_repo, "save_git_http_credential", None)
            if not callable(save):
                raise RuntimeError("git credential store is unavailable")
            from hhcortex.domain import models

            entry = models.GitHTTPCredentialSecret(
                name="GitHub",
                host="github.com",
                platform="github",
                username="x-access-token",
                token=access_token,
            )
            await gh.await_maybe(save(user_id, existing_id, entry))
        except Exception as exc:
            return gh.respond(exc)
        storer = getattr(users_repo, "user", None)
        saved = await gh.await_maybe(storer(user_id)) if callable(storer) else None
        from hhcortex.domain.user import public_user

        return gh.json_response(
            {
                "status": "connected",
                "login": login,
                "user": public_user(saved) if saved is not None else None,
            }
        )

    async def poll(self, request: Request) -> Response:
        response = await self._poll(request)
        response.headers["cache-control"] = "no-store"
        return response

    async def _repositories(self, request: Request) -> Response:
        failed, user_id = await self._current(request)
        if failed is not None:
            return failed
        users_repo = await self._users_repo()
        lookup = getattr(users_repo, "git_http_credential_for_host", None)
        credential = None
        if callable(lookup):
            try:
                credential = await gh.await_maybe(lookup(user_id, "github.com"))
            except Exception:
                credential = None
        if credential is None:
            return gh.json_response({"error": "请先连接 GitHub"}, 400)
        raw_page = request.query_params.get("page", "1")
        try:
            page = _go_atoi(raw_page)
        except ValueError:
            return gh.json_response({"error": "无效页码"}, 400)
        if page < 1 or page > 10000:
            return gh.json_response({"error": "无效页码"}, 400)
        token = str(getattr(credential, "token", "") or "")
        endpoint = (
            "https://api.github.com/user/repos?per_page=100&sort=updated"
            "&affiliation=owner,collaborator,organization_member&page=" + str(page)
        )
        try:
            repositories = await self._request(
                "GET", endpoint, token, None, expect_list=True
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 502)
        count = len(repositories) if isinstance(repositories, list) else 0
        return gh.json_response(
            {"repositories": repositories, "hasMore": count == 100, "page": page}
        )

    async def repositories(self, request: Request) -> Response:
        response = await self._repositories(request)
        response.headers["cache-control"] = "no-store"
        return response


def get_github_handlers(server: Any) -> GithubHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("github")
    if existing is None:
        existing = GithubHandlers(server)
        handlers["github"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_github_handlers(server)
    server.get("/api/auth/github", h.status)
    server.put("/api/auth/github/config", h.configure)
    server.post("/api/auth/github/device", h.start)
    server.post("/api/auth/github/poll", h.poll)
    server.get("/api/auth/github/repositories", h.repositories)


__all__ = [
    "DEFAULT_GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_ID_PATTERN",
    "GithubGrant",
    "GithubHandlers",
    "get_github_handlers",
    "register_routes",
]