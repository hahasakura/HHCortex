"""Workflow-usage insight ingestion and source management."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .auth_tokens import new_api_token, random_id, token_prefix
from .business_permissions import now_utc, repo_call, server_of
from .server import HandlerBase

INSIGHT_INGEST_PATH = "/api/insights/v1/ingest"
INSIGHT_BODY_LIMIT = 1 << 20

_PERCENT_INVALID = re.compile(r"%(?![0-9A-Fa-f]{2})")

_SOURCE_FIELDS = {"projectId", "name", "userMappings", "expiresInDays"}
_EXECUTION_FIELDS = {
    "id",
    "type",
    "externalExecutionId",
    "workflow",
    "externalUserId",
    "url",
    "startedAt",
    "finishedAt",
    "executionDurationMs",
    "status",
    "usage",
}
_WORKFLOW_FIELDS = {"id", "name"}
_USAGE_FIELDS = {
    "provider",
    "model",
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "reasoningTokens",
    "costUsd",
    "costStatus",
}


def insight_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _InsightJSONError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _reject_constant(value: str) -> Any:
    raise _InsightJSONError(f"invalid character {value[0]!r} looking for beginning of value")


def _canonicalize_fields(
    value: Any, allowed: set[str], *, nested: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _InsightJSONError(
            f"json: cannot unmarshal {type(value).__name__} into Go value of type object"
        )
    folded = {name.casefold(): name for name in allowed}
    out: dict[str, Any] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key)
        if key in allowed:
            canonical = key
        elif key.casefold() in folded:
            canonical = folded[key.casefold()]
        else:
            raise _InsightJSONError(f'json: unknown field "{key}"')
        if nested and canonical in nested:
            rule = nested[canonical]
            if raw_value is None:
                out[canonical] = None
            elif rule == "workflow":
                out[canonical] = _canonicalize_fields(raw_value, _WORKFLOW_FIELDS)
            elif rule == "usage":
                if not isinstance(raw_value, list):
                    raise _InsightJSONError("json: cannot unmarshal non-array into Go value of type []usage")
                out[canonical] = [
                    _canonicalize_fields(item, _USAGE_FIELDS) if item is not None else None
                    for item in raw_value
                ]
        else:
            out[canonical] = raw_value
    return out


def _reject_unknown_fields(
    value: Any,
    allowed: set[str],
    *,
    nested: dict[str, Any] | None = None,
) -> None:
    """Validate/schema-normalize an already-decoded JSON object (preserves order)."""
    if not isinstance(value, dict):
        raise _InsightJSONError("json: cannot unmarshal non-object into Go value of type object")
    folded = {name.casefold(): name for name in allowed}
    for raw_key, raw_value in value.items():
        key = str(raw_key)
        if key in allowed:
            canonical = key
        elif key.casefold() in folded:
            canonical = folded[key.casefold()]
        else:
            raise _InsightJSONError(f'json: unknown field "{key}"')
        if nested and canonical in nested and raw_value is not None:
            rule = nested[canonical]
            if rule == "workflow":
                _reject_unknown_fields(raw_value, _WORKFLOW_FIELDS)
            elif rule == "usage":
                if not isinstance(raw_value, list):
                    raise _InsightJSONError(
                        "json: cannot unmarshal non-array into Go value of type []InsightUsage"
                    )
                for item in raw_value:
                    if item is not None:
                        _reject_unknown_fields(item, _USAGE_FIELDS)


def _decode_json_with_fields(
    raw: bytes, allowed: set[str], nested: dict[str, Any] | None = None
) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _InsightJSONError(str(exc)) from None
    stripped = text.lstrip(" \t\r\n")
    if stripped == "":
        raise _InsightJSONError("EOF")
    decoder = json.JSONDecoder(parse_constant=_reject_constant)
    try:
        value, end = decoder.raw_decode(stripped)
    except _InsightJSONError:
        raise
    except Exception as exc:
        raise _InsightJSONError(str(exc)) from None
    if stripped[end:].strip() != "":
        raise _InsightJSONError("仅允许一个 JSON 对象")
    if not isinstance(value, dict):
        raise _InsightJSONError("json: cannot unmarshal non-object into Go value of type object")
    _reject_unknown_fields(value, allowed, nested=nested)
    return _canonicalize_fields(value, allowed, nested=nested)


async def _read_insight_body(request: Request) -> bytes:
    try:
        raw = await gh._read_body_limited(request, INSIGHT_BODY_LIMIT + 1)
    except gh.HTTPError as exc:
        if exc.message == gh.BODY_TOO_LARGE_MESSAGE:
            raise gh.HTTPError(413, "请求不能超过 1 MiB") from None
        raise
    if len(raw) > INSIGHT_BODY_LIMIT:
        raise gh.HTTPError(413, "请求不能超过 1 MiB")
    return raw


async def decode_insight_json(request: Request) -> dict[str, Any]:
    raw = await _read_insight_body(request)
    try:
        return _decode_json_with_fields(raw, _SOURCE_FIELDS)
    except _InsightJSONError as exc:
        raise gh.HTTPError(400, "无效的上报 JSON: " + exc.message) from None


def _decode_string(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _InsightJSONError(
            f"json: cannot unmarshal {type(value).__name__} into Go struct field of type string"
        )
    return value


def _decode_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise _InsightJSONError(
            "json: cannot unmarshal non-integer into Go struct field of type int64"
        )
    return value


def _decode_int_map(value: Any) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _InsightJSONError("json: cannot unmarshal non-object into Go struct field of type map[string]int64")
    out: dict[str, int] = {}
    for key, item in value.items():
        out[str(key)] = _decode_int(item)
    return out


def _byte_len(value: str) -> int:
    return len(value.encode("utf-8"))


def _validate_url(raw: str) -> bool:
    if _byte_len(raw) > 2048:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    if _PERCENT_INVALID.search(raw):
        return False
    colon = raw.find(":")
    if colon <= 0:
        return False
    if raw[:colon] not in ("http", "https"):
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False
    if parts.netloc == "":
        return False
    try:
        _ = parts.port
    except ValueError:
        return False
    return True


def validate_insight_usage_amounts(usage: Any) -> str:
    counts = (
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
        int(getattr(usage, "cache_read_tokens", 0) or 0),
        int(getattr(usage, "cache_write_tokens", 0) or 0),
        int(getattr(usage, "reasoning_tokens", 0) or 0),
    )
    for count in counts:
        if count < 0 or count > 10**12:
            return "Token 数须在 0–10^12 之间"
    input_tokens, output_tokens, cache_read, cache_write, reasoning = counts
    if cache_read + cache_write > input_tokens or reasoning > output_tokens:
        return "缓存 Token 必须包含在输入中，推理 Token 必须包含在输出中"
    cost_status = str(getattr(usage, "cost_status", "") or "")
    cost_usd = getattr(usage, "cost_usd", None)
    if cost_status == "unknown":
        if cost_usd is not None:
            return "未知成本必须为 null"
    elif cost_status in ("reported", "estimated"):
        if cost_usd is None:
            return "已知成本须为 0–10^9 USD"
        try:
            numeric = float(cost_usd)
        except (TypeError, ValueError):
            return "已知成本须为 0–10^9 USD"
        if not math.isfinite(numeric) or numeric < 0 or numeric > 1e9:
            return "已知成本须为 0–10^9 USD"
    else:
        return "costStatus 必须为 reported、estimated 或 unknown"
    return ""


def validate_insight_execution(value: Any, now: dt.datetime) -> str:
    if str(getattr(value, "type", "") or "") != "workflow_execution":
        return "type 必须为 workflow_execution"
    workflow = getattr(value, "workflow", None)
    required = (
        str(getattr(value, "id", "") or ""),
        str(getattr(value, "external_execution_id", "") or ""),
        str(getattr(workflow, "id", "") or "") if workflow is not None else "",
        str(getattr(workflow, "name", "") or "") if workflow is not None else "",
    )
    for item in required:
        if item.strip() == "" or _byte_len(item) > 256:
            return "记录 ID、执行 ID、工作流 ID 与名称必填且不超过 256 字节"
    external_user_id = str(getattr(value, "external_user_id", "") or "")
    if _byte_len(external_user_id) > 128:
        return "externalUserId 不能超过 128 字节"
    if str(getattr(value, "status", "") or "") not in ("succeeded", "failed", "cancelled"):
        return "只接受 succeeded、failed、cancelled 终态执行汇总"
    started_at = getattr(value, "started_at", None)
    finished_at = getattr(value, "finished_at", None)
    invalid_times = (
        started_at is None
        or started_at.year < 2000
        or finished_at is None
        or finished_at < started_at
        or finished_at > now + dt.timedelta(minutes=5)
    )
    if invalid_times:
        return "开始/结束时间无效，结束时间不能早于开始或晚于当前时间 5 分钟"
    if started_at is None or finished_at is None:
        return "开始/结束时间无效，结束时间不能早于开始或晚于当前时间 5 分钟"
    value.started_at = started_at.replace(microsecond=(started_at.microsecond // 1000) * 1000)
    value.finished_at = finished_at.replace(microsecond=(finished_at.microsecond // 1000) * 1000)
    duration = getattr(value, "execution_duration_ms", None)
    if duration is not None and (int(duration) < 0 or int(duration) > 315360000000):
        return "executionDurationMs 超出范围"
    url = str(getattr(value, "url", "") or "")
    if url != "" and not _validate_url(url):
        return "url 必须为无凭据的 HTTP(S) 地址"
    usage = list(getattr(value, "usage", None) or [])
    if len(usage) == 0 or len(usage) > 64:
        return "usage 须包含 1–64 项模型用量"
    seen: set[str] = set()
    for entry in usage:
        provider = str(getattr(entry, "provider", "") or "")
        model = str(getattr(entry, "model", "") or "")
        if (
            provider.strip() == ""
            or model.strip() == ""
            or _byte_len(provider) > 128
            or _byte_len(model) > 128
        ):
            return "每项 usage 须提供 provider 和 model（不超过 128 字节）"
        key = provider + "\x00" + model
        if key in seen:
            return "同一 provider/model 请合并为一项"
        seen.add(key)
        reason = validate_insight_usage_amounts(entry)
        if reason != "":
            return reason
    return ""


class InsightsHandlers(HandlerBase):
    """insightsHandlers: scoped ingestion credentials and execution endpoint."""

    async def _manage_project(self, request: Request, project_id: str) -> Response | None:
        server = server_of(self)
        user = await ac.request_user(request, True, server)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        try:
            project = await repo_call(
                self, "projects", ("project", "Project"), project_id, default=None
            )
        except Exception as exc:
            return gh.respond(exc)
        if project is None:
            return gh.json_response({"error": "项目不存在"}, 404)
        uid = int(getattr(user, "id", 0) or 0)
        if bool(await ac.is_platform_admin(request, server)):
            return None
        if uid > 0 and int(getattr(project, "owner_id", 0) or 0) == uid:
            return None
        for member in getattr(project, "members", None) or []:
            if (
                int(getattr(member, "user_id", 0) or 0) == uid
                and str(getattr(member, "role", "") or "") == "maintainer"
            ):
                return None
        return gh.json_response(
            {"error": "只有项目负责人、维护者或平台管理员可以管理上报数据源"}, 403
        )

    async def sources(self, request: Request) -> Response:
        if request.method == "GET":
            project_id = gh.query(request, "projectId", "")
            denied = await self._manage_project(request, project_id)
            if denied is not None:
                return denied
            try:
                items = await repo_call(
                    self,
                    "insights",
                    ("insight_sources", "InsightSources"),
                    project_id,
                    default=[],
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(list(items or []), 200)

        try:
            raw_body = await _read_insight_body(request)
            try:
                data = _decode_json_with_fields(raw_body, _SOURCE_FIELDS)
                project_id = _decode_string(data.get("projectId"))
                name = _decode_string(data.get("name"))
                user_mappings = _decode_int_map(data.get("userMappings"))
                expires_in_days = _decode_int(data.get("expiresInDays"))
            except _InsightJSONError as exc:
                raise gh.HTTPError(400, "无效的上报 JSON: " + exc.message) from None
        except gh.HTTPError as exc:
            return gh.respond(exc)
        denied = await self._manage_project(request, project_id)
        if denied is not None:
            return denied
        name = name.strip()
        if name == "" or _byte_len(name) > 256 or len(user_mappings) > 500:
            return gh.json_response(
                {"error": "名称须为 1–256 字节，用户映射最多 500 项"}, 400
            )
        project = await repo_call(
            self, "projects", ("project", "Project"), project_id, default=None
        )
        for external_id, uid in user_mappings.items():
            member = (
                uid > 0
                and project is not None
                and int(getattr(project, "owner_id", 0) or 0) == uid
            )
            if project is not None:
                for item in getattr(project, "members", None) or []:
                    if int(getattr(item, "user_id", 0) or 0) == uid:
                        member = True
            exists = False
            try:
                found_user = await repo_call(
                    self, "users", ("user", "User"), uid, default=None
                )
                exists = found_user is not None
            except Exception:
                exists = False
            if (
                external_id.strip() == ""
                or _byte_len(external_id) > 128
                or not exists
                or not member
            ):
                return gh.json_response(
                    {"error": "外部用户须映射到本项目的现有成员或负责人"}, 400
                )
        days = expires_in_days
        if days == 0:
            days = 90
        if days < 1 or days > 365:
            return gh.json_response({"error": "有效期须为 1–365 天"}, 400)
        try:
            token = new_api_token()
        except Exception as exc:
            return gh.respond(exc)
        token = "afi_" + token.removeprefix("afp_")
        now = now_utc()
        from hhcortex.domain.models import InsightSource

        source = InsightSource(
            id="src-" + random_id(),
            project_id=project_id,
            name=name,
            user_mappings=user_mappings,
            token_prefix=token_prefix(token),
            created_at=now,
            expires_at=now + dt.timedelta(days=days),
        )
        try:
            await repo_call(
                self,
                "insights",
                ("create_insight_source", "CreateInsightSource"),
                source,
                insight_token_hash(token),
                default=None,
            )
        except Exception as exc:
            return gh.respond(exc)
        payload: dict[str, Any] = {}
        payload["source"] = source
        payload["token"] = token
        return gh.json_response(payload, 201, {"Cache-Control": "no-store"})

    async def revokeSource(self, request: Request) -> Response:
        source_id = str(request.path_params.get("id", "") or "")
        try:
            source = await repo_call(
                self, "insights", ("insight_source", "InsightSource"), source_id, default=None
            )
        except Exception as exc:
            if type(exc).__name__ in ("LookupError",) or "NotFound" in type(exc).__name__:
                return gh.json_response({"error": "数据源不存在"}, 404)
            return gh.respond(exc)
        if source is None:
            return gh.json_response({"error": "数据源不存在"}, 404)
        denied = await self._manage_project(
            request, str(getattr(source, "project_id", "") or "")
        )
        if denied is not None:
            return denied
        try:
            await repo_call(
                self,
                "insights",
                ("revoke_insight_source", "RevokeInsightSource"),
                str(getattr(source, "id", "") or ""),
                now_utc(),
                default=None,
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response({"ok": True}, 200)

    async def ingest(self, request: Request) -> Response:
        token, ok = ac.bearer_token(request)
        if not ok:
            return gh.json_response({"error": "需要数据源 Bearer Token"}, 401)
        try:
            source = await repo_call(
                self,
                "insights",
                ("active_insight_source", "ActiveInsightSource"),
                insight_token_hash(token),
                now_utc(),
                default=None,
            )
        except Exception as exc:
            if isinstance(exc, LookupError) or type(exc).__name__ == "LookupError":
                return gh.json_response({"error": "数据源凭据无效、已过期或撤销"}, 401)
            return gh.respond(exc)
        if source is None:
            return gh.json_response({"error": "数据源凭据无效、已过期或撤销"}, 401)
        project = await repo_call(
            self,
            "projects",
            ("project", "Project"),
            str(getattr(source, "project_id", "") or ""),
            default=None,
        )
        if project is None:
            return gh.json_response({"error": "数据源项目不存在"}, 403)
        from hhcortex.domain.models import InsightExecution

        try:
            raw_body = await _read_insight_body(request)
            try:
                data = _decode_json_with_fields(
                    raw_body,
                    _EXECUTION_FIELDS,
                    nested={"workflow": "workflow", "usage": "usage"},
                )
                value = InsightExecution.from_wire(data)
            except _InsightJSONError as exc:
                raise gh.HTTPError(400, "无效的上报 JSON: " + exc.message) from None
            except Exception as exc:
                raise gh.HTTPError(400, "无效的上报 JSON: " + str(exc)) from None
        except gh.HTTPError as exc:
            return gh.respond(exc)
        reason = validate_insight_execution(value, now_utc())
        if reason != "":
            return gh.json_response({"error": reason}, 400)
        external_user_id = str(getattr(value, "external_user_id", "") or "")
        if external_user_id != "" and int(
            (getattr(source, "user_mappings", None) or {}).get(external_user_id, 0) or 0
        ) <= 0:
            return gh.json_response(
                {"error": "externalUserId 未配置用户映射；无责任人时请省略"}, 400
            )
        try:
            duplicate = await repo_call(
                self,
                "insights",
                ("ingest_insight_execution", "IngestInsightExecution"),
                source,
                value,
                default=False,
            )
        except Exception as exc:
            name = type(exc).__name__
            if name == "InsightConflictError" or any(
                type(item).__name__ == "InsightConflictError"
                for item in _exception_chain(exc)
            ):
                return gh.json_response({"error": str(exc)}, 409)
            if isinstance(exc, LookupError) or "NotFound" in name:
                return gh.json_response({"error": "数据源凭据已失效"}, 401)
            return gh.respond(exc)
        status = "accepted"
        code = 201
        if duplicate:
            status = "duplicate"
            code = 200
        payload: dict[str, Any] = {}
        payload["id"] = str(getattr(value, "id", "") or "")
        payload["sourceId"] = str(getattr(source, "id", "") or "")
        payload["status"] = status
        return gh.json_response(payload, code)


def _exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def insights_handlers(server: Any) -> InsightsHandlers:
    handlers = getattr(server, "handlers", None)
    existing = handlers.get("insights") if isinstance(handlers, dict) else None
    if existing is None:
        existing = getattr(server, "insights", None)
    if not isinstance(existing, InsightsHandlers):
        existing = InsightsHandlers(server)
    if isinstance(handlers, dict):
        handlers["insights"] = existing
    try:
        server.insights = existing
    except Exception:
        pass
    return existing


def register_routes(server: Any) -> None:
    handler = insights_handlers(server)
    server.post(INSIGHT_INGEST_PATH, handler.ingest)
    server.get("/api/insights/v1/sources", handler.sources)
    server.post("/api/insights/v1/sources", handler.sources)
    server.delete("/api/insights/v1/sources/:id", handler.revokeSource)


__all__ = [
    "INSIGHT_BODY_LIMIT",
    "INSIGHT_INGEST_PATH",
    "InsightsHandlers",
    "decode_insight_json",
    "insight_token_hash",
    "insights_handlers",
    "register_routes",
    "validate_insight_execution",
    "validate_insight_usage_amounts",
]