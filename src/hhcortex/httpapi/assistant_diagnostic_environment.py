"""Diagnostic environment and attempt configuration."""

from __future__ import annotations

import datetime as dt
import os
import platform
import sys
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from . import gin_helpers as gh  # noqa: F401 - kept for duck-typed module parity

PLATFORM_VERSION_DEVELOPMENT = "development"


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    out = ""
    while value > 0:
        value, rem = divmod(value, 36)
        out = digits[rem] + out
    return out


def new_assistant_session_id() -> str:
    import time

    return "af" + _base36(time.time_ns())


def _normalized_os() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def _normalized_arch() -> str:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "x86": "386",
        "i386": "386",
        "i686": "386",
    }
    return mapping.get(machine, machine)


def _initial_instance() -> Any:
    from hhcortex.domain.models import AssistantDiagnosticEnvironment

    return AssistantDiagnosticEnvironment(
        platform_version=PLATFORM_VERSION_DEVELOPMENT,
        go_version="python" + platform.python_version(),
        os=_normalized_os(),
        arch=_normalized_arch(),
        instance_id="api-" + new_assistant_session_id(),
        instance_started_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )


try:
    assistant_diagnostic_instance = _initial_instance()
except Exception:
    assistant_diagnostic_instance = None


def assistant_diagnostic_environment() -> Any:
    base = assistant_diagnostic_instance
    if base is None:
        base = _initial_instance()
    return replace(base)


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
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


def _engine_of(req: Any) -> str:
    executor = _attr(req, "executor", default="") or ""
    model = _attr(req, "model", default="") or ""
    try:
        from .assistant_engines import assistant_request_model

        ident = assistant_request_model(executor, model)
        from .assistant_engines import assistant_model_engine

        engine, _ = assistant_model_engine(ident)
        return engine
    except Exception:
        from .feature_model import assistant_model_engine

        engine, _ = assistant_model_engine(model)
        return engine


def _normalize_endpoint(endpoint: str) -> str:
    try:
        parsed = urlsplit(endpoint)
    except Exception:
        return endpoint
    host = parsed.netloc.rsplit("@", 1)[-1]
    if parsed.hostname and host:
        return f"{parsed.scheme}://{host}"
    return endpoint


def configure_attempt(attempt: Any, binary: str, req: Any) -> None:
    if attempt is None:
        return
    from .assistant_diagnostic_evidence import sanitize_assistant_diagnostic

    user = getattr(attempt, "user", None)
    engine = _engine_of(req)
    endpoint, protocol = "", "stream-json"
    if engine == "codex":
        endpoint = _attr(user, "codex_base_url", "CodexBaseURL", default="") or ""
        protocol = "responses / app-server JSON-RPC"
        if endpoint == "":
            endpoint = "https://api.openai.com/v1"
    elif engine == "claude-code":
        endpoint = _attr(user, "claude_code_base_url", "ClaudeCodeBaseURL", default="") or ""
        protocol = "messages / stream-json"
        if endpoint == "":
            endpoint = "https://api.anthropic.com"
    elif engine == "codebuddy":
        env = str(_attr(user, "code_buddy_internet_environment", "CodeBuddyInternetEnvironment", default="") or "").strip()
        if env == "":
            env = "default"
        endpoint = "CLI-managed (" + env + ")"
    else:
        credentials = _attr(user, "agent_cli_credentials", "AgentCLICredentials", default={}) or {}
        credential = credentials.get(engine) if isinstance(credentials, dict) else None
        endpoint = str(_attr(credential, "base_url", "BaseURL", default="") or "")
        protocol = str(_attr(credential, "protocol", "Protocol", default="") or "")
    endpoint = _normalize_endpoint(endpoint)
    binary_source = "discovered"
    key = "AGENTFLOW_" + engine.upper().replace("-", "_") + "_BIN"
    if engine == "claude-code":
        key = "AGENTFLOW_CLAUDE_BIN"
    remote_binary = bool(_attr(req, "remote_binary", "RemoteBinary", default=False))
    if not remote_binary:
        if os.getenv(key, "").strip() == binary:
            binary_source = "explicit_override"
        else:
            root = os.getenv("AGENTFLOW_MANAGED_CLI_ROOT", "").strip()
            if root:
                root_clean = os.path.normpath(root)
                if binary.startswith(root_clean + os.sep):
                    binary_source = "managed_inventory"
    effort = str(_attr(req, "effort", "Effort", default="") or "")

    def _update(att: Any) -> None:
        att.version_source = "not_reported"
        att.binary_source = binary_source
        att.endpoint = sanitize_assistant_diagnostic(endpoint, user, 300)
        att.protocol = sanitize_assistant_diagnostic(protocol, user, 80)
        att.effort = sanitize_assistant_diagnostic(effort, user, 40)

    attempt.update(_update)


assistantDiagnosticEnvironment = assistant_diagnostic_environment


class AssistantDiagnosticEnvironmentMixin:
    """Diagnostic environment helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "AssistantDiagnosticEnvironmentMixin",
    "assistant_diagnostic_environment",
    "assistant_diagnostic_instance",
    "configure_attempt",
    "new_assistant_session_id",
    "register_routes",
]