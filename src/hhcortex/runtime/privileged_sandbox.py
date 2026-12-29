"""Trusted privileged Docker sandbox policy carried through a context."""

from __future__ import annotations

import contextvars
import inspect
from collections.abc import Callable
from typing import Any

PrivilegedSandboxSettingLookup = Callable[[Any], Any]

_privileged_lookup_var: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "privileged_sandbox_setting_lookup", default=None
)


class _PrivilegedContext:
    """Thin context wrapper carrying a policy lookup."""

    def __init__(self, base: Any = None, lookup: Any = None) -> None:
        self.base = base
        self.lookup = lookup
        self.cancelled = bool(getattr(base, "cancelled", False)) if base is not None else False

    def value(self, key: Any = None) -> Any:
        _ = key
        return self.lookup

    def check(self) -> BaseException | None:
        check = getattr(self.base, "check", None)
        if callable(check):
            try:
                return check()
            except Exception as exc:
                return exc
        return None


def _current_lookup(ctx: Any = None) -> Any:
    if isinstance(ctx, _PrivilegedContext):
        if ctx.lookup is not None:
            return ctx.lookup
        return _lookup_from_parent(ctx.base)
    return _lookup_from_parent(ctx)


def _lookup_from_parent(ctx: Any) -> Any:
    if ctx is None:
        return _privileged_lookup_var.get()
    if isinstance(ctx, dict):
        return ctx.get("privileged_sandbox_setting")
    value = getattr(ctx, "privileged_sandbox_setting", None)
    if callable(value):
        return value
    if value is not None:
        return value
    getter = getattr(ctx, "value", None)
    if callable(getter):
        try:
            found = getter("privileged_sandbox_setting")
            if found is not None:
                return found
        except Exception:
            pass
    try:
        return _privileged_lookup_var.get()
    except Exception:
        return None


def with_privileged_sandbox_setting(ctx: Any, lookup: Any) -> Any:
    if ctx is None:
        token = _privileged_lookup_var.set(lookup)
        _ = token
        return _PrivilegedContext(None, lookup)
    return _PrivilegedContext(ctx, lookup)


WithPrivilegedSandboxSetting = with_privileged_sandbox_setting


async def _invoke_lookup(lookup: Any, ctx: Any) -> tuple[bool, BaseException | None]:
    try:
        result = lookup(ctx)
        if inspect.isawaitable(result):
            result = await result
        return bool(result), None
    except Exception as exc:
        return False, exc


async def check_privileged_sandbox(ctx: Any = None, lookup: Any = None) -> None:
    effective = lookup if lookup is not None else _current_lookup(ctx)
    if effective is not None:
        allowed, err = await _invoke_lookup(effective, ctx)
        if err is not None:
            raise RuntimeError(f"读取执行机器的特权 Docker 沙箱配置失败: {err}") from err
        if allowed:
            return
    raise RuntimeError("当前执行机器的特权 Docker 沙箱已关闭，请在「设置 → 执行机器」中开启")


__all__ = [
    "PrivilegedSandboxSettingLookup",
    "WithPrivilegedSandboxSetting",
    "check_privileged_sandbox",
    "with_privileged_sandbox_setting",
]
