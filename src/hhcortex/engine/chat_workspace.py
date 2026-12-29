"""Start an idle conversation workspace run."""

from __future__ import annotations

import dataclasses

from hhcortex.domain.constants import ConversationWorkspaceWorkflowID
from hhcortex.domain.models import WorkflowDefinition

from ._common import maybe_await, repo_call


class ChatWorkspaceMixin:
    async def start_conversation_workspace(self, input_text: str, actor, sandbox_id: str):
        if (input_text or "").strip() == "":
            raise RuntimeError("请填写工作区目标")
        project_id = (getattr(actor, "project_id", "") or "").strip()
        if hasattr(actor, "project_id"):
            actor = dataclasses.replace(actor, project_id=project_id)
        else:
            actor.project_id = project_id
        responsible_user_id = getattr(actor, "responsible_user_id", 0) or 0
        if project_id == "":
            if responsible_user_id <= 0:
                raise RuntimeError("个人工作区需要登录用户")
        else:
            project = await repo_call(self.repo, "project", project_id, domain="projects")
            if project is None:
                raise RuntimeError("项目不存在")
        await repo_call(self.repo, "conversation_sandbox", project_id, sandbox_id, domain="catalog")
        wf = WorkflowDefinition(
            id=ConversationWorkspaceWorkflowID,
            name="对话工作区",
            version=1,
            project_id=project_id,
            sandbox_profile_id=sandbox_id,
            nodes=[],
            edges=[],
        )
        starter = getattr(self, "start_workflow_definition", None)
        if starter is None:
            starter = getattr(self, "StartWorkflowDefinition", None)
        if starter is None:
            raise RuntimeError("start_workflow_definition is not available in this build")
        return await maybe_await(starter(None, wf, input_text, None, actor, True))


StartConversationWorkspace = ChatWorkspaceMixin.start_conversation_workspace


__all__ = ["ChatWorkspaceMixin", "StartConversationWorkspace"]