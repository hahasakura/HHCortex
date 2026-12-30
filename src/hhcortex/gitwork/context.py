"""Small context object used by gitwork operations.

Carries tokens, credentials and executors as a tiny immutable value carrier. Functions also accept ``None`` for an empty context.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _is_cancellable(value: Any) -> bool:
    if value is None:
        return False
    for name in ("cancelled", "is_cancelled", "is_set", "done", "err"):
        if callable(getattr(value, name, None)):
            return True
    return False


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            pass
    for name in ("is_cancelled", "is_set", "done"):
        fn = getattr(ctx, name, None)
        if callable(fn):
            try:
                if fn():
                    return True
            except Exception:
                pass
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            if err() is not None:
                return True
        except Exception:
            pass
    return False


class Context:
    """Immutable context value map with ``with*`` helpers."""

    __slots__ = ("_base", "values")

    def __init__(self, values: dict[Any, Any] | None = None, base: Any = None) -> None:
        self.values = dict(values or {})
        self._base = base

    def get(self, key: Any, default: Any = None) -> Any:
        return self.values.get(key, default)

    def with_value(self, key: Any, value: Any) -> Context:
        values = dict(self.values)
        values[key] = value
        return Context(values, self._base)

    def is_cancelled(self) -> bool:
        return _ctx_cancelled(self._base) if self._base is not None else False

    def cancelled(self) -> bool:
        return self.is_cancelled()

    def done(self) -> bool:
        return self.is_cancelled()

    def err(self) -> BaseException | None:
        base = self._base
        if base is None:
            return None
        err_fn = getattr(base, "err", None)
        if callable(err_fn):
            try:
                return err_fn()
            except Exception:
                return None
        return None


def as_context(ctx: Any) -> Context:
    if isinstance(ctx, Context):
        return ctx
    if ctx is None:
        return Context()
    getter = getattr(ctx, "get", None)
    if callable(getter):
        return _ForeignContext(ctx)
    return Context(base=ctx if _is_cancellable(ctx) else None)


class _ForeignContext(Context):
    """Adapt a Mapping-like context object (for tests using simple fakes)."""

    def __init__(self, source: Any) -> None:
        super().__init__(base=source if _is_cancellable(source) else None)
        self._source = source

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self._source.get(key, default)
        except Exception:
            return getattr(self._source, str(key), default)

    def with_value(self, key: Any, value: Any) -> Context:
        source = self._source
        if isinstance(source, Mapping):
            # Copy the mapping's entries, not its ``values`` method: ASGI
            # Request objects and other Mapping subclasses expose a callable
            # ``values`` attribute.
            values: dict[Any, Any] = dict(source)
        else:
            source_values = getattr(source, "values", None)
            values = dict(source_values) if isinstance(source_values, dict) else {}
        values[key] = value
        return Context(values, self._base)


def is_context(value: Any) -> bool:
    return isinstance(value, Context)