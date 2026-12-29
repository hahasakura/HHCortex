"""Observation buffering and application."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.models import LogRecord, Run, TelemetryEvent, TelemetrySource
from hhcortex.domain.run_eval import terminal_run_status
from hhcortex.observability import hooks as obs_hooks

from .observability import (
    apply_final_usage,
    apply_message_usage,
    apply_usage,
    clarify_process_log,
    message_usage_key,
)
from .run_events import (
    append_control_telemetry,
    bounded_log_body,
    coalesce_progress_telemetry,
    compact_progress_text,
    is_noisy_worker_log,
    log_attributes,
    looks_like_tool_name,
    should_record_log,
    tool_completion_message,
)

OBSERVATION_FLUSH_INTERVAL = 0.05
OBSERVATION_FLUSH_KICK_SIZE = 32
MAX_TELEMETRY_PROGRESS_RUNES = 24_000

_ADAPTER_HOOKS = getattr(obs_hooks, "AdapterHooks", "agentflow-hooks")
_ADAPTER_OTEL = getattr(obs_hooks, "AdapterOTEL", "otlp")
_MESSAGE_USAGE_ADAPTERS = ("anthropic-stream-v1", "codebuddy-stream-json-v1")


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or getattr(value, "year", 0) <= 1


def _unix_nano(now: dt.datetime) -> int:
    return int(now.timestamp() * 1_000_000_000)


@dataclass
class PendingObservation:
    run_id: str
    node_id: str
    event: TelemetryEvent

    @property
    def runID(self) -> str:
        return self.run_id

    @property
    def nodeID(self) -> str:
        return self.node_id


def _side_channel_adapter(adapter: str) -> bool:
    return adapter == _ADAPTER_HOOKS or adapter == _ADAPTER_OTEL


def observation_activity(observation: TelemetryEvent) -> tuple[str, bool]:
    category = observation.category
    if category == "reasoning":
        return "模型正在推理", True
    if category == "output":
        return "模型正在生成输出", True
    if category == "tool":
        if observation.name == "tool.call" and (
            observation.phase != "finish" or observation.level == "error"
        ):
            return "调用工具：" + (observation.message or ""), True
        return "", False
    if category == "sandbox":
        if observation.name != "sandbox.closed":
            return observation.message or "", True
        return "", False
    if category == "process":
        if observation.name != "process.started":
            return observation.message or "", True
        label = observation.provider or ""
        if label == "":
            label = "执行器"
        if observation.model:
            label += " · " + observation.model
        return label + " 已启动", True
    if observation.message:
        return observation.message, True
    return observation.name or "", True


class EngineObserveMixin:
    """Engine methods for observability."""

    def _obs_lock(self) -> threading.Lock:
        lock = getattr(self, "obs_mu", None)
        if lock is None:
            lock = threading.Lock()
            self.obs_mu = lock
        return lock

    def enqueue_observation(self, run_id: str, node_id: str, observation: TelemetryEvent) -> None:
        if self is None:
            return
        lock = self._obs_lock()
        with lock:
            if getattr(self, "obs_pending", None) is None:
                self.obs_pending = []
            self.obs_pending.append(PendingObservation(run_id, node_id, observation))
            count = len(self.obs_pending)
        if count >= OBSERVATION_FLUSH_KICK_SIZE:
            self.signal_observation_flush()

    def signal_observation_flush(self) -> None:
        if self is None or getattr(self, "obs_kick", None) is None:
            return
        try:
            self.obs_kick.put_nowait(True)
        except Exception:
            pass

    async def observation_flush_loop(self, ctx: Any = None) -> None:
        if self is None or getattr(self, "obs_kick", None) is None:
            return
        while True:
            if ctx is not None and getattr(ctx, "is_set", lambda: False)():
                await self.flush_all_observations()
                return
            try:
                await asyncio.wait_for(self.obs_kick.get(), timeout=OBSERVATION_FLUSH_INTERVAL)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                await self.flush_all_observations()
                raise
            await self.flush_all_observations()

    async def flush_all_observations(self) -> None:
        if self is None:
            return
        for run_id in self.pending_observation_run_ids():
            await self.update_run(run_id, None)

    def pending_observation_run_ids(self) -> list[str]:
        lock = getattr(self, "obs_mu", None)
        if lock is None:
            return []
        with lock:
            seen: set[str] = set()
            ids: list[str] = []
            for item in self.obs_pending or []:
                if item.run_id in seen:
                    continue
                seen.add(item.run_id)
                ids.append(item.run_id)
            return ids

    def take_pending_observations(self, run_id: str) -> list[PendingObservation]:
        lock = getattr(self, "obs_mu", None)
        if lock is None:
            return []
        with lock:
            pending = self.obs_pending or []
            if not pending:
                return []
            taken: list[PendingObservation] = []
            kept: list[PendingObservation] = []
            for item in pending:
                if item.run_id == run_id:
                    taken.append(item)
                    continue
                kept.append(item)
            self.obs_pending = kept
            return taken

    async def apply_observation(self, r: Run, node_id: str, observation: TelemetryEvent) -> None:
        if terminal_run_status(r.status) and observation.name != "sandbox.closed":
            return
        obs_id = (observation.id or "").strip()
        if obs_id:
            if await self.repo.runs.telemetry_event_exists(r.id, obs_id):
                return
            for existing in r.telemetry or []:
                if existing.id == obs_id:
                    return
        now = _utcnow()
        if not (observation.id or "").strip():
            observation.id = f"obs-{_unix_nano(now)}"
        observation.run_id = r.id
        observation.node_id = node_id
        r.telemetry_sequence += 1
        observation.sequence = r.telemetry_sequence
        adapter = getattr(observation.source, "adapter", "") or ""
        if _is_zero_time(observation.timestamp) or not _side_channel_adapter(adapter):
            observation.timestamp = now
        observation.spec_version = "agentflow.observability/v1"
        if not observation.level:
            observation.level = "info"
        clarify_process_log(observation)
        nr = (r.nodes or {}).get(node_id)
        observation.context = await self.observation_context(r, node_id, nr, observation)
        if not observation.source.layer:
            layer = "orchestrator"
            if observation.category in ("sandbox", "process"):
                layer = "sandbox"
            if observation.category == "verification":
                layer = "verification"
            observation.source = TelemetrySource(
                layer=layer, adapter="agentflow-control-plane", provider=observation.provider
            )
        if should_record_log(observation):
            r.log_sequence += 1
            stream = "worker"
            if observation.name == "process.stdout":
                stream = "stdout"
            if observation.name == "process.stderr":
                stream = "stderr"
            if observation.source.layer != "executor" and observation.category != "process":
                stream = "platform"
            r.logs.append(
                LogRecord(
                    spec_version="agentflow.observability/v1",
                    id=f"log-{_unix_nano(now)}",
                    sequence=r.log_sequence,
                    timestamp=now,
                    level=observation.level,
                    stream=stream,
                    body=bounded_log_body(observation.message or ""),
                    source=observation.source,
                    context=observation.context,
                    attributes=log_attributes(observation),
                )
            )
            if len(r.logs) > 8000:
                r.logs = list(r.logs[len(r.logs) - 8000 :])
        if nr is not None:
            if observation.provider:
                nr.provider = observation.provider
            if observation.model:
                nr.model = observation.model
            if observation.session_id:
                nr.session_id = observation.session_id
                nr.resume_session_id = ""
            metrics_side_channel = _side_channel_adapter(
                getattr(observation.source, "adapter", "") or ""
            )
            if not metrics_side_channel:
                activity, ok = observation_activity(observation)
                if ok:
                    nr.activity = activity
                if (
                    observation.category == "tool"
                    and observation.name == "tool.call"
                    and observation.phase == "finish"
                ):
                    nr.tool_calls += 1
                    r.tool_calls += 1
                message_usage = (
                    observation.name == "usage.update" and adapter in _MESSAGE_USAGE_ADAPTERS
                )
                if observation.name == "model.request" and observation.phase == "start":
                    if nr.usage_stream_cursors is not None:
                        nr.usage_stream_cursors.pop(
                            message_usage_key(nr.session_id, observation.parent_id), None
                        )
                if observation.usage is not None:
                    if message_usage:
                        apply_message_usage(
                            r,
                            nr,
                            observation.session_id,
                            observation.parent_id,
                            observation.usage,
                        )
                    elif observation.name == "usage.final":
                        apply_final_usage(r, nr, observation)
                    else:
                        apply_usage(r, nr, observation.session_id, observation.usage)
        if r.telemetry is None:
            r.telemetry = []
        coalesced = coalesce_progress_telemetry(r.telemetry, observation)
        if not coalesced:
            r.telemetry.append(observation)
        if len(r.telemetry) > 4000:
            r.telemetry = list(r.telemetry[len(r.telemetry) - 4000 :])


__all__ = [
    "MAX_TELEMETRY_PROGRESS_RUNES",
    "OBSERVATION_FLUSH_INTERVAL",
    "OBSERVATION_FLUSH_KICK_SIZE",
    "EngineObserveMixin",
    "PendingObservation",
    "append_control_telemetry",
    "bounded_log_body",
    "coalesce_progress_telemetry",
    "compact_progress_text",
    "is_noisy_worker_log",
    "log_attributes",
    "looks_like_tool_name",
    "observation_activity",
    "should_record_log",
    "tool_completion_message",
]