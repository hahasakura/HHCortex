"""Scheduled assistant session cleanup."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from .assistant_preferences import handler_repo, repo_call

ASSISTANT_SESSION_JANITOR_DELAY = timedelta(minutes=1)
ASSISTANT_SESSION_JANITOR_EVERY = timedelta(hours=24)
SCHEDULED_SESSION_RETENTION = timedelta(hours=72)
SHARED_ROOT_ORPHAN_AGE = timedelta(hours=24)
ASSISTANT_SOURCE_SCHEDULED = "scheduled"


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        camel = name.split("_")[0] + "".join(p.title() for p in name.split("_")[1:])
        if camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _uses_fixed_session(job: Any) -> bool:
    fn = getattr(job, "uses_fixed_session", None)
    if callable(fn):
        return bool(fn())
    mode = str(_attr(job, "session_mode", _attr(job, "sessionMode", "")) or "")
    return mode in ("fixed", "shared", "continue")


def _session_keep_limit(job: Any) -> int:
    fn = getattr(job, "session_keep_limit", None)
    if callable(fn):
        try:
            return int(fn() or 0)
        except (TypeError, ValueError):
            return 0
    try:
        return int(_attr(job, "session_keep_limit", _attr(job, "sessionKeepLimit", 0)) or 0)
    except (TypeError, ValueError):
        return 0


def shared_root_name(name: str) -> bool:
    if len(name) != 64 or name.lower() != name:
        return False
    try:
        bytes.fromhex(name)
    except ValueError:
        return False
    return True


def _shared_session_root(session_id: str) -> str:
    try:
        from .assistant_shared import assistant_shared_session_root

        return assistant_shared_session_root(session_id)
    except Exception:
        home = os.path.expanduser("~")
        return os.path.join(home, ".agentflow", "assistant", "shared", session_id)


def _is_test_runner() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") is not None:
        return True
    return "pytest" in sys.modules


class AssistantSessionCleanupMixin:
    async def start_session_janitor(self, ctx: Any = None) -> None:
        repo = handler_repo(self)
        if self is None or repo is None or os.environ.get("AGENTFLOW_ASSISTANT_SESSION_JANITOR") == "0":
            return
        if _is_test_runner():
            return

        async def _loop() -> None:
            try:
                await asyncio.sleep(ASSISTANT_SESSION_JANITOR_DELAY.total_seconds())
                while True:
                    try:
                        await self.prune_scheduled_assistant_sessions(datetime.now(UTC))
                        await self.prune_orphan_shared_roots(datetime.now())
                    except Exception:
                        pass
                    await asyncio.sleep(ASSISTANT_SESSION_JANITOR_EVERY.total_seconds())
            except asyncio.CancelledError:
                return

        try:
            asyncio.get_running_loop().create_task(_loop())
        except RuntimeError:
            pass

    async def prune_scheduled_assistant_sessions(self, now: datetime) -> int:
        repo = handler_repo(self)
        if repo is None:
            return 0
        items = await repo_call(self, ("list_assistant_sessions_by_source", "ListAssistantSessionsBySource"), ASSISTANT_SOURCE_SCHEDULED, default=[]) or []
        groups: dict[str, list[Any]] = {}
        for item in items:
            key = str(_attr(item, "task_id", "") or "").strip()
            if key == "":
                key = f"legacy:{_attr(item, 'user_id', 0)}:{_attr(item, 'project_id', '')}:{_attr(item, 'title', '')}"
            groups.setdefault(key, []).append(item)
        removed = 0
        pinned: dict[str, bool] = {}
        jobs: dict[str, Any] = {}
        for job in await repo_call(self, ("schedule_jobs", "ScheduleJobs"), default=[]) or []:
            job_id = str(_attr(job, "id", "") or "")
            jobs[job_id] = job
            fixed = str(_attr(job, "fixed_session_id", "") or "")
            if _uses_fixed_session(job) and fixed:
                pinned[fixed] = True
        for group in groups.values():
            task_id = str(_attr(group[0], "task_id", "") or "").strip()
            job = jobs.get(task_id)
            by_count = job is not None and bool(_attr(job, "skip_dispatch", False)) and not _uses_fixed_session(job)
            keep = _session_keep_limit(job) if job is not None else 0
            removed += await self.prune_scheduled_group(group, pinned, task_id != "", by_count, keep, now)
        return removed

    async def prune_scheduled_task_sessions(self, job: Any) -> int:
        if handler_repo(self) is None or _uses_fixed_session(job):
            return 0
        keep = _session_keep_limit(job)
        if keep <= 0:
            return 0
        job_id = str(_attr(job, "id", "") or "")
        group = await repo_call(
            self, ("list_assistant_sessions_by_task", "ListAssistantSessionsByTask"), ASSISTANT_SOURCE_SCHEDULED, job_id, default=[]
        ) or []
        if len(group) <= keep:
            return 0
        return await self.prune_scheduled_group(group, {}, True, True, keep, datetime.now(UTC))

    async def prune_scheduled_group(
        self, group: list[Any], pinned: dict[str, bool], tracked: bool, by_count: bool, keep: int, now: datetime
    ) -> int:
        if by_count and keep <= 0:
            return 0
        ordered = sorted(
            list(group),
            key=lambda item: _as_datetime(_attr(item, "updated_at", None)) or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        removed = 0
        kept = 0
        for index, item in enumerate(ordered):
            if bool(_attr(item, "archived", False)) or pinned.get(str(_attr(item, "id", ""))):
                continue
            if by_count:
                if kept < keep:
                    kept += 1
                    continue
            else:
                if tracked and index == 0:
                    continue
                updated = _as_datetime(_attr(item, "updated_at", None))
                if updated is None or updated == datetime.min.replace(tzinfo=UTC):
                    continue
                if now.tzinfo is not None and updated.tzinfo is None:
                    updated = updated.replace(tzinfo=now.tzinfo)
                elif now.tzinfo is None and updated.tzinfo is not None:
                    updated = updated.astimezone().replace(tzinfo=None)
                if now - updated < SCHEDULED_SESSION_RETENTION:
                    continue
            try:
                await self.delete_conversation(int(_attr(item, "user_id", 0) or 0), str(_attr(item, "id", "")))
            except Exception:
                continue
            removed += 1
        return removed

    async def prune_orphan_shared_roots(self, now: datetime) -> int:
        repo = handler_repo(self)
        if repo is None:
            return 0
        base = os.path.dirname(_shared_session_root("-"))
        try:
            entries = list(os.scandir(base))
        except OSError:
            return 0
        ids = await repo_call(self, ("assistant_session_ids", "AssistantSessionIDs"), default=None)
        if ids is None:
            return 0
        live = {os.path.basename(_shared_session_root(str(sid))) for sid in ids}
        removed = 0
        for entry in entries:
            name = entry.name
            if not entry.is_dir() or name in live or not shared_root_name(name):
                continue
            try:
                mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=now.tzinfo or UTC)
            except OSError:
                continue
            if now.tzinfo is None:
                mtime = mtime.replace(tzinfo=None)
            if now - mtime < SHARED_ROOT_ORPHAN_AGE:
                continue
            try:
                import shutil

                shutil.rmtree(os.path.join(base, name))
            except OSError:
                continue
            removed += 1
        return removed

    async def delete_scheduled_sessions(self, task_id: str, keep_id: str = "") -> None:
        task_id = (task_id or "").strip()
        if handler_repo(self) is None or task_id == "":
            return
        items = await repo_call(
            self, ("list_assistant_sessions_by_task", "ListAssistantSessionsByTask"), ASSISTANT_SOURCE_SCHEDULED, task_id, default=[]
        ) or []
        for item in items:
            if str(_attr(item, "id", "")) == keep_id:
                continue
            try:
                await self.delete_conversation(int(_attr(item, "user_id", 0) or 0), str(_attr(item, "id", "")))
            except Exception:
                continue

    async def delete_scheduled_sessions_except(self, task_id: str, keep_id: str) -> None:
        await self.delete_scheduled_sessions(task_id, keep_id)

    async def delete_scheduled_sessions_for_task(self, task_id: str) -> None:
        await self.delete_scheduled_sessions(task_id, "")


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_SESSION_JANITOR_DELAY",
    "ASSISTANT_SESSION_JANITOR_EVERY",
    "SCHEDULED_SESSION_RETENTION",
    "AssistantSessionCleanupMixin",
    "register_routes",
    "shared_root_name",
]