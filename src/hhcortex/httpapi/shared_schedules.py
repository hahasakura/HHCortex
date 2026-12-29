"""Shared schedule tasks and publishing."""

from __future__ import annotations

import copy
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .schedule_references_resolve import ScheduleReferenceResolver


def _attr(value: Any, *names: str, default: Any = "") -> Any:
    if value is None:
        return default
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _store_of(handler: Any, server: Any) -> Any:
    store = getattr(handler, "store", None)
    if store is not None:
        return store
    return ac._repo_of(server)


async def _repo_call(repo: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if repo is None:
        return default
    for name in names:
        method = getattr(repo, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def _with_next_run(job: Any) -> Any:
    job = copy.deepcopy(job)
    job.next_run_at = None
    try:
        from hhcortex import schedule as schedule_module

        next_at, ok = schedule_module.next_run_at(job)
    except Exception:
        next_at, ok = None, False
    if ok and next_at is not None and next_at.year > 1:
        job.next_run_at = next_at
    return job


async def existing_session_ids(store: Any, session_ids: list[str]) -> dict[str, bool]:
    assistant = _attr(store, "assistant", default=None)
    if assistant is None:
        return {}
    try:
        value = await gh.await_maybe(assistant.existing_assistant_session_ids(session_ids))
    except Exception:
        return {}
    return dict(value or {})


def same_schedule_reference_ids(a: list[Any] | None, b: list[Any] | None) -> bool:
    left = list(a or [])
    right = list(b or [])
    if len(left) != len(right):
        return False
    for first, second in zip(left, right, strict=True):
        if (
            str(getattr(first, "type", "") or "") != str(getattr(second, "type", "") or "")
            or str(getattr(first, "id", "") or "") != str(getattr(second, "id", "") or "")
        ):
            return False
    return True


class SharedSchedulesMixin:
    """Handlers of shared schedule versions, attached to ScheduleHandlers."""

    def _server_for(self, server: Any) -> Any:
        return server if server is not None else getattr(self, "server", None)

    async def _project(self, store: Any, project_id: str) -> Any:
        projects = _attr(store, "projects", default=None)
        return await _repo_call(projects, ("project",), project_id, default=None)

    async def _project_exists(self, store: Any, project_id: str) -> tuple[Any, bool]:
        project = await self._project(store, project_id)
        return project, project is not None

    async def schedule_project_allowed(
        self, request: Request, server: Any, project_id: str, write: bool
    ) -> bool:
        server = self._server_for(server)
        store = _store_of(self, server)
        user = await ac.request_user(request, True, server)
        if user is None:
            return not ac.auth_required()
        project = await self._project(store, project_id)
        if project is None:
            return await ac.is_platform_admin(request, server)
        if await ac.is_platform_admin(request, server):
            return True
        user_id = int(getattr(user, "id", 0) or 0)
        if int(getattr(project, "owner_id", 0) or 0) == user_id:
            return True
        for member in list(getattr(project, "members", None) or []):
            if int(getattr(member, "user_id", 0) or 0) != user_id:
                continue
            role = str(getattr(member, "role", "") or "")
            if not write or role.lower() != "viewer":
                return True
        return False

    async def require_schedule_project(
        self, request: Request, server: Any, project_id: str, write: bool
    ) -> Response | None:
        if await self.schedule_project_allowed(request, server, project_id, write):
            return None
        return gh.json_response({"error": "没有该项目的定时任务访问权限"}, 403)

    async def schedule_job_allowed(
        self, request: Request, server: Any, job: Any, write: bool
    ) -> bool:
        server = self._server_for(server)
        store = _store_of(self, server)
        project_id = str(getattr(job, "project_id", "") or "")
        if await self.schedule_project_allowed(request, server, project_id, write):
            return True
        _project, exists = await self._project_exists(store, project_id)
        owner_user_id = int(getattr(job, "owner_user_id", 0) or 0)
        if exists or owner_user_id == 0:
            return False
        user = await ac.request_user(request, True, server)
        return user is not None and int(getattr(user, "id", 0) or 0) == owner_user_id

    async def require_schedule_job(
        self, request: Request, server: Any, job: Any, write: bool
    ) -> Response | None:
        if await self.schedule_job_allowed(request, server, job, write):
            return None
        return gh.json_response({"error": "没有该项目的定时任务访问权限"}, 403)

    async def visible_schedule_jobs(
        self, request: Request, server: Any, jobs: list[Any] | None
    ) -> list[Any]:
        server = self._server_for(server)
        store = _store_of(self, server)
        items = list(jobs or [])
        if store is None or not items:
            return []
        out: list[Any] = []
        resolver = ScheduleReferenceResolver(store)
        session_ids: list[str] = []
        for raw in items:
            if not await self.schedule_job_allowed(request, server, raw, False):
                continue
            job = copy.deepcopy(raw)
            shared_id = str(getattr(job, "shared_task_id", "") or "")
            if shared_id != "":
                version, ok = await resolver.shared_version(
                    shared_id, int(getattr(job, "shared_task_version", 0) or 0)
                )
                if ok:
                    job.references = await resolver.resolve_shared_version_references(version)
            elif list(getattr(job, "references", None) or []):
                job.references = await resolver.resolve_job_references(
                    str(getattr(job, "project_id", "") or ""),
                    list(getattr(job, "references", None) or []),
                )
            job.last_session_gone = False
            job = _with_next_run(job)
            last_session = str(getattr(job, "last_session_id", "") or "")
            if last_session != "" and str(getattr(job, "last_status", "") or "") != "running":
                session_ids.append(last_session)
            out.append(job)
        if session_ids:
            exists = await existing_session_ids(store, session_ids)
            for job in out:
                session = str(getattr(job, "last_session_id", "") or "")
                if (
                    session != ""
                    and str(getattr(job, "last_status", "") or "") != "running"
                    and session in exists
                    and not exists[session]
                ):
                    job.last_session_gone = True
        return out

    async def shared_schedule_tasks(self, request: Request, server: Any) -> Response:
        server = self._server_for(server)
        if ac.auth_required() and await ac.request_user(request, True, server) is None:
            return gh.json_response({"error": "请先登录"}, 401)
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        try:
            items = list(
                await _repo_call(catalog, ("shared_schedule_tasks",), default=[]) or []
            )
        except Exception as err:
            return gh.respond(err)
        resolver = ScheduleReferenceResolver(store)
        for item in items:
            item.references = await resolver.resolve_shared_version_references(item)
        return gh.json_response(items)

    async def shared_schedule_versions(self, request: Request, server: Any) -> Response:
        server = self._server_for(server)
        if ac.auth_required() and await ac.request_user(request, True, server) is None:
            return gh.json_response({"error": "请先登录"}, 401)
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        shared_id = str((request.path_params or {}).get("id") or "")
        try:
            items = list(
                await _repo_call(
                    catalog, ("shared_schedule_versions",), shared_id, default=[]
                )
                or []
            )
        except Exception as err:
            return gh.respond(err)
        if not items:
            return gh.json_response({"error": "共享任务不存在"}, 404)
        resolver = ScheduleReferenceResolver(store)
        for item in items:
            item.references = await resolver.resolve_shared_version_references(item)
        return gh.json_response(items)

    async def _publish_job(
        self, request: Request, server: Any
    ) -> tuple[Any, Any, Response | None]:
        server = self._server_for(server)
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        job_id = str((request.path_params or {}).get("id") or "")
        job = await _repo_call(catalog, ("schedule_job",), job_id, default=None)
        if job is None:
            return None, None, gh.json_response({"error": "定时任务不存在"}, 404)
        project_id = str(getattr(job, "project_id", "") or "")
        project, exists = await self._project_exists(store, project_id)
        if not exists:
            return None, None, gh.json_response(
                {"error": "没有该项目的定时任务访问权限"}, 403
            )
        denied = await self.require_schedule_project(request, server, project_id, True)
        if denied is not None:
            return None, None, denied
        if not bool(getattr(job, "skip_dispatch", False)) or str(
            getattr(job, "shared_task_id", "") or ""
        ) != "":
            return None, None, gh.json_response(
                {"error": "仅独立 AI 定时任务可以发布共享版本"}, 400
            )
        return job, project, None

    async def preview_publish_shared_schedule(
        self, request: Request, server: Any
    ) -> Response:
        server = self._server_for(server)
        job, _project, denied = await self._publish_job(request, server)
        if denied is not None:
            return denied
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        try:
            preview = await _repo_call(
                catalog,
                ("preview_shared_schedule_publish",),
                str(getattr(job, "id", "") or ""),
                str(getattr(job, "project_id", "") or ""),
            )
        except Exception as err:
            return gh.json_response({"error": str(err)}, 400)
        return gh.json_response(preview)

    async def publish_shared_schedule(self, request: Request, server: Any) -> Response:
        server = self._server_for(server)
        job, project, denied = await self._publish_job(request, server)
        if denied is not None:
            return denied
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        base_version = raw.get("baseVersion")
        if base_version is None or isinstance(base_version, bool) or not isinstance(base_version, int):
            return gh.json_response(
                {"error": "请填写 baseVersion：首次发布为 0，之后为最新版本号"}, 400
            )
        if base_version < 0:
            return gh.json_response(
                {"error": "请填写 baseVersion：首次发布为 0，之后为最新版本号"}, 400
            )
        from hhcortex.domain.models import ScheduleParameter, SharedScheduleVersion

        raw_params = raw.get("parameters")
        parameters: list[Any] = []
        if isinstance(raw_params, list):
            try:
                parameters = [
                    ScheduleParameter.from_wire(item) for item in raw_params
                ]
            except Exception as err:
                return gh.json_response({"error": str(err)}, 400)
        version = SharedScheduleVersion(
            name=str(raw.get("name") or "").strip(),
            description=str(raw.get("description") or "").strip(),
            prompt=str(raw.get("prompt") or "").strip(),
            parameters=parameters,
            change_note=str(raw.get("changeNote") or "").strip(),
            model=str(getattr(job, "assistant_model", "") or ""),
            cron=str(getattr(job, "cron", "") or ""),
            interval_sec=int(getattr(job, "interval_sec", 0) or 0),
            timeout_minutes=int(getattr(job, "timeout_minutes", 0) or 0),
            source_project_name=str(_attr(project, "name")),
        )
        if version.name == "":
            version.name = str(getattr(job, "name", "") or "")
        if version.prompt == "":
            version.prompt = str(getattr(job, "assistant_prompt", "") or "")
        store = _store_of(self, server)
        catalog = _attr(store, "catalog", default=None)
        try:
            from hhcortex.repo.shared_schedules import (
                SharedScheduleReferencesError,
                SharedScheduleVersionConflictError,
            )
        except Exception:
            SharedScheduleReferencesError = ()  # type: ignore[assignment,misc]
            SharedScheduleVersionConflictError = ()  # type: ignore[assignment,misc]
        try:
            published = await _repo_call(
                catalog,
                ("publish_shared_schedule",),
                str(getattr(job, "id", "") or ""),
                str(getattr(job, "project_id", "") or ""),
                version,
                base_version,
            )
        except Exception as err:
            if isinstance(err, SharedScheduleVersionConflictError):
                return gh.json_response({"error": str(err)}, 409)
            if isinstance(err, SharedScheduleReferencesError):
                return gh.json_response({"error": str(err)}, 400)
            if type(err).__name__ == "SharedScheduleVersionConflictError":
                return gh.json_response({"error": str(err)}, 409)
            if type(err).__name__ == "SharedScheduleReferencesError":
                return gh.json_response({"error": str(err)}, 400)
            return gh.respond(err)
        return gh.json_response(published, 201)

    async def bind_shared_schedule(
        self, request: Request, server: Any, job: Any, prior: Any
    ) -> Response | None:
        shared_id = str(getattr(job, "shared_task_id", "") or "")
        prior_shared = str(getattr(prior, "shared_task_id", "") or "")
        if shared_id == "" and prior_shared == "":
            return None
        server = self._server_for(server)
        store = _store_of(self, server)
        if str(getattr(job, "project_id", "") or "") == "":
            job.project_id = "platform"
        project_id = str(getattr(job, "project_id", "") or "")
        _project, exists = await self._project_exists(store, project_id)
        if not exists:
            return gh.json_response({"error": "没有该项目的定时任务访问权限"}, 403)
        denied = await self.require_schedule_project(request, server, project_id, True)
        if denied is not None:
            return denied
        prior_id = str(getattr(prior, "id", "") or "")
        prior_project = str(getattr(prior, "project_id", "") or "")
        if prior_id != "" and prior_project != project_id:
            denied = await self.require_schedule_project(
                request, server, prior_project, True
            )
            if denied is not None:
                return denied
        shared_version = int(getattr(job, "shared_task_version", 0) or 0)
        if (
            shared_id == ""
            or not bool(getattr(job, "skip_dispatch", False))
            or shared_version < 1
        ):
            return gh.json_response(
                {"error": "订阅需要明确的共享任务和版本，且必须是 AI 定时任务"}, 400
            )
        catalog = _attr(store, "catalog", default=None)
        try:
            version = await _repo_call(
                catalog, ("shared_schedule_version",), shared_id, shared_version
            )
        except LookupError:
            return gh.json_response({"error": "共享任务版本不存在"}, 404)
        except Exception as err:
            return gh.respond(err)
        if version is None:
            return gh.json_response({"error": "共享任务版本不存在"}, 404)
        try:
            from hhcortex.domain.shared_schedule import render

            _prompt, values = render(
                version, dict(getattr(job, "parameter_values", None) or {})
            )
        except Exception as err:
            return gh.respond(err)
        try:
            await _repo_call(
                catalog, ("validate_shared_schedule_assets",), version
            )
        except Exception as err:
            if type(err).__name__ == "SharedScheduleReferencesError":
                return gh.json_response({"error": str(err)}, 400)
            if hasattr(err, "status"):
                return gh.respond(err)
            return gh.json_response({"error": str(err)}, 400)
        refs = list(getattr(job, "references", None) or [])
        version_refs = list(getattr(version, "references", None) or [])
        if refs and not same_schedule_reference_ids(refs, version_refs):
            return gh.json_response(
                {"error": "订阅任务的引用由共享版本维护，不能替换"}, 400
            )
        project = await self._project(store, project_id)
        if project is not None:
            job.owner_user_id = int(getattr(project, "owner_id", 0) or 0)
        job.parameter_values = values
        job.assistant_prompt = ""
        job.references = copy.deepcopy(version_refs)
        if str(getattr(job, "name", "") or "") == "":
            job.name = str(getattr(version, "name", "") or "")
        if str(getattr(job, "assistant_model", "") or "") == "":
            job.assistant_model = str(getattr(version, "model", "") or "")
        if (
            prior_id == ""
            and str(getattr(job, "cron", "") or "") == ""
            and int(getattr(job, "interval_sec", 0) or 0) == 0
        ):
            job.cron = str(getattr(version, "cron", "") or "")
            job.interval_sec = int(getattr(version, "interval_sec", 0) or 0)
        version_timeout = int(getattr(version, "timeout_minutes", 0) or 0)
        if (
            prior_id == ""
            and int(getattr(job, "timeout_minutes", 0) or 0) == 0
            and version_timeout > 0
        ):
            job.timeout_minutes = version_timeout
        return None


__all__ = [
    "SharedSchedulesMixin",
    "existing_session_ids",
    "same_schedule_reference_ids",
]