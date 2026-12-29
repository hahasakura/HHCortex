"""Space lanes: dispatched LOOP runs projected for the workbench."""

from __future__ import annotations

import datetime as dt
import json
import types
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .rooms import catalog_visible, fallback_name, new_chat_id, room_trim, terminal_run_status

INPUTS_HEADING = "\n\n## 输入产物\n"
_ZERO_TIME_WIRE = "0001-01-01T00:00:00Z"


def wire_time(value: Any) -> str:
    if not isinstance(value, dt.datetime) or value.year <= 1:
        return _ZERO_TIME_WIRE
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def _is_zero_time(value: Any) -> bool:
    return not isinstance(value, dt.datetime) or value.year <= 1


def _model_wire(value: Any) -> Any:
    if value is None:
        return None
    wire = getattr(value, "to_wire", None)
    if callable(wire):
        return wire()
    return value


def _parse_bool(value: Any) -> bool:
    return bool(value) if isinstance(value, bool) else False


def _parse_float(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def indent_text(text: str) -> str:
    return "  " + text.replace("\n", "\n  ")


def with_inputs(description: str, lines: list[str]) -> str:
    out = description.strip() + INPUTS_HEADING + "\n".join(lines)
    if len(out) > 8000:
        out = out[:7990] + "…"
    return out.strip()


def _lane_node_wire(node: Any, node_run: Any, agent_names: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    node_id = str(getattr(node, "id", "") or "")
    name = fallback_name(getattr(node, "name", ""), node_id)
    node_type = str(getattr(node, "type", "") or "")
    agent_id = str(getattr(node, "agent_id", "") or "")
    agent_name = agent_names.get(agent_id, "") if agent_id else ""
    out["id"] = node_id
    out["name"] = name
    out["type"] = node_type
    if agent_id != "":
        out["agentId"] = agent_id
    if agent_name != "":
        out["agentName"] = agent_name
    status = "pending"
    attempt = 0
    rework_count = 0
    activity = ""
    output = ""
    error = ""
    skip_reason = ""
    reject_to = str(getattr(node, "reject_to", "") or "")
    tokens = 0
    cost_usd = 0.0
    tool_calls = 0
    started_at: Any = None
    finished_at: Any = None
    if node_run is not None:
        status = str(getattr(node_run, "status", "") or "")
        attempt = int(getattr(node_run, "attempt", 0) or 0)
        rework_count = int(getattr(node_run, "rework_count", 0) or 0)
        activity = str(getattr(node_run, "activity", "") or "")
        output = room_trim(getattr(node_run, "output", ""), 1200)
        error = room_trim(getattr(node_run, "error", ""), 600)
        skip_reason = str(getattr(node_run, "skip_reason", "") or "")
        usage = getattr(node_run, "usage", None)
        if usage is not None:
            tokens = int(getattr(usage, "total_tokens", 0) or 0)
            cost_usd = float(getattr(usage, "cost_usd", 0) or 0)
        tool_calls = int(getattr(node_run, "tool_calls", 0) or 0)
        started_at = getattr(node_run, "started_at", None)
        finished_at = getattr(node_run, "finished_at", None)
    out["status"] = status
    if attempt != 0:
        out["attempt"] = attempt
    if rework_count != 0:
        out["reworkCount"] = rework_count
    if activity != "":
        out["activity"] = activity
    if output != "":
        out["output"] = output
    if error != "":
        out["error"] = error
    if skip_reason != "":
        out["skipReason"] = skip_reason
    if reject_to != "":
        out["rejectTo"] = reject_to
    if tokens != 0:
        out["tokens"] = tokens
    if cost_usd != 0:
        out["costUsd"] = cost_usd
    if tool_calls != 0:
        out["toolCalls"] = tool_calls
    out["startedAt"] = wire_time(started_at)
    out["finishedAt"] = wire_time(finished_at)
    return out


def _lane_edge_wire(edge: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "source": str(getattr(edge, "source", "") or ""),
        "target": str(getattr(edge, "target", "") or ""),
    }
    when = str(getattr(edge, "when", "") or "")
    if when != "":
        out["when"] = when
    condition = getattr(edge, "condition", None)
    if condition is not None:
        out["condition"] = _model_wire(condition)
    return out


def _workspace_wire(ws: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"state": ws.get("state", "none")}
    if ws.get("branch", "") != "":
        out["branch"] = ws["branch"]
    if ws.get("repo", "") != "":
        out["repo"] = ws["repo"]
    saved_at = ws.get("savedAt", None)
    if saved_at is not None:
        out["savedAt"] = wire_time(saved_at)
    if ws.get("error", "") != "":
        out["error"] = ws["error"]
    return out


def _lane_wire(lane: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if lane.get("runId", "") != "":
        out["runId"] = lane["runId"]
    if lane.get("issueId", "") != "":
        out["issueId"] = lane["issueId"]
    out["messageId"] = lane.get("messageId", "")
    out["workflowId"] = lane.get("workflowId", "")
    out["workflowName"] = lane.get("workflowName", "")
    if lane.get("sopLane", "") != "":
        out["sopLane"] = lane["sopLane"]
    out["status"] = lane.get("status", "")
    if lane.get("dispatchError", "") != "":
        out["dispatchError"] = lane["dispatchError"]
    owner_id = int(lane.get("ownerId", 0) or 0)
    if owner_id != 0:
        out["ownerId"] = owner_id
    if lane.get("ownerName", "") != "":
        out["ownerName"] = lane["ownerName"]
    out["startedAt"] = wire_time(lane.get("startedAt"))
    out["updatedAt"] = wire_time(lane.get("updatedAt"))
    out["nodes"] = list(lane.get("nodes") or [])
    out["edges"] = list(lane.get("edges") or [])
    inputs = lane.get("inputs")
    if inputs:
        out["inputs"] = [_model_wire(item) for item in inputs]
    if lane.get("threadId", "") != "":
        out["threadId"] = lane["threadId"]
    out["tokens"] = int(lane.get("tokens", 0) or 0)
    out["costUsd"] = float(lane.get("costUsd", 0) or 0)
    out["toolCalls"] = int(lane.get("toolCalls", 0) or 0)
    out["workspace"] = _workspace_wire(lane.get("workspace") or {"state": "none"})
    return out


def fill_lane(lane: dict[str, Any], run: Any, agent_names: dict[str, str]) -> None:
    wf = getattr(run, "workflow_snapshot", None)
    wf_name = str(getattr(wf, "name", "") or "") if wf is not None else ""
    lane["workflowName"] = fallback_name(lane.get("workflowName", ""), wf_name)
    lane["sopLane"] = str(getattr(wf, "sop_lane", "") or "") if wf is not None else ""
    lane["status"] = str(getattr(run, "status", "") or "")
    lane["updatedAt"] = getattr(run, "updated_at", None)
    usage = getattr(run, "usage", None)
    if usage is not None:
        lane["tokens"] = int(getattr(usage, "total_tokens", 0) or 0)
        lane["costUsd"] = float(getattr(usage, "cost_usd", 0) or 0)
    lane["toolCalls"] = int(getattr(run, "tool_calls", 0) or 0)
    tokens = 0
    cost = 0.0
    tools = 0
    nodes: list[dict[str, Any]] = []
    run_nodes = getattr(run, "nodes", None) or {}
    for node in getattr(wf, "nodes", None) or []:
        node_id = str(getattr(node, "id", "") or "")
        node_run = run_nodes.get(node_id)
        nodes.append(_lane_node_wire(node, node_run, agent_names))
        if node_run is not None:
            node_usage = getattr(node_run, "usage", None)
            if node_usage is not None:
                tokens += int(getattr(node_usage, "total_tokens", 0) or 0)
                cost += float(getattr(node_usage, "cost_usd", 0) or 0)
            tools += int(getattr(node_run, "tool_calls", 0) or 0)
    lane["nodes"] = nodes
    if int(lane.get("tokens", 0) or 0) == 0:
        lane["tokens"] = tokens
        lane["costUsd"] = cost
    if int(lane.get("toolCalls", 0) or 0) == 0:
        lane["toolCalls"] = tools
    lane["edges"] = [
        _lane_edge_wire(edge) for edge in (getattr(wf, "edges", None) or [])
    ] if wf is not None else []


class SpaceLanesMixin:
    """Lane projection, usage and flow-saving routes of spacesHandlers."""

    async def _collect_agent_names(
        self, server: Any, workflows: list[Any]
    ) -> dict[str, str]:
        names: dict[str, str] = {}
        for wf in workflows:
            if wf is None:
                continue
            for node in getattr(wf, "nodes", None) or []:
                agent_id = str(getattr(node, "agent_id", "") or "")
                if agent_id == "" or agent_id in names:
                    continue
                agent = await self._repo_call(
                    server, "catalog", ("agent", "Agent"), agent_id, default=None
                )
                names[agent_id] = (
                    str(getattr(agent, "name", "") or "") if agent is not None else ""
                )
        return names

    async def lane_workspace(self, server: Any, run: Any) -> dict[str, Any]:
        from hhcortex.domain.run import run_repository_contexts

        ws: dict[str, Any] = {"state": "none", "branch": "", "repo": "", "savedAt": None, "error": ""}
        for repo_ctx in run_repository_contexts(run):
            ws["branch"] = fallback_name(
                getattr(repo_ctx, "work_branch", ""), getattr(repo_ctx, "base_branch", "")
            )
            ws["repo"] = str(getattr(repo_ctx, "name", "") or "")
            break
        status = str(getattr(run, "status", "") or "")
        if not terminal_run_status(status) and status != "":
            ws["state"] = "running"
        elif not _is_zero_time(getattr(run, "workspace_cleaned_at", None)):
            ws["state"] = "cleaned"
        checkpoint = await self._repo_call(
            server, "runs", ("workspace_checkpoint", "WorkspaceCheckpoint"),
            str(getattr(run, "id", "") or ""), default=None,
        )
        if checkpoint is not None:
            ws["savedAt"] = getattr(checkpoint, "saved_at", None)
            ws["error"] = room_trim(getattr(checkpoint, "error", ""), 300)
            if ws["state"] != "running" and ws["savedAt"] is not None:
                ws["state"] = "sleeping"
        return ws

    async def lanes(self, server: Any, room: Any, space: Any) -> list[dict[str, Any]]:
        dispatches = await self._repo_call(
            server, "rooms", ("dispatch_messages", "DispatchMessages"),
            room.id, default=[],
        )
        loaded: list[tuple[Any, Any]] = []
        for dispatch in dispatches or []:
            run = None
            run_id = str(getattr(dispatch, "run_id", "") or "")
            if run_id != "":
                run = await self._repo_call(
                    server, "runs", ("run_view", "RunView"), run_id, default=None
                )
            loaded.append((dispatch, run))
        agent_names = await self._collect_agent_names(
            server, [getattr(run, "workflow_snapshot", None) for _d, run in loaded if run is not None]
        )
        lane_inputs = getattr(space, "lane_inputs", None) or {}
        out: list[dict[str, Any]] = []
        for dispatch, run in loaded:
            run_id = str(getattr(dispatch, "run_id", "") or "")
            thread_id = ""
            if run_id != "":
                thread = await self._repo_call(
                    server, "spaces", ("space_run_thread", "SpaceRunThread"),
                    room.id, run_id, default=None,
                )
                if thread is not None:
                    thread_id = str(getattr(thread, "id", "") or "")
            lane: dict[str, Any] = {
                "runId": run_id,
                "issueId": str(getattr(dispatch, "issue_id", "") or ""),
                "messageId": str(getattr(dispatch, "id", "") or ""),
                "workflowId": str(getattr(dispatch, "workflow_id", "") or ""),
                "workflowName": fallback_name(
                    getattr(dispatch, "workflow_name", ""),
                    getattr(dispatch, "workflow_id", ""),
                ),
                "sopLane": "",
                "status": "pending",
                "dispatchError": str(getattr(dispatch, "dispatch_error", "") or ""),
                "ownerId": int(getattr(dispatch, "user_id", 0) or 0),
                "ownerName": str(getattr(dispatch, "author", "") or ""),
                "startedAt": getattr(dispatch, "created_at", None),
                "updatedAt": None,
                "nodes": [],
                "edges": [],
                "inputs": list(lane_inputs.get(run_id) or []) if run_id in lane_inputs else None,
                "threadId": thread_id,
                "tokens": 0,
                "costUsd": 0.0,
                "toolCalls": 0,
                "workspace": {"state": "none", "branch": "", "repo": "", "savedAt": None, "error": ""},
            }
            if lane["dispatchError"] != "":
                lane["status"] = "failed"
            if run is not None:
                fill_lane(lane, run, agent_names)
                lane["workspace"] = await self.lane_workspace(server, run)
            out.append(_lane_wire(lane))
        return out

    async def lane_list(self, request: Request, server: Any) -> Response:
        room, space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        return gh.json_response(await self.lanes(server, room, space))

    async def lane(self, request: Request, server: Any) -> Response:
        room, space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        run_id = str((request.path_params or {}).get("runId") or "")
        dispatch = await self._repo_call(
            server, "rooms", ("dispatch_message", "DispatchMessage"), room.id, run_id, default=None
        )
        if dispatch is None:
            return gh.json_response({"error": "这个运行不是从当前需求空间派发的"}, 404)
        run = await self._repo_call(
            server, "runs", ("run_state", "RunState"), run_id, default=None
        )
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        thread = await self._repo_call(
            server, "spaces", ("space_run_thread", "SpaceRunThread"), room.id, run_id, default=None
        )
        lane_inputs = getattr(space, "lane_inputs", None) or {}
        lane: dict[str, Any] = {
            "runId": run_id,
            "issueId": str(getattr(dispatch, "issue_id", "") or ""),
            "messageId": str(getattr(dispatch, "id", "") or ""),
            "workflowId": str(getattr(dispatch, "workflow_id", "") or ""),
            "workflowName": str(getattr(dispatch, "workflow_name", "") or ""),
            "sopLane": "",
            "status": "",
            "dispatchError": "",
            "ownerId": int(getattr(dispatch, "user_id", 0) or 0),
            "ownerName": str(getattr(dispatch, "author", "") or ""),
            "startedAt": getattr(dispatch, "created_at", None),
            "updatedAt": None,
            "nodes": [],
            "edges": [],
            "inputs": list(lane_inputs.get(run_id) or []) if run_id in lane_inputs else None,
            "threadId": str(getattr(thread, "id", "") or "") if thread is not None else "",
            "tokens": 0,
            "costUsd": 0.0,
            "toolCalls": 0,
            "workspace": {"state": "none", "branch": "", "repo": "", "savedAt": None, "error": ""},
        }
        agent_names = await self._collect_agent_names(
            server, [getattr(run, "workflow_snapshot", None)]
        )
        fill_lane(lane, run, agent_names)
        view = await self._repo_call(
            server, "runs", ("run_view", "RunView"), run_id, default=None
        )
        if view is not None:
            view_usage = getattr(view, "usage", None)
            if view_usage is not None:
                lane["tokens"] = max(
                    int(lane.get("tokens", 0) or 0),
                    int(getattr(view_usage, "total_tokens", 0) or 0),
                )
                lane["costUsd"] = max(
                    float(lane.get("costUsd", 0) or 0),
                    float(getattr(view_usage, "cost_usd", 0) or 0),
                )
            lane["toolCalls"] = max(
                int(lane.get("toolCalls", 0) or 0),
                int(getattr(view, "tool_calls", 0) or 0),
            )
        lane["workspace"] = await self.lane_workspace(server, run)
        detail = _lane_wire(lane)
        events = list(getattr(run, "events", None) or [])
        if len(events) > 300:
            events = events[len(events) - 300 :]
        detail["events"] = [
            {
                **({"nodeId": str(getattr(ev, "node_id", "") or "")} if str(getattr(ev, "node_id", "") or "") != "" else {}),
                "type": str(getattr(ev, "type", "") or ""),
                "message": room_trim(getattr(ev, "message", ""), 600),
                "timestamp": wire_time(getattr(ev, "timestamp", None)),
            }
            for ev in events
        ]
        detail["artifacts"] = [
            {
                "id": str(getattr(art, "id", "") or ""),
                "nodeId": str(getattr(art, "node_id", "") or ""),
                "attempt": int(getattr(art, "attempt", 0) or 0),
                "name": str(getattr(art, "name", "") or ""),
                "mediaType": str(getattr(art, "media_type", "") or ""),
                "size": int(getattr(art, "size", 0) or 0),
                "createdAt": wire_time(getattr(art, "created_at", None)),
            }
            for art in (getattr(run, "artifacts", None) or [])
        ]
        return gh.json_response(detail)

    async def start_sops(self, request: Request, server: Any) -> Response:
        from hhcortex.domain import models

        from .rooms import _parse_issue_request, _read_json

        room, space, denied = await self.load_space(request, server, True)
        if denied is not None:
            return denied
        raw, err = await _read_json(request)
        if err is not None:
            return err
        inputs_raw = (raw or {}).get("inputs")
        inputs: list[str] = []
        if inputs_raw is not None:
            if not isinstance(inputs_raw, list) or any(not isinstance(item, str) for item in inputs_raw):
                return gh.json_response({"error": "invalid request body"}, 400)
            inputs = list(inputs_raw)
        req, parse_err = _parse_issue_request(raw or {})
        if parse_err is not None:
            return parse_err
        assert req is not None
        if req.title.strip() == "":
            req.title = str(getattr(room, "name", "") or "")
        if req.description.strip() == "":
            req.description = str(getattr(space, "summary", "") or "")
        refs: list[Any] = []
        lines: list[str] = []
        for ident in inputs:
            artifact = await self._repo_call(
                server, "spaces", ("space_artifact", "SpaceArtifact"), room.id, ident, default=None
            )
            if artifact is None:
                return gh.json_response({"error": "输入产物不存在"}, 400)
            refs.append(models.ArtifactRef(id=artifact.id, version=artifact.version))
            line = f"- {artifact.title} v{artifact.version}"
            if artifact.summary != "":
                line += "：" + room_trim(artifact.summary, 300)
            if artifact.kind in ("doc", "api"):
                body = room_trim(artifact.body, 2500)
                if body != "":
                    line += "\n" + indent_text(body)
            lines.append(line)
        linked = await self.requirement_of(server, space)
        if linked is not None:
            req.issue_id = str(linked.get("id", ""))
            issue = await self._repo_call(
                server, "issues", ("issue", "Issue"), req.issue_id, default=None
            )
            if issue is not None:
                req.description = str(getattr(issue, "description", "") or "")
        else:
            req.issue_id = ""
        if lines:
            base = req.description.partition(INPUTS_HEADING)[0]
            req.description = with_inputs(base, lines)
            if req.issue_id != "":

                def set_description(current: Any, _desc: str = req.description) -> None:
                    current.description = _desc

                try:
                    await self._repo_call(
                        server, "issues", ("patch_issue", "PatchIssue"),
                        req.issue_id, set_description,
                    )
                except Exception as exc:
                    return gh.respond(exc)
        rooms_handler = self._rooms_handler(server)
        result, dispatch_err = await rooms_handler.dispatch_room_issue(request, server, room, req)
        if dispatch_err is not None:
            return dispatch_err
        lane_inputs = getattr(space, "lane_inputs", None)
        if lane_inputs is None:
            lane_inputs = {}
            space.lane_inputs = lane_inputs
        for message in result.messages:
            run_id = str(getattr(message, "run_id", "") or "")
            if run_id == "":
                continue
            if refs:
                lane_inputs[run_id] = list(refs)
            await self.ensure_thread(request, server, room, "", run_id)
        if str(getattr(space, "issue_id", "") or "") == "":
            space.issue_id = str(getattr(result.issue, "id", "") or "")
        try:
            await self.save_space(server, room, space)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(result, 201)

    async def catalog(self, request: Request, server: Any) -> Response:
        room, _space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        workflows = await self._repo_call(server, "catalog", ("workflows", "Workflows"), default=[])
        agents = await self._repo_call(server, "catalog", ("agents", "Agents"), default=[])
        sandboxes = await self._repo_call(server, "catalog", ("sandboxes", "Sandboxes"), default=[])
        wf_items: list[dict[str, Any]] = []
        for wf in workflows or []:
            status = str(getattr(wf, "status", "") or "")
            if status == "archived" or (
                not bool(getattr(wf, "generic", False))
                and not catalog_visible(
                    str(getattr(wf, "project_id", "") or ""),
                    bool(getattr(wf, "shared", False)),
                    room.project_id,
                )
            ):
                continue
            item: dict[str, Any] = {
                "id": str(getattr(wf, "id", "") or ""),
                "name": str(getattr(wf, "name", "") or ""),
            }
            description = str(getattr(wf, "description", "") or "")
            if description != "":
                item["description"] = description
            if status != "":
                item["status"] = status
            sop_lane = str(getattr(wf, "sop_lane", "") or "")
            if sop_lane != "":
                item["sopLane"] = sop_lane
            item["nodes"] = len(getattr(wf, "nodes", None) or [])
            project_id = str(getattr(wf, "project_id", "") or "")
            if project_id != "":
                item["projectId"] = project_id
            wf_items.append(item)
        wf_items.sort(key=lambda item: item["name"])
        agent_items: list[dict[str, Any]] = []
        for agent in agents or []:
            if not catalog_visible(
                str(getattr(agent, "project_id", "") or ""),
                bool(getattr(agent, "shared", False)),
                room.project_id,
            ):
                continue
            item = {
                "id": str(getattr(agent, "id", "") or ""),
                "name": str(getattr(agent, "name", "") or ""),
            }
            description = str(getattr(agent, "description", "") or "")
            if description != "":
                item["description"] = description
            agent_items.append(item)
        sandbox_items: list[dict[str, Any]] = []
        for sandbox in sandboxes or []:
            if not catalog_visible(
                str(getattr(sandbox, "project_id", "") or ""),
                bool(getattr(sandbox, "shared", False)),
                room.project_id,
            ):
                continue
            sandbox_items.append(
                {
                    "id": str(getattr(sandbox, "id", "") or ""),
                    "name": fallback_name(
                        getattr(sandbox, "name", ""), getattr(sandbox, "id", "")
                    ),
                }
            )
        return gh.json_response(
            {"workflows": wf_items, "agents": agent_items, "sandboxes": sandbox_items}
        )

    async def save_flow(self, request: Request, server: Any) -> Response:
        from hhcortex.domain import models

        room, _space, denied = await self.load_space(request, server, True)
        if denied is not None:
            return denied
        from .rooms import _read_json

        raw, err = await _read_json(request)
        if err is not None:
            return err
        req, parse_err = _parse_flow_request(raw or {})
        if parse_err is not None:
            return parse_err
        req.name = req.name.strip()
        if req.name == "" or len(req.name) > 60:
            return gh.json_response({"error": "编排名称需要 1 到 60 个字"}, 400)
        if len(req.nodes) == 0 or len(req.nodes) > 30:
            return gh.json_response({"error": "编排需要 1 到 30 个步骤"}, 400)
        wf, err_msg = await self.flow_workflow(server, room, req)
        if err_msg != "":
            return gh.json_response({"error": err_msg}, 400)
        status, raw_body = await self.internal_call(request, server, "PUT", "/api/workflows", wf)
        if status >= 400:
            return gh.json_response({"error": api_error(raw_body, "保存 LOOP 失败")}, status)
        stored = wf
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict):
                parsed = models.WorkflowDefinition.from_wire(payload)
                if parsed.id != "":
                    stored = parsed
        except Exception:
            stored = wf
        user_id, author = await self.room_actor(request, server)
        nodes_wire = [_flow_node_wire(node) for node in req.nodes]
        edges_wire = [_lane_edge_wire(edge) for edge in req.edges]
        body_map = {
            "autoSelectSandbox": bool(getattr(stored, "auto_select_sandbox", False)),
            "edges": edges_wire,
            "nodes": nodes_wire,
            "sandboxProfileId": str(getattr(stored, "sandbox_profile_id", "") or ""),
        }
        body = json.dumps(body_map, ensure_ascii=False, separators=(",", ":"))
        artifact = models.SpaceArtifact(
            id=req.artifact_id,
            space_id=room.id,
            kind="sop",
            title=req.name,
            summary=room_trim(req.description, 300),
            format="json",
            body=body,
            workflow_id=stored.id,
            author_id=user_id,
            author_name=author,
        )
        base = 0
        if artifact.id == "":
            artifact.id = new_chat_id("art")
        else:
            old = await self._repo_call(
                server, "spaces", ("space_artifact", "SpaceArtifact"),
                room.id, artifact.id, default=None,
            )
            if old is None:
                return gh.json_response({"error": "产物不存在"}, 400)
            base = int(getattr(old, "version", 0) or 0)
        try:
            saved = await self._repo_call(
                server, "spaces", ("put_space_artifact", "PutSpaceArtifact"), artifact, base
            )
        except Exception as exc:
            return gh.respond(exc)
        verb = "保存了编排" if base == 0 else "更新了编排"
        from hhcortex.domain import constants

        message = models.ChatMessage(
            user_id=user_id,
            author=author,
            kind=constants.ChatKindFlow,
            artifact_id=saved.id,
            artifact_version=saved.version,
            workflow_id=stored.id,
            workflow_name=stored.name,
            body=f"{verb}「{saved.title}」v{saved.version}，可以直接启动",
        )
        try:
            await self.post_message(server, room, message)
        except Exception:
            pass
        saved.body = ""
        return gh.json_response(
            {
                "artifact": saved,
                "workflow": {
                    "id": stored.id,
                    "name": stored.name,
                    "revision": stored.revision,
                    "status": stored.status,
                },
            }
        )

    async def flow_workflow(
        self, server: Any, room: Any, req: Any
    ) -> tuple[Any, str]:
        from hhcortex.domain import models
        from hhcortex.engine import workflow_routing

        wf = models.WorkflowDefinition(
            id=req.workflow_id.strip(),
            name=req.name,
            version=1,
            status="draft",
            project_id=room.project_id,
            description=req.description.strip(),
            sop_lane=req.sop_lane.strip(),
            sandbox_profile_id=req.sandbox_profile_id.strip(),
        )
        if wf.id != "":
            old = await self._repo_call(
                server, "catalog", ("workflow", "Workflow"), wf.id, default=None
            )
            if old is None or old.project_id != room.project_id:
                return wf, "只能更新当前项目里由需求空间保存的 LOOP"
            wf.version = old.version
            wf.revision = old.revision
            wf.status = old.status
            wf.tags = list(getattr(old, "tags", None) or [])
            wf.notifications = list(getattr(old, "notifications", None) or [])
            if wf.sandbox_profile_id == "":
                wf.sandbox_profile_id = old.sandbox_profile_id
                wf.auto_select_sandbox = bool(old.auto_select_sandbox)
            if wf.version == 0:
                wf.version = 1
        else:
            wf.id = new_chat_id("wf")
        if not wf.auto_select_sandbox and wf.sandbox_profile_id == "":
            sandboxes = await self._repo_call(
                server, "catalog", ("sandboxes", "Sandboxes"), default=[]
            )
            for sandbox in sandboxes or []:
                if sandbox.project_id == room.project_id:
                    wf.sandbox_profile_id = sandbox.id
                    break
                if wf.sandbox_profile_id == "" and bool(sandbox.shared):
                    wf.sandbox_profile_id = sandbox.id
            if wf.sandbox_profile_id == "":
                return wf, "项目还没有可用的沙箱，请先在「沙箱」里创建一个"
        seen: set[str] = set()
        for index, node_spec in enumerate(req.nodes):
            node_id = node_spec.id.strip()
            if node_id == "" or node_id in seen:
                return wf, "步骤 ID 不能为空或重复"
            seen.add(node_id)
            node = models.WorkflowNode(
                id=node_id,
                name=fallback_name(node_spec.name.strip(), node_id),
                type=node_spec.type,
                node_prompt=node_spec.node_prompt.strip(),
                max_attempts=1,
                max_reworks=2,
                join_rule=node_spec.join_rule,
                default_target=node_spec.default_target,
                artifact_outputs=list(node_spec.artifact_outputs),
            )
            node.position = models.Position(x=node_spec.x, y=node_spec.y)
            if node_spec.type == "agent":
                agent = await self._repo_call(
                    server, "catalog", ("agent", "Agent"), node_spec.agent_id, default=None
                )
                if agent is None or not catalog_visible(
                    str(getattr(agent, "project_id", "") or ""),
                    bool(getattr(agent, "shared", False)),
                    room.project_id,
                ):
                    return wf, f"第 {index + 1} 步「{node.name}」还没有选定可用的角色"
                node.agent_id = agent.id
                node.metric_stage = "development"
            elif node_spec.type == "script":
                script = node_spec.script.strip()
                if script == "":
                    script = 'echo "' + node.name.replace('"', "") + '"'
                node.script = script
                node.script_language = "shell"
                node.metric_stage = "testing"
            elif node_spec.type == "approval":
                node.metric_stage = "none"
            else:
                return wf, f"第 {index + 1} 步的类型只能是 agent、script 或 approval"
            metric_stage = node_spec.metric_stage.strip()
            if metric_stage != "":
                node.metric_stage = metric_stage
            wf.nodes.append(node)
        for index, edge in enumerate(req.edges):
            source = edge.source
            target = edge.target
            if source not in seen or target not in seen or source == target:
                return wf, "连线指向了不存在的步骤"
            when = edge.when or "success"
            if when == "rework":
                for node in wf.nodes:
                    if node.id == source:
                        node.reject_to = target
                        node.on_failure = "reject"
                continue
            wf.edges.append(
                models.WorkflowEdge(
                    id=f"e{index + 1}-{source}-{target}",
                    source=source,
                    target=target,
                    when=when,
                    condition=edge.condition,
                )
            )
        workflow_routing.normalize_workflow_routing_edge_ids(wf)
        store = self._store(server)
        try:
            await workflow_routing.validate_workflow_routing_with_store(store, wf)
        except Exception as exc:
            return wf, str(exc)
        return wf, ""

    async def usage(self, request: Request, server: Any) -> Response:
        room, space, denied = await self.load_space(request, server, False)
        if denied is not None:
            return denied
        lanes = await self.lanes(server, room, space)
        days: dict[str, dict[str, int]] = {}
        out_lanes: list[dict[str, Any]] = []
        total_tokens = 0
        total_cost = 0.0
        total_tools = 0
        total_seconds = 0
        now = dt.datetime.now(dt.UTC)

        for lane in lanes:
            if lane.get("runId", "") == "":
                continue
            lane_seconds = 0
            lane_nodes: list[dict[str, Any]] = []
            for node in lane.get("nodes") or []:
                started = _parse_wire_time(node.get("startedAt"))
                if started is None:
                    continue
                finished = _parse_wire_time(node.get("finishedAt"))
                end = finished if finished is not None else now
                delta = end - started
                if delta.total_seconds() > 0:
                    lane_seconds += int(delta.total_seconds())
                node_out = dict(node)
                node_out.pop("output", None)
                node_out.pop("error", None)
                lane_nodes.append(node_out)
                local_day = started.astimezone().strftime("%Y-%m-%d")
                day_bucket = days.setdefault(local_day, {})
                wf_name = str(lane.get("workflowName", "") or "")
                day_bucket[wf_name] = day_bucket.get(wf_name, 0) + int(node.get("tokens", 0) or 0)
            lane_tokens = int(lane.get("tokens", 0) or 0)
            lane_cost = float(lane.get("costUsd", 0) or 0)
            lane_tools = int(lane.get("toolCalls", 0) or 0)
            out_lanes.append(
                {
                    "runId": lane.get("runId", ""),
                    "name": lane.get("workflowName", ""),
                    "status": lane.get("status", ""),
                    "tokens": lane_tokens,
                    "costUsd": lane_cost,
                    "toolCalls": lane_tools,
                    "seconds": lane_seconds,
                    "nodes": lane_nodes,
                }
            )
            total_tokens += lane_tokens
            total_cost += lane_cost
            total_tools += lane_tools
            total_seconds += lane_seconds
        day_items: list[dict[str, Any]] = []
        for key in sorted(days):
            bucket = days[key]
            day_items.append(
                {"day": key, "lanes": {name: bucket[name] for name in sorted(bucket)}}
            )
        return gh.json_response(
            {
                "tokens": total_tokens,
                "costUsd": total_cost,
                "toolCalls": total_tools,
                "seconds": total_seconds,
                "lanes": out_lanes,
                "days": day_items,
            }
        )


def _parse_wire_time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or value.startswith("0001-01-01"):
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def _flow_node_wire(node: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": node.id,
        "name": node.name,
        "type": node.type,
    }
    if node.node_prompt != "":
        out["nodePrompt"] = node.node_prompt
    out["agentId"] = node.agent_id
    out["script"] = node.script
    out["metricStage"] = node.metric_stage
    if node.join_rule != "":
        out["joinRule"] = node.join_rule
    if node.default_target != "":
        out["defaultTarget"] = node.default_target
    if node.artifact_outputs:
        out["artifactOutputs"] = [_model_wire(item) for item in node.artifact_outputs]
    out["x"] = node.x
    out["y"] = node.y
    return out


def _parse_flow_request(raw: dict[str, Any]) -> tuple[Any, Response | None]:
    from hhcortex.domain import models

    nodes_raw = raw.get("nodes")
    edges_raw = raw.get("edges")
    if nodes_raw is None:
        nodes_raw = []
    if edges_raw is None:
        edges_raw = []
    if not isinstance(nodes_raw, list) or not isinstance(edges_raw, list):
        return None, gh.json_response({"error": "invalid request body"}, 400)
    nodes: list[types.SimpleNamespace] = []
    for item in nodes_raw:
        if not isinstance(item, dict):
            return None, gh.json_response({"error": "invalid request body"}, 400)
        contracts_raw = item.get("artifactOutputs") or []
        if not isinstance(contracts_raw, list):
            return None, gh.json_response({"error": "invalid request body"}, 400)
        contracts = [
            models.ArtifactContract.from_wire(entry) for entry in contracts_raw if isinstance(entry, dict)
        ]
        nodes.append(
            types.SimpleNamespace(
                id=_text(item.get("id")),
                name=_text(item.get("name")),
                type=_text(item.get("type")),
                node_prompt=_text(item.get("nodePrompt")),
                agent_id=_text(item.get("agentId")),
                script=_text(item.get("script")),
                metric_stage=_text(item.get("metricStage")),
                join_rule=_text(item.get("joinRule")),
                default_target=_text(item.get("defaultTarget")),
                artifact_outputs=contracts,
                x=_parse_float(item.get("x")),
                y=_parse_float(item.get("y")),
            )
        )
    edges: list[types.SimpleNamespace] = []
    for item in edges_raw:
        if not isinstance(item, dict):
            return None, gh.json_response({"error": "invalid request body"}, 400)
        condition = None
        if isinstance(item.get("condition"), dict):
            condition = models.WorkflowCondition.from_wire(item["condition"])
        edges.append(
            types.SimpleNamespace(
                source=_text(item.get("source")),
                target=_text(item.get("target")),
                when=_text(item.get("when")),
                condition=condition,
            )
        )
    return (
        types.SimpleNamespace(
            artifact_id=_text(raw.get("artifactId")),
            workflow_id=_text(raw.get("workflowId")),
            name=_text(raw.get("name")),
            description=_text(raw.get("description")),
            sop_lane=_text(raw.get("sopLane")),
            sandbox_profile_id=_text(raw.get("sandboxProfileId")),
            nodes=nodes,
            edges=edges,
        ),
        None,
    )


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def api_error(raw: bytes, fallback: str) -> str:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        return fallback
    if isinstance(parsed, dict):
        message = parsed.get("error")
        if isinstance(message, str) and message.strip() != "":
            return message
    return fallback


def ensure_routes(server: Any) -> Any:
    from .spaces import ensure_handler

    return ensure_handler(server)


def register_routes(server: Any) -> Any:
    handler = ensure_routes(server)
    server.get("/api/spaces/:id/lanes", handler.lane_list)
    server.get("/api/spaces/:id/lanes/:runId", handler.lane)
    server.post("/api/spaces/:id/sops", handler.start_sops)
    server.post("/api/spaces/:id/flows", handler.save_flow)
    server.get("/api/spaces/:id/usage", handler.usage)
    return handler


__all__ = [
    "INPUTS_HEADING",
    "SpaceLanesMixin",
    "api_error",
    "fill_lane",
    "indent_text",
    "register_routes",
    "wire_time",
    "with_inputs",
]