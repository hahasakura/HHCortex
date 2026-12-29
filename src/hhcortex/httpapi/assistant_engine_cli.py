"""Shared assistant CLI engine helpers."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gin_helpers as gh

ASSISTANT_ENGINE_CODEBUDDY = "codebuddy"
ASSISTANT_ENGINE_CODEX = "codex"
ASSISTANT_ENGINE_CLAUDE = "claude-code"
AGENT_CLI_ZCODE = "zcode"
ASSISTANT_CLI_GLOBAL_DIRS = ["/usr/local/bin", "/usr/bin"]
ASSISTANT_GENERATION_FAILED_MESSAGE = "AI 助手生成失败，请稍后重试"
CLAUDE_ASSISTANT_DISALLOWED_TOOLS = (
    "Bash,PowerShell,Monitor,Write,Edit,MultiEdit,NotebookEdit,WebFetch,WebSearch,KillShell,"
    "CronCreate,CronList,CronDelete,EnterWorktree,ExitWorktree,Workflow,ScheduleWakeup,"
    "DesignSync,RemoteTrigger,PushNotification"
)
CODEX_ASSISTANT_DISABLED_FEATURES = [
    "shell_tool",
    "unified_exec",
    "apply_patch_freeform",
    "multi_agent",
    "multi_agent_v2",
    "js_repl",
    "code_mode",
    "apps",
    "plugins",
    "memories",
    "image_generation",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "in_app_browser",
    "tool_suggest",
    "skill_search",
    "view_image",
    "goals",
    "collab",
    "sleep_tool",
    "worktrees",
]
CODEX_CONFIG_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
ASSISTANT_AUTH_FAILURE_RE = re.compile(
    r"unauthorized|invalid api key|invalid x-api-key|authentication_error|incorrect api key", re.IGNORECASE
)
AGENT_TOOL_SESSION_MCP_STARTUP_WAIT_SECONDS = 30
NATIVE_ASSISTANT_UNLIMITED_TURNS = "9007199254740991"
CLAUDE_LOGIN_MAX_INPUT_LINE = 8 << 20


def _label(engine: str) -> str:
    try:
        from .feature_model import assistant_engine_label

        return assistant_engine_label(engine)
    except Exception:
        return engine


def _installable(engine: str) -> bool:
    try:
        from hhcortex.runtime import cli_ondemand

        return bool(cli_ondemand.on_demand_installable(engine))
    except Exception:
        return engine in ("codex", "codebuddy", "claude-code", "opencode", "cursor", "agy", "kimi", "pi", "dsh")


def _is_agent_cli(kind: str) -> bool:
    try:
        from hhcortex.domain import user as user_domain

        fn = getattr(user_domain, "is_agent_cli_kind", None)
        if callable(fn):
            return bool(fn(kind))
    except Exception:
        pass
    return kind in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode")


def agent_cli_binary(kind: str) -> str:
    return "cursor-agent" if kind == "cursor" else kind


class AssistantCLIMissingError(Exception):
    def __init__(self, engine: str, binary: str = "") -> None:
        self.engine = engine
        self.binary = binary or engine
        super().__init__(self.message())

    def message(self) -> str:
        label = _label(self.engine)
        if _installable(self.engine):
            return f"{label}（{self.engine}）没有安装在当前服务器上。安装后即可在对话里使用。"
        if self.engine == AGENT_CLI_ZCODE:
            return (
                "当前平台服务器未检测到 ZCode CLI。请管理员安装官方 ZCode CLI 并将 zcode 加入 PATH；"
                "使用 Docker 工作区时，也需在工作区镜像中预装。"
            )
        return f"服务器没有安装 {label}（{self.binary}）。请联系管理员安装后再使用。"

    def english(self) -> str:
        label = _label(self.engine)
        if _installable(self.engine):
            return f"{label} ({self.engine}) is not installed on this server. Install it to use it in this conversation."
        if self.engine == AGENT_CLI_ZCODE:
            return (
                "ZCode CLI is not installed on this server. Ask an administrator to install the official CLI "
                "on the server and in any Docker workspace image you use."
            )
        return f"{label} ({self.binary}) is not installed on this server. Ask an administrator to install it."


assistantCLIMissingError = AssistantCLIMissingError


class AssistantCredentialError(Exception):
    def __init__(
        self,
        engine: str = "",
        status: int = 0,
        runner_login: bool = False,
        code_buddy_message: str = "",
    ) -> None:
        self.engine = engine
        self.status = status
        self.runner_login = runner_login
        self.code_buddy_message = code_buddy_message
        super().__init__(self.message())

    def message(self) -> str:
        label = _label(self.engine)
        if self.code_buddy_message:
            return self.code_buddy_message
        if self.status == 403:
            if self.runner_login:
                return f"{label} 模型服务拒绝访问（HTTP 403），请检查执行机器上登录账号的项目和模型权限"
            return f"{label} API Key 的请求被模型服务拒绝（HTTP 403），请检查项目和模型访问权限"
        if self.status == 401:
            return f"{label} API Key 鉴权失败（HTTP 401），请检查密钥和 Base URL"
        return f"{label} 拒绝了你的 API Key，请在「设置」里检查 {label} API Key 和 Base URL"

    def english(self) -> str:
        label = _label(self.engine)
        if self.runner_login:
            return (
                f"{label} rejected the credentials on the execution machine. Check the signed-in account's "
                "access to this project and model."
            )
        if self.status == 403:
            return (
                f"{label} API Key was denied access (HTTP 403). Check the account's project and model permissions."
            )
        if self.status == 401:
            return f"{label} API Key was rejected (HTTP 401). Check the key and Base URL."
        return f"{label} rejected your API Key. Check the {label} API Key and Base URL in personal settings."


assistantCredentialError = AssistantCredentialError


class AssistantEngineUnsupportedError(Exception):
    def __init__(self) -> None:
        super().__init__("此调用未启用 CLI 会话或单次模型调用模式")


class AssistantModelListAuthError(Exception):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class AssistantCLIInvocation:
    def __init__(self, **kwargs: Any) -> None:
        self.command: Any = kwargs.get("command")
        self.credentials: Any = kwargs.get("credentials")
        self.session_ref: str = kwargs.get("session_ref", kwargs.get("sessionRef", ""))
        self.translate: Any = kwargs.get("translate")
        self.resume_missing: bool = bool(
            kwargs.get("resume_missing", kwargs.get("resumeMissing", False))
        )
        self.finish: Any = kwargs.get("finish")

    @property
    def sessionRef(self) -> str:
        return self.session_ref

    @sessionRef.setter
    def sessionRef(self, value: str) -> None:
        self.session_ref = value

    @property
    def resumeMissing(self) -> bool:
        return self.resume_missing

    @resumeMissing.setter
    def resumeMissing(self, value: bool) -> None:
        self.resume_missing = bool(value)


@dataclass
class AssistantEngineInvocationOpts:
    bin: str = ""
    root: str = ""
    config: str = ""
    prompt: str = ""
    model: str = ""
    effort: str = ""
    session_id: str = ""
    system_prompt: str = ""
    image_paths: list[str] = field(default_factory=list)
    image_input: bool = False
    resume: bool = False
    workspace: bool = False
    runner_login: bool = False
    review_only: bool = False
    report_only: bool = False
    user: Any = None


def assistant_engine_config_dir(engine: str) -> str:
    if engine == ASSISTANT_ENGINE_CODEX:
        return ".codex"
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return ".claude"
    return ".codebuddy"


def _file_executable(path: str) -> bool:
    try:
        return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)
    except OSError:
        return False


def resolve_assistant_engine_bin(engine: str) -> str:
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        for name in ("codebuddy",):
            path = shutil.which(name)
            if path:
                return path
        try:
            from hhcortex.runtime import cli_ondemand

            path, ok = cli_ondemand.on_demand_cli_path(engine)
            if ok:
                return path
        except Exception:
            pass
        raise AssistantCLIMissingError(engine, "codebuddy")
    binary, override, managed = "codex", "AGENTFLOW_CODEX_BIN", "codex"
    if engine == ASSISTANT_ENGINE_CLAUDE:
        binary, override, managed = "claude", "AGENTFLOW_CLAUDE_BIN", "claude-code"
    elif _is_agent_cli(engine):
        binary = agent_cli_binary(engine)
        override = "AGENTFLOW_" + engine.upper().replace("-", "_") + "_BIN"
        managed = engine
    path = (os.environ.get(override, "") or "").strip()
    if path and _file_executable(path):
        return path
    root = (os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT", "") or "").strip()
    if root:
        try:
            from hhcortex.runtime import managed_cli

            read_fn = getattr(managed_cli, "read_inventory", None)
            if callable(read_fn):
                inventory = read_fn(root)
                binary_for = getattr(inventory, "binary_for", None)
                if callable(binary_for):
                    value, ok = binary_for(managed)
                    if ok and value:
                        return str(value)
        except Exception:
            pass
    found = shutil.which(binary)
    if found:
        return found
    home = os.path.expanduser("~") or "/root"
    candidates = [os.path.join(home, ".local", "bin", binary)]
    candidates.extend(os.path.join(directory, binary) for directory in ASSISTANT_CLI_GLOBAL_DIRS)
    for candidate in candidates:
        if _file_executable(candidate):
            return candidate
    try:
        from hhcortex.runtime import cli_ondemand

        found, ok = cli_ondemand.on_demand_cli_path(engine)
        if ok:
            return found
    except Exception:
        pass
    raise AssistantCLIMissingError(engine, binary)


resolveAssistantEngineBin = resolve_assistant_engine_bin


def assistant_runner_login_error(engine: str) -> Exception:
    return RuntimeError(f"执行机器上的 {_label(engine)} 本机登录态无效或已过期，请检查 Runner 账户的 CLI 登录")


def assistant_http_status(text: str) -> int:
    try:
        from .assistant_diagnostic_evidence import assistant_http_status as status_fn

        return int(status_fn(text or ""))
    except Exception:
        match = re.search(r"(?:HTTP\s*)?\b([45]\d\d)\b", text or "", re.IGNORECASE)
        return int(match.group(1)) if match else 0


def assistant_auth_failure_text(text: str) -> bool:
    status = assistant_http_status(text)
    if status != 0:
        return status in (401, 403)
    return bool(ASSISTANT_AUTH_FAILURE_RE.search(text or ""))


def assistant_auth_failure(engine: str, runner_login: bool, text: str) -> Exception:
    status = assistant_http_status(text)
    if runner_login and status != 403:
        return assistant_runner_login_error(engine)
    return AssistantCredentialError(engine=engine, status=status, runner_login=runner_login)


def code_buddy_auth_failure(user: Any, text: str) -> Exception:
    status = assistant_http_status(text)
    if status == 0:
        return assistant_auth_failure(ASSISTANT_ENGINE_CODEBUDDY, False, text)
    message = ""
    try:
        from hhcortex.runtime import codebuddy_credentials

        fn = getattr(codebuddy_credentials, "code_buddy_credential_rejection_message", None)
        if callable(fn):
            message = str(fn(user, status))
    except Exception:
        pass
    return AssistantCredentialError(
        engine=ASSISTANT_ENGINE_CODEBUDDY, status=status, code_buddy_message=message
    )


def assistant_claude_session_id(session_id: str) -> str:
    digest = bytearray(hashlib.sha256(("agentflow-assistant/" + session_id).encode("utf-8")).digest())
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    value = bytes(digest[:16]).hex()
    return value[0:8] + "-" + value[8:12] + "-" + value[12:16] + "-" + value[16:20] + "-" + value[20:32]


def _go_json(value: Any) -> str:
    try:
        from .assistant_engine_codex import codex_line

        return codex_line(value)
    except Exception:
        text = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return (
            text.replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )


def _write_mode_file(path: str, data: bytes, mode: int = 0o600) -> None:
    with open(path, "wb") as handle:
        handle.write(data)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _append_native_args(argv: list[str], args: list[str]) -> list[str]:
    for index, arg in enumerate(argv):
        if arg == "--":
            return [*argv[:index], *args, *argv[index:]]
    return [*argv, *args]


def _new_command_spec(**kwargs: Any) -> Any:
    try:
        from hhcortex.runtime.core import CommandSpec

        return CommandSpec(**kwargs)
    except Exception:
        from types import SimpleNamespace

        return SimpleNamespace(
            argv=list(kwargs.get("argv") or []),
            provider=kwargs.get("provider", ""),
            credential_bindings=list(kwargs.get("credential_bindings") or []),
            stdin=kwargs.get("stdin"),
            environment={},
        )


def read_assistant_mcp_servers(path: str) -> dict[str, dict[str, Any]]:
    raw = Path(path).read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError(f"invalid MCP config {path}")
    servers = data.get("mcpServers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise TypeError(f"invalid MCP servers in {path}")
    out: dict[str, dict[str, Any]] = {}
    for ident, server in servers.items():
        if not isinstance(server, dict):
            raise TypeError(f"invalid MCP server {ident}")
        out[str(ident)] = dict(server)
    return out


def with_assistant_stream_input(
    command: Any, prompt: str, image_paths: list[str], frame_limit: int
) -> Any:
    from .assistant_conversation_attachments import assistant_stream_image_input

    input_buffer = assistant_stream_image_input(prompt, image_paths)
    positional = list(getattr(command, "argv", None) or [])
    # Replace the positional prompt while preserving the delimiter.
    command.argv = _append_native_args(positional[: max(0, len(positional) - 1)], ["--input-format", "stream-json"])
    command.stdin = input_buffer
    if frame_limit == 0:
        return command
    limited = assistantLimitedImageInput(
        input_buffer.getvalue(), limit=frame_limit, prompt=prompt, positional=positional
    )
    command.stdin = limited
    return limited.fit(command, "", "")


class assistantLimitedImageInput(io.BytesIO):
    """Stdin frame buffer that keeps a managed Claude login bridge under its line limit."""

    def __init__(
        self,
        data: bytes = b"",
        limit: int = 0,
        prompt: str = "",
        positional: list[str] | None = None,
    ) -> None:
        super().__init__(bytes(data))
        self.limit = limit
        self.prompt = prompt
        self.positional = list(positional or [])

    def fit(self, command: Any, source: str = "", target: str = "") -> Any:
        delta = len(target.encode("utf-8")) - len(source.encode("utf-8"))
        source_bytes = source.encode("utf-8")

        def remapped_size(data: bytes) -> int:
            if source == "" or target == "" or delta == 0:
                return len(data)
            return len(data) + data.count(source_bytes) * delta

        if remapped_size(self.getvalue()) < self.limit:
            return command
        try:
            from hhcortex.runtime.provider import prompt_fits_argv
        except Exception:
            prompt_fits_argv = lambda count: count <= (96 << 10)
        # The prompt includes the staged paths, so the CLI can read the images.
        if prompt_fits_argv(remapped_size(self.prompt.encode("utf-8"))):
            command.argv = list(self.positional)
            command.stdin = None
            return command
        # Large prompts still need stream-json on stdin for the login bridge.
        from .assistant_conversation_attachments import assistant_stream_image_input

        text = assistant_stream_image_input(self.prompt, [])
        text_bytes = text.getvalue()
        if remapped_size(text_bytes) >= self.limit:
            raise ValueError("Claude Code 输入超过限制")
        command.stdin = io.BytesIO(text_bytes)
        return command


def _prompt_on_stdin(command: Any, prompt: str) -> Any:
    try:
        from hhcortex.runtime.provider import prompt_on_stdin

        return prompt_on_stdin(command, prompt)
    except Exception:
        return command


def _with_claude_bypass_accepted(command: Any) -> Any:
    method = getattr(command, "with_claude_bypass_accepted", None)
    if callable(method):
        return method()
    if getattr(command, "provider", "") != "claude-code":
        return command
    env = dict(getattr(command, "environment", None) or {})
    env["IS_SANDBOX"] = "1"
    try:
        command.environment = env
    except Exception:
        pass
    return command


def _new_run_credentials(**kwargs: Any) -> Any:
    try:
        from hhcortex.runtime.core import RunCredentials

        return RunCredentials(**kwargs)
    except Exception:
        from types import SimpleNamespace

        return SimpleNamespace(**kwargs)


def prepare_assistant_claude_invocation(o: AssistantEngineInvocationOpts) -> AssistantCLIInvocation:
    servers = read_assistant_mcp_servers(o.config)
    # Claude Code rejects CodeBuddy's per-tool defer_loading extension.
    for server in servers.values():
        server.pop("tools", None)
    root = str(o.root or "")
    mcp_path = os.path.join(root, "claude-mcp.json")
    settings_path = os.path.join(root, "claude-settings.json")
    mcp = _go_json({"mcpServers": servers})
    settings_doc: dict[str, Any] = (
        {"permissions": {"deny": CLAUDE_ASSISTANT_DISALLOWED_TOOLS.split(",")}}
        if not o.workspace
        else {}
    )
    settings = _go_json(settings_doc)
    _write_mode_file(mcp_path, mcp.encode("utf-8"), 0o600)
    _write_mode_file(settings_path, settings.encode("utf-8"), 0o600)
    session_id = assistant_claude_session_id(o.session_id)
    max_turns = NATIVE_ASSISTANT_UNLIMITED_TURNS
    try:
        from .agent_tool_native import NATIVE_ASSISTANT_UNLIMITED_TURNS as runtime_unlimited

        max_turns = str(runtime_unlimited)
    except Exception:
        pass
    setting_sources = "user"
    if o.review_only:
        max_turns = "1"
        setting_sources = ""
    argv = [
        o.bin,
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--max-turns",
        max_turns,
        "--system-prompt",
        o.system_prompt,
        "--mcp-config",
        mcp_path,
        "--strict-mcp-config",
        "--settings",
        settings_path,
        "--setting-sources",
        setting_sources,
        "--permission-mode",
        "bypassPermissions",
    ]
    if o.model:
        argv.extend(["--model", o.model])
    if not o.workspace:
        argv.extend(["--disallowedTools", CLAUDE_ASSISTANT_DISALLOWED_TOOLS])
    effort = (o.effort or "").strip()
    if effort:
        argv.extend(["--effort", effort])
    if o.review_only or o.report_only:
        argv.extend(["--tools", "", "--no-session-persistence"])
    if o.resume:
        argv.extend(["--resume", session_id])
    else:
        argv.extend(["--session-id", session_id])
    # --disallowedTools is variadic: end option parsing before the prompt.
    argv.extend(["--", o.prompt])
    try:
        from hhcortex.runtime.core import BIND_CLAUDE_CODE
    except Exception:
        BIND_CLAUDE_CODE = "claude-code"
    command = _new_command_spec(
        argv=argv,
        provider=ASSISTANT_ENGINE_CLAUDE,
        credential_bindings=[BIND_CLAUDE_CODE],
    )
    if o.image_paths:
        frame_limit = 0
        if o.runner_login:
            try:
                from hhcortex.runtime.runner_login_claude import (
                    CLAUDE_LOGIN_MAX_INPUT_LINE as runtime_limit,
                )

                frame_limit = int(runtime_limit)
            except Exception:
                frame_limit = CLAUDE_LOGIN_MAX_INPUT_LINE
        command = with_assistant_stream_input(command, o.prompt, list(o.image_paths), frame_limit)
    command = _prompt_on_stdin(command, o.prompt)
    return AssistantCLIInvocation(
        command=_with_claude_bypass_accepted(command),
        credentials=_new_run_credentials(claude_code=o.user),
        session_ref=session_id,
    )


def _go_sprint(value: Any) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def codex_assistant_guard_args(guard_path: str, subagents: bool) -> list[str]:
    command = "python3 " + gh.go_quote(guard_path)
    if subagents:
        try:
            from .assistant_subagents import SUBAGENT_BLOCKED_TOOLS

            blocked = " ".join(SUBAGENT_BLOCKED_TOOLS)
        except Exception:
            blocked = ""
        command += " allow-subagents " + blocked
    hook = 'hooks.PreToolUse=[{hooks=[{type="command",command=' + gh.go_quote(command) + ",timeout=5}]}]"
    return ["-c", "features.hooks=true", "-c", hook]


def codex_assistant_mcp_args(servers: dict[str, dict[str, Any]]) -> list[str]:
    ids = sorted(
        server_id
        for server_id in servers
        if CODEX_CONFIG_KEY_RE.fullmatch(str(server_id))
    )
    args: list[str] = []
    for server_id in ids:
        server = servers[server_id]
        prefix = f"mcp_servers.{server_id}."
        url = server.get("url")
        if isinstance(url, str) and url.strip():
            args.extend(["-c", prefix + "url=" + gh.go_quote(url)])
        else:
            command = server.get("command")
            if isinstance(command, str) and command.strip():
                args.extend(["-c", prefix + "command=" + gh.go_quote(command)])
                raw_args = server.get("args")
                if isinstance(raw_args, list) and raw_args:
                    parts = [gh.go_quote(_go_sprint(value)) for value in raw_args]
                    args.extend(["-c", prefix + "args=[" + ",".join(parts) + "]"])
            else:
                continue
        args.extend(
            [
                "-c",
                prefix
                + "startup_timeout_sec="
                + str(int(AGENT_TOOL_SESSION_MCP_STARTUP_WAIT_SECONDS)),
                "-c",
                prefix + "tool_timeout_sec=600",
                "-c",
                prefix + 'default_tools_approval_mode="approve"',
            ]
        )
    return args


_codex_threads_lock = threading.Lock()


def codex_threads_path(root: str) -> str:
    return os.path.join(root, "codex-threads.json")


def read_codex_thread(root: str, session_id: str) -> str:
    with _codex_threads_lock:
        threads: dict[str, str] = {}
        try:
            raw = json.loads(Path(codex_threads_path(root)).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                threads = {str(k): v for k, v in raw.items() if isinstance(v, str)}
        except Exception:
            pass
        return threads.get(session_id, "")


def write_codex_thread(root: str, session_id: str, thread_id: str) -> None:
    with _codex_threads_lock:
        threads: dict[str, str] = {}
        try:
            raw = json.loads(Path(codex_threads_path(root)).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                threads = {str(k): v for k, v in raw.items() if isinstance(v, str)}
        except Exception:
            pass
        threads[session_id] = thread_id
        data = _go_json(threads).encode("utf-8")
        _write_mode_file(codex_threads_path(root), data, 0o600)


def assistant_engine_models(ctx: Any, user: Any, engine: str, runner_login: bool = False) -> tuple[list[Any], bool]:
    from .assistant_models import assistant_models_for_engine

    return assistant_models_for_engine(ctx, user, engine, runner_login)


def discover_assistant_engine_models(
    ctx: Any, engine: str, anthropic: bool, api_key: str, base_url: str
) -> tuple[list[Any], Exception | None]:
    from .assistant_engines import discover_assistant_engine_models as discover

    try:
        return discover(ctx, engine, anthropic, api_key, base_url), None
    except Exception as exc:
        return [], exc


def on_demand_installable(engine: str) -> bool:
    return _installable(engine)


class AssistantEngineCliMixin:
    """Engine CLI helper mixin."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "AGENT_CLI_ZCODE",
    "ASSISTANT_ENGINE_CLAUDE",
    "ASSISTANT_ENGINE_CODEBUDDY",
    "ASSISTANT_ENGINE_CODEX",
    "AssistantCLIInvocation",
    "AssistantCLIMissingError",
    "AssistantCredentialError",
    "AssistantEngineCliMixin",
    "AssistantEngineInvocationOpts",
    "AssistantEngineUnsupportedError",
    "AssistantModelListAuthError",
    "assistant_auth_failure",
    "assistant_auth_failure_text",
    "assistant_claude_session_id",
    "assistant_engine_config_dir",
    "assistant_engine_models",
    "assistant_runner_login_error",
    "code_buddy_auth_failure",
    "codex_assistant_guard_args",
    "codex_assistant_mcp_args",
    "codex_threads_path",
    "discover_assistant_engine_models",
    "on_demand_installable",
    "read_assistant_mcp_servers",
    "read_codex_thread",
    "register_routes",
    "resolve_assistant_engine_bin",
    "write_codex_thread",
]