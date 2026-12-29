"""Schedule reference resolution helpers."""

from __future__ import annotations

import copy
from typing import Any

from . import gin_helpers as gh


def _sub(store: Any, name: str) -> Any:
    if store is None:
        return None
    return getattr(store, name, None)


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def _attr(value: Any, *names: str, default: Any = "") -> Any:
    if value is None:
        return default
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


class ScheduleReferenceResolver:
    """Batch-loads catalog metadata once per request and resolves references."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.projects_loaded = False
        self.projects: dict[str, Any] = {}
        self.agents_loaded = False
        self.agents: dict[str, Any] = {}
        self.skills_loaded = False
        self.skills: dict[str, Any] = {}
        self.workflows_loaded = False
        self.workflows: dict[str, Any] = {}
        self.repos_loaded = False
        self.repos: dict[str, Any] = {}
        self.issues: dict[str, tuple[Any, bool]] = {}
        self.runs: dict[str, tuple[Any, bool]] = {}
        self.shared_versions: dict[tuple[str, int], Any] = {}

    async def project_name(self, project_id: str) -> str:
        project_id = (project_id or "").strip()
        store = self.store
        projects = _sub(store, "projects")
        if project_id == "" or store is None or projects is None:
            return ""
        if not self.projects_loaded:
            self.projects_loaded = True
            items = await _call(projects, ("projects",), default=[])
            self.projects = {
                str(_attr(item, "id")): item for item in list(items or [])
            }
        project = self.projects.get(project_id)
        return str(_attr(project, "name")) if project is not None else ""

    async def agent(self, agent_id: str) -> tuple[Any, bool]:
        catalog = _sub(self.store, "catalog")
        if self.store is None or catalog is None:
            return None, False
        if not self.agents_loaded:
            self.agents_loaded = True
            items = await _call(catalog, ("agents",), default=[])
            self.agents = {
                str(_attr(item, "id")): item for item in list(items or [])
            }
        if agent_id in self.agents:
            return self.agents[agent_id], True
        return None, False

    async def skill(self, skill_id: str) -> tuple[Any, bool]:
        catalog = _sub(self.store, "catalog")
        if self.store is None or catalog is None:
            return None, False
        if not self.skills_loaded:
            self.skills_loaded = True
            items = await _call(catalog, ("skills",), default=[])
            self.skills = {
                str(_attr(item, "id")): item for item in list(items or [])
            }
        if skill_id in self.skills:
            return self.skills[skill_id], True
        return None, False

    async def workflow(self, workflow_id: str) -> tuple[Any, bool]:
        catalog = _sub(self.store, "catalog")
        if self.store is None or catalog is None:
            return None, False
        if not self.workflows_loaded:
            self.workflows_loaded = True
            items = await _call(catalog, ("workflows",), default=[])
            for item in list(items or []):
                key = str(_attr(item, "id"))
                if key not in self.workflows or bool(_attr(item, "generic", default=False)):
                    self.workflows[key] = item
        if workflow_id in self.workflows:
            return self.workflows[workflow_id], True
        return None, False

    async def repository(self, repo_id: str) -> tuple[Any, bool]:
        catalog = _sub(self.store, "catalog")
        if self.store is None or catalog is None:
            return None, False
        if not self.repos_loaded:
            self.repos_loaded = True
            items = await _call(catalog, ("repositories",), default=[])
            self.repos = {
                str(_attr(item, "id")): item for item in list(items or [])
            }
        if repo_id in self.repos:
            return self.repos[repo_id], True
        return None, False

    async def issue(self, issue_id: str) -> tuple[Any, bool]:
        issues_repo = _sub(self.store, "issues")
        if self.store is None or issues_repo is None:
            return None, False
        if issue_id in self.issues:
            return self.issues[issue_id]
        item = await _call(issues_repo, ("issue",), issue_id)
        result = (item, item is not None)
        self.issues[issue_id] = result
        return result

    async def run(self, run_id: str) -> tuple[Any, bool]:
        runs_repo = _sub(self.store, "runs")
        if self.store is None or runs_repo is None:
            return None, False
        if run_id in self.runs:
            return self.runs[run_id]
        item = await _call(runs_repo, ("run_state",), run_id)
        result = (item, item is not None)
        self.runs[run_id] = result
        return result

    async def shared_version(self, shared_task_id: str, version: int) -> tuple[Any, bool]:
        catalog = _sub(self.store, "catalog")
        if self.store is None or catalog is None or shared_task_id == "" or version < 1:
            return None, False
        key = (shared_task_id, version)
        if key in self.shared_versions:
            cached = self.shared_versions[key]
            return (copy.deepcopy(cached), True) if cached is not None else (None, False)
        try:
            value = await _call(
                catalog, ("shared_schedule_version",), shared_task_id, version
            )
        except Exception:
            value = None
        if value is None:
            self.shared_versions[key] = None
            return None, False
        self.shared_versions[key] = value
        return copy.deepcopy(value), True

    async def resolve_job_references(
        self, project_id: str, refs: list[Any] | None
    ) -> list[Any] | None:
        raw_refs = list(refs or [])
        if not raw_refs:
            return None
        project_id = (project_id or "").strip()

        def allowed(owner: str, shared: bool) -> bool:
            return shared or (project_id != "" and owner == project_id)

        out: list[Any] = []
        for raw in raw_refs:
            ref = copy.deepcopy(raw)
            ref.type = str(getattr(raw, "type", "") or "").strip()
            ref.id = str(getattr(raw, "id", "") or "").strip()
            owner_project = project_id
            found = False
            if ref.type == "issue":
                value, ok = await self.issue(ref.id)
                if ok and project_id != "" and str(_attr(value, "project_id")) == project_id:
                    ref.name = str(_attr(value, "title"))
                    owner_project = str(_attr(value, "project_id"))
                    found = True
            elif ref.type == "run":
                value, ok = await self.run(ref.id)
                if (
                    ok
                    and project_id != ""
                    and str(_attr(_attr(value, "execution_context", default=None), "project_id"))
                    == project_id
                ):
                    wf_name = str(
                        _attr(_attr(value, "workflow_snapshot", default=None), "name")
                    )
                    ref.name = wf_name + " · " + str(_attr(value, "id"))
                    owner_project = str(_attr(value, "execution_context").project_id)
                    found = True
            elif ref.type == "repository":
                value, ok = await self.repository(ref.id)
                if ok and project_id != "" and str(_attr(value, "project_id")) == project_id:
                    ref.name = str(_attr(value, "name"))
                    owner_project = str(_attr(value, "project_id"))
                    found = True
            elif ref.type == "agent":
                value, ok = await self.agent(ref.id)
                if ok and allowed(
                    str(_attr(value, "project_id")), bool(_attr(value, "shared", default=False))
                ):
                    ref.name = str(_attr(value, "name"))
                    if bool(_attr(value, "shared", default=False)):
                        owner_project = str(_attr(value, "project_id"))
                    found = True
            elif ref.type == "skill":
                value, ok = await self.skill(ref.id)
                if ok and allowed(
                    str(_attr(value, "project_id")), bool(_attr(value, "shared", default=False))
                ):
                    ref.name = str(_attr(value, "name"))
                    if bool(_attr(value, "shared", default=False)):
                        owner_project = str(_attr(value, "project_id"))
                    found = True
            elif ref.type == "sop":
                value, ok = await self.workflow(ref.id)
                if ok and (
                    bool(_attr(value, "generic", default=False))
                    or allowed(
                        str(_attr(value, "project_id")),
                        bool(_attr(value, "shared", default=False)),
                    )
                ):
                    ref.name = str(_attr(value, "name"))
                    if (
                        bool(_attr(value, "shared", default=False))
                        or bool(_attr(value, "generic", default=False))
                    ) and str(_attr(value, "project_id")) != "":
                        owner_project = str(_attr(value, "project_id"))
                    found = True
            if found:
                ref.project_id = owner_project
                ref.project_name = await self.project_name(owner_project)
                ref.missing = False
            else:
                ref.missing = True
            out.append(ref)
        return out

    async def resolve_shared_version_references(
        self, version: Any
    ) -> list[Any] | None:
        refs = list(getattr(version, "references", None) or [])
        if not refs:
            return None
        assets = list(getattr(version, "assets", None) or [])
        pinned_owner: dict[str, str] = {}
        has_pinned = len(assets) > 0
        for asset in assets:
            key = str(_attr(asset, "type")) + "\x00" + str(_attr(asset, "id"))
            pinned_owner[key] = str(_attr(asset, "project_id"))
        out: list[Any] = []
        for raw in refs:
            ref = copy.deepcopy(raw)
            ref.type = str(getattr(raw, "type", "") or "").strip()
            ref.id = str(getattr(raw, "id", "") or "").strip()
            live_name = ""
            live_project = ""
            live_shared = False
            found = False
            if ref.type == "agent":
                item, ok = await self.agent(ref.id)
                if ok:
                    live_name = str(_attr(item, "name"))
                    live_project = str(_attr(item, "project_id"))
                    live_shared = bool(_attr(item, "shared", default=False))
                    found = True
            elif ref.type == "skill":
                item, ok = await self.skill(ref.id)
                if ok:
                    live_name = str(_attr(item, "name"))
                    live_project = str(_attr(item, "project_id"))
                    live_shared = bool(_attr(item, "shared", default=False))
                    found = True
            elif ref.type == "sop":
                item, ok = await self.workflow(ref.id)
                if ok:
                    live_name = str(_attr(item, "name"))
                    live_project = str(_attr(item, "project_id"))
                    live_shared = bool(_attr(item, "shared", default=False)) or bool(
                        _attr(item, "generic", default=False)
                    )
                    found = True
            owner_ok = True
            if has_pinned:
                expected = pinned_owner.get(ref.type + "\x00" + ref.id)
                owner_ok = expected is not None and expected == live_project
            if found and live_shared and owner_ok:
                ref.name = live_name
                ref.project_id = live_project
                ref.project_name = await self.project_name(live_project)
                ref.missing = False
            else:
                ref.missing = True
            out.append(ref)
        return out


def new_schedule_reference_resolver(store: Any) -> ScheduleReferenceResolver:
    return ScheduleReferenceResolver(store)


__all__ = ["ScheduleReferenceResolver", "new_schedule_reference_resolver"]