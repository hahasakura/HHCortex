"""Vendor-hosted CLI releases (Cursor and Antigravity)."""

from __future__ import annotations

import asyncio
import base64
import email.utils
import hashlib
import os
import platform
import posixpath
import re
import sys
import tempfile
from datetime import datetime
from typing import Any
from urllib.parse import SplitResult, urlsplit

import httpx

from .errors import ManagedCLIError
from .httpclient import RedirectRejected, open_response, read_limited
from .jsonutil import ensure_utc, is_zero_time, parse_json_bytes
from .models import Release, VendorArtifact
from .providers import PROVIDER_SPECS, valid_provider_version
from .vendor_archive import extract_vendor_archive

CURSOR_INSTALLER_URL = "https://cursor.com/install"
AGY_RELEASE_ORIGIN = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
AGY_STORAGE_PREFIX = "/antigravity-public/antigravity-cli/"
MAX_VENDOR_ARCHIVE = 512 << 20
VENDOR_COMMAND_TIMEOUT = 10 * 60.0

cursorInstallerURL = CURSOR_INSTALLER_URL
agyReleaseOrigin = AGY_RELEASE_ORIGIN
agyStoragePrefix = AGY_STORAGE_PREFIX
maxVendorArchive = MAX_VENDOR_ARCHIVE


def _detect_goos() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("win"):
        return "windows"
    return sys.platform


def _detect_goarch() -> str:
    machine = platform.machine().lower()
    return {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "i386": "386",
        "i686": "386",
        "x86": "386",
    }.get(machine, machine or "unknown")


# Kept as module attributes so tests can substitute a target platform explicitly.
GOOS = _detect_goos()
GOARCH = _detect_goarch()

CURSOR_DOWNLOAD_LINE = re.compile(
    r'(?m)^DOWNLOAD_URL="https://downloads\.cursor\.com/lab/([^/"\r\n]+)/\$\{OS\}/\$\{ARCH\}/agent-cli-package\.tar\.gz"\r?$'
)
cursorDownloadLine = CURSOR_DOWNLOAD_LINE


def cursor_archive_url(version: str) -> str:
    arch = GOARCH
    if arch == "amd64":
        arch = "x64"
    return f"https://downloads.cursor.com/lab/{version}/{GOOS}/{arch}/agent-cli-package.tar.gz"


cursorArchiveURL = cursor_archive_url


def valid_cursor_etag(tag: str) -> bool:
    return 3 <= len(tag) <= 128 and tag.startswith('"') and tag.endswith('"')


validCursorETag = valid_cursor_etag


def _go_path_clean(path: str) -> str:
    if path == "":
        return "."
    cleaned = posixpath.normpath(path)
    while cleaned.startswith("//"):
        cleaned = cleaned[1:]
    return cleaned


def agy_archive_url(raw: str, version: str) -> SplitResult:
    if not isinstance(raw, str) or not raw.startswith("https://"):
        raise ManagedCLIError("invalid Antigravity release archive URL")
    try:
        artifact = urlsplit(raw)
    except ValueError as exc:
        raise ManagedCLIError("invalid Antigravity release archive URL") from exc
    if (
        artifact.scheme != "https"
        or artifact.netloc != "storage.googleapis.com"
        or artifact.username is not None
        or artifact.password is not None
        or artifact.query != ""
        or artifact.fragment != ""
        or _go_path_clean(artifact.path) != artifact.path
        or not artifact.path.endswith(".tar.gz")
        or not artifact.path.startswith(AGY_STORAGE_PREFIX + version + "-")
    ):
        raise ManagedCLIError("invalid Antigravity release archive URL")
    return artifact


agyArchiveURL = agy_archive_url


def agy_vendor_platform() -> str:
    platform_name = GOOS + "_" + GOARCH
    if GOOS == "linux":
        arch = "aarch64"
        if GOARCH == "amd64":
            arch = "x86_64"
        if os.path.exists("/lib/ld-musl-" + arch + ".so.1"):
            platform_name += "_musl"
    return platform_name


agyVendorPlatform = agy_vendor_platform


def _parse_http_time(value: str) -> datetime:
    if not value:
        raise ValueError("empty HTTP date")
    parsed = email.utils.parsedate_to_datetime(value)
    if parsed is None:
        raise ValueError(f"invalid HTTP date: {value}")
    parsed = ensure_utc(parsed)
    if is_zero_time(parsed):
        raise ValueError("zero HTTP date")
    return parsed


def parse_http_time(value: str) -> datetime:
    return _parse_http_time(value)


parseTime = parse_http_time


def _vendor_redirect_check(original: str, next_request: httpx.Request, via: list[httpx.Request]) -> None:
    orig = urlsplit(original)
    nxt = urlsplit(str(next_request.url))
    same = nxt.netloc == orig.netloc or (orig.netloc == "cursor.com" and nxt.netloc == "www.cursor.com")
    if nxt.scheme != "https" or not same or nxt.username is not None or nxt.password is not None or len(via) >= 5:
        raise ManagedCLIError("refuse redirect outside the HTTPS vendor origin")


async def _open_vendor_response(
    manager: Any,
    method: str,
    address: str,
    etag: str = "",
) -> httpx.Response:
    headers = {"Accept-Encoding": "identity"}
    if etag != "":
        headers["If-Match"] = etag
    timeout: float | None = None
    host = urlsplit(address).netloc
    if method == "GET" and host in ("downloads.cursor.com", "storage.googleapis.com"):
        timeout = VENDOR_COMMAND_TIMEOUT
    try:
        response = await open_response(
            manager.Client,
            method,
            address,
            headers=headers,
            timeout=timeout,
            check_redirect=lambda req, via: _vendor_redirect_check(address, req, via),
        )
    except RedirectRejected as exc:
        raise ManagedCLIError(f"fetch vendor release: {exc}") from exc
    except Exception as exc:
        raise ManagedCLIError(f"fetch vendor release: {exc}") from exc
    if response.status_code != 200 or (etag != "" and response.headers.get("ETag") != etag):
        status = response.status_code
        await response.aclose()
        raise ManagedCLIError(f"vendor release response did not match the candidate (HTTP {status})")
    return response


async def vendor_request(manager: Any, method: str, address: str, etag: str = "") -> httpx.Response:
    return await _open_vendor_response(manager, method, address, etag)


async def vendor_metadata(manager: Any, address: str) -> bytes:
    response = await _open_vendor_response(manager, "GET", address)
    limit = 1 << 20
    data = await read_limited(response, limit)
    if len(data) > limit:
        raise ManagedCLIError("vendor release metadata exceeds size limit")
    return data


async def vendor_candidate(manager: Any, provider: str) -> Release:
    if (GOOS != "linux" and GOOS != "darwin") or (GOARCH != "amd64" and GOARCH != "arm64"):
        raise ManagedCLIError(f"{provider} has no managed release for {GOOS}/{GOARCH}")
    candidate = Release()
    if provider == "cursor":
        script = await vendor_metadata(manager, CURSOR_INSTALLER_URL)
        text = script.decode("utf-8", errors="replace")
        match = CURSOR_DOWNLOAD_LINE.search(text)
        version = match.group(1) if match else ""
        if not match or not valid_provider_version(provider, version):
            raise ManagedCLIError("Cursor installer did not identify a supported release")
        candidate.version = version
        candidate.artifact = VendorArtifact(url=cursor_archive_url(candidate.version), etag="")
    elif provider == "agy":
        data = await vendor_metadata(manager, AGY_RELEASE_ORIGIN + "/manifests/" + agy_vendor_platform() + ".json")
        try:
            manifest = parse_json_bytes(data)
            if not isinstance(manifest, dict):
                raise ValueError("manifest must be an object")
            manifest_version = manifest.get("version", "")
            manifest_url = manifest.get("url", "")
            manifest_sha512 = manifest.get("sha512", "")
            if not isinstance(manifest_version, str) or not isinstance(manifest_url, str) or not isinstance(manifest_sha512, str):
                raise ValueError("manifest fields must be strings")
        except Exception as exc:
            raise ManagedCLIError("invalid Antigravity release manifest") from exc
        if not valid_provider_version(provider, manifest_version):
            raise ManagedCLIError("invalid Antigravity release manifest")
        artifact = agy_archive_url(manifest_url, manifest_version)
        if not re.fullmatch(r"[0-9a-fA-F]{128}", manifest_sha512):
            raise ManagedCLIError("Antigravity release requires a valid SHA512")
        digest = bytes.fromhex(manifest_sha512)
        if len(digest) != 64:
            raise ManagedCLIError("Antigravity release requires a valid SHA512")
        candidate.version = manifest_version
        candidate.artifact = VendorArtifact(url=artifact.geturl(), etag="")
        candidate.dist.integrity = "sha512-" + base64.b64encode(digest).decode("ascii")
    else:
        raise ManagedCLIError(f'unsupported vendor artifact provider "{provider}"')

    response = await _open_vendor_response(manager, "HEAD", candidate.artifact.url)
    try:
        last_modified = response.headers.get("Last-Modified", "")
        try:
            candidate.published = _parse_http_time(last_modified)
        except ValueError as exc:
            raise ManagedCLIError("vendor artifact has no valid publication time") from exc
        if provider == "cursor":
            tag = response.headers.get("ETag", "")
            if not valid_cursor_etag(tag):
                raise ManagedCLIError("Cursor release has no strong ETag")
            candidate.artifact.etag = tag
    finally:
        await response.aclose()
    return candidate


vendorRequest = vendor_request
vendorMetadata = vendor_metadata
vendorCandidate = vendor_candidate


def _prepare_vendor_launcher(provider: str, stage: str) -> None:
    import stat as stat_module

    binary_name = PROVIDER_SPECS[provider].binary
    artifact_dir = os.path.join(stage, "artifact")
    payload_path = os.path.join(artifact_dir, binary_name)
    try:
        info = os.stat(payload_path)
        resolved_root = os.path.realpath(artifact_dir, strict=True)
        resolved_payload = os.path.realpath(payload_path, strict=True)
    except OSError as exc:
        raise ManagedCLIError("vendor archive did not provide an executable CLI") from exc
    try:
        inside = os.path.commonpath([resolved_root, resolved_payload]) == resolved_root
    except ValueError:
        inside = False
    executable = stat_module.S_ISREG(info.st_mode) and (
        os.name == "nt" or (info.st_mode & 0o111) != 0
    )
    if not executable or not inside or resolved_payload == resolved_root:
        raise ManagedCLIError("vendor archive did not provide an executable CLI")
    launcher = "#!/bin/sh\nAGY_CLI_DISABLE_AUTO_UPDATE=true exec \"${0%/*}/artifact/agy\" \"$@\"\n"
    if provider == "cursor":
        launcher = "#!/bin/sh\nexec \"${0%/*}/artifact/cursor-agent\" --disable-auto-update \"$@\"\n"
    launcher_path = os.path.join(stage, binary_name)
    with open(launcher_path, "wb") as out:
        out.write(launcher.encode("utf-8"))
    os.chmod(launcher_path, 0o700)


async def install_vendor_artifact(manager: Any, provider: str, candidate: Release, stage: str) -> None:
    response = await _open_vendor_response(manager, "GET", candidate.artifact.url, candidate.artifact.etag)
    archive_path = ""
    handle = None
    try:
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                if int(content_length) > MAX_VENDOR_ARCHIVE:
                    raise ManagedCLIError("vendor archive exceeds size limit")
            except ValueError:
                pass
        fd, archive_path = tempfile.mkstemp(prefix=".artifact-", dir=stage)
        handle = os.fdopen(fd, "wb", buffering=0)
        hasher = hashlib.sha512()
        size = 0
        try:
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_VENDOR_ARCHIVE:
                    raise ManagedCLIError("vendor archive exceeds size limit")
                hasher.update(chunk)
                handle.write(chunk)
        finally:
            handle.close()
        if size > MAX_VENDOR_ARCHIVE:
            raise ManagedCLIError("vendor archive exceeds size limit")
        integrity = candidate.dist.integrity
        actual = "sha512-" + base64.b64encode(hasher.digest()).decode("ascii")
        if integrity != "" and integrity != actual:
            raise ManagedCLIError("vendor artifact SHA512 did not match its manifest")
        await asyncio.to_thread(extract_vendor_archive, provider, archive_path, os.path.join(stage, "artifact"))
        await asyncio.to_thread(_prepare_vendor_launcher, provider, stage)
    finally:
        await response.aclose()
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        if archive_path:
            try:
                os.unlink(archive_path)
            except OSError:
                pass


installVendorArtifact = install_vendor_artifact

__all__ = [
    "AGY_RELEASE_ORIGIN",
    "AGY_STORAGE_PREFIX",
    "CURSOR_DOWNLOAD_LINE",
    "CURSOR_INSTALLER_URL",
    "GOARCH",
    "GOOS",
    "MAX_VENDOR_ARCHIVE",
    "agyArchiveURL",
    "agyReleaseOrigin",
    "agyStoragePrefix",
    "agyVendorPlatform",
    "agy_archive_url",
    "agy_vendor_platform",
    "cursorArchiveURL",
    "cursorDownloadLine",
    "cursorInstallerURL",
    "cursor_archive_url",
    "installVendorArtifact",
    "install_vendor_artifact",
    "maxVendorArchive",
    "parseTime",
    "parse_http_time",
    "validCursorETag",
    "valid_cursor_etag",
    "vendorCandidate",
    "vendorMetadata",
    "vendorRequest",
    "vendor_candidate",
    "vendor_metadata",
    "vendor_request",
]