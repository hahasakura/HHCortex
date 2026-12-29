"""Protocol normalization of provider output streams."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from typing import Any

from hhcortex.domain.constants import ObservabilitySpecVersion
from hhcortex.domain.knowledge_ref import has_knowledge_citation_markers
from hhcortex.domain.models import (
    AdapterDescriptor,
    ErrorObservation,
    MetricPoint,
    ModelObservation,
    TelemetryContext,
    TelemetryEvent,
    TelemetrySource,
    TokenUsage,
    ToolObservation,
)
from hhcortex.domain.models import (
    ObservabilitySpec as DomainObservabilitySpec,
)
from hhcortex.domain.user import AgentCLIExecutorKinds

from .protocol_tools import (
    clip_tool_msg,
    first_non_empty,
    safe_native_attributes,
    slim_tool_input,
    summarize_tool_call,
    summarize_tool_result,
    token_usage,
    tool_input_ready,
)

PROTOCOL_GENERIC = 0
PROTOCOL_ANTHROPIC = 1
PROTOCOL_CODEX = 2
PROTOCOL_TRANSLATED = 3

protocolGeneric = PROTOCOL_GENERIC
protocolAnthropic = PROTOCOL_ANTHROPIC
protocolCodex = PROTOCOL_CODEX
protocolTranslated = PROTOCOL_TRANSLATED

PROTOCOL_PARSER_NAMES = {
    "generic": PROTOCOL_GENERIC,
    "anthropic": PROTOCOL_ANTHROPIC,
    "codex": PROTOCOL_CODEX,
    "translated": PROTOCOL_TRANSLATED,
}


def _parser_value(parser: Any) -> int:
    if isinstance(parser, str):
        return PROTOCOL_PARSER_NAMES.get(parser, PROTOCOL_GENERIC)
    return int(parser)


def _string_value(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _slice_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int64_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value, 10)
        except ValueError:
            return 0
    return 0


def _float64_value(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


class DoneSignal:
    """Thread-safe completion signal with an async wait() like an Event."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def set(self) -> None:
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        while not self._event.is_set():
            await asyncio.sleep(0.01)


class _ToolUseBuf:
    def __init__(self, tool_id: str, name: str, session_id: str, parent_id: str) -> None:
        self.id = tool_id
        self.name = name
        self.session_id = session_id
        self.parent_id = parent_id
        self.json = ""
        self.emitted = False


class ProtocolAdapter:
    def __init__(
        self,
        ex: Any,
        sink: Any,
        parser: Any,
        adapter_id: str,
    ) -> None:
        self.ex = ex
        self.sink = sink
        self.parser = _parser_value(parser)
        self.adapter_id = adapter_id
        self.mu = threading.Lock()
        self.result = ""
        self.last_output = ""
        self.pre_gate_cited_output = ""
        self.failed = False
        self.reasoning_buf = ""
        self.done = DoneSignal()
        self.tools: dict[str, _ToolUseBuf] = {}
        self.current_tool_id = ""
        self.translate: Any = None
        self.code_buddy_stream: Any = None

    @property
    def codeBuddyStream(self) -> Any:
        return self.code_buddy_stream

    @codeBuddyStream.setter
    def codeBuddyStream(self, value: Any) -> None:
        self.code_buddy_stream = value

    def completed(self) -> Any:
        if self.code_buddy_stream is not None:
            return self.code_buddy_stream.drained
        return self.done

    Completed = completed

    def finished(self) -> bool:
        return self.done.is_set()

    Finished = finished

    def failed_value(self) -> bool:
        with self.mu:
            return self.failed

    Failed = failed_value

    def record_result(self, result: str, failed: bool) -> None:
        with self.mu:
            self.result = result
            self.failed = failed
        self.done.set()

    recordResult = record_result

    def finish_code_buddy_stream(self) -> None:
        stream = self.code_buddy_stream
        if stream is not None:
            stream.stop()
            event = stream.timeout_event()
            if event is not None and getattr(event, "name", "") != "":
                self.emit(event)

    finishCodeBuddyStream = finish_code_buddy_stream

    def result_value(self) -> str:
        with self.mu:
            return self.result

    Result = result_value

    def visible_output(self) -> str:
        with self.mu:
            out = self.last_output
            if self.result.strip() != "":
                out = self.result
            if (
                not self.failed
                and self.pre_gate_cited_output != ""
                and not has_knowledge_citation_markers(out)
                and is_brief_post_gate_closing(out, self.pre_gate_cited_output)
            ):
                return self.pre_gate_cited_output
            return out

    VisibleOutput = visible_output

    def note_output(self, text: str) -> None:
        text = text.strip()
        if text == "":
            return
        with self.mu:
            self.last_output = text
            if (
                self.pre_gate_cited_output != ""
                and text != self.pre_gate_cited_output
                and not has_knowledge_citation_markers(text)
                and not is_brief_post_gate_closing(text, self.pre_gate_cited_output)
            ):
                self.pre_gate_cited_output = ""

    noteOutput = note_output

    def snapshot_pre_gate_cited_output(self) -> None:
        with self.mu:
            if has_knowledge_citation_markers(self.last_output):
                self.pre_gate_cited_output = self.last_output
            else:
                self.pre_gate_cited_output = ""

    snapshotPreGateCitedOutput = snapshot_pre_gate_cited_output

    def begin_tool_use(self, tool_id: str, name: str, session_id: str, parent_id: str) -> None:
        if tool_id == "":
            return
        with self.mu:
            buf = self.tools.get(tool_id)
            if buf is None:
                buf = _ToolUseBuf(tool_id, name, session_id, parent_id)
                self.tools[tool_id] = buf
            if name != "":
                buf.name = name
            if session_id != "":
                buf.session_id = session_id
            if parent_id != "":
                buf.parent_id = parent_id
            self.current_tool_id = tool_id

    beginToolUse = begin_tool_use

    def append_tool_json(self, partial: str) -> None:
        if partial == "":
            return
        with self.mu:
            buf = self.tools.get(self.current_tool_id)
            if buf is None:
                return
            buf.json += partial

    appendToolJSON = append_tool_json

    def flush_current_tool(self) -> None:
        with self.mu:
            tool_id = self.current_tool_id
            buf = self.tools.get(tool_id)
            raw = ""
            name = ""
            session_id = ""
            parent_id = ""
            if buf is not None:
                raw = buf.json
                name = buf.name
                session_id = buf.session_id
                parent_id = buf.parent_id
        if tool_id == "" or buf is None:
            return
        input_value: Any = None
        if raw.strip() != "":
            try:
                input_value = json.loads(raw)
            except (ValueError, TypeError):
                input_value = raw
        self.emit_tool_start(tool_id, name, session_id, parent_id, input_value)

    flushCurrentTool = flush_current_tool

    def emit_tool_start(
        self,
        tool_id: str,
        name: str,
        session_id: str,
        parent_id: str,
        input_value: Any,
    ) -> None:
        if tool_id == "" and name == "":
            return
        emit_name = name
        emit_session = session_id
        emit_parent = parent_id
        with self.mu:
            buf = self.tools.get(tool_id)
            if buf is None and tool_id != "":
                buf = _ToolUseBuf(tool_id, name, session_id, parent_id)
                self.tools[tool_id] = buf
            if buf is not None and buf.emitted:
                return
            if buf is not None:
                buf.emitted = True
                if emit_name == "":
                    emit_name = buf.name
                if emit_session == "":
                    emit_session = buf.session_id
                if emit_parent == "":
                    emit_parent = buf.parent_id
        msg = summarize_tool_call(emit_name, input_value)
        self.emit(
            TelemetryEvent(
                category="tool",
                name="tool.call",
                phase="start",
                message=msg,
                session_id=emit_session,
                parent_id=emit_parent,
                tool_call_id=tool_id,
                attributes=slim_tool_input(input_value) or {},
                tool=ToolObservation(name=emit_name, operation="tool.use", call_id=tool_id),
            )
        )

    emitToolStart = emit_tool_start

    def tool_name(self, tool_id: str) -> str:
        with self.mu:
            buf = self.tools.get(tool_id)
            if buf is not None:
                return buf.name
            return ""

    toolName = tool_name

    def emit(self, event: TelemetryEvent) -> None:
        event = copy.copy(event)
        if event.provider == "":
            event.provider = getattr(self.ex, "kind", "") or ""
        if event.model == "":
            event.model = getattr(self.ex, "model", "") or ""
        event.spec_version = ObservabilitySpecVersion
        event.source = TelemetrySource(
            layer="executor",
            adapter=self.adapter_id,
            provider=event.provider,
            protocol=getattr(self.ex, "protocol", "") or "",
        )
        context = copy.copy(event.context) if event.context is not None else TelemetryContext()
        context.session_id = event.session_id
        event.context = context
        if event.usage is not None:
            event.metrics = usage_metrics(event.usage)
        if event.category == "tool" and event.tool is None:
            event.tool = ToolObservation(
                name=event.message, operation=event.name, call_id=event.tool_call_id
            )
        if event.category == "model":
            event.model_operation = ModelObservation(
                provider=event.provider, model=event.model, operation=event.name
            )
        if self.sink is not None:
            self.sink(event)

    def handle(self, event: TelemetryEvent) -> None:
        if event.name != "process.stdout" or getattr(self.ex, "protocol", "") not in (
            "stream-json",
            "jsonl",
        ):
            self.emit(event)
            return
        if self.parser == PROTOCOL_TRANSLATED:
            if self.translate is None:
                from .agent_cli_stream import new_agent_cli_translator

                self.translate = new_agent_cli_translator(getattr(self.ex, "kind", ""))
            translator = self.translate
            if translator is None:
                return
            lines = translator(event.message) if callable(translator) else translator.translate(event.message)
            for line in lines or []:
                try:
                    raw = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if raw is None:
                    raw = {}
                if isinstance(raw, dict):
                    self.handle_claude_stream(raw)
            return
        try:
            raw = json.loads(event.message)
        except (ValueError, TypeError):
            self.emit(event)
            return
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            self.emit(event)
            return
        if self.parser == PROTOCOL_ANTHROPIC:
            self.handle_claude_stream(raw)
        elif self.parser == PROTOCOL_CODEX:
            self.handle_codex_json(raw)
        else:
            self.handle_generic_json(raw)

    Handle = handle

    def handle_claude_stream(self, raw: dict[str, Any]) -> None:
        typ = _string_value(raw.get("type"))
        session_id = _string_value(raw.get("session_id"))
        if typ == "system":
            if _string_value(raw.get("subtype")) != "init":
                stream = self.code_buddy_stream
                if stream is not None:
                    stream.observe_task(raw, self.emit)
                return
            self.emit(
                TelemetryEvent(
                    category="lifecycle",
                    name="agent.initialized",
                    phase="start",
                    message="agent session initialized",
                    model=_string_value(raw.get("model")),
                    session_id=session_id,
                    attributes={"permissionMode": raw.get("permissionMode")},
                )
            )
        elif typ == "stream_event":
            inner = raw.get("event")
            self.handle_anthropic_event(
                inner if isinstance(inner, dict) else {},
                session_id,
                _string_value(raw.get("parent_tool_use_id")),
            )
        elif typ == "assistant":
            message = raw.get("message")
            message = message if isinstance(message, dict) else {}
            parts: list[str] = []
            called_submit_gate = False
            for block in _slice_value(message.get("content")):
                content = block if isinstance(block, dict) else {}
                block_type = _string_value(content.get("type"))
                if block_type == "text":
                    text = _string_value(content.get("text"))
                    if text != "":
                        parts.append(text)
                        self.emit(
                            TelemetryEvent(
                                category="output",
                                name="agent.output",
                                phase="progress",
                                message=text,
                                model=_string_value(message.get("model")),
                                session_id=session_id,
                            )
                        )
                elif block_type == "tool_use":
                    name = _string_value(content.get("name"))
                    if is_submit_gate_tool_name(name):
                        called_submit_gate = True
                    self.emit_tool_start(
                        _string_value(content.get("id")),
                        name,
                        session_id,
                        "",
                        content.get("input"),
                    )
            if len(parts) > 0:
                self.note_output("\n".join(parts))
            if called_submit_gate:
                self.snapshot_pre_gate_cited_output()
        elif typ == "user":
            message = raw.get("message")
            message = message if isinstance(message, dict) else {}
            for value in _slice_value(message.get("content")):
                content = value if isinstance(value, dict) else {}
                if _string_value(content.get("type")) != "tool_result":
                    continue
                failed = content.get("is_error") is True
                success = not failed
                tool_id = _string_value(content.get("tool_use_id"))
                name = self.tool_name(tool_id)
                msg = summarize_tool_result(name, failed, content.get("content"))
                self.emit(
                    TelemetryEvent(
                        category="tool",
                        name="tool.call",
                        phase="finish",
                        level="error" if failed else "info",
                        message=msg,
                        session_id=session_id,
                        tool_call_id=tool_id,
                        tool=ToolObservation(
                            name=name,
                            operation="tool.result",
                            call_id=tool_id,
                            success=success,
                        ),
                    )
                )
        elif typ == "error":
            stream = self.code_buddy_stream
            if stream is None or _string_value(raw.get("parent_tool_use_id")) != "":
                return
            if not self.finished():
                message = first_non_empty(
                    _string_value(raw.get("error")),
                    _string_value(raw.get("message")),
                    "CodeBuddy reported a stream error",
                )
                self.record_result(message, True)
                self.emit(
                    TelemetryEvent(
                        category="lifecycle",
                        name="agent.completed",
                        phase="finish",
                        level="error",
                        message=message,
                        session_id=session_id,
                    )
                )
            stream.finish_parent(True)
        elif typ == "result":
            if _string_value(raw.get("parent_tool_use_id")) != "":
                return
            result = _string_value(raw.get("result"))
            failed = raw.get("is_error") is True
            self.record_result(result, failed)
            usage = token_usage(raw.get("usage"))
            usage.cost_usd = _float64_value(raw.get("total_cost_usd"))
            if "total_cost_usd" in raw and (
                getattr(self.ex, "kind", "") != "codebuddy" or usage.cost_usd != 0
            ):
                usage.cost_status = "reported"
            self.emit(
                TelemetryEvent(
                    category="usage",
                    name="usage.final",
                    phase="finish",
                    message="final model usage",
                    session_id=session_id,
                    usage=usage,
                    attributes={
                        "durationMs": raw.get("duration_ms"),
                        "turns": raw.get("num_turns"),
                        "isError": raw.get("is_error"),
                        "usageReported": raw.get("usage") is not None,
                    },
                )
            )
            self.emit(
                TelemetryEvent(
                    category="lifecycle",
                    name="agent.completed",
                    phase="finish",
                    message=result,
                    session_id=session_id,
                )
            )
            stream = self.code_buddy_stream
            if stream is not None:
                stream.finish_parent(failed)

    handleClaudeStream = handle_claude_stream

    def handle_anthropic_event(self, event: dict[str, Any], session_id: str, parent_id: str) -> None:
        typ = _string_value(event.get("type"))
        if typ == "message_start":
            message = event.get("message")
            message = message if isinstance(message, dict) else {}
            self.emit(
                TelemetryEvent(
                    category="model",
                    name="model.request",
                    phase="start",
                    message="model generation started",
                    model=_string_value(message.get("model")),
                    session_id=session_id,
                    parent_id=parent_id,
                )
            )
            self.emit_anthropic_usage(message.get("usage"), session_id, parent_id)
        elif typ == "content_block_start":
            block = event.get("content_block")
            block = block if isinstance(block, dict) else {}
            if _string_value(block.get("type")) == "tool_use":
                tool_id = _string_value(block.get("id"))
                name = _string_value(block.get("name"))
                self.begin_tool_use(tool_id, name, session_id, parent_id)
                if tool_input_ready(block.get("input")):
                    self.emit_tool_start(tool_id, name, session_id, parent_id, block.get("input"))
            else:
                with self.mu:
                    self.current_tool_id = ""
        elif typ == "content_block_delta":
            delta = event.get("delta")
            delta = delta if isinstance(delta, dict) else {}
            delta_type = _string_value(delta.get("type"))
            if delta_type == "thinking_delta":
                text = _string_value(delta.get("thinking"))
                if getattr(self.ex, "kind", "") == "dsh":
                    self.emit(
                        TelemetryEvent(
                            category="reasoning",
                            name="agent.reasoning",
                            phase="progress",
                            message=text,
                            session_id=session_id,
                            parent_id=parent_id,
                        )
                    )
                else:
                    with self.mu:
                        self.reasoning_buf += text
            elif delta_type == "input_json_delta":
                self.append_tool_json(_string_value(delta.get("partial_json")))
        elif typ == "content_block_stop":
            self.flush_current_tool()
        elif typ == "message_stop":
            with self.mu:
                reasoning = self.reasoning_buf
                self.reasoning_buf = ""
            if reasoning != "":
                self.emit(
                    TelemetryEvent(
                        category="reasoning",
                        name="agent.reasoning",
                        phase="progress",
                        message=reasoning,
                        session_id=session_id,
                        parent_id=parent_id,
                    )
                )
            self.emit(
                TelemetryEvent(
                    category="model",
                    name="model.request",
                    phase="finish",
                    message="model generation finished",
                    session_id=session_id,
                    parent_id=parent_id,
                )
            )
        elif typ == "message_delta":
            self.emit_anthropic_usage(event.get("usage"), session_id, parent_id)

    handleAnthropicEvent = handle_anthropic_event

    def emit_anthropic_usage(self, value: Any, session_id: str, parent_id: str) -> None:
        usage = token_usage(value)
        if (
            usage.input_tokens
            + usage.output_tokens
            + usage.cache_read_tokens
            + usage.cache_write_tokens
            + usage.reasoning_tokens
            > 0
        ):
            self.emit(
                TelemetryEvent(
                    category="usage",
                    name="usage.update",
                    phase="progress",
                    session_id=session_id,
                    parent_id=parent_id,
                    usage=usage,
                )
            )

    emitAnthropicUsage = emit_anthropic_usage

    def handle_codex_json(self, raw: dict[str, Any]) -> None:
        typ = _string_value(raw.get("type"))
        session = _string_value(raw.get("thread_id"))
        if session == "":
            session = _string_value(raw.get("threadId"))
        if typ == "thread.started":
            self.emit(
                TelemetryEvent(
                    category="lifecycle",
                    name="agent.initialized",
                    phase="start",
                    message="codex thread initialized",
                    session_id=session,
                )
            )
        elif typ == "turn.started":
            self.emit(
                TelemetryEvent(
                    category="model",
                    name="model.request",
                    phase="start",
                    message="model generation started",
                    session_id=session,
                )
            )
        elif typ == "turn.completed":
            usage = token_usage(raw.get("usage"))
            self.emit(
                TelemetryEvent(
                    category="usage",
                    name="usage.final",
                    phase="finish",
                    message="final model usage",
                    session_id=session,
                    usage=usage,
                )
            )
            self.emit(
                TelemetryEvent(
                    category="model",
                    name="model.request",
                    phase="finish",
                    message="model generation finished",
                    session_id=session,
                )
            )
        elif typ == "turn.failed":
            message = _string_value(raw.get("message"))
            if message == "":
                message = "codex turn failed"
            self.emit(
                TelemetryEvent(
                    category="error",
                    name="model.error",
                    phase="finish",
                    level="error",
                    message=message,
                    session_id=session,
                    error=ErrorObservation(type="provider", message=message),
                )
            )
        elif typ in ("item.started", "item.completed", "item.updated"):
            item = raw.get("item")
            item = item if isinstance(item, dict) else {}
            item_type = _string_value(item.get("type"))
            phase = "progress"
            if typ == "item.started":
                phase = "start"
            elif typ == "item.completed":
                phase = "finish"
            tool_id = _string_value(item.get("id"))
            if item_type in ("command_execution", "mcp_tool_call", "tool_call"):
                name = _string_value(item.get("command"))
                shell_command = ""
                if item_type == "command_execution":
                    shell_command = name
                    name = "Shell"
                else:
                    name = first_non_empty(
                        name,
                        _string_value(item.get("name")),
                        _string_value(item.get("tool")),
                    )
                if is_submit_gate_tool_name(name):
                    self.snapshot_pre_gate_cited_output()
                msg = summarize_tool_call(name, item)
                success = _int64_value(item.get("exit_code")) == 0 and (
                    _string_value(item.get("status")) != "failed"
                )
                if phase == "finish":
                    out = first_non_empty(
                        _string_value(item.get("aggregated_output")),
                        _string_value(item.get("output")),
                        _string_value(item.get("text")),
                    )
                    msg = summarize_tool_result(name, not success, out)
                attrs: dict[str, Any] = {
                    "status": item.get("status"),
                    "exitCode": item.get("exit_code"),
                }
                if shell_command != "":
                    attrs["command"] = clip_tool_msg(shell_command)
                tool_obs = None
                if phase == "finish":
                    tool_obs = ToolObservation(
                        name=name,
                        command=shell_command,
                        operation=item_type,
                        call_id=tool_id,
                        success=success,
                    )
                elif item_type == "command_execution":
                    tool_obs = ToolObservation(
                        name=name, operation="tool.call", call_id=tool_id
                    )
                self.emit(
                    TelemetryEvent(
                        category="tool",
                        name="tool.call",
                        phase=phase,
                        message=msg,
                        session_id=session,
                        tool_call_id=tool_id,
                        attributes=attrs,
                        tool=tool_obs,
                    )
                )
            elif item_type == "agent_message":
                text = _string_value(item.get("text"))
                if text.strip() != "":
                    self.note_output(text)
                self.emit(
                    TelemetryEvent(
                        category="output",
                        name="agent.output",
                        phase=phase,
                        message=text,
                        session_id=session,
                    )
                )
            elif item_type == "reasoning":
                self.emit(
                    TelemetryEvent(
                        category="reasoning",
                        name="agent.reasoning",
                        phase=phase,
                        message=_string_value(item.get("text")),
                        session_id=session,
                    )
                )
        else:
            self.handle_generic_json(raw)

    handleCodexJSON = handle_codex_json

    def handle_generic_json(self, raw: dict[str, Any]) -> None:
        typ = _string_value(raw.get("type"))
        message = _string_value(raw.get("message"))
        if message == "":
            message = _string_value(raw.get("text"))
        category = "lifecycle"
        if "tool" in typ:
            category = "tool"
        elif "reason" in typ or "thought" in typ:
            category = "reasoning"
        elif "usage" in typ:
            category = "usage"
        phase = _string_value(raw.get("phase"))
        if phase == "":
            phase = "progress"
        event = TelemetryEvent(
            category=category,
            name=typ,
            phase=phase,
            message=message,
            session_id=_string_value(raw.get("session_id")),
            tool_call_id=_string_value(raw.get("tool_call_id")),
            attributes=safe_native_attributes(raw),
        )
        if category == "usage":
            usage = token_usage(raw.get("usage"))
            if usage.total_tokens == 0:
                usage = token_usage(raw)
            event.usage = usage
        self.emit(event)

    handleGenericJSON = handle_generic_json

    def finalize(self, success: bool) -> None:
        self.finish_code_buddy_stream()
        if self.finished():
            return
        level = "error"
        message = "executor exited without terminal result"
        if success:
            level = "warn"
            message = "executor exited without terminal result; deferring to gate verification"
        self.emit(
            TelemetryEvent(
                category="lifecycle",
                name="agent.completed",
                phase="finish",
                level=level,
                message=message,
            )
        )

    Finalize = finalize

    def codebuddy_sop_result_error(self) -> BaseException | None:
        if self.code_buddy_stream is None or not self.failed_value():
            return None
        from .runner import executor_reported_error

        return executor_reported_error(self.result_value(), "")

    CodeBuddySOPResultError = codebuddy_sop_result_error

    def sop_result_error(self) -> BaseException | None:
        if not self.failed_value():
            return None
        from .runner import ErrMaxTurns, executor_reported_error, is_max_turns_budget

        if is_max_turns_budget(self.result_value(), "", None):
            return ErrMaxTurns
        return executor_reported_error(self.result_value(), "")

    SOPResultError = sop_result_error


class ProtocolObserver:
    def __init__(self, ex: Any, sink: Any) -> None:
        self.adapter = new_protocol_adapter(ex, sink)

    def handle(self, event: TelemetryEvent) -> None:
        if self.adapter is not None:
            self.adapter.handle(event)

    Handle = handle

    def visible_output(self) -> str:
        if self.adapter is None:
            return ""
        return self.adapter.visible_output()

    VisibleOutput = visible_output

    def finalize(self, success: bool) -> None:
        if self.adapter is not None:
            self.adapter.finalize(success)

    Finalize = finalize

    def codebuddy_sop_result_error(self) -> BaseException | None:
        if self.adapter is None:
            return None
        return self.adapter.codebuddy_sop_result_error()

    CodeBuddySOPResultError = codebuddy_sop_result_error

    def sop_result_error(self) -> BaseException | None:
        if self.adapter is None:
            return None
        return self.adapter.sop_result_error()

    SOPResultError = sop_result_error

    def open_sop_input(self, command: Any) -> tuple[Any, Any, BaseException | None]:
        from .codebuddy_background_stream import open_sop_input

        return open_sop_input(self, command)

    OpenSOPInput = open_sop_input

    def code_buddy_sop_drain_deadline(self, ctx: Any) -> Any:
        from .codebuddy_background_stream import code_buddy_sop_drain_deadline

        return code_buddy_sop_drain_deadline(self, ctx)

    CodeBuddySOPDrainDeadline = code_buddy_sop_drain_deadline

    def sop_drain_deadline(self, ctx: Any) -> Any:
        from .codebuddy_background_stream import sop_drain_deadline

        return sop_drain_deadline(self, ctx)

    SOPDrainDeadline = sop_drain_deadline


protocolAdapter = ProtocolAdapter


def new_protocol_observer(ex: Any, sink: Any) -> ProtocolObserver:
    return ProtocolObserver(ex, sink)


NewProtocolObserver = new_protocol_observer


def make_protocol_adapter(ex: Any, sink: Any, parser: Any, adapter_id: str) -> ProtocolAdapter:
    return ProtocolAdapter(ex, sink, parser, adapter_id)


makeProtocolAdapter = make_protocol_adapter


def new_protocol_adapter(ex: Any, sink: Any) -> ProtocolAdapter:
    from .provider import provider_for_kind

    return provider_for_kind(getattr(ex, "kind", "")).protocol(ex, sink)


def is_brief_post_gate_closing(out: str, pre_gate: str) -> bool:
    trimmed = out.strip()
    if trimmed == "" or trimmed == pre_gate.strip():
        return True
    return len(trimmed) <= 120 and "\n#" not in trimmed


def is_submit_gate_tool_name(name: str) -> bool:
    name = name.strip()
    if name == "submit_gate_result":
        return True
    for sep in ("__", ":", "/", ".", "_"):
        suffix = sep + "submit_gate_result"
        if name.endswith(suffix):
            prefix = name[: -len(suffix)].rstrip("_:/. ")
            if prefix != "":
                return True
    return False


def usage_metrics(usage: TokenUsage) -> list[MetricPoint]:
    values = [
        ("tokens.input", float(usage.input_tokens), "count"),
        ("tokens.output", float(usage.output_tokens), "count"),
        ("tokens.cache_read", float(usage.cache_read_tokens), "count"),
        ("tokens.cache_write", float(usage.cache_write_tokens), "count"),
        ("tokens.reasoning", float(usage.reasoning_tokens), "count"),
        ("cost", float(usage.cost_usd), "USD"),
    ]
    out: list[MetricPoint] = []
    for name, value, unit in values:
        if value != 0:
            out.append(MetricPoint(name=name, value=value, unit=unit, kind="counter"))
    return out


def observability_spec() -> DomainObservabilitySpec:
    return DomainObservabilitySpec(
        version=ObservabilitySpecVersion,
        categories=[
            "lifecycle",
            "model",
            "reasoning",
            "output",
            "tool",
            "usage",
            "process",
            "verification",
            "artifact",
            "delivery",
            "sandbox",
            "error",
        ],
        phases=["start", "progress", "finish"],
        required_context=["runId", "traceId"],
        metric_conventions={
            "tokens": "count",
            "cost": "USD",
            "duration": "ms",
            "calls": "count",
        },
        adapters=[
            AdapterDescriptor(
                id="anthropic-stream-v1",
                spec_version=ObservabilitySpecVersion,
                executor_kinds=["claude-code", "codebuddy"],
                native_protocols=["stream-json"],
                capabilities=[
                    "session",
                    "model",
                    "reasoning",
                    "output-delta",
                    "tool-lifecycle",
                    "token-usage",
                    "cache-usage",
                    "cost",
                    "duration",
                ],
                raw_event_policy="discard-after-normalization",
            ),
            AdapterDescriptor(
                id="codex-jsonl-v1",
                spec_version=ObservabilitySpecVersion,
                executor_kinds=["codex"],
                native_protocols=["jsonl"],
                capabilities=[
                    "session",
                    "reasoning",
                    "output",
                    "tool-lifecycle",
                    "token-usage",
                    "cache-usage",
                ],
                raw_event_policy="discard-after-normalization",
            ),
            AdapterDescriptor(
                id="agent-cli-stream-v1",
                spec_version=ObservabilitySpecVersion,
                executor_kinds=list(AgentCLIExecutorKinds),
                native_protocols=["stream-json", "jsonl"],
                capabilities=[
                    "session",
                    "reasoning",
                    "output",
                    "tool-lifecycle",
                    "token-usage",
                    "cache-usage",
                ],
                raw_event_policy="discard-after-normalization",
            ),
            AdapterDescriptor(
                id="generic-json-v1",
                spec_version=ObservabilitySpecVersion,
                executor_kinds=["custom"],
                native_protocols=["jsonl", "stream-json"],
                capabilities=["lifecycle", "message", "extensible-metrics"],
                raw_event_policy="sanitized-attributes-only",
            ),
        ],
    )


ObservabilitySpec = observability_spec

__all__ = [
    "PROTOCOL_ANTHROPIC",
    "PROTOCOL_CODEX",
    "PROTOCOL_GENERIC",
    "PROTOCOL_TRANSLATED",
    "DoneSignal",
    "ObservabilitySpec",
    "ProtocolAdapter",
    "ProtocolObserver",
    "is_brief_post_gate_closing",
    "is_submit_gate_tool_name",
    "make_protocol_adapter",
    "new_protocol_adapter",
    "new_protocol_observer",
    "observability_spec",
    "usage_metrics",
]