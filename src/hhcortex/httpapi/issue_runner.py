"""Issue execution-runner binding helpers."""

from __future__ import annotations

from typing import Any

from . import auth_context as ac
from . import gin_helpers as gh
from .business_permissions import maybe_ok, repo_call, server_of


def unshared_runner_name(runner: Any, found: bool, user: Any, signed_in: bool) -> str:
    if not found or not signed_in or user is None or runner is None:
        return ""
    if int(getattr(runner, "owner_user_id", 0) or 0) != int(getattr(user, "id", 0) or 0):
        return ""
    name = str(getattr(runner, "name", "") or "").strip()
    if name == "":
        name = str(getattr(runner, "id", "") or "")
    return "。「" + name + "」还没有共享给这个项目"


async def bind_issue_runner(
    handler: Any,
    request: Any,
    issue: Any,
    requested: str | None,
    existing: Any,
    found: bool,
) -> bool:
    """Apply the requested execution machine; raises HTTPError(403) on denial."""
    stored = ""
    if found and getattr(existing, "project_id", "") == getattr(issue, "project_id", ""):
        stored = str(getattr(existing, "execution_runner_id", "") or "")
    issue.execution_runner_id = stored
    if requested is not None:
        issue.execution_runner_id = str(requested).strip()
    if issue.execution_runner_id == "" or issue.execution_runner_id == stored:
        return True
    user = await ac.request_user(request, True, server_of(handler))
    signed_in = user is not None
    runner_value = await repo_call(
        handler, "runners", ("runner", "Runner"), issue.execution_runner_id, default=None
    )
    runner, ok = await maybe_ok(runner_value)
    allowed = False
    if signed_in and ok and runner is not None:
        allowed = bool(
            await repo_call(
                handler,
                "runners",
                ("can_use_runner", "CanUseRunner"),
                runner,
                getattr(issue, "project_id", ""),
                int(getattr(user, "id", 0) or 0),
                default=False,
            )
        )
    if not signed_in or not ok or not allowed:
        message = "只能指定已共享给当前项目的执行机器" + unshared_runner_name(
            runner, ok, user, signed_in
        )
        raise gh.HTTPError(403, message)
    return True


__all__ = ["bind_issue_runner", "unshared_runner_name"]