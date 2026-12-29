"""Run wait endpoint."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from starlette.requests import Request

from . import gin_helpers as gh
from . import project_access as pa
from .run_access import RunAccessMixin
from .runs_helpers import path_param, subrepo, terminal_run_status

RUN_WAIT_MAX_SECONDS = 25
_INT_RE = re.compile(r"^[+-]?[0-9]+$")


def _run_wait_result(run_id: str, project_id: str, status: str, terminal: bool, timed_out: bool) -> dict[str, Any]:
    return {
        "runId": run_id,
        "projectId": project_id,
        "status": status,
        "terminal": terminal,
        "timedOut": timed_out,
    }


class RunWaitMixin(RunAccessMixin):
    async def wait_run(self, request: Request) -> Any:
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run_header(path_param(request, "id"))) if runs is not None else None
        if run is None or getattr(run, "id", "") == "":
            return gh.json_response({"error": "run not found"}, 404)
        ctx = getattr(run, "execution_context", None)
        project_id = pa.run_project_id(run, "")
        issue_id = getattr(ctx, "issue_id", "") if ctx is not None else ""
        if project_id == "" and issue_id != "":
            issues = subrepo(self, "issues")
            issue = await gh.await_maybe(issues.issue(issue_id)) if issues is not None else None
            if issue is not None:
                project_id = str(getattr(issue, "project_id", "") or "").strip()
        if project_id == "":
            project_id = await gh.await_maybe(runs.run_workflow_project_id(run.id)) if runs is not None else ""
        _user_id, denied = await self.project_run_user(request, project_id)
        if denied is not None:
            return denied
        from .runs_helpers import run_is_workspace

        if run_is_workspace(run):
            return gh.json_response({"error": "only LOOP runs can be waited on"}, 409)

        raw_seconds = gh.query(request, "timeoutSec", str(RUN_WAIT_MAX_SECONDS))
        if not _INT_RE.match(raw_seconds):
            return gh.json_response({"error": "timeoutSec must be an integer between 0 and 25"}, 400)
        seconds = int(raw_seconds)
        if seconds < 0 or seconds > RUN_WAIT_MAX_SECONDS:
            return gh.json_response({"error": "timeoutSec must be an integer between 0 and 25"}, 400)

        deadline = time.monotonic() + seconds
        while True:
            status, found = (
                await gh.await_maybe(runs.read_run_status(run.id)) if runs is not None else ("", False)
            )
            if await request.is_disconnected():
                return gh.empty_response(408)
            if not found:
                return gh.json_response({"error": "run not found"}, 404)
            remaining = deadline - time.monotonic()
            terminal = terminal_run_status(status)
            if terminal or status == "waiting" or status == "paused":
                return gh.json_response(_run_wait_result(run.id, project_id, status, terminal, False))
            if remaining <= 0:
                return gh.json_response(_run_wait_result(run.id, project_id, status, terminal, True))
            await asyncio.sleep(min(2.0, remaining))


def register_routes(server: Any) -> None:
    from .runs import runs_handler

    handler = runs_handler(server)
    server.get("/api/runs/:id/wait", handler.wait_run)


__all__ = ["RUN_WAIT_MAX_SECONDS", "RunWaitMixin", "register_routes"]