"""Prepare command environments and credential bindings."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Mapping
from typing import Any

from hhcortex.domain.constants import GitPlatformOther
from hhcortex.domain.https_host import parse_git_http_endpoint
from hhcortex.domain.user import normalize_git_platform
from hhcortex.gofmt import go_quote

from .identifier import safe_id

BIND_CODEBUDDY = "codebuddy"
BIND_CODEX = "codex"
BIND_CLAUDE_CODE = "claude-code"
BIND_GIT = "git"
BIND_MCP = "mcp"
BIND_AGENT_CLI = "agent-cli"
BIND_GIT_WORKSPACE = "git-workspace"
BIND_EXTRA = "extra"

SESSION_GATEWAY_ENV = "AGENTFLOW_SESSION_GATEWAY"
GIT_HOSTS_ENV = "AGENTFLOW_GIT_HOSTS"
WORKSPACE_GIT_HTTP_BIN = "http-bin"
WORKSPACE_GIT_DISTRIBUTION = "distribution"
WORKSPACE_GIT_BINS_ENV = "AGENTFLOW_WORKSPACE_GIT_BINS"
WORKSPACE_GIT_HTTP_ORIGIN_ENV = "AGENTFLOW_GIT_HTTP_ORIGIN"
WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV = "AGENTFLOW_GIT_HTTP_SYSTEM_GIT"
DOCKER_GIT_TOOLS_MOUNT = "/run/hhcortex-git"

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

GIT_ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  *[Uu]sername*) printf '%s\\n' "${AGENTFLOW_GIT_USER:-private}" ;;
  *) printf '%s\\n' "${AGENTFLOW_GIT_TOKEN-}" ;;
esac
"""


def upsert_env(env: list[str], key: str, value: str) -> list[str]:
    prefix = key + "="
    out: list[str] = []
    found = False
    for kv in env:
        if kv.startswith(prefix):
            if not found:
                out.append(prefix + value)
                found = True
            continue
        out.append(kv)
    if not found:
        out.append(prefix + value)
    return out


def _sandbox_driver(sandbox: Any) -> str:
    if sandbox is not None and hasattr(sandbox, "driver"):
        try:
            value = str(sandbox.driver() or "").strip()
            if value:
                return value
        except Exception:
            pass
    value = getattr(sandbox, "driver_value", None)
    if value:
        return str(value).strip()
    return "local"


def _sandbox_driver_go(sandbox: Any) -> str:
    if sandbox is not None and hasattr(sandbox, "driver"):
        try:
            value = str(sandbox.driver() or "").strip()
            if value:
                return value
        except Exception:
            pass
    value = getattr(sandbox, "driver", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "local"


def _ensure_control_directory(workspace: str, *elements: str) -> str:
    for element in elements:
        if element in ("", ".", "..") or os.path.basename(element) != element:
            raise ValueError(f"invalid AgentFlow control path segment {go_quote(element)}")
    base = os.path.abspath(workspace)
    current = os.path.join(base, ".agentflow")
    try:
        info = os.lstat(current)
    except FileNotFoundError:
        os.makedirs(base, mode=0o700, exist_ok=True)
        os.mkdir(current, 0o700)
    else:
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError("workspace path is a symlink: .agentflow")
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"runtime path is not a real directory: {current}")
    for element in elements:
        current = os.path.join(current, element)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            os.mkdir(current, 0o700)
            continue
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"workspace path is a symlink: {element}")
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"runtime path is not a real directory: {current}")
    return current


def _reset_control_directory(workspace: str, *elements: str) -> str:
    if not elements:
        raise ValueError("missing AgentFlow control directory")
    parent = _ensure_control_directory(workspace, *elements[:-1])
    name = elements[-1]
    if name in ("", ".", "..") or os.path.basename(name) != name:
        raise ValueError(f"invalid AgentFlow control path segment {go_quote(name)}")
    target = os.path.join(parent, name)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"workspace path is a symlink: {name}")
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(target, ignore_errors=False)
        else:
            os.unlink(target)
    os.mkdir(target, 0o700)
    return target


def bind_telemetry_environment(env: dict[str, str], telemetry: Any, provider: str) -> None:
    if telemetry is None:
        return
    from hhcortex.observability import collector_traces_url

    run_id = getattr(telemetry, "run_id", "")
    node_id = getattr(telemetry, "node_id", "")
    env["AGENTFLOW_RUN_ID"] = run_id
    env["AGENTFLOW_NODE_ID"] = node_id
    if provider == "codebuddy":
        env["CODEBUDDY_CODE_ENABLE_TELEMETRY"] = "1"
    elif provider == "claude-code":
        env["CLAUDE_CODE_ENABLE_TELEMETRY"] = "1"
    env["OTEL_TRACES_EXPORTER"] = "otlp"
    env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
    env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = collector_traces_url()
    env["OTEL_LOG_TOOL_DETAILS"] = "1"
    attributes = f"agentflow.run_id={run_id},agentflow.node_id={node_id}"
    if provider == "":
        attributes += ",service.name=agentflow"
    else:
        attributes += f",agentflow.executor_kind={provider},service.name=agentflow-{provider}"
    env["OTEL_RESOURCE_ATTRIBUTES"] = attributes


def codex_user_provider_argv(argv: list[str], base_url: str) -> list[str]:
    if len(argv) < 2:
        raise ValueError("invalid Codex invocation")
    base_url = (base_url or "").strip()
    if base_url == "":
        base_url = "https://api.openai.com/v1"
    config = [
        "-c",
        'model_provider="agentflow_user"',
        "-c",
        'model_providers.agentflow_user.name="User API"',
        "-c",
        "model_providers.agentflow_user.base_url=" + go_quote(base_url),
        "-c",
        'model_providers.agentflow_user.env_key="CODEX_API_KEY"',
        "-c",
        'model_providers.agentflow_user.wire_api="responses"',
        "-c",
        'model_providers.agentflow_user.requires_openai_auth=false',
    ]
    return [*argv[:-1], *config, argv[-1]]


def private_home_name(command: Any) -> str:
    name = safe_id(getattr(command, "private_home_key", "") or "")
    if name == "":
        name = safe_id(getattr(command, "provider", "") or "")
    if name == "":
        name = "process"
    return name


def agent_cli_private_home_key(kind: str, agent_id: str) -> str:
    return safe_id(kind + "-" + agent_id)


def _private_home_paths(sandbox: Any, workspace: str, command: Any) -> tuple[str, str]:
    name = private_home_name(command)
    host = os.path.join(workspace, ".agentflow", "private-home", name)
    if _sandbox_driver(sandbox) == "docker":
        return host, "/workspace/.agentflow/private-home/" + name
    return host, host


def bind_agent_cli_command(
    sandbox: Any,
    workspace: str,
    command: Any,
    cred: Any,
    argv: list[str],
) -> tuple[list[str], dict[str, str]]:
    from .agent_cli import (
        AGENT_CLI_HOST_ENV,
        apply_agent_cli_credential,
        workspace_agent_cli_home,
    )

    name = private_home_name(command)
    _, home_env = _private_home_paths(sandbox, workspace, command)
    try:
        _ensure_control_directory(workspace, "private-home", name)
    except Exception as exc:
        raise RuntimeError(f"create private home: {exc}") from exc
    try:
        tmp = _ensure_control_directory(workspace, "tmp", name)
    except Exception as exc:
        raise RuntimeError(f"create private temp: {exc}") from exc
    provider = str(getattr(command, "provider", "") or "")
    bound_argv, bound = apply_agent_cli_credential(
        provider,
        cred,
        getattr(command, "agent_cli", None),
        workspace_agent_cli_home(workspace, name),
        home_env,
        list(argv or []),
    )
    env = {key: "" for key in AGENT_CLI_HOST_ENV}
    env.update(bound or {})
    env["HOME"] = home_env
    env["TMPDIR"] = tmp
    if _sandbox_driver(sandbox) == "docker":
        env["TMPDIR"] = "/workspace/.agentflow/tmp/" + name
    return list(bound_argv or argv), env


BindAgentCLICommand = bind_agent_cli_command


def _sandbox_base_path(sandbox: Any) -> str:
    profile = getattr(sandbox, "profile", None)
    if profile is not None:
        environment = getattr(profile, "environment", None) or {}
        path = environment.get("PATH", "")
        if path:
            return path
    environment = getattr(sandbox, "environment", None)
    if isinstance(environment, Mapping):
        path = environment.get("PATH", "")
        if path:
            return path
    return os.environ.get("PATH", "")


def workspace_git_hosts(hosts: Mapping[str, str]) -> str:
    pairs: list[str] = []
    for host, platform in (hosts or {}).items():
        try:
            endpoint = parse_git_http_endpoint(host)
        except Exception:
            continue
        if endpoint.scope() != host:
            continue
        normalized, ok = normalize_git_platform(platform)
        if not ok:
            normalized = GitPlatformOther
        pairs.append(host + "=" + normalized)
    pairs.sort()
    return ",".join(pairs)


def workspace_git_identity(name: str, email: str) -> str:
    def clean(value: str) -> str:
        return (
            value.replace("\r", " ")
            .replace("\n", " ")
            .replace('"', "")
            .replace("\\", "")
            .strip()
        )

    # Replacer runs newline first then CR; same result for both to space.
    name = clean(name or "")
    email = clean(email or "")
    if name == "" and email == "":
        return ""
    out = "[user]\n"
    if name != "":
        out += f'\tname = "{name}"\n'
    if email != "":
        out += f'\temail = "{email}"\n'
    return out


def write_git_askpass(workspace: str, path: str) -> None:
    from .managed_files import write_managed_file

    try:
        _ensure_control_directory(workspace, "runtime")
    except Exception as exc:
        raise RuntimeError(f"create git askpass dir: {exc}") from exc
    try:
        write_managed_file(workspace, path, GIT_ASKPASS_SCRIPT.encode("utf-8"), 0o700)
    except Exception as exc:
        raise RuntimeError(f"write git askpass: {exc}") from exc


def _mcp_call_guest_path(rel: str) -> str:
    return "/workspace/.agentflow/runtime/" + rel.lstrip("/")


async def bind_workspace_git_environment(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    environment: dict[str, str],
    credentials: Any,
) -> None:
    from .managed_files import write_managed_file

    environment["GIT_TERMINAL_PROMPT"] = "0"
    try:
        runtime_host = _ensure_control_directory(workspace, "runtime")
    except Exception as exc:
        raise RuntimeError(f"create git runtime dir: {exc}") from exc
    try:
        runtime_host = os.path.abspath(runtime_host)
    except OSError as exc:
        raise RuntimeError(f"resolve git runtime dir: {exc}") from exc

    def runtime_path(rel: str) -> str:
        if _sandbox_driver(sandbox) == "docker":
            return _mcp_call_guest_path(rel)
        return os.path.join(runtime_host, rel.replace("/", os.sep))

    identity = workspace_git_identity(
        getattr(credentials, "git_user_name", "") or "",
        getattr(credentials, "git_user_email", "") or "",
    )
    if identity != "":
        try:
            write_managed_file(workspace, os.path.join(runtime_host, "gitconfig-system"), identity.encode("utf-8"), 0o600)
        except Exception as exc:
            raise RuntimeError(f"write git identity: {exc}") from exc
        environment["GIT_CONFIG_SYSTEM"] = runtime_path("gitconfig-system")
        environment["GIT_CONFIG_NOSYSTEM"] = "0"
    for key, directory in (("GH_CONFIG_DIR", "gh-config"), ("GLAB_CONFIG_DIR", "glab-config")):
        try:
            _reset_control_directory(workspace, "runtime", directory)
        except Exception as exc:
            raise RuntimeError(f"reset {directory}: {exc}") from exc
        environment[key] = runtime_path(directory)
    gateway = (environment.get(SESSION_GATEWAY_ENV) or "").strip()
    hosts = workspace_git_hosts(getattr(credentials, "git_http_hosts", {}) or {})
    environment[GIT_HOSTS_ENV] = hosts
    environment["GIT_CONFIG_COUNT"] = "1"
    environment["GIT_CONFIG_KEY_0"] = "credential.helper"
    environment["GIT_CONFIG_VALUE_0"] = ""
    environment[WORKSPACE_GIT_BINS_ENV] = ""
    if gateway == "" or hosts == "":
        environment.pop(SESSION_GATEWAY_ENV, None)
        environment[GIT_HOSTS_ENV] = ""
        return
    has_plain_http = ",http://" in ("," + hosts)
    try:
        from .git_workspace_tools import prepare_workspace_git_tools

        tools, http_bin = await prepare_workspace_git_tools(ctx, sandbox, workspace, has_plain_http)
    except ImportError:
        # Fallback: host-side tool dir is under .agentflow/runtime/git-tools.
        tools = os.path.join(runtime_host, "git-tools")
        os.makedirs(os.path.join(tools, "bin"), mode=0o700, exist_ok=True)
        http_bin = os.path.join(tools, WORKSPACE_GIT_HTTP_BIN) if has_plain_http else ""
    except Exception as exc:
        raise RuntimeError(f"prepare Runner Git helpers: {exc}") from exc
    binary_dir = os.path.join(tools, "bin")
    helper = os.path.join(binary_dir, "agentflow-helper")
    environment["GIT_CONFIG_KEY_0"] = "credential.helper"
    environment["GIT_CONFIG_VALUE_0"] = ""
    environment["GIT_CONFIG_KEY_1"] = "credential.helper"
    environment["GIT_CONFIG_VALUE_1"] = "!" + _shell_single_quote(helper) + " git-credential"
    environment["GIT_CONFIG_COUNT"] = "2"
    bins = binary_dir
    if has_plain_http:
        environment[WORKSPACE_GIT_HTTP_ORIGIN_ENV] = ""
        environment[WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV] = ""
    if http_bin != "":
        bins = http_bin + os.pathsep + bins
    environment[WORKSPACE_GIT_BINS_ENV] = bins
    if _sandbox_driver(sandbox) != "docker":
        if http_bin != "":
            environment["GIT_EXEC_PATH"] = os.path.join(tools, WORKSPACE_GIT_DISTRIBUTION, "exec")
        base = environment.get("PATH", "")
        if base == "":
            base = _sandbox_base_path(sandbox)
        environment["PATH"] = bins + os.pathsep + base


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


async def bind_command(ctx: Any, sandbox: Any, workspace: str, command: Any, credentials: Any) -> Any:
    if getattr(command, "bindings_prepared", False):
        return command
    import copy

    bound = copy.copy(command)
    environment = dict(getattr(command, "environment", {}) or {})
    bound.environment = environment
    environment["CODEBUDDY_API_KEY"] = ""
    environment["CODEBUDDY_BASE_URL"] = ""
    environment["CODEBUDDY_INTERNET_ENVIRONMENT"] = ""
    environment["AGENTFLOW_GIT_TOKEN"] = ""
    environment["GH_TOKEN"] = ""
    environment["GITHUB_TOKEN"] = ""
    environment[WORKSPACE_GIT_BINS_ENV] = ""
    for key in WORKSPACE_GIT_SECRET_ENVIRONMENT:
        environment[key] = ""
    bindings = list(getattr(command, "credential_bindings", []) or [])
    git_binding = any(b in (BIND_GIT, BIND_GIT_WORKSPACE) for b in bindings)
    if not git_binding:
        environment["GIT_CONFIG_COUNT"] = "1"
        environment["GIT_CONFIG_KEY_0"] = "credential.helper"
        environment["GIT_CONFIG_VALUE_0"] = ""
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        environment["GIT_CONFIG_SYSTEM"] = os.devnull
    for key in [
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ]:
        environment[key] = ""
    provider = getattr(command, "provider", "")
    if provider == "codebuddy":
        environment["CODEBUDDY_SKIP_BUILTIN_MARKETPLACE"] = "1"
    if getattr(command, "private_home", False):
        home_provider = private_home_name(command)
        try:
            host_home = _ensure_control_directory(workspace, "private-home", home_provider)
        except Exception as exc:
            raise RuntimeError(f"create private home: {exc}") from exc
        try:
            host_tmp = _ensure_control_directory(workspace, "tmp", home_provider)
        except Exception as exc:
            raise RuntimeError(f"create private temp: {exc}") from exc
        if _sandbox_driver(sandbox) == "docker":
            environment["HOME"] = "/workspace/.agentflow/private-home/" + home_provider
            environment["TMPDIR"] = "/workspace/.agentflow/tmp/" + home_provider
        else:
            environment["HOME"] = host_home
            environment["TMPDIR"] = host_tmp
        if provider in ("codex", "claude-code"):
            directory, key = ".codex", "CODEX_HOME"
            if provider == "claude-code":
                directory, key = ".claude", "CLAUDE_CONFIG_DIR"
            _ensure_control_directory(workspace, "private-home", home_provider, directory)
            environment[key] = environment["HOME"].replace("\\", "/") + "/" + directory
    for binding in bindings:
        if binding == BIND_CODEBUDDY:
            codebuddy = getattr(credentials, "code_buddy", getattr(credentials, "codebuddy", None))
            if (getattr(codebuddy, "api_key", "") or "").strip() == "":
                raise ValueError("需求责任人未配置 CodeBuddy API Key，请在个人配置中配置")
            argv = list(getattr(bound, "argv", []) or [])
            try:
                from .provider import bind_code_buddy_credential
            except ImportError as exc:
                raise RuntimeError("bind_code_buddy_credential unavailable") from exc
            settings_root = ""
            if not getattr(command, "private_home", False) and os.path.isabs(environment.get("HOME", "")):
                settings_root = os.path.dirname(environment.get("HOME", ""))
            argv = bind_code_buddy_credential(
                argv, environment, codebuddy, workspace, settings_root, _sandbox_driver(sandbox) == "docker"
            )
            bound.argv = argv
        elif binding in (BIND_GIT, BIND_GIT_WORKSPACE):
            await bind_workspace_git_environment(ctx, sandbox, workspace, environment, credentials)
            argv = list(getattr(bound, "argv", []) or [])
            if argv and argv[0] == "git" and _sandbox_driver(sandbox) != "docker":
                http_bin = environment.get(WORKSPACE_GIT_BINS_ENV, "").split(os.pathsep)[0]
                if os.path.basename(http_bin) == WORKSPACE_GIT_HTTP_BIN:
                    argv = [os.path.join(http_bin, "git"), *argv[1:]]
                    bound.argv = argv
        elif binding == BIND_EXTRA:
            extra = getattr(credentials, "extra", {}) or {}
            for env_name, cred_name in (getattr(command, "extra_credential_env", {}) or {}).items():
                environment[env_name] = extra.get(cred_name, "")
                keys = list(getattr(bound, "credential_env_keys", []) or [])
                keys.append(env_name)
                bound.credential_env_keys = keys
        elif binding == BIND_MCP:
            from .mcp_call import bind_mcp_call_argv, bind_mcp_call_environment

            await bind_mcp_call_environment(
                ctx, sandbox, workspace, environment, getattr(credentials, "mcp_servers", []) or []
            )
            bound.argv = bind_mcp_call_argv(sandbox, list(getattr(bound, "argv", []) or []))
        elif binding == BIND_CODEX:
            codex = getattr(credentials, "codex", None)
            environment["CODEX_API_KEY"] = (getattr(codex, "api_key", "") or "").strip()
            if environment["CODEX_API_KEY"] == "":
                raise ValueError("需求责任人未配置 Codex API Key，请在个人配置中配置")
            bound.argv = codex_user_provider_argv(list(getattr(bound, "argv", []) or []), getattr(codex, "base_url", ""))
        elif binding == BIND_CLAUDE_CODE:
            claude = getattr(credentials, "claude_code", None)
            try:
                from .provider import bind_claude_code_credential
            except ImportError as exc:
                raise RuntimeError("bind_claude_code_credential unavailable") from exc
            if not bind_claude_code_credential(
                environment, getattr(claude, "api_key", "") or "", getattr(claude, "base_url", "") or ""
            ):
                raise ValueError("需求责任人未配置 Claude Code API Key，请在个人配置中配置")
        elif binding == BIND_AGENT_CLI:
            from .agent_cli import (
                AGENT_CLI_HOST_ENV,
                agent_cli_label,
                apply_agent_cli_credential,
                host_agent_cli_home,
                workspace_agent_cli_home,
            )

            home_env = environment.get("HOME", "")
            if getattr(command, "private_home", False):
                home = workspace_agent_cli_home(workspace, private_home_name(command))
            else:
                home_env = (getattr(command, "environment", {}) or {}).get("HOME", "")
                if home_env.strip() == "":
                    raise ValueError(f"{agent_cli_label(provider)} 需要独立的 HOME 目录")
                home = host_agent_cli_home(home_env)
            agent_clis = getattr(credentials, "agent_cli", {}) or {}
            argv, new_env = apply_agent_cli_credential(
                provider,
                agent_clis.get(provider),
                getattr(command, "agent_cli", None),
                home,
                home_env,
                list(getattr(bound, "argv", []) or []),
            )
            bound.argv = argv
            for key in AGENT_CLI_HOST_ENV:
                environment[key] = ""
            environment.update(new_env)
        else:
            raise ValueError(f"unsupported credential binding {go_quote(str(binding))}")
    hook_output = getattr(command, "hook_output", "")
    if hook_output:
        environment["AGENTFLOW_HOOK_OUTPUT"] = hook_output
    bind_telemetry_environment(environment, getattr(command, "telemetry", None), provider)
    return bound