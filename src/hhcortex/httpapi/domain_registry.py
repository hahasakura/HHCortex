"""Central registration of all domain HTTP routes.

Each ``hhcortex.httpapi`` domain module that owns routes exports
``register_routes(server)``. :func:`register_all_routes` discovers these
modules, imports them lazily and invokes ``register_routes(server)`` in a
deterministic order so handlers that share state (``server.handlers[...]`` /
``server.<domain>``) can rely on their domain owner being registered first.

Modules without ``register_routes`` (foundation helpers, pure helper modules)
are skipped silently. Registration failures are recorded on the server and,
with ``strict=True``, re-raised.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterable
from typing import Any

# Domains whose handler instance may be looked up by other domains are
# registered first, in dependency order. Everything else follows sorted.
_PRIORITY: tuple[str, ...] = (
    "auth",
    "users",
    "tokens",
    "projects",
    "insights",
    "business_domains",
    "catalog",
    "issues",
    "tasks",
    "runs",
    "stream",
    "runners",
    "assistant",
    "evolution",
    "mcp",
    "market",
    "skillhub",
    "schedule",
)

# Foundation modules that never register HTTP routes.
_FOUNDATION: frozenset[str] = frozenset(
    {
        "__init__",
        "domain_registry",
        "server",
        "gin_helpers",
        "auth_context",
        "project_access",
        "platform_public_url",
        "studio",
        "language",
        "trailing_slash_compat",
        "binary_artifact",
        "feature_model",
        "inflight",
    }
)


def _module_names(skip: Iterable[str] = ()) -> list[str]:
    package = importlib.import_module("hhcortex.httpapi")
    skip_set = set(skip) | set(_FOUNDATION)
    discovered = {
        info.name
        for info in pkgutil.iter_modules(package.__path__)
        if not info.ispkg and info.name not in skip_set
    }
    ordered: list[str] = []
    for name in _PRIORITY:
        if name in discovered:
            ordered.append(name)
            discovered.discard(name)
    ordered.extend(sorted(discovered))
    return ordered


def register_all_routes(server: Any, *, strict: bool = False, skip: Iterable[str] = ()) -> list[str]:
    """Import every domain module and call its ``register_routes(server)``.

    Returns the list of module names that were registered. On failure the
    exception is stored in ``server._route_registration_errors`` (a list of
    ``(module_name, exc)`` tuples); when ``strict`` is true it is re-raised.
    """
    registered: list[str] = []
    errors: list[tuple[str, BaseException]] = list(getattr(server, "_route_registration_errors", None) or [])
    for name in _module_names(skip):
        try:
            module = importlib.import_module(f"hhcortex.httpapi.{name}")
        except ImportError as exc:
            errors.append((name, exc))
            if strict:
                raise
            continue
        register = getattr(module, "register_routes", None)
        if not callable(register):
            continue
        try:
            register(server)
        except Exception as exc:
            errors.append((name, exc))
            if strict:
                raise
            continue
        registered.append(name)
    server._route_registration_errors = errors
    return registered


# Backwards-friendly alias used by CLI wiring.
register_domain_routes = register_all_routes


__all__ = ["register_all_routes", "register_domain_routes"]