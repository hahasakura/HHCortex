"""Safe identifier normalization."""

from __future__ import annotations


def safe_id(v: str) -> str:
    """Keep only lowercase ASCII letters, digits and hyphens, capped at 48 chars."""
    out: list[str] = []
    for ch in v.lower():
        if "a" <= ch <= "z" or "0" <= ch <= "9" or ch == "-":
            out.append(ch)
    return "".join(out)[:48]


__all__ = ["safe_id"]