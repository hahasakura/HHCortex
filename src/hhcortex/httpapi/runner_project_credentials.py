"""Project credential resolution for runner tasks."""

from __future__ import annotations

from typing import Any

from . import gin_helpers as gh
from .runs_helpers import subrepo


class RunnerProjectCredentialsMixin:
    async def runner_task_project_credential_env(self, ctx: Any, task: Any, runner: Any) -> dict[str, str] | None:
        task_ids = list(getattr(task, "project_credential_ids", None) or [])
        if not task_ids:
            return None
        runs = subrepo(self, "runs")
        run = None
        if runs is not None:
            loader = getattr(runs, "run_state", None) or getattr(runs, "RunState", None)
            if callable(loader):
                run = await gh.await_maybe(loader(getattr(task, "run_id", "")))
        snapshot = getattr(run, "workflow_snapshot", None) if run is not None else None
        run_ids = list(getattr(snapshot, "project_credential_ids", None) or []) if snapshot is not None else []
        if run is None or task_ids != run_ids:
            raise RuntimeError("任务的项目凭据绑定已失效，请重试")
        execution = getattr(run, "execution_context", None)
        execution_runner_id = str(getattr(execution, "execution_runner_id", "") or "") if execution is not None else ""
        runner_id = str(getattr(runner, "id", "") or "")
        if (
            str(getattr(task, "lease_owner", "") or "") != runner_id
            or str(getattr(task, "runner_id", "") or "") != runner_id
            or execution_runner_id != runner_id
        ):
            raise RuntimeError("任务执行机器与运行绑定不一致")
        if not _runner_supports_project_credentials(runner):
            raise RuntimeError(f"执行机器需升级至 {_project_credentials_version()} 才能使用项目凭据")
        engine = getattr(self, "engine", None)
        resolver = getattr(engine, "resolve_run_project_credential_env", None) or getattr(
            engine, "ResolveRunProjectCredentialEnv", None
        )
        if not callable(resolver):
            return None
        result = await gh.await_maybe(resolver(ctx, run))
        return dict(result) if result else None


def _runner_supports_project_credentials(runner: Any) -> bool:
    try:
        from hhcortex.domain import runner as runner_mod

        fn = getattr(runner_mod, "runner_supports_project_credentials", None)
        if callable(fn):
            return bool(fn(runner))
    except Exception:
        pass
    method = getattr(runner, "supports_project_credentials", None)
    if callable(method):
        return bool(method())
    try:
        from hhcortex.domain import runner as runner_mod

        return bool(runner_mod.version_at_least(getattr(runner, "runner_version", ""), _project_credentials_version()))
    except Exception:
        return False


def _project_credentials_version() -> str:
    try:
        from hhcortex.domain import constants

        return str(constants.RunnerVersionProjectCredentials)
    except Exception:
        return "0.12.1"


__all__ = ["RunnerProjectCredentialsMixin"]