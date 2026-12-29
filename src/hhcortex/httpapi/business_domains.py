"""Business-domain administration and report HTTP handlers."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import re
import time as time_module
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import (
    business_domain_identity,
    maybe_ok,
    repo_call,
)
from .server import HandlerBase

BUSINESS_DOMAIN_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
BUSINESS_REPORT_CACHE_TTL = 10.0
BUSINESS_REPORT_CACHE_MAX_ENTRIES = 128

_RFC3339_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)


def _has_business_user(ids: list[int] | None, user_id: int) -> bool:
    return user_id > 0 and user_id in list(ids or [])


def _can_view(domain: Any, user_id: int, admin: bool) -> bool:
    return (
        admin
        or _has_business_user(getattr(domain, "manager_ids", None), user_id)
        or _has_business_user(getattr(domain, "viewer_ids", None), user_id)
    )


def parse_rfc3339_strict(raw: str) -> dt.datetime | None:
    match = _RFC3339_RE.match(raw or "")
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    microsecond = 0
    if fraction:
        microsecond = int((fraction + "000000")[:6])
    tzinfo: dt.tzinfo
    if zone == "Z":
        tzinfo = dt.UTC
    else:
        sign = 1 if zone[0] == "+" else -1
        offset_hours = int(zone[1:3])
        offset_minutes = int(zone[4:6])
        if offset_hours > 23 or offset_minutes > 59:
            return None
        tzinfo = dt.timezone(sign * dt.timedelta(hours=offset_hours, minutes=offset_minutes))
    try:
        value = dt.datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            microsecond,
            tzinfo=tzinfo,
        )
    except ValueError:
        return None
    return value.astimezone(dt.UTC).replace(tzinfo=None)


def _query_get(query: Any, key: str) -> str:
    if query is None:
        return ""
    value = query.get(key, "")
    return "" if value is None else str(value)


def _validate_time_zone(name: str) -> bool:
    if name == "" or name == "Local":
        return False
    try:
        import zoneinfo

        zoneinfo.ZoneInfo(name)
    except Exception:
        return False
    return True


def business_report_filter(query: Any) -> Any:
    """Parse business report query parameters into an AnalyticsFilter."""
    from hhcortex.domain.models import AnalyticsFilter

    grain = _query_get(query, "grain").strip()
    time_zone = _query_get(query, "timeZone").strip() or "UTC"
    if not _validate_time_zone(time_zone):
        raise ValueError("timeZone 须为有效的 IANA 时区")
    if grain == "":
        grain = "day"
    if grain not in ("day", "week", "month"):
        raise ValueError("grain 必须为 day、week 或 month")
    value = AnalyticsFilter(project_ids=[], grain=grain, time_zone=time_zone)
    for key, field_name in (("from", "from_"), ("to", "to")):
        raw = _query_get(query, key)
        if raw != "":
            parsed = parse_rfc3339_strict(raw)
            if parsed is None:
                raise ValueError("时间须使用 RFC3339 格式")
            setattr(value, field_name, parsed)
    if value.from_ is not None and value.to is not None and value.from_ > value.to:
        raise ValueError("开始时间不能晚于结束时间")
    return value


def _stamp_time(value: dt.datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    if value.year <= 1:
        return ""
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += "." + f"{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def business_report_cache_key(
    requested: str,
    filter_value: Any,
    projects: list[Any],
    domains: list[Any],
) -> str:
    ids = sorted(str(item) for item in (getattr(filter_value, "project_ids", None) or []))
    selected = set(ids)
    digest = hashlib.sha256()
    for domain in domains:
        active = "1" if bool(getattr(domain, "active", False)) else "0"
        text = (
            "d\x00"
            + str(getattr(domain, "id", "") or "")
            + "\x00"
            + str(getattr(domain, "name", "") or "")
            + "\x00"
            + active
            + "\x01"
        )
        digest.update(text.encode("utf-8"))
    for project in projects:
        project_id = str(getattr(project, "id", "") or "")
        if project_id in selected:
            text = (
                "p\x00"
                + project_id
                + "\x00"
                + str(getattr(project, "name", "") or "")
                + "\x00"
                + str(getattr(project, "business_domain_id", "") or "")
                + "\x01"
            )
            digest.update(text.encode("utf-8"))
    catalog = digest.hexdigest()
    parts = [
        requested,
        str(getattr(filter_value, "grain", "") or ""),
        str(getattr(filter_value, "time_zone", "") or ""),
        _stamp_time(getattr(filter_value, "from_", None)),
        _stamp_time(getattr(filter_value, "to", None)),
        ",".join(ids),
        catalog,
    ]
    return "\x00".join(parts)


@dataclasses.dataclass
class BusinessReportCacheEntry:
    at: float
    result: Any


class BusinessReportCall:
    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.result: Any = None
        self.err: BaseException | None = None


class BusinessReportCache:
    def __init__(self) -> None:
        self.entries: dict[str, BusinessReportCacheEntry] = {}
        self.inflight: dict[str, BusinessReportCall] = {}


def _is_duplicate_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in ("IntegrityError", "BusinessDomainConflictError"):
            return True
        orig = getattr(current, "orig", None)
        if orig is not None and orig is not current:
            current = orig if isinstance(orig, BaseException) else None
            continue
        current = current.__cause__ or current.__context__
    return False


class BusinessDomainsHandlers(HandlerBase):
    """businessDomainsHandlers: dictionary management and aggregate reports."""

    def __init__(self, server: Any, /, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        self.reports = BusinessReportCache()

    async def domains(self, request: Request) -> Response:
        user_id, admin = await business_domain_identity(self, request)
        if request.method == "GET":
            try:
                items = await repo_call(
                    self, "business_domains", ("business_domains", "BusinessDomains"), default=[]
                )
            except Exception as exc:
                return gh.respond(exc)
            out: list[dict[str, Any]] = []
            for domain in list(items or []):
                candidate: dict[str, Any] = {}
                candidate["canManage"] = admin or _has_business_user(
                    getattr(domain, "manager_ids", None), user_id
                )
                candidate["canView"] = _can_view(domain, user_id, admin)
                candidate["domain"] = domain
                out.append(candidate)
            payload: dict[str, Any] = {}
            payload["canAdmin"] = admin
            payload["items"] = out
            payload["userId"] = user_id
            return gh.json_response(payload, 200)

        from hhcortex.domain.models import BusinessDomain

        try:
            value = await gh.decode(request, BusinessDomain)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        value.id = (value.id or "").strip()
        value.name = (value.name or "").strip()
        value.description = (value.description or "").strip()
        if (
            BUSINESS_DOMAIN_ID_PATTERN.match(value.id) is None
            or value.id in ("all", "unclassified")
            or value.name == ""
            or len(value.name) > 100
            or len(value.description) > 2000
        ):
            return gh.json_response(
                {
                    "error": "标识须为 1–64 位字母、数字、下划线或短横线；名称须为 1–100 字，说明不超过 2000 字"
                },
                400,
            )
        old: Any = None
        exists = False
        try:
            old = await repo_call(
                self, "business_domains", ("business_domain", "BusinessDomain"), value.id, default=None
            )
            exists = old is not None
        except Exception as exc:
            if type(exc).__name__ == "BusinessDomainNotFoundError":
                exists = False
            else:
                return gh.respond(exc)
        create_only = gh.query(request, "createOnly", "") == "true"
        if create_only and exists:
            return gh.json_response({"error": "业务域标识已存在"}, 409)
        if not admin:
            if not exists or not _has_business_user(
                getattr(old, "manager_ids", None), user_id
            ):
                return gh.json_response(
                    {"error": "只有平台管理员或本业务域管理员可以维护业务域"}, 403
                )
            old_active = bool(getattr(old, "active", False))
            old_managers = list(getattr(old, "manager_ids", None) or [])
            if bool(value.active) != old_active or list(value.manager_ids or []) != old_managers:
                return gh.json_response(
                    {"error": "只有平台管理员可以调整业务域状态和管理员"}, 403
                )
        seen: set[int] = set()
        for ids in (value.manager_ids or [], value.viewer_ids or []):
            for uid in ids:
                if uid <= 0 or uid in seen:
                    return gh.json_response(
                        {"error": "管理员和查看者必须为不重复的有效用户"}, 400
                    )
                user_value = await repo_call(
                    self, "users", ("user", "User"), uid, default=None
                )
                user_obj, found = await maybe_ok(user_value)
                if not found or user_obj is None:
                    return gh.json_response({"error": "授权用户不存在"}, 400)
                seen.add(uid)
        expected = None
        if exists and not create_only and old is not None:
            expected = getattr(old, "updated_at", None)
        try:
            await repo_call(
                self,
                "business_domains",
                ("put_business_domain", "PutBusinessDomain"),
                value,
                expected,
                default=None,
            )
        except Exception as exc:
            if type(exc).__name__ == "BusinessDomainConflictError":
                return gh.json_response({"error": str(exc)}, 409)
            if _is_duplicate_error(exc):
                return gh.json_response({"error": "业务域名称已存在"}, 409)
            return gh.respond(exc)
        try:
            saved = await repo_call(
                self, "business_domains", ("business_domain", "BusinessDomain"), value.id, default=None
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(saved, 200)

    async def report(self, request: Request) -> Response:
        user_id, admin = await business_domain_identity(self, request)
        try:
            domains = await repo_call(
                self, "business_domains", ("business_domains", "BusinessDomains"), default=[]
            )
        except Exception as exc:
            return gh.respond(exc)
        domains = list(domains or [])
        requested = gh.query(request, "businessDomainId", "").strip()
        if requested == "":
            requested = "all"
        visible: dict[str, bool] = {}
        for domain in domains:
            domain_id = str(getattr(domain, "id", "") or "")
            if _can_view(domain, user_id, admin):
                visible[domain_id] = True
        if requested not in ("all", "unclassified"):
            found = any(str(getattr(domain, "id", "")) == requested for domain in domains)
            if not found:
                return gh.json_response({"error": "业务域不存在"}, 404)
            if not visible.get(requested, False):
                return gh.json_response({"error": "未授权查看该业务域汇总"}, 403)
        try:
            filter_value = business_report_filter(request.query_params)
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 400)
        projects = await repo_call(
            self, "projects", ("projects", "Projects"), default=[]
        )
        projects = list(projects or [])
        selected_ids: list[str] = []
        for project in projects:
            domain_id = str(getattr(project, "business_domain_id", "") or "")
            selected = (
                requested == "all"
                or requested == domain_id
                or (requested == "unclassified" and domain_id == "")
            )
            allowed = (
                admin
                or visible.get(domain_id, False)
                or (
                    domain_id == ""
                    and user_id > 0
                    and int(getattr(project, "owner_id", 0) or 0) == user_id
                )
            )
            if selected and allowed:
                selected_ids.append(str(getattr(project, "id", "") or ""))
        filter_value.project_ids = selected_ids
        key = business_report_cache_key(requested, filter_value, projects, domains)

        async def build() -> Any:
            return await repo_call(
                self,
                "analytics",
                ("business_domain_report", "BusinessDomainReport"),
                filter_value,
                projects,
                domains,
                default=None,
            )

        try:
            result = await self.cached_business_report(key, build)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(result, 200)

    async def cached_business_report(self, key: str, build: Any) -> Any:
        cache = self.reports
        now = time_module.monotonic()
        entry = cache.entries.get(key)
        if entry is not None:
            if now - entry.at < BUSINESS_REPORT_CACHE_TTL:
                return entry.result
            cache.entries.pop(key, None)
        call = cache.inflight.get(key)
        if call is not None:
            await call.event.wait()
            if call.err is not None:
                raise call.err
            return call.result
        call = BusinessReportCall()
        cache.inflight[key] = call
        result: Any = None
        err: BaseException | None = None
        try:
            result = await gh.await_maybe(build())
        except Exception as exc:
            err = exc
        except BaseException:
            call.err = RuntimeError("业务域报表计算失败")
            cache.inflight.pop(key, None)
            call.event.set()
            raise
        else:
            call.result = result
            call.err = None
        finally:
            if err is not None:
                call.err = err
        if err is None:
            now2 = time_module.monotonic()
            cache.entries[key] = BusinessReportCacheEntry(at=now2, result=result)
            if len(cache.entries) > BUSINESS_REPORT_CACHE_MAX_ENTRIES:
                for entry_key, item in list(cache.entries.items()):
                    if now2 - item.at >= BUSINESS_REPORT_CACHE_TTL:
                        cache.entries.pop(entry_key, None)
        cache.inflight.pop(key, None)
        call.event.set()
        if err is not None:
            raise err
        return result


def business_domains_handlers(server: Any) -> BusinessDomainsHandlers:
    handlers = getattr(server, "handlers", None)
    existing = None
    if isinstance(handlers, dict):
        existing = handlers.get("businessDomains")
    if existing is None:
        existing = getattr(server, "businessDomains", None)
    if not isinstance(existing, BusinessDomainsHandlers):
        existing = BusinessDomainsHandlers(server)
    if isinstance(handlers, dict):
        handlers["businessDomains"] = existing
    try:
        server.businessDomains = existing
    except Exception:
        pass
    return existing


def register_routes(server: Any) -> None:
    handler = business_domains_handlers(server)
    server.get("/api/business-domains", handler.domains)
    server.put("/api/business-domains", handler.domains)
    server.get("/api/business-domain-report", handler.report)


__all__ = [
    "BUSINESS_DOMAIN_ID_PATTERN",
    "BUSINESS_REPORT_CACHE_MAX_ENTRIES",
    "BUSINESS_REPORT_CACHE_TTL",
    "BusinessDomainsHandlers",
    "BusinessReportCache",
    "BusinessReportCacheEntry",
    "business_domains_handlers",
    "business_report_cache_key",
    "business_report_filter",
    "parse_rfc3339_strict",
    "register_routes",
]