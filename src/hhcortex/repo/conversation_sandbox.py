"""Conversation workspace sandbox validation."""

from __future__ import annotations

from hhcortex.domain import models
from hhcortex.domain.constants import (
    SandboxDriverBwrap,
    SandboxDriverDocker,
    SandboxDriverNative,
    SandboxDriverSeatbelt,
)


def validate_conversation_sandbox(
    project_id: str, profile: models.SandboxProfile
) -> str | None:
    """Return the error message, or ``None`` when the sandbox is usable."""
    if profile.id == "" or not (
        profile.shared or (project_id != "" and profile.project_id == project_id)
    ):
        if project_id == "":
            return "请选择共享的沙箱配置"
        return "请选择本项目或共享的沙箱配置"
    if profile.driver == SandboxDriverDocker:
        dockerfile = profile.dockerfile
        if dockerfile is None or (dockerfile.content or "").strip() == "":
            return (
                f"Docker 沙箱 {profile.id} 没有 Dockerfile，"
                "请联系项目 Owner 更新沙箱配置"
            )
    elif profile.driver in (
        SandboxDriverNative,
        SandboxDriverSeatbelt,
        SandboxDriverBwrap,
    ):
        pass
    else:
        return "对话工作区只支持 Docker 或 native 沙箱"
    return None


class ConversationSandboxMixin:
    """CatalogRepo methods validating explicit conversation sandbox choices."""

    async def conversation_sandbox(
        self, project_id: str, sandbox_id: str
    ) -> models.SandboxProfile:
        sandbox_id = (sandbox_id or "").strip()
        profile = await self.sandbox(sandbox_id)
        if profile is None:
            profile = models.SandboxProfile()
        problem = validate_conversation_sandbox(project_id, profile)
        if problem is not None:
            raise ValueError(problem)
        return profile

    async def resolve_conversation_sandbox(
        self, project_id: str, chosen: str
    ) -> models.SandboxProfile:
        from .catalog import GENERIC_DOCKER_SANDBOX_ID

        sandbox_id = (chosen or "").strip()
        if sandbox_id == "":
            sandbox_id = GENERIC_DOCKER_SANDBOX_ID
        return await self.conversation_sandbox(project_id, sandbox_id)

    async def conversation_sandboxes(
        self, project_id: str
    ) -> list[models.SandboxProfile]:
        out: list[models.SandboxProfile] = []
        for profile in await self.sandboxes():
            if validate_conversation_sandbox(project_id, profile) is None:
                out.append(profile)
        return out