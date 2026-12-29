"""Release ordering and rollback gate helpers shared by updater/vendor code."""

from __future__ import annotations

from datetime import datetime

from .jsonutil import ensure_utc, is_zero_time
from .models import Release, State
from .providers import valid_provider_version
from .registry import compare_versions


def newer_release(
    provider: str,
    candidate: Release,
    from_version: str,
    published: datetime | None,
) -> bool:
    if candidate.version == from_version:
        return False
    if provider == "cursor":
        candidate_date = candidate.version[:10]
        current_date = from_version[:10]
        if candidate_date != current_date:
            return candidate_date > current_date
        if published is None:
            return False
        current_published = ensure_utc(published)
        if is_zero_time(current_published):
            return False
        return ensure_utc(candidate.published) > current_published
    return compare_versions(candidate.version, from_version) > 0


newerRelease = newer_release


def blocked_by_rollback(state: State, provider: str, candidate: Release) -> bool:
    rejected = state.rejected.get(provider, "")
    if rejected == "":
        return False
    if not valid_provider_version(provider, rejected):
        return True
    published: datetime | None = None
    previous = state.previous.get(provider)
    if previous is not None and previous.version == rejected:
        published = previous.published_at
    return not newer_release(provider, candidate, rejected, published)


blockedByRollback = blocked_by_rollback

__all__ = ["blockedByRollback", "blocked_by_rollback", "newerRelease", "newer_release"]