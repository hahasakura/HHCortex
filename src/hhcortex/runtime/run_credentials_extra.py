"""Deployment-registered extra run credentials."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Mapping
from typing import Any

ExtraCredentialSource = Callable[[int], Mapping[str, str] | None]

_extra_credential_mu = threading.RLock()
_extra_credential_sources: list[ExtraCredentialSource] = []


def register_extra_credential_source(src: ExtraCredentialSource | None) -> None:
    if src is None:
        return
    with _extra_credential_mu:
        _extra_credential_sources.append(src)


def extra_run_credentials(user_id: int) -> dict[str, str] | None:
    with _extra_credential_mu:
        sources = list(_extra_credential_sources)
    if not sources:
        return None
    merged: dict[str, str] = {}
    for src in sources:
        if src is None:
            continue
        values = src(user_id)
        if values:
            for name, secret in values.items():
                merged[name] = secret
    return merged


def missing_extra_credential_kinds(env: Mapping[str, str] | None, extra: Mapping[str, str] | None) -> list[str] | None:
    if not env:
        return None
    missing: list[str] = []
    extra = extra or {}
    for kind in env.values():
        kind = (kind or "").strip()
        if not kind:
            continue
        if not (extra.get(kind) or "").strip():
            missing.append(kind)
    missing.sort()
    return missing or None


def command_spec_with_credential_env(spec: Any, credential_env: Mapping[str, str], credentials: Any) -> Any:
    if not credential_env:
        return spec
    missing = missing_extra_credential_kinds(credential_env, getattr(credentials, "extra", None))
    if missing:
        raise RuntimeError(f"需求责任人未配置凭证 {'、'.join(missing)}，请先在个人配置中保存")
    from .core import BIND_EXTRA

    updated = copy.copy(spec)
    bindings = list(getattr(spec, "credential_bindings", None) or [])
    bindings.append(BIND_EXTRA)
    updated.credential_bindings = bindings
    updated.extra_credential_env = dict(credential_env)
    return updated


__all__ = [
    "ExtraCredentialSource",
    "command_spec_with_credential_env",
    "extra_run_credentials",
    "missing_extra_credential_kinds",
    "register_extra_credential_source",
]