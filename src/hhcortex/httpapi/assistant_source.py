"""Assistant source snapshot confinement."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ALLOWED_EXTENSIONS = {".go", ".js", ".css", ".html", ".md", ".sql", ".yaml", ".yml"}


@dataclass
class AssistantSource:
    path: str = ""
    line: int = 0
    text: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"path": self.path, "line": self.line, "text": self.text}


def assistant_source_root() -> str:
    root = os.environ.get("AGENTFLOW_ASSISTANT_SOURCE_DIR", "").strip()
    if not root:
        return ""
    try:
        return os.path.realpath(root)
    except OSError:
        return root


def assistant_source_allowed(path: str) -> bool:
    normalized = (path or "").replace("\\", "/")
    if normalized == "" or normalized.startswith("/") or ":" in normalized.split("/", 1)[0]:
        return False
    parts = normalized.split("/")
    if any(part in ("", "..") for part in parts):
        return False
    for part in parts:
        if part.startswith(".") or part in ("vendor", "node_modules"):
            return False
    suffix = os.path.splitext(normalized)[1]
    if suffix in _ALLOWED_EXTENSIONS:
        return True
    return normalized == "go.mod"


def assistant_source_files(root: str) -> list[str]:
    if not root:
        raise ValueError("source snapshot not configured")
    base = Path(root).resolve()
    if not base.is_dir():
        raise ValueError("source snapshot unavailable")
    files: list[str] = []
    for current, dirs, names in os.walk(base, followlinks=False):
        current_path = Path(current)
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".") and d not in ("node_modules", "vendor") and not (current_path / d).is_symlink()
        ]
        for name in names:
            target = current_path / name
            if target.is_symlink():
                continue
            rel = target.relative_to(base).as_posix()
            if assistant_source_allowed(rel):
                files.append(rel)
                if len(files) > 10000:
                    raise ValueError("source snapshot too large")
    files.sort()
    return files


class AssistantSourceMixin:
    """Source snapshot helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AssistantSource",
    "AssistantSourceMixin",
    "assistant_source_allowed",
    "assistant_source_files",
    "assistant_source_root",
    "register_routes",
]