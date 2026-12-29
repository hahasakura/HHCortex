"""Sandbox resources and small helpers shared by sandbox drivers."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from hhcortex.domain.models import DockerfileDefinition

from .managed_files import go_quote


@dataclass
class SandboxResources:
    dockerfile: DockerfileDefinition = field(default_factory=DockerfileDefinition)


def catalog_dir_name(catalog_id: str) -> str:
    value = (catalog_id or "").strip()
    if value == "" or value == "." or value == ".." or os.path.basename(value) != value:
        raise ValueError(f"invalid catalog id {go_quote(value)}")
    return value


def shell_single_quote(value: str) -> str:
    return "'" + (value or "").replace("'", "'\"'\"'") + "'"


def merge_environment_maps(*layers: dict[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for layer in layers:
        if not layer:
            continue
        for key, value in layer.items():
            out[key] = value
    return out


__all__ = [
    "SandboxResources",
    "catalog_dir_name",
    "merge_environment_maps",
    "shell_single_quote",
]