"""Synchronous shared generation slot tracking."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

_DIRECT_GENERATIONS: set[str] = set()


def generation_executing_here(server: Any, generation_id: str) -> bool:
    if not generation_id:
        return False
    live = getattr(server, "assistant_live_generations", None)
    if isinstance(live, dict) and generation_id in live:
        return True
    return generation_id in _DIRECT_GENERATIONS


class AssistantDirectGenerationMixin:
    """Direct shared generation helpers attached to AssistantHandlers."""

    async def claim_direct_shared_generation(
        self,
        ctx: Any,
        req: Any,
        owner_id: int,
        actor: Any,
        cancel: Any,
    ) -> tuple[Any, Any, Any, Exception | None]:
        from hhcortex.domain import models as domain_models

        get = lambda obj, name, default="": obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)
        generation = domain_models.AssistantGeneration(
            id=uuid.uuid4().hex,
            session_id=str(get(req, "session_id", get(req, "sessionId", "")) or ""),
            user_id=owner_id,
            actor_id=int(get(actor, "id", 0) or 0),
            actor_name=str(get(actor, "login_name", get(actor, "loginName", "")) or ""),
            project_id=str(get(req, "project_id", get(req, "projectId", "")) or ""),
            status="running",
            started_at=time.time(),
        )
        pending = domain_models.AssistantSession(
            id=generation.session_id,
            shared=True,
            project_id=generation.project_id,
            model=str(get(req, "model", "") or ""),
            effort=str(get(req, "effort", "") or ""),
            run_id=str(get(req, "run_id", get(req, "runId", "")) or ""),
            messages=list(get(req, "messages", []) or []),
        )
        repo = getattr(self, "repo", None) or getattr(self, "store", None)
        begin = getattr(repo, "begin_assistant_generation", None) if repo is not None else None
        if begin is None:
            return generation, None, None, None
        try:
            from . import gin_helpers as gh

            await gh.await_maybe(begin(generation, pending))
        except Exception as exc:
            return generation, None, None, exc
        from .assistant_diagnostics import AssistantDiagnosticsCollector

        diagnostics = AssistantDiagnosticsCollector(generation)
        _DIRECT_GENERATIONS.add(generation.id)
        stop_event = asyncio.Event()

        async def _watch() -> None:
            ticker = 0.5
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=ticker)
                    return
                except TimeoutError:
                    pass
                peek = getattr(repo, "peek_assistant_generation", None)
                if peek is None:
                    continue
                try:
                    current = await gh.await_maybe(peek(owner_id, generation.session_id))
                except Exception:
                    continue
                if not current:
                    continue
                try:
                    diagnostics.terminate("GENERATION_SUPERSEDED", "当前轮次记录已被替换或移除", actor)
                except TypeError:
                    diagnostics.terminate("GENERATION_SUPERSEDED", "当前轮次记录已被替换或移除")
                if callable(cancel):
                    cancel()
                return

        task = asyncio.create_task(_watch())

        def finish(completed: bool) -> None:
            stop_event.set()
            task.cancel()
            _DIRECT_GENERATIONS.discard(generation.id)
            generation.status = "completed" if completed else "failed"
            getattr(generation, "status", None)
            snapshot = diagnostics.snapshot(generation)
            checkpoint = getattr(repo, "checkpoint_assistant_generation", None)
            if checkpoint is not None:
                try:
                    result = checkpoint(generation, snapshot)
                    if asyncio.iscoroutine(result):
                        # Best-effort: schedule if no loop available.
                        try:
                            asyncio.get_running_loop().create_task(result)
                        except RuntimeError:
                            pass
                except Exception:
                    pass

        return generation, diagnostics, finish, None


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = ["AssistantDirectGenerationMixin", "generation_executing_here", "register_routes"]