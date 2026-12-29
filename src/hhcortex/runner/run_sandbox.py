"""Run-end sandbox reuse registry and sandbox requirement resolution."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import posixpath
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.constants import (
    RuntimeAuthLocal,
    RuntimeAuthPersonal,
    SandboxDriverDocker,
)

RUN_SANDBOX_IDLE_TTL = 30 * 60.0
runSandboxIdleTTL = RUN_SANDBOX_IDLE_TTL


@dataclass
class RunSandbox:
    run_id: str = ""
    mu: threading.Lock = None  # type: ignore[assignment]
    sandbox: Any = None
    active: int = 0
    last_used: dt.datetime | None = None

    def __post_init__(self) -> None:
        if self.mu is None:
            self.mu = threading.Lock()


def prepares_borrowed_checkout(inv) -> bool:
    if inv is None:
        return False
    from .outputs import invocation_repositories

    return any(bool(repo.preserve_checkout) for repo in invocation_repositories(inv))


def runner_task_sandbox_driver(task) -> str:
    sandbox = getattr(task, "sandbox", None)
    if sandbox is None:
        return "local"
    profile = getattr(sandbox, "profile", None)
    if profile is None:
        return "local"
    return str(getattr(profile, "driver", "") or "").strip() or "local"


def _once(callback: Callable[[], Any]) -> Callable[[], None]:
    done = threading.Event()
    lock = threading.Lock()

    def run() -> None:
        if done.is_set():
            return
        with lock:
            if done.is_set():
                return
            done.set()
        callback()

    return run


async def acquire_execution_task_sandbox(daemon, ctx: Any, task) -> tuple[Any, Callable[[], None] | None, BaseException | None]:
    if task.sandbox is not None:
        return await acquire_task_sandbox(daemon, ctx, task)
    if prepares_borrowed_checkout(task.invocation):
        return None, None, RuntimeError("shared checkout preparation requires the frozen LOOP sandbox")
    return None, (lambda: None), None


def task_repository_context(daemon, ctx: Any, task, sandbox: Any, inv: Any) -> Any:
    if prepares_borrowed_checkout(inv):
        from hhcortex.runtime.core import RunCredentials
        from hhcortex.runtime.workspace_git import with_sandbox_git

        from .git_http import invocation_git_credentials

        credentials = invocation_git_credentials(inv)
        if credentials is not None:
            credentials.git_ssh_keys = getattr(inv, "git_ssh_keys", None) or {}
        else:
            credentials = RunCredentials(git_ssh_keys=getattr(inv, "git_ssh_keys", None) or {})
        return with_sandbox_git(ctx, sandbox, credentials)
    from hhcortex.runtime.repository_cache import with_repository_cache_for

    return with_repository_cache_for(ctx, runner_task_sandbox_driver(task))


async def acquire_task_sandbox(daemon, ctx: Any, task) -> tuple[Any, Callable[[], None] | None, BaseException | None]:
    if task.sandbox is None:
        return None, None, RuntimeError("frozen run sandbox definition is required")
    from hhcortex.runtime.privileged_sandbox import with_privileged_sandbox_setting
    from hhcortex.runtime.remote_sandbox import open_remote_sandbox

    ctx = with_privileged_sandbox_setting(ctx, daemon.client.privileged_sandbox_setting)
    requirements, resources = task_sandbox_spec(task)
    key, sandbox_id, shared = run_sandbox_key(task, requirements, resources)
    if not shared or daemon.cfg.disable_run_sandbox_reuse:
        sandbox, err = await open_remote_sandbox(
            ctx,
            task.id,
            daemon.task_workspace(task),
            task.sandbox.profile,
            requirements,
            resources,
        )
        if err is not None:
            return None, None, err
        if sandbox is None:
            return None, None, RuntimeError("sandbox was not created")

        async def close_background() -> None:
            try:
                await sandbox.close(None)
            except Exception:
                pass

        def release() -> None:
            try:
                asyncio.get_running_loop().create_task(close_background())
            except RuntimeError:
                pass

        return sandbox, release, None
    with daemon.run_sandbox_mu:
        if daemon.run_sandboxes is None:
            daemon.run_sandboxes = {}
        entry = daemon.run_sandboxes.get(key)
        if entry is None:
            entry = RunSandbox(run_id=task.run_id)
            daemon.run_sandboxes[key] = entry
        entry.active += 1

    def _release_once() -> None:
        with daemon.run_sandbox_mu:
            entry.active -= 1
            entry.last_used = dt.datetime.now(dt.UTC)

    release = _once(_release_once)
    with entry.mu:
        if entry.sandbox is None:
            sandbox, err = await open_remote_sandbox(
                ctx,
                sandbox_id,
                daemon.task_workspace(task),
                task.sandbox.profile,
                requirements,
                resources,
            )
            if err is not None:
                release()
                return None, None, err
            if sandbox is None:
                release()
                return None, None, RuntimeError("sandbox was not created")
            entry.sandbox = sandbox
        return entry.sandbox, release, None


async def close_run_sandboxes(daemon, ctx: Any, run_id: str) -> None:
    await close_shared_sandboxes(daemon, ctx, lambda entry: entry.run_id == run_id)


def touch_run_sandboxes(daemon, run_id: str) -> None:
    with daemon.run_sandbox_mu:
        for entry in (daemon.run_sandboxes or {}).values():
            if entry.run_id == run_id and entry.last_used is not None:
                entry.last_used = dt.datetime.now(dt.UTC)


async def reap_idle_run_sandboxes(daemon, ctx: Any, idle: float) -> None:
    cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=idle)
    await close_shared_sandboxes(
        daemon,
        ctx,
        lambda entry: entry.active == 0 and entry.last_used is not None and entry.last_used < cutoff,
    )


async def close_all_run_sandboxes(daemon, ctx: Any) -> None:
    await close_shared_sandboxes(daemon, ctx, lambda _entry: True)


async def close_shared_sandboxes(daemon, ctx: Any, match: Callable[[RunSandbox], bool]) -> None:
    entries: list[RunSandbox] = []
    with daemon.run_sandbox_mu:
        for key, entry in list((daemon.run_sandboxes or {}).items()):
            if match(entry):
                entries.append(entry)
                daemon.run_sandboxes.pop(key, None)
    for entry in entries:
        with entry.mu:
            sandbox = entry.sandbox
            entry.sandbox = None
        if sandbox is not None:
            try:
                await sandbox.close(ctx)
            except Exception:
                pass


def _wire_value(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "to_wire"):
        return _wire_value(value.to_wire())
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_wire_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire_value(item) for key, item in value.items()}
    if hasattr(value, "__dataclass_fields__"):
        import dataclasses

        return {f.name: _wire_value(getattr(value, f.name, None)) for f in dataclasses.fields(value)}
    return str(value)


def run_sandbox_key(task, requirements: Any, resources: Any) -> tuple[str, str, bool]:
    run_id = (task.run_id or "").strip()
    if not run_id or task.sandbox is None or not shared_run_workspace(task.workspace or ""):
        return "", "", False
    try:
        spec = json.dumps(
            {
                "Profile": _wire_value(task.sandbox.profile),
                "Requirements": _wire_value(requirements),
                "Resources": _wire_value(resources),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        return "", "", False
    import hashlib

    fingerprint = hashlib.sha256(spec).hexdigest()[:12]
    return f"{run_id}|{fingerprint}", f"rt-run-{container_safe(run_id)}-{fingerprint}", True


def shared_run_workspace(workspace: str) -> bool:
    cleaned = posixpath.normpath(workspace.replace("\\", "/"))
    parts = cleaned.split("/")
    return (
        len(parts) == 3
        and parts[0] == "runs"
        and parts[1] not in ("", ".", "..")
        and parts[2] == "workspace"
    )


def container_safe(value: str) -> str:
    out: list[str] = []
    for ch in value:
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "-_.":
            out.append(ch)
        else:
            out.append("-")
    return "".join(out)


def _provider_requirements(provider: str):
    from hhcortex.runtime.core import SandboxRequirements

    try:
        from hhcortex.runtime.agent_cli import provider_requirements
    except Exception:
        provider_requirements = None
    if provider_requirements is not None:
        try:
            value = provider_requirements(provider)
            if value is not None:
                return value
        except Exception:
            pass
    # Fallback covering the static CLI requirements used by Docker sandboxes.
    if provider == "claude-code":
        from hhcortex.runtime.core import CLIStateRequirement

        return SandboxRequirements(
            private_home=True,
            cli_states=[CLIStateRequirement(directory=".claude", files=[".claude.json"])],
        )
    if provider == "codex":
        from hhcortex.runtime.core import CLIStateRequirement

        return SandboxRequirements(
            private_home=True,
            cli_states=[CLIStateRequirement(directory=".codex")],
        )
    if provider == "codebuddy":
        from hhcortex.runtime.core import CLIStateRequirement

        return SandboxRequirements(
            private_home=True,
            cli_states=[CLIStateRequirement(directory=".codebuddy", files=[".codebuddy.json"])],
        )
    if provider in ("opencode", "kimi", "pi", "dsh", "agy", "cursor", "zcode"):
        return SandboxRequirements(private_home=True)
    return SandboxRequirements()


def task_sandbox_spec(task) -> tuple[Any, Any]:
    from hhcortex.runtime.core import CLIStateRequirement, SandboxRequirements

    resources = _resources_for(task.sandbox)
    driver = str(getattr(getattr(task.sandbox, "profile", None), "driver", "") or "").strip()
    codex_login_relay = (
        task.invocation is not None
        and getattr(task.invocation, "credential_source", "") == RuntimeAuthLocal
        and task.provider == "codex"
        and driver == SandboxDriverDocker
    )
    frozen = getattr(task.sandbox, "requirements", None)
    if frozen is not None:
        states = [
            CLIStateRequirement(directory=state.directory, files=list(state.files or []))
            for state in (getattr(frozen, "cli_states", None) or [])
        ]
        requirements = SandboxRequirements(
            cli_states=states,
            private_home=bool(getattr(frozen, "private_home", False)),
            bun_fs=bool(getattr(frozen, "bun_fs", False)),
            runner_login_relay=bool(getattr(frozen, "runner_login_relay", False)) or codex_login_relay,
        )
        return requirements, resources
    requirements = _provider_requirements(task.provider)
    requirements.runner_login_relay = codex_login_relay
    if task.invocation is not None and getattr(task.invocation, "credential_source", "") != RuntimeAuthPersonal:
        if task.provider == "codex":
            requirements.cli_states = [CLIStateRequirement(directory=".codex")]
        elif task.provider == "claude-code":
            requirements.cli_states = [CLIStateRequirement(directory=".claude", files=[".claude.json"])]
        elif task.provider == "codebuddy":
            requirements.cli_states = [CLIStateRequirement(directory=".codebuddy", files=[".codebuddy.json"])]
    return requirements, resources


def _resources_for(sandbox: Any) -> Any:
    from hhcortex.runtime.sandbox_environment import SandboxResources

    try:
        resources = SandboxResources()
    except Exception:
        resources = type("SandboxResources", (), {})()
    dockerfile = getattr(sandbox, "dockerfile", None)
    if dockerfile is not None:
        try:
            resources.dockerfile = dockerfile
        except Exception:
            pass
    return resources


def acquire_existing_task_sandbox(daemon, task) -> tuple[Any, Callable[[], None] | None]:
    if task.sandbox is None or daemon.cfg.disable_run_sandbox_reuse:
        return None, None
    requirements, resources = task_sandbox_spec(task)
    key, _, shared = run_sandbox_key(task, requirements, resources)
    if not shared:
        return None, None
    entry = None
    with daemon.run_sandbox_mu:
        entry = (daemon.run_sandboxes or {}).get(key)
        if entry is None:
            return None, None
        entry.active += 1

    def _dec() -> None:
        with daemon.run_sandbox_mu:
            entry.active -= 1
            entry.last_used = dt.datetime.now(dt.UTC)

    release = _once(_dec)
    with entry.mu:
        sandbox = entry.sandbox
    if sandbox is None:
        release()
        return None, None
    return sandbox, release


__all__ = [
    "RUN_SANDBOX_IDLE_TTL",
    "RunSandbox",
    "acquire_execution_task_sandbox",
    "acquire_existing_task_sandbox",
    "acquire_task_sandbox",
    "close_all_run_sandboxes",
    "close_run_sandboxes",
    "close_shared_sandboxes",
    "container_safe",
    "prepares_borrowed_checkout",
    "reap_idle_run_sandboxes",
    "runSandboxIdleTTL",
    "run_sandbox_key",
    "runner_task_sandbox_driver",
    "shared_run_workspace",
    "task_repository_context",
    "task_sandbox_spec",
    "touch_run_sandboxes",
]