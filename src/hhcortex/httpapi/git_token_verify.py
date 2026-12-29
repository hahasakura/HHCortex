"""Git token verification endpoints."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase

GITHUB_API_BASE = "https://api.github.com"
REQUIRED_GIT_TOKEN_SCOPES = ("read_repository", "write_repository")
RESPONSE_LIMIT_BYTES = 64 << 10
VERIFY_TIMEOUT_SECONDS = 10.0

# Overridable API base for tests.
gongfeng_api_base = ""


def _client_factory(timeout: float) -> Any:
    """Create an async HTTP client; tests may override this hook."""
    import httpx

    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


async def _request(
    method: str, url: str, headers: dict[str, str], timeout: float
) -> tuple[int, bytes]:
    client = _client_factory(timeout)
    try:
        if hasattr(client, "__aenter__"):
            async with client as session:
                response = await session.request(method, url, headers=headers)
                status = int(getattr(response, "status_code", 0) or 0)
                if callable(getattr(response, "aread", None)):
                    raw = await response.aread()
                else:
                    raw = getattr(response, "content", b"") or b""
                return status, bytes(raw)
        response = await gh.await_maybe(client.request(method, url, headers=headers))
        status = int(getattr(response, "status_code", 0) or 0)
        raw = getattr(response, "content", b"") or b""
        if callable(getattr(response, "aread", None)):
            raw = await gh.await_maybe(response.aread())
        return status, bytes(raw)
    finally:
        close = getattr(client, "aclose", None)
        if callable(close):
            try:
                await gh.await_maybe(close())
            except Exception:
                pass


def _result(
    *,
    valid: bool = False,
    repository_readable: bool = False,
    login: str = "",
    commit_name: str = "",
    commit_email: str = "",
    scopes: list[str] | None = None,
    missing: list[str] | None = None,
    error: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {"valid": bool(valid)}
    if repository_readable:
        out["repositoryReadable"] = True
    if login:
        out["login"] = login
    if commit_name:
        out["commitName"] = commit_name
    if commit_email:
        out["commitEmail"] = commit_email
    if scopes:
        out["scopes"] = list(scopes)
    if missing:
        out["missing"] = list(missing)
    if error:
        out["error"] = error
    return out


async def _verify_github_token(token: str) -> dict[str, Any]:
    url = GITHUB_API_BASE.rstrip("/") + "/user"
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
    }
    try:
        status, raw = await _request("GET", url, headers, VERIFY_TIMEOUT_SECONDS)
    except Exception:
        return _result(error="Could not reach GitHub")
    if status != 200:
        return _result(error=f"GitHub returned HTTP {status}; check your token")
    try:
        data = json.loads(raw[:RESPONSE_LIMIT_BYTES].decode("utf-8"))
    except Exception:
        return _result(error="Invalid GitHub response")
    login = str(data.get("login") or "") if isinstance(data, dict) else ""
    if login == "":
        return _result(error="Invalid GitHub response")
    return _result(valid=True, login=login)


def missing_git_token_scopes(scopes: list[str], required: list[str] | tuple[str, ...]) -> list[str]:
    if not scopes:
        return []
    present = set(scopes)
    return [scope for scope in required if scope not in present]


async def _gongfeng_do_once(
    url: str, token: str, bearer: bool, timeout: float = VERIFY_TIMEOUT_SECONDS
) -> tuple[int, bytes]:
    headers = (
        {"Authorization": "Bearer " + token}
        if bearer
        else {"PRIVATE-TOKEN": token}
    )
    return await _request("GET", url, headers, timeout)


async def gongfeng_do(url: str, token: str) -> tuple[int, bytes]:
    status, body = await _gongfeng_do_once(url, token, False)
    if status not in (401, 403):
        return status, body
    return await _gongfeng_do_once(url, token, True)


def _gongfeng_base() -> str:
    if gongfeng_api_base:
        return gongfeng_api_base
    from hhcortex import gongfeng

    return gongfeng.config_from_env().api_base


async def gongfeng_token_user(base: str, token: str) -> tuple[str, str]:
    try:
        status, raw = await gongfeng_do(base.rstrip("/") + "/user", token)
    except Exception as exc:
        return "", f"无法连接工蜂：{exc}"
    if status in (401, 403):
        return "", "令牌无效或已过期：请确认填写的是工蜂「个人访问令牌」"
    if status != 200:
        return "", f"工蜂返回 HTTP {status}"
    try:
        data = json.loads(raw[:RESPONSE_LIMIT_BYTES].decode("utf-8"))
    except Exception:
        return "", "工蜂返回的用户信息无法解析，请稍后重试校验"
    if not isinstance(data, dict):
        return "", "工蜂返回的用户信息无法解析，请稍后重试校验"
    username = str(data.get("username") or "")
    private_token = str(data.get("private_token") or "")
    if private_token != "" and private_token == token:
        return "", (
            "当前配置的是工蜂「私人令牌」，只能用于 API，不能克隆或推送仓库。"
            "请在工蜂「个人配置 → 帐号」中创建「个人访问令牌」，勾选 "
            "read_repository、write_repository 权限，然后替换并保存"
        )
    return username, ""


async def gongfeng_token_self(token: str) -> tuple[list[str], str, str]:
    base = _gongfeng_base()
    if not base:
        return [], "", "服务端未配置工蜂主机，无法校验工蜂令牌"
    try:
        status, raw = await gongfeng_do(
            base.rstrip("/") + "/personal_access_tokens/self", token
        )
    except Exception as exc:
        return [], "", f"无法连接工蜂：{exc}"
    if status == 404:
        login, error = await gongfeng_token_user(base, token)
        if error:
            return [], "", error
        return [], login, ""
    if status in (401, 403):
        return (
            [],
            "",
            "令牌无效或已过期：请确认填写的是工蜂「个人访问令牌」",
        )
    if status != 200:
        return [], "", f"工蜂返回 HTTP {status}"
    try:
        info = json.loads(raw[:RESPONSE_LIMIT_BYTES].decode("utf-8"))
    except Exception:
        return [], "", f"工蜂返回内容无法解析（HTTP {status}）"
    if not isinstance(info, dict):
        return [], "", f"工蜂返回内容无法解析（HTTP {status}）"
    if bool(info.get("revoked")) or not bool(info.get("active")):
        return [], "", "令牌已被撤销或未激活"
    raw_scopes = info.get("scopes")
    scopes: list[str] = []
    if isinstance(raw_scopes, list):
        scopes = [str(item) for item in raw_scopes if isinstance(item, str)]
    user = info.get("user")
    login = ""
    if isinstance(user, dict):
        login = str(user.get("username") or "")
    return scopes, login, ""


async def verify_gongfeng_token(token: str) -> dict[str, Any]:
    scopes, login, error = await gongfeng_token_self(token)
    if error:
        return _result(valid=False, error=error)
    missing = missing_git_token_scopes(list(scopes), list(REQUIRED_GIT_TOKEN_SCOPES))
    return _result(
        valid=len(missing) == 0,
        login=login,
        scopes=scopes,
        missing=missing,
    )


def _credential_repo(server: Any) -> Any:
    store = getattr(server, "store", None) or getattr(server, "repo", None)
    if store is None:
        return None
    users = getattr(store, "users", None)
    return users if users is not None else store


class GitTokenVerifyHandlers(HandlerBase):
    """Handler group for ``/api/users/:id/git-token/verify``."""

    async def verify(self, request: Request) -> Response:
        raw_id = str((request.path_params or {}).get("id", "") or "")
        try:
            user_id = int(raw_id)
        except ValueError:
            return gh.json_response(
                _result(error="valid user id is required"), 400
            )
        if user_id <= 0:
            return gh.json_response(
                _result(error="valid user id is required"), 400
            )
        current = await ac.request_user(request, False, self.server)
        if current is None or int(getattr(current, "id", 0) or 0) != user_id:
            return gh.json_response(
                _result(error="只能校验当前登录用户的凭据"), 403
            )
        token = ""
        if request.method.upper() == "POST":
            try:
                req = await gh.decode(request)
            except gh.HTTPError as exc:
                return gh.json_response({"error": exc.message}, exc.status)
            if isinstance(req, dict):
                raw_token = req.get("token", "")
                token = (str(raw_token) if raw_token is not None else "").strip()
        if token == "":
            repo = _credential_repo(self.server)
            if repo is None:
                return gh.json_response(_result(error="存储不可用"), 200)
            try:
                credential = await gh.await_maybe(
                    repo.git_http_credential_for_host(user_id, "github.com")
                )
            except Exception:
                credential = None
            if credential is not None:
                token = str(getattr(credential, "token", "") or "")
        from hhcortex.domain.https_host import split_token

        _kind, token = split_token(token)
        if not token:
            return gh.json_response(
                _result(error="尚未配置 Git Token，请先在个人配置中填写"), 200
            )
        result = await _verify_github_token(token)
        return gh.json_response(result)


def get_git_token_verify_handlers(server: Any) -> GitTokenVerifyHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("git_token_verify")
    if existing is None:
        existing = GitTokenVerifyHandlers(server)
        handlers["git_token_verify"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_git_token_verify_handlers(server)
    server.get("/api/users/:id/git-token/verify", h.verify)
    server.post("/api/users/:id/git-token/verify", h.verify)


__all__ = [
    "GITHUB_API_BASE",
    "REQUIRED_GIT_TOKEN_SCOPES",
    "GitTokenVerifyHandlers",
    "get_git_token_verify_handlers",
    "gongfeng_api_base",
    "gongfeng_do",
    "gongfeng_token_self",
    "gongfeng_token_user",
    "missing_git_token_scopes",
    "register_routes",
    "verify_gongfeng_token",
]