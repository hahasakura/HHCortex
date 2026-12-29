"""npm registry metadata, candidate selection and version ordering."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime
from typing import Any
from urllib.parse import quote

from .errors import ManagedCLIError
from .httpclient import RedirectRejected, open_response, read_limited
from .jsonutil import ZERO_TIME, ensure_utc, is_zero_time, parse_json_bytes, parse_time
from .models import PackageMetadata, Release
from .providers import (
    NPM_REGISTRY,
    OBSERVATION_WINDOW,
    PROVIDER_SPECS,
    valid_provider_version,
)

RELEASE_CANDIDATE_RC = "-rc."


def registry_url(pkg: str) -> str:
    """Return the npm registry URL with path escaping."""

    # net/url.PathEscape leaves unreserved characters plus $&+:=@ untouched and
    # escapes '/', which is exactly what npm scoped packages require.
    return NPM_REGISTRY + "/" + quote(pkg, safe="$&+:=@-_.~")


def valid_integrity(value: str) -> bool:
    if not isinstance(value, str) or not value.startswith("sha512-"):
        return False
    try:
        decoded = base64.b64decode(value[len("sha512-") :], validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) == 64


def compare_versions(a: str, b: str) -> int:
    a_core, sep_a, a_rc = a.partition(RELEASE_CANDIDATE_RC)
    b_core, sep_b, b_rc = b.partition(RELEASE_CANDIDATE_RC)
    if not sep_a:
        a_rc = ""
    if not sep_b:
        b_rc = ""
    left = a_core.split(".")
    right = b_core.split(".")
    while len(left) < 3:
        left.append("")
    while len(right) < 3:
        right.append("")
    for i in range(3):
        cmp_value = compare_version_number(left[i], right[i])
        if cmp_value != 0:
            return cmp_value
    if a_rc == b_rc:
        return 0
    if a_rc == "":
        return 1
    if b_rc == "":
        return -1
    return compare_version_number(a_rc, b_rc)


def compare_version_number(a: str, b: str) -> int:
    if len(a) != len(b):
        return len(a) - len(b)
    return (a > b) - (a < b)


compareVersions = compare_versions
validIntegrity = valid_integrity


def _parse_published(raw: Any) -> tuple[datetime, bool]:
    """Parse a raw ``time`` map value as a timestamp."""

    if isinstance(raw, datetime):
        while isinstance(raw, datetime):
            value = ensure_utc(raw)
            if is_zero_time(value):
                return value, False
            return value, True
        return ZERO_TIME, False
    if raw is None:
        return ZERO_TIME, False
    if not isinstance(raw, str):
        return ZERO_TIME, False
    try:
        value = parse_time(json.loads(raw) if raw.startswith('"') else raw)
    except (ValueError, TypeError):
        return ZERO_TIME, False
    if is_zero_time(value):
        return value, False
    return value, True


def mature_version(provider: str, metadata: PackageMetadata, upper: str, cutoff: datetime) -> str:
    cutoff = ensure_utc(cutoff)
    mature = ""
    allow_rc = RELEASE_CANDIDATE_RC in upper
    for version, entry in metadata.versions.items():
        if not allow_rc and RELEASE_CANDIDATE_RC in version:
            continue
        if not valid_provider_version(provider, version) or compare_versions(version, upper) > 0:
            continue
        if entry.deprecated != "":
            continue
        published, ok = _parse_published(metadata.times.get(version))
        if not ok or published > cutoff:
            continue
        if mature == "" or compare_versions(version, mature) > 0:
            mature = version
    return mature


matureVersion = mature_version


def parse_metadata(data: bytes) -> PackageMetadata:
    try:
        obj = parse_json_bytes(data)
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    if obj is None:
        return PackageMetadata()
    if not isinstance(obj, dict):
        raise ValueError("package metadata must be a JSON object")
    return PackageMetadata.from_dict(obj)


async def fetch_package_metadata(manager: Any, pkg: str) -> PackageMetadata:
    endpoint = registry_url(pkg)
    headers = {"Accept": "application/json"}
    try:
        response = await open_response(
            manager.Client,
            "GET",
            endpoint,
            headers=headers,
            check_redirect=getattr(manager, "CheckRedirect", None),
        )
    except RedirectRejected as exc:
        raise ManagedCLIError(f"fetch package metadata: {exc}") from exc
    except Exception as exc:
        raise ManagedCLIError(f"fetch package metadata: {exc}") from exc
    try:
        if response.status_code != 200:
            await response.aclose()
            raise ManagedCLIError(f"package metadata HTTP {response.status_code}")
        const_limit = 64 << 20
        data = await read_limited(response, const_limit)
    except ManagedCLIError:
        raise
    except Exception as exc:
        raise ManagedCLIError(str(exc)) from exc
    if len(data) > const_limit:
        raise ManagedCLIError("package metadata exceeds size limit")
    try:
        return parse_metadata(data)
    except Exception as exc:
        raise ManagedCLIError(f"invalid package metadata: {exc}") from exc


async def candidate(manager: Any, provider: str) -> Release:
    spec = PROVIDER_SPECS[provider]
    if spec.package == "":
        from .vendor import vendor_candidate

        return await vendor_candidate(manager, provider)
    metadata = await fetch_package_metadata(manager, spec.package)
    version = metadata.tags.get("latest", "")
    if metadata.name != spec.package or not valid_provider_version(provider, version):
        raise ManagedCLIError("registry did not provide the expected package and a supported release version")
    now = ensure_utc(manager.Now())
    mature = mature_version(provider, metadata, version, now - OBSERVATION_WINDOW)
    if mature != "":
        version = mature
    entry = metadata.versions.get(version)
    if entry is None or entry.name != spec.package or entry.version != version:
        raise ManagedCLIError("release missing or inconsistent in registry metadata")
    if entry.deprecated != "":
        raise ManagedCLIError("candidate release is deprecated")
    if not valid_integrity(entry.dist.integrity):
        raise ManagedCLIError("candidate requires a valid SHA512 package integrity value")
    published, ok = _parse_published(metadata.times.get(version))
    if not ok:
        raise ManagedCLIError("candidate release has no valid publication time")
    result = Release(
        name=entry.name,
        version=entry.version,
        deprecated=entry.deprecated,
        dist=type(entry.dist)(integrity=entry.dist.integrity),
        artifact=entry.artifact,
        published=published,
    )
    return result


__all__ = [
    "candidate",
    "compareVersions",
    "compare_version_number",
    "compare_versions",
    "fetch_package_metadata",
    "matureVersion",
    "mature_version",
    "parse_metadata",
    "registry_url",
    "validIntegrity",
    "valid_integrity",
]