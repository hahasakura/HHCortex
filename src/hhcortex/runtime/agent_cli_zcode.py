"""ZCode agent CLI integration helpers."""

from __future__ import annotations

import json
import uuid
from typing import Any

ZCODE_CONFIG_PATH = ".zcode/cli/config.json"
ZCODE_PROVIDER_DIR = ".zcode/v2"
ZCODE_PERSONAL_FILE_ENV = "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"
# ZCode's default Base URL is BigModel's Anthropic-compatible endpoint.
ZCODE_DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/anthropic"
ZCODE_DEFAULT_MODEL = "glm-5.3"
ZCODE_REMOVE_KEY_FILE = 'rm -f "$' + ZCODE_PERSONAL_FILE_ENV + '"'

# The tools that wait for a person.
ZCODE_SOP_DISALLOWED_TOOLS = "AskUserQuestion EnterPlanMode ExitPlanMode"
# Adds what acts outside the chat's MCP gateway: shell, edits, web, sub-agents,
# background tasks and the JS REPL.
ZCODE_CHAT_DISALLOWED_TOOLS = (
    ZCODE_SOP_DISALLOWED_TOOLS + " Bash Edit Write WebFetch Agent SendMessage TaskOutput TaskStop mcp__node_repl__js"
)

# Host settings that would redirect ZCode's providers or data.
ZCODE_HOST_ENV = [
    "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE",
    "ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE",
    "ZCODE_STORAGE_DIR",
    "ZCODE_SESSION_DB_PATH",
    "ZCODE_BASE_URL",
    "ZCODE_ENDPOINT_ORIGIN",
    "ZCODE_OFFICIAL_ENDPOINT",
    "ZCODE_OFFICIAL_ENDPOINT_TOKEN",
    "ZCODE_API_KEY",
    "ZCODE_MODEL",
]

# ZCode can rebuild its provider registry when a background agent starts or
# its result wakes the main agent. Keep the per-invocation file until exit.
ZCODE_CLEANUP_SCRIPT = (
    "unset "
    + " ".join(ZCODE_HOST_ENV)
    + "; trap '"
    + ZCODE_REMOVE_KEY_FILE
    + "' EXIT; trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; \"$@\""
)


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


def _string_value(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int64_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        return int(value)
    if isinstance(value, int):
        return value
    return 0


def _first_non_empty(values: list[str]) -> str:
    for value in values:
        if value.strip() != "":
            return value.strip()
    return ""


def _new_agent_cli_session_id() -> str:
    try:
        from .provider_agentcli import new_agent_cli_session_id

        return new_agent_cli_session_id()
    except Exception:
        return str(uuid.uuid4())


def zcode_mcp_server(entry: dict[str, Any]) -> dict[str, Any]:
    """Render one MCP entry for ZCode.

    ZCode drops a server that carries an unknown or null field, so only
    non-empty fields are copied.
    """
    url = entry.get("url")
    if isinstance(url, str) and url != "":
        server: dict[str, Any] = {"type": "http", "url": url}
        if non_empty(entry.get("headers")):
            server["headers"] = entry["headers"]
        return server
    server = {"type": "stdio", "command": entry.get("command"), "timeoutMs": 600000, "enabled": True}
    for key in ("args", "cwd", "env"):
        if non_empty(entry.get(key)):
            server[key] = entry[key]
    return server


def non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, tuple, dict, str)):
        return len(value) > 0
    return True


def apply_z_code_credential(
    home: Any,
    home_env: str,
    key: str,
    base_url: str,
    protocol: str,
    model: str,
    effort: str,
    argv: list[str],
) -> tuple[list[str], dict[str, str], None]:
    """Give ZCode the key as a personal provider file removed on exit.

    ZCode requires a literal key in this private file, including when its
    background agents load the provider.
    """
    from ..domain import user as domain_user
    from .agent_cli import agent_cli_label, write_agent_cli_file

    # The private provider has no model of its own, so "CLI default" (sent as
    # "default") must name a real one: BigModel's coding model on the default
    # endpoint, while a custom endpoint has no model we could guess.
    if model == "" or model == "default":
        if base_url != "":
            raise ValueError(f"{agent_cli_label('zcode')} 需要指定模型")
        model = ZCODE_DEFAULT_MODEL
    api_type = {
        "chat": "openai-chat-completions",
        "responses": "openai-responses",
        "messages": "anthropic-messages",
    }.get(protocol, "")
    if base_url == "":
        base_url, api_type = ZCODE_DEFAULT_BASE_URL, "anthropic-messages"
    model_rules: list[Any] = []
    if effort != "":
        domain_user.validate_agent_effort(effort, "zcode")
        # A resumed session keeps its original selection. Override the model's
        # per-call mapping so the current turn uses the chosen effort, and
        # removing the rule restores that session's native default.
        wire: dict[str, Any] = {}
        if api_type == "anthropic-messages":
            wire["thinking"] = {"type": "enabled"}
            wire["output_config"] = {"effort": effort}
        elif api_type == "openai-chat-completions":
            wire["thinking"] = {"type": "enabled"}
            wire["reasoning_effort"] = effort
            wire["reasoning"] = {"effort": effort}
        elif api_type == "openai-responses":
            wire["reasoning"] = {"effort": effort}
        mapping = _go_json_marshal(wire)
        model_rules.append(
            {
                "providerId": "agentflow",
                "modelId": model,
                "config": {"optionSpecs": {"reasoningLevel": {"map": mapping}}},
            }
        )
    provider_config = _go_json_marshal_indent(
        {
            "schemaVersion": 1,
            "config": {
                "providerConfigRules": {
                    "providerRules": [
                        {
                            "providerId": "agentflow",
                            "config": {
                                "group": "standard-personal",
                                "access": {"type": "api-key", "apiKey": key},
                                "api": {"type": api_type, "baseUrl": base_url},
                                "personalModelIds": [model],
                            },
                        }
                    ]
                },
                "modelConfigRules": {
                    "providerModelRules": model_rules,
                    "manualProviderModelRules": [],
                },
                "defaultModelSelection": {"providerId": "agentflow", "modelId": model},
            },
        }
    )
    # One file per call: concurrent calls in the same HOME must not delete each other's key.
    key_file = ZCODE_PROVIDER_DIR + "/provider_config." + _new_agent_cli_session_id() + ".json"
    write_agent_cli_file(home, key_file, provider_config.encode("utf-8"))
    env = {
        ZCODE_PERSONAL_FILE_ENV: home_env + "/" + key_file,
        "ZCODE_DATA_BASE_DIR": home_env,
        "USERPROFILE": home_env,
    }
    return ["sh", "-c", ZCODE_CLEANUP_SCRIPT, "zcode", *argv], env, None


class ZcodeTextStream:
    def __init__(self) -> None:
        self.text = ""
        self.reasoning = ""

    def event(self, s: Any, kind: str, payload: dict[str, Any]) -> list[str]:
        call = _string_value(payload.get("toolCallId"))
        if call.startswith("tool_subagent_") and s.parent == "":
            # The root also mirrors child tools for its own terminal interface.
            return []
        if call != "" and s.parent != "":
            call = s.parent + "/" + call
        out: list[str] = []
        if kind == "model.streaming":
            message = _string_value(payload.get("assistantMessageId"))
            payload_kind = _string_value(payload.get("kind"))
            if payload_kind == "text_delta":
                delta = _string_value(payload.get("delta"))
                self.text += delta
                out.extend(s.delta(message + "#text", "text", delta))
            elif payload_kind == "text_end":
                out.extend(s.text(self.text))
                self.text = ""
            elif payload_kind == "reasoning_delta":
                delta = _string_value(payload.get("delta"))
                self.reasoning += delta
                out.extend(s.delta(message + "#thinking", "thinking", delta))
            elif payload_kind == "reasoning_end":
                out.extend(s.thinking(self.reasoning))
                self.reasoning = ""
            elif payload_kind == "tool_call":
                out.extend(s.tool_use(call, _string_value(payload.get("toolName")), payload.get("input")))
        elif kind == "tool.updated":
            if _string_value(payload.get("kind")) == "result":
                result = payload.get("result")
                if not isinstance(result, dict):
                    result = {}
                success = result.get("success") is True
                out.extend(s.tool_result(call, not success, _content_text(result.get("content"))))
        elif kind == "turn.completed":
            if s.parent != "":
                s.last_text = _first_non_empty([_string_value(payload.get("response")), s.last_text])
        elif kind == "turn.failed":
            failure = payload.get("error")
            if not isinstance(failure, dict):
                failure = {}
            message = _string_value(failure.get("message"))
            if message == "":
                message = "ZCode 本轮执行失败"
            # Failure classification recognises a rejected key by this wording.
            attribution = failure.get("attribution")
            if isinstance(attribution, dict) and _int64_value(attribution.get("statusCode")) == 401:
                message += " (HTTP 401)"
            if s.parent == "":
                out.extend(s.result(message, True))
            else:
                s.last_text = message
        return out


def _content_text(value: Any) -> str:
    from .agent_cli_stream import content_text

    return content_text(value)


class ZcodeChildStream:
    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.text = ZcodeTextStream()


class ZcodeStream:
    def __init__(self) -> None:
        self.main = ZcodeTextStream()
        self.children: dict[str, ZcodeChildStream] = {}
        self.pending: dict[str, list[dict[str, Any]]] = {}

    def translate(self, s: Any, raw: dict[str, Any]) -> list[str]:
        session = _string_value(raw.get("sessionId"))
        kind = _string_value(raw.get("type"))
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        if session.startswith("sess_subagent_"):
            child = self.children.get(session)
            if child is not None:
                return child.text.event(child.stream, kind, payload)
            # The child may start emitting before session.updated binds its ID.
            if kind in ("model.streaming", "tool.updated", "turn.completed", "turn.failed"):
                self.pending.setdefault(session, []).append(raw)
            return []
        out: list[str] = []
        if s.session_id == "" and session != "":
            out.extend(s.init(session, ""))
        if session != "" and session != s.session_id:
            return []
        if kind == "session.updated" and _string_value(payload.get("taskKind")) == "subagent":
            return out + self.subagent(s, payload)
        if kind == "result":
            usage = raw.get("usage")
            if not isinstance(usage, dict):
                usage = {}
            s.set_usage(
                _int64_value(usage.get("inputTokens")),
                _int64_value(usage.get("outputTokens")),
                _int64_value(usage.get("cacheReadTokens")),
                _int64_value(usage.get("cacheWriteTokens")),
                _int64_value(usage.get("reasoningTokens")),
            )
            return out + s.result(_string_value(raw.get("response")), False)
        return out + self.main.event(s, kind, payload)

    def subagent(self, s: Any, payload: dict[str, Any]) -> list[str]:
        from .agent_cli_stream import ClaudeStream

        call = _string_value(payload.get("toolCallId"))
        task = _string_value(payload.get("taskId"))
        status = _string_value(payload.get("status"))
        session = _string_value(payload.get("childSessionId"))
        if call == "" or task == "" or not session.startswith("sess_subagent_"):
            return s.subagent_update(call, task, status, "")
        child = self.children.get(session)
        out: list[str] = []
        if child is None:
            child = ZcodeChildStream(ClaudeStream(parent=call))
            self.children[session] = child
            out.extend(s.subagent_update(call, task, "running", ""))
            for frame in self.pending.get(session, []):
                child_payload = frame.get("payload")
                if not isinstance(child_payload, dict):
                    child_payload = {}
                out.extend(child.text.event(child.stream, _string_value(frame.get("type")), child_payload))
            self.pending.pop(session, None)
        if status == "running":
            return out
        return out + s.subagent_update(call, task, status, child.stream.last_text)


def zcode_stream() -> ZcodeStream:
    return ZcodeStream()