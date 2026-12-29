"""Diagnostic evidence collection helpers."""

from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import gin_helpers as gh  # noqa: F401 - module parity

DIAGNOSTIC_TIMELINE_LIMIT = 160
DIAGNOSTIC_PROTOCOL_LINE_LIMIT = 256 << 10

diagnostic_timeline_limit = DIAGNOSTIC_TIMELINE_LIMIT
diagnostic_protocol_line_limit = DIAGNOSTIC_PROTOCOL_LINE_LIMIT

_log = logging.getLogger(__name__)

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PEM_RE = re.compile(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_RE = re.compile(
    r"(?i)((?<![\w-])(?:[\"']?(?:[a-z0-9_-]*(?:api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|"
    r"password|passwd|client[_-]?secret)|authorization|cookie|set-cookie|token|secret)[\"']?)"
    r"\s*[:=]\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;}]+)"
)
_KEY_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|glpat-[A-Za-z0-9_-]+)\b")
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_PATH_RE = re.compile(r"(?:/(?:Users|home|root|tmp|private|var|data|workspace|workspaces|opt|srv)/|[A-Za-z]:\\)[^\s\"'<>;,|]+")

DIAGNOSTIC_REQUEST_ID_RE = re.compile(r"(?i)\b(?:request[ _-]?id|x-request-id)\s*[=:]\s*[\"']?([A-Za-z0-9_.:/-]{4,160})")
DIAGNOSTIC_TRACE_ID_RE = re.compile(r"(?i)\b(?:trace[ _-]?id|x-trace-id)\s*[=:]\s*[\"']?([A-Za-z0-9_.:/-]{4,160})")
DIAGNOSTIC_HTTP_STATUS_RE = re.compile(r"(?i)\b(?:HTTP(?:/[0-9.]+)?\s+|status(?:\s+code)?[\s:=]+)([1-5][0-9]{2})\b")
BARE_AUTH_STATUS_RE = re.compile(r"(?i)\b(401|403)\s+(?:unauthorized|forbidden)\b")
CODEX_DIAGNOSTIC_VERSION_RE = re.compile(r"\b[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _normalize_time(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            return value.astimezone(dt.UTC).replace(tzinfo=None)
        return value
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(float(value), tz=dt.UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _is_zero_time(value: Any) -> bool:
    return value is None or (isinstance(value, dt.datetime) and value.year <= 1)


def truncate_runes(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    return (text or "")[:limit]


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _uget(user: Any, *names: str) -> str:
    value = _attr(user, *names, default="")
    return str(value or "")


def _normalize_cli_version(value: str) -> str:
    try:
        from hhcortex.runtime.cli_version import normalize_cli_version

        return normalize_cli_version(value or "")
    except Exception:
        value = (value or "").strip().removeprefix("v")
        pattern = re.compile(r"\A[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?\Z")
        return value if len(value) <= 80 and pattern.match(value) else ""


class _GitSecretRegistry:
    def __init__(self) -> None:
        self.values: dict[str, float] = {}

    def add(self, token: str) -> None:
        if token:
            self.values[token] = 0.0

    def redact(self, text: str, replacement: str) -> str:
        out = text
        for secret in sorted(self.values.keys(), key=len, reverse=True):
            if secret:
                out = out.replace(secret, replacement)
        return out


git_secret_redactions = _GitSecretRegistry()


def sanitize_assistant_diagnostic(text: str, user: Any, limit: int) -> str:
    claude_secret = ""
    try:
        from hhcortex.domain.user import split_claude_code_credential

        claude_secret = split_claude_code_credential(_uget(user, "claude_code_api_key", "ClaudeCodeAPIKey"))[0]
    except Exception:
        claude_secret = _uget(user, "claude_code_api_key", "ClaudeCodeAPIKey")
    secrets = [
        _uget(user, "code_buddy_api_key", "CodeBuddyAPIKey"),
        _uget(user, "codex_api_key", "CodexAPIKey"),
        claude_secret,
        _uget(user, "git_token", "GitToken"),
        _uget(user, "gongfeng_refresh_token", "GongfengRefreshToken"),
    ]
    credentials = _attr(user, "agent_cli_credentials", "AgentCLICredentials", default={}) or {}
    if isinstance(credentials, dict):
        for credential in credentials.values():
            secrets.append(str(_attr(credential, "api_key", "APIKey", default="") or ""))
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            text = text.replace(secret, "<redacted>")
    text = git_secret_redactions.redact(text, "<redacted>")
    text = _ANSI_RE.sub("", text)
    text = _PEM_RE.sub("<redacted private key>", text)
    text = _BEARER_RE.sub(r"\1 <redacted>", text)
    text = _SECRET_RE.sub(r"\1<redacted>", text)
    text = _KEY_RE.sub("<redacted>", text)

    def _rewrite_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parsed = urlsplit(raw)
        except Exception:
            return "<redacted URL>"
        netloc = parsed.netloc.rsplit("@", 1)[-1]
        path = parsed.path
        if "/mcp/" in path:
            path = "/mcp/<redacted>"
        return urlunsplit((parsed.scheme, netloc, path, "", ""))

    text = _URL_RE.sub(_rewrite_url, text)
    text = _PATH_RE.sub("<path>", text)
    return truncate_runes(text, limit)


sanitizeAssistantDiagnostic = sanitize_assistant_diagnostic


def _get_string(mapping: Any, key: str) -> str:
    if not isinstance(mapping, dict):
        return ""
    value = mapping.get(key)
    return value if isinstance(value, str) else ""


def append_timeline_locked(collector: Any, event: Any) -> None:
    collector.timeline_sequence += 1
    event.sequence = collector.timeline_sequence
    if _is_zero_time(event.at):
        event.at = _now()
    timeline = collector.report.timeline
    if len(timeline) >= DIAGNOSTIC_TIMELINE_LIMIT:
        collector.report.timeline = timeline[:24] + timeline[25:]
        drop_locked(collector, "timeline", 1)
    collector.report.timeline.append(event)


def drop_locked(collector: Any, kind: str, n: int) -> None:
    collector.report.truncated = True
    if collector.report.dropped is None:
        collector.report.dropped = {}
    collector.report.dropped[kind] = collector.report.dropped.get(kind, 0) + int(n)


def platform(collector: Any, kind: str, message: str, user: Any = None) -> None:
    if collector is None:
        return
    from hhcortex.domain.models import AssistantDiagnosticEvent

    event = AssistantDiagnosticEvent(
        kind=kind,
        source="platform",
        message=sanitize_assistant_diagnostic(message or "", user, 2048),
    )
    with collector.lock:
        append_timeline_locked(collector, event)
        gid = collector.report.generation_id
    try:
        from .assistant_diagnostic_environment import assistant_diagnostic_instance

        instance_id = getattr(assistant_diagnostic_instance, "instance_id", "")
    except Exception:
        instance_id = ""
    _log.info("assistant diagnostic=%s instance=%s event=%s: %s", gid, instance_id, kind, event.message)


def terminate(collector: Any, code: str, message: str, user: Any = None) -> None:
    if collector is None:
        return
    from hhcortex.domain.models import AssistantDiagnosticEvent, AssistantDiagnosticTermination

    message = sanitize_assistant_diagnostic(message or "", user, 2048)
    with collector.lock:
        if collector.report.termination is not None:
            return
        now = _now()
        collector.report.termination = AssistantDiagnosticTermination(
            at=now,
            code=code,
            source="platform",
            message=message,
        )
        append_timeline_locked(
            collector,
            AssistantDiagnosticEvent(
                at=now,
                source="platform",
                kind="generation.termination",
                code=code,
                message=message,
            ),
        )
        gid = collector.report.generation_id
    try:
        from .assistant_diagnostic_environment import assistant_diagnostic_instance

        instance_id = getattr(assistant_diagnostic_instance, "instance_id", "")
    except Exception:
        instance_id = ""
    _log.info("assistant diagnostic=%s instance=%s termination=%s: %s", gid, instance_id, code, message)


def record_cli_version_attempt(attempt: Any, version: str, source: str) -> None:
    version = _normalize_cli_version(version)
    if version == "":
        return
    if source not in ("managed_inventory", "package_metadata", "version_probe"):
        return

    def _update(att: Any) -> None:
        if att.cli_version == "":
            att.cli_version = version
            att.version_source = source
        if source == "managed_inventory" and att.binary_source != "explicit_override":
            att.binary_source = source

    attempt.update(_update)


def process_event(attempt: Any, event: Any) -> None:
    if attempt is None:
        return
    name = str(_attr(event, "name", default="") or "")
    attributes = _attr(event, "attributes", default={}) or {}
    if name == "cli.version":
        version = _attr(attributes, "version", default="") or ""
        source = _attr(attributes, "source", default="") or ""
        record_cli_version_attempt(attempt, str(version), str(source))
        return
    now = _normalize_time(_attr(event, "timestamp", default=None)) or _now()
    message = str(_attr(event, "message", default="") or "")

    def _update(att: Any) -> None:
        from hhcortex.domain.models import AssistantDiagnosticEvent, AssistantDiagnosticProcess

        if att.process is None:
            att.process = AssistantDiagnosticProcess(state="not_started")
        p = att.process
        if name == "process.started":
            pid = _attr(attributes, "pid", default=0)
            p.pid = int(pid or 0) if isinstance(pid, (int, float)) else 0
            p.state = "running"
            p.started_at = now
        elif name == "process.start_failed":
            p.state = "start_failed"
            p.finished_at = now
        elif name == "process.finished":
            if p.state != "start_failed":
                p.state = "exited"
            p.finished_at = now
            signal = _attr(attributes, "signal", default="")
            p.signal = str(signal or "")
            user_cpu = _attr(attributes, "userCpuMs", "user_cpu_ms", default=0)
            system_cpu = _attr(attributes, "systemCpuMs", "system_cpu_ms", default=0)
            p.user_cpu_ms = int(user_cpu or 0) if isinstance(user_cpu, (int, float)) else 0
            p.system_cpu_ms = int(system_cpu or 0) if isinstance(system_cpu, (int, float)) else 0
            code = _attr(attributes, "exitCode", "exit_code", default=None)
            if isinstance(code, (int, float)) and not isinstance(code, bool):
                att.exit_code = int(code)
            if bool(_attr(attributes, "outputIncomplete", "output_incomplete", default=False)):
                drop_locked(attempt.d, "processOutputIncomplete", 1)
        elif name == "process.stdout":
            p.stdout_lines += 1
            if p.first_stdout_at is None:
                p.first_stdout_at = now
            p.last_stdout_at = now
        elif name == "process.stderr":
            p.stderr_lines += 1
            if p.first_stderr_at is None:
                p.first_stderr_at = now
            p.last_stderr_at = now
        if name not in ("process.stdout", "process.stderr"):
            timeline_event = AssistantDiagnosticEvent(
                at=now,
                source="process",
                kind=name,
                attempt_id=attempt.id,
            )
            if name == "process.start_failed":
                timeline_event.message = sanitize_assistant_diagnostic(message, attempt.user, 1024)
            if name == "process.finished" and p.signal != "":
                timeline_event.message = "signal: " + p.signal
            append_timeline_locked(attempt.d, timeline_event)

    attempt.update(_update)


def diagnostic_text_metadata(event: Any) -> None:
    message = event.message or ""
    if event.request_id == "":
        match = DIAGNOSTIC_REQUEST_ID_RE.search(message)
        if match:
            event.request_id = match.group(1)
    if event.trace_id == "":
        match = DIAGNOSTIC_TRACE_ID_RE.search(message)
        if match:
            event.trace_id = match.group(1)
    if event.status_code == 0:
        event.status_code = assistant_http_status(message)


def is_credential_rejection(text: str) -> bool:
    value = (text or "").strip()
    return len(value) < 120 and (
        value.startswith(("401 ", "403 ")) or value in ("401", "403")
    )


def assistant_http_status(text: str) -> int:
    value = text or ""
    matches = list(DIAGNOSTIC_HTTP_STATUS_RE.finditer(value))
    if matches:
        try:
            return int(matches[-1].group(1))
        except ValueError:
            return 0
    if is_credential_rejection(value):
        try:
            return int(value.strip()[:3])
        except ValueError:
            return 0
    match = BARE_AUTH_STATUS_RE.search(value)
    if match:
        return int(match.group(1))
    return 0


def is_placeholder_retry_event(event: Any) -> bool:
    if event is None:
        return False
    return event.request_id == "" and (event.message or "").strip().startswith("Reconnecting...")


def record_event(attempt: Any, event: Any) -> None:
    event.source = "cli"
    event.attempt_id = attempt.id
    diagnostic_text_metadata(event)

    def _update(att: Any) -> None:
        is_err = (
            "error" in (event.kind or "")
            or "fail" in (event.kind or "")
            or event.status_code >= 400
        )
        if is_err and (
            att.first_error is None
            or (is_placeholder_retry_event(att.first_error) and not is_placeholder_retry_event(event))
        ):
            att.first_error = copy.deepcopy(event)
        if len(att.events) == 40:
            att.events = att.events[:8] + att.events[9:]
            drop_locked(attempt.d, "protocolEvents", 1)
        att.events.append(event)
        append_timeline_locked(attempt.d, event)

    attempt.update(_update)


def diagnostic_tool_status(failed: bool) -> str:
    return "failed" if failed else "completed"


def tool_start(
    collector: Any,
    source: str,
    tool_id: str,
    name: str,
    parent: str,
    attempt_id: str,
    user: Any,
) -> str:
    if collector is None:
        return ""
    from hhcortex.domain.models import AssistantDiagnosticEvent, AssistantDiagnosticTool

    with collector.lock:
        if tool_id == "":
            collector.tool_sequence += 1
            tool_id = f"gateway/{collector.tool_sequence}"
        tool_id = sanitize_assistant_diagnostic(tool_id, user, 160)
        for tool in collector.report.tools:
            if tool.id == tool_id and tool.source == source and tool.attempt_id == attempt_id:
                if name != "":
                    tool.name = sanitize_assistant_diagnostic(name, user, 120)
                return tool_id
        if len(collector.report.tools) >= 80:
            drop_idx = -1
            for idx, tool in enumerate(collector.report.tools):
                if tool.status == "completed":
                    drop_idx = idx
                    break
            if drop_idx == -1:
                drop_idx = 0
            tools = collector.report.tools
            collector.report.tools = tools[:drop_idx] + tools[drop_idx + 1 :]
            drop_locked(collector, "tools", 1)
        now = _now()
        safe_name = sanitize_assistant_diagnostic(name, user, 120)
        collector.report.tools.append(
            AssistantDiagnosticTool(
                id=tool_id,
                attempt_id=attempt_id,
                source=source,
                name=safe_name,
                parent_id=sanitize_assistant_diagnostic(parent, user, 160),
                status="running",
                started_at=now,
            ),
        )
        append_timeline_locked(
            collector,
            AssistantDiagnosticEvent(
                at=now,
                source=source,
                kind="tool.started",
                attempt_id=attempt_id,
                tool_id=tool_id,
                tool=safe_name,
            ),
        )
        return tool_id


def tool_end(
    collector: Any,
    source: str,
    tool_id: str,
    attempt_id: str,
    status: str,
    message: str,
    exit_code: int | None,
    user: Any,
) -> None:
    if collector is None:
        return
    from hhcortex.domain.models import AssistantDiagnosticEvent

    with collector.lock:
        for idx in range(len(collector.report.tools) - 1, -1, -1):
            tool = collector.report.tools[idx]
            if (
                tool.id != tool_id
                or tool.source != source
                or tool.attempt_id != attempt_id
                or tool.finished_at is not None
            ):
                continue
            now = _now()
            tool.finished_at = now
            tool.exit_code = exit_code
            tool.status = status
            event = AssistantDiagnosticEvent(
                at=now,
                source=source,
                kind="tool." + status,
                attempt_id=attempt_id,
                tool_id=tool_id,
                tool=tool.name,
            )
            if status == "failed":
                tool.error = sanitize_assistant_diagnostic(message or "", user, 1024)
                if tool.error == "":
                    tool.error = "工具返回失败标记，未提供错误详情"
                event.message = tool.error
                diagnostic_text_metadata(event)
                tool.status_code = event.status_code
                tool.request_id = event.request_id
                tool.trace_id = event.trace_id
            append_timeline_locked(collector, event)
            return


def diagnostic_error_text(raw: Any) -> str:
    if isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
        if len(raw_bytes) > 256 << 10:
            raw_bytes = raw_bytes[: 256 << 10]
        try:
            value = json.loads(raw_bytes.decode("utf-8", "replace"))
        except Exception:
            return ""
    elif isinstance(raw, str):
        value = raw if len(raw) <= (256 << 10) else raw[: 256 << 10]
        try:
            value = json.loads(value)
        except Exception:
            return ""
    else:
        value = raw
    if isinstance(value, str):
        return truncate_runes(value, 2048)
    if isinstance(value, list):
        text = ""
        for block in value:
            if isinstance(block, dict) and block.get("type") == "text":
                text += str(block.get("text", "")) + "\n"
                if len(text) > 8192:
                    break
        return truncate_runes(text.strip(), 2048)
    if isinstance(value, dict):
        message = value.get("message")
        error = value.get("error")
        if not isinstance(message, str):
            message = ""
        if not isinstance(error, str):
            error = ""
        return truncate_runes((message + " " + error).strip(), 2048)
    return ""


def _field_list(obj: Any, key: str) -> list[Any]:
    value = obj.get(key) if isinstance(obj, dict) else None
    return value if isinstance(value, list) else []


def tools_event(attempt: Any, line: str, events: list[Any]) -> None:
    if attempt is None or len(line) > DIAGNOSTIC_PROTOCOL_LINE_LIMIT:
        return
    try:
        event = json.loads(line)
    except Exception:
        return
    if not isinstance(event, dict):
        return
    event_type = str(event.get("type", "") or "")
    parent = str(event.get("parent_tool_use_id", "") or "")
    nested_event = event.get("event") if isinstance(event.get("event"), dict) else {}
    block = nested_event.get("content_block") if isinstance(nested_event.get("content_block"), dict) else {}
    if (
        event_type == "stream_event"
        and str(nested_event.get("type", "") or "") == "content_block_start"
        and str(block.get("type", "") or "") == "tool_use"
    ):
        tool_start(
            attempt.d,
            "cli",
            str(block.get("id", "") or ""),
            str(block.get("name", "") or ""),
            parent,
            attempt.id,
            attempt.user,
        )
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    content = _field_list(message, "content")
    errors_by_tool: dict[str, Any] = {}
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type", "") or "")
        if event_type == "assistant" and item_type == "tool_use" and str(item.get("id", "") or "") != "":
            tool_start(
                attempt.d,
                "cli",
                str(item.get("id", "") or ""),
                str(item.get("name", "") or ""),
                parent,
                attempt.id,
                attempt.user,
            )
        elif (
            event_type == "user"
            and item_type == "tool_result"
            and bool(item.get("is_error"))
            and str(item.get("tool_use_id", "") or "") != ""
        ):
            errors_by_tool[str(item.get("tool_use_id", "") or "").strip()] = item.get("content")
    for item in events or []:
        kind = _attr(item, "kind", default="")
        if kind != "toolDone":
            continue
        status = str(_attr(item, "outcome", default="") or "")
        if status == "":
            status = diagnostic_tool_status(bool(_attr(item, "failed", default=False)))
        elif status == "stopped":
            status = "cancelled"
        tool_id = str(_attr(item, "id", default="") or "")
        message_text = ""
        raw = errors_by_tool.get(tool_id)
        if status == "failed" and raw is not None and raw != "":
            message_text = diagnostic_error_text(raw)
        tool_end(attempt.d, "cli", tool_id, attempt.id, status, message_text, None, attempt.user)


def native_milestone(raw: dict[str, Any]) -> tuple[str, bool]:
    if not isinstance(raw, dict):
        return "", False
    result = raw.get("result") if isinstance(raw.get("result"), dict) else {}

    def get(v: dict[str, Any], key: str) -> str:
        value = v.get(key) if isinstance(v, dict) else None
        return value if isinstance(value, str) else ""

    event_sub = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    method = get(raw, "method")
    kind = get(raw, "type")
    if (kind == "system" and get(raw, "subtype") == "init") or get(result, "userAgent") != "" or raw.get("event") == "init":
        return "cli.initialized", True
    if method == "turn/started" or kind == "turn_start":
        return "model.turn_started", False
    if (
        method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta")
        or (kind == "stream_event" and get(event_sub, "type") == "content_block_delta")
        or kind in ("model.streaming", "message_update")
    ):
        return "model.first_output_delta", True
    if method == "turn/completed":
        return "model.turn_finished", False
    if kind in ("result", "final", "agent_end"):
        return "protocol.result_received", False
    return "", False


def native_metadata(attempt: Any, raw: dict[str, Any]) -> None:
    if not isinstance(raw, dict):
        return

    def get(v: Any, key: str) -> str:
        value = v.get(key) if isinstance(v, dict) else None
        return value if isinstance(value, str) else ""

    params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
    result = raw.get("result") if isinstance(raw.get("result"), dict) else {}
    version = ""
    for key in ("claude_code_version", "codebuddy_version", "cliVersion"):
        value = _normalize_cli_version(get(raw, key))
        if value != "":
            version = value
    agent = get(result, "userAgent")
    if "codex" in agent:
        match = CODEX_DIAGNOSTIC_VERSION_RE.search(agent)
        if match:
            value = _normalize_cli_version(match.group(0))
            if value != "":
                version = value
    method = get(raw, "method")
    milestone, dedupe = native_milestone(raw)

    def _update(att: Any) -> None:
        from hhcortex.domain.models import AssistantDiagnosticEvent

        if version != "":
            att.cli_version = version
            att.version_source = "native_handshake"
        elif att.engine == "zcode" and get(raw, "type") == "session.updated":
            payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
            headers = payload.get("requestHeaders") if isinstance(payload.get("requestHeaders"), dict) else {}
            value = _normalize_cli_version(get(headers, "x-zcode-app-version"))
            if value != "":
                att.cli_version = value
                att.version_source = "native_protocol"
        for key in ("session_id", "sessionId", "sessionID", "conversation_id"):
            ident = get(raw, key)
            if ident != "":
                att.native_session_id = sanitize_assistant_diagnostic(ident, attempt.user, 160)
        ident = get(params, "threadId")
        if ident != "":
            att.native_session_id = sanitize_assistant_diagnostic(ident, attempt.user, 160)
        thread = result.get("thread") if isinstance(result.get("thread"), dict) else None
        if thread is not None and get(thread, "id") != "":
            att.native_session_id = sanitize_assistant_diagnostic(get(thread, "id"), attempt.user, 160)
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else None
        if turn is not None and get(turn, "id") != "":
            att.native_turn_id = sanitize_assistant_diagnostic(get(turn, "id"), attempt.user, 160)
        if milestone != "":
            if dedupe:
                for existing in attempt.d.report.timeline:
                    if existing.attempt_id == attempt.id and existing.kind == milestone:
                        return
            append_timeline_locked(
                attempt.d,
                AssistantDiagnosticEvent(
                    source="cli",
                    kind=milestone,
                    attempt_id=attempt.id,
                ),
            )

    attempt.update(_update)
    if method not in ("item/started", "item/completed"):
        return
    item = params.get("item") if isinstance(params.get("item"), dict) else {}
    item_id = get(item, "id")
    name = ""
    item_type = get(item, "type")
    if item_type == "mcpToolCall":
        name = "mcp__" + get(item, "server") + "__" + get(item, "tool")
    elif item_type == "commandExecution":
        name = "Bash"
    elif item_type == "webSearch":
        name = "WebSearch"
    if item_id == "" or name == "":
        return
    tool_start(attempt.d, "cli", item_id, name, "", attempt.id, attempt.user)
    if method == "item/completed":
        exit_code: int | None = None
        raw_exit = item.get("exitCode")
        if isinstance(raw_exit, (int, float)) and not isinstance(raw_exit, bool):
            exit_code = int(raw_exit)
        status = get(item, "status")
        failed = (
            status in ("failed", "declined")
            or item.get("error") is not None
            or (exit_code is not None and exit_code != 0)
        )
        message = ""
        if failed:
            data = json.dumps(item.get("error"))
            message = diagnostic_error_text(data)
            if message == "" and exit_code is not None:
                message = f"工具进程退出码 {exit_code}"
        tool_end(
            attempt.d,
            "cli",
            item_id,
            attempt.id,
            diagnostic_tool_status(failed),
            message,
            exit_code,
            attempt.user,
        )


appendTimelineLocked = append_timeline_locked
diagnosticTextMetadata = diagnostic_text_metadata
diagnosticToolStatus = diagnostic_tool_status
diagnosticErrorText = diagnostic_error_text
assistantHTTPStatus = assistant_http_status
isPlaceholderRetryEvent = is_placeholder_retry_event
nativeMilestone = native_milestone


class AssistantDiagnosticEvidenceMixin:
    """Diagnostic evidence helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "BARE_AUTH_STATUS_RE",
    "CODEX_DIAGNOSTIC_VERSION_RE",
    "DIAGNOSTIC_HTTP_STATUS_RE",
    "DIAGNOSTIC_PROTOCOL_LINE_LIMIT",
    "DIAGNOSTIC_REQUEST_ID_RE",
    "DIAGNOSTIC_TIMELINE_LIMIT",
    "DIAGNOSTIC_TRACE_ID_RE",
    "AssistantDiagnosticEvidenceMixin",
    "append_timeline_locked",
    "assistant_http_status",
    "diagnostic_error_text",
    "diagnostic_text_metadata",
    "diagnostic_tool_status",
    "drop_locked",
    "git_secret_redactions",
    "is_credential_rejection",
    "is_placeholder_retry_event",
    "native_metadata",
    "native_milestone",
    "platform",
    "process_event",
    "record_cli_version_attempt",
    "record_event",
    "register_routes",
    "sanitize_assistant_diagnostic",
    "terminate",
    "tool_end",
    "tool_start",
    "tools_event",
    "truncate_runes",
]