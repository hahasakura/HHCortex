"""Maintenance requests for the runner binary and managed CLIs."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.constants import (
    RuntimeCapabilityManagedUpdate,
    RuntimeCapabilityNativeUpdate,
)
from hhcortex.domain.models import RunnerMaintenanceRequest, RunnerMaintenanceResult, RunnerWorkspaceResponse

from .cli_update import apply_native_cli_update, cli_update_manual_result
from .workspace_edit_gate import runner_workspace_payload

log = logging.getLogger(__name__)

RUNNER_MAINTENANCE_KEY = "runner"
runnerMaintenanceKey = RUNNER_MAINTENANCE_KEY


@dataclass
class MaintenanceState:
    mu: threading.Lock = field(default_factory=threading.Lock)
    active: str = ""
    results: dict[str, RunnerMaintenanceResult] = field(default_factory=dict)
    jobs: set[asyncio.Task] = field(default_factory=set)


def _supports_cli_update(runtime: Any) -> bool:
    supports = getattr(runtime, "supports_cli_update", None)
    if callable(supports):
        try:
            return bool(supports())
        except Exception:
            pass
    caps = getattr(runtime, "capabilities", None) or []
    return RuntimeCapabilityNativeUpdate in caps or RuntimeCapabilityManagedUpdate in caps


def cli_update_runtime(daemon, provider: str) -> tuple[Any, bool]:
    for runtime in daemon.current_runtimes():
        if runtime.provider == provider and _supports_cli_update(runtime):
            return runtime, True
    return None, False


def _runner_version() -> str:
    from . import runner_version

    return runner_version()


async def maintenance_response(daemon, ctx: Any, daemon_ctx: Any, request: RunnerMaintenanceRequest | None) -> tuple[RunnerWorkspaceResponse, Callable[[], None] | None]:
    if request is None:
        return RunnerWorkspaceResponse(status=400, error="缺少更新请求"), None
    provider = request.provider or ""
    key, version = runnerMaintenanceKey, _runner_version()
    update_available = True
    rt = None
    if provider:
        rt, update_available = cli_update_runtime(daemon, provider)
        key = provider
        version = getattr(rt, "version", "") if rt is not None else ""

    if not request.apply:
        with daemon.maintenance.mu:
            result = daemon.maintenance.results.get(key)
        if (
            result is not None
            and (
                provider
                or request.status_only
                or result.status in ("updating", "restarting")
            )
        ):
            return runner_workspace_payload(result), None
        if provider:
            if not update_available:
                return runner_workspace_payload(cli_update_manual_result()), None
            return runner_workspace_payload(
                RunnerMaintenanceResult(status="ready", current=version, can_update=True)
            ), None
        return runner_workspace_payload(await inspect_runner_update(daemon, ctx)), None

    if not update_available:
        return RunnerWorkspaceResponse(status=409, error=cli_update_manual_result().message), None

    if not provider and daemon.cfg.disable_auto_update:
        return RunnerWorkspaceResponse(status=409, error="此 Runner 已关闭平台更新，请在执行机器上更新"), None
    daemon.update_mu.rlock()
    try:
        with daemon.maintenance.mu:
            if daemon.update_ready:
                return RunnerWorkspaceResponse(status=409, error="Runner 正在重启，请稍后重试"), None
            if daemon.maintenance.active:
                if daemon.maintenance.active == key:
                    return runner_workspace_payload(daemon.maintenance.results.get(key)), None
                return RunnerWorkspaceResponse(status=409, error="此机器正在更新，请稍后重试"), None
            pending = RunnerMaintenanceResult(status="updating", current=version)
            daemon.maintenance.results[key] = pending
            daemon.maintenance.active = key

        def start() -> None:
            task = asyncio.ensure_future(run_maintenance(daemon, daemon_ctx, key, provider, version))
            daemon.maintenance.jobs.add(task)

            def _done(done: asyncio.Task) -> None:
                daemon.maintenance.jobs.discard(done)
                if not done.cancelled():
                    exc = done.exception()
                    if exc is not None:
                        log.warning("maintenance job failed: %s", exc)

            task.add_done_callback(_done)

        return runner_workspace_payload(pending), start
    finally:
        daemon.update_mu.unlock()


async def inspect_runner_update(daemon, ctx: Any) -> RunnerMaintenanceResult:
    binary = ""
    err: BaseException | None = None
    try:
        binary = current_runner_executable()
        local, expected = await daemon.runner_update_hashes(ctx, binary)
        if local.casefold() == expected.casefold():
            return RunnerMaintenanceResult(status="current", current=_runner_version())
        can_update = not daemon.cfg.disable_auto_update
        message = "" if can_update else "此 Runner 已关闭平台更新，请在执行机器上更新"
        return RunnerMaintenanceResult(
            status="available",
            current=_runner_version(),
            can_update=can_update,
            message=message,
        )
    except Exception as exc:
        err = exc
    from .client import ctx_cancelled

    if not ctx_cancelled(ctx):
        log.warning("runner maintenance check: %s", err)
    return RunnerMaintenanceResult(
        status="failed",
        current=_runner_version(),
        message="无法检查平台提供的 Runner 构建",
    )


async def run_maintenance(daemon, ctx: Any, key: str, provider: str, version: str) -> None:
    try:
        if not provider:
            result = await _with_timeout(apply_runner_update(daemon, ctx), 7 * 60.0)
        else:
            result = await _with_timeout(apply_cli_update(daemon, ctx, provider), 45 * 60.0)
        result.current = version
        with daemon.maintenance.mu:
            daemon.maintenance.results[key] = result
            daemon.maintenance.active = ""
        if result.status == "restarting" and daemon.cancel_claim_loop is not None:
            daemon.cancel_claim_loop()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("runner maintenance (%s): %s", key, exc)
        with daemon.maintenance.mu:
            daemon.maintenance.results[key] = RunnerMaintenanceResult(
                status="failed",
                current=version,
                message="Runner 下载、校验或安装失败，请查看执行机器日志",
            )
            daemon.maintenance.active = ""


async def _with_timeout(value: Any, timeout: float) -> Any:
    if hasattr(value, "__await__"):
        try:
            return await asyncio.wait_for(value, timeout=timeout)
        except TimeoutError:
            return RunnerMaintenanceResult(
                status="failed",
                current="",
                message="Runner 下载、校验或安装失败，请查看执行机器日志",
            )
    return value


async def apply_cli_update(daemon, ctx: Any, provider: str) -> RunnerMaintenanceResult:
    rt, ok = cli_update_runtime(daemon, provider)
    if not ok or rt is None:
        return cli_update_manual_result()
    if RuntimeCapabilityNativeUpdate in (rt.capabilities or []):
        result = apply_native_cli_update(daemon, ctx, rt)
        if result.status != "manual":
            return result
    if (daemon.cfg.managed_cli_root or "") and RuntimeCapabilityManagedUpdate in (rt.capabilities or []):
        return await apply_managed_cli_update(daemon, ctx, provider)
    return cli_update_manual_result()


async def apply_runner_update(daemon, ctx: Any) -> RunnerMaintenanceResult:
    try:
        binary = current_runner_executable()
        updated, err = await daemon.install_runner_update(ctx, binary)
        if err is None:
            if updated:
                return RunnerMaintenanceResult(status="restarting")
            return RunnerMaintenanceResult(status="current")
        if err is not None and (isinstance(err, RunnerUpdateBusy) or str(err) == ERR_RUNNER_UPDATE_BUSY):
            return RunnerMaintenanceResult(
                status="failed",
                message="机器上有运行中的工作，请空闲后重试",
            )
        log.warning("manual runner update: %s", err)
        return RunnerMaintenanceResult(
            status="failed",
            message="Runner 下载、校验或安装失败，请查看执行机器日志",
        )
    except Exception as exc:
        if isinstance(exc, RunnerUpdateBusy) or str(exc) == ERR_RUNNER_UPDATE_BUSY:
            return RunnerMaintenanceResult(
                status="failed",
                message="机器上有运行中的工作，请空闲后重试",
            )
        log.warning("manual runner update: %s", exc)
        return RunnerMaintenanceResult(
            status="failed",
            message="Runner 下载、校验或安装失败，请查看执行机器日志",
        )


async def apply_managed_cli_update(daemon, ctx: Any, provider: str) -> RunnerMaintenanceResult:
    err: BaseException | None = None
    try:
        from hhcortex.managedcli import NewManager

        manager = NewManager(daemon.cfg.managed_cli_root)
        if hasattr(manager, "__await__"):
            manager = await manager
        report = await manager.update_provider(ctx, provider)
        if report is not None and len(getattr(report, "results", []) or []) == 1:
            result = report.results[0]
            status = getattr(result, "status", "")
            if status == "updated":
                daemon.refresh_runtimes(ctx)
                daemon.wake_heartbeat()
                return RunnerMaintenanceResult(status="updated", version=getattr(result, "to_", "") or getattr(result, "to", ""))
            if status == "unchanged":
                return RunnerMaintenanceResult(status="current", version=getattr(result, "from_", "") or getattr(result, "from", ""))
            if status == "skipped":
                return RunnerMaintenanceResult(status="skipped", message="当前没有可安装的托管版本")
            err = getattr(report, "error", None)
    except Exception as exc:
        err = exc
    log.warning("manual CLI update (%s): %s", provider, err)
    return RunnerMaintenanceResult(
        status="failed",
        message="CLI 更新失败，请查看执行机器日志",
    )


from .update import (
    ERR_RUNNER_UPDATE_BUSY,
    RunnerUpdateBusy,
    current_runner_executable,
)

__all__ = [
    "RUNNER_MAINTENANCE_KEY",
    "MaintenanceState",
    "apply_cli_update",
    "apply_managed_cli_update",
    "apply_runner_update",
    "cli_update_runtime",
    "inspect_runner_update",
    "maintenance_response",
    "run_maintenance",
    "runnerMaintenanceKey",
]