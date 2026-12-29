"""Runner-side remote sandbox construction and command environment helpers."""

from __future__ import annotations

import asyncio
import copy
import os
from typing import Any

from hhcortex.domain.assets import resolve_sandbox_driver

from .core import CommandSpec, Sandbox, merge_environment_maps
from .managed_files import maybe_await
from .sandbox_process import GOOS


async def open_remote_sandbox(
    ctx: Any,
    id: str,
    workspace: str,
    profile: Any,
    requirements: Any,
    resources: Any,
) -> tuple[Sandbox | None, BaseException | None]:
    if (workspace or "").strip() == "":
        return None, RuntimeError("runner sandbox workspace is required")
    try:
        resolved = resolve_sandbox_driver(getattr(profile, "driver", ""), GOOS)
    except Exception as exc:
        return None, exc
    try:
        profile = copy.copy(profile)
        profile.driver = resolved
    except Exception:
        pass
    try:
        os.makedirs(workspace, mode=0o700, exist_ok=True)
    except OSError as exc:
        return None, exc
    dockerfile = getattr(resources, "dockerfile", resources)
    from .sandbox_manager import create_driver_sandbox

    return await maybe_await(
        create_driver_sandbox(
            ctx, "runner sandbox", id, workspace, profile, requirements, dockerfile
        )
    )


OpenRemoteSandbox = open_remote_sandbox


def with_command_environment(command: CommandSpec, values: dict[str, str] | None) -> CommandSpec:
    from .sandbox_manager import with_command_environment as _with_command_environment

    return _with_command_environment(command, values)


WithCommandEnvironment = with_command_environment


def command_environment(command: CommandSpec) -> dict[str, str]:
    from .sandbox_manager import command_environment as _command_environment

    return _command_environment(command)


CommandEnvironment = command_environment


def with_sandbox_credentials(sandbox: Any, credentials: Any) -> Sandbox | None:
    if sandbox is None:
        return None
    from .sandbox_manager import ManagedSandbox, managedSandbox

    if isinstance(sandbox, (ManagedSandbox, managedSandbox)):
        sandbox.set_credentials(credentials)
        return sandbox
    workspace = sandbox.workspace
    if callable(workspace):
        workspace = workspace()
    return ManagedSandbox(
        sandbox=sandbox,
        workspace=str(workspace or ""),
        credentials=credentials,
        slots=asyncio.Semaphore(1),
    )


WithSandboxCredentials = with_sandbox_credentials

_ = merge_environment_maps

__all__ = [
    "CommandEnvironment",
    "OpenRemoteSandbox",
    "WithCommandEnvironment",
    "WithSandboxCredentials",
    "command_environment",
    "open_remote_sandbox",
    "with_command_environment",
    "with_sandbox_credentials",
]