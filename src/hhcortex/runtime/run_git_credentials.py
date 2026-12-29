"""Ephemeral command-lifetime Git credential relay for run commands."""

from __future__ import annotations

import asyncio
import base64
import copy
import datetime as dt
import json
import secrets
from collections.abc import Callable
from typing import Any

from hhcortex.domain.user import git_username

from .command_binding import (
    BIND_GIT,
    GIT_HOSTS_ENV,
    SESSION_GATEWAY_ENV,
    workspace_git_hosts,
)
from .core import CommandSpec, merge_environment_maps, sandbox_driver

GIT_CREDENTIAL_METHOD = "agentflow/gitCredential"

WORKSPACE_GIT_SECRET_ENVIRONMENT = [
    "AGENTFLOW_GIT_TOKEN",
    "AGENTFLOW_GIT_HTTP_USER",
    "AGENTFLOW_GIT_HTTP_PASSWORD",
    "AGENTFLOW_GIT_HTTP_HOST",
    "AGENTFLOW_GIT_HTTP_URL_HOST",
    "AGENTFLOW_GIT_HTTP_SCHEME",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GITLAB_TOKEN",
    "GLAB_TOKEN",
    "TEA_TOKEN",
    "CNB_TOKEN",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_CONFIG_PARAMETERS",
]

workspaceGitSecretEnvironment = WORKSPACE_GIT_SECRET_ENVIRONMENT
gitCredentialMethod = GIT_CREDENTIAL_METHOD

_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"
)
_PATH_SEGMENT_SAFE = _UNRESERVED | frozenset("$&+:=@")


def _noop() -> None:
    return None


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_cancelled = getattr(ctx, "is_cancelled", None)
    if callable(is_cancelled):
        try:
            return bool(is_cancelled())
        except Exception:
            return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            return check() is not None
        except Exception:
            return True
    return False


def with_command_environment(command: CommandSpec, values: dict[str, str] | None) -> CommandSpec:
    """Return a copy of command with merged environment values."""
    bound = copy.copy(command)
    bound.environment = merge_environment_maps(getattr(command, "environment", None) or {}, values or {})
    try:
        from .sandbox_manager import bind_runner_login_lease
    except Exception:
        bind_runner_login_lease = None
    if callable(bind_runner_login_lease):
        try:
            updated = bind_runner_login_lease(bound)
            if updated is not None:
                return updated
        except Exception:
            pass
    environment = dict(getattr(bound, "environment", None) or {})
    lease_id = environment.pop("AGENTFLOW_RUNNER_LOGIN_TOKEN", "")
    if lease_id != "":
        bound.environment = environment
    return bound


WithCommandEnvironment = with_command_environment
withCommandEnvironment = with_command_environment


def command_environment(command: CommandSpec) -> dict[str, str]:
    """Return a copy of the closed task-scoped command environment."""
    return merge_environment_maps(getattr(command, "environment", None) or {}, None)


CommandEnvironment = command_environment


def _cred_attr(credential: Any, name: str, default: Any = "") -> Any:
    if isinstance(credential, dict):
        return credential.get(name, default)
    return getattr(credential, name, default)


def run_git_hosts(credentials: Any) -> dict[str, str]:
    hosts: dict[str, str] = {}
    creds = getattr(credentials, "git_http_credentials", None)
    if not isinstance(creds, dict):
        return hosts
    for host, credential in creds.items():
        if _cred_attr(credential, "token", "") != "":
            hosts[str(host)] = str(_cred_attr(credential, "platform", "") or "")
    return hosts


runGitHosts = run_git_hosts


def _go_query_escape(value: str) -> str:
    out: list[str] = []
    for byte in value.encode("utf-8", errors="surrogateescape"):
        char = chr(byte) if byte < 128 else ""
        if char and char in _UNRESERVED:
            out.append(char)
        elif byte == 0x20:
            out.append("+")
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def _go_path_escape(value: str) -> str:
    out: list[str] = []
    for byte in value.encode("utf-8", errors="surrogateescape"):
        char = chr(byte) if byte < 128 else ""
        if char and char in _PATH_SEGMENT_SAFE:
            out.append(char)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def redact_run_git_secrets(text: str, credentials: Any) -> str:
    creds = getattr(credentials, "git_http_credentials", None)
    if not isinstance(creds, dict):
        return text
    for credential in creds.values():
        token = str(_cred_attr(credential, "token", "") or "")
        if token == "":
            continue
        username = git_username(credential)
        basic = base64.b64encode(f"{username}:{token}".encode()).decode("ascii").rstrip("=")
        for secret in (token, _go_query_escape(token), _go_path_escape(token), basic):
            text = text.replace(secret, "[redacted]")
    return text


redactRunGitSecrets = redact_run_git_secrets


def run_git_event_sink(sink: Callable[[Any], None] | None, credentials: Any) -> Callable[[Any], None] | None:
    if sink is None:
        return None

    def wrapped(event: Any) -> None:
        try:
            masked = redact_run_git_secrets(str(getattr(event, "message", "") or ""), credentials)
        except Exception:
            masked = str(getattr(event, "message", "") or "")
        try:
            event.message = masked
        except Exception:
            try:
                event = copy.copy(event)
                event.message = masked
            except Exception:
                pass
        sink(event)

    return wrapped


runGitEventSink = run_git_event_sink


def _expiry_unix(credential: Any) -> int:
    expires_at = _cred_attr(credential, "expires_at", None)
    if expires_at is None:
        return 0
    if isinstance(expires_at, (int, float)):
        return int(expires_at)
    if isinstance(expires_at, dt.datetime):
        value = expires_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        return int(value.timestamp())
    return 0


async def prepare_run_git_binding(
    ctx: Any,
    sandbox: Any,
    command: CommandSpec,
    credentials: Any,
) -> tuple[CommandSpec, Callable[[], None], BaseException | None]:
    """Lend LOOP commands an authenticated, command-lifetime credential relay."""
    noop: Callable[[], None] = _noop
    bindings = list(getattr(command, "credential_bindings", None) or [])
    if BIND_GIT not in bindings:
        return command, noop, None
    updated = copy.copy(command)
    environment = dict(getattr(command, "environment", None) or {})
    if not getattr(command, "private_home", False) and environment.get("HOME", "") == "":
        updated.private_home = True
    hosts = run_git_hosts(credentials)
    secrets_by_host: dict[str, Any] = {}
    creds = getattr(credentials, "git_http_credentials", None)
    if isinstance(creds, dict):
        for host in hosts:
            if host in creds:
                secrets_by_host[host] = creds[host]
    try:
        credentials.git_http_hosts = hosts
    except Exception:
        pass
    updated = with_command_environment(updated, {GIT_HOSTS_ENV: workspace_git_hosts(hosts)})
    if not secrets_by_host:
        return updated, noop, None
    token = secrets.token_hex(24)

    async def forward(relay_ctx: Any, _token: str, raw: bytes | str) -> bytes:
        from hhcortex import gitwork

        result = {"username": "", "password": "", "password_expiry_utc": 0, "platform": ""}
        try:
            data = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
            if len(data) <= 4096:
                try:
                    request = json.loads(data.decode("utf-8"))
                except ValueError:
                    request = None
                if (
                    isinstance(request, dict)
                    and request.get("method") == GIT_CREDENTIAL_METHOD
                    and not _ctx_cancelled(relay_ctx)
                ):
                    params = request.get("params")
                    if isinstance(params, dict):
                        host, ok = gitwork.git_credential_scope(
                            str(params.get("protocol") or ""),
                            str(params.get("host") or ""),
                        )
                        if ok and host in secrets_by_host:
                            credential = secrets_by_host[host]
                            result = {
                                "username": git_username(credential),
                                "password": str(_cred_attr(credential, "token", "") or ""),
                                "password_expiry_utc": _expiry_unix(credential),
                                "platform": str(_cred_attr(credential, "platform", "") or ""),
                            }
        except Exception:
            pass
        payload = {
            "id": 1,
            "jsonrpc": "2.0",
            "result": result,
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    from .conversation_process import start_conversation_relay

    try:
        base, close_relay = await start_conversation_relay(
            ctx, token, forward, sandbox_driver(sandbox) == "docker"
        )
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        return CommandSpec(), noop, exc
    updated = with_command_environment(
        updated, {SESSION_GATEWAY_ENV: base + "/internal/agent-tools/" + token + "/mcp"}
    )
    return updated, close_relay, None


prepareRunGitBinding = prepare_run_git_binding


async def run_git_environment(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    credentials: Any,
) -> tuple[dict[str, str] | None, Callable[[], None], BaseException | None]:
    """Build the short-lived runner process Git environment."""
    from .command_binding import bind_workspace_git_environment

    command, close_relay, err = await prepare_run_git_binding(
        ctx, sandbox, CommandSpec(credential_bindings=[BIND_GIT]), credentials
    )
    if err is not None:
        return None, close_relay, err
    try:
        credentials.git_http_hosts = run_git_hosts(credentials)
    except Exception:
        pass
    env = command_environment(command)
    for key in WORKSPACE_GIT_SECRET_ENVIRONMENT:
        env[key] = ""
    try:
        await bind_workspace_git_environment(ctx, sandbox, workspace, env, credentials)
    except BaseException as exc:
        try:
            close_relay()
        except Exception:
            pass
        return None, _noop, exc
    return env, close_relay, None


RunGitEnvironment = run_git_environment


async def scrub_run_git_credentials(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: CommandSpec,
    credentials: Any,
) -> None:
    """Remove credentials an agent wrote to workspace HOME config."""
    del credentials
    env = getattr(command, "environment", None) or {}
    home = str(env.get("HOME", "") or "")
    if sandbox_driver(sandbox) == "docker" and home.startswith("/workspace/"):
        home = _join(workspace, home[len("/workspace/") :].replace("/", _sep()))
    homes: list[str] = []
    if home != "":
        try:
            rel = _relpath(home, workspace)
        except ValueError:
            rel = ".."
        if rel != ".." and not rel.startswith(".." + _sep()):
            homes.append(home)
    try:
        from .git_workspace_scrub import scrub_workspace_git_secrets

        await scrub_workspace_git_secrets(None, homes, workspace)
    except Exception:
        pass


scrubRunGitCredentials = scrub_run_git_credentials


def _sep() -> str:
    import os

    return os.sep


def _join(base: str, *parts: str) -> str:
    import os

    return os.path.join(base, *parts)


def _relpath(path: str, start: str) -> str:
    import os

    return os.path.relpath(path, start)


__all__ = [
    "GIT_CREDENTIAL_METHOD",
    "WORKSPACE_GIT_SECRET_ENVIRONMENT",
    "CommandEnvironment",
    "RunGitEnvironment",
    "WithCommandEnvironment",
    "command_environment",
    "gitCredentialMethod",
    "prepareRunGitBinding",
    "prepare_run_git_binding",
    "redactRunGitSecrets",
    "redact_run_git_secrets",
    "runGitEventSink",
    "runGitHosts",
    "run_git_environment",
    "run_git_event_sink",
    "run_git_hosts",
    "scrubRunGitCredentials",
    "scrub_run_git_credentials",
    "withCommandEnvironment",
    "workspaceGitSecretEnvironment",
]