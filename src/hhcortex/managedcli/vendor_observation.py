"""Vendor release observation retention across channel changes."""

from __future__ import annotations

from typing import Any

from .errors import ManagedCLIError
from .gates import blocked_by_rollback, newer_release
from .jsonutil import ensure_utc, is_zero_time
from .models import Dist, Installation, Release, State, VendorArtifact, VendorObservation
from .providers import OBSERVATION_WINDOW, valid_provider_version
from .registry import valid_integrity
from .vendor import agy_archive_url, cursor_archive_url, valid_cursor_etag

MAX_VENDOR_OBSERVATIONS = 8
maxVendorObservations = MAX_VENDOR_OBSERVATIONS


def observe_vendor_release(candidate: Release) -> VendorObservation:
    artifact = candidate.artifact or VendorArtifact()
    return VendorObservation(
        version=candidate.version,
        published=candidate.published,
        url=artifact.url,
        etag=artifact.etag,
        integrity=candidate.dist.integrity,
    )


observeVendorRelease = observe_vendor_release


def observation_release(observation: VendorObservation, provider: str) -> Release | None:
    if is_zero_time(observation.published) or not valid_provider_version(provider, observation.version):
        return None
    if provider == "cursor":
        if (
            observation.url != cursor_archive_url(observation.version)
            or not valid_cursor_etag(observation.etag)
            or observation.integrity != ""
        ):
            return None
    elif provider == "agy":
        try:
            agy_archive_url(observation.url, observation.version)
        except ManagedCLIError:
            return None
        if not valid_integrity(observation.integrity) or observation.etag != "":
            return None
    else:
        return None
    return Release(
        version=observation.version,
        published=observation.published,
        dist=Dist(integrity=observation.integrity),
        artifact=VendorArtifact(url=observation.url, etag=observation.etag),
    )


def observationRelease(observation: VendorObservation, provider: str) -> Release | None:
    return observation_release(observation, provider)


async def observe_vendor_releases(manager: Any, state: State, provider: str, latest: Release) -> Release:
    installed: Installation = state.current.get(provider) or Installation()
    now = ensure_utc(manager.Now())
    cutoff = now - OBSERVATION_WINDOW

    def is_upgrade(candidate: Release) -> bool:
        return not blocked_by_rollback(state, provider, candidate) and (
            installed.version == ""
            or newer_release(provider, candidate, installed.version, installed.published_at)
        )

    previous = state.vendor_observations.get(provider, [])
    if not is_upgrade(latest):
        if len(previous) > 0:
            state.vendor_observations.pop(provider, None)
            await manager.save(state)
        return latest

    retained: list[VendorObservation] = []
    selected = latest
    latest_published = ensure_utc(latest.published)
    for observation in previous:
        seen = observation_release(observation, provider)
        if seen is None or not is_upgrade(seen):
            continue
        if not newer_release(provider, latest, seen.version, seen.published):
            continue
        if len(retained) < MAX_VENDOR_OBSERVATIONS - 2:
            retained.append(observation)
        if (
            latest_published > cutoff
            and ensure_utc(seen.published) <= cutoff
            and (
                selected.version == latest.version
                or newer_release(provider, seen, selected.version, selected.published)
            )
        ):
            selected = seen
    if selected.version != latest.version and not any(
        obs.version == selected.version for obs in retained
    ):
        retained.append(observe_vendor_release(selected))
    retained.append(observe_vendor_release(latest))
    if previous != retained:
        state.vendor_observations[provider] = retained
        if await manager.save(state):
            pass
    return selected


observeVendorReleases = observe_vendor_releases

__all__ = [
    "MAX_VENDOR_OBSERVATIONS",
    "maxVendorObservations",
    "observationRelease",
    "observation_release",
    "observeVendorRelease",
    "observeVendorReleases",
    "observe_vendor_release",
    "observe_vendor_releases",
]