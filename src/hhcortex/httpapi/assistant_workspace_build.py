"""Docker build progress streaming for workspace tools."""

from __future__ import annotations

import datetime as dt
from typing import Any

ASSISTANT_DOCKER_BUILD_TOOL = "workspace_docker_build"


def _emit(session: Any, channel: str, event: Any) -> None:
    notify = getattr(session, "notify", None) or getattr(session, "Notify", None)
    if callable(notify):
        notify(channel, event)


def _observer(ctx: Any) -> Any:
    if isinstance(ctx, dict):
        return ctx.get("docker_build_progress")
    return getattr(ctx, "docker_build_progress", None)


def _with_observer(ctx: Any, observer: Any) -> Any:
    try:
        from hhcortex import runtime

        with_progress = getattr(runtime, "with_docker_build_progress", None) or getattr(
            runtime, "WithDockerBuildProgress", None
        )
        if callable(with_progress):
            return with_progress(ctx, observer)
    except Exception:
        pass
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["docker_build_progress"] = observer
        return out
    try:
        ctx.docker_build_progress = observer
    except Exception:
        pass
    return ctx


def with_assistant_docker_build_progress(ctx: Any, session: Any) -> Any:
    notify = getattr(session, "notify", None) or getattr(session, "Notify", None)
    if not callable(notify) or _observer(ctx) is not None:
        return ctx

    def _on_progress(update: Any) -> None:
        if isinstance(ctx, dict) and callable(ctx.get("err")):
            try:
                if ctx["err"]() is not None:
                    return
            except Exception:
                pass
        update_id = str(getattr(update, "id", "") or "")
        if not update_id:
            return
        ident = "docker-build-" + update_id
        at = dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")
        if bool(getattr(update, "done", False)):
            event = {"kind": "toolDone", "id": ident, "at": at, "failed": bool(getattr(update, "failed", False))}
            _emit(session, "thought", event)
            return
        event = {
            "kind": "tool",
            "tool": ASSISTANT_DOCKER_BUILD_TOOL,
            "id": ident,
            "at": at,
            "detail": str(getattr(update, "step", "") or ""),
        }
        _emit(session, "thought", event)

    return _with_observer(ctx, _on_progress)


class AssistantWorkspaceBuildMixin:
    """Workspace build progress helpers attached to AssistantHandlers."""

    def with_assistant_docker_build_progress(self, ctx: Any, session: Any) -> Any:
        return with_assistant_docker_build_progress(ctx, session)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ASSISTANT_DOCKER_BUILD_TOOL",
    "AssistantWorkspaceBuildMixin",
    "register_routes",
    "with_assistant_docker_build_progress",
]