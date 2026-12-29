"""Activity statistics helpers."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy import text

from hhcortex.domain import models
from hhcortex.domain.analytics import matches_personal_session
from hhcortex.domain.run import run_historical_group, run_is_workspace

from ._db import payload_value
from ._rows import row_get, row_int, row_str, row_time
from .analytics_common import (
    analytics_activity_in_window,
    analytics_is_requirement_issue,
    analytics_issue_matches_source,
    analytics_matches_project,
    analytics_run_matches_user,
    analytics_trend_bucket,
    analytics_week_hour_location,
    is_zero,
    to_utc_aware,
    utc_naive,
)

SESSION_METADATA_SQL = (
    "id, user_id, project_id, title, model, source, task_id, created_at, updated_at, "
    "json_remove(payload, '$.messages') AS payload"
)
SESSION_FULL_SQL = (
    "id, user_id, project_id, title, model, source, task_id, payload, "
    "created_at, updated_at"
)

_ACTIVITY_FIELDS = (
    "sessions",
    "collaborative_sessions",
    "requirements",
    "sop_runs",
    "session_usage",
    "collaborative_usage",
)

no_analytics_usage_projection = False


def _parse_time(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return utc_naive(value)
    raw = str(value).strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = raw[1:-1]
    if raw == "" or raw == "0001-01-01T00:00:00Z":
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return utc_naive(parsed)


def _as_mapping(row: Any) -> Mapping[str, Any]:
    return row._mapping if hasattr(row, "_mapping") else row


def accumulate_session_usage(
    out: models.AnalyticsSessionUsage,
    usage: models.TokenUsage | None,
    undated: bool,
) -> None:
    if undated:
        out.undated_replies += 1
    if usage is None:
        out.missing_replies += 1
        return
    out.reported_replies += 1
    total = usage.total_tokens
    if total == 0:
        total = usage.input_tokens + usage.output_tokens
    out.tokens += total
    out.input_tokens += usage.input_tokens
    out.output_tokens += usage.output_tokens
    out.cache_read_tokens += usage.cache_read_tokens
    out.cache_write_tokens += usage.cache_write_tokens


class _PointActivity:
    """Adapter exposing an :class:`AnalyticsActivityPoint` as an activity."""

    def __init__(self, point: models.AnalyticsActivityPoint) -> None:
        object.__setattr__(self, "_point", point)

    def __getattr__(self, name: str) -> Any:
        if name in _ACTIVITY_FIELDS:
            return getattr(object.__getattribute__(self, "_point"), name)
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _ACTIVITY_FIELDS:
            setattr(object.__getattribute__(self, "_point"), name, value)
            return
        raise AttributeError(name)


def _decode_metadata_session(raw: Any) -> models.AssistantSession:
    data = payload_value(raw) if raw is not None else {}
    if not isinstance(data, dict):
        data = {}
    return models.AssistantSession.from_wire(data)


def _decode_full_session(row: Any) -> models.AssistantSession:
    mapping = _as_mapping(row)
    raw = row_get(mapping, "payload")
    data = payload_value(raw) if raw is not None else {}
    if not isinstance(data, dict):
        data = {}
    item = models.AssistantSession.from_wire(data)
    raw_obs = data.get("projectCredentialObservations")
    if isinstance(raw_obs, dict):
        item.project_credential_observations = {}
        for key, value in raw_obs.items():
            try:
                item.project_credential_observations[str(key)] = (
                    models.AssistantProjectCredentialObservation.from_wire(value)
                )
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
    item.id = row_str(mapping, "id")
    item.user_id = row_int(mapping, "user_id")
    if item.project_id == "":
        item.project_id = row_str(mapping, "project_id")
    created = row_time(mapping, "created_at")
    if created is not None:
        item.created_at = utc_naive(created)
    updated = row_time(mapping, "updated_at")
    if updated is not None:
        item.updated_at = utc_naive(updated)
    from .assistant import derive_assistant_participants

    if item.messages:
        derive_assistant_participants(item, item.messages)
    elif item.participants_version != 1:
        summary = data.get("participantSummaryMessages")
        messages: list[models.AssistantMessage] = []
        if isinstance(summary, list):
            for raw_message in summary:
                try:
                    messages.append(models.AssistantMessage.from_wire(raw_message))
                except (TypeError, ValueError, KeyError, AttributeError):
                    continue
        derive_assistant_participants(item, messages)
    item.messages = []
    return item


def _summary_projection_unsupported(err: Exception) -> bool:
    seen: set[int] = set()
    pending: list[Any] = [err]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        orig = getattr(current, "orig", None)
        if isinstance(orig, BaseException):
            pending.append(orig)
        for arg in getattr(current, "args", ()):
            if isinstance(arg, int):
                if arg in (1064, 1305):
                    return True
                continue
            if isinstance(arg, str):
                text_arg = arg.strip()
                if text_arg in ("1064", "1305"):
                    return True
                continue
            if isinstance(arg, BaseException):
                pending.append(arg)
    return False


class ActivityQueries:
    """Mixin providing analytics activity repository methods."""

    engine: Any

    def _is_mysql(self) -> bool:  # pragma: no cover - provided by AnalyticsRepo
        raise NotImplementedError

    async def _activity_session_rows(
        self, where: str, params: dict[str, Any]
    ) -> list[Any]:
        sql = f"SELECT {SESSION_METADATA_SQL} FROM assistant_sessions"
        if where:
            sql += " WHERE " + where
        async with self.engine.connect() as conn:
            return list((await conn.execute(text(sql), params)).fetchall())

    async def analytics_activity(
        self,
        filter: models.AnalyticsFilter,
        issues: list[models.Issue],
        runs: list[models.Run],
        out: models.AnalyticsSnapshot,
    ) -> None:
        out.activity_trend = []
        if filter.origin == "external":
            return
        points: dict[str, models.AnalyticsActivityPoint] = {}
        active_members: set[int] = set()

        def add(
            at: dt.datetime | None,
            count: Callable[[Any], None],
        ) -> None:
            if not analytics_activity_in_window(at, filter):
                return
            count(out.activity)
            bucket_at = utc_naive(at)
            if bucket_at is None:
                return
            if filter.scope == "dashboard":
                aware = to_utc_aware(at)
                if aware is not None:
                    bucket_at = aware.astimezone(
                        analytics_week_hour_location(filter.time_zone)
                    ).replace(tzinfo=None)
            key = analytics_trend_bucket(bucket_at, filter.grain)
            point = points.get(key)
            if point is None:
                point = models.AnalyticsActivityPoint(date=key)
                points[key] = point
            count(_PointActivity(point))

        by_id: dict[str, models.Issue] = {}

        def matches_issue(issue: models.Issue) -> bool:
            return (
                analytics_matches_project(filter, issue.project_id)
                and (filter.workflow_id == "" or issue.workflow_id == filter.workflow_id)
                and (
                    filter.issue_source == ""
                    or analytics_issue_matches_source(issue, filter.issue_source)
                )
                and (
                    not filter.requirements_only
                    or analytics_is_requirement_issue(issue)
                )
            )

        def count_requirements(activity: Any) -> None:
            activity.requirements += 1

        def count_sop_run(activity: Any) -> None:
            activity.sop_runs += 1

        for issue in issues:
            by_id[issue.id] = issue
            if not matches_issue(issue) or not analytics_is_requirement_issue(issue):
                continue
            if filter.user_id != "" and str(issue.assignee_user_id) != filter.user_id:
                continue
            add(issue.created_at, count_requirements)

        for run in runs:
            issue = by_id.get((run.execution_context.issue_id or "").strip())
            if issue is None:
                issue = models.Issue()
            project_id = (run.execution_context.project_id or "").strip()
            if project_id == "":
                project_id = issue.project_id
            if (
                run_is_workspace(run)
                or run_historical_group(run)
                or run.execution_context.parent_run_id != ""
                or not analytics_is_requirement_issue(issue)
                or not analytics_matches_project(filter, project_id)
                or (filter.workflow_id != "" and run.workflow_id != filter.workflow_id)
                or (
                    filter.issue_source != ""
                    and not analytics_issue_matches_source(issue, filter.issue_source)
                )
                or not analytics_run_matches_user(run, filter.user_id, issue)
            ):
                continue
            add(run.created_at, count_sop_run)

        where: list[str] = []
        params: dict[str, Any] = {}
        if filter.project_id != "":
            where.append("project_id = :project_id")
            params["project_id"] = filter.project_id
        elif filter.project_ids is not None:
            if len(filter.project_ids) == 0 and filter.personal_owner_id > 0:
                where.append("project_id = '' AND user_id = :owner")
                params["owner"] = filter.personal_owner_id
            elif len(filter.project_ids) == 0:
                where.append("1 = 0")
            else:
                names = ", ".join(f":p{i}" for i in range(len(filter.project_ids)))
                for i, value in enumerate(filter.project_ids):
                    params[f"p{i}"] = value
                if filter.personal_owner_id > 0:
                    where.append(
                        f"(project_id IN ({names}) OR "
                        "(project_id = '' AND user_id = :owner))"
                    )
                    params["owner"] = filter.personal_owner_id
                else:
                    where.append(f"project_id IN ({names})")
        elif filter.personal_owner_id < 0:
            where.append("project_id <> ''")

        rows = await self._activity_session_rows(" AND ".join(where), params)
        sessions: list[models.AssistantSession] = []
        legacy: list[str] = []
        for row in rows:
            mapping = _as_mapping(row)
            session = _decode_metadata_session(row_get(mapping, "payload"))
            session.id = row_str(mapping, "id")
            session.user_id = row_int(mapping, "user_id")
            if session.project_id == "":
                session.project_id = row_str(mapping, "project_id")
            created = row_time(mapping, "created_at")
            if created is not None:
                session.created_at = utc_naive(created)
            if (
                session.shared
                or session.run_id != ""
                or session.id.startswith("sop-")
                or not matches_personal_session(filter, session.project_id, session.user_id)
            ):
                continue
            if (
                filter.workflow_id != ""
                or filter.issue_source != ""
                or filter.requirements_only
            ):
                issue = by_id.get(session.issue_id)
                if (
                    issue is None
                    or issue.project_id != session.project_id
                    or not matches_issue(issue)
                ):
                    continue
            sessions.append(session)
            if session.participants_version != 1:
                legacy.append(session.id)

        legacy_sessions: dict[str, models.AssistantSession] = {}
        for start in range(0, len(legacy), 100):
            batch = legacy[start : start + 100]
            names = ", ".join(f":l{i}" for i in range(len(batch)))
            sql = f"SELECT {SESSION_FULL_SQL} FROM assistant_sessions WHERE id IN ({names})"
            lparams = {f"l{i}": value for i, value in enumerate(batch)}
            async with self.engine.connect() as conn:
                full = (await conn.execute(text(sql), lparams)).fetchall()
            for row in full:
                mapping = _as_mapping(row)
                legacy_sessions[row_str(mapping, "id")] = _decode_full_session(row)

        usage_sessions: dict[str, models.AssistantSession] = {}
        usage_ids: list[str] = []
        collaborative: dict[str, bool] = {}
        for session in sessions:
            old = legacy_sessions.get(session.id)
            if old is not None:
                session.participants = old.participants
            participants: set[int] = {
                int(participant.id)
                for participant in session.participants
                if int(participant.id) > 0
            }
            if filter.user_id != "":
                try:
                    want = int(filter.user_id)
                except ValueError:
                    continue
                if session.user_id != want and want not in participants:
                    continue
            is_collaborative = len(participants) >= 2

            def count_session(activity: Any, flag: bool = is_collaborative) -> None:
                activity.sessions += 1
                if flag:
                    activity.collaborative_sessions += 1

            add(session.created_at, count_session)
            if out.dashboard is not None and analytics_activity_in_window(
                session.created_at, filter
            ):
                active_members.update(participants)
            usage_ids.append(session.id)
            usage_sessions[session.id] = session
            collaborative[session.id] = is_collaborative

        def visit(session_id: str, messages: list[dict[str, Any]]) -> None:
            session = usage_sessions.get(session_id)
            if session is None:
                return
            for message in messages:
                index = message["index"]
                if (
                    session.parent_session_id != ""
                    and index < session.fork_message_index
                ):
                    continue
                at = message.get("created_at")
                if is_zero(at) and message.get("started_at") is not None:
                    at = message.get("started_at")
                usage = message.get("usage")
                collab = collaborative.get(session_id, False)

                def count_usage(
                    activity: Any,
                    usage_val: models.TokenUsage | None = usage,
                    at_val: dt.datetime | None = at,
                    collab_flag: bool = collab,
                ) -> None:
                    accumulate_session_usage(
                        activity.session_usage, usage_val, is_zero(at_val)
                    )
                    if collab_flag:
                        accumulate_session_usage(
                            activity.collaborative_usage, usage_val, is_zero(at_val)
                        )

                if is_zero(at) and is_zero(filter.from_) and is_zero(filter.to):
                    count_usage(out.activity)
                else:
                    add(at, count_usage)

        await self._analytics_session_usage(usage_ids, visit)
        out.activity_trend = sorted(points.values(), key=lambda point: point.date)
        if out.dashboard is not None:
            out.dashboard.active_members = len(active_members)

    async def _analytics_session_usage(
        self, ids: list[str], visit: Callable[[str, list[dict[str, Any]]], None]
    ) -> None:
        global no_analytics_usage_projection
        for start in range(0, len(ids), 100):
            batch = ids[start : start + 100]
            names = ", ".join(f":s{i}" for i in range(len(batch)))
            params = {f"s{i}": value for i, value in enumerate(batch)}
            projected = not no_analytics_usage_projection
            rows: list[Any] = []
            if projected:
                if self._is_mysql():
                    expr = (
                        "(SELECT COALESCE(JSON_ARRAYAGG(JSON_OBJECT('index',m.pos-1,"
                        "'createdAt',JSON_EXTRACT(s.payload,CONCAT('$.messages[',m.pos-1,'].createdAt')),"
                        "'startedAt',JSON_EXTRACT(s.payload,CONCAT('$.messages[',m.pos-1,'].startedAt')),"
                        "'usage',JSON_EXTRACT(s.payload,CONCAT('$.messages[',m.pos-1,'].usage')))),"
                        "JSON_ARRAY()) FROM JSON_TABLE(s.payload,'$.messages[*]' COLUMNS("
                        "pos FOR ORDINALITY,role VARCHAR(32) PATH '$.role')) m "
                        "WHERE m.role='assistant')"
                    )
                else:
                    expr = (
                        "(SELECT json_group_array(json_object('index',CAST(m.key AS INTEGER),"
                        "'createdAt',json_extract(m.value,'$.createdAt'),"
                        "'startedAt',json_extract(m.value,'$.startedAt'),"
                        "'usage',json_extract(m.value,'$.usage'))) "
                        "FROM json_each(s.payload,'$.messages') m "
                        "WHERE json_extract(m.value,'$.role')='assistant')"
                    )
                sql = (
                    f"SELECT s.id AS id, {expr} AS messages "
                    f"FROM assistant_sessions s WHERE s.id IN ({names})"
                )
                try:
                    async with self.engine.connect() as conn:
                        rows = list((await conn.execute(text(sql), params)).mappings().all())
                except Exception as err:
                    if not self._is_mysql() or not _summary_projection_unsupported(err):
                        raise
                    no_analytics_usage_projection = True
                    projected = False
            if not projected:
                sql = (
                    "SELECT id, JSON_EXTRACT(payload,'$.messages') AS messages "
                    f"FROM assistant_sessions WHERE id IN ({names})"
                )
                async with self.engine.connect() as conn:
                    rows = list((await conn.execute(text(sql), params)).mappings().all())
            for row in rows:
                messages: list[dict[str, Any]] = []
                raw = row_get(row, "messages")
                if raw is not None and raw != "" and raw != b"":
                    decoded = payload_value(raw)
                    if decoded:
                        if projected:
                            for item in decoded:
                                if not isinstance(item, dict):
                                    continue
                                usage_raw = item.get("usage")
                                usage: models.TokenUsage | None = None
                                if isinstance(usage_raw, dict):
                                    usage = models.TokenUsage.from_wire(usage_raw)
                                elif usage_raw is not None and usage_raw != "":
                                    try:
                                        parsed_usage = json.loads(usage_raw)
                                    except (TypeError, ValueError):
                                        parsed_usage = None
                                    if isinstance(parsed_usage, dict):
                                        usage = models.TokenUsage.from_wire(parsed_usage)
                                try:
                                    index = int(item.get("index", 0))
                                except (TypeError, ValueError):
                                    index = 0
                                messages.append(
                                    {
                                        "index": index,
                                        "created_at": _parse_time(row_get(item, "createdAt")),
                                        "started_at": _parse_time(row_get(item, "startedAt")),
                                        "usage": usage,
                                    }
                                )
                        else:
                            for index, item in enumerate(decoded):
                                if not isinstance(item, dict):
                                    continue
                                try:
                                    message = models.AssistantMessage.from_wire(item)
                                except (TypeError, ValueError, KeyError, AttributeError):
                                    continue
                                if message.role == "assistant":
                                    messages.append(
                                        {
                                            "index": index,
                                            "created_at": utc_naive(message.created_at),
                                            "started_at": utc_naive(message.started_at),
                                            "usage": message.usage,
                                        }
                                    )
                visit(row_str(row, "id"), messages)


__all__ = [
    "SESSION_FULL_SQL",
    "SESSION_METADATA_SQL",
    "ActivityQueries",
    "accumulate_session_usage",
    "no_analytics_usage_projection",
]