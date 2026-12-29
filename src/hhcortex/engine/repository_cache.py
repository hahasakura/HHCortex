"""Host repository cache clone helper."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


async def clone_from_repository_cache(ctx, workspace: str, repository, branch: str, options):
    try:
        from hhcortex.gitwork import repository_cache as cache
    except Exception:
        return False, None
    try:
        root = cache.repository_cache_from(ctx)
        remote = (repository.clone_url or "").strip()
        if remote == "" or (branch or "").strip() == "" or cache.repository_cache_path(root, repository.repository_id) == "":
            return False, None
        watch = None
        try:
            import procwatch  # type: ignore

            if hasattr(procwatch, "Options"):
                watch = procwatch.Options()
        except Exception:
            watch = None
        try:
            await cache.clone_from_repository_cache(
                ctx, root, repository.repository_id, remote, branch, workspace, options, watch
            )
        except Exception as err:
            if getattr(err, "stopped", False) or _ctx_done(ctx):
                return False, err
            logger.warning(
                "repository %s: repository cache unavailable, cloning from origin: %s",
                repository.repository_id,
                err,
            )
            return False, None
        return True, None
    except Exception as err:
        if getattr(err, "stopped", False) or _ctx_done(ctx):
            return False, err
        return False, None


def _ctx_done(ctx) -> bool:
    if ctx is None:
        return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


cloneFromRepositoryCache = clone_from_repository_cache


class RepositoryCacheMixin:
    pass


__all__ = ["RepositoryCacheMixin", "cloneFromRepositoryCache", "clone_from_repository_cache"]