"""Requirement space artifact validation."""

from __future__ import annotations

from hhcortex.gofmt import go_quote

from .models import SpaceArtifact
from .user import DomainError

SPACE_ARTIFACT_KINDS = frozenset(
    {
        "doc",
        "prototype",
        "api",
        "diff",
        "report",
        "ppt",
        "sop",
        "browser",
        "file",
    }
)

SpaceArtifactBodyLimit = 1 << 20


def valid_space_artifact_kind(kind: str) -> bool:
    return kind in SPACE_ARTIFACT_KINDS


def validate_space_artifact(artifact: SpaceArtifact) -> None:
    if not valid_space_artifact_kind(artifact.kind):
        raise DomainError(f"不支持的产物类型 {go_quote(artifact.kind)}")
    if (artifact.title or "").strip() == "":
        raise DomainError("产物标题不能为空")
    if len(artifact.title) > 120:
        raise DomainError("产物标题不能超过 120 个字")
    if len(artifact.body.encode("utf-8")) > SpaceArtifactBodyLimit:
        raise DomainError("产物内容不能超过 1 MiB")
    url = (artifact.url or "").strip()
    if url != "" and not url.startswith(("https://", "http://", "/")):
        raise DomainError("产物链接必须是 http(s) 地址或站内路径")


__all__ = [
    "SpaceArtifactBodyLimit",
    "valid_space_artifact_kind",
    "validate_space_artifact",
]