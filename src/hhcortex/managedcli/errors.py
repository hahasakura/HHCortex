"""Errors shared by the managed CLI updater."""

from __future__ import annotations

from typing import Any


class ManagedCLIError(Exception):
    """Base error for managed CLI operations.

    ``report`` holds the partial report produced before the failure, so callers
    can inspect how far an operation progressed.
    """

    def __init__(self, message: str, *, report: Any = None) -> None:
        super().__init__(message)
        self.report = report


class CommandError(ManagedCLIError):
    """A child command failed or produced invalid output."""

    def __init__(self, message: str, *, output: bytes = b"", returncode: int | None = None) -> None:
        super().__init__(message)
        self.output = output
        self.returncode = returncode


class CommandCancelled(ManagedCLIError):
    """The current task was cancelled or timed out while running a command."""

    cancelled_command = True

    def __init__(self, message: str, *, kind: str = "canceled") -> None:
        super().__init__(message)
        self.kind = kind
        self.output = b""

    @property
    def context_error(self) -> str:
        if self.kind == "deadline":
            return "context deadline exceeded"
        return "context canceled"


def join_errors(errors: list[BaseException | None]) -> BaseException | None:
    """Combine failures collected by the updater."""

    present = [err for err in errors if err is not None]
    if not present:
        return None
    if len(present) == 1:
        return present[0]
    joined = ManagedCLIError("\n".join(str(err) for err in present))
    joined.errors = present  # type: ignore[attr-defined]
    return joined


def join_error_messages(errors: list[BaseException | None]) -> str:
    return "\n".join(str(err) for err in errors if err is not None)