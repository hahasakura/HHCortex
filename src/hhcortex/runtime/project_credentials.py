"""Project credential environment scoping and output redaction."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

from hhcortex.domain.project import validate_project_credential_variable

DSH_PROJECT_CREDENTIAL_KEYS_ENV = "AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS"
dshProjectCredentialKeysEnv = DSH_PROJECT_CREDENTIAL_KEYS_ENV

_project_credential_env_key = object()


class _ProjectCredentialContext:
    """Carry per-command project credentials."""

    def __init__(self, base: Any = None, env: Mapping[str, str] | None = None) -> None:
        self.base = base
        self.values: dict[Any, Any] = {}
        if isinstance(base, _ProjectCredentialContext):
            self.values.update(base.values)
            self.parent = base
        else:
            self.parent = None
        if env is not None:
            self.values[_project_credential_env_key] = dict(env)
        self.cancelled = bool(getattr(base, "cancelled", False)) if base is not None else False


def with_project_credential_env(ctx: Any, env: Mapping[str, str] | None) -> Any:
    if not env:
        return ctx
    return _ProjectCredentialContext(ctx, env)


def _clear_project_credential_env(ctx: Any) -> Any:
    """Copy a context with the project credential environment value."""
    if ctx is None:
        return None
    if isinstance(ctx, _ProjectCredentialContext):
        cleared = _ProjectCredentialContext.__new__(_ProjectCredentialContext)
        cleared.values = {
            key: value
            for key, value in ctx.values.items()
            if key is not _project_credential_env_key
        }
        cleared.base = ctx.base
        cleared.parent = ctx.parent
        cleared.cancelled = ctx.cancelled
        return cleared
    value_method = getattr(ctx, "value", None)
    if not callable(value_method):
        return ctx

    class _ClearedProjectCredentialContext:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def value(self, key: Any, default: Any = None) -> Any:
            if key is _project_credential_env_key:
                return None
            try:
                return value_method(key, default)
            except Exception:
                return default

    return _ClearedProjectCredentialContext(ctx)


def project_credential_env_from_context(ctx: Any) -> Mapping[str, str] | None:
    if ctx is None:
        return None
    if isinstance(ctx, _ProjectCredentialContext):
        value = ctx.values.get(_project_credential_env_key)
        return value if isinstance(value, dict) else None
    getter = getattr(ctx, "value", None)
    if callable(getter):
        try:
            return getter(_project_credential_env_key)
        except Exception:
            return None
    return None


def _merge_env(base: Mapping[str, str] | None, extra: Mapping[str, str]) -> dict[str, str]:
    out = dict(base or {})
    out.update(extra)
    return out


def sandbox_command_environment(ctx: Any, command: Any, profile: Mapping[str, str] | None) -> Any:
    """Apply project credentials to a CommandSpec-like object (returns a copy)."""
    import copy

    updated = copy.copy(command)
    environment = dict(getattr(command, "environment", None) or {})
    env = project_credential_env_from_context(ctx) or {}
    if not env:
        env = getattr(command, "project_credential_env", None) or {}
    if _is_deepseek(command):
        keys = sorted(env.keys()) if not getattr(command, "network_isolated", False) else []
        environment = _merge_env(environment, {DSH_PROJECT_CREDENTIAL_KEYS_ENV: ",".join(keys)})
    _set_environment(updated, environment)
    if not env:
        return _with_codex_shell_credentials(updated)
    occupied: set[str] = set()
    for name in (profile or {}):
        occupied.add(name.upper())
    for name in environment:
        occupied.add(name.upper())
    for name in env:
        validate_project_credential_variable(name)
        if name.upper() in occupied:
            raise RuntimeError(f"项目凭据环境变量 {name} 与沙箱配置或执行器冲突")
    _set_project_credential_env(updated, dict(env))
    if environment.get("OTEL_LOG_TOOL_DETAILS", "") != "":
        _set_environment(updated, _merge_env(environment, {"OTEL_LOG_TOOL_DETAILS": "0"}))
    return _with_codex_shell_credentials(updated)


def _is_deepseek(command: Any) -> bool:
    provider = getattr(command, "provider", "")
    if provider == "dsh":
        return True
    try:
        from .agent_cli import AGENT_CLI_DEEP_SEEK
    except Exception:
        return False
    return provider == AGENT_CLI_DEEP_SEEK


def _set_environment(command: Any, environment: dict[str, str]) -> None:
    command.environment = environment


def _set_project_credential_env(command: Any, env: dict[str, str]) -> None:
    if hasattr(command, "project_credential_env"):
        command.project_credential_env = env
    else:
        command.project_credential_env = env


def _with_codex_shell_credentials(command: Any) -> Any:
    try:
        from .core import with_codex_shell_credentials
    except ImportError:
        return command
    return with_codex_shell_credentials(command)


def project_credential_redactor(env: Mapping[str, str] | None) -> Callable[[str], str] | None:
    if not env:
        return None
    values: set[str] = set()
    for value in env.values():
        for part in str(value).split("\n"):
            part = part.removesuffix("\r")
            if part == "":
                continue
            values.add(part)
            values.add(urllib.parse.quote_plus(part))
            values.add(urllib.parse.quote(part, safe=""))
            values.add(_go_json_inner(part))
    keys = sorted(values, key=lambda item: (-len(item), item))
    # String replacement runs in one pass, left-to-right, first listed key wins;
    # pairs are ordered longest-first with deterministic order for equal lengths.

    def mask(line: str) -> str:
        result = line
        for value in keys:
            if value:
                result = result.replace(value, "[redacted]")
        return result

    def replace(line: str) -> str:
        masked = mask(line)
        trimmed = line.strip()
        if masked == line or not trimmed.startswith(("{", "[")):
            return masked
        try:
            parsed = json.loads(line)
        except ValueError:
            return masked
        redacted = _redact_credential_json(parsed, mask)
        try:
            return json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return masked

    return replace


def _go_json_inner(part: str) -> str:
    encoded = json.dumps(part, ensure_ascii=False)
    if encoded.startswith('"') and encoded.endswith('"'):
        return encoded[1:-1]
    return encoded


def _redact_credential_json(value: Any, mask: Callable[[str], str]) -> Any:
    if isinstance(value, dict):
        return {key: _redact_credential_json(field, mask) for key, field in value.items()}
    if isinstance(value, list):
        return [_redact_credential_json(field, mask) for field in value]
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        raw = str(value)
        masked = mask(raw)
        return masked if masked != raw else value
    return value


__all__ = [
    "DSH_PROJECT_CREDENTIAL_KEYS_ENV",
    "dshProjectCredentialKeysEnv",
    "project_credential_env_from_context",
    "project_credential_redactor",
    "sandbox_command_environment",
    "with_project_credential_env",
]