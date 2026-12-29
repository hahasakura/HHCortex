"""Data records for managed CLI JSON wire formats."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .jsonutil import ZERO_TIME, format_time, parse_time


@dataclass
class Installation:
    version: str = ""
    binary: str = ""
    integrity: str = ""
    published_at: datetime | None = None
    installed_at: datetime = ZERO_TIME

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "version": self.version,
            "binary": self.binary,
        }
        if self.integrity:
            out["integrity"] = self.integrity
        if self.published_at is not None:
            out["publishedAt"] = format_time(self.published_at)
        out["installedAt"] = format_time(self.installed_at)
        return out

    @classmethod
    def from_dict(cls, data: Any) -> Installation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("managed CLI installation must be a JSON object")
        published_raw = data.get("publishedAt")
        published = None if published_raw is None else parse_time(published_raw)
        installed = parse_time(data.get("installedAt")) if "installedAt" in data else ZERO_TIME
        return cls(
            version=str(data.get("version", "")) if data.get("version") is not None else "",
            binary=str(data.get("binary", "")) if data.get("binary") is not None else "",
            integrity=str(data.get("integrity", "")) if data.get("integrity") is not None else "",
            published_at=published,
            installed_at=installed,
        )


class Inventory(dict[str, Installation]):
    def binary_for(self, provider: str) -> tuple[str, bool]:
        installation = self.get(provider)
        if installation is None:
            return "", False
        return installation.binary, installation.binary != ""

    @classmethod
    def from_dict(cls, data: Any) -> Inventory:
        if data is None:
            raise ValueError("managed CLI inventory must be a JSON object")
        if not isinstance(data, dict):
            raise ValueError("managed CLI inventory must be a JSON object")
        return cls({str(key): Installation.from_dict(value) for key, value in data.items()})


@dataclass
class VendorArtifact:
    url: str = ""
    etag: str = ""


@dataclass
class Dist:
    integrity: str = ""


@dataclass
class Release:
    name: str = ""
    version: str = ""
    deprecated: str = ""
    dist: Dist = field(default_factory=Dist)
    artifact: VendorArtifact | None = None
    published: datetime = ZERO_TIME

    def identity(self) -> str:
        if self.artifact is not None and self.dist.integrity == "":
            return "etag:" + self.artifact.etag
        return self.dist.integrity

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "deprecated": self.deprecated,
            "dist": {"integrity": self.dist.integrity},
        }

    @classmethod
    def from_dict(cls, data: Any) -> Release:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("release must be a JSON object")
        dist_data = data.get("dist")
        integrity = ""
        if isinstance(dist_data, dict):
            raw = dist_data.get("integrity")
            if isinstance(raw, str):
                integrity = raw
        return cls(
            name=str(data.get("name", "")) if data.get("name") is not None else "",
            version=str(data.get("version", "")) if data.get("version") is not None else "",
            deprecated=str(data.get("deprecated", "")) if data.get("deprecated") is not None else "",
            dist=Dist(integrity=integrity),
        )


@dataclass
class PackageMetadata:
    name: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    versions: dict[str, Release] = field(default_factory=dict)
    times: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        times: dict[str, Any] = {}
        for key, value in self.times.items():
            if isinstance(value, datetime):
                times[key] = format_time(value)
            else:
                times[key] = value
        return {
            "name": self.name,
            "dist-tags": self.tags,
            "versions": {key: value.to_dict() for key, value in self.versions.items()},
            "time": times,
        }

    @classmethod
    def from_dict(cls, data: Any) -> PackageMetadata:
        if not isinstance(data, dict):
            raise ValueError("package metadata must be a JSON object")
        tags_raw = data.get("dist-tags")
        tags: dict[str, str] = {}
        if isinstance(tags_raw, dict):
            for key, value in tags_raw.items():
                if isinstance(value, str):
                    tags[str(key)] = value
        versions_raw = data.get("versions")
        versions: dict[str, Release] = {}
        if isinstance(versions_raw, dict):
            for key, value in versions_raw.items():
                versions[str(key)] = Release.from_dict(value)
        times_raw = data.get("time")
        times: dict[str, Any] = {}
        if isinstance(times_raw, dict):
            for key, value in times_raw.items():
                times[str(key)] = value
        return cls(
            name=str(data.get("name", "")) if data.get("name") is not None else "",
            tags=tags,
            versions=versions,
            times=times,
        )


@dataclass
class VendorObservation:
    version: str = ""
    published: datetime = ZERO_TIME
    url: str = ""
    etag: str = ""
    integrity: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "version": self.version,
            "published": format_time(self.published),
            "url": self.url,
        }
        if self.etag:
            out["etag"] = self.etag
        if self.integrity:
            out["integrity"] = self.integrity
        return out

    @classmethod
    def from_dict(cls, data: Any) -> VendorObservation:
        if not isinstance(data, dict):
            raise ValueError("vendor observation must be a JSON object")
        return cls(
            version=str(data.get("version", "")) if data.get("version") is not None else "",
            published=parse_time(data.get("published")) if "published" in data else ZERO_TIME,
            url=str(data.get("url", "")) if data.get("url") is not None else "",
            etag=str(data.get("etag", "")) if data.get("etag") is not None else "",
            integrity=str(data.get("integrity", "")) if data.get("integrity") is not None else "",
        )


@dataclass
class State:
    last_check: datetime = ZERO_TIME
    candidates: Inventory = field(default_factory=Inventory)
    current: Inventory = field(default_factory=Inventory)
    previous: Inventory = field(default_factory=Inventory)
    rejected: dict[str, str] = field(default_factory=dict)
    vendor_observations: dict[str, list[VendorObservation]] = field(default_factory=dict)
    updated_at: datetime = ZERO_TIME

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "lastCheck": format_time(self.last_check),
            "candidates": self.candidates,
            "current": self.current,
            "previous": self.previous,
        }
        if self.rejected:
            out["rejected"] = self.rejected
        if self.vendor_observations:
            out["vendorObservations"] = {
                provider: [item.to_dict() for item in items]
                for provider, items in self.vendor_observations.items()
            }
        out["updatedAt"] = format_time(self.updated_at)
        return out

    @classmethod
    def from_dict(cls, data: Any) -> State:
        if data is None:
            raise ValueError("managed CLI state must be a JSON object")
        if not isinstance(data, dict):
            raise ValueError("managed CLI state must be a JSON object")
        candidates = Inventory.from_dict(data["candidates"]) if data.get("candidates") is not None else Inventory()
        current = Inventory.from_dict(data["current"]) if data.get("current") is not None else Inventory()
        previous = Inventory.from_dict(data["previous"]) if data.get("previous") is not None else Inventory()
        rejected_raw = data.get("rejected")
        rejected: dict[str, str] = {}
        if isinstance(rejected_raw, dict):
            for key, value in rejected_raw.items():
                if isinstance(value, str):
                    rejected[str(key)] = value
        observations_raw = data.get("vendorObservations")
        observations: dict[str, list[VendorObservation]] = {}
        if isinstance(observations_raw, dict):
            for provider, items in observations_raw.items():
                if not isinstance(items, list):
                    continue
                observations[str(provider)] = [VendorObservation.from_dict(item) for item in items]
        return cls(
            last_check=parse_time(data.get("lastCheck")) if "lastCheck" in data else ZERO_TIME,
            candidates=candidates,
            current=current,
            previous=previous,
            rejected=rejected,
            vendor_observations=observations,
            updated_at=parse_time(data.get("updatedAt")) if "updatedAt" in data else ZERO_TIME,
        )


@dataclass
class ProviderResult:
    provider: str = ""
    from_: str = ""
    to: str = ""
    status: str = ""
    message: str = ""
    validation: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
        }
        if self.from_:
            out["from"] = self.from_
        if self.to:
            out["to"] = self.to
        out["status"] = self.status
        if self.message:
            out["message"] = self.message
        if self.validation:
            out["validation"] = self.validation
        return out


@dataclass
class Report:
    action: str = ""
    started_at: datetime = ZERO_TIME
    finished_at: datetime = ZERO_TIME
    results: list[ProviderResult] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "action": self.action,
            "startedAt": format_time(self.started_at),
            "finishedAt": format_time(self.finished_at),
            "results": [result.to_dict() for result in self.results],
        }
        if self.error:
            out["error"] = self.error
        return out