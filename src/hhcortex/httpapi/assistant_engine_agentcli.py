"""Agent CLI conversation engine invocation."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from typing import Any

from .assistant_engine_acp import new_assistant_acp, new_assistant_interactive_input
from .assistant_engine_cli import (
    CODEX_CONFIG_KEY_RE,
    AssistantCLIInvocation,
    read_assistant_mcp_servers,
)

SUBAGENT_BLOCKED_TOOLS: tuple[str, ...] = (
    "mcp__agentflow_session__submit_assistant_reply",
    "mcp__agentflow_session__workbench_workspace_open",
    "mcp__agentflow_session__workbench_platform_mode",
    "mcp__agentflow_session__workbench_memory_save",
)

_CURSOR = "cursor"
_ANTIGRAVITY = "agy"
_KIMI = "kimi"
_CURSOR_ACP_SESSION_PREFIX = "cursor-acp:"
agentCLISessionsMu = threading.Lock()
_AGENT_CLI_SESSIONS_LOCK = agentCLISessionsMu
cursorACPSessionPrefix = _CURSOR_ACP_SESSION_PREFIX


def _opt(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for key in (name, camel, camel[:1].upper() + camel[1:] if camel else None):
            if key and key in obj:
                return obj[key]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel:
        for key in (camel, camel[:1].upper() + camel[1:]):
            if hasattr(obj, key):
                return getattr(obj, key)
    return default


def _write_file_0600(path: str, data: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _agent_engine_label(kind: str) -> str:
    try:
        from .feature_model import assistant_engine_label

        return assistant_engine_label(kind)
    except Exception:
        return kind


def agent_cli_session_valid(ident: Any) -> bool:
    if not isinstance(ident, str):
        return False
    return ident != "" and ident[0] != "-" and bool(CODEX_CONFIG_KEY_RE.fullmatch(ident))


agentCLISessionValid = agent_cli_session_valid


def agent_cli_sessions_path(root: str) -> str:
    return os.path.join(root, "agent-cli-sessions.json")


agentCLISessionsPath = agent_cli_sessions_path


def _read_sessions_file(path: str) -> dict[str, str]:
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str):
            out[key] = value
    return out


def read_agent_cli_session(root: str, kind: str, session_id: str) -> tuple[str, bool]:
    with _AGENT_CLI_SESSIONS_LOCK:
        sessions = _read_sessions_file(agent_cli_sessions_path(root))
    native = sessions.get(kind + ":" + session_id, "")
    cursor_acp = (
        kind == _CURSOR
        and native != ""
        and sessions.get(_CURSOR_ACP_SESSION_PREFIX + session_id) == native
    )
    return native, cursor_acp


readAgentCLISession = read_agent_cli_session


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


def write_agent_cli_session(
    root: str, kind: str, session_id: str, native: str, cursor_acp: bool
) -> None:
    with _AGENT_CLI_SESSIONS_LOCK:
        sessions = _read_sessions_file(agent_cli_sessions_path(root))
        sessions[kind + ":" + session_id] = native
        if kind == _CURSOR:
            if cursor_acp:
                sessions[_CURSOR_ACP_SESSION_PREFIX + session_id] = native
            else:
                sessions.pop(_CURSOR_ACP_SESSION_PREFIX + session_id, None)
        _write_file_0600(agent_cli_sessions_path(root), _go_json(sessions).encode("utf-8"))


writeAgentCLISession = write_agent_cli_session


def _native_get(holder: Any) -> str:
    if isinstance(holder, list):
        return str(holder[0]) if holder else ""
    if isinstance(holder, dict):
        return str(holder.get("value", holder.get("Value", "")) or "")
    for name in ("value", "Value"):
        value = getattr(holder, name, None)
        if isinstance(value, str):
            return value
    if isinstance(holder, str):
        return holder
    return ""


def _native_set(holder: Any, value: str) -> None:
    if isinstance(holder, list) and holder:
        holder[0] = value
        return
    if isinstance(holder, dict):
        holder["value"] = value
        return
    for name in ("value", "Value"):
        if hasattr(holder, name):
            try:
                setattr(holder, name, value)
                return
            except Exception:
                pass
    setter = getattr(holder, "set", None)
    if callable(setter):
        try:
            setter(value)
        except Exception:
            pass


class nativeStringRef:
    """Mutable native session reference holder."""

    def __init__(self, value: str = "") -> None:
        self.value = value

    def __str__(self) -> str:
        return self.value


def assistant_agent_cli_line(kind: str, line: str, native: Any) -> tuple[str, bool]:
    try:
        event = json.loads(line)
    except Exception:
        return line, False
    if not isinstance(event, dict):
        return line, False
    for key in ("type", "session_id", "result"):
        if key in event and event[key] is not None and not isinstance(event[key], str):
            return line, False
    if "is_error" in event and event["is_error"] is not None and not isinstance(event["is_error"], bool):
        return line, False
    session_id = event.get("session_id")
    session_id = session_id if isinstance(session_id, str) else ""
    if session_id.strip() != "":
        _native_set(native, session_id.strip())
    event_type = event.get("type") if isinstance(event.get("type"), str) else ""
    is_error = bool(event.get("is_error", False))
    if event_type != "result" or not is_error:
        return line, event_type == "result"
    result = event.get("result")
    result = result if isinstance(result, str) else ""
    message = result.strip()
    if message == "":
        message = _agent_engine_label(kind) + " 本轮执行失败"
    from .assistant_codex_subagents import codex_line

    return (
        codex_line(
            {
                "type": "error",
                "error": message,
                "session_id": _native_get(native),
            }
        ),
        True,
    )


assistantAgentCLILine = assistant_agent_cli_line


def _read_all_sync(reader: Any) -> bytes:
    if reader is None:
        return b""
    if isinstance(reader, (bytes, bytearray)):
        return bytes(reader)
    if isinstance(reader, str):
        return reader.encode("utf-8")
    getvalue = getattr(reader, "getvalue", None)
    if callable(getvalue):
        value = getvalue()
        if isinstance(value, str):
            return value.encode("utf-8")
        return bytes(value or b"")
    # Async reader helpers in runtime keep staged bytes in ``_data``.
    data_attr = getattr(reader, "_data", None)
    if isinstance(data_attr, (bytes, bytearray)):
        return bytes(data_attr)
    read = getattr(reader, "read", None)
    if callable(read):
        value = read()
        if hasattr(value, "__await__"):
            try:
                asyncio.get_running_loop()
                loop_running = True
            except RuntimeError:
                loop_running = False
            if loop_running:
                result: dict[str, Any] = {}

                def runner() -> None:
                    try:
                        result["value"] = asyncio.run(value)
                    except Exception as exc:
                        result["error"] = exc

                thread = threading.Thread(target=runner)
                thread.start()
                thread.join()
                if "error" in result:
                    raise result["error"]
                value = result.get("value")
            else:
                value = asyncio.run(value)
        if isinstance(value, str):
            return value.encode("utf-8")
        return bytes(value or b"")
    if hasattr(reader, "__iter__"):
        chunks: list[bytes] = []
        for chunk in reader:
            if isinstance(chunk, str):
                chunks.append(chunk.encode("utf-8"))
            else:
                chunks.append(bytes(chunk))
        return b"".join(chunks)
    raise OSError("unsupported stdin reader")


def prepare_assistant_agent_cli_invocation(kind: str, o: Any) -> AssistantCLIInvocation:
    from hhcortex.runtime.agent_cli import (
        AgentCLIHome,
        AgentCLIMCPOptions,
        write_agent_cli_mcp_config,
    )
    from hhcortex.runtime.agent_cli_cursor_subagents import cursor_subagent_frame
    from hhcortex.runtime.agent_cli_stream import new_agent_cli_translator
    from hhcortex.runtime.core import BIND_AGENT_CLI, RunCredentials
    from hhcortex.runtime.provider_agentcli import (
        agent_cli_command_options,
        stage_agent_cli_conversation_command,
        write_kimi_conversation_agent,
    )

    from .assistant_subagents import SUBAGENT_BLOCKED_TOOLS as BLOCKED_TOOLS

    root = str(_opt(o, "root", "Root", "") or "")
    config = str(_opt(o, "config", "Config", "") or "")
    bin_path = str(_opt(o, "bin", "Bin", "") or "")
    model = str(_opt(o, "model", "Model", "") or "")
    effort = str(_opt(o, "effort", "Effort", "") or "")
    prompt = str(_opt(o, "prompt", "Prompt", "") or "")
    session_id = str(_opt(o, "session_id", "SessionID", "") or "")
    system_prompt = str(_opt(o, "system_prompt", "SystemPrompt", "") or "")
    image_paths = list(_opt(o, "image_paths", "ImagePaths", None) or [])
    image_input = bool(_opt(o, "image_input", "ImageInput", False))
    resume_flag = bool(_opt(o, "resume", "Resume", False))
    workspace = bool(_opt(o, "workspace", "Workspace", False))
    runner_login = bool(_opt(o, "runner_login", "RunnerLogin", False))
    review_only = bool(_opt(o, "review_only", "ReviewOnly", False))
    user = _opt(o, "user", "User", None)

    servers = read_assistant_mcp_servers(config)
    entries: dict[str, Any] = {}
    for server_id, server in servers.items():
        entry: dict[str, Any] = {}
        if isinstance(server, dict):
            for key, value in server.items():
                if key != "tools":
                    entry[key] = value
        url = entry.get("url")
        if isinstance(url, str) and url.strip() != "":
            entry["type"] = "http"
        entries[server_id] = entry
    write_agent_cli_mcp_config(
        kind,
        AgentCLIHome(base=root, rel="home"),
        entries,
        AgentCLIMCPOptions(
            read_only=not workspace,
            subagent_blocked_tools=list(BLOCKED_TOOLS),
        ),
    )
    resume = ""
    cursor_acp = False
    if resume_flag:
        resume, cursor_acp = read_agent_cli_session(root, kind, session_id)
        if not agent_cli_session_valid(resume):
            return AssistantCLIInvocation(resume_missing=True)
    system_file = os.path.join(root, kind + "-system.md")
    _write_file_0600(system_file, system_prompt.encode("utf-8"))
    agent_file = ""
    if kind == _KIMI:
        agent_file = os.path.join(root, "kimi-agent.md")
        write_kimi_conversation_agent(agent_file, system_prompt, False)
    command, input_state = stage_agent_cli_conversation_command(
        root,
        kind,
        agent_cli_command_options(
            binary=bin_path,
            model=model,
            effort=effort,
            resume=resume,
            prompt=prompt,
            system_prompt=system_prompt,
            system_prompt_file=system_file,
            chat=True,
            workspace=workspace,
            agent_file=agent_file,
            runner_login=runner_login,
            image_paths=image_paths,
            image_input=image_input,
            cursor_acp=cursor_acp,
        ),
    )
    command.credential_bindings = [BIND_AGENT_CLI]
    translate = new_agent_cli_translator(kind)
    interactive: Any = None
    acp_prompt = input_state.ACPPrompt
    cursor_acp = acp_prompt is not None
    if cursor_acp:
        try:
            acp = new_assistant_acp(os.path.join(root, "ws"), acp_prompt or "", resume)
        except Exception:
            input_state.close()
            raise
        interactive = acp
        command.stdin = acp
        translate = acp.translate
    elif kind == _ANTIGRAVITY and command.stdin is not None:
        try:
            frame = _read_all_sync(command.stdin)
            interactive = new_assistant_interactive_input()
        except Exception:
            input_state.close()
            raise
        interactive.enqueue(frame)
        command.stdin = interactive.input

    native = nativeStringRef("")

    def translate_line(line: str) -> list[str]:
        if kind == _CURSOR:
            observed = cursor_subagent_frame(line)
            if observed != "":
                return [observed]
        out = list(translate(line) or []) if callable(translate) else []
        for index, translated in enumerate(out):
            new_line, finished = assistant_agent_cli_line(kind, translated, native)
            out[index] = new_line
            if finished and kind == _ANTIGRAVITY and interactive is not None:
                interactive.close_writer()
            if not review_only and agent_cli_session_valid(native.value):
                try:
                    write_agent_cli_session(root, kind, session_id, native.value, cursor_acp)
                except Exception:
                    pass
        return out

    def finish(ok: bool) -> None:
        del ok
        try:
            if not review_only and agent_cli_session_valid(native.value):
                try:
                    write_agent_cli_session(root, kind, session_id, native.value, cursor_acp)
                except Exception:
                    pass
        finally:
            if interactive is not None:
                try:
                    interactive.close()
                except Exception:
                    pass
            try:
                input_state.close()
            except Exception:
                pass

    return AssistantCLIInvocation(
        command=command,
        credentials=RunCredentials(agent_cli={kind: user}),
        session_ref=resume,
        translate=translate_line,
        finish=finish,
    )


prepareAssistantAgentCLIInvocation = prepare_assistant_agent_cli_invocation


class AssistantEngineAgentcliMixin:
    """Agent CLI engine invocation helper mixin attached to AssistantHandlers."""


AssistantEngineAgentCLIMixin = AssistantEngineAgentcliMixin


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "AssistantEngineAgentCLIMixin",
    "AssistantEngineAgentcliMixin",
    "agentCLISessionValid",
    "agentCLISessionsMu",
    "agentCLISessionsPath",
    "agent_cli_session_valid",
    "agent_cli_sessions_path",
    "assistantAgentCLILine",
    "assistant_agent_cli_line",
    "cursorACPSessionPrefix",
    "nativeStringRef",
    "prepareAssistantAgentCLIInvocation",
    "prepare_assistant_agent_cli_invocation",
    "readAgentCLISession",
    "read_agent_cli_session",
    "register_routes",
    "writeAgentCLISession",
    "write_agent_cli_session",
]