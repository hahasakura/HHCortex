"""Scheduled asset grant helpers."""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Any


@dataclass
class ScheduledAssets:
    project_id: str = ""
    version: Any = None


_ASSETS: contextvars.ContextVar[ScheduledAssets | None] = contextvars.ContextVar(
    "hhcortex_scheduled_assets", default=None
)


def with_scheduled_assets(ctx: Any, assets: ScheduledAssets) -> Any:
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["scheduled_assets"] = assets
        return out
    _ASSETS.set(assets)
    return ctx


def scheduled_assets_from(ctx: Any = None) -> ScheduledAssets:
    if isinstance(ctx, dict):
        value = ctx.get("scheduled_assets")
        if isinstance(value, ScheduledAssets):
            return value
        if isinstance(value, dict):
            return ScheduledAssets(
                project_id=str(value.get("project_id", value.get("projectId", "")) or ""),
                version=value.get("version"),
            )
        return ScheduledAssets()
    return _ASSETS.get() or ScheduledAssets()


def same_schedule_reference_ids(a: list[Any] | None, b: list[Any] | None) -> bool:
    left = list(a or [])
    right = list(b or [])
    if len(left) != len(right):
        return False
    for x, y in zip(left, right):
        xt = getattr(x, "type", x.get("type", "") if isinstance(x, dict) else "")
        yt = getattr(y, "type", y.get("type", "") if isinstance(y, dict) else "")
        xid = getattr(x, "id", x.get("id", "") if isinstance(x, dict) else "")
        yid = getattr(y, "id", y.get("id", "") if isinstance(y, dict) else "")
        if xt != yt or xid != yid:
            return False
    return True


def _version_id(version: Any) -> str:
    if version is None:
        return ""
    if isinstance(version, dict):
        return str(version.get("id", "") or "")
    return str(getattr(version, "id", "") or "")


def _version_has_asset(version: Any, typ: str, asset_id: str) -> bool:
    if version is None:
        return False
    fn = getattr(version, "has_asset", None)
    if callable(fn):
        return bool(fn(typ, asset_id))
    if isinstance(version, dict):
        for key in ("assets", "references"):
            values = version.get(key)
            if isinstance(values, dict):
                items = values.get(typ, [])
            elif isinstance(values, list):
                items = values
            else:
                continue
            for item in items:
                if isinstance(item, dict) and str(item.get("type", typ)) == typ and str(item.get("id", "")) == asset_id:
                    return True
                if getattr(item, "type", typ) == typ and str(getattr(item, "id", "")) == asset_id:
                    return True
        return False
    return False


async def _validate_shared_schedule_assets(handler: Any, version: Any) -> Any:
    from . import gin_helpers as gh

    repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
    assistant = getattr(repo, "assistant", None) if repo is not None else None
    for target in (repo, assistant):
        if target is None:
            continue
        fn = getattr(target, "validate_shared_schedule_assets", None)
        if callable(fn):
            return await gh.await_maybe(fn(version))
    return None


class AssistantScheduleAssetsMixin:
    async def validate_scheduled_assets(self, ctx: Any, project_id: str) -> None:
        scope = scheduled_assets_from(ctx)
        if _version_id(scope.version) == "":
            return
        if scope.project_id != project_id:
            raise ValueError("共享任务引用授权不属于当前项目")
        error = await _validate_shared_schedule_assets(self, scope.version)
        if isinstance(error, Exception):
            raise error
        if isinstance(error, str) and error:
            raise ValueError(error)


def scheduled_asset_read(ctx: Any, project_id: str, operation: str, asset_id: str) -> bool:
    scope = scheduled_assets_from(ctx)
    if scope.project_id != project_id or _version_id(scope.version) == "":
        return False
    typ = {"agents_get": "agent", "workflows_get": "sop"}.get(operation, "")
    return typ != "" and _version_has_asset(scope.version, typ, asset_id)


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "AssistantScheduleAssetsMixin",
    "ScheduledAssets",
    "register_routes",
    "same_schedule_reference_ids",
    "scheduled_asset_read",
    "scheduled_assets_from",
    "with_scheduled_assets",
]