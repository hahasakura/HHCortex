"""Managed CLI task pinning and binary resolution."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.models import RunnerRuntime, RunnerTask

from .detect import (
    _inventory_binary_for,
    default_providers,
    detect_runtimes,
    lookup_cli,
    provider_binary_path,
)

log = logging.getLogger(__name__)


@dataclass
class ManagedTask:
    lease: Any = None
    inventory: Any = None
    err: BaseException | None = None


async def claim_task(daemon, ctx: Any, providers: list[str], capacity: int) -> tuple[RunnerTask | None, bool, BaseException | None]:
    if (daemon.cfg.managed_cli_root or "") == "":
        return await daemon.claim_task_uncoordinated(ctx, providers, capacity)
    from hhcortex.managedcli import begin_claim

    try:
        lease = await begin_claim(daemon.cfg.managed_cli_root)
    except Exception as exc:
        return None, False, RuntimeError(f"managed CLI claim coordination: {exc}")
    task, found, err = await daemon.claim_task_uncoordinated(ctx, providers, capacity)
    if err is not None or not found or task is None:
        await _close_lease(lease)
        return task, found, err
    state = ManagedTask(lease=lease)
    try:
        from hhcortex.managedcli import PinInventory

        state.inventory = await PinInventory(daemon.cfg.managed_cli_root, daemon.managed_run_key(task))
    except Exception as exc:
        state.inventory = None
        state.err = exc
    with daemon.mu:
        if daemon.managed_tasks is None:
            daemon.managed_tasks = {}
        daemon.managed_tasks[task.id] = state
    return task, True, None


async def _close_lease(lease: Any) -> None:
    if lease is None:
        return
    closer = getattr(lease, "close", None)
    if closer is None:
        closer = getattr(lease, "Close", None)
    if closer is None:
        return
    try:
        result = closer()
        if hasattr(result, "__await__"):
            await result
    except Exception:
        pass


def managed_run_key(daemon, task: RunnerTask) -> str:
    run_id = task.run_id or ""
    if not run_id and task.invocation is not None:
        run_id = task.invocation.run_id or ""
    if not run_id:
        run_id = task.id or ""
    return daemon.runner_id() + ":" + run_id


def managed_task_state(daemon, task_id: str) -> ManagedTask | None:
    with daemon.mu:
        return (daemon.managed_tasks or {}).get(task_id)


def default_provider_binary(provider: str) -> str:
    for spec in default_providers:
        if spec.kind == provider:
            return spec.binary
    return ""


def _driver(task: RunnerTask) -> str:
    try:
        from .run_sandbox import runner_task_sandbox_driver

        return runner_task_sandbox_driver(task)
    except Exception:
        return ""


def managed_binary(daemon, task: RunnerTask) -> tuple[str, bool]:
    if (daemon.cfg.managed_cli_root or "") == "" or _driver(task).casefold() == "docker":
        return "", False
    if ((daemon.cfg.extra_binaries or {}).get(task.provider, "") or "").strip():
        return "", False
    if task.invocation is not None:
        executor = task.invocation.executor
        binary = (getattr(executor, "binary", "") or "").strip() if executor is not None else ""
        if binary and binary != default_provider_binary(task.provider):
            return "", False
    state = managed_task_state(daemon, task.id)
    if state is None or state.err is not None:
        return "", False
    binary, ok = _inventory_binary_for(state.inventory, task.provider)
    if not ok or not binary:
        return "", False
    return binary, True


def task_provider_binary(daemon, task: RunnerTask) -> tuple[str, bool]:
    binary, ok = managed_binary(daemon, task)
    if ok:
        return binary, True
    if (daemon.cfg.managed_cli_root or "") != "":
        binary = default_provider_binary(task.provider)
        if _driver(task).casefold() == "docker":
            return binary, binary != ""
        explicit = ((daemon.cfg.extra_binaries or {}).get(task.provider, "") or "").strip()
        if explicit:
            binary = explicit
        if binary:
            return lookup_cli(binary)
    return provider_binary_path(daemon.current_runtimes(), task.provider)


def task_managed_environment(daemon, task: RunnerTask) -> dict[str, str] | None:
    _, managed = managed_binary(daemon, task)
    if not managed:
        return None
    from hhcortex.managedcli.providers import auto_update_environment

    return auto_update_environment(task.provider)


def invocation_executor(daemon, task: RunnerTask):
    executor = task.invocation.executor
    binary, ok = managed_binary(daemon, task)
    if ok and executor is not None:
        try:
            executor.binary = binary
        except Exception:
            import dataclasses

            executor = dataclasses.replace(executor, binary=binary)
    return executor


async def detect_managed_runtimes(daemon, ctx: Any) -> list[RunnerRuntime]:
    from hhcortex.managedcli import BeginClaim, ReadInventory

    lease = await BeginClaim(daemon.cfg.managed_cli_root)
    try:
        inventory = ReadInventory(daemon.cfg.managed_cli_root)
        if hasattr(inventory, "__await__"):
            inventory = await inventory
        return detect_runtimes(ctx, daemon.cfg.extra_binaries, inventory)
    finally:
        await _close_lease(lease)


async def release_managed_task(daemon, task_id: str) -> None:
    with daemon.mu:
        state = (daemon.managed_tasks or {}).get(task_id)
        if daemon.managed_tasks is not None:
            daemon.managed_tasks.pop(task_id, None)
    if state is None or state.lease is None:
        return
    try:
        result = state.lease.close()
        if hasattr(result, "__await__"):
            await result
    except Exception as exc:
        log.warning("task %s release managed CLI lease: %s", task_id, exc)


__all__ = [
    "ManagedTask",
    "claim_task",
    "default_provider_binary",
    "detect_managed_runtimes",
    "invocation_executor",
    "managed_binary",
    "managed_run_key",
    "managed_task_state",
    "release_managed_task",
    "task_managed_environment",
    "task_provider_binary",
]