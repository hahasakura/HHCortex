"""Resource identifier validation and artifact blob helpers."""

from __future__ import annotations

import hashlib

from .user import DomainError

MaxResourceIDLength = 64
ResourceIDReserved = "/\\?#%"

MaxSOPArtifactBytes = 20 << 20
MaxInlineRunnerArtifactBytes = 1 << 20

err_artifact_too_large = DomainError("artifact exceeds the file size limit")
ErrArtifactTooLarge = err_artifact_too_large


def validate_resource_id(value: str) -> None:
    if value == "":
        raise DomainError("标识不能为空")
    if len(value) > MaxResourceIDLength:
        raise DomainError("标识不能超过 64 个字符")
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in ResourceIDReserved:
            raise DomainError("标识不能包含空格或 / \\ ? # % 字符")


def runner_output_blob_id(task_id: str, path: str) -> str:
    return hashlib.sha256((task_id + "\x00" + path).encode("utf-8")).hexdigest()