"""Application service error kinds, independent of HTTP transport."""

from __future__ import annotations

from enum import IntEnum


class Kind(IntEnum):
    INVALID = 1
    NOT_FOUND = 2
    CONFLICT = 3
    FORBIDDEN = 4
    # UNAVAILABLE means a required dependency is not configured.
    UNAVAILABLE = 5
    # UPSTREAM means a dependency was configured but failed.
    UPSTREAM = 6


class AppError(Exception):
    """Carries a user-facing message plus optional extra response fields."""

    def __init__(self, kind: Kind, message: str, fields: dict | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.fields: dict = dict(fields) if fields else {}

    def __str__(self) -> str:
        return self.message

    def with_field(self, key: str, value: object) -> AppError:
        self.fields[key] = value
        return self

    with_ = with_field


def new(kind: Kind, message: str) -> AppError:
    return AppError(kind, message)


def newf(kind: Kind, fmt: str, *args: object) -> AppError:
    return AppError(kind, fmt % args if args else fmt)


def is_app_error(err: BaseException) -> AppError | None:
    """Return err if it is (or wraps) an AppError."""
    if isinstance(err, AppError):
        return err
    cause = getattr(err, "__cause__", None)
    if isinstance(cause, AppError):
        return cause
    return None