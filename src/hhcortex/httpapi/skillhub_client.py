"""SkillHub Open API client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import Any
from urllib.parse import quote, urlencode

import httpx

SKILLHUB_DEFAULT_BASE_URL = "https://api.skillhub.cn"
SKILLHUB_SITE_URL = "https://skillhub.cn"
SKILLHUB_REQUEST_TIMEOUT = 15.0
SKILLHUB_DOWNLOAD_TIMEOUT = 60.0
SKILLHUB_RETRY_DELAY = 0.4
SKILLHUB_CATEGORY_TTL = 600.0
SKILLHUB_JSON_LIMIT = 4 << 20
SKILLHUB_MAX_REDIRECTS = 5

SKILLHUB_API_KEY_HEADER = "X-API-Key"
SKILLHUB_USER_HEADER = "X-Client-User-Id"


class SkillhubError(Exception):
    def __init__(self, status: int, upstream: int = 0, message: str = "") -> None:
        super().__init__(message)
        self.status = int(status)
        self.upstream = int(upstream)
        self.message = message


def is_skillhub_not_found(err: BaseException | None) -> bool:
    return isinstance(err, SkillhubError) and err.upstream == 404


def skillhub_user_key(user_id: int, login: str) -> str:
    raw = (login or "").strip()
    if user_id > 0:
        raw = str(int(user_id))
    if raw == "":
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def skillhub_status_error(status: int, body: bytes) -> SkillhubError:
    payload: dict[str, Any] = {}
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace")) if body else None
        if isinstance(parsed, dict):
            payload = parsed
    except Exception:
        payload = {}
    remote = str(payload.get("error") or "").strip()
    if remote == "":
        remote = str(payload.get("message") or "").strip()
    if len(remote) > 200:
        remote = remote[:200]
    out = SkillhubError(502, status, "")
    if status == 404:
        out.status, out.message = 404, "SkillHub 上未找到该技能或文件（可能已下架或不可见）"
    elif status == 413:
        out.status, out.message = 422, "文件超过 SkillHub 单文件上限"
    elif status == 429:
        out.status, out.message = 429, "SkillHub 请求过于频繁，请稍后重试"
    elif status >= 500:
        out.message = f"SkillHub 服务暂时不可用（HTTP {status}），请稍后重试"
    else:
        out.message = f"SkillHub 请求失败（HTTP {status}）"
        if remote != "":
            out.message += "：" + remote
    return out


def _encode_query(query: dict[str, str] | None) -> str:
    if not query:
        return ""
    return urlencode(sorted((str(k), str(v)) for k, v in query.items()))


def _go_path_escape(value: str) -> str:
    # Path escaping leaves unreserved characters and escapes everything else.
    return quote(value, safe="-_.~")


class SkillhubClient:
    def __init__(self, base_url: str = "", api_key: str = "") -> None:
        base = (base_url or "").strip().rstrip("/")
        self.base_url = base if base else SKILLHUB_DEFAULT_BASE_URL
        self.api_key = (api_key or "").strip()
        self.timeout = SKILLHUB_REQUEST_TIMEOUT
        self.download_timeout = SKILLHUB_DOWNLOAD_TIMEOUT
        self.retry_delay = SKILLHUB_RETRY_DELAY
        self.category_ttl = SKILLHUB_CATEGORY_TTL
        self._categories: list[dict[str, str]] | None = None
        self._categories_at = 0.0

    async def _get_once(
        self,
        path: str,
        query: dict[str, str] | None,
        user_key: str,
        timeout: float,
        limit: int,
    ) -> bytes:
        target = self.base_url + path
        encoded = _encode_query(query)
        if encoded:
            target += "?" + encoded
        headers = {"Accept": "application/json, */*"}
        if self.api_key:
            headers[SKILLHUB_API_KEY_HEADER] = self.api_key
        if user_key:
            headers[SKILLHUB_USER_HEADER] = user_key
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=True) as client:
                current_url = target
                initial_headers = dict(headers)
                original_host = httpx.URL(target).netloc
                for attempt in range(SKILLHUB_MAX_REDIRECTS + 1):
                    if attempt == 0 or httpx.URL(current_url).netloc == original_host:
                        current_headers = dict(initial_headers)
                    else:
                        current_headers = dict(initial_headers)
                        current_headers.pop(SKILLHUB_API_KEY_HEADER, None)
                        current_headers.pop(SKILLHUB_USER_HEADER, None)
                    response = await client.get(current_url, headers=current_headers)
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location", "")
                        if location == "":
                            break
                        if attempt >= SKILLHUB_MAX_REDIRECTS - 1:
                            raise httpx.TooManyRedirects("too many redirects", request=response.request)
                        current_url = str(response.url.join(location))
                        continue
                    body = response.content
                    if response.status_code >= 400:
                        raise skillhub_status_error(response.status_code, body)
                    if len(body) > limit:
                        raise SkillhubError(
                            422, 413, "SkillHub 返回内容超过平台限额"
                        )
                    return body
                raise httpx.TooManyRedirects("too many redirects")
        except SkillhubError:
            raise
        except Exception as exc:
            if isinstance(exc, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
                raise SkillhubError(504, 0, "SkillHub 响应超时，请稍后重试") from exc
            raise SkillhubError(502, 0, "无法连接 SkillHub，请检查网络后重试") from exc

    async def get(
        self,
        path: str,
        query: dict[str, str] | None,
        user_key: str,
        timeout: float,
        limit: int,
    ) -> bytes:
        try:
            return await self._get_once(path, query, user_key, timeout, limit)
        except SkillhubError as err:
            if err.upstream == 429 or err.upstream >= 500:
                await asyncio.sleep(self.retry_delay)
                return await self._get_once(path, query, user_key, timeout, limit)
            raise

    async def get_json(
        self, path: str, query: dict[str, str] | None, user_key: str
    ) -> dict[str, Any]:
        body = await self.get(path, query, user_key, self.timeout, SKILLHUB_JSON_LIMIT)
        try:
            parsed = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise SkillhubError(502, 0, "SkillHub 返回了无法解析的数据") from exc
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            raise SkillhubError(502, 0, "SkillHub 返回了无法解析的数据")
        return parsed

    async def list(self, query: dict[str, str], user_key: str) -> dict[str, Any]:
        out = await self.get_json("/api/skills", query, user_key)
        code = int(out.get("code") or 0)
        if code != 0:
            msg = "SkillHub 列表接口返回错误"
            message = str(out.get("message") or "").strip()
            if message:
                msg += "：" + message
            raise SkillhubError(502, 0, msg)
        return out

    async def category_list(self, user_key: str) -> list[dict[str, str]]:
        import time

        if self._categories is not None and time.monotonic() - self._categories_at < self.category_ttl:
            return list(self._categories)
        remote = await self.get_json("/api/v1/categories", None, user_key)
        items = remote.get("items") if isinstance(remote, dict) else []
        out: list[dict[str, str]] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            active = item.get("active")
            if active is False:
                continue
            raw_key = item.get("key")
            key = raw_key if isinstance(raw_key, str) else ""
            if key.strip() == "":
                continue
            raw_name = item.get("name")
            first = raw_name if isinstance(raw_name, str) and raw_name.strip() != "" else key
            out.append({"key": key, "name": first.strip()})
        self._categories = out
        self._categories_at = time.monotonic()
        return list(out)

    @staticmethod
    def _scope(namespace: str) -> dict[str, str]:
        return {"namespace": namespace} if namespace else {}

    @staticmethod
    def _skill_path(slug: str, suffix: str) -> str:
        return "/api/v1/skills/" + _go_path_escape(slug) + suffix

    async def detail(self, slug: str, namespace: str, user_key: str) -> dict[str, Any]:
        out = await self.get_json(self._skill_path(slug, ""), self._scope(namespace), user_key)
        return out if isinstance(out, dict) else {}

    async def versions(self, slug: str, namespace: str, user_key: str) -> list[dict[str, Any]]:
        out = await self.get_json(self._skill_path(slug, "/versions"), self._scope(namespace), user_key)
        values = out.get("versions") if isinstance(out, dict) else None
        return [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []

    async def files(
        self, slug: str, namespace: str, version: str, user_key: str
    ) -> list[dict[str, Any]]:
        query = self._scope(namespace)
        if version:
            query["version"] = version
        out = await self.get_json(self._skill_path(slug, "/files"), query, user_key)
        values = out.get("files") if isinstance(out, dict) else None
        return [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []

    async def file(
        self,
        slug: str,
        namespace: str,
        version: str,
        file_path: str,
        user_key: str,
        limit: int,
    ) -> bytes:
        query = self._scope(namespace)
        query["path"] = file_path
        if version:
            query["version"] = version
        return await self.get(self._skill_path(slug, "/file"), query, user_key, self.timeout, limit)

    async def evaluation(self, slug: str, namespace: str, user_key: str) -> dict[str, Any]:
        out = await self.get_json(self._skill_path(slug, "/evaluation"), self._scope(namespace), user_key)
        return out if isinstance(out, dict) else {}

    async def download(
        self,
        slug: str,
        namespace: str,
        version: str,
        user_key: str,
        limit: int,
    ) -> bytes:
        query = self._scope(namespace)
        query["slug"] = slug
        if version:
            query["version"] = version
        try:
            return await self.get("/api/v1/download", query, user_key, self.download_timeout, limit)
        except SkillhubError as err:
            if err.upstream == 413:
                raise SkillhubError(422, 413, "技能包超过平台 64MB 总量限额") from err
            raise


def new_skillhub_client(base_url: str, api_key: str) -> SkillhubClient:
    return SkillhubClient(base_url, api_key)


def new_skillhub_client_from_env() -> SkillhubClient:
    return new_skillhub_client(os.environ.get("SKILLHUB_BASE_URL", ""), os.environ.get("SKILLHUB_API_KEY", ""))


__all__ = [
    "SKILLHUB_API_KEY_HEADER",
    "SKILLHUB_DEFAULT_BASE_URL",
    "SKILLHUB_DOWNLOAD_TIMEOUT",
    "SKILLHUB_JSON_LIMIT",
    "SKILLHUB_MAX_REDIRECTS",
    "SKILLHUB_REQUEST_TIMEOUT",
    "SKILLHUB_RETRY_DELAY",
    "SKILLHUB_SITE_URL",
    "SKILLHUB_USER_HEADER",
    "SkillhubClient",
    "SkillhubError",
    "is_skillhub_not_found",
    "new_skillhub_client",
    "new_skillhub_client_from_env",
    "skillhub_status_error",
    "skillhub_user_key",
]