"""Cursor installation helpers."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import tempfile
import threading
from typing import Any

from .claude_install import (
    file_is_executable,
    runtime_cli_dir,
    user_home_dir,
)
from .cli_install_progress import (
    CLI_INSTALL_INSTALLING,
    CLI_INSTALL_VERIFYING,
    CLIInstallReporter,
    report_phase,
)
from .cli_ondemand import CURSOR_CLI_BINARY

cursor_install_mu = threading.Lock()


def _goos() -> str:
    if os.name == "nt":
        return "windows"
    if platform.system().lower() == "darwin":
        return "darwin"
    return "linux"


def _goarch() -> str:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "i386": "386",
        "i686": "386",
        "x86": "386",
    }
    if machine in mapping:
        return mapping[machine]
    if machine.startswith("armv"):
        return "arm"
    return machine or "amd64"


def shared_cursor_cli_path() -> str:
    root = runtime_cli_dir()
    if not os.path.isabs(root):
        return ""
    return os.path.join(root, "cursor", _goos() + "-" + _goarch(), "current", CURSOR_CLI_BINARY)


def _eval_symlinks(path: str) -> str:
    """Resolve symlinks and require the target to exist."""
    if not os.path.lexists(path):
        raise FileNotFoundError(path)
    resolved = os.path.realpath(path)
    if not os.path.exists(resolved):
        raise FileNotFoundError(path)
    return resolved


async def prepare_shared_cursor_cli(
    ctx: Any, download: bool, report: CLIInstallReporter | None = None
) -> str:
    """Publish just the distribution, not installer HOME or user Cursor settings."""
    binary = shared_cursor_cli_path()
    if binary == "" or file_is_executable(binary):
        return binary
    await asyncio.to_thread(cursor_install_mu.acquire)
    try:
        if file_is_executable(binary):
            return binary
        home, _ = user_home_dir()
        source = installed_cursor_package(home)
        if source == "" and not download:
            return ""
        target = os.path.dirname(binary)
        parent = os.path.dirname(target)
        try:
            os.makedirs(parent, 0o755, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            stage = tempfile.mkdtemp(prefix=".install-", dir=parent)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            if source != "":
                report_phase(report, CLI_INSTALL_INSTALLING)
                from .toolchain import copy_preserving

                try:
                    await copy_preserving(stage, source)
                except Exception as exc:
                    raise RuntimeError(f"复制已安装的 Cursor CLI 失败：{exc}") from exc
                staged_package = os.path.join(stage, os.path.basename(source))
            else:
                install_home = os.path.join(stage, "home")
                try:
                    os.mkdir(install_home, 0o700)
                except OSError as exc:
                    raise RuntimeError(str(exc)) from exc
                from .cli_ondemand import on_demand_cli_catalog
                from .cli_script_install import install_script_cli

                await install_script_cli(
                    ctx, on_demand_cli_catalog()["cursor"], install_home, report
                )
                staged_package = installed_cursor_package(install_home)
                if staged_package == "":
                    raise RuntimeError("未找到官方 Cursor CLI 安装包")
            report_phase(report, CLI_INSTALL_VERIFYING)
            try:
                os.chmod(staged_package, 0o755)
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc
            try:
                os.rename(staged_package, target)
            except OSError as exc:
                if not file_is_executable(binary):
                    raise RuntimeError(f"启用共享 Cursor CLI 失败：{exc}") from exc
            return binary
        finally:
            if os.path.isdir(stage):
                shutil.rmtree(stage, ignore_errors=True)
    finally:
        cursor_install_mu.release()


def installed_cursor_package(home: str) -> str:
    """Directory of the official versioned Cursor package, or ""."""
    if home == "":
        return ""
    versions = os.path.join(home, ".local", "share", CURSOR_CLI_BINARY, "versions")
    try:
        binary = _eval_symlinks(os.path.join(home, ".local", "bin", CURSOR_CLI_BINARY))
    except OSError:
        return ""
    if not file_is_executable(binary):
        return ""
    try:
        versions = _eval_symlinks(versions)
    except OSError:
        return ""
    try:
        relative = os.path.relpath(binary, versions)
    except ValueError:
        return ""
    sep = os.sep
    if sep in relative:
        version, name = relative.split(sep, 1)
        ok = True
    else:
        version, name, ok = relative, "", False
    if not ok or version == ".." or name != CURSOR_CLI_BINARY:
        return ""
    return os.path.dirname(binary)


__all__ = [
    "cursor_install_mu",
    "installed_cursor_package",
    "prepare_shared_cursor_cli",
    "shared_cursor_cli_path",
]