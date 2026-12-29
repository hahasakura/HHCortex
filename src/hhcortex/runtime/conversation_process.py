"""Durable conversation process pool and runner-side lifecycle."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import datetime as dt
import json
import os
import shutil
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.models import TelemetryEvent
from hhcortex.domain.runner import safe_workspace_rel_path

from .agent_cli import (
    AGENT_CLI_ANTIGRAVITY,
    AGENT_CLI_CURSOR,
    AGENT_CLI_DEEP_SEEK,
    AGENT_CLI_KIMI,
    AGENT_CLI_OPEN_CODE,
    AGENT_CLI_PI,
    AGENT_CLI_Z_CODE,
    AgentCLIHome,
    agent_cli_binary,
    insert_before_flag,
    open_agent_cli_home,
)
from .agent_cli import AgentCLIOptions as RuntimeAgentCLIOptions
from .command_binding import bind_command
from .conversation_approval import (
    CONVERSATION_DSH_OBSERVER,
    install_conversation_approval,
    install_conversation_dsh_plugin,
)
from .conversation_assets import (
    AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES,
    CONVERSATION_ASSET_TREES,
    CONVERSATION_PROMPT_INPUT_DIR,
    conversation_asset,
    new_conversation_state_error,
    remove_conversation_skill_links,
    validate_conversation_root,
)
from .conversation_runner_login import prepare_conversation_runner_login, runner_login_spec
from .conversation_sandbox import ensure_conversation_cli
from .conversation_zcode import conversation_zcode_resume_argv
from .core import (
    AgentCLIOptions,
    CommandSpec,
    RunCredentials,
)

ERR_CONVERSATION_NOT_STARTED = "conversation process was not started"
CONVERSATION_TERMINAL_RESULT_DRAIN = 2.5
CONVERSATION_START_WINDOW = 5 * 60.0
CONVERSATION_PROMPT_INPUT_DIR_NAME = CONVERSATION_PROMPT_INPUT_DIR


def conversation_binary(provider: str) -> str:
    if provider == "codebuddy":
        return "codebuddy"
    if provider == "codex":
        return "codex"
    if provider == "claude-code":
        return "claude"
    return agent_cli_binary(provider)


class ConversationWorkspaceSetupError(RuntimeError):
    def __init__(self, cause: BaseException) -> None:
        self.cause = cause
        super().__init__(str(cause))


class ConversationNotStartedError(RuntimeError):
    def __init__(self, cause: BaseException | str) -> None:
        self.cause = cause if isinstance(cause, BaseException) else RuntimeError(str(cause))
        super().__init__(f"{ERR_CONVERSATION_NOT_STARTED}: {self.cause}")


def _unwrap_chain(err: BaseException | None) -> list[BaseException]:
    seen: set[int] = set()
    out: list[BaseException] = []
    current = err
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        out.append(current)
        next_err = getattr(current, "cause", None)
        if not isinstance(next_err, BaseException):
            next_err = getattr(current, "__cause__", None)
        if not isinstance(next_err, BaseException):
            next_err = None
        current = next_err
    return out


def is_conversation_not_started(err: BaseException | str | None) -> bool:
    if err is None:
        return False
    if isinstance(err, str):
        return err == ERR_CONVERSATION_NOT_STARTED or err.startswith(ERR_CONVERSATION_NOT_STARTED + ":")
    for item in _unwrap_chain(err):
        if isinstance(item, ConversationNotStartedError):
            return True
        text = str(item)
        if text == ERR_CONVERSATION_NOT_STARTED or text.startswith(ERR_CONVERSATION_NOT_STARTED + ":"):
            return True
    return False


def is_conversation_workspace_setup_error(err: BaseException | None) -> bool:
    if err is None:
        return False
    for item in _unwrap_chain(err):
        if isinstance(item, ConversationWorkspaceSetupError):
            return True
    return any(cls.__name__ == "ConversationWorkspaceSetupError" for cls in type(err).__mro__)


def _wire_get(data: Any, *names: str, default: Any = None) -> Any:
    if not isinstance(data, Mapping):
        return default
    for name in names:
        if name in data:
            return data[name]
    folded = {str(key).casefold(): value for key, value in data.items()}
    for name in names:
        key = name.casefold()
        if key in folded:
            return folded[key]
    return default


def _agent_cli_to_wire(agent_cli: Any) -> dict[str, Any]:
    if agent_cli is None:
        agent_cli = RuntimeAgentCLIOptions()

    def _value(*names: str, default: Any = "") -> Any:
        for name in names:
            if hasattr(agent_cli, name):
                return getattr(agent_cli, name)
        extra = getattr(agent_cli, "extra", None)
        if isinstance(extra, Mapping):
            for name in names:
                if name in extra:
                    return extra[name]
            for name in names:
                key = name.casefold()
                for k, v in extra.items():
                    if str(k).casefold() == key:
                        return v
        return default

    out: dict[str, Any] = {
        "ApprovalCommand": str(_value("approval_command", "ApprovalCommand", default="") or ""),
        "Model": str(_value("model", "Model", default="") or ""),
        "Effort": str(_value("effort", "Effort", default="") or ""),
        "SystemPromptFile": str(_value("system_prompt_file", "SystemPromptFile", default="") or ""),
    }
    prompt_file = str(_value("prompt_file", "PromptFile", default="") or "")
    if prompt_file != "":
        out["PromptFile"] = prompt_file
    out["ReadOnly"] = bool(_value("read_only", "ReadOnly", default=False))
    if bool(_value("image_input", "ImageInput", default=False)):
        out["ImageInput"] = True
    return out


def _agent_cli_from_wire(data: Any) -> Any:
    if data is None:
        return RuntimeAgentCLIOptions()
    if isinstance(data, (RuntimeAgentCLIOptions, AgentCLIOptions)):
        return data
    if not isinstance(data, Mapping):
        return RuntimeAgentCLIOptions()
    return RuntimeAgentCLIOptions(
        approval_command=str(_wire_get(data, "ApprovalCommand", "approval_command", "approvalCommand", default="") or ""),
        model=str(_wire_get(data, "Model", "model", default="") or ""),
        effort=str(_wire_get(data, "Effort", "effort", default="") or ""),
        system_prompt_file=str(
            _wire_get(data, "SystemPromptFile", "system_prompt_file", "systemPromptFile", default="") or ""
        ),
        prompt_file=str(_wire_get(data, "PromptFile", "prompt_file", "promptFile", default="") or ""),
        read_only=bool(_wire_get(data, "ReadOnly", "read_only", "readOnly", default=False)),
        image_input=bool(_wire_get(data, "ImageInput", "image_input", "imageInput", default=False)),
    )


def _str_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items()}


@dataclass
class ConversationFile:
    rewrite: bool = False
    path: str = ""
    data: bytes = b""
    mode: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.rewrite:
            out["rewrite"] = True
        out["path"] = self.path
        data = bytes(self.data or b"")
        out["data"] = base64.b64encode(data).decode("ascii")
        out["mode"] = int(self.mode or 0)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConversationFile:
        if isinstance(data, ConversationFile):
            return data
        raw = _wire_get(data, "data", default=b"")
        if isinstance(raw, str):
            try:
                raw = base64.b64decode(raw)
            except Exception:
                raw = raw.encode("utf-8")
        elif raw is None:
            raw = b""
        return cls(
            rewrite=bool(_wire_get(data, "rewrite", default=False)),
            path=str(_wire_get(data, "path", default="") or ""),
            data=bytes(raw or b""),
            mode=int(_wire_get(data, "mode", default=0) or 0),
        )


@dataclass
class ConversationCommand:
    runner_login: bool = False
    argv: list[str] = field(default_factory=list)
    provider: str = ""
    bindings: list[str] = field(default_factory=list)
    environment: dict[str, str] = field(default_factory=dict)
    extra_credential_env: dict[str, str] = field(default_factory=dict)
    agent_cli: Any = field(default_factory=AgentCLIOptions)
    credentials: RunCredentials = field(default_factory=RunCredentials)
    interactive: bool = False
    project_credential_env: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.runner_login:
            out["RunnerLogin"] = True
        out["Argv"] = [str(item) for item in (self.argv or [])]
        out["Provider"] = self.provider
        out["Bindings"] = [str(item) for item in (self.bindings or [])]
        out["Environment"] = dict(self.environment or {})
        out["ExtraCredentialEnv"] = dict(self.extra_credential_env or {})
        out["AgentCLI"] = _agent_cli_to_wire(self.agent_cli)
        out["Credentials"] = (
            self.credentials.to_wire() if hasattr(self.credentials, "to_wire") else RunCredentials.from_wire(self.credentials).to_wire()
        )
        out["Interactive"] = bool(self.interactive)
        if self.project_credential_env:
            out["projectCredentialEnv"] = dict(self.project_credential_env)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConversationCommand:
        if isinstance(data, ConversationCommand):
            return data
        raw_argv = _wire_get(data, "Argv", "argv", default=[]) or []
        raw_bindings = _wire_get(data, "Bindings", "bindings", default=[]) or []
        return cls(
            runner_login=bool(_wire_get(data, "RunnerLogin", "runnerLogin", "runner_login", default=False)),
            argv=[str(x) for x in raw_argv],
            provider=str(_wire_get(data, "Provider", "provider", default="") or ""),
            bindings=list(raw_bindings),
            environment=_str_map(_wire_get(data, "Environment", "environment", default={})),
            extra_credential_env=_str_map(
                _wire_get(data, "ExtraCredentialEnv", "extraCredentialEnv", "extra_credential_env", default={})
            ),
            agent_cli=_agent_cli_from_wire(_wire_get(data, "AgentCLI", "agent_cli", "agentCLI", "agentCli")),
            credentials=RunCredentials.from_wire(_wire_get(data, "Credentials", "credentials")),
            interactive=bool(_wire_get(data, "Interactive", "interactive", default=False)),
            project_credential_env=_str_map(
                _wire_get(data, "projectCredentialEnv", "project_credential_env", default={})
            ),
        )


def conversation_command_for(command: CommandSpec, credentials: RunCredentials) -> ConversationCommand:
    return ConversationCommand(
        argv=list(command.argv),
        provider=command.provider,
        bindings=list(command.credential_bindings),
        environment=dict(command.environment or {}),
        extra_credential_env=dict(command.extra_credential_env or {}),
        agent_cli=command.agent_cli,
        credentials=credentials,
        interactive=command.stdin is not None,
        project_credential_env=dict(command.project_credential_env or {}),
    )


@dataclass
class ConversationProcessRequest:
    transient: bool = False
    operation: str = ""
    id: str = ""
    session_key: str = ""
    source_root: str = ""
    files: list[ConversationFile] = field(default_factory=list)
    command: ConversationCommand | None = None
    data: str = ""
    eof: bool = False
    after: int = 0
    gateway: str = ""
    token: str = ""
    report_version: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.transient:
            out["transient"] = True
        out["operation"] = self.operation
        if self.id != "":
            out["id"] = self.id
        out["sessionKey"] = self.session_key
        if self.source_root != "":
            out["sourceRoot"] = self.source_root
        if self.files:
            out["files"] = [
                item.to_wire() if hasattr(item, "to_wire") else ConversationFile.from_wire(item).to_wire()
                for item in self.files
            ]
        if self.command is not None:
            out["command"] = (
                self.command.to_wire()
                if hasattr(self.command, "to_wire")
                else ConversationCommand.from_wire(self.command).to_wire()
            )
        if self.data != "":
            out["data"] = self.data
        if self.eof:
            out["eof"] = True
        if self.after:
            out["after"] = int(self.after)
        if self.gateway != "":
            out["gateway"] = self.gateway
        if self.token != "":
            out["token"] = self.token
        if self.report_version:
            out["reportVersion"] = True
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConversationProcessRequest:
        if isinstance(data, ConversationProcessRequest):
            return data
        if not isinstance(data, Mapping):
            data = {}
        command = _wire_get(data, "command")
        if isinstance(command, Mapping):
            command = ConversationCommand.from_wire(command)
        files = []
        for item in _wire_get(data, "files", default=[]) or []:
            files.append(item if isinstance(item, ConversationFile) else ConversationFile.from_wire(item))
        return cls(
            transient=bool(_wire_get(data, "transient", default=False)),
            operation=str(_wire_get(data, "operation", default="") or ""),
            id=str(_wire_get(data, "id", default="") or ""),
            session_key=str(_wire_get(data, "sessionKey", "session_key", default="") or ""),
            source_root=str(_wire_get(data, "sourceRoot", "source_root", default="") or ""),
            files=files,
            command=command,
            data=str(_wire_get(data, "data", default="") or ""),
            eof=bool(_wire_get(data, "eof", default=False)),
            after=int(_wire_get(data, "after", default=0) or 0),
            gateway=str(_wire_get(data, "gateway", default="") or ""),
            token=str(_wire_get(data, "token", default="") or ""),
            report_version=bool(_wire_get(data, "reportVersion", "report_version", default=False)),
        )


@dataclass
class ConversationProcessResult:
    root: str = ""
    working_dir: str = ""
    prompt_input_files: bool = False
    role_profile_files: bool = False
    id: str = ""
    events: list[TelemetryEvent] = field(default_factory=list)
    sequence: int = 0
    done: bool = False
    error: str = ""
    error_code: str = ""
    not_started: bool = False
    cli_version: str = ""
    version_source: str = ""
    git_scrubbed: list[str] = field(default_factory=list)
    removed_skill_links: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.root != "":
            out["root"] = self.root
        if self.working_dir != "":
            out["workingDir"] = self.working_dir
        if self.prompt_input_files:
            out["promptInputFiles"] = True
        if self.role_profile_files:
            out["roleProfileFiles"] = True
        if self.id != "":
            out["id"] = self.id
        if self.events:
            events: list[Any] = []
            for event in self.events:
                converter = getattr(event, "to_wire", None)
                events.append(converter() if callable(converter) else event)
            out["events"] = events
        if self.sequence:
            out["sequence"] = int(self.sequence)
        if self.done:
            out["done"] = True
        if self.error != "":
            out["error"] = self.error
        if self.error_code != "":
            out["errorCode"] = self.error_code
        if self.not_started:
            out["notStarted"] = True
        if self.cli_version != "":
            out["cliVersion"] = self.cli_version
        if self.version_source != "":
            out["versionSource"] = self.version_source
        if self.git_scrubbed:
            out["gitScrubbed"] = list(self.git_scrubbed)
        if self.removed_skill_links:
            out["removedSkillLinks"] = list(self.removed_skill_links)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConversationProcessResult:
        if isinstance(data, ConversationProcessResult):
            return data
        if not isinstance(data, Mapping):
            data = {}
        events: list[Any] = []
        for item in _wire_get(data, "events", default=[]) or []:
            if isinstance(item, TelemetryEvent):
                events.append(item)
            elif isinstance(item, Mapping):
                events.append(TelemetryEvent.from_wire(dict(item)))
            else:
                events.append(item)
        return cls(
            root=str(_wire_get(data, "root", default="") or ""),
            working_dir=str(_wire_get(data, "workingDir", "working_dir", default="") or ""),
            prompt_input_files=bool(_wire_get(data, "promptInputFiles", "prompt_input_files", default=False)),
            role_profile_files=bool(_wire_get(data, "roleProfileFiles", "role_profile_files", default=False)),
            id=str(_wire_get(data, "id", default="") or ""),
            events=events,
            sequence=int(_wire_get(data, "sequence", default=0) or 0),
            done=bool(_wire_get(data, "done", default=False)),
            error=str(_wire_get(data, "error", default="") or ""),
            error_code=str(_wire_get(data, "errorCode", "error_code", default="") or ""),
            not_started=bool(_wire_get(data, "notStarted", "not_started", default=False)),
            cli_version=str(_wire_get(data, "cliVersion", "cli_version", default="") or ""),
            version_source=str(_wire_get(data, "versionSource", "version_source", default="") or ""),
            git_scrubbed=[str(x) for x in (_wire_get(data, "gitScrubbed", "git_scrubbed", default=[]) or [])],
            removed_skill_links=[
                str(x) for x in (_wire_get(data, "removedSkillLinks", "removed_skill_links", default=[]) or [])
            ],
        )


@dataclass
class _AssetFence:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class _CodeBuddyBackground:
    def __init__(self) -> None:
        self.started = False
        self.drained = False
        self.closed_input = False

    def is_drained(self) -> bool:
        return self.drained


class _ConversationProcess:
    def __init__(
        self,
        *,
        root: str,
        provider: str,
        id: str,
        loop: asyncio.AbstractEventLoop,
        cancel: Callable[[], None],
    ) -> None:
        self.lock = asyncio.Lock()
        self.cancel = cancel
        self.input: Any = None
        self.codebuddy: _CodeBuddyBackground | None = None
        self.events: list[TelemetryEvent] = []
        self.base = 0
        self.done = False
        self.err = ""
        self.error_code = ""
        self.wake = asyncio.Event()
        self.last_poll = time.monotonic()
        self.close_relay: Callable[[], None] | None = None
        self.finished = asyncio.Event()
        self.root = root
        self.bytes = 0
        self.not_started = False
        self.cli_version = ""
        self.version_source = ""
        self.workspace = ""
        self.stdin_provider = provider
        self.git_scrubbed: list[str] = []
        self.loop = loop
        self.stopping = False
        self.terminal_stop = False
        self.terminal_seen = False
        self.redactor: Callable[[str], str] | None = None
        self.subprocess: asyncio.subprocess.Process | None = None
        self._finish_lock = asyncio.Lock()
        self._run_task: asyncio.Task[Any] | None = None
        self._terminal_task: asyncio.Task[Any] | None = None

    def append_event(self, event: TelemetryEvent) -> None:
        if self.done:
            return
        redactor = self.redactor
        if redactor is not None:
            message = getattr(event, "message", None)
            if isinstance(message, str):
                masked = redactor(message)
                if masked != message:
                    event = copy.copy(event)
                    event.message = masked
        size = len((event.message or "").encode("utf-8"))
        if self.bytes + size <= 8 << 20 and len(self.events) < 32768:
            self.events.append(event)
            self.bytes += size
        else:
            self.err = "原生进程输出超过缓冲限制"
            self.cancel()
        self.wake.set()


def conversation_asset_path(root: str, target: str) -> None:
    root_abs = os.path.abspath(root)
    path = os.path.abspath(target)
    while path != root_abs:
        try:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("conversation asset contains symlink")
        except FileNotFoundError:
            pass
        parent = os.path.dirname(path)
        if parent == path:
            raise ValueError("conversation asset outside root")
        path = parent


def conversation_stdout_terminal(line: str) -> bool:
    line = line.strip()
    if not line or not line.startswith("{"):
        return False
    try:
        event = json.loads(line)
    except ValueError:
        return False
    return isinstance(event, dict) and event.get("type") == "result"


def new_conversation_process_id() -> str:
    stamp = int(time.time() * 1000)
    return f"{stamp:016x}" + os.urandom(16).hex()


def conversation_process_id_expiry(process_id: str) -> float:
    if len(process_id) != 48:
        raise ValueError("invalid conversation process ID")
    try:
        bytes.fromhex(process_id)
    except ValueError as exc:
        raise ValueError("invalid conversation process ID") from exc
    try:
        stamp = int(process_id[:16], 16)
    except ValueError as exc:
        raise ValueError("expired conversation process ID") from exc
    issued = dt.datetime.fromtimestamp(stamp / 1000.0, tz=dt.UTC)
    now = dt.datetime.now(tz=dt.UTC)
    if issued > now + dt.timedelta(seconds=30):
        raise ValueError("expired conversation process ID")
    return issued.timestamp() + CONVERSATION_START_WINDOW


def _go_json_text(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def conversation_stdin_path(path: str, provider: str) -> str:
    if provider != "codex":
        return path
    raw = _go_json_text(path)
    return raw[1:-1]


def conversation_remap(value: str, source: str, target: str) -> str:
    if source == "":
        return value
    return value.replace(source, target)


def remap_conversation_stdin(data: str, source: str, root: str, workspace: str, provider: str) -> str:
    data = conversation_remap(data, conversation_stdin_path(source, provider), conversation_stdin_path(root, provider))
    if workspace != "":
        data = conversation_remap(
            data,
            conversation_stdin_path(os.path.join(root, "ws"), provider),
            conversation_stdin_path(workspace, provider),
        )
    return data


def replace_conversation_gateway(root: str, source: str, target: str) -> None:
    if source == "":
        return
    skip = {"ws", "sessions", "tmp", "projects"}
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in skip]
        for name in files:
            path = os.path.join(current, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            allowed, rewrite = conversation_asset(rel)
            if not allowed or not rewrite or info.st_size > 4 << 20:
                continue
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
                text = data.decode("utf-8")
                if source not in text:
                    continue
                with open(path, "wb") as handle:
                    handle.write(text.replace(source, target).encode("utf-8"))
                os.chmod(path, stat.S_IMODE(info.st_mode))
            except (OSError, UnicodeDecodeError):
                continue


def cleanup_conversation_credential_files(root: str, provider: str) -> None:
    if provider != AGENT_CLI_Z_CODE:
        return
    home = AgentCLIHome(root, "home")
    try:
        root_handle = open_agent_cli_home(home)
    except Exception:
        return
    try:
        provider_dir = os.path.join(root_handle.path, ".zcode", "v2")
        try:
            names = os.listdir(provider_dir)
        except FileNotFoundError:
            return
        for name in names:
            full = os.path.join(provider_dir, name)
            if os.path.isdir(full):
                continue
            if name.startswith("provider_config.") and name.endswith(".json"):
                try:
                    os.unlink(full)
                except FileNotFoundError:
                    pass
    finally:
        root_handle.close()


def kimi_approved_subagent(request: bytes | str, response: bytes | str) -> str:
    try:
        call = json.loads(request)
        approval = json.loads(response)
    except Exception:
        return ""
    if not isinstance(call, dict) or call.get("method") != "agentflow/nativeApproval":
        return ""
    params = call.get("params")
    if not isinstance(params, dict) or params.get("name") != "Agent":
        return ""
    tool_call_id = params.get("toolCallId")
    if not isinstance(tool_call_id, str) or tool_call_id == "":
        return ""
    result = approval.get("result") if isinstance(approval, dict) else None
    if not isinstance(result, dict) or result.get("allow") is not True or result.get("pending") is True:
        return ""
    args = params.get("input")
    args_text = args if isinstance(args, str) else _go_json_text(args)
    line = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": tool_call_id,
                "function": {"name": "Agent", "arguments": args_text},
            }
        ],
    }
    return _go_json_text(line)


def _merge_env(base: dict[str, str] | None, overlay: dict[str, str] | None) -> dict[str, str]:
    out = dict(base or {})
    out.update(overlay or {})
    return out


def _agent_attr(agent_cli: Any, name: str, default: Any = "") -> Any:
    if hasattr(agent_cli, name):
        return getattr(agent_cli, name)
    snake = name
    for a, b in (
        ("SystemPromptFile", "system_prompt_file"),
        ("PromptFile", "prompt_file"),
        ("ApprovalCommand", "approval_command"),
        ("ReadOnly", "read_only"),
    ):
        if name == a and hasattr(agent_cli, b):
            return getattr(agent_cli, b)
        if name == b and hasattr(agent_cli, a):
            return getattr(agent_cli, a)
    extra = getattr(agent_cli, "extra", None)
    if isinstance(extra, dict):
        return extra.get(snake, default)
    return default


def _set_agent_attr(agent_cli: Any, name: str, value: Any) -> None:
    try:
        setattr(agent_cli, name, value)
    except Exception:
        pass
    aliases = {
        "SystemPromptFile": "system_prompt_file",
        "PromptFile": "prompt_file",
        "ApprovalCommand": "approval_command",
        "ReadOnly": "read_only",
    }
    if name in aliases:
        try:
            setattr(agent_cli, aliases[name], value)
        except Exception:
            pass
    extra = getattr(agent_cli, "extra", None)
    if isinstance(extra, dict):
        extra[name] = value


def _to_telemetry(name: str, line: str) -> TelemetryEvent:
    return TelemetryEvent(
        category="process",
        name=name,
        phase="progress",
        level="info" if name == "process.stdout" else "error",
        message=line,
        timestamp=dt.datetime.now(tz=dt.UTC),
    )


def _line_splitter(buffer: bytearray, chunk: bytes, final: bool = False) -> list[str]:
    buffer.extend(chunk)
    out: list[str] = []
    while True:
        try:
            index = buffer.index(0x0A)
        except ValueError:
            if final and buffer:
                out.append(bytes(buffer).decode("utf-8", errors="replace").rstrip("\r"))
                buffer.clear()
            return out
        line = bytes(buffer[:index]).decode("utf-8", errors="replace")
        del buffer[: index + 1]
        out.append(line.rstrip("\r"))


def _profile_driver(profile: Any) -> str:
    if isinstance(profile, dict):
        value = profile.get("driver", profile.get("Driver", ""))
    else:
        value = getattr(profile, "driver", getattr(profile, "Driver", ""))
    return str(value or "")


class _SpecProxy:
    def __init__(self, spec: Any) -> None:
        self.raw = spec
        if isinstance(spec, dict):
            self.profile = spec.get("profile")
            self.dockerfile = spec.get("dockerfile")
        else:
            self.profile = getattr(spec, "profile", None)
            self.dockerfile = getattr(spec, "dockerfile", None)


class _FallbackSandbox:
    def __init__(self, workspace: str, driver: str = "local") -> None:
        self._workspace = workspace
        self._driver = driver

    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return self._driver


class ConversationProcessPool:
    def __init__(self) -> None:
        self.assets: dict[str, _AssetFence] = {}
        self.entries: dict[str, _ConversationProcess] = {}
        self.roots: dict[str, str] = {}

    def active(self) -> bool:
        return bool(self.roots)

    async def _lock_assets(self, ctx: Any, root: str) -> Callable[[], None]:
        fence = self.assets.get(root)
        if fence is None:
            fence = _AssetFence()
            self.assets[root] = fence
        fence.users += 1

        def release_ref() -> None:
            fence.users -= 1
            if fence.users <= 0:
                self.assets.pop(root, None)

        while True:
            if _ctx_cancelled(ctx):
                release_ref()
                raise asyncio.CancelledError()
            try:
                await asyncio.wait_for(fence.lock.acquire(), timeout=0.01)
                break
            except TimeoutError:
                continue
        return lambda: (fence.lock.release(), release_ref())

    async def handle(
        self,
        ctx: Any,
        root: str,
        workspace: str = "",
        sandbox: Any = None,
        req: ConversationProcessRequest | dict[str, Any] | None = None,
        forward: Callable[..., Any] | None = None,
        factories: list[Callable[..., Any]] | None = None,
    ) -> ConversationProcessResult:
        if req is None:
            req = ConversationProcessRequest()
        elif isinstance(req, dict):
            req = ConversationProcessRequest.from_wire(req)
        root = os.path.abspath(root)
        if req.operation == "start":
            return await self._start(ctx, root, workspace, sandbox, req, forward, factories or [])
        removed_skill_links: list[str] = []
        if req.operation in ("prepare", "sync", "resetAssets", "discard"):
            unlock = await self._lock_assets(ctx, root)
            try:
                if self.roots.get(root, "") != "":
                    raise ValueError("会话原生进程仍在运行，不能替换资产或启动新进程")
                if req.operation == "prepare":
                    removed_skill_links = remove_conversation_skill_links(root)
                else:
                    validate_conversation_root(root)
                if req.operation == "discard":
                    if not req.transient:
                        raise ValueError("only transient conversations can be discarded")
                    shutil.rmtree(root, ignore_errors=False)
                    return ConversationProcessResult()
                for directory in ("home/tmp", "ws"):
                    path = os.path.join(root, directory.replace("/", os.sep))
                    try:
                        os.makedirs(path, mode=0o700, exist_ok=True)
                    except OSError as exc:
                        raise new_conversation_state_error("创建会话目录", directory, exc) from exc
            finally:
                unlock()
        if req.operation == "prepare":
            return ConversationProcessResult(
                root=root,
                prompt_input_files=True,
                role_profile_files=True,
                removed_skill_links=removed_skill_links,
            )
        if req.operation == "resetAssets":
            for directory in CONVERSATION_ASSET_TREES:
                target = os.path.join(root, directory.replace("/", os.sep))
                conversation_asset_path(root, target)
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target, ignore_errors=False)
                elif os.path.exists(target):
                    os.unlink(target)
            return ConversationProcessResult()
        if req.operation == "sync":
            total = 0
            for file in req.files:
                total += len(file.data)
                allowed, rewrite = conversation_asset(file.path)
                if (
                    total > 16 << 20
                    or not safe_workspace_rel_path(file.path)
                    or not allowed
                    or file.rewrite != rewrite
                ):
                    raise ValueError("invalid conversation asset")
                target = os.path.join(root, file.path.replace("/", os.sep))
                conversation_asset_path(root, target)
                parent = os.path.dirname(target)
                if parent:
                    os.makedirs(parent, mode=0o700, exist_ok=True)
                data = file.data
                if file.rewrite and req.source_root:
                    data = data.decode("utf-8", errors="replace").replace(req.source_root, root).encode("utf-8")
                mode = file.mode & 0o777
                with open(target, "wb") as handle:
                    handle.write(data)
                try:
                    os.chmod(target, mode)
                except OSError:
                    pass
            return ConversationProcessResult(root=root)

        proc = self.entries.get(req.id)
        if proc is None and req.operation == "stop":
            try:
                expires = conversation_process_id_expiry(req.id)
            except ValueError:
                expires = 0.0
            if expires > 0:
                if time.time() >= expires:
                    return ConversationProcessResult(done=True)
                proc = _ConversationProcess(
                    root=root,
                    provider="",
                    id=req.id,
                    loop=asyncio.get_running_loop(),
                    cancel=lambda: None,
                )
                proc.done = True
                proc.finished.set()
                proc.wake.set()
                self.entries[req.id] = proc
        if proc is None or proc.root != root:
            raise ValueError("原生对话进程已断开，请重试以续接原会话")
        if req.operation == "write":
            return await self._write(ctx, proc, req)
        if req.operation == "stop":
            proc.cancel()
            proc.stopping = True
            if proc.subprocess is not None and proc.subprocess.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.subprocess.terminate()
            if proc.input is not None:
                with contextlib.suppress(Exception):
                    proc.input.close()
            wait = proc.finished.wait()
            if ctx is None:
                await wait
            else:
                await _wait_ctx(wait, ctx)
            return ConversationProcessResult(done=True)
        if req.operation == "poll":
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()
            proc.last_poll = time.monotonic()
            if not proc.events and not proc.done:
                proc.wake.clear()
                if not proc.events and not proc.done:
                    try:
                        if ctx is None:
                            await asyncio.wait_for(proc.wake.wait(), timeout=1.0)
                        else:
                            await _wait_for_ctx(proc.wake.wait(), timeout=1.0, ctx=ctx)
                    except TimeoutError:
                        pass
                    except asyncio.CancelledError:
                        raise
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()
            ack = req.after - proc.base
            if ack < 0 or ack > len(proc.events):
                raise ValueError("invalid process cursor")
            for event in proc.events[:ack]:
                proc.bytes -= len((event.message or "").encode("utf-8"))
            if ack:
                del proc.events[:ack]
            proc.base = req.after
            n = min(len(proc.events), 256)
            result = ConversationProcessResult(
                id=req.id,
                events=list(proc.events[:n]),
                sequence=proc.base + n,
                done=proc.done and n == len(proc.events),
                error=proc.err,
                error_code=proc.error_code,
                not_started=proc.not_started,
                cli_version=proc.cli_version,
                version_source=proc.version_source,
            )
            if result.done:
                result.git_scrubbed = list(proc.git_scrubbed)
            return result
        raise ValueError("invalid conversation process operation")

    async def _write(
        self, ctx: Any, proc: _ConversationProcess, req: ConversationProcessRequest
    ) -> ConversationProcessResult:
        background = proc.codebuddy
        if background is not None and (req.eof or background.is_drained()):
            return ConversationProcessResult()
        writer = proc.input
        if writer is None:
            raise ValueError("process has no stdin")
        if _ctx_cancelled(ctx):
            proc.cancel()
            with contextlib.suppress(Exception):
                writer.close()
            raise asyncio.CancelledError()
        if req.eof:
            try:
                writer.close()
                await writer.wait_closed()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return ConversationProcessResult()
        data = remap_conversation_stdin(
            req.data,
            req.source_root,
            proc.root,
            proc.workspace,
            proc.stdin_provider,
        )
        try:
            writer.write(data.encode("utf-8"))
            try:
                await _wait_ctx(writer.drain(), ctx)
            except asyncio.CancelledError:
                proc.cancel()
                with contextlib.suppress(Exception):
                    writer.close()
                raise
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            if background is not None and background.is_drained():
                return ConversationProcessResult()
            raise ValueError(str(exc)) from exc
        return ConversationProcessResult()

    async def _start(
        self,
        ctx: Any,
        root: str,
        workspace: str,
        spec: Any,
        req: ConversationProcessRequest,
        forward: Callable[..., Any] | None,
        factories: list[Callable[..., Any]],
    ) -> ConversationProcessResult:
        if req.command is None or not req.command.argv:
            raise ValueError("missing conversation command")
        process_id = req.id or new_conversation_process_id()
        expires = conversation_process_id_expiry(process_id)
        loop = asyncio.get_running_loop()
        proc_holder: dict[str, Any] = {}
        cancelled = False
        cancel_event = asyncio.Event()
        class _StartContext:
            """Derived process context: cancelled by stop or the caller ctx."""

            def cancelled(self) -> bool:
                return cancel_event.is_set() or _ctx_cancelled(ctx)

            def is_cancelled(self) -> bool:
                return self.cancelled()

            def check(self) -> BaseException | None:
                if self.cancelled():
                    return asyncio.CancelledError()
                return None

            def __getattr__(self, name: str) -> Any:
                if ctx is None:
                    raise AttributeError(name)
                return getattr(ctx, name)

        proc_ctx: Any = _StartContext()

        def cancel_proc() -> None:
            nonlocal cancelled
            cancelled = True
            cancel_event.set()
            sp = proc_holder.get("proc")
            if sp is not None and sp.subprocess is not None and sp.subprocess.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    sp.subprocess.terminate()

        proc = _ConversationProcess(
            root=root,
            provider=req.command.provider,
            id=process_id,
            loop=loop,
            cancel=cancel_proc,
        )
        proc_holder["proc"] = proc
        if time.time() >= expires:
            raise ValueError("expired conversation process ID")
        if process_id in self.entries or self.roots.get(root, "") != "":
            raise ValueError("会话原生进程仍在运行或启动已取消")
        self.entries[process_id] = proc
        self.roots[root] = process_id
        started = False
        setup_error: BaseException | None = None

        async def finish(run_err: BaseException | None, not_started: bool) -> None:
            async with proc._finish_lock:
                if proc.done and proc._finish_lock.locked() and proc.finished.is_set():
                    return
                proc.cancel()
                if req.source_root and req.source_root != root:
                    shutil.rmtree(os.path.join(root, CONVERSATION_PROMPT_INPUT_DIR), ignore_errors=True)
                cleanup_err: BaseException | None = None
                try:
                    cleanup_conversation_credential_files(root, req.command.provider)
                except Exception as exc:
                    cleanup_err = exc
                cleanup_login = proc_holder.get("cleanup_login")
                if cleanup_login is not None:
                    try:
                        cleanup_login()
                    except Exception as exc:
                        cleanup_err = exc
                stdin = proc_holder.get("stdin")
                if stdin is not None:
                    with contextlib.suppress(Exception):
                        stdin.close()
                close_relay = proc.close_relay
                if close_relay is not None:
                    with contextlib.suppress(Exception):
                        close_relay()
                release = proc_holder.get("release")
                if release is not None:
                    with contextlib.suppress(Exception):
                        release()
                if proc.input is not None:
                    with contextlib.suppress(Exception):
                        proc.input.close()
                if cleanup_err is not None:
                    proc.err = "清理 CLI 临时凭证失败"
                    proc.not_started = not_started
                if run_err is not None and proc.terminal_stop:
                    run_err = None
                    not_started = False
                if run_err is not None and proc.err == "":
                    proc.err = str(run_err)
                    proc.not_started = not_started
                if proc.not_started:
                    from hhcortex.domain import constants

                    proc.error_code = constants.WorkspaceErrorConversationProcess
                    if is_conversation_workspace_setup_error(run_err):
                        proc.error_code = constants.WorkspaceErrorConversationSetup
                proc.done = True
                proc.wake.set()
                if self.roots.get(root) == process_id:
                    self.roots.pop(root, None)
                proc.finished.set()

        proc._finish_callback = finish

        try:
            unlock = await self._lock_assets(proc_ctx, root)
            try:
                if cancelled:
                    raise asyncio.CancelledError()
                validate_conversation_root(root)
                for directory in ("home/tmp", "ws"):
                    path = os.path.join(root, directory.replace("/", os.sep))
                    try:
                        os.makedirs(path, mode=0o700, exist_ok=True)
                    except OSError as exc:
                        raise new_conversation_state_error("创建会话目录", directory, exc) from exc
                driver = ""
                if spec is not None:
                    proxy = _SpecProxy(spec)
                    driver = _profile_driver(proxy.profile)
                    if driver in ("", "native"):
                        driver = _profile_driver(proxy.profile)
                        if driver == "native":
                            driver = "seatbelt" if os.name == "nt" else ("seatbelt" if os.uname().sysname == "Darwin" else "bwrap")
                    if driver not in ("docker", "bwrap", "seatbelt"):
                        raise ConversationWorkspaceSetupError(
                            ValueError("对话工作区只支持 Docker 或 native 沙箱")
                        )
                sb: Any = None
                release: Callable[[], None] | None = None
                if factories and factories[0] is not None:
                    try:
                        result = factories[0](proc_ctx, root)
                        if asyncio.iscoroutine(result):
                            result = await result
                        if isinstance(result, tuple):
                            sb = result[0]
                            if len(result) > 1:
                                release = result[1]
                        else:
                            sb = result
                    except Exception as exc:
                        if spec is not None:
                            raise ConversationWorkspaceSetupError(exc) from exc
                        raise
                elif spec is not None:
                    sb = _FallbackSandbox(workspace, driver)
                    release = lambda: None
                proc_holder["release"] = release
                command = CommandSpec(
                    argv=list(req.command.argv),
                    provider=req.command.provider,
                    credential_bindings=list(req.command.bindings),
                    extra_credential_env=dict(req.command.extra_credential_env),
                    agent_cli=req.command.agent_cli,
                )
                for i, arg in enumerate(command.argv):
                    command.argv[i] = conversation_remap(arg, req.source_root, root)
                if command.provider == AGENT_CLI_CURSOR:
                    plugin = os.path.join(root, AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES["cursor"].split("/agents")[0])
                    manifest = os.path.join(plugin, ".cursor-plugin", "plugin.json")
                    try:
                        os.stat(manifest)
                        command.argv = [command.argv[0], "--plugin-dir", plugin, *command.argv[1:]]
                    except FileNotFoundError:
                        pass
                env: dict[str, str] = {}
                for key, value in (req.command.environment or {}).items():
                    env[key] = conversation_remap(value, req.source_root, root)
                command.environment = _merge_env(command.environment, env)
                if req.command.project_credential_env:
                    if spec is None:
                        raise ValueError("项目凭据只能在项目工作区中使用")
                    command.project_credential_env = dict(req.command.project_credential_env)
                    from .project_credentials import project_credential_redactor

                    proc.redactor = project_credential_redactor(command.project_credential_env)
                command = command.with_private_home_dir(os.path.join(root, "home"))
                agent_cli = command.agent_cli
                _set_agent_attr(
                    agent_cli,
                    "system_prompt_file",
                    conversation_remap(str(_agent_attr(agent_cli, "system_prompt_file", "") or ""), req.source_root, root),
                )
                _set_agent_attr(
                    agent_cli,
                    "prompt_file",
                    conversation_remap(str(_agent_attr(agent_cli, "prompt_file", "") or ""), req.source_root, root),
                )
                command.working_dir = os.path.join(root, "ws")
                if spec is not None and driver == "seatbelt":
                    sb_workspace = ""
                    if sb is not None:
                        getter = getattr(sb, "workspace", None)
                        sb_workspace = getter() if callable(getter) else str(getter or "")
                    if sb_workspace.strip():
                        command.working_dir = sb_workspace
                    elif workspace.strip():
                        command.working_dir = workspace
                    if command.working_dir != os.path.join(root, "ws"):
                        proc.workspace = command.working_dir
                command.own_process_group = True
                if spec is not None:
                    command.argv[0] = conversation_binary(command.provider)
                if forward is not None and req.token:
                    if command.provider == AGENT_CLI_KIMI:
                        original_forward = forward

                        async def kimi_forward(c: Any, token: str, body: Any) -> Any:
                            result = await original_forward(c, token, body)
                            line = kimi_approved_subagent(body, result)
                            if line:
                                proc.append_event(_to_telemetry("process.stdout", line))
                            return result

                        forward = kimi_forward
                    setup_error_placeholder = None
                    _ = setup_error_placeholder
                    url, close_relay = await start_conversation_relay(
                        proc_ctx, req.token, forward, spec is not None and driver == "docker"
                    )
                    proc.close_relay = close_relay
                    for i, arg in enumerate(command.argv):
                        command.argv[i] = arg.replace(req.gateway, url)
                    for key, value in list((command.environment or {}).items()):
                        command.environment[key] = value.replace(req.gateway, url)
                    replace_conversation_gateway(root, req.gateway, url)
                if (
                    (spec is None or driver != "docker")
                    and command.provider
                    in (
                        AGENT_CLI_KIMI,
                        "codex",
                        AGENT_CLI_CURSOR,
                        AGENT_CLI_ANTIGRAVITY,
                        AGENT_CLI_Z_CODE,
                    )
                    and not await _python3_available()
                ):
                    raise ConversationWorkspaceSetupError(
                        ValueError("原生工具审批需要 Python3：exec: \"python3\": executable file not found in PATH")
                    )
                if spec is not None or command.provider in (
                    AGENT_CLI_KIMI,
                    AGENT_CLI_PI,
                    AGENT_CLI_OPEN_CODE,
                    AGENT_CLI_CURSOR,
                    AGENT_CLI_ANTIGRAVITY,
                    AGENT_CLI_Z_CODE,
                ):
                    command = install_conversation_approval(root, command.provider, command)
                elif command.provider == AGENT_CLI_DEEP_SEEK:
                    command = install_conversation_dsh_plugin(root, command, CONVERSATION_DSH_OBSERVER)
                if spec is not None and sb is not None:
                    try:
                        binary = await ensure_conversation_cli(proc_holder.get("ctx", proc_ctx), sb, command.provider, os.path.join(root, "home"))
                        command.argv[0] = binary
                    except Exception as exc:
                        raise ConversationWorkspaceSetupError(exc) from exc
                if sb is None:
                    found = shutil.which(command.argv[0])
                    if not found and os.path.isfile(command.argv[0]) and os.access(command.argv[0], os.X_OK):
                        found = command.argv[0]
                    if not found:
                        raise ValueError(
                            f"执行机器未安装 CLI {command.provider}：exec: {go_quote(command.argv[0])}: executable file not found in $PATH"
                        )
                    command.argv[0] = found
                cli_binary = command.argv[0]
                bind_sandbox = sb if sb is not None else _FallbackSandbox(os.path.join(root, "ws"))
                bind_workspace = os.path.join(root, "ws")
                if sb is not None:
                    getter = getattr(sb, "workspace", None)
                    bind_workspace = getter() if callable(getter) else str(getter or bind_workspace)
                login = runner_login_spec(command.provider)
                if req.command.runner_login and login is None:
                    raise ValueError("该 CLI 不支持使用执行机器的本机登录")
                local_env: dict[str, str] = {}
                if login is not None:
                    cleanup_login, local_env = prepare_conversation_runner_login(
                        root, login, req.command.runner_login, spec is not None and driver == "docker"
                    )
                    proc_holder["cleanup_login"] = cleanup_login
                    if req.command.runner_login:
                        command.credential_bindings = [
                            binding for binding in command.credential_bindings if binding != login.binding
                        ]
                        if command.provider == AGENT_CLI_ANTIGRAVITY and _agent_attr(command.agent_cli, "read_only", False):
                            settings = _go_json_text(
                                {"permissions": {"allow": ["mcp(*)"], "deny": ["command(*)", "write_file(*)", "read_url(*)"]}}
                            )
                            command.argv = insert_before_flag(command.argv, "-p", "--settings", settings)
                native_argv = list(command.argv)
                command = await bind_command(proc_ctx, bind_sandbox, bind_workspace, command, req.command.credentials)
                command.environment = _merge_env(command.environment, local_env or {})
                if command.provider == AGENT_CLI_Z_CODE:
                    command.argv = conversation_zcode_resume_argv(root, native_argv, command.argv)
                command.bindings_prepared = True
                if (
                    req.command.interactive
                    and spec is not None
                    and command.provider == "codebuddy"
                    and _value_after(native_argv, "--input-format") == "stream-json"
                    and _value_after(native_argv, "--output-format") == "stream-json"
                ):
                    proc.codebuddy = _CodeBuddyBackground()
                if _ctx_cancelled(proc_ctx):
                    raise asyncio.CancelledError()
                if spec is not None and sb is not None and hasattr(sb, "exec"):
                    try:
                        proc_holder["ctx"] = proc_ctx
                        result = sb.exec(proc_ctx, command, lambda event: proc.append_event(event))
                        if asyncio.iscoroutine(result):
                            await result
                        elif isinstance(result, tuple):
                            _out, run_err = result
                            if isinstance(run_err, BaseException):
                                raise run_err
                    finally:
                        pass
                    started = True
                    await finish(None, False)
                    return ConversationProcessResult(
                        root=root, working_dir=command.working_dir, id=process_id
                    )
                started = True
                await self._launch_subprocess(
                    proc_ctx,
                    proc,
                    root,
                    command,
                    req,
                    cli_binary,
                    spec,
                )
                return ConversationProcessResult(
                    root=root, working_dir=command.working_dir, id=process_id
                )
            finally:
                unlock()
        except BaseException as exc:
            setup_error = exc
            if not started:
                await finish(exc, True)
            raise
        finally:
            _ = setup_error

    async def _launch_subprocess(
        self,
        ctx: Any,
        proc: _ConversationProcess,
        root: str,
        command: CommandSpec,
        req: ConversationProcessRequest,
        cli_binary: str,
        spec: Any,
    ) -> None:
        from .project_credentials import project_credential_redactor, sandbox_command_environment

        profile = getattr(spec, "profile", None) if spec is not None else None
        if isinstance(profile, dict):
            profile_env = profile.get("environment")
        elif profile is not None:
            profile_env = getattr(profile, "environment", None)
        else:
            profile_env = None
        try:
            command = sandbox_command_environment(ctx, command, profile_env)
        except Exception as exc:
            raise ConversationWorkspaceSetupError(exc) from exc
        proc.redactor = project_credential_redactor(
            getattr(command, "project_credential_env", None) or {}
        )
        env = dict(os.environ)
        for key, value in (command.environment or {}).items():
            env[str(key)] = str(value)
        for key, value in (getattr(command, "project_credential_env", None) or {}).items():
            env[str(key)] = str(value)
        argv = list(command.argv)
        interactive = bool(req.command and req.command.interactive)
        try:
            sp = await asyncio.create_subprocess_exec(
                *argv,
                cwd=command.working_dir,
                env=env,
                stdin=asyncio.subprocess.PIPE if interactive else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=(os.name != "nt"),
                limit=4 << 20,
            )
        except (OSError, ValueError) as exc:
            raise ConversationWorkspaceSetupError(
                ValueError(f"start conversation process: {exc}")
            ) from exc
        proc.subprocess = sp
        proc.input = sp.stdin if interactive else None
        proc.last_poll = time.monotonic()
        proc._run_task = asyncio.create_task(self._run_process(proc, sp, command, req, ctx))

    async def _run_process(
        self,
        proc: _ConversationProcess,
        sp: asyncio.subprocess.Process,
        command: CommandSpec,
        req: ConversationProcessRequest,
        ctx: Any,
    ) -> None:
        run_err: BaseException | None = None
        stdout_buf = bytearray()
        stderr_buf = bytearray()

        async def pump(stream: asyncio.StreamReader | None, name: str, buffer: bytearray) -> None:
            if stream is None:
                return
            while True:
                try:
                    chunk = await stream.read(65536)
                except Exception:
                    break
                if not chunk:
                    for line in _line_splitter(buffer, b"", final=True):
                        await self._emit_line(proc, sp, name, line)
                    break
                for line in _line_splitter(buffer, chunk):
                    await self._emit_line(proc, sp, name, line)

        out_task = asyncio.create_task(pump(sp.stdout, "process.stdout", stdout_buf))
        err_task = asyncio.create_task(pump(sp.stderr, "process.stderr", stderr_buf))
        try:
            await asyncio.gather(out_task, err_task)
            code = await sp.wait()
            if code != 0 and not proc.stopping and not proc.terminal_stop:
                run_err = ValueError(f"exit status {code}")
        except asyncio.CancelledError:
            if not proc.stopping and not proc.terminal_stop:
                run_err = asyncio.CancelledError()
            with contextlib.suppress(Exception):
                if sp.returncode is None:
                    sp.terminate()
                    try:
                        await asyncio.wait_for(sp.wait(), timeout=2)
                    except TimeoutError:
                        sp.kill()
                        await sp.wait()
            raise
        finally:
            for task in (out_task, err_task):
                if not task.done():
                    task.cancel()
            with contextlib.suppress(Exception):
                await self._finish_process(proc, run_err, ctx)

    async def _emit_line(
        self,
        proc: _ConversationProcess,
        sp: asyncio.subprocess.Process,
        name: str,
        line: str,
    ) -> None:
        proc.append_event(_to_telemetry(name, line))
        if name != "process.stdout":
            return
        if proc.codebuddy is not None:
            if '"task_started"' in line:
                proc.codebuddy.started = True
            if '"type":"error"' in line or '"error"' in line and '"conversation found"' in line.lower():
                proc.codebuddy.drained = True
                await self._close_stdin(proc)
            if '"task_notification"' in line and ('"status":"completed"' in line or '"status":"failed"' in line or '"status":"error"' in line):
                proc.codebuddy.drained = True
                await self._close_stdin(proc)
            return
        if conversation_stdout_terminal(line) and not proc.terminal_seen:
            proc.terminal_seen = True
            if proc._terminal_task is None:
                proc._terminal_task = asyncio.create_task(self._stop_after_terminal(proc))

    async def _close_stdin(self, proc: _ConversationProcess) -> None:
        writer = proc.input
        if writer is None:
            return
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    async def _stop_after_terminal(self, proc: _ConversationProcess) -> None:
        try:
            await asyncio.sleep(CONVERSATION_TERMINAL_RESULT_DRAIN)
        except asyncio.CancelledError:
            return
        if proc.done:
            return
        proc.terminal_stop = True
        proc.stopping = True
        proc.cancel()
        sp = proc.subprocess
        if sp is not None and sp.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                sp.terminate()

    async def _finish_process(
        self, proc: _ConversationProcess, run_err: BaseException | None, ctx: Any
    ) -> None:
        # The start() shadow finish closure owns full cleanup; _run_process only
        # needs to mark completion. Delegate through the stored callback.
        callback = getattr(proc, "_finish_callback", None)
        if callback is not None:
            await callback(run_err, False)


def _value_after(argv: list[str], flag: str) -> str:
    for i in range(len(argv) - 1):
        if argv[i] == flag:
            return argv[i + 1]
    return ""


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, asyncio.Event):
        return ctx.is_set()
    for name in ("cancelled", "is_cancelled", "isCancelled"):
        method = getattr(ctx, name, None)
        if callable(method):
            try:
                return bool(method())
            except Exception:
                return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done()) and bool(getattr(ctx, "cancelled", lambda: False)())
        except Exception:
            return False
    return False


async def _wait_ctx(coro: Any, ctx: Any) -> Any:
    if ctx is None:
        return await coro
    if isinstance(ctx, asyncio.Event):
        main_task = asyncio.ensure_future(coro)
        wait_task = asyncio.ensure_future(ctx.wait())
        done, pending = await asyncio.wait(
            [main_task, wait_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if wait_task in done:
            raise asyncio.CancelledError()
        return main_task.result()
    return await coro


async def _wait_for_ctx(coro: Any, timeout: float, ctx: Any) -> Any:
    return await asyncio.wait_for(_wait_ctx(coro, ctx), timeout=timeout)


async def _python3_available() -> bool:
    exe = shutil.which("python3")
    if exe is None:
        return False
    try:
        sp = await asyncio.create_subprocess_exec(
            exe,
            "-c",
            "import json,urllib.request",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return (await sp.wait()) == 0
    except OSError:
        return False


async def start_conversation_relay(
    ctx: Any,
    token: str,
    forward: Callable[[Any, str, bytes], Any],
    docker: bool = False,
) -> tuple[str, Callable[[], None]]:
    host_bind = "0.0.0.0" if docker else "127.0.0.1"
    expected_path = "/internal/agent-tools/" + token + "/mcp"
    server_holder: dict[str, Any] = {}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return
        lines = header.decode("latin-1").split("\r\n")
        if not lines:
            writer.close()
            return
        parts = lines[0].split(" ")
        method = parts[0] if parts else ""
        path = parts[1] if len(parts) > 1 else ""
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0") or "0")
        data = await reader.readexactly(length) if length > 0 else b""
        if path != expected_path or method != "POST":
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\n\r\nnot found")
            await writer.drain()
            writer.close()
            return
        if len(data) > 4 << 20:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 15\r\n\r\ninvalid request")
            await writer.drain()
            writer.close()
            return
        accept = headers.get("accept", "")
        request_json: Any = None
        if "text/event-stream" in accept:
            try:
                request_json = json.loads(data.decode("utf-8"))
            except ValueError:
                request_json = None
            if (
                isinstance(request_json, dict)
                and request_json.get("method") == "tools/call"
                and request_json.get("id") is not None
                and request_json.get("id") != "null"
            ):
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n"
                    b": awaiting tool result\n"
                )
                await writer.drain()
                try:
                    result = forward(ctx, token, data)
                    if asyncio.iscoroutine(result):
                        result = await result
                except Exception:
                    writer.write(b"\nevent: message\ndata: {\"error\":\"gateway unavailable\"}\n\n")
                    await writer.drain()
                    writer.close()
                    return
                text = result.decode("utf-8") if isinstance(result, (bytes, bytearray)) else str(result)
                writer.write(("\nevent: message\ndata: " + text + "\n\n").encode("utf-8"))
                await writer.drain()
                writer.close()
                return
        try:
            result = forward(ctx, token, data)
            if asyncio.iscoroutine(result):
                result = await result
        except Exception:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 17\r\n\r\ngateway unavailable")
            await writer.drain()
            writer.close()
            return
        body = result if isinstance(result, (bytes, bytearray)) else str(result or "").encode("utf-8")
        if len(body) == 0:
            writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")
        else:
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\n\r\n"
                + body
            )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, host_bind, 0)
    server_holder["server"] = server
    port = server.sockets[0].getsockname()[1]
    host = "127.0.0.1"
    if docker:
        from .conversation_network import conversation_docker_access

        result = conversation_docker_access(ctx)
        if asyncio.iscoroutine(result):
            result = await result
        host = result[0]
    stopped = False

    def stop() -> None:
        nonlocal stopped
        if stopped:
            return
        stopped = True
        server.close()

    return f"http://{host}:{port}", stop


# Imported late to avoid an import cycle with conversation_approval helpers.

def go_quote(value: str) -> str:
    from hhcortex.gofmt import go_quote as _go_quote

    return _go_quote(value)