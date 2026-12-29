"""Per-user Git HTTP(S) credential settings and verification."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import tempfile
import threading
import time
import unicodedata
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import git_token_verify as gtv
from .server import HandlerBase

RESPONSE_LIMIT = 64 << 10
VERIFY_TIMEOUT_SECONDS = 15.0
IDENTITY_TIMEOUT_SECONDS = 3.0
GIT_COMMIT_IDENTITY_CACHE_TTL = 3600.0
GIT_COMMIT_IDENTITY_NEGATIVE_TTL = 60.0
GIT_COMMIT_IDENTITY_CACHE_MAX_ENTRIES = 4096

# Overridable in tests.
github_api_base = "https://api.github.com"
git_http_verify_client: Any = None
git_host_client: Any = None
git_commit_identity_now = time.time


class InvalidGitHostRequest(Exception):
    def __init__(self, message: str = "invalid git host request") -> None:
        super().__init__(message)


class InvalidGitHostResponse(Exception):
    def __init__(self, message: str = "invalid git host response") -> None:
        super().__init__(message)


class GitHTTPAPIStatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = int(status)


# ---------------------------------------------------------------------------
# Result wire shape (gitTokenVerifyResult)


def verify_result(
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


# ---------------------------------------------------------------------------
# Identity cache


class GitCommitIdentityStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, bytes], tuple[str, str, float]] = {}

    def get(self, key: tuple[str, str, bytes], now: float) -> tuple[str, str, bool]:
        with self._lock:
            if not self._entries:
                return "", "", False
            entry = self._entries.get(key)
            if entry is None:
                return "", "", False
            name, email, expires_at = entry
            if now >= expires_at:
                self._entries.pop(key, None)
                return "", "", False
            return name, email, True

    def set(self, key: tuple[str, str, bytes], name: str, email: str, ttl: float, now: float) -> None:
        if ttl <= 0:
            return
        with self._lock:
            if len(self._entries) >= GIT_COMMIT_IDENTITY_CACHE_MAX_ENTRIES:
                for existing_key in list(self._entries):
                    if now >= self._entries[existing_key][2]:
                        self._entries.pop(existing_key, None)
                if len(self._entries) >= GIT_COMMIT_IDENTITY_CACHE_MAX_ENTRIES:
                    self._entries.clear()
            self._entries[key] = (name, email, now + ttl)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


git_commit_identity_cache = GitCommitIdentityStore()


def git_commit_identity_key_for(api_base: str, host: str, token: str) -> tuple[str, str, bytes]:
    return (
        (api_base or "").strip().rstrip("/"),
        (host or "").strip(),
        hashlib.sha256((token or "").encode("utf-8")).digest(),
    )


# ---------------------------------------------------------------------------
# Host API base / client factories


def default_git_host_api_base(cred: Any) -> str:
    from hhcortex.domain import user as user_rules

    if getattr(cred, "host", "") == "github.com":
        return github_api_base
    return user_rules.api_base(cred)


git_host_api_base = default_git_host_api_base


def managed_git_api_base() -> str:
    if gtv.gongfeng_api_base:
        return gtv.gongfeng_api_base
    from hhcortex import gongfeng

    return gongfeng.config_from_env().api_base


def _make_verify_client(lookup: Any) -> Any:
    if git_http_verify_client is not None:
        return git_http_verify_client(lookup)
    from hhcortex import gitegress

    return gitegress.Client(lookup)


def _make_host_client(lookup: Any) -> Any:
    if git_host_client is not None:
        return git_host_client(lookup)
    from hhcortex import gitegress

    return gitegress.Client(lookup)


async def _close_client(client: Any) -> None:
    close = getattr(client, "aclose", None)
    if callable(close):
        try:
            await gh.await_maybe(close())
        except Exception:
            pass


async def _client_get(
    client: Any, url: str, headers: dict[str, str]
) -> tuple[int, bytes]:
    if client is None:
        raise InvalidGitHostRequest()
    get_fn = getattr(client, "get", None)
    if callable(get_fn):
        pending = get_fn(url, headers=headers)
    else:
        request_fn = getattr(client, "request", None)
        if callable(request_fn):
            pending = request_fn("GET", url, headers=headers)
        else:
            send_fn = getattr(client, "send", None)
            if not callable(send_fn):
                raise TypeError("HTTP client is unavailable")
            import httpx

            pending = send_fn(httpx.Request("GET", url, headers=headers))
    response = await gh.await_maybe(pending)
    status = int(getattr(response, "status_code", 0) or 0)
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        return status, bytes(content)
    aread = getattr(response, "aread", None)
    if callable(aread):
        raw = await gh.await_maybe(aread())
        return status, bytes(raw or b"")
    text = getattr(response, "text", "")
    return status, str(text).encode("utf-8")


# ---------------------------------------------------------------------------
# Identity decoding helpers


def _trim(value: Any) -> str:
    return str(value or "").strip()


def _int_field(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise InvalidGitHostResponse()
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise InvalidGitHostResponse()


def _split_host_port_host(host: str) -> str:
    if host.startswith("["):
        end = host.find("]")
        if end > 0 and (end + 1 == len(host) or host[end + 1] == ":"):
            rest = host[end + 1 :]
            if rest == "" or (rest.startswith(":") and rest[1:].isdigit()):
                return host[1:end]
    if host.count(":") == 1:
        name, port = host.split(":", 1)
        if port.isdigit():
            return name
    return host


def git_hub_commit_identity(
    host: str, user_id: int, login: str, name: str, email: str
) -> tuple[str, str]:
    login = _trim(login)
    commit_name = _trim(name)
    if commit_name == "":
        commit_name = login
    commit_email = _trim(email)
    if commit_email == "" and login != "":
        email_host = _trim(host)
        split_host = _split_host_port_host(email_host)
        if split_host:
            email_host = split_host
        if email_host == "":
            email_host = "github.com"
        if user_id > 0:
            commit_email = f"{user_id}+{login}@users.noreply.{email_host}"
        else:
            commit_email = f"{login}@users.noreply.{email_host}"
    return commit_name, commit_email


def git_lab_commit_identity(
    username: str, name: str, commit_email: str, public_email: str, email: str
) -> tuple[str, str]:
    commit_name = _trim(name)
    if commit_name == "":
        commit_name = _trim(username)
    resolved = ""
    for candidate in (commit_email, public_email, email):
        trimmed = _trim(candidate)
        if trimmed != "":
            resolved = trimmed
            break
    return commit_name, resolved


def decode_git_http_user_identity_detail(
    cred: Any, raw: bytes
) -> tuple[str, str, str, bool]:
    try:
        data = json.loads(raw[:RESPONSE_LIMIT].decode("utf-8"))
    except Exception:
        raise InvalidGitHostResponse() from None
    if not isinstance(data, dict):
        raise InvalidGitHostResponse()
    user_id = _int_field(data.get("id"))
    username = data.get("username")
    name = data.get("name")
    email = data.get("email")
    public_email = data.get("public_email")
    commit_email = data.get("commit_email")
    if getattr(cred, "platform", "") == "gitlab":
        login = _trim(username)
        if login == "":
            raise InvalidGitHostResponse()
        commit_name, resolved_email = git_lab_commit_identity(
            login,
            str(name or ""),
            str(commit_email or ""),
            str(public_email or ""),
            str(email or ""),
        )
        return login, commit_name, resolved_email, resolved_email != ""
    login = _trim(data.get("login"))
    if login == "":
        raise InvalidGitHostResponse()
    explicit_email = _trim(email) != ""
    commit_name, resolved_email = git_hub_commit_identity(
        str(getattr(cred, "host", "") or ""),
        user_id,
        login,
        str(name or ""),
        str(email or ""),
    )
    return login, commit_name, resolved_email, explicit_email


def decode_git_http_user_identity(cred: Any, raw: bytes) -> tuple[str, str, str]:
    login, commit_name, commit_email, _explicit = decode_git_http_user_identity_detail(
        cred, raw
    )
    return login, commit_name, commit_email


async def fetch_git_http_commit_identity_with_base(
    cred: Any, base: str, client: Any
) -> tuple[str, str, str]:
    from hhcortex.domain import user as user_rules

    token = str(getattr(cred, "token", "") or "")
    if base == "" or token == "" or client is None:
        raise InvalidGitHostRequest()
    url = base.rstrip("/") + "/user"
    header_name, header_value = user_rules.api_auth_header(cred)
    headers = {header_name: header_value}
    if getattr(cred, "platform", "") == "github":
        headers["Accept"] = "application/vnd.github+json"
    status, raw = await _client_get(client, url, headers)
    if status != 200:
        raise GitHTTPAPIStatusError(status)
    login, commit_name, commit_email, explicit_email = decode_git_http_user_identity_detail(
        cred, raw
    )
    if getattr(cred, "platform", "") == "github" and not explicit_email:
        email = await fetch_github_verified_email(cred, base, client)
        if email != "":
            commit_email = email
    return login, commit_name, commit_email


async def fetch_github_verified_email(cred: Any, base: str, client: Any) -> str:
    from hhcortex.domain import user as user_rules

    try:
        header_name, header_value = user_rules.api_auth_header(cred)
        headers = {
            header_name: header_value,
            "Accept": "application/vnd.github+json",
        }
        status, raw = await _client_get(
            client, base.rstrip("/") + "/user/emails", headers
        )
    except Exception:
        return ""
    if status != 200:
        return ""
    try:
        emails = json.loads(raw[:RESPONSE_LIMIT].decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(emails, list):
        return ""
    verified_fallback = ""
    primary_fallback = ""
    for entry in emails:
        if not isinstance(entry, dict):
            continue
        addr = _trim(entry.get("email"))
        if addr == "":
            continue
        primary = bool(entry.get("primary"))
        verified = bool(entry.get("verified"))
        if primary and verified:
            return addr
        if verified and verified_fallback == "":
            verified_fallback = addr
        if primary and primary_fallback == "":
            primary_fallback = addr
    if verified_fallback != "":
        return verified_fallback
    return primary_fallback


async def _gongfeng_do_with_client(
    client: Any, url: str, token: str
) -> tuple[int, bytes]:
    status, raw = await _client_get(client, url, {"PRIVATE-TOKEN": token})
    if status not in (401, 403):
        return status, raw
    return await _client_get(client, url, {"Authorization": "Bearer " + token})


async def fetch_managed_commit_identity(
    cred: Any, client: Any
) -> tuple[str, str, str]:
    from hhcortex.domain import models as domain_models

    base = managed_git_api_base()
    token = str(getattr(cred, "token", "") or "")
    if base == "" or token == "" or client is None:
        raise InvalidGitHostRequest()
    status, raw = await _gongfeng_do_with_client(
        client, base.rstrip("/") + "/user", token
    )
    if status != 200:
        raise GitHTTPAPIStatusError(status)
    gl_cred = domain_models.GitHTTPCredential(
        id=getattr(cred, "id", ""),
        name=getattr(cred, "name", ""),
        platform="gitlab",
        host=getattr(cred, "host", ""),
        username=getattr(cred, "username", ""),
        managed=bool(getattr(cred, "managed", False)),
    )
    return decode_git_http_user_identity(gl_cred, raw)


def _chain_has(exc: BaseException, cls: type[BaseException]) -> bool:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, cls):
            return True
        for attr in ("__cause__", "__context__"):
            nested = getattr(current, attr, None)
            if isinstance(nested, BaseException):
                stack.append(nested)
    return False


async def verify_git_http_token(cred: Any, client: Any) -> dict[str, Any]:
    from hhcortex import gitegress
    from hhcortex.domain import user as user_rules

    host = str(getattr(cred, "host", "") or "")
    token = str(getattr(cred, "token", "") or "")
    if bool(getattr(cred, "managed", False)):
        res = await gtv.verify_gongfeng_token(token)
        valid = bool(res.get("valid"))
        login = str(res.get("login") or "")
        scopes = res.get("scopes")
        missing = res.get("missing")
        error = str(res.get("error") or "")
        commit_name = ""
        commit_email = ""
        if valid:
            try:
                _login, name, email = await fetch_managed_commit_identity(cred, client)
            except Exception:
                pass
            else:
                commit_name = name
                commit_email = email
                if email != "":
                    base = managed_git_api_base()
                    if base != "":
                        git_commit_identity_cache.set(
                            git_commit_identity_key_for(base, host, token),
                            name,
                            email,
                            GIT_COMMIT_IDENTITY_CACHE_TTL,
                            git_commit_identity_now(),
                        )
        return verify_result(
            valid=valid,
            login=login,
            commit_name=commit_name,
            commit_email=commit_email,
            scopes=list(scopes) if isinstance(scopes, list) else None,
            missing=list(missing) if isinstance(missing, list) else None,
            error=error,
        )
    base = user_rules.api_base(cred)
    if base == "":
        return verify_result(error="该平台不支持在线校验，令牌会在 Git 操作时使用")
    try:
        login, commit_name, commit_email = await fetch_git_http_commit_identity_with_base(
            cred, base, client
        )
    except Exception as exc:
        if isinstance(exc, gitegress.ErrNonPublicAddress) or _chain_has(
            exc, gitegress.ErrNonPublicAddress
        ):
            return verify_result(
                error="此 Git HTTPS 主机尚未授权，请联系平台管理员在「Git 主机信任」中登记。"
            )
        if isinstance(exc, gitegress.ErrHTTPSAddressChanged) or _chain_has(
            exc, gitegress.ErrHTTPSAddressChanged
        ):
            return verify_result(
                error="Git 主机解析地址已变更，请联系平台管理员更新该主机的 HTTPS 授权。"
            )
        if isinstance(exc, gitegress.ErrHTTPSHostLookup) or _chain_has(
            exc, gitegress.ErrHTTPSHostLookup
        ):
            return verify_result(error="暂时无法读取 Git 主机授权，请稍后重试。")
        if isinstance(exc, GitHTTPAPIStatusError):
            return verify_result(
                error=f"{host} 返回 HTTP {exc.status}，请检查令牌"
            )
        if isinstance(exc, InvalidGitHostResponse):
            return verify_result(error=f"{host} 返回了无法识别的响应")
        if isinstance(exc, InvalidGitHostRequest):
            return verify_result(error="无效的校验请求")
        return verify_result(error=f"无法连接 {host}：{exc}")
    if commit_email != "":
        git_commit_identity_cache.set(
            git_commit_identity_key_for(base, host, token),
            commit_name,
            commit_email,
            GIT_COMMIT_IDENTITY_CACHE_TTL,
            git_commit_identity_now(),
        )
    return verify_result(
        valid=True,
        login=login,
        commit_name=commit_name,
        commit_email=commit_email,
    )


async def resolve_git_commit_identity(
    ctx: Any, store: Any, cred: Any
) -> tuple[str, str]:
    del ctx
    token = str(getattr(cred, "token", "") or "")
    if token == "":
        return "", ""
    if bool(getattr(cred, "managed", False)):
        base = managed_git_api_base()
    else:
        base = git_host_api_base(cred)
    if base == "":
        return "", ""
    now = git_commit_identity_now()
    key = git_commit_identity_key_for(
        base, str(getattr(cred, "host", "") or ""), token
    )
    cached_name, cached_email, hit = git_commit_identity_cache.get(key, now)
    if hit:
        return cached_name, cached_email
    lookup = None
    if store is not None:
        https_hosts = getattr(store, "https_hosts", None)
        if https_hosts is not None:
            lookup = getattr(https_hosts, "platform_git_https_addresses", None)
    owned = git_host_client is None
    client = None
    try:
        client = _make_host_client(lookup)
    except Exception:
        client = None
    try:
        if client is None:
            raise InvalidGitHostRequest()
        async with asyncio.timeout(IDENTITY_TIMEOUT_SECONDS):
            if bool(getattr(cred, "managed", False)):
                _login, name, email = await fetch_managed_commit_identity(cred, client)
            else:
                _login, name, email = await fetch_git_http_commit_identity_with_base(
                    cred, base, client
                )
    except Exception:
        git_commit_identity_cache.set(
            key,
            "",
            "",
            GIT_COMMIT_IDENTITY_NEGATIVE_TTL,
            git_commit_identity_now(),
        )
        return "", ""
    finally:
        if owned:
            await _close_client(client)
    if _trim(email) == "":
        git_commit_identity_cache.set(
            key,
            "",
            "",
            GIT_COMMIT_IDENTITY_NEGATIVE_TTL,
            git_commit_identity_now(),
        )
        return "", ""
    git_commit_identity_cache.set(
        key,
        name,
        email,
        GIT_COMMIT_IDENTITY_CACHE_TTL,
        git_commit_identity_now(),
    )
    return name, email


# ---------------------------------------------------------------------------
# Settings / verification handlers


def _has_control(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _has_space_or_control(value: str) -> bool:
    return any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value)


def git_http_credential_from_input(input_data: dict[str, Any]) -> Any:
    from hhcortex.domain import user as user_rules
    from hhcortex.domain.https_host import parse_git_http_endpoint
    from hhcortex.domain.models import GitHTTPCredentialSecret

    host_input = str(input_data.get("host") or "")
    try:
        endpoint = parse_git_http_endpoint(host_input)
    except Exception as exc:
        raise ValueError(str(exc)) from None
    name = str(input_data.get("name") or "").strip()
    if name == "" or len(name) > 80:
        raise ValueError("请输入 1 到 80 个字符的凭据名称")
    host = endpoint.scope()
    platform = "other"
    if host == "github.com":
        platform = "github"
    raw_platform = str(input_data.get("platform") or "")
    if endpoint.scheme != "http" and raw_platform.strip() != "":
        platform, ok = user_rules.normalize_git_platform(raw_platform)
        if not ok:
            raise ValueError("平台只能是 github、gitlab 或 other")
    username = str(input_data.get("username") or "").strip()
    if (
        len(username.encode("utf-8")) > 128
        or ":" in username
        or _has_control(username)
    ):
        raise ValueError("用户名不超过 128 个字符，且不能包含冒号或控制字符")
    token = str(input_data.get("token") or "").strip()
    if len(token.encode("utf-8")) > 4096 or _has_space_or_control(token):
        raise ValueError("访问令牌不超过 4096 个字符，且不能包含空白或控制字符")
    return GitHTTPCredentialSecret(
        name=name,
        platform=platform,
        host=host,
        username=username,
        token=token,
    )


def _users_repo(server: Any) -> Any:
    store = getattr(server, "store", None) or getattr(server, "repo", None)
    if store is None:
        return None
    users = getattr(store, "users", None)
    if users is not None:
        return users
    return store


def _https_hosts_repo(server: Any) -> Any:
    store = getattr(server, "store", None) or getattr(server, "repo", None)
    if store is None:
        return None
    return getattr(store, "https_hosts", None)


def _http_hosts_repo(server: Any) -> Any:
    store = getattr(server, "store", None) or getattr(server, "repo", None)
    if store is None:
        return None
    return getattr(store, "git_http_hosts", None)


def _credential_error_response(exc: BaseException) -> Response:
    from hhcortex.repo.git_credentials import (
        GitHTTPCredentialExistsError,
        GitHTTPCredentialManagedError,
        GitHTTPHostUnauthorizedError,
        GitHTTPTokenRequiredError,
        RecordNotFoundError,
    )

    if isinstance(exc, (GitHTTPTokenRequiredError, GitHTTPCredentialManagedError)):
        return gh.json_response({"error": str(exc)}, 400)
    if isinstance(exc, GitHTTPCredentialExistsError):
        return gh.json_response({"error": str(exc)}, 409)
    if isinstance(exc, GitHTTPHostUnauthorizedError):
        return gh.json_response({"error": str(exc)}, 403)
    if isinstance(exc, RecordNotFoundError):
        return gh.json_response({"error": "此主机的访问令牌已不存在"}, 404)
    return gh.respond(exc)


async def verify_plain_git_repository(cred: Any, raw_url: str, server: Any) -> dict[str, Any]:
    from hhcortex import gitwork
    from hhcortex.domain import user as user_rules
    from hhcortex.gitwork import http_credentials, https_host, https_remote

    try:
        remote, _name = https_remote.git_http_repository_url(raw_url)
    except Exception as exc:
        return verify_result(error=str(exc))
    endpoint, ok = https_host.git_http_remote_endpoint(remote)
    if not ok or endpoint.scope() != getattr(cred, "host", "") or endpoint.scheme != "http":
        return verify_result(error="仓库地址必须与此令牌的 HTTP 主机和端口一致")
    hosts_repo = _http_hosts_repo(server)
    try:
        if hosts_repo is None:
            raise RuntimeError("HTTP host store unavailable")
        authorized = await gh.await_maybe(
            hosts_repo.platform_git_http_host_authorized(endpoint.authority)
        )
    except Exception:
        return verify_result(error="暂时无法读取 Git 主机授权，请稍后重试")
    if not authorized:
        from hhcortex.repo.git_credentials import GitHTTPHostUnauthorizedError

        return verify_result(error=str(GitHTTPHostUnauthorizedError()))
    try:
        workspace = tempfile.mkdtemp(prefix="hhcortex-git-access-")
    except Exception:
        return verify_result(error="暂时无法创建 Git 校验目录")
    try:
        context = http_credentials.with_http_credentials(
            None,
            {
                getattr(cred, "host", ""): http_credentials.HTTPCredential(
                    username=user_rules.git_username(cred),
                    token=str(getattr(cred, "token", "") or ""),
                )
            },
        )
        try:
            await gh.await_maybe(
                gitwork.run(context, workspace, "ls-remote", "--", remote)
            )
        except Exception:
            return verify_result(
                error="无法读取仓库，请检查仓库地址、HTTP 主机授权与令牌的读取权限"
            )
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    return verify_result(repository_readable=True)


class GitHTTPCredentialsHandlers(HandlerBase):
    """Handler group for user Git HTTP credential routes."""

    async def credentials(self, request: Request) -> Response:
        return await self._respond_credentials(request, mutate=None)

    async def save(self, request: Request) -> Response:
        return await self._respond_credentials(request, mutate="save")

    async def remove(self, request: Request) -> Response:
        return await self._respond_credentials(request, mutate="delete")

    async def verify(self, request: Request) -> Response:
        user_id, failed = await self._owner(request)
        if failed is not None:
            return failed
        repo = _users_repo(self.server)
        if repo is None:
            return gh.json_response(verify_result(error="存储不可用"), 200)
        credential_id = str((request.path_params or {}).get("credID", "") or "")
        try:
            cred = await gh.await_maybe(
                repo.git_http_credential_by_id(user_id, credential_id)
            )
        except Exception as exc:
            return gh.respond(exc)
        if cred is None:
            return gh.json_response(
                verify_result(error="此主机的访问令牌已不存在"), 404
            )
        host = str(getattr(cred, "host", "") or "")
        if host.startswith("http://"):
            try:
                data = await gh.decode_limit(request, None, 8 << 10)
            except gh.HTTPError as exc:
                return gh.json_response({"error": exc.message}, exc.status)
            if not isinstance(data, dict):
                data = {}
            raw_url = data.get("repoUrl", "")
            try:
                async with asyncio.timeout(VERIFY_TIMEOUT_SECONDS):
                    result = await verify_plain_git_repository(
                        cred, "" if raw_url is None else str(raw_url), self.server
                    )
            except TimeoutError:
                result = verify_result(error="无法读取仓库，请检查仓库地址、HTTP 主机授权与令牌的读取权限")
            return gh.json_response(result)
        lookup = None
        https_hosts = _https_hosts_repo(self.server)
        if https_hosts is not None:
            lookup = getattr(https_hosts, "platform_git_https_addresses", None)
        owned = git_http_verify_client is None
        client = None
        try:
            client = _make_verify_client(lookup)
            async with asyncio.timeout(VERIFY_TIMEOUT_SECONDS):
                result = await verify_git_http_token(cred, client)
        except TimeoutError:
            result = verify_result(error=f"无法连接 {host}：context deadline exceeded")
        except Exception as exc:
            result = verify_result(error=f"无法连接 {host}：{exc}")
        finally:
            if owned:
                await _close_client(client)
        return gh.json_response(result)

    async def _owner(self, request: Request) -> tuple[int, Response | None]:
        raw_id = str((request.path_params or {}).get("id", "") or "")
        try:
            user_id = int(raw_id)
        except ValueError:
            return 0, gh.json_response({"error": "valid user id is required"}, 400)
        if user_id <= 0:
            return 0, gh.json_response({"error": "valid user id is required"}, 400)
        current = await ac.request_user(request, False, self.server)
        if current is None or int(getattr(current, "id", 0) or 0) != user_id:
            return 0, gh.json_response(
                {"error": "只能管理当前登录用户的 Git 访问令牌"}, 403
            )
        return user_id, None

    async def _respond_credentials(
        self, request: Request, mutate: str | None
    ) -> Response:
        user_id, failed = await self._owner(request)
        if failed is not None:
            return failed
        repo = _users_repo(self.server)
        if repo is None:
            return gh.json_response({"error": "存储不可用"}, 500)
        if mutate == "save":
            try:
                data = await gh.decode_limit(request, None, 16 << 10)
            except gh.HTTPError as exc:
                return gh.json_response({"error": exc.message}, exc.status)
            if not isinstance(data, dict):
                data = {}
            existing_id = data.get("id", "")
            existing_id = "" if existing_id is None else str(existing_id)
            try:
                cred = git_http_credential_from_input(data)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            try:
                await gh.await_maybe(
                    repo.save_git_http_credential(user_id, existing_id, cred)
                )
            except Exception as exc:
                return _credential_error_response(exc)
        elif mutate == "delete":
            credential_id = str((request.path_params or {}).get("credID", "") or "")
            try:
                await gh.await_maybe(
                    repo.delete_git_http_credential(user_id, credential_id)
                )
            except Exception as exc:
                return _credential_error_response(exc)
        try:
            creds = await gh.await_maybe(repo.git_http_credentials(user_id))
        except Exception as exc:
            return gh.respond(exc)
        response = gh.json_response(list(creds or []))
        response.headers["cache-control"] = "no-store"
        return response


def get_git_http_credentials_handlers(server: Any) -> GitHTTPCredentialsHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("git_http_credentials")
    if existing is None:
        existing = GitHTTPCredentialsHandlers(server)
        handlers["git_http_credentials"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_git_http_credentials_handlers(server)
    server.get("/api/users/:id/git-http-credentials", h.credentials)
    server.put("/api/users/:id/git-http-credentials", h.save)
    server.delete("/api/users/:id/git-http-credentials/:credID", h.remove)
    server.post("/api/users/:id/git-http-credentials/:credID/verify", h.verify)


__all__ = [
    "GIT_COMMIT_IDENTITY_CACHE_MAX_ENTRIES",
    "GIT_COMMIT_IDENTITY_CACHE_TTL",
    "GIT_COMMIT_IDENTITY_NEGATIVE_TTL",
    "GitCommitIdentityStore",
    "GitHTTPAPIStatusError",
    "GitHTTPCredentialsHandlers",
    "InvalidGitHostRequest",
    "InvalidGitHostResponse",
    "decode_git_http_user_identity",
    "decode_git_http_user_identity_detail",
    "fetch_git_http_commit_identity_with_base",
    "fetch_github_verified_email",
    "fetch_managed_commit_identity",
    "get_git_http_credentials_handlers",
    "git_commit_identity_cache",
    "git_commit_identity_key_for",
    "git_host_api_base",
    "git_host_client",
    "git_http_credential_from_input",
    "git_http_verify_client",
    "github_api_base",
    "managed_git_api_base",
    "register_routes",
    "resolve_git_commit_identity",
    "verify_git_http_token",
    "verify_plain_git_repository",
]