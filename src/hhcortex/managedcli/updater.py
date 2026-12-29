"""Managed CLI updater orchestration."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Any

import httpx

from .coordinator import WithMaintenance, WithUpdateLock
from .errors import CommandCancelled, ManagedCLIError
from .gates import blocked_by_rollback, newer_release
from .jsonutil import ZERO_TIME, atomic_json, ensure_utc, format_beijing_date
from .manifest import Installation, Inventory, State, read_state, valid_root, validate_inventory
from .models import ProviderResult, Release, Report
from .npm import (
    command,
    command_environment,
    install,
    prepare_command_directories,
    prepare_tools,
    validate,
)
from .providers import (
    COMMAND_TIMEOUT,
    MAINTENANCE_TIMEOUT,
    NPM_REGISTRY,
    OBSERVATION_WINDOW,
    PROVIDER_ALLOWLIST_ENV,
    PROVIDER_SPECS,
    enabled_providers,
    supports,
)
from .registry import candidate as registry_candidate
from .scheduler import scheduled_at
from .vendor_observation import observe_vendor_releases

# Re-exported constants are fixed safety bounds.
npmRegistry = NPM_REGISTRY
observationWindow = OBSERVATION_WINDOW
maintenanceTimeout = MAINTENANCE_TIMEOUT
commandTimeout = COMMAND_TIMEOUT
providerAllowlistEnv = PROVIDER_ALLOWLIST_ENV


def registry_redirect_check(request: httpx.Request, via: list[Any]) -> None:
    """Mirror NewManager's http.Client.CheckRedirect policy."""

    if request.url.scheme != "https" or len(via) >= 5:
        raise ManagedCLIError("refuse insecure or excessive registry redirects")


def _default_now() -> datetime:
    return datetime.now(UTC)


async def _execute_default(ctx: Any, name: str, args: list[str], dir: str, env: list[str]) -> bytes:
    from .command import execute_command

    return await execute_command(ctx, name, args, dir, env)


class Manager:
    """Coordinates managed CLI checks, updates, rollbacks and staged installs."""

    def __init__(
        self,
        root: str = "",
        *,
        client: httpx.AsyncClient | None = None,
        run_command: Any = None,
        now: Any = None,
    ) -> None:
        self.Root = root
        self.Client: httpx.AsyncClient = client or httpx.AsyncClient(
            timeout=httpx.Timeout(120.0),
            follow_redirects=False,
        )
        self.RunCommand = run_command or _execute_default
        self.Now = now or _default_now
        self.node_binary = getattr(self, "node_binary", "")
        self.npm_binary = getattr(self, "npm_binary", "")
        self.CheckRedirect = registry_redirect_check

    @property
    def nodeBinary(self) -> str:
        return self.node_binary

    @nodeBinary.setter
    def nodeBinary(self, value: str) -> None:
        self.node_binary = value

    @property
    def npmBinary(self) -> str:
        return self.npm_binary

    @npmBinary.setter
    def npmBinary(self, value: str) -> None:
        self.npm_binary = value

    # --- Helper wrappers ---

    async def command(self, name: str, args: list[str], dir: str) -> bytes:
        return await command(self, name, args, dir)

    def command_environment(self) -> list[str]:
        return command_environment(self)

    commandEnvironment = command_environment

    def prepare_command_directories(self) -> None:
        prepare_command_directories(self)

    prepareCommandDirectories = prepare_command_directories

    async def prepare_tools(self) -> None:
        await prepare_tools(self)

    prepareTools = prepare_tools

    async def candidate(self, provider: str) -> Release:
        return await registry_candidate(self, provider)

    async def install(self, provider: str, candidate: Release) -> Installation:
        return await install(self, provider, candidate)

    async def validate(self, provider: str, installed: Installation) -> None:
        await validate(self, provider, installed)

    async def save(self, state: State) -> None:
        await asyncio.to_thread(atomic_json, os.path.join(self.Root, "state.json"), state)

    # -- Public operations --------------------------------------------------------

    async def check(self) -> Report:
        return await self._run("check", "")

    async def update(self) -> Report:
        return await self._run("update", "")

    async def update_provider(self, provider: str) -> Report:
        if not supports(provider):
            raise ManagedCLIError(f'unsupported managed CLI "{provider}"')
        return await self._run("update", provider)

    async def rollback(self, provider: str) -> Report:
        return await self._run("rollback", provider)

    async def Check(self) -> Report:
        return await self.check()

    async def Update(self) -> Report:
        return await self.update()

    async def UpdateProvider(self, provider: str) -> Report:
        return await self.update_provider(provider)

    async def Rollback(self, provider: str) -> Report:
        return await self.rollback(provider)

    async def _run(self, action: str, provider: str) -> Report:
        providers: list[str] = []
        if action != "rollback":
            try:
                providers = enabled_providers()
            except ValueError as exc:
                raise ManagedCLIError(str(exc)) from exc
            if provider != "":
                if provider not in providers:
                    raise ManagedCLIError(
                        f'managed CLI "{provider}" is not enabled by {PROVIDER_ALLOWLIST_ENV}'
                    )
                providers = [provider]

        report = Report()

        async def locked() -> None:
            nonlocal report
            now = ensure_utc(self.Now())
            if action == "check" and now < scheduled_at(self.Root, now):
                return
            state = await asyncio.to_thread(read_state, self.Root)
            if action == "check":
                if format_beijing_date(state.last_check) >= format_beijing_date(now):
                    return
                await asyncio.sleep(0)
                state.last_check = now
                await self.save(state)
            report = Report(
                action=action,
                started_at=now,
                finished_at=ZERO_TIME,
                results=[],
            )
            operation_error: BaseException | None = None
            try:
                if action == "rollback":
                    await self.rollback_locked(provider, state, report)
                else:
                    await self.update_providers_locked(state, report, providers)
            except BaseException as exc:
                operation_error = exc
            report.finished_at = ensure_utc(self.Now())
            if operation_error is not None:
                report.error = str(operation_error)
            save_error: BaseException | None = None
            try:
                await asyncio.to_thread(
                    atomic_json,
                    os.path.join(self.Root, "last-report.json"),
                    report,
                )
            except BaseException as exc:
                save_error = exc
            if operation_error is not None:
                if isinstance(operation_error, asyncio.CancelledError):
                    raise operation_error
                message = str(operation_error)
                if save_error is not None:
                    message = message + "\n" + str(save_error)
                raise ManagedCLIError(message, report=report) from operation_error
            if save_error is not None:
                raise ManagedCLIError(str(save_error), report=report) from save_error

        await WithUpdateLock(self.Root, locked)
        return report

    async def update_providers_locked(
        self,
        state: State,
        report: Report,
        providers: list[str],
    ) -> None:
        candidates: Inventory = Inventory()
        failures: list[BaseException | None] = []
        tools_ready = False
        for provider in providers:
            current = state.current.get(provider) or Installation()
            result = ProviderResult(provider=provider, from_=current.version)
            err: BaseException | None = None
            try:
                candidate = await self.candidate(provider)
                if candidate.artifact is not None:
                    candidate = await observe_vendor_releases(self, state, provider, candidate)
                result.to = candidate.version
                result.status, result.message = self.release_gate(
                    state, provider, result.from_, candidate
                )
                if result.status == "":
                    if candidate.artifact is not None:
                        prepare_command_directories(self)
                    elif not tools_ready:
                        try:
                            await self.prepare_tools()
                            tools_ready = True
                        except Exception as exc:
                            err = exc
                    if err is None:
                        installed = await self.stage_candidate(state, provider, candidate)
                        candidates[provider] = installed
                        result.status = "staged"
                        result.validation = "version-and-required-arguments"
            except Exception as exc:
                err = exc
            if err is not None:
                result.status = "failed"
                result.message = str(err)
                failures.append(ManagedCLIError(f"{provider}: {err}"))
            report.results.append(result)
            if isinstance(err, CommandCancelled):
                failures.append(ManagedCLIError(err.context_error))
                break
            await asyncio.sleep(0)

        if len(candidates) != 0:
            for provider, candidate in candidates.items():
                old = state.current.get(provider)
                if old is not None:
                    state.previous[provider] = old
                state.current[provider] = candidate
                state.rejected.pop(provider, None)
            activation_error: BaseException | None = None
            try:
                await self.activate(state)
            except Exception as exc:
                activation_error = exc
            for item in report.results:
                if item.status == "staged":
                    if activation_error is None:
                        item.status = "updated"
                    else:
                        item.message = "candidate retained; activation deferred: " + str(activation_error)
            failures.append(activation_error)
        if any(failure is not None for failure in failures):
            raise ManagedCLIError("\n".join(str(failure) for failure in failures if failure is not None))

    def release_gate(
        self,
        state: State,
        provider: str,
        from_version: str,
        candidate: Release,
    ) -> tuple[str, str]:
        if candidate.version == from_version:
            return "unchanged", ""
        previous = state.current.get(provider) or Installation()
        if from_version != "" and not newer_release(
            provider, candidate, from_version, previous.published_at
        ):
            return "skipped", "automatic downgrade refused"
        if blocked_by_rollback(state, provider, candidate):
            if state.rejected.get(provider, "") == candidate.version:
                return "skipped", "this release was rolled back; waiting for a newer release"
            return "skipped", "waiting for a release newer than the rolled-back version"
        if ensure_utc(self.Now()) < ensure_utc(candidate.published) + OBSERVATION_WINDOW:
            return "skipped", "release is still in the observation window"
        return "", ""

    def releaseGate(
        self,
        state: State,
        provider: str,
        from_version: str,
        candidate: Release,
    ) -> tuple[str, str]:
        return self.release_gate(state, provider, from_version, candidate)

    async def stage_candidate(
        self,
        state: State,
        provider: str,
        candidate: Release,
    ) -> Installation:
        installed = state.candidates.get(provider) or Installation()
        cache_ok = False
        if (
            installed.version == candidate.version
            and installed.integrity == candidate.identity()
        ):
            try:
                validate_inventory(self.Root, {provider: installed})
                cache_ok = True
            except Exception:
                cache_ok = False
        if not cache_ok:
            installed = await install(self, provider, candidate)
            state.candidates[provider] = installed
            await self.save(state)
        await validate(self, provider, installed)
        return installed

    stageCandidate = stage_candidate

    async def rollback_locked(self, provider: str, state: State, report: Report) -> None:
        if not supports(provider):
            raise ManagedCLIError("rollback requires a known provider")
        if provider not in state.previous:
            raise ManagedCLIError(
                "no previous managed version available; global installations were not modified"
            )
        previous = state.previous[provider]
        current = state.current.get(provider) or Installation()
        report.results.append(
            ProviderResult(
                provider=provider,
                from_=current.version,
                to=previous.version,
                status="failed",
            )
        )
        if PROVIDER_SPECS[provider].package == "":
            prepare_command_directories(self)
        else:
            await self.prepare_tools()
        try:
            await validate(self, provider, previous)
        except Exception as exc:
            raise ManagedCLIError(f"rollback candidate validation: {exc}") from exc
        state.rejected[provider] = current.version
        state.previous[provider] = current
        state.current[provider] = previous
        await self.activate(state)
        report.results[0].status = "rolled-back"

    async def activate(self, state: State) -> None:
        async def inner() -> None:
            validate_inventory(self.Root, state.current)
            state.updated_at = ensure_utc(self.Now())
            await asyncio.sleep(0)
            await self.save(state)

        async with asyncio.timeout(MAINTENANCE_TIMEOUT.total_seconds()):
            await WithMaintenance(self.Root, inner)


def NewManager(root: str) -> Manager:
    valid_root(root)
    return Manager(root)


new_manager = NewManager


__all__ = [
    "Manager",
    "NewManager",
    "commandTimeout",
    "maintenanceTimeout",
    "new_manager",
    "npmRegistry",
    "observationWindow",
    "providerAllowlistEnv",
    "registry_redirect_check",
]