"""Native CLI session config and safety helpers."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any

from hhcortex.httpapi import gin_helpers as gh

# Monitor and PowerShell run shell commands on the control plane like Bash.
NATIVE_DISALLOWED_TOOLS = (
    "Bash,PowerShell,Monitor,Write,Edit,MultiEdit,NotebookEdit,"
    "WebFetch,WebSearch,Task,KillShell,CronCreate,CronList,CronDelete"
)
# Match CodeBuddy's interactive unlimited value (Number.MAX_SAFE_INTEGER).
NATIVE_ASSISTANT_UNLIMITED_TURNS = "9007199254740991"
NATIVE_TERMINAL_MAX_RETRIES = 2
AGENT_TOOL_SESSION_MCP_SERVER_ID = "agentflow_session"
AGENT_TOOL_SESSION_MCP_STARTUP_WAIT = 30.0

nativeDisallowedTools = NATIVE_DISALLOWED_TOOLS
nativeAssistantUnlimitedTurns = NATIVE_ASSISTANT_UNLIMITED_TURNS
nativeTerminalMaxRetries = NATIVE_TERMINAL_MAX_RETRIES
agentToolSessionMCPServerID = AGENT_TOOL_SESSION_MCP_SERVER_ID


def _sorted_marshal(value: Any) -> str:
    def sort_value(item: Any) -> Any:
        if isinstance(item, dict):
            return {str(key): sort_value(item[key]) for key in sorted(item.keys(), key=str)}
        if isinstance(item, (list, tuple)):
            return [sort_value(entry) for entry in item]
        return item

    return gh.go_json_marshal(sort_value(value))


@dataclass
class AgentToolFiles:
    dir: str = ""
    mcp_config: str = ""
    settings: str = ""

    @property
    def Dir(self) -> str:
        return self.dir

    @property
    def MCPConfig(self) -> str:
        return self.mcp_config

    @property
    def Settings(self) -> str:
        return self.settings

    def cleanup(self) -> None:
        if not self.dir:
            return
        for path in (self.mcp_config, self.settings):
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        try:
            os.rmdir(self.dir)
        except OSError:
            shutil.rmtree(self.dir, ignore_errors=True)

    Cleanup = cleanup


def agent_tool_mcp_url(token: str) -> str:
    base = ""
    try:
        from hhcortex import config as config_module

        endpoint = config_module.current()
        base = str(getattr(endpoint, "agent_tool_gateway", "") or "")
    except Exception:
        base = os.environ.get("AGENTFLOW_AGENT_TOOL_GATEWAY_URL", "")
    return base + "/internal/agent-tools/" + (token or "").strip() + "/mcp"


def native_tool_settings() -> dict[str, Any]:
    return {
        "permissions": {
            "deny": NATIVE_DISALLOWED_TOOLS.split(","),
        },
    }


def write_agent_tool_files(parent_dir: str, token: str) -> AgentToolFiles:
    parent = (parent_dir or "").strip()
    if not parent:
        raise ValueError("empty agent tool config directory")
    try:
        directory = tempfile.mkdtemp(prefix="mcp-", dir=parent)
    except OSError:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        directory = tempfile.mkdtemp(prefix="mcp-", dir=parent)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    files = AgentToolFiles(
        dir=directory,
        mcp_config=os.path.join(directory, "mcp.json"),
        settings=os.path.join(directory, "settings.json"),
    )
    try:
        config_payload = _sorted_marshal(
            {
                "mcpServers": {
                    AGENT_TOOL_SESSION_MCP_SERVER_ID: {
                        "type": "http",
                        "url": agent_tool_mcp_url(token),
                        "tools": {
                            "workbench_tool_schema": {"defer_loading": False},
                            "submit_assistant_reply": {"defer_loading": False},
                            "submit_clarification": {"defer_loading": False},
                            "submit_notification_report": {"defer_loading": False},
                        },
                    },
                },
            }
        )
        with open(files.mcp_config, "w", encoding="utf-8", newline="") as handle:
            handle.write(config_payload)
        try:
            os.chmod(files.mcp_config, 0o600)
        except OSError:
            pass
        settings_payload = _sorted_marshal(native_tool_settings())
        with open(files.settings, "w", encoding="utf-8", newline="") as handle:
            handle.write(settings_payload)
        try:
            os.chmod(files.settings, 0o600)
        except OSError:
            pass
    except Exception:
        files.cleanup()
        raise
    return files


def append_native_args(argv: list[str], *args: str) -> list[str]:
    for index, arg in enumerate(argv):
        if arg == "--":
            return list(argv[:index]) + list(args) + list(argv[index:])
    return list(argv) + list(args)


def drop_native_arg(argv: list[str], flag: str) -> list[str]:
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == flag:
            skip = True
            continue
        if arg.startswith(flag + "="):
            continue
        out.append(arg)
    return out


def replace_arg_value(argv: list[str], flag: str, value: str) -> list[str]:
    out: list[str] = []
    replaced = False
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == flag:
            out.extend([flag, value])
            skip = True
            replaced = True
            continue
        out.append(arg)
    if not replaced:
        out = append_native_args(out, flag, value)
    return out


def argv_flag_value(argv: list[str], flag: str) -> tuple[str, bool]:
    for index, arg in enumerate(argv):
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1], True
    return "", False


def apply_native_tool_safety(argv: list[str], mode: Any = None) -> list[str]:
    del mode
    out = drop_native_arg(list(argv), "--tools")
    if "--disallowedTools" not in out:
        out = append_native_args(out, "--disallowedTools", NATIVE_DISALLOWED_TOOLS)
    if "--strict-mcp-config" not in out:
        out = append_native_args(out, "--strict-mcp-config")
    return out


def native_command_contains_secret(command: Any, files: AgentToolFiles, token: str) -> bool:
    config_path = getattr(files, "mcp_config", "") or getattr(files, "MCPConfig", "")
    text = ""
    if config_path:
        try:
            with open(config_path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            text = ""
    if "Authorization" in text or "bearer " in text.lower():
        return True
    argv = getattr(command, "argv", None)
    if argv is None and isinstance(command, dict):
        argv = command.get("argv") or command.get("Argv")
    argv = argv or []
    joined = " ".join(str(item) for item in argv)
    return bool(token and token in joined)


def start_agent_tool_session(
    ctx: Any,
    user: Any,
    project_id: str,
    mode: Any,
    exec_mode: Any,
    issue_id: str,
    servers: Any,
    cancel: Any,
    parent: str,
    *,
    language: str = "",
) -> tuple[Any, AgentToolFiles]:
    from hhcortex.httpapi.agent_tool_session import AgentToolSession, agent_tool_sessions

    control_scope = ""
    if isinstance(ctx, dict):
        control_scope = str(ctx.get("assistant_control_scope", "") or "")
    else:
        getter = getattr(ctx, "value", None)
        if callable(getter):
            try:
                control_scope = str(getter("assistant_control_scope", "") or "")
            except Exception:
                control_scope = ""
    session = AgentToolSession(
        control_scope=control_scope,
        user_id=int(getattr(user, "id", 0) or 0),
        project_id=project_id,
        mode=mode,
        issue_id=issue_id,
        ctx=ctx,
        mcp_servers=list(servers or []),
        user=user,
        exec_mode=exec_mode,
        final=None,
        cancel_model=cancel,
        language=language,
    )
    agent_tool_sessions.create(session)
    try:
        files = write_agent_tool_files(parent, session.token)
    except Exception:
        session.close()
        raise
    return session, files


def redact_agent_tool_path(path: str) -> str:
    return gh.redact_agent_tool_path(path)


def native_should_retry_terminal(ctx: Any, err: BaseException | None) -> bool:
    if ctx is not None:
        cancelled = getattr(ctx, "err", None)
        if callable(cancelled):
            if cancelled() is not None:
                return False
        elif getattr(ctx, "cancelled", None) is True:
            return False
    if err is None:
        return True
    msg = str(err).lower()
    markers = ("api key", "凭据", "未找到", "unauthorized", "401")
    return not any(marker in msg for marker in markers)


agentToolMCPURL = agent_tool_mcp_url
nativeToolSettings = native_tool_settings
writeAgentToolFiles = write_agent_tool_files
appendNativeArgs = append_native_args
dropNativeArg = drop_native_arg
replaceArgValue = replace_arg_value
argvFlagValue = argv_flag_value
applyNativeToolSafety = apply_native_tool_safety
nativeCommandContainsSecret = native_command_contains_secret
startAgentToolSession = start_agent_tool_session
redactAgentToolPath = redact_agent_tool_path
nativeShouldRetryTerminal = native_should_retry_terminal


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AGENT_TOOL_SESSION_MCP_SERVER_ID",
    "AGENT_TOOL_SESSION_MCP_STARTUP_WAIT",
    "NATIVE_ASSISTANT_UNLIMITED_TURNS",
    "NATIVE_DISALLOWED_TOOLS",
    "NATIVE_TERMINAL_MAX_RETRIES",
    "AgentToolFiles",
    "agentToolMCPURL",
    "agentToolSessionMCPServerID",
    "agent_tool_mcp_url",
    "appendNativeArgs",
    "append_native_args",
    "applyNativeToolSafety",
    "apply_native_tool_safety",
    "argvFlagValue",
    "argv_flag_value",
    "dropNativeArg",
    "drop_native_arg",
    "nativeAssistantUnlimitedTurns",
    "nativeCommandContainsSecret",
    "nativeDisallowedTools",
    "nativeShouldRetryTerminal",
    "nativeTerminalMaxRetries",
    "nativeToolSettings",
    "native_command_contains_secret",
    "native_should_retry_terminal",
    "native_tool_settings",
    "redactAgentToolPath",
    "redact_agent_tool_path",
    "register_routes",
    "replaceArgValue",
    "replace_arg_value",
    "startAgentToolSession",
    "start_agent_tool_session",
    "writeAgentToolFiles",
    "write_agent_tool_files",
]
