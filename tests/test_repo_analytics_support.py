"""Shared helpers for the analytics repo test modules."""

from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any

from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain.mr import gongfeng_mr_url
from hhcortex.repo._db import json_text, time_ptr, utc_now
from hhcortex.repo.analytics import AnalyticsRepo
from hhcortex.repo.issues import issue_values


def has_test_mysql() -> bool:
    return bool(os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip())


async def make_store(repo_obj=None):
    st = await repo.open_test()
    return st


def make_repo(st) -> AnalyticsRepo:
    return AnalyticsRepo(
        st.engine,
        runs=st.runs,
        catalog=st.catalog,
        delivery=st.delivery,
        issues=st.issues,
        tasks=st.tasks,
        projects=st.projects,
        insights=st.insights,
    )


async def execute(st, statement: str, params: dict[str, Any] | None = None) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(text(statement), params or {})


async def fetch_all(st, statement: str, params: dict[str, Any] | None = None):
    async with st.engine.connect() as conn:
        return (await conn.execute(text(statement), params or {})).all()


async def fetch_one(st, statement: str, params: dict[str, Any] | None = None):
    async with st.engine.connect() as conn:
        return (await conn.execute(text(statement), params or {})).first()


async def write_issue_raw(st, issue: models.Issue) -> models.Issue:
    """Persist an issue without lifecycle stamps."""
    values = issue_values(issue)
    columns = sorted(values)
    async with st.engine.begin() as conn:
        await conn.execute(text("DELETE FROM issues WHERE id = :id"), {"id": issue.id})
        await conn.execute(
            text(
                "INSERT INTO issues (" + ", ".join(columns) + ") VALUES ("
                + ", ".join(f":{name}" for name in columns)
                + ")"
            ),
            values,
        )
    return issue


async def write_run_raw(st, run: models.Run) -> models.Run:
    """Persist exact timestamps and child rows for a run."""
    async with st.engine.begin() as conn:
        for table, column in (
            ("run_artifacts", "run_id"),
            ("run_events", "run_id"),
            ("run_nodes", "run_id"),
            ("run_telemetry", "run_id"),
            ("run_logs", "run_id"),
            ("runs", "id"),
        ):
            await conn.execute(
                text(f"DELETE FROM {table} WHERE {column} = :id"),
                {"id": run.id},
            )
        await st.runs._persist_run(conn, run, None)
    return run


async def write_session_raw(st, session: models.AssistantSession) -> str:
    """Insert a raw assistant_sessions row (used for legacy payload checks)."""
    from hhcortex.repo.assistant import encode_assistant_session

    payload = encode_assistant_session(session)
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO assistant_sessions "
                "(id, user_id, project_id, title, model, source, task_id, payload, created_at, updated_at) "
                "VALUES (:id, :user_id, :project_id, :title, :model, :source, :task_id, :payload, "
                ":created_at, :updated_at)"
            ),
            {
                "id": session.id,
                "user_id": session.user_id,
                "project_id": session.project_id,
                "title": session.title,
                "model": session.model,
                "source": session.source,
                "task_id": session.task_id,
                "payload": payload,
                "created_at": time_ptr(session.created_at),
                "updated_at": time_ptr(session.updated_at or session.created_at),
            },
        )
    return payload


async def insert_mr_state(
    st,
    project: str,
    iid: int,
    *,
    issue_id: str = "",
    state: str = "merged",
    target_branch: str = "main",
    merged_at: dt.datetime | None = None,
    checked_at: dt.datetime | None = None,
) -> None:
    now = utc_now()
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "DELETE FROM mr_delivery_states WHERE mr_project = :p AND mr_iid = :iid"
            ),
            {"p": project, "iid": iid},
        )
        await conn.execute(
            text(
                "INSERT INTO mr_delivery_states "
                "(mr_project, mr_iid, mr_url, state, target_branch, issue_id, merged_at, "
                "checked_at, registered_by, created_at, updated_at) "
                "VALUES (:p, :iid, :url, :state, :branch, :issue, :merged, :checked, 0, :created, :updated)"
            ),
            {
                "p": project,
                "iid": iid,
                "url": gongfeng_mr_url(project, iid),
                "state": state,
                "branch": target_branch,
                "issue": issue_id,
                "merged": time_ptr(merged_at),
                "checked": time_ptr(checked_at),
                "created": time_ptr(now),
                "updated": time_ptr(now),
            },
        )


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0):
    return dt.datetime(year, month, day, hour, minute, second)


def json_payload(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


__all__ = [
    "execute",
    "fetch_all",
    "fetch_one",
    "has_test_mysql",
    "insert_mr_state",
    "json_payload",
    "json_text",
    "make_repo",
    "make_store",
    "utc",
    "write_issue_raw",
    "write_run_raw",
    "write_session_raw",
]