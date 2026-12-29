"""Executor runner orchestration for one agent invocation."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import inspect
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ExecutorDefinition,
    TelemetryEvent,
    ToolObservation,
)

from .. import managedcli
from .browser import browser_wanted_for_executor, ensure_sandbox_browser
from .core import InvocationOptions, sandbox_driver
from .gate_mcp import write_mock_gate_result
from .hooks import hook_execution_environment, start_hook_observation
from .managed_cli import pin_native_executor_cli, with_bwrap_managed_cli
from .managed_files import to_slash, write_managed_file
from .materialize import materialize_invocation_for_driver
from .mcp_provision import provision_mcp_assets
from .provider import (
    MAX_ARGV_PROMPT_BYTES,
    drop_arg_with_value,
    has_arg,
    provider_for_kind,
    provider_invocation,
)
from .provider_codex import with_codex_isolation_env
from .sandbox_manager import (
    sandbox_git_ceiling,
    sandbox_isolation_env,
    with_command_environment,
)

DEFAULT_SOP_NODE_STALL_TIMEOUT = 30 * 60.0
defaultSOPNodeStallTimeout = DEFAULT_SOP_NODE_STALL_TIMEOUT
MAX_EXECUTOR_OUTPUT_BYTES = 32 << 10
maxExecutorOutputBytes = MAX_EXECUTOR_OUTPUT_BYTES
_DURATION_UNITS = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}
_DURATION_TOKEN = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")


def _parse_go_duration(raw: str) -> float | None:
    value = raw or ""
    if value == "":
        return None
    sign = 1.0
    if value[0] in "+-":
        if value[0] == "-":
            sign = -1.0
        value = value[1:]
    if value == "0":
        return 0.0
    if value == "":
        return None
    total = 0.0
    index = 0
    for match in _DURATION_TOKEN.finditer(value):
        if match.start() != index:
            return None
        try:
            total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        except ValueError:
            return None
        index = match.end()
    if index != len(value):
        return None
    return sign * total


def format_go_duration(seconds: float) -> str:
    if seconds == 0:
        return "0s"
    negative = seconds < 0
    remaining = abs(seconds)
    total_ns = round(remaining * 1e9)
    if total_ns == 0:
        text = "0s"
    elif total_ns >= 1_000_000_000:
        secs, ns = divmod(total_ns, 1_000_000_000)
        hours, secs = divmod(secs, 3600)
        minutes, secs = divmod(secs, 60)
        frac = ""
        if ns:
            frac = "." + f"{ns:09d}".rstrip("0")
        parts: list[str] = []
        if hours:
            parts.append(f"{hours}h")
            parts.append(f"{minutes}m")
        elif minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{secs}{frac}s")
        text = "".join(parts)
    elif total_ns >= 1_000_000:
        value = total_ns / 1_000_000
        text = _format_unit(value) + "ms"
    elif total_ns >= 1_000:
        value = total_ns / 1_000
        text = _format_unit(value) + "µs"
    else:
        text = f"{total_ns}ns"
    return "-" + text if negative and text != "0s" else text


def formatGoDuration(seconds: float) -> str:
    return format_go_duration(seconds)


def _format_unit(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text != "" else "0"


def sop_node_stall_timeout() -> float:
    raw = (os.environ.get("AGENTFLOW_SOP_NODE_STALL_TIMEOUT") or "").strip()
    if raw == "":
        return DEFAULT_SOP_NODE_STALL_TIMEOUT
    if raw == "0":
        return 0.0
    parsed = _parse_go_duration(raw)
    if parsed is not None and parsed >= 0:
        return parsed
    return DEFAULT_SOP_NODE_STALL_TIMEOUT


SOPNodeStallTimeout = sop_node_stall_timeout


class MaxTurnsError(RuntimeError):
    pass


ErrMaxTurns = MaxTurnsError("executor reached max turns")
errMaxTurns = ErrMaxTurns


def is_max_turns_budget(adapter_result: Any, raw: Any, process_err: Any) -> bool:
    if process_err is not None:
        return False
    blob = (str(adapter_result or "") + "\n" + str(raw or "")).lower()
    return (
        "max turns" in blob
        or "max-turns" in blob
        or "maximum turns" in blob
    )


IsMaxTurnsBudget = is_max_turns_budget


def executor_reported_error(adapter_result: Any, raw: Any) -> BaseException:
    adapter_text = str(adapter_result or "")
    raw_text = str(raw or "")
    blob = adapter_text + "\n" + raw_text
    lower = blob.lower()
    if "401" in lower and "unauthorized" in lower:
        return RuntimeError("executor reported an error: 401 Unauthorized")
    msg = adapter_text.strip()
    if msg == "":
        return RuntimeError("executor reported an error")
    newline = msg.find("\n")
    if newline >= 0:
        msg = msg[:newline]
    encoded = msg.encode("utf-8")
    if len(encoded) > 240:
        msg = encoded[:240].decode("utf-8", errors="replace")
    return RuntimeError("executor reported an error: " + msg)


ExecutorReportedError = executor_reported_error


def clip_on_rune_boundary(s: str, n: int) -> str:
    raw = s.encode("utf-8")
    if len(raw) <= n:
        return s
    end = n
    count = 0
    while count < 3 and end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
        count += 1
    if end <= 0 or (raw[end] & 0xC0) == 0x80:
        end = n
    return raw[:end].decode("utf-8", errors="surrogateescape")


ClipOnRuneBoundary = clip_on_rune_boundary


def clip_executor_output(s: str) -> str:
    s = str(s or "").strip()
    if len(s.encode("utf-8")) <= MAX_EXECUTOR_OUTPUT_BYTES:
        return s
    return (
        clip_on_rune_boundary(s, MAX_EXECUTOR_OUTPUT_BYTES)
        + f"\n… [output truncated, {len(s.encode('utf-8'))} bytes]"
    )


ClipExecutorOutput = clip_executor_output


def _normalized_key(name: str) -> str:
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def _lookup(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        wanted = {_normalized_key(name) for name in names}
        for key, value in obj.items():
            if _normalized_key(str(key)) in wanted:
                return value
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    wanted = {_normalized_key(name) for name in names}
    for key, value in getattr(obj, "__dict__", {}).items():
        if _normalized_key(key) in wanted:
            return value
    return default


def _set_field(obj: Any, value: Any, *names: str) -> None:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                obj[name] = value
                return
        wanted = {_normalized_key(name) for name in names}
        for key in list(obj.keys()):
            if _normalized_key(str(key)) in wanted:
                obj[key] = value
                return
        obj[names[0]] = value
        return
    for name in names:
        if hasattr(obj, name):
            setattr(obj, name, value)
            return
    setattr(obj, names[0], value)


def _dataclass_from_mapping(cls: type, value: Any) -> Any:
    if value is None:
        return cls()
    if isinstance(value, cls):
        return value
    if not isinstance(value, dict):
        return value
    kwargs: dict[str, Any] = {}
    for field in dataclasses.fields(cls):
        found = _lookup(value, field.name)
        if found is not None:
            kwargs[field.name] = found
    return cls(**kwargs)


def _normalize_executor(value: Any) -> Any:
    if value is None:
        return ExecutorDefinition()
    if isinstance(value, ExecutorDefinition):
        return value
    if isinstance(value, dict):
        return _dataclass_from_mapping(ExecutorDefinition, value)
    return value


def _normalize_agent(value: Any) -> Any:
    if value is None:
        return AgentDefinition()
    if isinstance(value, AgentDefinition):
        return value
    if isinstance(value, dict):
        return _dataclass_from_mapping(AgentDefinition, value)
    return value


def _normalize_assets(value: Any) -> Any:
    if value is None:
        return AgentAssetBundle()
    if isinstance(value, AgentAssetBundle):
        return value
    if isinstance(value, dict):
        from_wire = getattr(AgentAssetBundle, "from_wire", None)
        if callable(from_wire):
            return from_wire(value)
        return _dataclass_from_mapping(AgentAssetBundle, value)
    return value


def _normalize_options(value: Any) -> Any:
    if value is None:
        return InvocationOptions()
    if isinstance(value, InvocationOptions):
        return value
    if isinstance(value, dict):
        return _dataclass_from_mapping(InvocationOptions, value)
    return value


def _copy_options(options: Any) -> Any:
    if isinstance(options, dict):
        return dict(options)
    try:
        return copy.copy(options)
    except Exception:
        return options


class RemoteInvocation:
    def __init__(
        self,
        invocation_id: str = "",
        executor: Any = None,
        agent: Any = None,
        assets: Any = None,
        prompt: str = "",
        options: Any = None,
        driver: str = "",
        **kwargs: Any,
    ) -> None:
        if kwargs:
            if "InvocationID" in kwargs:
                invocation_id = kwargs.pop("InvocationID")
            if "Executor" in kwargs:
                executor = kwargs.pop("Executor")
            if "Agent" in kwargs:
                agent = kwargs.pop("Agent")
            if "Assets" in kwargs:
                assets = kwargs.pop("Assets")
            if "Prompt" in kwargs:
                prompt = kwargs.pop("Prompt")
            if "Options" in kwargs:
                options = kwargs.pop("Options")
            if "Driver" in kwargs:
                driver = kwargs.pop("Driver")
            for key, value in kwargs.items():
                normalized = _normalized_key(key)
                if normalized == "invocationid":
                    invocation_id = value
                elif normalized == "executor":
                    executor = value
                elif normalized == "agent":
                    agent = value
                elif normalized == "assets":
                    assets = value
                elif normalized == "prompt":
                    prompt = value
                elif normalized == "options":
                    options = value
                elif normalized == "driver":
                    driver = value
        self.invocation_id = invocation_id or ""
        self.executor = executor
        self.agent = agent
        self.assets = assets
        self.prompt = prompt or ""
        self.options = options
        self.driver = driver or ""

    @property
    def InvocationID(self) -> str:
        return self.invocation_id

    @property
    def Executor(self) -> Any:
        return self.executor

    @property
    def Agent(self) -> Any:
        return self.agent

    @property
    def Assets(self) -> Any:
        return self.assets

    @property
    def Prompt(self) -> str:
        return self.prompt

    @property
    def Options(self) -> Any:
        return self.options

    @property
    def Driver(self) -> str:
        return self.driver


@dataclass
class PreparedRemote:
    builtin: bool = False
    builtin_result: str = ""
    command: Any = None

    @property
    def Builtin(self) -> bool:
        return self.builtin

    @property
    def BuiltinResult(self) -> str:
        return self.builtin_result

    @property
    def Command(self) -> Any:
        return self.command


def _sandbox_workspace(sb: Any) -> str:
    value = getattr(sb, "workspace", None)
    if value is None:
        value = getattr(sb, "Workspace", None)
    if callable(value):
        try:
            value = value()
        except Exception:
            return ""
    if value is None:
        return ""
    return str(value)


def _workspace(sb: Any) -> str:
    return _sandbox_workspace(sb)


def _ctx_is_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, BaseException):
        return True
    try:
        if bool(getattr(ctx, "cancelled", False)):
            return True
    except Exception:
        return True
    for name in ("is_set", "IsSet", "done", "Done"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                value = attr()
            except Exception:
                return True
            if isinstance(value, BaseException):
                return True
            if isinstance(value, bool) and value:
                return True
        elif isinstance(attr, bool) and attr:
            return True
    for name in ("err", "Err", "error"):
        if name == "error":
            continue
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                value = attr()
            except Exception:
                return True
            if value is not None:
                return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            value = check()
        except Exception:
            return True
        if isinstance(value, BaseException):
            return True
        if value:
            return True
    return False


class _RunContext:
    def __init__(self, parent: Any) -> None:
        self.parent = parent
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled or _ctx_is_cancelled(self.parent)

    def cancel(self) -> None:
        self._cancelled = True

    def check(self) -> bool | None:
        return True if self.cancelled else None

    def err(self) -> BaseException | None:
        return RuntimeError("context canceled") if self.cancelled else None

    Err = err

    def done(self) -> bool:
        return self.cancelled

    Done = done

    def is_set(self) -> bool:
        return self.cancelled

    async def wait(self) -> None:
        while not self.cancelled:
            await asyncio.sleep(0.01)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _adapter_completed(adapter: Any) -> Any:
    method = getattr(adapter, "completed", None)
    if callable(method):
        return method()
    method = getattr(adapter, "Completed", None)
    if callable(method):
        return method()
    return None


def _adapter_finished(adapter: Any) -> bool:
    method = getattr(adapter, "finished", None)
    if callable(method):
        return bool(method())
    method = getattr(adapter, "Finished", None)
    if callable(method):
        return bool(method())
    return False


def _adapter_failed(adapter: Any) -> bool:
    method = getattr(adapter, "failed_value", None)
    if callable(method):
        return bool(method())
    method = getattr(adapter, "Failed", None)
    if callable(method):
        return bool(method())
    return False


def _adapter_result(adapter: Any) -> str:
    method = getattr(adapter, "result_value", None)
    if callable(method):
        return str(method() or "")
    method = getattr(adapter, "Result", None)
    if callable(method):
        return str(method() or "")
    return ""


def _adapter_visible_output(adapter: Any) -> str:
    method = getattr(adapter, "visible_output", None)
    if callable(method):
        return str(method() or "")
    method = getattr(adapter, "VisibleOutput", None)
    if callable(method):
        return str(method() or "")
    return ""


def _adapter_finish_code_buddy_stream(adapter: Any) -> None:
    method = getattr(adapter, "finish_code_buddy_stream", None)
    if not callable(method):
        method = getattr(adapter, "finishCodeBuddyStream", None)
    if callable(method):
        method()


def _adapter_handle(adapter: Any, event: Any) -> None:
    method = getattr(adapter, "handle", None)
    if not callable(method):
        method = getattr(adapter, "Handle", None)
    if callable(method):
        method(event)


def _adapter_emit(adapter: Any, event: TelemetryEvent, sink: Any) -> None:
    method = getattr(adapter, "emit", None)
    if callable(method):
        method(event)
        return
    method = getattr(adapter, "emit_event", None)
    if callable(method):
        method(event)
        return
    if callable(sink):
        sink(event)


class _AdapterObserver:
    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter


def _open_sop_input(adapter: Any, command: Any) -> tuple[Any, Any, BaseException | None]:
    opener = None
    for name in ("open_sop_input", "OpenSOPInput"):
        candidate = getattr(adapter, name, None)
        if callable(candidate):
            opener = candidate
            break
    if opener is None:
        from .codebuddy_background_stream import open_sop_input

        result = open_sop_input(_AdapterObserver(adapter), command)
    else:
        result = opener(command)
    if result is None:
        return command, (lambda: None), None
    if isinstance(result, tuple):
        if len(result) >= 3:
            return result[0], result[1], result[2]
        if len(result) == 2:
            return result[0], result[1], None
        if len(result) == 1:
            return result[0], (lambda: None), None
    return result, (lambda: None), None


async def _sandbox_exec(
    sb: Any,
    ctx: Any,
    command: Any,
    handle_event: Any,
) -> tuple[str, BaseException | None]:
    method = getattr(sb, "exec", None)
    if not callable(method):
        method = getattr(sb, "Exec", None)
    if not callable(method):
        return "", RuntimeError("sandbox does not support exec")
    try:
        result = method(ctx, command, handle_event)
    except Exception as exc:
        return "", exc
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, tuple):
        raw = result[0] if len(result) >= 1 else ""
        err = result[1] if len(result) >= 2 else None
        if raw is None:
            raw = ""
        return str(raw), err
    if result is None:
        return "", None
    return str(result), None


def _go_dirname(path: str) -> str:
    directory = os.path.dirname(path)
    return directory if directory != "" else "."


def mock_should_submit_gate(workspace: str, agent: Any, options: Any) -> bool:
    gate_result_path = str(
        _lookup(options, "gate_result_path", "GateResultPath", default="") or ""
    ).strip()
    if gate_result_path == "":
        return False
    agent_prompt = str(_lookup(agent, "prompt", "Prompt", default="") or "")
    resume_session_id = str(
        _lookup(options, "resume_session_id", "ResumeSessionID", default="") or ""
    )
    if "[[mock:session=lost]]" in agent_prompt:
        marker = os.path.join(workspace, ".agentflow-mock-lost-session")
        try:
            os.stat(marker)
        except OSError:
            try:
                os.makedirs(os.path.dirname(marker) or ".", mode=0o700, exist_ok=True)
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    os.write(fd, b"1")
                finally:
                    os.close(fd)
            except OSError:
                pass
            return False
        return resume_session_id.strip() == ""
    agent_id = str(_lookup(agent, "id", "ID", default="") or "")
    return agent_id != "submit-gate-agent" or resume_session_id.strip() != ""


MockShouldSubmitGate = mock_should_submit_gate


def write_task_prompt_file(workspace: str, runtime_rel: str, prompt: str) -> str:
    joined = os.path.join(runtime_rel or "", "task-prompt.md")
    rel = to_slash(os.path.normpath(joined))
    path = os.path.join(workspace, *rel.split("/"))
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    write_managed_file(workspace, path, str(prompt or "").encode("utf-8"), 0o600)
    return rel


WriteTaskPromptFile = write_task_prompt_file


def append_task_prompt_to_system_file(workspace: str, agent_rel: str, prompt: str) -> None:
    path = os.path.join(workspace, (agent_rel or "").replace("/", os.sep), "agent-system.md")
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        data = ("\n\n# 本次节点任务书\n\n" + str(prompt or "") + "\n").encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                break
            view = view[written:]
    finally:
        os.close(fd)


AppendTaskPromptToSystemFile = append_task_prompt_to_system_file


class ExecutorRunner:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def run(
        self,
        ctx: Any,
        sb: Any,
        invocation_id: str,
        ex: Any,
        agent: Any,
        assets: Any,
        prompt: str,
        options: Any,
        sink: Any = None,
    ) -> tuple[str, BaseException | None]:
        options = _copy_options(_normalize_options(options))
        if bool(_lookup(options, "disable_browser", "DisableBrowser", default=False)):
            _set_field(options, None, "browser_mcp", "BrowserMCP")
        ex = _normalize_executor(ex)
        agent = _normalize_agent(agent)
        assets = _normalize_assets(assets)
        prompt = str(prompt or "")
        provider = provider_for_kind(str(_lookup(ex, "kind", "Kind", default="") or ""))
        workspace = _sandbox_workspace(sb)
        try:
            await _maybe_await(provision_mcp_assets(ctx, sb, workspace, assets, sink))
        except Exception as exc:
            return "", exc
        driver = sandbox_driver(sb)
        run_id = str(_lookup(options, "run_id", "RunID", default="") or "")
        try:
            binary, cli_lease = await _maybe_await(
                pin_native_executor_cli(ctx, driver, run_id, ex)
            )
        except Exception as exc:
            return "", exc
        if binary == "":
            binary = ""
        if binary != "":
            ex = copy.copy(ex)
            _set_field(ex, binary, "binary", "Binary")
        try:
            if (
                not bool(_lookup(options, "disable_browser", "DisableBrowser", default=False))
                and _lookup(options, "browser_mcp", "BrowserMCP", default=None) is None
                and browser_wanted_for_executor(str(_lookup(ex, "kind", "Kind", default="") or ""))
            ):
                browser = await _maybe_await(
                    ensure_sandbox_browser(ctx, sb, workspace, run_id, sink)
                )
                _set_field(options, browser, "browser_mcp", "BrowserMCP")
            try:
                compiled = await _maybe_await(
                    materialize_invocation_for_driver(
                        workspace, invocation_id, ex, agent, assets, options, driver
                    )
                )
            except Exception as exc:
                return "", exc
            result, handled, builtin_err = await _maybe_await(
                provider.run_builtin(ctx, agent, prompt, sink)
            )
            if handled:
                resume_id = str(
                    _lookup(options, "resume_session_id", "ResumeSessionID", default="") or ""
                ).strip()
                agent_prompt = str(_lookup(agent, "prompt", "Prompt", default="") or "")
                if resume_id != "" and "[[mock:session=lost]]" in agent_prompt:
                    return (
                        '{"type":"error","error":"No conversation found with session ID: '
                        + resume_id
                        + '"}',
                        None,
                    )
                if builtin_err is None and mock_should_submit_gate(workspace, agent, options):
                    try:
                        write_mock_gate_result(
                            workspace,
                            str(
                                _lookup(options, "gate_result_path", "GateResultPath", default="")
                                or ""
                            ),
                            agent,
                        )
                    except Exception as exc:
                        return result, exc
                    if sink is not None:
                        session_id = resume_id
                        if session_id == "":
                            session_id = "mock-" + str(_lookup(agent, "id", "ID", default="") or "")
                        sink(
                            TelemetryEvent(
                                category="tool",
                                name="tool.call",
                                phase="finish",
                                message="submit_gate_result 完成",
                                session_id=session_id,
                                tool=ToolObservation(
                                    name="submit_gate_result",
                                    operation="tool.result",
                                    success=True,
                                ),
                            )
                        )
                return result, builtin_err
            try:
                prompt_rel = write_task_prompt_file(
                    workspace,
                    str(_lookup(compiled, "runtime_root", "RuntimeRoot", default="") or ""),
                    prompt,
                )
            except Exception as exc:
                return "", exc
            if len(prompt.encode("utf-8")) > MAX_ARGV_PROMPT_BYTES:
                try:
                    append_task_prompt_to_system_file(
                        workspace,
                        str(_lookup(compiled, "agent_root", "AgentRoot", default="") or ""),
                        prompt,
                    )
                except Exception as exc:
                    return "", exc
            try:
                command = await _maybe_await(
                    provider.prepare(
                        provider_invocation(
                            executor=ex,
                            compiled=compiled,
                            prompt=prompt,
                            prompt_file=prompt_rel,
                            driver=driver,
                            options=options,
                            sop=True,
                        )
                    )
                )
            except Exception as exc:
                return "", exc
            command = copy.copy(command)
            command = with_bwrap_managed_cli(command, driver)
            if cli_lease is not None:
                try:
                    update_env = managedcli.auto_update_environment(command.provider) or {}
                except Exception:
                    update_env = {}
                command = with_command_environment(command, update_env)
            if str(getattr(command, "provider", "") or "").lower() == "codex":
                overlay = dict(sandbox_isolation_env(sb) or {})
                if driver in ("local", "bwrap", "seatbelt"):
                    ceiling = _go_dirname(workspace)
                    git_ceiling = sandbox_git_ceiling(sb)
                    if git_ceiling != "":
                        ceiling = git_ceiling
                    overlay["GIT_CEILING_DIRECTORIES"] = ceiling
                command.argv = with_codex_isolation_env(list(command.argv or []), overlay)
            hook_output = str(_lookup(compiled, "hook_output", "HookOutput", default="") or "")
            if hook_output != "":
                command.hook_output = hook_output
            repositories = _lookup(options, "repositories", "Repositories", default=[]) or []
            command = with_command_environment(
                command, hook_execution_environment(list(repositories))
            )
            command.own_process_group = True
            adapter = await _maybe_await(
                provider.protocol(ex, sink)
            )
            command, close_input, open_err = _open_sop_input(adapter, command)
            if open_err is not None:
                return "", open_err
            exec_ctx = _RunContext(ctx)
            stop_observation: Any = None
            stop_hook: Any = None
            drain_task: asyncio.Task[Any] | None = None
            stall_task: asyncio.Task[Any] | None = None
            stopped_after_drain = False
            stalled_out = False
            last_activity = [time.monotonic()]

            def cancel_exec() -> None:
                exec_ctx.cancel()

            async def drain_waiter(terminal: Any) -> None:
                nonlocal stopped_after_drain
                from .process import wait_for_process_terminal_drain

                stopped = await wait_for_process_terminal_drain(exec_ctx, terminal, None)
                if stopped:
                    stopped_after_drain = True
                    cancel_exec()

            async def stall_monitor(timeout: float) -> None:
                nonlocal stalled_out
                interval = min(timeout / 4.0, 30.0)
                interval = max(interval, 0.05)
                while True:
                    if exec_ctx.cancelled:
                        return
                    await asyncio.sleep(interval)
                    if exec_ctx.cancelled:
                        return
                    if time.monotonic() - last_activity[0] >= timeout:
                        stalled_out = True
                        cancel_exec()
                        return

            def handle_event(event: Any) -> None:
                last_activity[0] = time.monotonic()
                _adapter_handle(adapter, event)

            try:
                try:
                    stop_observation = await _maybe_await(
                        provider.start_observation(exec_ctx, compiled, sink)
                    )
                except Exception:
                    stop_observation = None
                try:
                    stop_hook = await _maybe_await(
                        start_hook_observation(exec_ctx, compiled, sink)
                    )
                except Exception:
                    stop_hook = None
                terminal = _adapter_completed(adapter)
                drain_task = asyncio.create_task(drain_waiter(terminal))
                stall_timeout = sop_node_stall_timeout()
                if stall_timeout > 0:
                    stall_task = asyncio.create_task(stall_monitor(stall_timeout))
                raw = ""
                err: BaseException | None = None
                try:
                    raw, err = await _sandbox_exec(sb, exec_ctx, command, handle_event)
                except asyncio.CancelledError:
                    try:
                        _adapter_finish_code_buddy_stream(adapter)
                    except Exception:
                        pass
                    raise
                except Exception as exc:
                    raw = ""
                    err = exc
                try:
                    _adapter_finish_code_buddy_stream(adapter)
                except Exception:
                    pass
                outer_cancelled = _ctx_is_cancelled(ctx)
                if stalled_out and not outer_cancelled:
                    return (
                        clip_executor_output(_adapter_visible_output(adapter).strip()),
                        RuntimeError(
                            f"executor produced no output for {format_go_duration(stall_timeout)} (stall timeout)"
                        ),
                    )
                if stopped_after_drain and not outer_cancelled:
                    err = None
                output = _adapter_visible_output(adapter).strip()
                if _adapter_failed(adapter):
                    adapter_result = _adapter_result(adapter)
                    if is_max_turns_budget(adapter_result, "", None) or is_max_turns_budget(
                        "", raw, err
                    ):
                        _adapter_emit(
                            adapter,
                            TelemetryEvent(
                                category="lifecycle",
                                name="agent.completed",
                                phase="finish",
                                level="warn",
                                message="executor reached max turns; waiting for human retry decision",
                            ),
                            sink,
                        )
                        if output == "":
                            output = raw.strip()
                        return clip_executor_output(output), ErrMaxTurns
                    if output == "":
                        output = raw
                    if err is None:
                        err = executor_reported_error(adapter_result, raw)
                    return clip_executor_output(output), err
                if output != "":
                    if getattr(command, "codex_sop", None) is not None:
                        return clip_executor_output(output), err
                    return clip_executor_output(output), None
                if not _adapter_finished(adapter):
                    if err is None:
                        _adapter_emit(
                            adapter,
                            TelemetryEvent(
                                category="lifecycle",
                                name="agent.completed",
                                phase="finish",
                                level="warn",
                                message="executor exited without terminal result; deferring to gate verification",
                            ),
                            sink,
                        )
                        return clip_executor_output(raw.strip()), None
                    return clip_executor_output(raw), err
                return clip_executor_output(raw), err
            finally:
                for task in (drain_task, stall_task):
                    if task is not None and not task.done():
                        task.cancel()
                for task in (drain_task, stall_task):
                    if task is not None:
                        with contextlib.suppress(BaseException):
                            await task
                stop_hook_fn = stop_hook
                if callable(stop_hook_fn):
                    try:
                        maybe = stop_hook_fn()
                        if inspect.isawaitable(maybe):
                            await maybe
                    except Exception:
                        pass
                stop_obs_fn = stop_observation
                if callable(stop_obs_fn):
                    try:
                        maybe = stop_obs_fn()
                        if inspect.isawaitable(maybe):
                            await maybe
                    except Exception:
                        pass
                exec_ctx.cancel()
                if callable(close_input):
                    try:
                        close_input()
                    except Exception:
                        pass
        finally:
            if cli_lease is not None:
                close = getattr(cli_lease, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass

    Run = run

    async def prepare_remote(self, workspace: str, inv: Any) -> PreparedRemote:
        if isinstance(inv, dict):
            inv = RemoteInvocation(
                invocation_id=_lookup(inv, "invocation_id", "invocationId", "InvocationID", default="")
                or "",
                executor=_lookup(inv, "executor", "Executor", default=None),
                agent=_lookup(inv, "agent", "Agent", default=None),
                assets=_lookup(inv, "assets", "Assets", default=None),
                prompt=_lookup(inv, "prompt", "Prompt", default="") or "",
                options=_lookup(inv, "options", "Options", default=None),
                driver=_lookup(inv, "driver", "Driver", default="") or "",
            )
        invocation_id = str(
            _lookup(inv, "invocation_id", "invocationId", "InvocationID", default="") or ""
        )
        ex = _normalize_executor(_lookup(inv, "executor", "Executor", default=None))
        agent = _normalize_agent(_lookup(inv, "agent", "Agent", default=None))
        assets = _normalize_assets(_lookup(inv, "assets", "Assets", default=None))
        prompt = str(_lookup(inv, "prompt", "Prompt", default="") or "")
        options = _copy_options(
            _normalize_options(_lookup(inv, "options", "Options", default=None))
        )
        if bool(_lookup(options, "disable_browser", "DisableBrowser", default=False)):
            _set_field(options, None, "browser_mcp", "BrowserMCP")
        provider = provider_for_kind(str(_lookup(ex, "kind", "Kind", default="") or ""))
        driver = str(_lookup(inv, "driver", "Driver", default="") or "").strip()
        if (
            driver == "native"
            and sys.platform == "darwin"
            and provider.kind() == "codex"
        ):
            driver = "seatbelt"
        if driver == "" or driver == "local":
            driver = "runner"
        compiled = await _maybe_await(
            materialize_invocation_for_driver(
                workspace, invocation_id, ex, agent, assets, options, driver
            )
        )
        result, handled, builtin_err = await _maybe_await(
            provider.run_builtin(None, agent, prompt, None)
        )
        if handled:
            if builtin_err is None and mock_should_submit_gate(workspace, agent, options):
                write_mock_gate_result(
                    workspace,
                    str(
                        _lookup(options, "gate_result_path", "GateResultPath", default="")
                        or ""
                    ),
                    agent,
                )
            if builtin_err is not None:
                raise builtin_err if isinstance(builtin_err, BaseException) else RuntimeError(str(builtin_err))
            return PreparedRemote(builtin=True, builtin_result=result)
        prompt_rel = write_task_prompt_file(
            workspace,
            str(_lookup(compiled, "runtime_root", "RuntimeRoot", default="") or ""),
            prompt,
        )
        if len(prompt.encode("utf-8")) > MAX_ARGV_PROMPT_BYTES:
            append_task_prompt_to_system_file(
                workspace,
                str(_lookup(compiled, "agent_root", "AgentRoot", default="") or ""),
                prompt,
            )
        command = await _maybe_await(
            provider.prepare(
                provider_invocation(
                    executor=ex,
                    compiled=compiled,
                    prompt=prompt,
                    prompt_file=prompt_rel,
                    driver=driver,
                    options=options,
                    sop=True,
                )
            )
        )
        command = copy.copy(command)
        hook_output = str(_lookup(compiled, "hook_output", "HookOutput", default="") or "")
        if hook_output != "":
            command.hook_output = hook_output
        repositories = _lookup(options, "repositories", "Repositories", default=[]) or []
        command = with_command_environment(
            command, hook_execution_environment(list(repositories))
        )
        return PreparedRemote(
            builtin=False, command=with_bwrap_managed_cli(command, driver)
        )

    PrepareRemote = prepare_remote


def new_executor_runner() -> ExecutorRunner:
    return ExecutorRunner()


NewExecutorRunner = new_executor_runner


__all__ = [
    "DEFAULT_SOP_NODE_STALL_TIMEOUT",
    "MAX_ARGV_PROMPT_BYTES",
    "MAX_EXECUTOR_OUTPUT_BYTES",
    "ErrMaxTurns",
    "ExecutorReportedError",
    "ExecutorRunner",
    "MaxTurnsError",
    "MockShouldSubmitGate",
    "NewExecutorRunner",
    "PreparedRemote",
    "RemoteInvocation",
    "SOPNodeStallTimeout",
    "append_task_prompt_to_system_file",
    "clip_executor_output",
    "clip_on_rune_boundary",
    "drop_arg_with_value",
    "errMaxTurns",
    "executor_reported_error",
    "format_go_duration",
    "has_arg",
    "is_max_turns_budget",
    "mock_should_submit_gate",
    "new_executor_runner",
    "sandbox_driver",
    "sop_node_stall_timeout",
    "write_task_prompt_file",
]