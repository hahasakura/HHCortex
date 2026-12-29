"""Evolution findings handlers."""

from __future__ import annotations

import datetime as dt
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import repo_call
from .runs_helpers import path_param, sorted_map, wire_time


def _is_zero(value: Any) -> bool:
    return not isinstance(value, dt.datetime) or value.year <= 1


def _ts(value: Any) -> dt.datetime:
    if not isinstance(value, dt.datetime):
        return dt.datetime.min
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _finding_run_item(
    *,
    run_id: str,
    node_id: str,
    created_at: Any,
    workflow_name: str,
    issue_title: str,
    status: str,
    detail: str,
    unavailable: bool,
) -> dict[str, Any]:
    item: dict[str, Any] = {"runId": run_id}
    if node_id != "":
        item["nodeId"] = node_id
    item["createdAt"] = wire_time(created_at)
    if workflow_name != "":
        item["workflowName"] = workflow_name
    if issue_title != "":
        item["issueTitle"] = issue_title
    item["status"] = status
    if detail != "":
        item["detail"] = detail
    if unavailable:
        item["unavailable"] = True
    return item


class EvolutionFindingsMixin:
    """Finding runs handler attached to EvolutionHandlers."""

    async def findingRuns(self, request: Request) -> Response:
        from hhcortex.domain.evolution import is_evolution_replay, trim_evo_text

        finding_id = path_param(request, "id")
        f = await repo_call(self, "evolution", ("evo_finding", "EvoFinding"), finding_id, default=None)
        if f is None:
            return gh.json_response({"error": "问题不存在"}, 404)
        project_id = str(getattr(f, "project_id", "") or "")
        denied = await self.requireProjectReader(request, project_id)
        if denied is not None:
            return denied
        key = gh.query(request, "cluster", "")
        occurrences: list[Any] = []
        node_id = ""
        complete = False
        expected = 0
        clusters = list(getattr(f, "clusters", None) or [])
        if clusters:
            cluster = None
            for index, x in enumerate(clusters):
                cid = str(getattr(x, "id", "") or "")
                if cid == "":
                    cid = "legacy-" + str(index)
                if cid == key:
                    cluster = x
                    break
            if cluster is None:
                return gh.json_response({"error": "报错分组已变化，请刷新问题列表"}, 404)
            node_id = str(getattr(cluster, "node_id", "") or "")
            expected = int(getattr(cluster, "runs", 0) or 0)
            occurrences = list(getattr(cluster, "occurrences", None) or [])
            cluster_id = str(getattr(cluster, "id", "") or "")
            complete = cluster_id != "" and len(occurrences) == expected
            if len(occurrences) == 0 and str(getattr(cluster, "run_id", "") or "") != "":
                from hhcortex.domain.models import EvoClusterOccurrence

                occurrences = [
                    EvoClusterOccurrence(
                        run_id=str(getattr(cluster, "run_id", "") or ""),
                        detail=str(getattr(cluster, "label", "") or ""),
                        created_at=getattr(cluster, "last_seen_at", None),
                    )
                ]
        else:
            if key != "":
                return gh.json_response({"error": "报错分组不存在"}, 404)
            for sig in list(getattr(f, "signals", None) or []):
                from hhcortex.domain.models import EvoClusterOccurrence

                occurrences.append(
                    EvoClusterOccurrence(
                        run_id=str(getattr(sig, "run_id", "") or ""),
                        detail=str(getattr(sig, "detail", "") or ""),
                        created_at=getattr(sig, "created_at", None),
                    )
                )
            sample_ids = list(getattr(f, "sample_run_ids", None) or [])
            if not occurrences:
                from hhcortex.domain.models import EvoClusterOccurrence

                for sample_id in sample_ids:
                    occurrences.append(EvoClusterOccurrence(run_id=str(sample_id or "")))
            expected = len(sample_ids)
        by_run: dict[str, Any] = {}
        for o in occurrences:
            run_id = str(getattr(o, "run_id", "") or "")
            if run_id == "":
                continue
            old = by_run.get(run_id)
            if old is None or _ts(getattr(o, "created_at", None)) > _ts(getattr(old, "created_at", None)):
                by_run[run_id] = o
        items: list[dict[str, Any]] = []
        for run_id, o in by_run.items():
            item = _finding_run_item(
                run_id=run_id,
                node_id=node_id,
                created_at=getattr(o, "created_at", None),
                workflow_name="",
                issue_title="",
                status="unavailable",
                detail="",
                unavailable=True,
            )
            run = await repo_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
            if run is not None:
                ctx = getattr(run, "execution_context", None)
                if not is_evolution_replay(ctx) and await self.runProject(run) == project_id:
                    item = _finding_run_item(
                        run_id=run_id,
                        node_id=node_id,
                        created_at=getattr(o, "created_at", None),
                        workflow_name=str(getattr(getattr(run, "workflow_snapshot", None), "name", "") or ""),
                        issue_title=trim_evo_text(str(getattr(run, "input", "") or ""), 120),
                        status=str(getattr(run, "status", "") or ""),
                        detail=trim_evo_text(str(getattr(o, "detail", "") or ""), 400),
                        unavailable=False,
                    )
                    issue_id = str(getattr(ctx, "issue_id", "") or "")
                    issue = None
                    if issue_id:
                        issue = await repo_call(self, "issues", ("issue", "Issue"), issue_id, default=None)
                    if issue is not None and str(getattr(issue, "project_id", "") or "") == project_id:
                        item["issueTitle"] = str(getattr(issue, "title", "") or "")
                    if _is_zero(getattr(o, "created_at", None)):
                        item["createdAt"] = wire_time(getattr(run, "updated_at", None))
                    node = (getattr(run, "nodes", None) or {}).get(node_id)
                    if (
                        node is not None
                        and str(getattr(node, "status", "") or "") == "succeeded"
                        and int(getattr(node, "rework_count", 0) or 0) > 0
                    ):
                        item["status"] = "reworked"
            items.append(item)
        items.sort(key=lambda it: it.get("runId", ""))
        items.sort(key=lambda it: _parse_wire_dt(it.get("createdAt")), reverse=True)
        payload = sorted_map({"items": items, "complete": complete, "total": expected})
        return gh.json_response(payload, 200)


def _parse_wire_dt(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value
    if not isinstance(value, str) or not value:
        return dt.datetime.min
    text = value
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return dt.datetime.min
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
    if parsed.year <= 1:
        return dt.datetime.min
    return parsed


__all__ = [
    "EvolutionFindingsMixin",
    "evoFindingRun",
]

# Public alias for helpers and tests (safe lazy view).
evoFindingRun = _finding_run_item