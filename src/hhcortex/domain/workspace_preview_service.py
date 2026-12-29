"""Workspace preview service request validation."""

from __future__ import annotations

import re

from .models import WorkspacePreviewServiceRequest
from .user import DomainError

_workspace_preview_service_name = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def validate_workspace_preview_service_request(request: WorkspacePreviewServiceRequest) -> None:
    if not _workspace_preview_service_name.fullmatch(request.name or ""):
        raise DomainError("服务名必须为 1 到 64 个小写字母、数字或连字符，并以字母或数字开头")
    if request.operation == "start":
        if (
            (request.command or "").strip() == ""
            or len(request.command) > 16 << 10
            or "\x00" in request.command
        ):
            raise DomainError("启动预览需要有效的前台命令（最多 16 KiB）")
        return
    if request.operation in ("status", "stop"):
        if request.command != "":
            raise DomainError("只有 start 可以指定启动命令")
        return
    raise DomainError("预览服务操作必须为 start、status 或 stop")


__all__ = ["validate_workspace_preview_service_request"]