"""Shared helpers for the eng_workspace Python lane.

Keeps duck-typed access to the store and to optional cross-lane modules in one
place so every workspace module imports cleanly while other lanes are landing.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

_DOMAIN_ATTRS = (
    "runs",
    "runners",
    "catalog",
    "projects",
    "project_credentials",
    "users",
    "previews",
    "assistant",
    "tasks",
    "issues",
    "evolution",
    "engine_instances",
    "conversation_sandbox",
    "git_http_hosts",
    "ssh_hosts",
    "https_hosts",
    "platform_settings",
)


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def repo_call(repo: Any, method: str, *args: Any, domain: str | None = None, **kwargs: Any) -> Any:
    """Call a store method whether the store is flat or split by domain repo."""
    if repo is None:
        raise RuntimeError(f"repository is unavailable for {method}")
    candidates: list[Any] = []
    if domain:
        candidates.append(getattr(repo, domain, None))
    else:
        candidates.append(repo)
    if not domain:
        for attr in _DOMAIN_ATTRS:
            candidates.append(getattr(repo, attr, None))
    else:
        # A fake may expose a flat helper instead of the domain repo.
        candidates.append(repo)
    for target in candidates:
        fn = getattr(target, method, None)
        if callable(fn):
            return await maybe_await(fn(*args, **kwargs))
    raise AttributeError(f"store has no method {method}")


def repo_method(repo: Any, method: str, *, domain: str | None = None) -> Any:
    if repo is None:
        return None
    if domain:
        target = getattr(repo, domain, None)
        fn = getattr(target, method, None)
        if callable(fn):
            return fn
    fn = getattr(repo, method, None)
    if callable(fn):
        return fn
    for attr in _DOMAIN_ATTRS:
        fn = getattr(getattr(repo, attr, None), method, None)
        if callable(fn):
            return fn
    return None


def repo_has_method(repo: Any, method: str, *, domain: str | None = None) -> bool:
    return repo_method(repo, method, domain=domain) is not None


def model_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def run_repositories(run: Any) -> list[Any]:
    """Return run_repository_contexts without duplicating domain helpers."""
    if run is None:
        return []
    try:
        from hhcortex.domain.run import run_repository_contexts

        return list(run_repository_contexts(run))
    except Exception:
        repos = getattr(run, "repositories", None) or []
        if repos:
            return list(repos)
        rc = getattr(run, "repository", None)
        if rc is not None and (getattr(rc, "repository_id", "") or "").strip():
            return [rc]
        return []


def run_uses_conversation_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_uses_conversation_workspace as helper

        return helper(run)
    except Exception:
        ec = getattr(run, "execution_context", None)
        return bool(getattr(ec, "clarification_input", None) is not None and False)


def is_evolution_replay(run: Any) -> bool:
    try:
        from hhcortex.domain.evolution import is_evolution_replay as helper

        return helper(getattr(run, "execution_context", None))
    except Exception:
        return bool(getattr(getattr(run, "execution_context", None), "evolution_replay_id", ""))


def utcnow() -> Any:
    import datetime as dt

    return dt.datetime.now(dt.UTC)


def ensure_utc(value: Any) -> Any:
    import datetime as dt

    if value is None:
        return None
    if isinstance(value, dt.datetime) and value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value


def is_zero_time(value: Any) -> bool:
    import datetime as dt

    if value is None:
        return True
    if isinstance(value, dt.datetime):
        return value.year <= 1 or value == dt.datetime.min or value.timestamp() == 0
    return False


def shell_single_quote(value: str) -> str:
    return "'" + (value or "").replace("'", "'\"'\"'") + "'"


def safe_runner_path(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return "node"
    out = []
    for ch in value:
        if ch.isascii() and (ch.isalnum() or ch in "._-"):
            out.append(ch)
        else:
            out.append("-")
    return "".join(out) or "node"


async def call_optional(obj: Any, method: str, *args: Any, default: Any = None, **kwargs: Any) -> Any:
    fn = getattr(obj, method, None)
    if callable(fn):
        return await maybe_await(fn(*args, **kwargs))
    return default


def get_optional(obj: Any, method: str) -> Any:
    fn = getattr(obj, method, None)
    if callable(fn):
        return fn
    return None


def sleep_seconds(seconds: float) -> Any:
    return asyncio.sleep(seconds)


__all__ = [
    "call_optional",
    "ensure_utc",
    "get_optional",
    "is_evolution_replay",
    "is_zero_time",
    "maybe_await",
    "model_field",
    "repo_call",
    "repo_has_method",
    "repo_method",
    "run_repositories",
    "run_uses_conversation_workspace",
    "safe_runner_path",
    "shell_single_quote",
    "sleep_seconds",
    "utcnow",
]