"""Project credential resolution for runs and runner preflight."""

from __future__ import annotations

from hhcortex.domain.constants import RunnerVersionProjectCredentials
from hhcortex.domain.project import project_credential_access
from hhcortex.domain.runner import runner_supports_project_credentials

from ._common import repo_call


class ProjectCredentialsMixin:
    async def resolve_run_project_credential_env(self, ctx, run) -> dict[str, str] | None:
        wf = run.workflow_snapshot
        ids = list(getattr(wf, "project_credential_ids", []) or [])
        if not ids:
            return None
        project_id = run.execution_context.project_id
        if getattr(wf, "generic", False) or project_id == "" or project_id != wf.project_id:
            raise RuntimeError("请将 LOOP 复制到当前项目后重新绑定凭据")
        project = await repo_call(self.repo, "project", project_id, domain="projects")
        user = await repo_call(self.repo, "user", run.execution_context.responsible_user_id, domain="users")
        if project is None or project.id != project_id or user is None:
            raise RuntimeError("运行责任人无权使用项目凭据")
        is_admin = await repo_call(self.repo, "is_platform_admin", user.login_name, domain="users")
        use, _ = project_credential_access(project, user.id, bool(is_admin))
        if not use:
            raise RuntimeError("运行责任人无权使用项目凭据")
        env = await repo_call(self.repo, "resolve_project_credential_env", project_id, ids, domain="project_credentials")
        return env or None

    async def require_project_credential_runner(self, workflow, runner_id: str) -> None:
        if not getattr(workflow, "project_credential_ids", None) or runner_id == "":
            return
        runner = await repo_call(self.repo, "runner", runner_id, domain="runners")
        if runner is None or not runner_supports_project_credentials(runner):
            raise RuntimeError(f"执行机器需升级至 {RunnerVersionProjectCredentials} 才能使用项目凭据")


__all__ = ["ProjectCredentialsMixin"]