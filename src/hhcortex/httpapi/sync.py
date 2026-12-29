"""External sync configuration and trigger endpoints."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .server import HandlerBase


def _store_of(server: Any) -> Any:
    return getattr(server, "store", None) or getattr(server, "repo", None)


def _sync_of(server: Any) -> Any:
    return getattr(server, "sync", None)


def _str_field(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise gh.HTTPError(
            400,
            f"json: cannot unmarshal {type(value).__name__} into Go struct field .{key} of type string",
        )
    return value


class SyncHandlers(HandlerBase):
    """Sync handler group."""

    def __init__(self, server: Any) -> None:
        super().__init__(server)

    @property
    def repo(self) -> Any:
        return _store_of(self.server)

    @property
    def sync(self) -> Any:
        return _sync_of(self.server)

    async def _sync_config(self) -> Any:
        store = self.repo
        if store is None:
            return None
        catalog = getattr(store, "catalog", None)
        method = getattr(catalog, "sync_config", None) if catalog is not None else None
        if not callable(method):
            return None
        return await gh.await_maybe(method())

    async def _put_sync_config(self, cfg: Any) -> None:
        store = self.repo
        if store is None:
            return
        catalog = getattr(store, "catalog", None)
        method = getattr(catalog, "put_sync_config", None) if catalog is not None else None
        if callable(method):
            await gh.await_maybe(method(cfg))

    async def _configure_sync(self, cfg: Any) -> None:
        sync = self.sync
        store = self.repo
        if sync is None or store is None:
            return
        configure = getattr(sync, "configure_with_store", None) or getattr(
            sync, "ConfigureWithStore", None
        )
        if callable(configure):
            await gh.await_maybe(configure(cfg, store))

    async def _issue(self, issue_id: str) -> Any:
        store = self.repo
        issues = getattr(store, "issues", None) if store is not None else None
        method = getattr(issues, "issue", None) if issues is not None else None
        if not callable(method):
            return None
        return await gh.await_maybe(method(issue_id))

    async def _project(self, project_id: str) -> Any:
        store = self.repo
        projects = getattr(store, "projects", None) if store is not None else None
        method = getattr(projects, "project", None) if projects is not None else None
        if not callable(method):
            return None
        return await gh.await_maybe(method(project_id))

    async def sync_config(self, request: Request) -> Response:
        method = request.method.upper()
        if method == "GET":
            return gh.json_response(await self._sync_config())
        if method not in ("PUT", "POST"):
            return gh.json_response({"error": "method not allowed"}, 405)
        from hhcortex.domain import models

        try:
            cfg = await gh.decode(request, models.SyncConfig)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if cfg.auto_sync_interval_sec <= 0:
            cfg.auto_sync_interval_sec = 300
        current = await self._sync_config()
        if current is not None:
            cfg.last_sync_at = current.last_sync_at
            cfg.last_sync_status = current.last_sync_status
            cfg.last_sync_error = current.last_sync_error
            cfg.playbook_seed_rev = current.playbook_seed_rev
        # TAPD workspace/iteration live on projects; sync_config keeps platform MCP + auto-sync only.
        cfg.tapd_workspace_id = ""
        cfg.tapd_iteration_id = ""
        await self._configure_sync(cfg)
        sync = self.sync
        start = getattr(sync, "start_auto_sync", None) if sync is not None else None
        if callable(start):
            await gh.await_maybe(start(self.repo))
        try:
            await self._put_sync_config(cfg)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(await self._sync_config())

    async def sync_now(self, request: Request) -> Response:
        cfg = await self._sync_config()
        await self._configure_sync(cfg)
        sync = self.sync
        store = self.repo

        async def _run() -> None:
            try:
                pull = getattr(sync, "pull_all", None) if sync is not None else None
                if callable(pull):
                    await gh.await_maybe(pull(store))
            except Exception:
                pass

        try:
            asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            pass
        return gh.json_response({"status": "started", "syncing": True})

    async def sync_logs(self, request: Request) -> Response:
        sync = self.sync
        logs = getattr(sync, "logs", None) if sync is not None else None
        values = await gh.await_maybe(logs()) if callable(logs) else []
        return gh.json_response(values)

    async def sync_status(self, request: Request) -> Response:
        sync = self.sync
        is_syncing = getattr(sync, "is_syncing", None) if sync is not None else None
        logs = getattr(sync, "logs", None) if sync is not None else None
        syncing = bool(await gh.await_maybe(is_syncing())) if callable(is_syncing) else False
        values = await gh.await_maybe(logs()) if callable(logs) else []
        payload = {
            "config": await self._sync_config(),
            "logs": values,
            "syncing": syncing,
        }
        return gh.json_response(payload)

    async def sync_create(self, request: Request) -> Response:
        try:
            data = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid sync create request"}, 400)
        try:
            issue_id = _str_field(data, "issueId")
            target = _str_field(data, "target")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if issue_id == "" or target == "":
            return gh.json_response({"error": "issueId and target are required"}, 400)
        issue = await self._issue(issue_id)
        if issue is None:
            return gh.json_response({"error": "issue not found"}, 404)
        if target in ("tapd", "gongfeng") and (getattr(issue, "tapd_id", "") or "").strip() != "":
            return gh.json_response(
                {"error": "该平台需求已手动关联 TAPD ID；如需新建外部单据，请先清空统计关联 ID"},
                409,
            )
        if target == "gongfeng" and getattr(issue, "repository_id", "") == "":
            project = await self._project(getattr(issue, "project_id", ""))
            if project is not None:
                issue.repository_id = getattr(project, "default_repository_id", "") or ""
        await self._configure_sync(await self._sync_config())
        sync = self.sync
        updated = None
        try:
            if target == "gongfeng":
                create = getattr(sync, "create_gongfeng_issue", None) if sync is not None else None
                if not callable(create):
                    raise RuntimeError("sync service is unavailable")
                updated = await gh.await_maybe(create(self.repo, issue))
            elif target == "tapd":
                create = getattr(sync, "create_tapd_story", None) if sync is not None else None
                if not callable(create):
                    raise RuntimeError("sync service is unavailable")
                updated = await gh.await_maybe(create(self.repo, issue))
            else:
                return gh.json_response({"error": "target must be gongfeng or tapd"}, 400)
        except Exception as exc:
            return gh.respond(exc)
        stored = None
        if updated is not None:
            stored = await self._issue(getattr(updated, "id", ""))
        if stored is None:
            stored = updated
        return gh.json_response(stored)


def get_sync_handlers(server: Any) -> SyncHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("sync")
    if existing is None:
        existing = SyncHandlers(server)
        handlers["sync"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_sync_handlers(server)
    server.get("/api/sync/config", h.sync_config)
    server.put("/api/sync/config", h.sync_config)
    server.post("/api/sync/config", h.sync_config)
    server.post("/api/sync/now", h.sync_now)
    server.get("/api/sync/logs", h.sync_logs)
    server.get("/api/sync/status", h.sync_status)
    server.post("/api/sync/create", h.sync_create)


__all__ = ["SyncHandlers", "get_sync_handlers", "register_routes"]