"""Platform latest-release check and cache."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .studio import STUDIO_RELEASE_VERSION_RE

PLATFORM_GITHUB_RELEASE_API = "https://api.github.com/repos/Tencent/HHCortex/releases/latest"
PLATFORM_GITHUB_RELEASE_PAGE = "https://github.com/Tencent/HHCortex/releases/tag/"

platformGitHubReleaseAPI = PLATFORM_GITHUB_RELEASE_API
platformGitHubReleasePage = PLATFORM_GITHUB_RELEASE_PAGE

_RELEASE_BODY_LIMIT = 512 << 10


@dataclass
class PlatformRelease:
    version: str = ""
    date: str = ""
    url: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"version": self.version, "url": self.url}
        if self.date:
            out["date"] = self.date
        return out

    def is_empty(self) -> bool:
        return self.version == "" and self.date == "" and self.url == ""


class PlatformReleaseCache:
    def __init__(self, client: Any = None, *, now: Any = None) -> None:
        self.lock = threading.Lock()
        self.client = client
        self.release = PlatformRelease()
        self.until = 0.0
        self.refreshing = False
        self._now = now or time.time

    @property
    def _clock(self) -> float:
        return float(self._now())

    async def latest(self) -> tuple[PlatformRelease, bool]:
        with self.lock:
            latest = PlatformRelease(self.release.version, self.release.date, self.release.url)
            start_refresh = not self.refreshing and self._clock >= self.until
            if start_refresh:
                self.refreshing = True
            checking = self.refreshing
        if start_refresh:
            asyncio.create_task(self.refresh())
        return latest, checking

    async def refresh(self) -> None:
        latest = await fetch_platform_release(self.client, PLATFORM_GITHUB_RELEASE_API)
        with self.lock:
            self.refreshing = False
            if latest.version == "":
                self.until = self._clock + 15 * 60
                return
            self.release = latest
            self.until = self._clock + 6 * 60 * 60


platformReleases = PlatformReleaseCache()


async def fetch_platform_release(client: Any, endpoint: str) -> PlatformRelease:
    if client is None:
        try:
            import httpx

            client = httpx.AsyncClient(timeout=4.0, follow_redirects=False)
            owns_client = True
        except Exception:
            return PlatformRelease()
    else:
        owns_client = False
    try:
        kwargs: dict[str, Any] = {
            "headers": {
                "Accept": "application/vnd.github+json",
                "User-Agent": "HHCortex release check",
            }
        }
        try:
            response = await client.get(endpoint, follow_redirects=False, **kwargs)
        except TypeError:
            response = await client.get(endpoint, **kwargs)
    except Exception:
        return PlatformRelease()
    finally:
        if owns_client:
            close = getattr(client, "aclose", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass
    if getattr(response, "status_code", 0) != 200:
        return PlatformRelease()
    raw = getattr(response, "content", b"") or b""
    try:
        import json

        payload = json.loads(raw[:_RELEASE_BODY_LIMIT].decode("utf-8"))
    except Exception:
        return PlatformRelease()
    if not isinstance(payload, dict):
        return PlatformRelease()
    tag = str(payload.get("tag_name") or "")
    draft = bool(payload.get("draft"))
    prerelease = bool(payload.get("prerelease"))
    if draft or prerelease or not is_stable_platform_release(tag):
        return PlatformRelease()
    result = PlatformRelease(version=tag, url=PLATFORM_GITHUB_RELEASE_PAGE + tag)
    published = payload.get("published_at")
    if published is not None:
        if not isinstance(published, str):
            return PlatformRelease()
        try:
            parsed = datetime.fromisoformat(published.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            if parsed.year > 1:
                result.date = parsed.astimezone(UTC).strftime("%Y-%m-%d")
        except ValueError:
            return PlatformRelease()
    return result


def is_stable_platform_release(version: str) -> bool:
    return bool(STUDIO_RELEASE_VERSION_RE.match(version or "")) and "-" not in (version or "")


def platform_release_is_newer(current: str, latest: str) -> bool:
    if not STUDIO_RELEASE_VERSION_RE.match(current or "") or not is_stable_platform_release(latest):
        return False
    base, _, prerelease = (current or "").partition("-")
    current_parts = base[1:].split(".")
    latest_parts = latest[1:].split(".")
    for index, current_part in enumerate(current_parts):
        if index >= len(latest_parts):
            break
        a = latest_parts[index].lstrip("0")
        b = current_part.lstrip("0")
        if len(a) != len(b):
            return len(a) > len(b)
        if a != b:
            return a > b
    return bool(prerelease)


__all__ = [
    "PLATFORM_GITHUB_RELEASE_API",
    "PLATFORM_GITHUB_RELEASE_PAGE",
    "PlatformRelease",
    "PlatformReleaseCache",
    "fetch_platform_release",
    "is_stable_platform_release",
    "platformGitHubReleaseAPI",
    "platformGitHubReleasePage",
    "platformReleases",
    "platform_release_is_newer",
]