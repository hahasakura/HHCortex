"""Core sandbox runtime types and command specification.

Other runtime lanes import ``CommandSpec`` and credentials from this module, so it must not import sibling runtime modules at module load time.
"""

from __future__ import annotations

import copy
import json
import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.models import (
    CLIModel,
    GitHTTPExecutionCredential,
    MCPServerDefinition,
    TelemetryEvent,
)

EventSink = Callable[[TelemetryEvent], None]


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


class CallablePath(str):
    """A path string that is also callable (``sb.workspace`` and ``sb.workspace()``)."""

    def __call__(self) -> str:
        return str(self)

CredentialBinding = str
BIND_CODEBUDDY = "codebuddy"
BIND_CODEX = "codex"
BIND_CLAUDE_CODE = "claude-code"
BIND_GIT = "git"
BIND_MCP = "mcp"
BIND_AGENT_CLI = "agent-cli"
BIND_GIT_WORKSPACE = "git-workspace"
BIND_EXTRA = "extra"

BindCodeBuddy = BIND_CODEBUDDY
BindCodex = BIND_CODEX
BindClaudeCode = BIND_CLAUDE_CODE
BindGit = BIND_GIT
BindMCP = BIND_MCP
BindAgentCLI = BIND_AGENT_CLI
BindGitWorkspace = BIND_GIT_WORKSPACE
BindExtra = BIND_EXTRA

CODEBUDDY_MCP_STARTUP_WAIT_ENV = "CODEBUDDY_FIRST_RUN_MCP_PREWAIT_TIMEOUT_MS"
codeBuddyMCPStartupWaitEnv = CODEBUDDY_MCP_STARTUP_WAIT_ENV

SESSION_GATEWAY_ENV = "AGENTFLOW_SESSION_GATEWAY"
GIT_HOSTS_ENV = "AGENTFLOW_GIT_HOSTS"
WORKSPACE_GIT_BINS_ENV = "AGENTFLOW_WORKSPACE_GIT_BINS"
WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV = "AGENTFLOW_GIT_HTTP_SYSTEM_GIT"
DOCKER_GIT_TOOLS_MOUNT = "/run/hhcortex-git"
WORKSPACE_GIT_HTTP_BIN = "http-bin"


@dataclass
class CodeBuddyCredential:
    api_key: str = ""
    base_url: str = ""
    internet_environment: str = ""
    sponsored: bool = False
    sponsored_models: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"APIKey": self.api_key}
        if self.base_url != "":
            out["BaseURL"] = self.base_url
        out["InternetEnvironment"] = self.internet_environment
        out["Sponsored"] = bool(self.sponsored)
        out["SponsoredModels"] = list(self.sponsored_models or [])
        return out

    @classmethod
    def from_wire(cls, data: Any) -> CodeBuddyCredential:
        if data is None:
            return cls()
        if isinstance(data, CodeBuddyCredential):
            return data
        if not isinstance(data, Mapping):
            return cls()
        return cls(
            api_key=str(_wire_get(data, "APIKey", "apiKey", "api_key", default="") or ""),
            base_url=str(_wire_get(data, "BaseURL", "baseURL", "baseUrl", "base_url", default="") or ""),
            internet_environment=str(
                _wire_get(data, "InternetEnvironment", "internetEnvironment", "internet_environment", default="") or ""
            ),
            sponsored=bool(_wire_get(data, "Sponsored", "sponsored", default=False)),
            sponsored_models=[
                str(item)
                for item in (_wire_get(data, "SponsoredModels", "sponsoredModels", "sponsored_models", default=[]) or [])
            ],
        )


def codebuddy_user_credential(user: Any) -> CodeBuddyCredential:
    return CodeBuddyCredential(
        api_key=str(getattr(user, "code_buddy_api_key", getattr(user, "codebuddy_api_key", "")) or ""),
        base_url=str(getattr(user, "code_buddy_base_url", getattr(user, "codebuddy_base_url", "")) or ""),
        internet_environment=str(
            getattr(user, "code_buddy_internet_environment", getattr(user, "codebuddy_internet_environment", "")) or ""
        ),
    )


CodeBuddyUserCredential = codebuddy_user_credential


@dataclass
class ProviderCredential:
    api_key: str = ""
    base_url: str = ""
    protocol: str = ""
    models: list[Any] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        models: list[Any] = []
        for model in self.models or []:
            converter = getattr(model, "to_wire", None)
            models.append(converter() if callable(converter) else model)
        return {
            "APIKey": self.api_key,
            "BaseURL": self.base_url,
            "Protocol": self.protocol,
            "Models": models,
        }

    @classmethod
    def from_wire(cls, data: Any) -> ProviderCredential:
        if data is None:
            return cls()
        if isinstance(data, ProviderCredential):
            return data
        if not isinstance(data, Mapping):
            return cls()
        raw_models = _wire_get(data, "Models", "models", default=[]) or []
        models: list[Any] = []
        for item in raw_models:
            if isinstance(item, Mapping):
                models.append(CLIModel.from_wire(item))
            else:
                models.append(item)
        return cls(
            api_key=str(_wire_get(data, "APIKey", "apiKey", "api_key", default="") or ""),
            base_url=str(_wire_get(data, "BaseURL", "baseURL", "baseUrl", "base_url", default="") or ""),
            protocol=str(_wire_get(data, "Protocol", "protocol", default="") or ""),
            models=models,
        )


@dataclass
class RunCredentials:
    code_buddy: CodeBuddyCredential = field(default_factory=CodeBuddyCredential)
    codex: ProviderCredential = field(default_factory=ProviderCredential)
    claude_code: ProviderCredential = field(default_factory=ProviderCredential)
    agent_cli: dict[str, ProviderCredential] = field(default_factory=dict)
    git_ssh_keys: dict[str, str] = field(default_factory=dict)
    git_ssh_host_keys: dict[str, str] = field(default_factory=dict)
    git_http_hosts: dict[str, str] = field(default_factory=dict)
    git_http_credentials: dict[str, Any] = field(default_factory=dict)
    git_user_name: str = ""
    git_user_email: str = ""
    mcp_servers: list[MCPServerDefinition] = field(default_factory=list)
    extra: dict[str, str] = field(default_factory=dict)

    def clone(self) -> RunCredentials:
        return copy.deepcopy(self)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "CodeBuddy": self.code_buddy.to_wire(),
            "Codex": self.codex.to_wire(),
            "ClaudeCode": self.claude_code.to_wire(),
            "AgentCLI": {str(k): v.to_wire() for k, v in (self.agent_cli or {}).items()},
        }
        if self.git_ssh_host_keys:
            out["GitSSHHostKeys"] = {str(k): str(v) for k, v in self.git_ssh_host_keys.items()}
        if self.git_http_hosts:
            out["GitHTTPHosts"] = {str(k): str(v) for k, v in self.git_http_hosts.items()}
        if self.git_http_credentials:
            creds: dict[str, Any] = {}
            for key, value in self.git_http_credentials.items():
                converter = getattr(value, "to_wire", None)
                creds[str(key)] = converter() if callable(converter) else value
            out["GitHTTPCredentials"] = creds
        out["GitUserName"] = self.git_user_name
        out["GitUserEmail"] = self.git_user_email
        servers: list[Any] = []
        for server in self.mcp_servers or []:
            converter = getattr(server, "to_wire", None)
            servers.append(converter() if callable(converter) else server)
        out["MCPServers"] = servers
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunCredentials:
        if data is None:
            return cls()
        if isinstance(data, RunCredentials):
            return data
        if not isinstance(data, Mapping):
            return cls()
        raw_agent_cli = _wire_get(data, "AgentCLI", "agentCLI", "agentCli", "agent_cli", default={}) or {}
        agent_cli: dict[str, ProviderCredential] = {}
        if isinstance(raw_agent_cli, Mapping):
            for key, value in raw_agent_cli.items():
                agent_cli[str(key)] = ProviderCredential.from_wire(value)
        raw_http_creds = _wire_get(
            data, "GitHTTPCredentials", "gitHTTPCredentials", "gitHttpCredentials", "git_http_credentials", default={}
        ) or {}
        http_creds: dict[str, Any] = {}
        if isinstance(raw_http_creds, Mapping):
            for key, value in raw_http_creds.items():
                if isinstance(value, Mapping):
                    http_creds[str(key)] = GitHTTPExecutionCredential.from_wire(value)
                else:
                    http_creds[str(key)] = value
        raw_servers = _wire_get(data, "MCPServers", "mcpServers", "mcp_servers", default=[]) or []
        servers: list[Any] = []
        for item in raw_servers:
            if isinstance(item, Mapping):
                servers.append(MCPServerDefinition.from_wire(item))
            else:
                servers.append(item)

        def _str_map(value: Any) -> dict[str, str]:
            if not isinstance(value, Mapping):
                return {}
            return {str(k): str(v) for k, v in value.items()}

        return cls(
            code_buddy=CodeBuddyCredential.from_wire(_wire_get(data, "CodeBuddy", "codeBuddy", "code_buddy")),
            codex=ProviderCredential.from_wire(_wire_get(data, "Codex", "codex")),
            claude_code=ProviderCredential.from_wire(
                _wire_get(data, "ClaudeCode", "claudeCode", "claude_code")
            ),
            agent_cli=agent_cli,
            git_ssh_host_keys=_str_map(
                _wire_get(data, "GitSSHHostKeys", "gitSSHHostKeys", "gitSshHostKeys", "git_ssh_host_keys")
            ),
            git_http_hosts=_str_map(
                _wire_get(data, "GitHTTPHosts", "gitHTTPHosts", "gitHttpHosts", "git_http_hosts")
            ),
            git_http_credentials=http_creds,
            git_user_name=str(_wire_get(data, "GitUserName", "gitUserName", "git_user_name", default="") or ""),
            git_user_email=str(_wire_get(data, "GitUserEmail", "gitUserEmail", "git_user_email", default="") or ""),
            mcp_servers=servers,
        )


@dataclass
class InvocationOptions:
    language: str = ""
    localize_builtin_assets: bool = False
    run_id: str = ""
    node_id: str = ""
    resume_session_id: str = ""
    gate_result_path: str = ""
    repositories: list[Any] = field(default_factory=list)
    runner_login: bool = False
    codex_context_window: int = 0
    browser_mcp: MCPServerDefinition | None = None
    disable_browser: bool = False


@dataclass
class AgentCLIOptions:
    """Placeholder carrier mirroring AgentCLIOptions from the agent CLI lane."""

    kind: str = ""
    agent_id: str = ""
    model: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class CommandSpec:
    working_dir: str = ""
    own_process_group: bool = False
    network_isolated: bool = False
    argv: list[str] = field(default_factory=list)
    provider: str = ""
    credential_bindings: list[CredentialBinding] = field(default_factory=list)
    private_home: bool = False
    private_home_key: str = ""
    agent_cli: Any = field(default_factory=AgentCLIOptions)
    hook_output: str = ""
    telemetry: Any = None
    extra_credential_env: dict[str, str] = field(default_factory=dict)
    credential_env_keys: list[str] = field(default_factory=list)
    project_credential_env: dict[str, str] = field(default_factory=dict)
    stdin: Any = None
    environment: dict[str, str] = field(default_factory=dict)
    code_buddy_sop_input: bytes | None = None
    codex_sop: Any = None
    observe_output: Callable[[str, bytes], None] | None = None
    private_binds: list[str] = field(default_factory=list)
    git_ssh_relay: Any = None
    managed_cli_install: str = ""
    bindings_prepared: bool = False
    runner_login: Any = None
    runner_login_prompt: str = ""
    runner_login_initialize: bool = False

    def copy(self) -> CommandSpec:
        return copy.deepcopy(self)

    def with_private_home_dir(self, directory: str) -> CommandSpec:
        directory = (directory or "").strip()
        if directory == "":
            return self
        out = copy.copy(self)
        env = dict(self.environment or {})
        env["HOME"] = directory
        tmp = os.path.join(directory, "tmp")
        env["TMPDIR"] = tmp
        try:
            os.makedirs(tmp, mode=0o700, exist_ok=True)
        except OSError:
            pass
        if self.provider == "codex":
            env["CODEX_HOME"] = os.path.join(directory, ".codex")
            try:
                os.makedirs(env["CODEX_HOME"], mode=0o700, exist_ok=True)
            except OSError:
                pass
        if self.provider == "claude-code":
            env["CLAUDE_CONFIG_DIR"] = os.path.join(directory, ".claude")
            try:
                os.makedirs(env["CLAUDE_CONFIG_DIR"], mode=0o700, exist_ok=True)
            except OSError:
                pass
        if self.provider == "codebuddy":
            env["CODEBUDDY_CONFIG_DIR"] = os.path.join(directory, ".codebuddy")
            try:
                os.makedirs(env["CODEBUDDY_CONFIG_DIR"], mode=0o700, exist_ok=True)
            except OSError:
                pass
        out.environment = env
        out.private_home = False
        return out

    def with_claude_bypass_accepted(self) -> CommandSpec:
        if self.provider != "claude-code":
            return self
        out = copy.copy(self)
        env = dict(self.environment or {})
        env["IS_SANDBOX"] = "1"
        out.environment = env
        return out

    def with_mcp_startup_wait(self, timeout_ms: int) -> CommandSpec:
        if self.provider != "codebuddy" or timeout_ms is None or timeout_ms <= 0:
            return self
        out = copy.copy(self)
        env = dict(self.environment or {})
        env[CODEBUDDY_MCP_STARTUP_WAIT_ENV] = str(int(timeout_ms))
        out.environment = env
        return out

    WithPrivateHomeDir = with_private_home_dir
    WithClaudeBypassAccepted = with_claude_bypass_accepted
    WithMCPStartupWait = with_mcp_startup_wait


@dataclass
class CLIStateRequirement:
    directory: str = ""
    files: list[str] = field(default_factory=list)


@dataclass
class SandboxRequirements:
    conversation_root: str = ""
    cli_states: list[CLIStateRequirement] = field(default_factory=list)
    private_home: bool = False
    bun_fs: bool = False
    runner_login_relay: bool = False
    dependency_cache_root: str = ""


class Sandbox:
    """Base class for sandbox implementations."""

    def id(self) -> str:
        raise NotImplementedError

    def workspace(self) -> str:
        raise NotImplementedError

    async def exec(self, ctx: Any, command: CommandSpec, sink: EventSink | None = None) -> tuple[str, BaseException | None]:
        raise NotImplementedError

    async def close(self, ctx: Any = None) -> BaseException | None:
        raise NotImplementedError


def sandbox_driver(sandbox: Any) -> str:
    if sandbox is not None:
        value = getattr(sandbox, "driver", None)
        if callable(value):
            try:
                driver = str(value() or "").strip()
                if driver:
                    return driver
            except Exception:
                pass
        elif isinstance(value, str) and value.strip():
            return value.strip()
        driver_value = getattr(sandbox, "driver_value", None)
        if isinstance(driver_value, str) and driver_value.strip():
            return driver_value.strip()
        unwrap = getattr(sandbox, "unwrap", None)
        if callable(unwrap):
            inner = unwrap()
            if inner is not None and inner is not sandbox:
                return sandbox_driver(inner)
    return "local"


# --- Codex shell credential forwarding ---

CODEX_CORE_SHELL_ENVIRONMENT = 'shell_environment_policy.inherit="core"'
_UNIX_CORE_ENV_VARS = ["HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SHELL", "TEMP", "TMP", "TMPDIR", "USER"]


def _codex_git_shell_names(env: Mapping[str, str]) -> list[str]:
    http_bound = (env.get(GIT_HOSTS_ENV) or "") != "" and (env.get(SESSION_GATEWAY_ENV) or "") != ""
    if not http_bound and (env.get("GIT_SSH_COMMAND") or "") == "":
        return []
    names: list[str] = []
    for name in (
        GIT_HOSTS_ENV,
        SESSION_GATEWAY_ENV,
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_CONFIG_KEY_1",
        "GIT_CONFIG_VALUE_1",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_SYSTEM",
        "GIT_EXEC_PATH",
        "GIT_TERMINAL_PROMPT",
        "GIT_ALLOW_PROTOCOL",
        "GIT_SSH_COMMAND",
        "GIT_SSH_VARIANT",
        "GH_CONFIG_DIR",
        "GLAB_CONFIG_DIR",
        WORKSPACE_GIT_BINS_ENV,
        WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV,
    ):
        if name in env:
            names.append(name)
    if (env.get(WORKSPACE_GIT_BINS_ENV) or "").startswith(DOCKER_GIT_TOOLS_MOUNT + "/" + WORKSPACE_GIT_HTTP_BIN + ":"):
        names.append("GIT_EXEC_PATH")
    return names


def _compact_sorted(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in sorted(values):
        if value == "":
            continue
        if not out or out[-1] != value:
            out.append(value)
    return out


def _with_codex_shell_env(argv: list[str], names: list[str]) -> list[str]:
    keys = list(_UNIX_CORE_ENV_VARS)
    set_override = "shell_environment_policy.set"
    set_keys: list[str] = []
    core = -1
    i = 2
    while i < len(argv) - 1:
        override = argv[i]
        prev = argv[i - 1]
        if prev in ("-c", "--config"):
            pass
        else:
            if override.startswith("--config="):
                override = override[len("--config=") :]
            elif override.startswith("-c"):
                override = override[2:].lstrip("=")
            else:
                i += 1
                continue
        if "=" not in override:
            i += 1
            continue
        key, value = override.split("=", 1)
        key = key.strip()
        if key in (
            "shell_environment_policy",
            "shell_environment_policy.include_only",
            "shell_environment_policy.filters",
        ) or key.startswith("shell_environment_policy.filters."):
            return argv
        if prev == "-c" and override == CODEX_CORE_SHELL_ENVIRONMENT:
            core = i
        elif key == set_override:
            set_keys = []
            try:
                parsed = tomllib.loads("set = " + value)
                table = parsed.get("set") if isinstance(parsed, dict) else None
                if isinstance(table, dict):
                    for name, field_value in table.items():
                        if isinstance(field_value, str):
                            set_keys.append(str(name))
            except (ValueError, TypeError):
                pass
        elif key.startswith(set_override + "."):
            set_keys.append(key[len(set_override) + 1 :])
        i += 1
    if core < 0:
        return argv
    for name in set_keys:
        if name != "" and "*" not in name and "?" not in name:
            keys.append(name)
    keys = _compact_sorted(keys + list(names))
    allowlist = json.dumps(keys, separators=(",", ":"))
    out = list(argv[:core])
    out.extend(['shell_environment_policy.inherit="all"', "-c", "shell_environment_policy.include_only=" + allowlist])
    out.extend(argv[core + 1 :])
    return out


def with_codex_shell_credentials(command: CommandSpec) -> CommandSpec:
    if command.provider != "codex" or command.network_isolated:
        return command
    names = list((command.project_credential_env or {}).keys())
    if BIND_GIT in (command.credential_bindings or []):
        names.extend(_codex_git_shell_names(command.environment or {}))
    if names:
        command.argv = _with_codex_shell_env(list(command.argv or []), names)
    return command


def WithCodexShellCredentials(command: CommandSpec) -> CommandSpec:
    return with_codex_shell_credentials(command)


def merge_environment_maps(*layers: Mapping[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for layer in layers:
        if not layer:
            continue
        for key, value in layer.items():
            out[key] = value
    return out


__all__ = [
    "BIND_AGENT_CLI",
    "BIND_CLAUDE_CODE",
    "BIND_CODEBUDDY",
    "BIND_CODEX",
    "BIND_EXTRA",
    "BIND_GIT",
    "BIND_GIT_WORKSPACE",
    "BIND_MCP",
    "CODEBUDDY_MCP_STARTUP_WAIT_ENV",
    "AgentCLIOptions",
    "CLIStateRequirement",
    "CodeBuddyCredential",
    "CodeBuddyUserCredential",
    "CommandSpec",
    "CredentialBinding",
    "EventSink",
    "InvocationOptions",
    "ProviderCredential",
    "RunCredentials",
    "Sandbox",
    "SandboxRequirements",
    "WithCodexShellCredentials",
    "codebuddy_user_credential",
    "merge_environment_maps",
    "sandbox_driver",
    "with_codex_shell_credentials",
]
