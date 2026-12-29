"""Runner login model discovery."""

from __future__ import annotations

from hhcortex.domain.constants import RuntimeStatusOnline
from hhcortex.domain.models import RunnerWorkspaceResponse


async def runner_login_models(daemon, ctx, provider: str) -> RunnerWorkspaceResponse:
    from hhcortex.runtime.conversation_login_models import discover_runner_login_models

    from .workspace import runner_workspace_payload

    for cli in daemon.current_runtimes():
        if cli.provider != provider or not cli.binary_path or cli.status != RuntimeStatusOnline:
            continue
        try:
            models = await discover_runner_login_models(ctx, provider, cli.binary_path)
        except Exception as exc:
            return RunnerWorkspaceResponse(status=502, error=str(exc))
        return runner_workspace_payload(models)
    return RunnerWorkspaceResponse(status=404, error="执行机器上的 CLI 当前不可用")


__all__ = ["runner_login_models"]