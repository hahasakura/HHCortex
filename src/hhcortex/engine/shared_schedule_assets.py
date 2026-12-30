"""Admission checks for shared scheduled LOOP assets."""

from __future__ import annotations

from hhcortex.domain.preview import is_preview_build_agent


def shared_schedule_asset_visible(project_id: str, kind: str, owner: str, shared: bool) -> Exception | None:
    project_id = (project_id or "").strip()
    owner = (owner or "").strip()
    if shared or owner in ("", "platform") or (project_id != "" and owner == project_id):
        return None
    return ValueError(f"共享任务使用的{kind}不属于当前项目且尚未共享")


class SharedScheduleAssetsMixin:
    async def validate_shared_schedule_workflow(self, wf, project_id: str, profile) -> None:
        from .assets import workflow_agent

        err = shared_schedule_asset_visible(project_id, "LOOP", wf.project_id, wf.shared or wf.generic)
        if err is not None:
            raise err
        err = shared_schedule_asset_visible(project_id, "沙箱", profile.project_id, profile.shared)
        if err is not None:
            raise err
        for node in wf.nodes:
            if node.type != "agent" or is_preview_build_agent(node.agent_id):
                continue
            agent = await workflow_agent(self.repo, wf, node.agent_id)
            if agent is None:
                raise ValueError("共享任务使用的角色不存在")
            err = shared_schedule_asset_visible(project_id, "角色", agent.project_id, agent.shared)
            if err is not None:
                raise err


__all__ = [
    "SharedScheduleAssetsMixin",
    "shared_schedule_asset_visible",
]