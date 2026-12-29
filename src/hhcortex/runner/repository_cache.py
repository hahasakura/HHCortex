"""Host repository cache checkout fallback."""

from __future__ import annotations

import logging

from hhcortex.domain.models import RunnerRepository
from hhcortex.gitwork.auth import redact

log = logging.getLogger(__name__)


async def clone_from_repository_cache(ctx, workspace: str, repo: RunnerRepository, options, watch) -> tuple[bool, BaseException | None, str]:
    """Return (handled, error, log_line) for a repository cache checkout."""
    from hhcortex.gitwork.repository_cache import (
        clone_from_repository_cache as _clone,
    )
    from hhcortex.gitwork.repository_cache import (
        repository_cache_from,
        repository_cache_path,
    )

    root = repository_cache_from(ctx)
    if not (repo.ref or "").strip() or not repository_cache_path(root, repo.repository_id):
        return False, None, ""
    try:
        await _clone(
            ctx,
            root,
            repo.repository_id,
            (repo.clone_url or "").strip(),
            repo.ref,
            workspace,
            options,
            watch,
        )
    except Exception as err:
        if _stopped(err) or _ctx_done(ctx):
            return False, err, ""
        detail = redact(str(err), repo.git_token) if repo.git_token else str(err)
        line = f"runner checkout: repository cache of {repo.repository_id} unavailable, cloning from origin: {detail}"
        log.warning(line)
        return False, None, line
    return True, None, ""


def _ctx_done(ctx) -> bool:
    try:
        return bool(ctx is not None and ctx.cancelled())
    except Exception:
        return False


def _stopped(err: BaseException) -> bool:
    try:
        from hhcortex import procwatch

        fn = getattr(procwatch, "Stopped", None) or getattr(procwatch, "stopped", None)
        if callable(fn):
            return bool(fn(err))
    except Exception:
        pass
    name = type(err).__name__.lower()
    return "stop" in name or "cancel" in name


__all__ = ["clone_from_repository_cache"]