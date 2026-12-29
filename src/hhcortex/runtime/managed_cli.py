"""Managed CLI pinning and bwrap installation restoration."""

from __future__ import annotations

import copy
import os
from typing import Any

from .. import managedcli
from .claude_install import file_is_executable
from .conversation_process import conversation_binary


def explicit_native_cli_path(provider: str) -> str:
    override = "AGENTFLOW_" + str(provider or "").replace("-", "_").upper() + "_BIN"
    if provider == "claude-code":
        override = "AGENTFLOW_CLAUDE_BIN"
    binary = (os.environ.get(override) or "").strip()
    if binary != "" and file_is_executable(binary):
        return binary
    return ""


ExplicitNativeCLIPath = explicit_native_cli_path


async def pin_native_executor_cli(
    ctx: Any, driver: str, run_id: str, executor: Any
) -> tuple[str, Any]:
    if driver not in ("local", "seatbelt", "bwrap"):
        return "", None
    root = (os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT") or "").strip()
    kind = str(getattr(executor, "kind", "") or "").strip()
    if root == "" or not managedcli.supports(kind):
        return "", None
    binary = str(getattr(executor, "binary", "") or "").strip()
    if binary != "" and binary != conversation_binary(kind):
        return "", None
    path = explicit_native_cli_path(kind)
    if path != "":
        return path, None
    try:
        lease = await managedcli.begin_claim(root)
    except Exception as exc:
        raise RuntimeError(f"managed CLI usage for {kind}: {exc}") from exc
    run_key = (run_id or "").strip()
    try:
        if run_key != "":
            inventory = await managedcli.pin_inventory(root, "platform:" + run_key)
        else:
            inventory = managedcli.read_inventory(root)
    except Exception as exc:
        lease.close()
        raise RuntimeError(f"managed CLI inventory for {kind}: {exc}") from exc
    selected, ok = inventory.binary_for(kind)
    if ok:
        return selected, lease
    lease.close()
    return "", None


PinNativeExecutorCLI = pin_native_executor_cli


def _is_local_relative(rel: str) -> bool:
    if rel == "" or os.path.isabs(rel):
        return False
    parts = rel.replace("\\", "/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def with_bwrap_managed_cli(command: Any, driver: str) -> Any:
    provider = str(getattr(command, "provider", "") or "")
    argv = list(getattr(command, "argv", None) or [])
    if (
        driver != "bwrap"
        or not managedcli.supports(provider)
        or len(argv) == 0
        or not os.path.isabs(argv[0])
    ):
        return command
    root = (os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT") or "").strip()
    if not os.path.isabs(root) or os.path.normpath(root) != root or root == os.sep:
        return command
    base = os.path.join(root, "providers", provider)
    try:
        relative = os.path.relpath(argv[0], base)
    except ValueError:
        return command
    if relative == "." or not _is_local_relative(relative):
        return command
    try:
        resolved_root = os.path.realpath(root)
    except OSError:
        return command
    release_dir = relative.split(os.sep, 1)[0]
    provider_dir = os.path.join(resolved_root, "providers", provider)
    install = os.path.join(provider_dir, release_dir)
    try:
        binary = os.path.realpath(argv[0])
        resolved_relative = os.path.relpath(binary, install)
    except (OSError, ValueError):
        return command
    if not _is_local_relative(resolved_relative):
        return command
    out = command
    path = os.path.join(provider_dir, relative)
    if path != argv[0]:
        out = copy.copy(command)
        out.argv = list(argv)
        out.argv[0] = path
    private_tmp = "/tmp"
    try:
        if os.path.exists(private_tmp):
            private_tmp = os.path.realpath(private_tmp)
    except OSError:
        pass
    if install.startswith(private_tmp + os.sep):
        if out is command:
            out = copy.copy(command)
            out.argv = list(argv)
        out.managed_cli_install = install
    return out


WithBwrapManagedCLI = with_bwrap_managed_cli

__all__ = [
    "ExplicitNativeCLIPath",
    "PinNativeExecutorCLI",
    "WithBwrapManagedCLI",
    "explicit_native_cli_path",
    "pin_native_executor_cli",
    "with_bwrap_managed_cli",
]