"""Shared fixtures and helpers for managed CLI Python tests.

The helper keeps public fixture behaviour (production registry URLs through a mock transport, allowed hosts, scripted command runner) while avoiding any real network access.
"""

from __future__ import annotations

import asyncio
import base64
import email.utils
import gzip
import hashlib
import inspect
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import threading
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import pytest

from hhcortex.managedcli import (
    AGY_RELEASE_ORIGIN,
    AGY_STORAGE_PREFIX,
    PROVIDER_SPECS,
    ManagedCLIError,
    Manager,
    NewManager,
    PinInventory,
    Report,
    format_time,
    read_state,
    valid_provider_version,
)
from hhcortex.managedcli import vendor as vendor_mod

ALLOWED_HOSTS = {
    "registry.npmjs.org",
    "cursor.com",
    "downloads.cursor.com",
    "storage.googleapis.com",
    "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
}

AGY_ARTIFACT_PATH = AGY_STORAGE_PREFIX + "1.0.0-test/linux-x64/cli_linux_x64.tar.gz"


def provider_names() -> list[str]:
    return sorted(PROVIDER_SPECS)


def integrity_value() -> str:
    return "sha512-" + base64.b64encode(bytes([42]) * 64).decode("ascii")


def write_test_file(path: str | os.PathLike[str], data: str | bytes) -> None:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    with open(path, "wb") as handle:
        handle.write(raw)
    os.chmod(path, 0o700)


def read_file_bytes(path: str | os.PathLike[str]) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def symlink_or_skip(target: str, link: str, *, target_is_directory: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"documented platform skip: symlink creation is unavailable: {exc}")


def cursor_fixture_version(version: str) -> str:
    match = re.match(r"^([0-9]+)\.([0-9]+)\.([0-9]+)", version)
    if match is None:
        major = minor = patch = 0
    else:
        major, minor, patch = (int(part) for part in match.groups())
    return f"{2024 + major:04d}.{1 + minor:02d}.{1 + patch:02d}-aabbccd"


def vendor_fixture_archive(provider: str, version: str) -> bytes:
    spec = PROVIDER_SPECS[provider]
    member = "antigravity"
    probe = '[ "$AGY_CLI_DISABLE_AUTO_UPDATE" = true ] || exit 9\n'
    if provider == "cursor":
        member = "dist-package/cursor-agent"
        probe = '[ "$1" = --disable-auto-update ] || exit 9\nshift\n'
    body = (
        f"#!/bin/sh\n{probe}if [ \"$1\" = --version ]; then echo {version}; "
        f"else echo '{' '.join(spec.flags)}'; fi\n"
    )
    raw = body.encode("utf-8")
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        info = tarfile.TarInfo(member)
        info.mode = 0o700
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
    return buffer.getvalue()


def fixture_client(handler: Any) -> httpx.AsyncClient:
    """Build an async client that validates production registry URLs."""

    async def dispatch(request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https":
            raise RuntimeError(f"unexpected production registry URL: {request.url}")
        if request.url.host not in ALLOWED_HOSTS:
            raise RuntimeError(f"unexpected production registry URL: {request.url}")
        result = handler(request)
        if inspect.isawaitable(result):
            result = await result
        return result

    return httpx.AsyncClient(
        transport=httpx.MockTransport(dispatch),
        timeout=httpx.Timeout(120.0),
        follow_redirects=False,
    )


def failing_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network unavailable", request=request)

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(120.0),
        follow_redirects=False,
    )


class UpdaterFixture:
    manager: Manager

    def __init__(self, root: str) -> None:
        self.root = root
        self.lock = threading.RLock()
        self.versions: dict[str, str] = {}
        for provider in provider_names():
            self.versions[provider] = "1.0.0"
        self.versions["cursor"] = cursor_fixture_version("1.0.0")
        self.published = datetime(2025, 1, 1, tzinfo=UTC)
        self.installs: dict[str, int] = {}
        self.fail_help = ""
        self.bad_integrity = False
        self.tamper_lock = False
        self.environments: list[list[str]] = []
        self.rebuild_calls = 0
        self.missing_vendor_version = ""
        self.manager = NewManager(root)

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            vendor_response = self.serve_vendor_release(request)
            if vendor_response is not None:
                return vendor_response
            path = unquote(request.url.path)
            for provider, spec in PROVIDER_SPECS.items():
                if spec.package == "" or path != "/" + spec.package:
                    continue
                version = self.versions[provider]
                entry = {
                    "name": spec.package,
                    "version": version,
                    "dist": {"integrity": integrity_value()},
                }
                metadata = {
                    "name": spec.package,
                    "dist-tags": {"latest": version},
                    "versions": {version: entry},
                    "time": {version: format_time(self.published)},
                }
                return httpx.Response(200, json=metadata)
            return httpx.Response(404)

    def serve_vendor_release(self, request: httpx.Request) -> httpx.Response | None:
        host = request.url.host
        path = unquote(request.url.path)
        if host == "cursor.com":
            version = self.versions["cursor"]
            body = (
                'DOWNLOAD_URL="https://downloads.cursor.com/lab/'
                f'{version}/${{OS}}/${{ARCH}}/agent-cli-package.tar.gz"\n'
            )
            return httpx.Response(200, content=body.encode("utf-8"))
        if host == urlsplit(AGY_RELEASE_ORIGIN).hostname:
            version = self.versions["agy"]
            archive = vendor_fixture_archive("agy", version)
            digest = hashlib.sha512(archive).hexdigest()
            artifact_path = AGY_ARTIFACT_PATH.replace("1.0.0", version, 1)
            manifest = {
                "version": version,
                "url": "https://storage.googleapis.com" + artifact_path,
                "sha512": digest,
            }
            return httpx.Response(200, content=json.dumps(manifest).encode("utf-8"))
        if host in ("storage.googleapis.com", "downloads.cursor.com"):
            provider = "agy"
            if host == "downloads.cursor.com":
                provider = "cursor"
                version = path[len("/lab/") :].split("/", 1)[0]
            else:
                remainder = path[len(AGY_STORAGE_PREFIX) :]
                segment = remainder.split("/", 1)[0]
                version = segment.removesuffix("-test")
            headers: dict[str, str] = {}
            if host == "downloads.cursor.com":
                etag = f'"{version}"'
                if request.method == "GET" and request.headers.get("If-Match") != etag:
                    return httpx.Response(412, headers={"ETag": etag})
                headers["ETag"] = etag
            headers["Last-Modified"] = email.utils.format_datetime(self.published, usegmt=True)
            if request.method == "GET":
                if version == self.missing_vendor_version:
                    return httpx.Response(404)
                self.installs[provider] = self.installs.get(provider, 0) + 1
                return httpx.Response(
                    200,
                    headers=headers,
                    content=vendor_fixture_archive(provider, version),
                )
            return httpx.Response(200, headers=headers)
        return None

    def run(self, ctx: Any, name: str, args: list[str], dir: str, env: list[str]) -> bytes:
        del ctx
        self.environments.append(list(env))
        if name == "/fake/node":
            return b"v22.16.0\n"
        if name == "/fake/npm":
            if args and args[0] == "rebuild":
                want = [
                    "rebuild",
                    "--prefix",
                    dir,
                    "--registry",
                    "https://registry.npmjs.org",
                    "--no-audit",
                    "--no-fund",
                ]
                if args != want:
                    raise ManagedCLIError("rebuild bypassed fixed registry or safety arguments")
                if self.bad_integrity:
                    raise ManagedCLIError("lifecycle hooks ran before integrity verification")
                self.rebuild_calls += 1
                if self.tamper_lock:
                    with open(os.path.join(dir, "package-lock.json"), "wb") as handle:
                        handle.write(b"{}")
                return b""
            joined = " ".join(args)
            if "--ignore-scripts" not in joined:
                raise ManagedCLIError("initial package download must not run lifecycle hooks")
            if " -g " in joined:
                raise ManagedCLIError("global installation forbidden")
            if "--engine-strict" not in joined:
                raise ManagedCLIError("missing engine check")
            spec_arg = args[-1]
            for provider, spec in PROVIDER_SPECS.items():
                if spec.package == "":
                    continue
                prefix = spec.package + "@"
                if not spec_arg.startswith(prefix):
                    continue
                version = spec_arg[len(prefix) :]
                engines = "--engine-strict=false" if provider == "dsh" else "--engine-strict"
                want_args = [
                    "install",
                    "--prefix",
                    dir,
                    "--registry",
                    "https://registry.npmjs.org",
                    "--no-audit",
                    "--no-fund",
                    engines,
                    "--ignore-scripts",
                    "--include=optional",
                    "--save-exact",
                    spec.package + "@" + version,
                ]
                if args != want_args or not valid_provider_version(provider, version):
                    raise ManagedCLIError("install bypassed exact version, fixed registry or safety arguments")
                self.installs[provider] = self.installs.get(provider, 0) + 1
                bin_dir = os.path.join(dir, "node_modules", ".bin")
                os.makedirs(bin_dir, mode=0o700, exist_ok=True)
                with open(os.path.join(bin_dir, spec.binary), "wb") as handle:
                    handle.write(b"#!/bin/sh\n" + version.encode("utf-8") + b"\n")
                integrity = integrity_value()
                if self.bad_integrity:
                    integrity = "sha512-wrong"
                lock = {
                    "packages": {
                        "node_modules/" + spec.package: {
                            "version": version,
                            "integrity": integrity,
                        }
                    }
                }
                with open(os.path.join(dir, "package-lock.json"), "wb") as handle:
                    handle.write(json.dumps(lock).encode("utf-8"))
                return b""
            raise ManagedCLIError("unknown package")
        separator = os.sep
        for provider, spec in PROVIDER_SPECS.items():
            if separator + provider + separator not in name:
                continue
            if spec.package == "":
                payload = os.path.join(os.path.dirname(name), "artifact", spec.binary)
                if args == ["--version"]:
                    with open(payload, "r", encoding="utf-8") as handle:
                        content = handle.read()
                    match = re.search(r"then echo ([^;\n]+);", content)
                    version = match.group(1) if match is not None else ""
                    return (version + "\n").encode("utf-8")
                return " ".join(spec.flags).encode("utf-8")
            if args == ["--version"]:
                with open(name, "rb") as handle:
                    data = handle.read()
                lines = data.decode("utf-8").split("\n")
                version = lines[1].strip() if len(lines) > 1 else ""
                return f"{spec.binary} {version}".encode()
            if provider == self.fail_help:
                return b"--missing-every-required-flag"
            return " ".join(spec.flags).encode("utf-8")
        raise ManagedCLIError("unexpected command " + name)

    def set_version(self, version: str) -> None:
        with self.lock:
            for provider in self.versions:
                self.versions[provider] = version
            self.versions["cursor"] = cursor_fixture_version(version)

    def state(self) -> Any:
        return read_state(self.manager.Root)

    async def update(self, want_error: bool) -> Report:
        try:
            report = await self.manager.Update()
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            if not want_error:
                pytest.fail(f"update err={exc!r}")
            return getattr(exc, "report", None) or Report()
        if want_error:
            pytest.fail(f"expected update failure, got report={report!r}")
        return report

    async def pin(self, key: str) -> Any:
        return await PinInventory(self.manager.Root, key)


def new_updater_fixture(monkeypatch: pytest.MonkeyPatch) -> UpdaterFixture:
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLIS", ",".join(provider_names()))
    monkeypatch.delenv("AGENTFLOW_SKIP_CODEBUDDY_INSTALL", raising=False)
    monkeypatch.setattr(vendor_mod, "GOOS", "linux")
    monkeypatch.setattr(vendor_mod, "GOARCH", "amd64")
    root = os.path.normpath(tempfile.mkdtemp(prefix="managedcli-test-"))
    fixture = UpdaterFixture(root)
    manager = fixture.manager
    manager.Client = fixture_client(fixture.handle)
    manager.node_binary = "/fake/node"
    manager.npm_binary = "/fake/npm"
    manager.Now = lambda: datetime(2026, 1, 1, tzinfo=UTC)
    manager.RunCommand = fixture.run
    return fixture


def cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)