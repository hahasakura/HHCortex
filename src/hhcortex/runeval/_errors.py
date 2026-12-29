"""Errors raised by the runeval port."""

from __future__ import annotations


class RunevalError(ValueError):
    """Error text matches the runeval error returned to callers."""

    def __init__(self, message: str) -> None:
        super().__init__(message)