"""Run events, log records and telemetry helpers."""

from __future__ import annotations

import copy
import datetime as dt
import time
from typing import Any

from hhcortex.domain.models import (
    KnowledgeRead,
    Run,
    RunEvent,
    TelemetryContext,
    TelemetryEvent,
    WorkerEnvelope,
)
from hhcortex.domain.run_eval import terminal_run_status
from hhcortex.gofmt import go_quote
from hhcortex.observability import hooks as obs_hooks

MAX_TELEMETRY_PROGRESS_RUNES = 24_000

_ADAPTER_HOOKS = getattr(obs_hooks, "AdapterHooks", "agentflow-hooks")
_ADAPTER_OTEL = getattr(obs_hooks, "AdapterOTEL", "otlp")


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or getattr(value, "year", 0) <= 1


def _side_channel_adapter(adapter: str) -> bool:
    return adapter == _ADAPTER_HOOKS or adapter == _ADAPTER_OTEL


def _resolve_agent(store: Any, wf: Any, agent_id: str) -> Any:
    try:
        from .assets import workflow_agent
    except Exception:
        return None
    return workflow_agent(store, wf, agent_id)


async def _resolve_node_executor(store: Any, wf: Any, node: Any, agent: Any) -> Any:
    try:
        from .prompt import resolve_workflow_node_executor
    except Exception:
        return None
    return await resolve_workflow_node_executor(store, wf, node, agent)


def log_attributes(event: TelemetryEvent) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "eventName": event.name,
        "category": event.category,
        "phase": event.phase,
    }
    source_attrs = event.attributes or {}
    for key in ("input", "status", "exitCode", "repositoryId", "repositoryName", "repositoryDir"):
        if key in source_attrs and source_attrs[key] is not None:
            attrs[key] = source_attrs[key]
    return attrs


def should_record_log(event: TelemetryEvent) -> bool:
    adapter = getattr(getattr(event, "source", None), "adapter", "") or ""
    if _side_channel_adapter(adapter):
        return False
    if event.category in ("reasoning", "usage") or (
        event.category == "output" and (event.name or "").endswith(".delta")
    ):
        return False
    if event.category == "model" and event.name == "model.request":
        return False
    if is_noisy_worker_log(event):
        return False
    return (event.message or "") != ""


def is_noisy_worker_log(event: TelemetryEvent) -> bool:
    if event.level == "error":
        return False
    if event.category == "tool" and event.phase == "finish":
        return True
    return tool_completion_message(event.message or "")


def tool_completion_message(msg: str) -> bool:
    s = (msg or "").strip()
    if not s:
        return False
    if s in ("工具完成", "tool result", "工具返回结果", "工具结果"):
        return True
    if s.startswith("工具完成 "):
        return True
    name, sep, rest = s.partition(" ")
    if not sep or not looks_like_tool_name(name):
        return False
    return (
        rest == "完成"
        or rest.startswith("完成:")
        or rest.startswith("完成：")
        or rest == "结果"
        or rest.startswith("结果")
    )


def looks_like_tool_name(name: str) -> bool:
    if not name or len(name) > 64:
        return False
    for ch in name:
        if "a" <= ch <= "z" or "A" <= ch <= "Z" or "0" <= ch <= "9" or ch in "_-./":
            continue
        return False
    return True


def bounded_log_body(value: str) -> str:
    limit = 64 * 1024
    raw = (value or "").encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", errors="ignore") + " … [log truncated]"


def compact_progress_text(value: str) -> str:
    if len(value) <= MAX_TELEMETRY_PROGRESS_RUNES:
        return value
    half = MAX_TELEMETRY_PROGRESS_RUNES // 2
    return value[:half] + "\n…[stream truncated]…\n" + value[len(value) - half :]


def coalesce_progress_telemetry(events: list[TelemetryEvent], observation: TelemetryEvent) -> bool:
    if (
        observation.phase != "progress"
        or observation.usage is not None
        or (
            observation.category not in ("reasoning", "output")
            and observation.name != "tool.input"
        )
    ):
        return False
    for i in range(len(events) - 1, -1, -1):
        candidate = events[i]
        if candidate.node_id != observation.node_id:
            continue
        if (
            candidate.phase != "progress"
            or candidate.category != observation.category
            or candidate.name != observation.name
        ):
            return False
        updated = copy.copy(candidate)
        updated.message = compact_progress_text(
            (candidate.message or "") + (observation.message or "")
        )
        updated.sequence = observation.sequence
        updated.timestamp = observation.timestamp
        updated.level = observation.level
        events.pop(i)
        events.append(updated)
        return True
    return False


def append_control_telemetry(run: Run, node_id: str, name: str, message: str) -> None:
    now = _utcnow()
    run.telemetry_sequence += 1
    if run.telemetry is None:
        run.telemetry = []
    run.telemetry.append(
        TelemetryEvent(
            id=f"obs-{time.time_ns()}",
            run_id=run.id,
            node_id=node_id,
            sequence=run.telemetry_sequence,
            timestamp=now,
            category="verification",
            name=name,
            phase="finish",
            level="info",
            message=message,
        )
    )


class RunEventsMixin:
    """Engine methods for run events."""

    async def append_run_event(self, run_id: str, typ: str, msg: str) -> None:
        def mutate(r: Run) -> None:
            self.event(r, "", typ, msg)

        await self.update_run(run_id, mutate)

    def event(self, r: Run, node_id: str, t: str, msg: str) -> None:
        if r.events is None:
            r.events = []
        r.events.append(
            RunEvent(
                id=f"evt-{time.time_ns()}",
                run_id=r.id,
                node_id=node_id,
                type=t,
                message=msg,
                timestamp=_utcnow(),
            )
        )

    async def observe(self, run_id: str, node_id: str, observation: TelemetryEvent) -> None:
        try:
            status, ok = await self.repo.runs.read_run_status(run_id)
        except Exception:
            status, ok = "", False
        if ok and terminal_run_status(status) and observation.name != "sandbox.closed":
            return
        self.enqueue_observation(run_id, node_id, observation)

    async def ingest_otlp_traces(self, events: list[TelemetryEvent]) -> int:
        accepted = 0
        for raw in events or []:
            event = copy.copy(raw)
            run_id = (event.run_id or "").strip()
            if not run_id:
                run_id = (getattr(event.context, "run_id", "") or "").strip()
            if not run_id:
                continue
            run = await self.repo.runs.run_progress(run_id)
            if run is None:
                continue
            node_id = (event.node_id or "").strip()
            if not node_id:
                node_id = (getattr(event.context, "node_id", "") or "").strip()
            node = (run.nodes or {}).get(node_id)
            if node is not None and node.provider:
                event.provider = node.provider
                event.source = copy.copy(event.source)
                event.source.provider = node.provider
            await self.observe(run_id, node_id, event)
            accepted += 1
        await self.flush_all_observations()
        return accepted

    async def ingest_worker_envelope(self, run_id: str, envelope: WorkerEnvelope) -> None:
        if envelope.spec_version != "agentflow.observability/v1":
            raise ValueError(f"unsupported observability spec {go_quote(envelope.spec_version or '')}")
        run = await self.repo.runs.run_progress(run_id)
        if run is None:
            raise ValueError("run not found")
        kind = envelope.type
        if kind == "observation":
            if envelope.observation is None:
                raise ValueError("observation is required")
            source = envelope.observation.source
            if not source.layer or not source.adapter:
                raise ValueError("observation source.layer and source.adapter are required")
            node_id = envelope.observation.context.node_id
            if not node_id:
                node_id = envelope.observation.node_id
            if node_id:
                if node_id not in (run.nodes or {}):
                    raise ValueError("node not found in run")
            await self.observe(run_id, node_id, copy.copy(envelope.observation))
            await self.flush_all_observations()
            return
        if kind == "log":
            if envelope.log is None:
                raise ValueError("log is required")
            log = copy.copy(envelope.log)
            log.context = copy.copy(envelope.log.context)
            source = log.source
            if not source.layer or not source.adapter:
                raise ValueError("log source.layer and source.adapter are required")
            if not log.body:
                raise ValueError("log body is required")
            if len(log.body.encode("utf-8")) > 64 * 1024:
                raise ValueError("log body exceeds 65536 bytes")
            if log.context.node_id:
                if log.context.node_id not in (run.nodes or {}):
                    raise ValueError("node not found in run")

            def mutate(r: Run) -> None:
                now = _utcnow()
                r.log_sequence += 1
                log.spec_version = "agentflow.observability/v1"
                log.id = f"log-{time.time_ns()}"
                log.sequence = r.log_sequence
                if _is_zero_time(log.timestamp):
                    log.timestamp = now
                log.context.run_id = run_id
                log.context.trace_id = run_id
                if not log.level:
                    log.level = "info"
                if not log.stream:
                    log.stream = "worker"
                if r.logs is None:
                    r.logs = []
                r.logs.append(log)
                if len(r.logs) > 8000:
                    r.logs = list(r.logs[len(r.logs) - 8000 :])

            await self.update_run(run_id, mutate)
            return
        raise ValueError("type must be observation or log")

    async def observation_context(
        self,
        run: Run,
        node_id: str,
        nr: Any,
        event: TelemetryEvent,
    ) -> TelemetryContext:
        base = run.execution_context or TelemetryContext()
        ctx = copy.copy(base)
        ctx.run_id = run.id
        ctx.trace_id = run.id
        ctx.workflow_id = run.workflow_id
        ctx.workflow_version = run.workflow_snapshot.version
        ctx.node_id = node_id
        ctx.session_id = event.session_id
        ctx.parent_span_id = event.parent_id
        if nr is not None:
            ctx.attempt = nr.attempt
            ctx.sandbox_id = nr.sandbox_id
            ctx.span_id = f"{run.id}:{node_id}:{nr.attempt}"
        for node in run.workflow_snapshot.nodes or []:
            if node.id == node_id:
                ctx.agent_id = node.agent_id
                ctx.executor_id = node.executor_id
                ctx.metric_stage = node.metric_stage
                agent = await _resolve_agent(self.repo, run.workflow_snapshot, node.agent_id)
                if agent is not None:
                    ctx.agent_version = agent.version
                    try:
                        executor = await _resolve_node_executor(
                            self.repo, run.workflow_snapshot, node, agent
                        )
                    except Exception:
                        executor = None
                    if executor is not None:
                        ctx.executor_id = executor.id
                break
        try:
            tasks = await self.repo.tasks.tasks()
        except Exception:
            tasks = []
        for task in tasks or []:
            if getattr(task, "run_id", "") == run.id:
                ctx.task_id = task.id
                ctx.issue_id = getattr(task, "issue_id", "")
                try:
                    issue = await self.repo.issues.issue(task.issue_id)
                except Exception:
                    issue = None
                if issue is not None:
                    ctx.project_id = getattr(issue, "project_id", "")
                    if hasattr(issue, "requirement_tapd_id"):
                        ctx.tapdid = issue.requirement_tapd_id() or ""
                    else:
                        from hhcortex.domain.issue import issue_requirement_tapd_id

                        ctx.tapdid = issue_requirement_tapd_id(issue) or ""
                break
        return ctx

    async def node_knowledge_reads(
        self, run_id: str, node_id: str, attempt: int
    ) -> list[KnowledgeRead]:
        if self is None or getattr(self, "repo", None) is None or not run_id or not node_id:
            return []
        async with self.state_mu:
            r = await self.repo.runs.run_state(run_id)
            if r is None:
                return []
            node = (r.nodes or {}).get(node_id)
            if node is None or not node.knowledge_reads:
                return []
            out: list[KnowledgeRead] = []
            for kr in node.knowledge_reads:
                if attempt > 0 and kr.attempt > 0 and kr.attempt != attempt:
                    continue
                out.append(kr)
            return out

    async def record_knowledge_read(
        self, run_id: str, node_id: str, read: KnowledgeRead
    ) -> None:
        def mutate(r: Run) -> None:
            node = (r.nodes or {}).get(node_id)
            if node is not None and node.status == "running" and node.attempt == read.attempt:
                node.knowledge_reads.append(read)

        await self.update_run(run_id, mutate)


__all__ = [
    "MAX_TELEMETRY_PROGRESS_RUNES",
    "RunEventsMixin",
    "append_control_telemetry",
    "bounded_log_body",
    "coalesce_progress_telemetry",
    "compact_progress_text",
    "is_noisy_worker_log",
    "log_attributes",
    "looks_like_tool_name",
    "should_record_log",
    "tool_completion_message",
]