"""Agent CLI command construction and execution helpers."""

from __future__ import annotations

import base64
import json
import os
import re
import stat as stat_module
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from urllib.parse import urlsplit

from .. import domain
from ..gofmt import go_quote
from .agent_cli_zcode import (
    ZCODE_CONFIG_PATH,
    ZCODE_HOST_ENV,
    apply_z_code_credential,
    zcode_mcp_server,
)

# Agent CLIs beyond CodeBuddy / Codex / Claude Code.
AGENT_CLI_OPEN_CODE = "opencode"
AGENT_CLI_CURSOR = "cursor"
AGENT_CLI_ANTIGRAVITY = "agy"
AGENT_CLI_KIMI = "kimi"
AGENT_CLI_PI = "pi"
AGENT_CLI_DEEP_SEEK = "dsh"
AGENT_CLI_Z_CODE = "zcode"

AGENT_CLI_KINDS = domain.user.AgentCLIExecutorKinds


def is_agent_cli(kind: str) -> bool:
    return domain.user.is_agent_cli_kind(kind)


AGENT_CLI_PROTOCOL_CHAT = domain.user.AgentCLIProtocolChat
AGENT_CLI_PROTOCOL_RESPONSES = domain.user.AgentCLIProtocolResponses
AGENT_CLI_PROTOCOL_MESSAGES = domain.user.AgentCLIProtocolMessages
AGENT_CLI_PROTOCOL_GEMINI = domain.user.AgentCLIProtocolGemini


def agent_cli_protocols(kind: str) -> list[str]:
    return domain.user.AgentCLIProtocolOptions.get(kind, [])


def agent_cli_protocol(kind: str, protocol: str) -> str:
    return domain.user.normalize_agent_cli_protocol(kind, protocol)


def agent_cli_needs_base_url(kind: str, protocol: str) -> bool:
    if kind in (AGENT_CLI_OPEN_CODE, AGENT_CLI_PI):
        return True
    if kind == AGENT_CLI_ANTIGRAVITY:
        return agent_cli_protocol(kind, protocol) == AGENT_CLI_PROTOCOL_CHAT
    return False


def agent_cli_requires_explicit_model(kind: str) -> bool:
    return is_agent_cli(kind) and not agent_cli_model_optional(kind, "")


def agent_cli_model_optional(kind: str, base_url: str) -> bool:
    if kind in (AGENT_CLI_CURSOR, AGENT_CLI_Z_CODE):
        # ZCode resolves an unset model itself (apply_z_code_credential).
        return True
    if kind in (AGENT_CLI_ANTIGRAVITY, AGENT_CLI_DEEP_SEEK):
        return base_url == ""
    return False


@dataclass
class AgentCLIOptions:
    approval_command: str = ""
    model: str = ""
    effort: str = ""
    system_prompt_file: str = ""
    prompt_file: str = ""
    read_only: bool = False
    image_input: bool = False


AGENT_CLI_KEY_ENV = "AGENTFLOW_CLI_API_KEY"
KIMI_THINKING_EFFORT_ENV = "KIMI_MODEL_THINKING_EFFORT"

# Cleared for every child: these variables would select the host's own login,
# key, gateway or configuration directory.
AGENT_CLI_HOST_ENV = [
    AGENT_CLI_KEY_ENV,
    "CURSOR_API_KEY",
    "CURSOR_AUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "GEMINI_BASE_URL",
    "AGY_ADC_AUTH",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GEMINI_HOME",
    "AGY_ACP_FORCE_FILE_STORAGE",
    "AGY_LLM_GATEWAY_URL",
    "AGY_LLM_GATEWAY_API_KEY",
    "AGY_LLM_GATEWAY_WIRE_PROTOCOL",
    "AGY_LLM_GATEWAY_MODELS",
    "DEEPSEEK_API_KEY",
    "DSH_HOME",
    "MOONSHOT_API_KEY",
    "KIMI_API_KEY",
    "KIMI_BASE_URL",
    "KIMI_CODE_HOME",
    "KIMI_MODEL_NAME",
    "KIMI_MODEL_API_KEY",
    "KIMI_MODEL_BASE_URL",
    "KIMI_MODEL_PROVIDER_TYPE",
    KIMI_THINKING_EFFORT_ENV,
    "OPENCODE_CONFIG",
    "OPENCODE_CONFIG_CONTENT",
    "OPENCODE_CONFIG_DIR",
    "PI_CODING_AGENT_DIR",
    "ZCODE_DATA_BASE_DIR",
    "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE",
    *ZCODE_HOST_ENV,
]

# HOME-relative files an agent CLI reads its MCP servers from.
AGENT_CLI_MCP_PATHS = {
    AGENT_CLI_OPEN_CODE: ".config/opencode/opencode.json",
    AGENT_CLI_CURSOR: ".cursor/mcp.json",
    AGENT_CLI_ANTIGRAVITY: ".gemini/config/mcp_config.json",
    AGENT_CLI_KIMI: ".kimi-code/mcp.json",
    AGENT_CLI_PI: ".pi/agent/mcp.json",
    AGENT_CLI_DEEP_SEEK: ".dsh/agentflow-mcp.json",
    AGENT_CLI_Z_CODE: ZCODE_CONFIG_PATH,
}


@dataclass
class AgentCLIMCPOptions:
    read_only: bool = False
    subagent_blocked_tools: list[str] = field(default_factory=list)


DSH_SERVER_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")

# agyChatPermissions are the Antigravity deny rules of AI 对话.
AGY_CHAT_PERMISSIONS = {
    "allow": ["mcp(*)"],
    "deny": ["command(*)", "write_file(*)", "read_url(*)"],
}

AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS = "AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS"
CONVERSATION_DEEP_SEEK_ROLE_PATCH = "home/.dsh/hhcortex-roles/patch.json"
DSH_OFFICIAL_DEFAULT_MODEL = "deepseek-flash"
ZHIPU_FLASH_CONTEXT = 131072


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for char, escape in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(char, escape)
    return text


def _go_json_marshal_indent(value: Any, indent: str = "  ") -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=len(indent))
    for char, escape in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(char, escape)
    return text


def _load_embedded_module(name: str) -> bytes:
    candidates = [
        Path(__file__).resolve().with_name(name),
        Path(__file__).resolve().parents[3] / "internal" / "runtime" / name,
    ]
    for candidate in candidates:
        try:
            return candidate.read_bytes()
        except OSError:
            continue
    return b""


def _module_url(name: str) -> str:
    return "data:text/javascript;base64," + base64.b64encode(_load_embedded_module(name)).decode("ascii")


DSH_REASONING_MODULE = _load_embedded_module("dsh_reasoning.mjs")
DSH_REASONING_MODULE_URL = "data:text/javascript;base64," + base64.b64encode(DSH_REASONING_MODULE).decode("ascii")
DSH_PROJECT_CREDENTIAL_MODULE = _load_embedded_module("dsh_project_credentials.mjs")
DSH_PROJECT_CREDENTIAL_MODULE_URL = "data:text/javascript;base64," + base64.b64encode(
    DSH_PROJECT_CREDENTIAL_MODULE
).decode("ascii")
DSH_SUBAGENT_TOOL_POLICY = _load_embedded_module("dsh_subagent_tool_policy.mjs")
DSH_SUBAGENT_TOOL_POLICY_URL = "data:text/javascript;base64," + base64.b64encode(DSH_SUBAGENT_TOOL_POLICY).decode(
    "ascii"
)


def _is_local_path(path: str) -> bool:
    if path == "" or path == "." or os.path.isabs(path):
        return False
    drive, _ = os.path.splitdrive(path)
    if drive:
        return False
    parts = path.replace("\\", "/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _clean(path: str) -> str:
    return os.path.normpath(path)


def _lstat(path: str) -> os.stat_result:
    return os.lstat(path)


def _ensure_directory_nofollow(path: str, mode: int = 0o700) -> None:
    try:
        info = _lstat(path)
    except FileNotFoundError:
        os.mkdir(path, mode)
        return
    if stat_module.S_ISLNK(info.st_mode):
        raise OSError(f"not a directory: {path}")
    if not stat_module.S_ISDIR(info.st_mode):
        raise OSError(f"not a directory: {path}")


class _AgentCLIRoot:
    """A validated HOME root: relative operations never leave the directory."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _full(self, rel: str) -> str:
        rel = rel.replace("\\", "/")
        if not _is_local_path(rel):
            raise ValueError(f"invalid relative path {go_quote(rel)}")
        current = self.path
        for element in rel.split("/"):
            current = os.path.join(current, element)
            try:
                info = _lstat(current)
            except FileNotFoundError:
                continue
            if stat_module.S_ISLNK(info.st_mode):
                raise OSError(f"symlink: {current}")
        return current

    def mkdir_all(self, rel: str, mode: int = 0o700) -> None:
        rel = rel.replace("\\", "/")
        if not _is_local_path(rel):
            raise ValueError(f"invalid relative path {go_quote(rel)}")
        current = self.path
        for element in rel.split("/"):
            current = os.path.join(current, element)
            _ensure_directory_nofollow(current, mode)

    def write_file(self, rel: str, data: bytes, mode: int = 0o600) -> None:
        full = self._full(rel)
        try:
            info = _lstat(full)
        except FileNotFoundError:
            info = None
        if info is not None and (
            stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode)
        ):
            raise OSError(f"not a regular file: {full}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(full, flags, mode)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        try:
            os.chmod(full, mode)
        except OSError:
            pass

    def stat(self, rel: str) -> os.stat_result:
        return os.stat(self._full(rel), follow_symlinks=False)

    def lstat(self, rel: str) -> os.stat_result:
        return os.lstat(self._full(rel))

    def read_file(self, rel: str) -> bytes:
        full = self._full(rel)
        with open(full, "rb") as handle:
            return handle.read()


@dataclass
class AgentCLIHome:
    base: str = ""
    rel: str = ""

    def path(self) -> str:
        return os.path.join(self.base, self.rel)

    def with_rel(self, rel: str) -> AgentCLIHome:
        return AgentCLIHome(self.base, rel)


def host_agent_cli_home(home: str) -> AgentCLIHome:
    cleaned = _clean(home)
    return AgentCLIHome(base=os.path.dirname(cleaned), rel=os.path.basename(cleaned))


def workspace_agent_cli_home(workspace: str, name: str) -> AgentCLIHome:
    return AgentCLIHome(base=workspace, rel=os.path.join(".agentflow", "private-home", name))


def open_agent_cli_home(home: AgentCLIHome) -> _AgentCLIRoot:
    rel = _clean(home.rel)
    if home.base.strip() == "" or rel == "." or not _is_local_path(rel):
        raise ValueError(f"invalid agent CLI home: {home.path()}")
    os.makedirs(home.base, 0o700, exist_ok=True)
    current = ""
    for element in rel.split(os.sep):
        current = os.path.join(current, element)
        try:
            _ensure_directory_nofollow(os.path.join(home.base, current), 0o700)
        except OSError as exc:
            raise OSError(f"agent CLI home is not a real directory: {home.path()}: {exc}") from exc
    full = os.path.join(home.base, rel)
    try:
        info = _lstat(full)
        if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
            raise OSError(f"agent CLI home is not a real directory: {home.path()}: not a directory")
    except FileNotFoundError:
        raise OSError(f"agent CLI home is not a real directory: {home.path()}: not a directory") from None
    # A component may have been swapped for a symlink after the checks.
    try:
        opened = os.stat(full)
    except OSError as exc:
        raise OSError(f"agent CLI home changed while opening: {home.path()}") from exc
    if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
        raise OSError(f"agent CLI home changed while opening: {home.path()}")
    return _AgentCLIRoot(full)


def write_agent_cli_file(home: AgentCLIHome, rel: str, data: bytes) -> None:
    rel = _clean(rel.replace("\\", "/"))
    if not _is_local_path(rel) or os.path.isabs(rel) or rel.startswith(".."):
        raise ValueError(f"invalid agent CLI file path {go_quote(rel)}")
    with open_agent_cli_home(home) as root:
        directory = os.path.dirname(rel)
        if directory not in (".", ""):
            root.mkdir_all(directory, 0o700)
        root.write_file(rel, data, 0o600)


def open_code_mcp_server(entry: dict[str, Any]) -> dict[str, Any]:
    url = entry.get("url")
    if isinstance(url, str) and url != "":
        server: dict[str, Any] = {"type": "remote", "url": url, "enabled": True, "timeout": 600000}
        if entry.get("headers") is not None:
            server["headers"] = entry["headers"]
        return server
    command, _ = (entry.get("command"), None)
    if not isinstance(command, str):
        command = ""
    argv: list[Any] = [command]
    args = entry.get("args")
    if isinstance(args, (list, tuple)):
        argv.extend(args)
    server = {"type": "local", "command": argv, "enabled": True, "timeout": 600000}
    if entry.get("env") is not None:
        server["environment"] = entry["env"]
    return server


def deep_seek_mcp_insert(entry_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    name = DSH_SERVER_NAME_RE.sub("_", entry_id)
    if len(name) > 32:
        name = name[:32]
    config: dict[str, Any] = {"serverName": name, "toolCallTimeoutMs": 600000}
    url = entry.get("url")
    if isinstance(url, str) and url != "":
        config["transport"], config["url"] = "streamable-http", url
        if entry.get("headers") is not None:
            config["headers"] = entry["headers"]
    else:
        command = entry.get("command")
        config["transport"], config["command"] = "stdio", command
        for key in ("args", "env", "cwd"):
            if entry.get(key) is not None:
                config[key] = entry[key]
    return {"id": "agentflow-mcp-" + name, "name": "@deepseek-ai/dsh-mcp-client", "config": config}


def write_agent_cli_mcp_config(
    kind: str,
    home: AgentCLIHome,
    entries: dict[str, Any],
    options: AgentCLIMCPOptions | None = None,
) -> None:
    if options is None:
        options = AgentCLIMCPOptions()
    if kind not in AGENT_CLI_MCP_PATHS:
        raise ValueError(f"unknown agent CLI {go_quote(kind)}")
    rel = AGENT_CLI_MCP_PATHS[kind]
    ids = sorted(entries.keys())
    servers: dict[str, Any] = {}
    dsh_inserts: list[Any] = []
    for entry_id in ids:
        entry = entries[entry_id]
        if not isinstance(entry, dict):
            continue
        url = entry.get("url") if isinstance(entry.get("url"), str) else ""
        command = entry.get("command") if isinstance(entry.get("command"), str) else ""
        headers = entry.get("headers")
        if kind == AGENT_CLI_OPEN_CODE and (url != "" or command != ""):
            servers[entry_id] = open_code_mcp_server(entry)
        elif kind == AGENT_CLI_Z_CODE and (url != "" or command != ""):
            servers[entry_id] = zcode_mcp_server(entry)
        elif kind == AGENT_CLI_DEEP_SEEK and (url != "" or command != ""):
            dsh_inserts.append(deep_seek_mcp_insert(entry_id, entry))
        elif url != "":
            key = "serverUrl" if kind == AGENT_CLI_ANTIGRAVITY else "url"
            server: dict[str, Any] = {key: url}
            if headers is not None:
                server["headers"] = headers
            servers[entry_id] = server
        elif command != "":
            server = {"command": command}
            for key in ("args", "env", "cwd"):
                value = entry.get(key)
                if value is not None and not (key == "cwd" and kind in (AGENT_CLI_CURSOR, AGENT_CLI_ANTIGRAVITY)):
                    server[key] = value
            servers[entry_id] = server
        if kind == AGENT_CLI_KIMI:
            server = servers.get(entry_id)
            if isinstance(server, dict):
                server["toolTimeoutMs"] = 600000
    if kind == AGENT_CLI_OPEN_CODE:
        permission: dict[str, Any] = {
            "edit": "allow",
            "bash": "allow",
            "webfetch": "allow",
            "external_directory": "allow",
            "doom_loop": "allow",
        }
        if options.read_only:
            permission = {
                "edit": "deny",
                "bash": "deny",
                "webfetch": "deny",
                "websearch": "deny",
                "external_directory": "deny",
                "task": "deny",
            }
        document: Any = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": servers,
            "permission": permission,
            "autoupdate": False,
            "share": "disabled",
        }
    elif kind == AGENT_CLI_DEEP_SEEK:
        if len(options.subagent_blocked_tools) > 0:
            dsh_inserts.append(
                {
                    "id": "hhcortex-subagent-tool-policy",
                    "name": DSH_SUBAGENT_TOOL_POLICY_URL,
                    "config": {"subagentBlockedTools": options.subagent_blocked_tools},
                }
            )
        if len(dsh_inserts) == 0:
            document = []
        else:
            document = [{"insert": dsh_inserts}]
    elif kind == AGENT_CLI_Z_CODE:
        document = {"features": {"mcp": True}, "mcp": {"servers": servers}}
    else:
        document = {"mcpServers": servers}
    data = _go_json_marshal_indent(document).encode("utf-8")
    if kind == AGENT_CLI_CURSOR:
        deny: list[str] = []
        if options.read_only:
            deny = ["Shell(**)", "Write(**)", "Delete(**)", "WebFetch(*)"]
        config = _go_json_marshal(
            {"version": 1, "permissions": {"allow": [], "deny": deny}}
        ).encode("utf-8")
        write_agent_cli_file(home, ".cursor/cli-config.json", config)
    write_agent_cli_file(home, rel, data)


def _attr(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _cred_models(cred: Any) -> list[Any]:
    models = _attr(cred, "models", None)
    return list(models) if models else []


def _prepare_antigravity_login_cleanup(home: AgentCLIHome) -> None:
    try:
        from .conversation_runner_login import prepare_runner_login, runner_login_spec
    except Exception:
        login_home = home.with_rel(os.path.join(home.rel, ".gemini", "antigravity-cli"))
        with open_agent_cli_home(login_home) as root:
            try:
                os.unlink(os.path.join(root.path, "antigravity-oauth-token"))
            except FileNotFoundError:
                pass
        return
    login = runner_login_spec(AGENT_CLI_ANTIGRAVITY)
    if login is None:
        return
    prepare_runner_login(home, login, False)


def apply_agent_cli_credential(
    kind: str,
    cred: Any,
    options: AgentCLIOptions,
    home: AgentCLIHome,
    home_env: str,
    argv: list[str],
) -> tuple[list[str], dict[str, str]]:
    """Write the credential-dependent model config of an agent CLI into home.

    The key itself stays in the environment; configuration files only name
    the variable.
    """
    key = str(_attr(cred, "api_key", _attr(cred, "apiKey", "")) or "").strip()
    if key == "":
        raise ValueError(f"需求责任人未配置 {agent_cli_label(kind)} API Key，请在个人配置中配置")
    base_url = str(_attr(cred, "base_url", _attr(cred, "baseUrl", "")) or "").strip().rstrip("/")
    protocol = agent_cli_protocol(kind, str(_attr(cred, "protocol", "") or ""))
    if kind == AGENT_CLI_ANTIGRAVITY:
        if protocol == AGENT_CLI_PROTOCOL_GEMINI:
            raw_base = str(_attr(cred, "base_url", _attr(cred, "baseUrl", "")) or "")
            base_url = domain.user.normalize_antigravity_gemini_base_url(raw_base)
        # A crashed account-login invocation may leave a credential copy.
        # API-key execution must not retain or inherit that account.
        _prepare_antigravity_login_cleanup(home)
    if base_url == "" and agent_cli_needs_base_url(kind, protocol):
        raise ValueError(f"{agent_cli_label(kind)} 需要在个人配置中填写 Base URL")
    model = options.model.strip()
    if kind == AGENT_CLI_DEEP_SEEK and (model == "default" or model == AGENT_CLI_DEEP_SEEK + ":default"):
        model = ""
    if model == "" and not agent_cli_model_optional(kind, base_url):
        raise ValueError(f"{agent_cli_label(kind)} 需要指定模型")
    home_env = home_env.replace("\\", "/")
    try:
        from ..managedcli.providers import auto_update_environment

        env = dict(auto_update_environment(kind) or {})
    except Exception:
        env = {}
    if kind == AGENT_CLI_OPEN_CODE:
        npm = {
            AGENT_CLI_PROTOCOL_CHAT: "@ai-sdk/openai-compatible",
            AGENT_CLI_PROTOCOL_RESPONSES: "@ai-sdk/openai",
            AGENT_CLI_PROTOCOL_MESSAGES: "@ai-sdk/anthropic",
        }.get(protocol)
        endpoint = base_url
        if protocol == AGENT_CLI_PROTOCOL_MESSAGES and not endpoint.endswith("/v1"):
            endpoint += "/v1"
        model_config: dict[str, Any] = {"name": model}
        if options.image_input:
            model_config["attachment"] = True
            model_config["modalities"] = {"input": ["text", "image"], "output": ["text"]}
        output_limit, ok = zhipu_flash_output_limit(base_url, protocol, model)
        if ok:
            model_config["limit"] = {"context": ZHIPU_FLASH_CONTEXT, "output": output_limit}
        config: dict[str, Any] = {
            "provider": {
                "agentflow": {
                    "npm": npm,
                    "name": "AgentFlow",
                    "options": {"baseURL": endpoint, "apiKey": "{env:" + AGENT_CLI_KEY_ENV + "}"},
                    "models": {model: model_config},
                }
            },
            "model": "agentflow/" + model,
            "autoupdate": False,
            "share": "disabled",
        }
        prompt = options.system_prompt_file.strip()
        if prompt != "":
            config["instructions"] = [prompt]
        env[AGENT_CLI_KEY_ENV] = key
        env["OPENCODE_CONFIG_CONTENT"] = _go_json_marshal(config)
    elif kind == AGENT_CLI_CURSOR:
        env["CURSOR_API_KEY"] = key
        if model != "":
            argv = with_cursor_model_arg(argv, cursor_model_id(model, options.effort, _cred_models(cred)))
    elif kind == AGENT_CLI_ANTIGRAVITY:
        settings: dict[str, Any] = {}
        if protocol == AGENT_CLI_PROTOCOL_CHAT:
            env["AGY_LLM_GATEWAY_URL"] = base_url
            env["AGY_LLM_GATEWAY_API_KEY"] = key
            env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] = "openai"
            env["AGY_LLM_GATEWAY_MODELS"] = model
        else:
            settings["modelProvider"] = "gemini"
            env["GEMINI_API_KEY"] = key
            if base_url != "":
                env["GOOGLE_GEMINI_BASE_URL"] = base_url
                env["GEMINI_BASE_URL"] = base_url
        data = _go_json_marshal(settings).encode("utf-8")
        write_agent_cli_file(home, ".gemini/antigravity-cli/settings.json", data)
        if options.read_only:
            settings["permissions"] = AGY_CHAT_PERMISSIONS
            inline = _go_json_marshal(settings)
            argv = insert_before_flag(argv, "-p", "--settings", inline)
    elif kind == AGENT_CLI_KIMI:
        provider_type = {
            AGENT_CLI_PROTOCOL_CHAT: "openai",
            AGENT_CLI_PROTOCOL_RESPONSES: "openai_responses",
            AGENT_CLI_PROTOCOL_MESSAGES: "anthropic",
        }.get(protocol, "")
        lines = ['default_model = "agentflow"', "", "[providers.agentflow]"]
        if base_url == "":
            lines.append('type = "kimi"')
        else:
            lines.append("type = " + go_quote(provider_type))
            lines.append("base_url = " + go_quote(base_url))
        lines.extend(
            [
                "api_key_env = " + go_quote(AGENT_CLI_KEY_ENV),
                "",
                "[models.agentflow]",
                'provider = "agentflow"',
                "model = " + go_quote(model),
                "max_context_size = 262144",
            ]
        )
        effort = options.effort.strip()
        domain.user.validate_agent_effort(effort, kind)
        if effort != "":
            if base_url != "":
                raise ValueError(f"{agent_cli_label(kind)} 的第三方网关使用默认思考强度")
            native_effort = effort
            if effort == "none":
                native_effort = "off"
            elif effort == "thinking":
                native_effort = "on"
            env[KIMI_THINKING_EFFORT_ENV] = native_effort
        capabilities = '["thinking", "tool_use"]'
        if options.image_input:
            capabilities = '["thinking", "tool_use", "image_in"]'
        lines.extend(["capabilities = " + capabilities, ""])
        hook = options.approval_command
        if hook != "":
            lines.extend(
                [
                    "[[hooks]]",
                    'event = "PreToolUse"',
                    "command = " + go_quote(hook),
                    "timeout = 600",
                    "",
                ]
            )
        path = options.prompt_file
        if path != "":
            load = (
                "{ printf '%s\\n' '<user_request>'; cat -- "
                + shell_single_quote(path)
                + " && printf '\\n%s\\n' '</user_request>'; } || exit 2"
            )
            lines.extend(
                [
                    "[[hooks]]",
                    'event = "UserPromptSubmit"',
                    "command = " + go_quote(load),
                    "timeout = 10",
                    "",
                ]
            )
        write_agent_cli_file(home, ".kimi-code/config.toml", "\n".join(lines).encode("utf-8"))
        env[AGENT_CLI_KEY_ENV] = key
        env["KIMI_CODE_HOME"] = home_env + "/.kimi-code"
        env["KIMI_DISABLE_TELEMETRY"] = "1"
    elif kind == AGENT_CLI_PI:
        api = agent_cli_pi_api(protocol)
        model_config = {"id": model, "reasoning": True}
        if options.image_input:
            model_config["input"] = ["text", "image"]
        models = _go_json_marshal_indent(
            {
                "providers": {
                    "agentflow": {
                        "baseUrl": base_url,
                        "api": api,
                        "apiKey": "$" + AGENT_CLI_KEY_ENV,
                        "models": [model_config],
                    }
                }
            }
        ).encode("utf-8")
        write_agent_cli_file(home, ".pi/agent/models.json", models)
        env[AGENT_CLI_KEY_ENV] = key
        env["PI_CODING_AGENT_DIR"] = home_env + "/.pi/agent"
    elif kind == AGENT_CLI_DEEP_SEEK:
        return apply_deep_seek_credential(home, home_env, key, base_url, protocol, model, options, argv)
    elif kind == AGENT_CLI_Z_CODE:
        bound, zcode_env, _err = apply_z_code_credential(
            home, home_env, key, base_url, protocol, model, options.effort.strip(), argv
        )
        return bound, zcode_env
    else:
        raise ValueError(f"unknown agent CLI {go_quote(kind)}")
    return argv, env


def shell_single_quote(value: str) -> str:
    try:
        from .sandbox_environment import shell_single_quote as cross_lane

        return cross_lane(value)
    except Exception:
        return "'" + value.replace("'", "'\"'\"'") + "'"


def agent_cli_pi_api(protocol: str) -> str:
    return {
        AGENT_CLI_PROTOCOL_CHAT: "openai-completions",
        AGENT_CLI_PROTOCOL_RESPONSES: "openai-responses",
        AGENT_CLI_PROTOCOL_MESSAGES: "anthropic-messages",
    }.get(protocol, "")


def dsh_gateway_model_efforts(base_url: str, model: str) -> list[str] | None:
    if model == "glm-5.3-flash":
        try:
            parsed = urlsplit(base_url)
            hostname = parsed.hostname or ""
        except ValueError:
            parsed = None
            hostname = ""
        if (
            parsed is not None
            and parsed.scheme == "https"
            and hostname.casefold() == "open.bigmodel.cn"
            and parsed.path.rstrip("/") == "/api/paas/v4"
        ):
            return ["low", "high", "max"]
    return None


def zhipu_flash_output_limit(base_url: str, protocol: str, model: str) -> tuple[int, bool]:
    try:
        endpoint = urlsplit(base_url)
        hostname = endpoint.hostname or ""
    except ValueError:
        return 0, False
    if endpoint.scheme != "https" or hostname.casefold() != "open.bigmodel.cn" or protocol != AGENT_CLI_PROTOCOL_CHAT:
        return 0, False
    limits = {
        "glm-4-flash-250414": 16384,
        "glm-z1-flash": 32768,
        "glm-4.5-flash": 98304,
    }
    limit = limits.get(model.lower())
    if limit is None:
        return 0, False
    return limit, True


def apply_deep_seek_credential(
    home: AgentCLIHome,
    home_env: str,
    key: str,
    base_url: str,
    protocol: str,
    model: str,
    options: AgentCLIOptions,
    argv: list[str],
) -> tuple[list[str], dict[str, str]]:
    env = {AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS: ""}
    patch: list[Any] = [
        {
            "insert": [
                {"id": "hhcortex-reasoning-stream", "name": DSH_REASONING_MODULE_URL},
                {"id": "hhcortex-project-credentials", "name": DSH_PROJECT_CREDENTIAL_MODULE_URL},
            ]
        }
    ]
    if options.read_only:
        # Platform turns use the MCP gateway. Shell commands run in a workspace.
        patch.append({"id": "tool-bash", "disabled": True})
        patch.append({"id": "tool-pwsh", "disabled": True})
    effort = options.effort.strip()
    selection: dict[str, Any] = {}
    if base_url == "" and model == "" and (effort != "" or "--session-id" in argv):
        model = DSH_OFFICIAL_DEFAULT_MODEL
    deep_seek_model = model == DSH_OFFICIAL_DEFAULT_MODEL or model == "deepseek-v4-pro"
    if base_url == "" and deep_seek_model and effort == "":
        effort = "high"
    if effort == "none" and protocol == AGENT_CLI_PROTOCOL_CHAT and dsh_gateway_model_efforts(base_url, model) is not None:
        effort = ""
    if effort != "":
        domain.user.validate_agent_effort(effort, AGENT_CLI_DEEP_SEEK)
        if effort == "none":
            effort = "off"
        selection["reasoningEffort"] = effort
    if base_url == "" or (deep_seek_model and protocol == AGENT_CLI_PROTOCOL_MESSAGES and effort != ""):
        env["DEEPSEEK_API_KEY"] = key
        if base_url != "":
            patch.append({"id": "llm-deepseek", "config": {"baseURL": base_url}})
        if model != "":
            selection["provider"] = "deepseek-official"
            selection["model"] = model
    else:
        api = agent_cli_pi_api(protocol)
        env[AGENT_CLI_KEY_ENV] = key
        provider = "agentflow"
        model_config: dict[str, Any] = {"id": model}
        output_limit, ok = zhipu_flash_output_limit(base_url, protocol, model)
        if ok:
            model_config["maxTokens"] = output_limit
        if options.image_input:
            model_config["input"] = ["text", "image"]
        if effort != "":
            provider = "agentflow-reasoning"
            model_config["reasoningEfforts"] = {"off": None, "low": "low", "high": "high", "max": "max"}
            if api == "openai-completions" and deep_seek_model:
                model_config["compat"] = {"thinkingFormat": "deepseek"}
            levels = dsh_gateway_model_efforts(base_url, model)
            if api == "openai-completions" and levels is not None:
                if effort not in levels:
                    raise ValueError(f"{model} 不支持所选思考强度 {go_quote(effort)}")
                model_config["reasoningEfforts"] = {level: level for level in levels}
                model_config["compat"] = {"thinkingFormat": "zai", "supportsReasoningEffort": True}
        patch.append(
            {
                "id": "llm-pi-ai",
                "config": {
                    "providers": {
                        provider: {
                            "displayName": "AgentFlow",
                            "apiKeyEnv": AGENT_CLI_KEY_ENV,
                            "api": api,
                            "baseURL": base_url,
                            "models": [model_config],
                        }
                    }
                },
            }
        )
        selection["provider"] = provider
        selection["model"] = model
    if len(selection) > 0:
        patch.append({"id": "agent-default-model", "config": selection})
    data = _go_json_marshal_indent(patch).encode("utf-8")
    write_agent_cli_file(home, ".dsh/agentflow-model.json", data)
    env["DSH_HOME"] = home_env + "/.dsh"
    # Launcher flags precede the profile's own arguments.
    if len(argv) < 3:
        raise ValueError("invalid DeepSeek Harness invocation")
    patches = ["--patch", home_env + "/.dsh/agentflow-model.json"]
    with open_agent_cli_home(home) as root:
        rels = [".dsh/agentflow-mcp.json", CONVERSATION_DEEP_SEEK_ROLE_PATCH.removeprefix("home/")]
        for rel in rels:
            try:
                root.stat(rel)
            except FileNotFoundError:
                continue
            except OSError:
                raise
            patches.extend(["--patch", home_env + "/" + rel])
    head = list(argv[:3])
    return head + patches + list(argv[3:]), env


def insert_before_flag(argv: list[str], flag: str, *values: str) -> list[str]:
    for i in range(len(argv) - 1, 0, -1):
        if argv[i] == flag:
            return list(argv[:i]) + list(values) + list(argv[i:])
    return list(argv) + list(values)


def agent_cli_user_credentials(user: Any) -> dict[str, Any] | None:
    credentials = getattr(user, "agent_cli_credentials", None) or {}
    if len(credentials) == 0:
        return None
    try:
        from .core import ProviderCredential
    except Exception:
        ProviderCredential = None
    out: dict[str, Any] = {}
    for kind, cred in credentials.items():
        api_key = getattr(cred, "api_key", "")
        base_url = getattr(cred, "base_url", "")
        protocol = getattr(cred, "protocol", "")
        models = getattr(cred, "models", [])
        if ProviderCredential is not None:
            try:
                out[kind] = ProviderCredential(api_key=api_key, base_url=base_url, protocol=protocol, models=models)
                continue
            except TypeError:
                pass
        out[kind] = SimpleNamespace(api_key=api_key, base_url=base_url, protocol=protocol, models=models)
    return out


def agent_cli_label(kind: str) -> str:
    return {
        AGENT_CLI_OPEN_CODE: "OpenCode",
        AGENT_CLI_CURSOR: "Cursor CLI",
        AGENT_CLI_ANTIGRAVITY: "Antigravity",
        AGENT_CLI_KIMI: "Kimi Code",
        AGENT_CLI_PI: "Pi",
        AGENT_CLI_DEEP_SEEK: "DeepSeek Harness",
        AGENT_CLI_Z_CODE: "ZCode",
    }.get(kind, kind)


def agent_cli_binary(kind: str) -> str:
    if kind == AGENT_CLI_CURSOR:
        return "cursor-agent"
    return kind


def with_cursor_model_arg(argv: list[str], model_id: str) -> list[str]:
    for i in range(len(argv) - 1):
        if argv[i] == "--model":
            if argv[i + 1] == model_id:
                return argv
            out = list(argv)
            out[i + 1] = model_id
            return out
    return argv


# Imported at the end to avoid a circular import at module definition time
# (cursor_models only needs the constants above).
from .cursor_models import cursor_model_id