"""Agent CLI provider for headless agent CLIs."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain import user as domain_user

from .agent_cli import (
    AGENT_CLI_ANTIGRAVITY,
    AGENT_CLI_CURSOR,
    AGENT_CLI_DEEP_SEEK,
    AGENT_CLI_KIMI,
    AGENT_CLI_OPEN_CODE,
    AGENT_CLI_PI,
    AGENT_CLI_Z_CODE,
    AgentCLIOptions,
    agent_cli_binary,
    workspace_agent_cli_home,
    write_agent_cli_mcp_config,
)
from .agent_cli_opencode import OPEN_CODE_RUN_ARGS
from .agent_cli_zcode import ZCODE_CHAT_DISALLOWED_TOOLS, ZCODE_SOP_DISALLOWED_TOOLS
from .conversation_assets import CONVERSATION_PROMPT_INPUT_DIR, conversation_text_chunk_len
from .core import (
    BIND_AGENT_CLI,
    BIND_GIT,
    BIND_MCP,
    CommandSpec,
    SandboxRequirements,
)
from .cursor_models import cursor_model_id
from .identifier import safe_id
from .materialize import ensure_control_directory, mcp_config_entries
from .protocol import PROTOCOL_TRANSLATED
from .provider import (
    MAX_ARGV_PROMPT_BYTES,
    BaseProvider,
    positional_prompt,
    prompt_fits_argv,
)

KIMI_CHAT_DISALLOWED_TOOLS = [
    "Bash",
    "Edit",
    "Write",
    "FetchURL",
    "WebSearch",
    "Agent",
    "AgentSwarm",
    "CronCreate",
    "CronDelete",
    "CronList",
    "TaskOutput",
    "TaskStop",
    "WaitFor",
]


def agent_cli_private_home_key(kind: str, agent_id: str) -> str:
    return safe_id(kind + "-" + agent_id)


AgentCLIPrivateHomeKey = agent_cli_private_home_key


def agent_cli_native_system_prompt(kind: str) -> bool:
    return kind == AGENT_CLI_OPEN_CODE or kind == AGENT_CLI_PI


AgentCLINativeSystemPrompt = agent_cli_native_system_prompt


def agent_cli_task_prompt(system: str, system_file: str, task: str) -> str:
    system = (system or "").strip()
    if system == "":
        return task
    if len(system.encode("utf-8")) + len((task or "").encode("utf-8")) > MAX_ARGV_PROMPT_BYTES and system_file != "":
        return (
            "先完整阅读并严格遵守 `"
            + system_file
            + "` 中的系统指令，然后完成下面的任务。\n\n"
            + task
        )
    return "<system_instructions>\n" + system + "\n</system_instructions>\n\n" + task


AgentCLITaskPrompt = agent_cli_task_prompt


def new_agent_cli_session_id() -> str:
    raw = bytearray(secrets.token_bytes(16))
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    h = raw.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


NewAgentCLISessionID = new_agent_cli_session_id


def _split_agy_model_effort(model: str) -> tuple[str, str]:
    for level in domain_user.ExecutorEffortLevels[AGENT_CLI_ANTIGRAVITY]:
        suffix = "-" + level
        if model.endswith(suffix):
            return model[: -len(suffix)], level
    return model, ""


def _agy_claude_family(model: str) -> str:
    base, _ = _split_agy_model_effort(model)
    if base in ("claude-opus-5-5", "claude-sonnet-5-5"):
        return base
    return ""


def agy_model_efforts(model: str) -> list[str] | None:
    model, _ = _split_agy_model_effort((model or "").strip())
    if model in ("gemini-4-neon", "gemini-4-hydrogen"):
        return ["low", "medium", "high", "xhigh"]
    if model in (
        "gemini-4-carbon",
        "gemini-4-argon",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
    ):
        return ["low", "medium", "high"]
    if model in ("gemini-3.1-pro", "gemini-3.1-pro-preview"):
        return ["low", "high"]
    if model.startswith("gemini-") and not model.startswith("gemini-pro-orchestrator"):
        return list(domain_user.ExecutorEffortLevels[AGENT_CLI_ANTIGRAVITY])
    return None


AgyModelEfforts = agy_model_efforts


def agy_account_model_efforts(model: str) -> list[str] | None:
    if _agy_claude_family(model) != "":
        return ["low", "medium", "high", "max"]
    return agy_model_efforts(model)


AgyAccountModelEfforts = agy_account_model_efforts


def agy_model_for_effort(model: str, effort: str) -> str:
    if effort == "":
        return model
    base, existing = _split_agy_model_effort(model)
    if existing != "":
        return base + "-" + effort
    return model


AgyModelForEffort = agy_model_for_effort


def write_kimi_conversation_agent(path: str, system_prompt: str, read_only: bool) -> None:
    body = (system_prompt or "").strip()
    if body == "":
        body = "You are the AgentFlow assistant."
    denied = ""
    if read_only:
        denied = ", ".join(KIMI_CHAT_DISALLOWED_TOOLS)
    content = (
        "---\n"
        "name: agentflow-chat\n"
        "description: 慧核 AI 对话\n"
        'subagents: ["*"]\n'
        "disallowedTools: ["
        + denied
        + "]\n"
        "---\n"
        + body
        + "\n"
    )
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content.encode("utf-8"))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


WriteKimiConversationAgent = write_kimi_conversation_agent


def write_kimi_chat_agent(path: str, system_prompt: str) -> None:
    write_kimi_conversation_agent(path, system_prompt, True)


WriteKimiChatAgent = write_kimi_chat_agent


@dataclass
class agent_cli_command_options:
    binary: str = ""
    model: str = ""
    effort: str = ""
    resume: str = ""
    prompt: str = ""
    image_paths: list[str] = field(default_factory=list)
    image_input: bool = False
    system_prompt: str = ""
    system_prompt_file: str = ""
    extra: list[str] = field(default_factory=list)
    chat: bool = False
    workspace: bool = False
    runner_login: bool = False
    agent_file: str = ""
    cursor_acp: bool = False


AgentCLICommandOptions = agent_cli_command_options


class agent_cli_conversation_input:
    def __init__(self, root: str = "") -> None:
        self.root = root
        self.acp_prompt: str | None = None
        self.dir = ""
        self.paths: list[str] = []
        self.prompt_file = ""

    @property
    def ACPPrompt(self) -> str | None:
        return self.acp_prompt

    @ACPPrompt.setter
    def ACPPrompt(self, value: str | None) -> None:
        self.acp_prompt = value

    def close(self) -> None:
        if self.dir != "":
            shutil.rmtree(self.dir, ignore_errors=True)

    Close = close

    def stage_text(self, prompt: str, limit: int) -> None:
        parent = os.path.join(self.root, CONVERSATION_PROMPT_INPUT_DIR)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="turn-", dir=parent)
        while len(prompt) > 0:
            end = conversation_text_chunk_len(prompt, limit, self.root)
            if end <= 0:
                end = len(prompt)
            path = os.path.join(self.dir, "prompt-" + str(len(self.paths) + 1) + ".md")
            with open(path, "wb") as handle:
                handle.write(prompt[:end].encode("utf-8"))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self.paths.append(path)
            prompt = prompt[end:]

    stageText = stage_text


AgentCLIConversationInput = agent_cli_conversation_input


def _option_get(options: Any, name: str, default: Any = None) -> Any:
    if options is None:
        return default
    return getattr(options, name, default)


def agent_cli_prompt_input(
    kind: str,
    prompt: str,
    input_state: agent_cli_conversation_input | None,
    cursor_acp: bool,
) -> tuple[list[str], Any, BaseException | None]:
    long = not prompt_fits_argv(len((prompt or "").encode("utf-8")))
    if kind == AGENT_CLI_CURSOR and input_state is not None and (long or cursor_acp):
        input_state.acp_prompt = prompt
        return ["acp"], None, None
    if long:
        if kind in (AGENT_CLI_OPEN_CODE, AGENT_CLI_PI, AGENT_CLI_DEEP_SEEK):
            return [], _StringReader(prompt), None
        if kind == AGENT_CLI_ANTIGRAVITY:
            if input_state is not None:
                message = _go_json_marshal(
                    {"event": "user", "message": {"content": prompt}}
                ).encode("utf-8") + b"\n"
                return ["--input-format", "stream-json"], _BytesReader(message), None
        elif kind == AGENT_CLI_Z_CODE:
            if input_state is not None:
                try:
                    input_state.stage_text(prompt, 16 << 10)
                except OSError as exc:
                    return [], None, exc
                args = [
                    "--prompt",
                    "The text attachments contain the user request in order. Respond to the full request.",
                ]
                for path in input_state.paths:
                    args.extend(["--attach", path])
                return args, None, None
        elif kind == AGENT_CLI_KIMI and input_state is not None:
            try:
                input_state.stage_text(prompt, len((prompt or "").encode("utf-8")))
            except OSError as exc:
                return [], None, exc
            input_state.prompt_file = input_state.paths[0]
            return (
                ["-p", "The <user_request> block contains the original user request. Respond to it."],
                None,
                None,
            )
    if kind in (AGENT_CLI_ANTIGRAVITY, AGENT_CLI_KIMI):
        return ["-p", prompt], None, None
    if kind == AGENT_CLI_Z_CODE:
        return ["--prompt", prompt], None, None
    return [prompt], None, None


AgentCLIPromptInput = agent_cli_prompt_input


class _StringReader:
    def __init__(self, text: str) -> None:
        self._data = (text or "").encode("utf-8")
        self._closed = False

    async def read(self, n: int = -1) -> bytes:
        if self._closed or not self._data:
            return b""
        if n is None or n < 0:
            out, self._data = self._data, b""
            return out
        out, self._data = self._data[:n], self._data[n:]
        return out

    def readline(self, size: int = -1) -> bytes:
        if self._closed or not self._data:
            return b""
        index = self._data.find(b"\n")
        end = len(self._data) if index < 0 else index + 1
        if size is not None and size >= 0:
            end = min(end, size)
        out, self._data = self._data[:end], self._data[end:]
        return out

    def close(self) -> None:
        self._closed = True


class _BytesReader(_StringReader):
    def __init__(self, data: bytes) -> None:
        super().__init__("")
        self._data = bytes(data)


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _go_json_marshal_raw_map(value: Any) -> str:
    """Encode a one-level mapping as compact JSON with sorted keys."""
    return _go_json_marshal(value)


def agent_cli_command(
    kind: str,
    options: Any,
    input_state: agent_cli_conversation_input | None = None,
) -> CommandSpec:
    binary = str(_option_get(options, "binary", "") or "").strip()
    if binary == "":
        binary = agent_cli_binary(kind)
    model = str(_option_get(options, "model", "") or "").strip()
    effort = str(_option_get(options, "effort", "") or "").strip()
    resume = str(_option_get(options, "resume", "") or "").strip()
    prompt = str(_option_get(options, "prompt", "") or "")
    image_paths = list(_option_get(options, "image_paths", None) or [])
    image_input = bool(_option_get(options, "image_input", False))
    system_prompt = str(_option_get(options, "system_prompt", "") or "")
    system_prompt_file = str(_option_get(options, "system_prompt_file", "") or "")
    extra = list(_option_get(options, "extra", None) or [])
    chat = bool(_option_get(options, "chat", False))
    workspace = bool(_option_get(options, "workspace", False))
    runner_login = bool(_option_get(options, "runner_login", False))
    agent_file = str(_option_get(options, "agent_file", "") or "")
    cursor_acp = bool(_option_get(options, "cursor_acp", False))

    inline = not agent_cli_native_system_prompt(kind) and not (chat and kind == AGENT_CLI_KIMI)
    if inline and not (chat and resume != ""):
        prompt = agent_cli_task_prompt(system_prompt, system_prompt_file, prompt)
    prompt_args, stdin, err = agent_cli_prompt_input(kind, prompt, input_state, cursor_acp)
    if err is not None:
        raise err
    acp = input_state is not None and input_state.acp_prompt is not None
    read_only = chat and not workspace
    cli_options = AgentCLIOptions(model=model, effort=effort, prompt_file="")
    cli_options.read_only = read_only
    if input_state is not None:
        cli_options.prompt_file = input_state.prompt_file
    if kind in (AGENT_CLI_OPEN_CODE, AGENT_CLI_PI, AGENT_CLI_KIMI, AGENT_CLI_DEEP_SEEK):
        cli_options.image_input = image_input or len(image_paths) > 0
    argv: list[str]
    if kind == AGENT_CLI_OPEN_CODE:
        argv = [binary, *OPEN_CODE_RUN_ARGS]
        if model != "":
            argv.extend(["-m", "agentflow/" + model])
        if resume != "":
            argv.extend(["-s", resume])
        if effort != "":
            argv.extend(["--variant", effort])
        cli_options.system_prompt_file = system_prompt_file
        argv.extend(extra)
        if len(image_paths) > 0:
            for path in image_paths:
                argv.extend(["--file", path])
            argv.append("--")
        argv.extend(prompt_args)
    elif kind == AGENT_CLI_CURSOR:
        if acp:
            argv = [binary, "--trust", "--force", "--approve-mcps"]
        else:
            argv = [
                binary,
                "-p",
                "--output-format",
                "stream-json",
                "--stream-partial-output",
                "--trust",
                "--force",
                "--approve-mcps",
            ]
        if model != "":
            argv.extend(["--model", cursor_model_id(model, effort, None)])
        if resume != "" and not acp:
            argv.extend(["--resume", resume])
        argv.extend(extra)
        argv.extend(prompt_args)
    elif kind == AGENT_CLI_ANTIGRAVITY:
        argv = [
            binary,
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        family = _agy_claude_family(model)
        account_efforts = agy_account_model_efforts(family) if family != "" else None
        if (
            runner_login
            and family != ""
            and account_efforts is not None
            and effort in account_efforts
        ):
            model = family + "-" + effort
            effort = ""
        if model != "" and agy_model_efforts(model) is None:
            effort = ""
        if model != "":
            argv.extend(["--model", agy_model_for_effort(model, effort)])
        if effort != "":
            argv.extend(["--effort", effort])
        if resume != "":
            argv.extend(["--conversation", resume])
        argv.extend(extra)
        argv.extend(prompt_args)
    elif kind == AGENT_CLI_KIMI:
        argv = [binary, "--output-format", "stream-json"]
        if resume != "":
            argv.extend(["-S", resume])
        if agent_file != "" and resume == "":
            argv.extend(["--agent-file", agent_file])
        argv.extend(extra)
        argv.extend(prompt_args)
    elif kind == AGENT_CLI_PI:
        session = resume
        if session == "":
            session = new_agent_cli_session_id()
        argv = [binary, "--mode", "json", "--session-id", session]
        if model != "":
            argv.extend(["--model", "agentflow/" + model])
        if effort != "":
            argv.extend(["--thinking", effort])
        if system_prompt_file != "":
            argv.extend(["--append-system-prompt", system_prompt_file])
        if chat:
            tools = "read,codemode"
            if workspace:
                tools = "read,bash,edit,write,codemode"
            argv.extend(["--tools", tools])
        if read_only:
            argv.extend(["--exclude-tools", "bash,edit,write"])
        argv.extend(extra)
        if len(image_paths) > 0:
            for path in image_paths:
                argv.append("@" + path)
        argv.extend(prompt_args)
    elif kind == AGENT_CLI_DEEP_SEEK:
        mode = "danger-full-access"
        if read_only:
            mode = "read-only"
        argv = [
            binary,
            "--profile",
            "headless",
            "--json",
            "--permission-mode",
            mode,
            "--approval-policy",
            "never",
        ]
        if resume != "":
            argv.extend(["--session-id", resume])
        argv.extend(extra)
        argv.extend(prompt_args)
    elif kind == AGENT_CLI_Z_CODE:
        disallowed = ZCODE_SOP_DISALLOWED_TOOLS
        if read_only:
            disallowed = ZCODE_CHAT_DISALLOWED_TOOLS
        argv = [binary, *prompt_args]
        argv.extend(
            [
                "--output-format",
                "stream-json",
                "--mode",
                "yolo",
                "--no-color",
                "--disallowed-tools",
                disallowed,
            ]
        )
        if resume != "":
            argv.extend(["--resume", resume])
        for path in image_paths:
            argv.extend(["--attach", path])
        argv.extend(extra)
    else:
        argv = [binary, *extra, *prompt_args]
    return CommandSpec(argv=argv, stdin=stdin, provider=kind, agent_cli=cli_options)


AgentCLICommand = agent_cli_command


def stage_agent_cli_conversation_command(
    root: str, kind: str, options: Any
) -> tuple[CommandSpec, agent_cli_conversation_input]:
    input_state = agent_cli_conversation_input(root)
    try:
        command = agent_cli_command(kind, options, input_state)
    except Exception:
        input_state.close()
        raise
    return command, input_state


StageAgentCLIConversationCommand = stage_agent_cli_conversation_command


class agent_cli_provider(BaseProvider):
    def __init__(self, kind: str) -> None:
        super().__init__(kind=kind, parser=PROTOCOL_TRANSLATED, adapter="agent-cli-stream-v1")
        self._kind = kind

    def kind(self) -> str:
        return self._kind

    Kind = kind

    def materialize(self, ctx: Any) -> None:
        entries = mcp_config_entries(list(getattr(ctx, "mcp_servers", None) or []))
        name = agent_cli_private_home_key(self.kind(), str(getattr(ctx, "agent_id", "") or ""))
        workspace = str(getattr(ctx, "workspace", "") or "")
        ensure_control_directory(workspace, "private-home", name)
        write_agent_cli_mcp_config(
            self.kind(), workspace_agent_cli_home(workspace, name), entries, None
        )
        compiled = ctx.compiled
        content = getattr(ctx, "content", b"")
        if isinstance(content, bytes):
            compiled.system_prompt = content.decode("utf-8", errors="replace")
        else:
            compiled.system_prompt = str(content or "")

    Materialize = materialize

    def prepare(self, inv: Any) -> CommandSpec:
        compiled = inv.compiled
        agent_root = str(getattr(compiled, "agent_root", "") or "")
        system_file = ""
        if agent_root != "":
            system_file = os.path.join(agent_root, "agent-system.md").replace(os.sep, "/")
        options = inv.options
        resolved = agent_cli_command_options(
            binary=str(getattr(inv.executor, "binary", "") or ""),
            model=str(getattr(inv.executor, "model", "") or ""),
            effort=str(getattr(inv.executor, "effort", "") or ""),
            resume=str(getattr(options, "resume_session_id", "") or ""),
            prompt=positional_prompt(inv),
            system_prompt=str(getattr(compiled, "system_prompt", "") or ""),
            system_prompt_file=system_file,
            extra=list(getattr(inv.executor, "args", None) or []),
            runner_login=bool(getattr(options, "runner_login", False)),
        )
        command = agent_cli_command(self.kind(), resolved, None)
        command.credential_bindings = [BIND_AGENT_CLI, BIND_GIT, BIND_MCP]
        command.private_home = True
        command.private_home_key = agent_cli_private_home_key(
            self.kind(), str(getattr(compiled, "agent_id", "") or "")
        )
        return command

    Prepare = prepare

    def sandbox_requirements(self) -> SandboxRequirements:
        return SandboxRequirements(private_home=True)

    SandboxRequirements = sandbox_requirements


def new_agent_cli_provider(kind: str) -> agent_cli_provider:
    return agent_cli_provider(kind)


newAgentCLIProvider = new_agent_cli_provider


__all__ = [
    "AGENT_CLI_CURSOR",
    "KIMI_CHAT_DISALLOWED_TOOLS",
    "AgentCLICommand",
    "AgentCLICommandOptions",
    "AgentCLIConversationInput",
    "AgentCLITaskPrompt",
    "AgyAccountModelEfforts",
    "AgyModelEfforts",
    "AgyModelForEffort",
    "WriteKimiChatAgent",
    "WriteKimiConversationAgent",
    "agent_cli_command",
    "agent_cli_command_options",
    "agent_cli_conversation_input",
    "agent_cli_native_system_prompt",
    "agent_cli_private_home_key",
    "agent_cli_prompt_input",
    "agent_cli_provider",
    "agent_cli_task_prompt",
    "agy_account_model_efforts",
    "agy_model_efforts",
    "agy_model_for_effort",
    "new_agent_cli_provider",
    "new_agent_cli_session_id",
    "stage_agent_cli_conversation_command",
    "write_kimi_chat_agent",
    "write_kimi_conversation_agent",
]