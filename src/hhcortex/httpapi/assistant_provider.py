"""Assistant provider validation and alternate CLI execution."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

ASSISTANT_CODEX_GUARD = """import json,re,sys
event=json.load(sys.stdin)
name=event.get("tool_name", "")
# Hooks can concatenate the versioned namespace and tool, e.g. multi_agent_v1wait_agent.
collab_name=re.sub(r"^multi_agent_v[0-9]+[._]?", "multi_agent.", name)
namespace, _, tool=collab_name.rpartition(".")
collab_tools={"spawn_agent","wait_agent","send_input","resume_agent","close_agent","send_message","followup_task","interrupt_agent","list_agents"}
allow_subagents="allow-subagents" in sys.argv[1:]
subagents=allow_subagents and namespace in {"","multi_agent","collaboration"} and tool in collab_tools
def deny(reason):
    print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":reason}}))
    print(reason,file=sys.stderr)
    sys.exit(2)
session_tool=name.startswith("mcp__agentflow_session__")
if session_tool and name in sys.argv[1:] and (event.get("agent_id") or event.get("agent_type")):
    deny("Only Main Bot can use this tool. Report the requested action to Main Bot.")
if not (subagents or session_tool):
    deny("Use the tools available through the HHCortex session." if allow_subagents else "Use the HHCortex session MCP tools; native tools are disabled in Main Bot.")
"""

ASSISTANT_CODEX_GUARD_SCRIPT = ASSISTANT_CODEX_GUARD

def _codex_disabled_features() -> tuple[str, ...]:
    try:
        from .assistant_engine_cli import CODEX_ASSISTANT_DISABLED_FEATURES as features

        return tuple(features)
    except Exception:
        return (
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
        )


CODEX_ASSISTANT_DISABLED_FEATURES = (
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
)

NATIVE_ASSISTANT_UNLIMITED_TURNS = "9007199254740991"
AGENT_TOOL_SESSION_MCP_SERVER_ID = "agentflow_session"
ASSISTANT_CODEX_EVENT_STARTED = "item.started"
ASSISTANT_CODEX_EVENT_COMPLETED = "item.completed"


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _set(obj: Any, value: Any, *names: str) -> None:
    if isinstance(obj, dict):
        obj[names[0]] = value
        return
    for name in names:
        if hasattr(obj, name):
            setattr(obj, name, value)
            return
    setattr(obj, names[0], value)


def assistant_executor(executor_id: str) -> str:
    if not executor_id:
        return "codebuddy"
    return str(executor_id).strip()


assistantExecutor = assistant_executor


def _is_agent_cli(kind: str) -> bool:
    try:
        from hhcortex.runtime import agent_cli as runtime_agent_cli

        fn = getattr(runtime_agent_cli, "is_agent_cli", None)
        if callable(fn):
            return bool(fn(kind))
    except Exception:
        pass
    try:
        from hhcortex.domain import user as user_domain

        fn = getattr(user_domain, "is_agent_cli_kind", None)
        if callable(fn):
            return bool(fn(kind))
    except Exception:
        pass
    return False


def _agent_cli_label(kind: str) -> str:
    try:
        from .feature_model import assistant_engine_label

        return assistant_engine_label(kind)
    except Exception:
        return kind


def _credentials_map(user: Any) -> dict[str, Any]:
    value = _get(user, "agent_cli_credentials", "AgentCLICredentials", default={}) or {}
    return value if isinstance(value, dict) else {}


def validate_assistant_provider(req: Any, user: Any) -> None:
    executor = assistant_executor(str(_get(req, "executor", "Executor", default="") or ""))
    _set(req, executor, "executor", "Executor")
    key = ""
    label = ""
    if executor == "codebuddy":
        key, label = str(_get(user, "code_buddy_api_key", "CodeBuddyAPIKey", default="") or ""), "CodeBuddy"
    elif executor == "codex":
        key, label = str(_get(user, "codex_api_key", "CodexAPIKey", default="") or ""), "Codex"
    elif executor in ("claude", "claude-code"):
        key, label = str(_get(user, "claude_code_api_key", "ClaudeCodeAPIKey", default="") or ""), "Claude Code"
    elif _is_agent_cli(executor):
        credential = _credentials_map(user).get(executor)
        key = str(_get(credential, "api_key", "APIKey", default="") or "")
        label = _agent_cli_label(executor)
    else:
        raise ValueError("不支持的执行器")
    if key.strip() == "":
        raise ValueError(f"请先在个人设置中配置 {label} API Key")
    if executor == "codebuddy":
        try:
            from .assistant_models import assistant_allowed_model, load_assistant_models

            env = str(_get(user, "code_buddy_internet_environment", "CodeBuddyInternetEnvironment", default="") or "")
            _set(req, assistant_allowed_model(str(_get(req, "model", "Model", default="") or ""), load_assistant_models(env, key)), "model", "Model")
        except Exception:
            _set(req, str(_get(req, "model", "Model", default="") or "").strip(), "model", "Model")
    else:
        model = str(_get(req, "model", "Model", default="") or "").strip()
        if len(model) > 256 or any(ch in model for ch in ("\r", "\n", "\x00")):
            raise ValueError("模型 ID 无效")
        _set(req, model, "model", "Model")


validateAssistantProvider = validate_assistant_provider


def assistant_provider_credentials(user: Any) -> dict[str, Any]:
    """Return a credential bundle consumed by runtime CLI execution."""
    try:
        from hhcortex.runtime import credentials as runtime_credentials

        if callable(getattr(runtime_credentials, "assistant_provider_credentials", None)):
            return runtime_credentials.assistant_provider_credentials(user)
    except Exception:
        pass
    return {
        "codebuddy": {
            "api_key": str(_get(user, "code_buddy_api_key", "CodeBuddyAPIKey", default="") or ""),
            "environment": str(_get(user, "code_buddy_internet_environment", "CodeBuddyInternetEnvironment", default="") or ""),
        },
        "codex": {
            "api_key": str(_get(user, "codex_api_key", "CodexAPIKey", default="") or ""),
            "base_url": str(_get(user, "codex_base_url", "CodexBaseURL", default="") or ""),
        },
        "claude_code": {
            "api_key": str(_get(user, "claude_code_api_key", "ClaudeCodeAPIKey", default="") or ""),
            "base_url": str(_get(user, "claude_code_base_url", "ClaudeCodeBaseURL", default="") or ""),
        },
        "agent_cli": _credentials_map(user),
    }


assistantProviderCredentials = assistant_provider_credentials


def _go_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _assistant_system_prompt_text() -> str:
    try:
        from .assistant_context import assistant_system_prompt_text

        return assistant_system_prompt_text()
    except Exception:
        return ""


def prepare_alternate_assistant_command(ctx: Any, req: Any, directory: str) -> Any:
    executor = str(_get(req, "executor", "Executor", default="codebuddy") or "")
    kind, binding = "claude-code", "claude_code"
    if executor == "codex":
        kind, binding = "codex", "codex"
    if executor == "codex":
        bin_path = ""
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            candidate = Path(folder) / "codex"
            if candidate.exists():
                bin_path = str(candidate)
                break
        if not bin_path:
            raise RuntimeError("codex CLI 未安装")
    else:
        bin_path = ""
        try:
            from .assistant_engine_cli import resolve_assistant_engine_bin

            bin_path = resolve_assistant_engine_bin("claude")
        except Exception:
            bin_path = "claude"
    sys_prompt = str(_get(req, "system_prompt", "SystemPrompt", default="") or "").strip()
    if sys_prompt == "":
        sys_prompt = _assistant_system_prompt_text()
    args: list[str] = []
    if executor == "codex":
        raw = Path(str(_get(req, "mcp_config", "MCPConfig", default="") or "")).read_text(encoding="utf-8")
        config = json.loads(raw)
        servers = config.get("mcpServers") if isinstance(config, dict) else {}
        server = servers.get(AGENT_TOOL_SESSION_MCP_SERVER_ID) if isinstance(servers, dict) else None
        url = str(server.get("url", "") or "") if isinstance(server, dict) else ""
        if isinstance(server, dict) and isinstance(server.get("url"), str):
            url = server["url"]
        if not isinstance(server, dict) or not url:
            raise RuntimeError("missing session MCP server")
        guard = os.path.join(directory, "guard.py")
        Path(guard).write_text(ASSISTANT_CODEX_GUARD, encoding="utf-8")
        text = (
            "[mcp_servers.agentflow_session]\nurl="
            + _go_quote(url)
            + "\nrequired=true\ndefault_tools_approval_mode=\"approve\"\n"
        )
        codex_dir = os.path.join(directory, ".codex")
        os.makedirs(codex_dir, mode=0o700, exist_ok=True)
        Path(os.path.join(codex_dir, "config.toml")).write_text(text, encoding="utf-8")
        escaped_guard = guard.replace("'", "'\\''")
        args = [
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-rules",
            "--sandbox",
            "read-only",
            "-c",
            'approval_policy="never"',
            "-c",
            "developer_instructions=" + _go_quote(sys_prompt),
            "-c",
            'web_search="disabled"',
        ]
        for feature in _codex_disabled_features():
            args.extend(["-c", f"features.{feature}=false"])
        hook = (
            "hooks.PreToolUse=[{hooks=[{type=\"command\",command="
            + _go_quote("python3 '" + escaped_guard + "'")
            + ",timeout=5}]}]"
        )
        args.extend(["-c", "features.hooks=true", "--dangerously-bypass-hook-trust", "-c", hook])
    else:
        args = [
            "-p",
            "--bare",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--max-turns",
            NATIVE_ASSISTANT_UNLIMITED_TURNS,
            "--system-prompt",
            sys_prompt,
            "--tools",
            "",
            "--mcp-config",
            str(_get(req, "mcp_config", "MCPConfig", default="") or ""),
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            "mcp__agentflow_session__*",
            "--no-session-persistence",
        ]
    model = str(_get(req, "model", "Model", default="") or "")
    if model and model != "default":
        args.extend(["--model", model])
    prompt = _get(req, "prompt", "Prompt", default="")
    if isinstance(prompt, list):
        args.extend(str(item) for item in prompt)
    elif prompt:
        args.append(str(prompt))
    argv = [bin_path, *args]
    try:
        from hhcortex.runtime import execute as runtime_execute

        spec_cls = getattr(runtime_execute, "CommandSpec", None)
        if spec_cls is not None:
            return spec_cls(argv=argv, provider=kind, credential_bindings=[binding], private_home=True)
    except Exception:
        pass
    return {
        "argv": argv,
        "provider": kind,
        "credentialBindings": [binding],
        "privateHome": True,
    }


prepareAlternateAssistantCommand = prepare_alternate_assistant_command


def assistant_codex_event(line: str) -> tuple[str, list[Any]]:
    try:
        event = json.loads(line)
    except Exception:
        return "", []
    if not isinstance(event, dict):
        return "", []
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    if event.get("type") == "item.completed" and item.get("type") == "agent_message":
        text = str(item.get("text", "") or "")
        try:
            from .assistant_stream import AssistantStreamEvent

            return text, [AssistantStreamEvent(kind="answer", text=text, full=True)]
        except Exception:
            return text, [{"kind": "answer", "text": text, "full": True}]
    if event.get("type") == "item.started" and item.get("type") == "mcp_tool_call":
        name = "mcp__" + str(item.get("server", "") or "") + "__" + str(item.get("tool", "") or "")
        try:
            from .assistant_stream import assistant_tool_stream_event

            ev, ok = assistant_tool_stream_event(str(item.get("id", "") or ""), name, item.get("arguments"))
            if ok:
                return "", [ev]
        except Exception:
            pass
    return "", []


assistantCodexEvent = assistant_codex_event


async def run_alternate_assistant_cli(ctx: Any, req: Any, user: Any, on_event: Any = None) -> tuple[str, str, Exception | None]:
    executor = str(_get(req, "executor", "Executor", default="codebuddy") or "")
    directory = tempfile.mkdtemp(prefix=f"hhcortex-assistant-{executor}-")
    final = ""
    result_error = False
    stderr: list[str] = []
    try:
        command = prepare_alternate_assistant_command(ctx, req, directory)

        async def _sink(event: Any) -> None:
            nonlocal final, result_error
            name = str(_get(event, "name", default="") or "")
            message = str(_get(event, "message", default="") or "")
            if name == "process.stderr":
                if len(stderr) < 20:
                    stderr.append(message)
                return
            if name != "process.stdout":
                return
            line = message.strip()
            events: list[Any] = []
            try:
                from .assistant_stream import assistant_stream_events

                events = list(assistant_stream_events(line))
            except Exception:
                events = []
            if executor == "codex":
                text, events = assistant_codex_event(line)
                if text:
                    final = text
            else:
                try:
                    parsed = json.loads(line)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("type") == "result":
                    final = str(parsed.get("result", "") or "")
                    result_error = bool(parsed.get("is_error"))
            if on_event is not None:
                for event_item in events:
                    try:
                        from .assistant_stream import AssistantStreamFilter

                        if AssistantStreamFilter().accept(event_item):
                            await _maybe(on_event(event_item))
                    except Exception:
                        await _maybe(on_event(event_item))
        try:
            from hhcortex.runtime import local_exec

            if callable(getattr(local_exec, "execute_local_command", None)):
                await _maybe(
                    local_exec.execute_local_command(
                        ctx,
                        directory,
                        command,
                        assistant_provider_credentials(user),
                        _sink,
                    ),
                )
            else:
                raise RuntimeError(f"{executor} CLI execution failed: runtime executor not configured")
        except Exception as exc:
            if str(exc).startswith(executor + " CLI execution failed"):
                raise
            raise RuntimeError(f"{executor} CLI execution failed: {exc}") from exc
        if final.strip() == "" and executor == "codex":
            return "", str(_get(req, "session_id", "SessionID", default="") or ""), None
        try:
            from .assistant_engine_cli import decode_assistant_cli_result

            out, err = decode_assistant_cli_result(final, result_error, None, None)
            return out, str(_get(req, "session_id", "SessionID", default="") or ""), err
        except Exception as exc:
            return final, str(_get(req, "session_id", "SessionID", default="") or ""), exc
    finally:
        try:
            for root, dirs, files in os.walk(directory, topdown=False):
                for file_name in files:
                    os.remove(os.path.join(root, file_name))
                for dir_name in dirs:
                    os.rmdir(os.path.join(root, dir_name))
            os.rmdir(directory)
        except OSError:
            pass


runAlternateAssistantCLI = run_alternate_assistant_cli


async def _maybe(value: Any) -> Any:
    try:
        from . import gin_helpers as gh

        return await gh.await_maybe(value)
    except Exception:
        return value


class AssistantProviderMixin:
    """Provider validation helpers attached to AssistantHandlers."""

    validate_provider = staticmethod(validate_assistant_provider)
    provider_credentials = staticmethod(assistant_provider_credentials)


def register_routes(server: Any) -> None:
    """Provider module owns no HTTP routes."""


__all__ = [
    "AGENT_TOOL_SESSION_MCP_SERVER_ID",
    "ASSISTANT_CODEX_GUARD",
    "CODEX_ASSISTANT_DISABLED_FEATURES",
    "NATIVE_ASSISTANT_UNLIMITED_TURNS",
    "AssistantProviderMixin",
    "assistant_codex_event",
    "assistant_executor",
    "assistant_provider_credentials",
    "prepare_alternate_assistant_command",
    "register_routes",
    "run_alternate_assistant_cli",
    "validate_assistant_provider",
]