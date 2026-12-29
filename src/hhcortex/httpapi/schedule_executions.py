"""Schedule job execution history endpoints."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .shared_schedules import _store_of, existing_session_ids


def _attr(value: Any, *names: str, default: Any = "") -> Any:
    if value is None:
        return default
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _repo_call_sync_or_async(repo: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if repo is None:
        return default
    for name in names:
        method = getattr(repo, name, None)
        if callable(method):
            return method(*args)
    return default


def _go_int(raw: str) -> int:
    try:
        return int((raw or "").strip())
    except ValueError:
        return 0


def _rfc3339_nano(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    value = value.astimezone(dt.UTC)
    if value.microsecond:
        text = value.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".")
        return text + "Z"
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:\d{2})$"
)


def parse_rfc3339_nano(raw: str) -> dt.datetime | None:
    text = (raw or "").strip()
    match = _RFC3339_RE.match(text)
    if match is None:
        return None
    date_part, time_part, fraction, zone = match.groups()
    micro = ((fraction or "") + "000000")[:6]
    zone_part = "+00:00" if zone in ("Z", "z") else zone
    try:
        return dt.datetime.fromisoformat(f"{date_part}T{time_part}.{micro}{zone_part}")
    except ValueError:
        return None


def _wire_execution(execution: Any) -> dict[str, Any]:
    wire_fn = getattr(execution, "to_wire", None)
    if callable(wire_fn):
        payload = dict(wire_fn())
    elif isinstance(execution, dict):
        payload = dict(execution)
    else:
        payload = dict(vars(execution))
    payload.pop("sessionGone", None)
    return payload


class ScheduleExecutionsMixin:
    """Execution history handlers attached to ScheduleHandlers."""

    async def _visible_jobs_for_request(self, request: Request, server: Any) -> list[Any]:
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        jobs = await gh.await_maybe(
            _repo_call_sync_or_async(catalog, ("schedule_jobs",), default=[])
        )
        return await self.visible_schedule_jobs(request, server, list(jobs or []))

    async def schedule_execution_views(
        self, server: Any, items: list[Any]
    ) -> list[dict[str, Any]]:
        store = _store_of(self, server)
        session_ids: list[str] = []
        for execution in items:
            session_id = str(getattr(execution, "session_id", "") or "")
            if session_id != "" and str(getattr(execution, "status", "") or "") != "running":
                session_ids.append(session_id)
        exists: dict[str, bool] = {}
        if session_ids:
            exists = await existing_session_ids(store, session_ids)
        out: list[dict[str, Any]] = []
        for execution in items:
            payload = _wire_execution(execution)
            session_id = str(getattr(execution, "session_id", "") or "")
            if (
                session_id in exists
                and str(getattr(execution, "status", "") or "") != "running"
                and not exists[session_id]
            ):
                payload["sessionGone"] = True
            out.append(payload)
        return out

    async def schedule_job_executions(self, request: Request, server: Any) -> Response:
        project_id = gh.query(request, "projectId").strip()
        job_id = gh.query(request, "jobId").strip()
        ids: list[str] = []
        for job in await self._visible_jobs_for_request(request, server):
            if project_id != "" and str(getattr(job, "project_id", "") or "") != project_id:
                continue
            if job_id != "" and str(getattr(job, "id", "") or "") != job_id:
                continue
            ids.append(str(getattr(job, "id", "") or ""))
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        if job_id != "" and not ids:
            existing_job = await gh.await_maybe(
                _repo_call_sync_or_async(catalog, ("schedule_job",), job_id, default=None)
            )
            if existing_job is not None:
                return gh.json_response(
                    {"error": "没有该项目的定时任务访问权限"}, 403
                )
        try:
            from hhcortex.repo.schedule_jobs import ScheduleJobExecutionQuery
        except Exception:
            ScheduleJobExecutionQuery = None  # type: ignore[assignment,misc]
        query = (
            ScheduleJobExecutionQuery(
                job_ids=ids,
                status=gh.query(request, "status").strip(),
                trace_id=gh.query(request, "traceId").strip(),
                limit=_go_int(gh.query(request, "limit")),
            )
            if ScheduleJobExecutionQuery is not None
            else None
        )
        try:
            items = await gh.await_maybe(
                catalog.schedule_job_executions(query)
            )
        except Exception:
            items = []
        return gh.json_response(
            await self.schedule_execution_views(server, list(items or []))
        )

    async def schedule_job_execution_dashboard(
        self, request: Request, server: Any
    ) -> Response:
        project_id = gh.query(request, "projectId").strip()
        if project_id == "":
            return gh.json_response({"error": "请指定项目"}, 400)
        raw_since = gh.query(request, "since").strip()
        since: dt.datetime | None = None
        if raw_since != "":
            since = parse_rfc3339_nano(raw_since)
            if since is None:
                return gh.json_response({"error": "since 需要 RFC 3339 时间"}, 400)
        job_id = gh.query(request, "jobId").strip()
        project: list[str] = []
        scoped: list[str] = []
        for job in await self._visible_jobs_for_request(request, server):
            if str(getattr(job, "project_id", "") or "") != project_id:
                continue
            job_key = str(getattr(job, "id", "") or "")
            project.append(job_key)
            if job_id == "" or job_key == job_id:
                scoped.append(job_key)
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        if job_id != "" and not scoped:
            existing_job = await gh.await_maybe(
                _repo_call_sync_or_async(catalog, ("schedule_job",), job_id, default=None)
            )
            if existing_job is not None and not await self.schedule_job_allowed(
                request, server, existing_job, False
            ):
                return gh.json_response(
                    {"error": "没有该项目的定时任务访问权限"}, 403
                )
        offset = _go_int(gh.query(request, "offset"))
        limit = _go_int(gh.query(request, "limit"))
        try:
            from hhcortex.repo.schedule_jobs import ScheduleJobExecutionPageQuery
        except Exception:
            ScheduleJobExecutionPageQuery = None  # type: ignore[assignment,misc]
        page_query = (
            ScheduleJobExecutionPageQuery(
                job_ids=scoped,
                status=gh.query(request, "status").strip(),
                since=since,
                search=gh.query(request, "q"),
                offset=offset,
                limit=limit,
            )
            if ScheduleJobExecutionPageQuery is not None
            else None
        )
        try:
            items, total = await gh.await_maybe(
                catalog.schedule_job_execution_page(page_query)
            )
        except Exception:
            items, total = [], 0
        now = dt.datetime.now(dt.UTC)
        try:
            current, previous = await gh.await_maybe(
                catalog.schedule_job_execution_overview(scoped, now)
            )
        except Exception:
            from hhcortex.domain.models import ScheduleExecutionWindow

            current, previous = ScheduleExecutionWindow(), ScheduleExecutionWindow()
        recent_failed = int(getattr(current, "failed", 0) or 0)
        if job_id != "":
            try:
                whole, _previous_whole = await gh.await_maybe(
                    catalog.schedule_job_execution_overview(project, now)
                )
                recent_failed = int(getattr(whole, "failed", 0) or 0)
            except Exception:
                pass
        try:
            records = int(
                await gh.await_maybe(catalog.count_schedule_job_executions(project)) or 0
            )
        except Exception:
            records = 0
        since_value = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(
            hours=167
        )
        current_wire = (
            current.to_wire() if hasattr(current, "to_wire") else dict(current)
        )
        previous_wire = (
            previous.to_wire() if hasattr(previous, "to_wire") else dict(previous)
        )
        payload = {
            "items": await self.schedule_execution_views(server, list(items or [])),
            "total": int(total or 0),
            "overview": {
                "current": current_wire,
                "previous": previous_wire,
                "since": _rfc3339_nano(since_value),
            },
            "records": records,
            "recentFailed": recent_failed,
        }
        return gh.json_response(payload)


__all__ = [
    "ScheduleExecutionsMixin",
    "parse_rfc3339_nano",
]