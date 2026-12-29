"""Agent CLI ACP conversation transport."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from typing import Any

from .assistant_engine_cli import CODEX_CONFIG_KEY_RE


def _agent_cli_session_valid(ident: Any) -> bool:
    if not isinstance(ident, str):
        return False
    return ident != "" and ident[0] != "-" and bool(CODEX_CONFIG_KEY_RE.fullmatch(ident))

try:
    from hhcortex.runtime.agent_cli_stream import ClaudeStream, CursorRouteFilter
except Exception:
    ClaudeStream = None  # type: ignore[assignment]
    CursorRouteFilter = None  # type: ignore[assignment]

CONVERSATION_TERMINAL_RESULT_DRAIN = 2.5

try:
    from hhcortex.runtime.conversation_process import (
        CONVERSATION_TERMINAL_RESULT_DRAIN as _RUNTIME_TERMINAL_RESULT_DRAIN,
    )

    CONVERSATION_TERMINAL_RESULT_DRAIN = float(_RUNTIME_TERMINAL_RESULT_DRAIN)
except Exception:
    pass


class AssistantACPFinishedError(Exception):
    def __init__(self, message: str = "ACP turn finished") -> None:
        super().__init__(message)


errAssistantACPFinished = AssistantACPFinishedError("ACP turn finished")
AssistantACPFinished = AssistantACPFinishedError


def _go_json(value: Any) -> str:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_json(value: Any) -> tuple[Any, bool]:
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text = value
    else:
        return value, True
    if text.strip() == "":
        return None, False
    try:
        return json.loads(text), True
    except Exception:
        return None, False


def _raw_value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return str(value)


def _stream():
    if ClaudeStream is None:
        raise RuntimeError("hhcortex.runtime.agent_cli_stream is unavailable")
    return ClaudeStream()


def _route_filter():
    if CursorRouteFilter is None:
        raise RuntimeError("hhcortex.runtime.agent_cli_stream is unavailable")
    return CursorRouteFilter()


class assistantInteractiveInput:
    """Stdin kept open for interactive CLI transports.

    A background thread drains queued frames into the write end of the pipe,
    allowing a blocking write to not block stdout processing.
    """

    def __init__(self) -> None:
        read_fd, write_fd = os.pipe()
        self.input = os.fdopen(read_fd, "rb", buffering=0)
        self.writer = os.fdopen(write_fd, "wb", buffering=0)
        self.frames: queue.Queue[bytes] = queue.Queue(maxsize=1)
        self.closed = threading.Event()
        self._close_lock = threading.Lock()
        self._writer_closed = False
        self._thread = threading.Thread(target=self._write_frames, daemon=True)
        self._thread.start()

    @property
    def Input(self) -> Any:
        return self.input

    @property
    def Writer(self) -> Any:
        return self.writer

    def _write_frames(self) -> None:
        try:
            while not self.closed.is_set():
                try:
                    data = self.frames.get(timeout=0.02)
                except queue.Empty:
                    continue
                if self.closed.is_set():
                    return
                try:
                    self.writer.write(data)
                    self.writer.flush()
                except Exception:
                    return
        finally:
            self.close_writer()

    def close_writer(self) -> None:
        with self._close_lock:
            if self._writer_closed:
                return
            self._writer_closed = True
            self.closed.set()
            try:
                self.writer.close()
            except Exception:
                pass

    closeWriter = close_writer

    def close(self) -> None:
        self.close_writer()
        try:
            self.input.close()
        except Exception:
            pass

    Close = close

    def enqueue(self, data: Any) -> None:
        if isinstance(data, str):
            raw = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raw = str(data).encode("utf-8")
        while not self.closed.is_set():
            try:
                self.frames.put(raw, timeout=0.02)
                return
            except queue.Full:
                continue

    def read(self, size: int = -1) -> bytes:
        return self.input.read(size)

    Read = read


def new_assistant_interactive_input() -> assistantInteractiveInput:
    return assistantInteractiveInput()


newAssistantInteractiveInput = new_assistant_interactive_input


class assistantACP(assistantInteractiveInput):
    """ACP JSON-RPC transport over stdin/stdout for conversations."""

    def __init__(self, cwd: str, prompt: str, resume: str = "") -> None:
        super().__init__()
        self.cwd = os.path.abspath(cwd or ".")
        self.prompt = prompt or ""
        self.resume = resume or ""
        self.session = ""
        self.text_parts: list[str] = []
        self.stream = _stream()
        self.routes = _route_filter()
        self.tasks: dict[str, bool] = {}
        self.finished = threading.Event()
        self._finished_event = self.finished
        self.request(
            1,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "HHCortex / 慧核", "version": "1"},
            },
        )

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    @property
    def Finished(self) -> threading.Event:
        return self.finished

    def send(self, frame: dict[str, Any]) -> None:
        frame["jsonrpc"] = "2.0"
        try:
            data = _go_json(frame)
        except Exception:
            return
        self.enqueue(data.encode("utf-8") + b"\n")

    def request(self, ident: int, method: str, params: dict[str, Any]) -> None:
        self.send({"id": ident, "method": method, "params": params})

    def result(self, text: str, failed: bool) -> list[str]:
        self.close_writer()
        out = list(self.stream.result(text, failed))
        self.finished.set()
        return out

    def answer(self, text: str) -> list[str]:
        self.text_parts.append(text)
        return list(self.stream.delta("acp-answer", "text", text))

    async def execute(self, ctx: Any, run: Any) -> tuple[str, Any]:
        state = _ACPExecutionState()
        run_ctx = _ACPExecContext(ctx, state)

        def watcher() -> None:
            while not state.done.is_set():
                if self.finished.wait(0.05):
                    break
            if state.done.is_set():
                return
            deadline = time.monotonic() + CONVERSATION_TERMINAL_RESULT_DRAIN
            while not state.done.is_set() and time.monotonic() < deadline:
                state.done.wait(min(0.05, max(0.0, deadline - time.monotonic())))
            if not state.done.is_set():
                run_ctx.cancel(errAssistantACPFinished)

        thread = threading.Thread(target=watcher, daemon=True)
        thread.start()
        try:
            outcome = run(run_ctx)
            if hasattr(outcome, "__await__"):
                outcome = await outcome
        finally:
            state.done.set()
        if state.cause is errAssistantACPFinished:
            if isinstance(outcome, tuple):
                return outcome[0], None
            return outcome, None
        return outcome

    Execute = execute

    def translate(self, line: str) -> list[str]:
        message, ok = _parse_json(line)
        if not ok or not isinstance(message, dict) or self.stream.finished():
            return []
        has_id = "id" in message
        ident = message.get("id")
        if "method" in message and message.get("method") is not None and not isinstance(message.get("method"), str):
            return []
        method = message.get("method") if isinstance(message.get("method"), str) else ""
        if method != "":
            if has_id:
                if method == "session/request_permission":
                    self.send(
                        {
                            "id": ident,
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
                else:
                    self.send(
                        {
                            "id": ident,
                            "error": {
                                "code": -32601,
                                "message": "Unsupported ACP client request",
                            },
                        }
                    )
                return []
            if method == "session/update" and self.session != "":
                return self.update(message.get("params"))
            return []
        error = message.get("error")
        if isinstance(error, dict):
            data = error.get("data")
            text = ""
            if isinstance(data, dict) and isinstance(data.get("message"), str):
                text = data["message"]
            if text == "" and isinstance(error.get("message"), str):
                text = error["message"]
            if text == "":
                text = "ACP 请求失败"
            lower = text.lower()
            missing = "unknown session" in lower or (
                "session" in lower and ("not found" in lower or "does not exist" in lower)
            )
            code = error.get("code", 0)
            if self._is_raw_numeric_id(ident, 2) and self.resume != "" and (code == -32002 or missing):
                text = "No conversation found with session ID: " + self.resume
            return self.result(text, True)
        if self._is_raw_numeric_id(ident, 1):
            result_obj, parsed = _parse_json(message.get("result"))
            if not parsed or not isinstance(result_obj, dict):
                return self.result("CLI 返回了不支持的 ACP 协议版本", True)
            protocol = result_obj.get("protocolVersion", 0)
            if protocol != 1:
                return self.result("CLI 返回了不支持的 ACP 协议版本", True)
            caps = result_obj.get("agentCapabilities")
            load_session = bool(caps.get("loadSession")) if isinstance(caps, dict) else False
            params: dict[str, Any] = {"cwd": self.cwd, "mcpServers": []}
            if self.resume == "":
                self.request(2, "session/new", params)
            else:
                if not load_session:
                    return self.result("此 CLI 版本不支持通过 ACP 继续会话", True)
                params["sessionId"] = self.resume
                self.request(2, "session/load", params)
            return []
        if self._is_raw_numeric_id(ident, 2):
            result_obj, parsed = _parse_json(message.get("result"))
            if not parsed or not isinstance(result_obj, dict):
                return self.result("ACP 返回了无效的会话信息", True)
            session_id = result_obj.get("sessionId")
            session_id = session_id if isinstance(session_id, str) else ""
            models = result_obj.get("models")
            model_id = ""
            if isinstance(models, dict):
                raw_model = models.get("currentModelId")
                if isinstance(raw_model, str):
                    model_id = raw_model
            self.session = session_id
            if self.session == "":
                self.session = self.resume
            if not _agent_cli_session_valid(self.session):
                return self.result("ACP 返回了无效的会话编号", True)
            self.request(
                3,
                "session/prompt",
                {
                    "sessionId": self.session,
                    "prompt": [{"type": "text", "text": self.prompt}],
                },
            )
            return list(self.stream.init(self.session, model_id))
        if self._is_raw_numeric_id(ident, 3):
            result_obj, parsed = _parse_json(message.get("result"))
            if not parsed or not isinstance(result_obj, dict):
                return self.result("ACP 会话未完成：", True)
            stop_reason = result_obj.get("stopReason")
            stop_reason = stop_reason if isinstance(stop_reason, str) else ""
            if stop_reason != "end_turn":
                return self.result("ACP 会话未完成：" + stop_reason, True)
            out = self.answer(self.routes.finish())
            return out + self.result(self.text, False)
        return []

    Translate = translate

    @staticmethod
    def _is_raw_numeric_id(value: Any, expected: int) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value == expected

    def update(self, data: Any) -> list[str]:
        notice, ok = _parse_json(data)
        if not ok or not isinstance(notice, dict):
            return []
        session_id = notice.get("sessionId")
        if not isinstance(session_id, str) or session_id != self.session:
            return []
        update = notice.get("update")
        if not isinstance(update, dict):
            return []
        kind = update.get("sessionUpdate")
        if not isinstance(kind, str):
            kind = ""
        content = update.get("content")
        content_dict = content if isinstance(content, dict) else {}
        if kind == "agent_message_chunk":
            if content_dict.get("type") == "text":
                chunk = content_dict.get("text")
                return self.answer(self.routes.feed(chunk if isinstance(chunk, str) else ""))
            return []
        if kind == "agent_thought_chunk":
            chunk = content_dict.get("text")
            return list(
                self.stream.delta("acp-thinking", "thinking", chunk if isinstance(chunk, str) else "")
            )
        if kind == "tool_call":
            title = update.get("title")
            title = title if isinstance(title, str) else ""
            raw_input = update.get("rawInput")
            parsed_input, input_ok = _parse_json(raw_input)
            input_map: dict[str, Any] | None = (
                parsed_input if input_ok and isinstance(parsed_input, dict) else None
            )
            tool_call_id = update.get("toolCallId")
            tool_call_id = tool_call_id if isinstance(tool_call_id, str) else ""
            native_name = ""
            if input_map is not None:
                value = input_map.get("_toolName")
                if isinstance(value, str):
                    native_name = value
            if title.startswith("Task: "):
                description = title[len("Task: ") :]
                is_task = True
            else:
                description = title
                is_task = False
            if is_task or native_name.lower() == "task":
                name = "Task"
                if input_map is None:
                    input_map = {}
                if input_map.get("description") is None:
                    input_map["description"] = description
                if input_map.get("subagent_type") is None:
                    input_map["subagent_type"] = input_map.get("subagentType")
                self.tasks[tool_call_id] = True
                return list(self.stream.tool_use(tool_call_id, name, input_map))
            tool_input = parsed_input if input_ok else raw_input
            return list(self.stream.tool_use(tool_call_id, title, tool_input))
        if kind == "tool_call_update":
            status = update.get("status")
            if status in ("completed", "failed"):
                tool_call_id = update.get("toolCallId")
                tool_call_id = tool_call_id if isinstance(tool_call_id, str) else ""
                raw_output = update.get("rawOutput")
                failed = status == "failed"
                if self.tasks.get(tool_call_id):
                    self.tasks.pop(tool_call_id, None)
                    parsed_output, output_ok = _parse_json(raw_output)
                    if (
                        output_ok
                        and isinstance(parsed_output, dict)
                        and (
                            parsed_output.get("error") is not None
                            or parsed_output.get("rejected") is not None
                        )
                    ):
                        failed = True
                return list(
                    self.stream.tool_result(tool_call_id, failed, _raw_value_text(raw_output))
                )
            return []
        return []

    Update = update


def new_assistant_acp(cwd: str, prompt: str, resume: str = "") -> assistantACP:
    return assistantACP(cwd, prompt, resume)


newAssistantACP = new_assistant_acp


class _ACPExecutionState:
    def __init__(self) -> None:
        self.cause: Any = None
        self.done = threading.Event()
        self.lock = threading.Lock()


class _ACPExecContext:
    """Context proxy exposing cancellation cause used by assistantACP.execute."""

    def __init__(self, base: Any, state: _ACPExecutionState) -> None:
        self._base = base
        self._state = state
        self._cancelled = threading.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def cancel(self, cause: Any = None) -> None:
        with self._state.lock:
            if cause is not None:
                self._state.cause = cause
        self._cancelled.set()
        base_cancel = getattr(self._base, "cancel", None)
        if callable(base_cancel):
            try:
                base_cancel(cause)
            except TypeError:
                try:
                    base_cancel()
                except Exception:
                    pass
            except Exception:
                pass

    Cancel = cancel

    @property
    def cause(self) -> Any:
        return self._state.cause

    @property
    def Cause(self) -> Any:
        return self._state.cause

    def _base_cancelled(self) -> bool:
        base = self._base
        if base is None:
            return False
        if isinstance(base, dict):
            for key in ("cancelled", "canceled", "is_cancelled"):
                val = base.get(key)
                try:
                    if callable(val) and val():
                        return True
                    if not callable(val) and val:
                        return True
                except Exception:
                    pass
            return False
        for name in ("cancelled", "canceled", "is_cancelled", "is_canceled"):
            val = getattr(base, name, None)
            try:
                if callable(val) and val():
                    return True
                if not callable(val) and val:
                    return True
            except Exception:
                pass
        done_fn = getattr(base, "done", None)
        if callable(done_fn) and done_fn is not self.done:
            try:
                return bool(done_fn())
            except Exception:
                return False
        return False

    def cancelled(self) -> bool:
        return self._cancelled.is_set() or self._base_cancelled()

    def done(self) -> bool:
        return self.cancelled()

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while not self._cancelled.is_set():
            if self._base_cancelled():
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            self._cancelled.wait(0.01)
        return True


class AssistantEngineAcpMixin:
    """ACP engine helper mixin attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


assistantInteractiveInputClass = assistantInteractiveInput
assistantACPClass = assistantACP

__all__ = [
    "CONVERSATION_TERMINAL_RESULT_DRAIN",
    "AssistantACPFinished",
    "AssistantACPFinishedError",
    "AssistantEngineAcpMixin",
    "assistantACP",
    "assistantACPClass",
    "assistantInteractiveInput",
    "assistantInteractiveInputClass",
    "errAssistantACPFinished",
    "newAssistantACP",
    "newAssistantInteractiveInput",
    "new_assistant_acp",
    "new_assistant_interactive_input",
    "register_routes",
]