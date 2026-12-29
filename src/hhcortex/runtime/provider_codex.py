"""Codex CLI provider."""

from __future__ import annotations

from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.gofmt import go_quote

from .core import (
    BIND_CODEX,
    BIND_GIT,
    BIND_MCP,
    CommandSpec,
    SandboxRequirements,
)
from .gate_mcp import GATE_MCP_SERVER_ID
from .hooks import codex_hook_config_args
from .identifier import safe_id
from .managed_files import write_managed_file  # noqa: F401 - re-export parity
from .materialize import http_mcp_headers, mcp_runtime_working_directory, resolve_map
from .protocol import PROTOCOL_CODEX, make_protocol_adapter
from .provider import (
    BaseProvider,
    build_provider_args,
    has_arg,
    positional_prompt,
)

CODEX_CORE_SHELL_ENVIRONMENT = 'shell_environment_policy.inherit="core"'
codexCoreShellEnvironment = CODEX_CORE_SHELL_ENVIRONMENT


def codex_model_context_window(models: Any, model: str) -> int:
    for configured in models or []:
        if str(getattr(configured, "id", "") or "") == model:
            return int(getattr(configured, "context_window", 0) or 0)
    return 0


CodexModelContextWindow = codex_model_context_window


def with_codex_context_window(argv: list[str], tokens: int) -> list[str]:
    if tokens <= 0 or tokens > domain_constants.MaxConfiguredContextWindow:
        return argv
    return [*argv, "-c", "model_context_window=" + str(int(tokens))]


WithCodexContextWindow = with_codex_context_window


def drop_codex_resume_args(argv: list[str]) -> list[str]:
    for i, arg in enumerate(argv):
        if arg != "resume":
            continue
        end = i + 1
        if end < len(argv):
            end += 1
        return [*argv[:i], *argv[end:]]
    return argv


DropCodexResumeArgs = drop_codex_resume_args


def with_codex_sandbox_mode(argv: list[str], mode: str) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--sandbox", "-s"):
            i += 1
        elif arg.startswith(("--sandbox=", "-s=")) or arg in (
            "-sread-only",
            "-sworkspace-write",
            "-sdanger-full-access",
        ):
            pass
        else:
            out.append(arg)
        i += 1
    return [*out, "--sandbox", mode]


WithCodexSandboxMode = with_codex_sandbox_mode


def codex_has_reasoning_effort(argv: list[str]) -> bool:
    return any("model_reasoning_effort" in arg for arg in argv)


CodexHasReasoningEffort = codex_has_reasoning_effort


def codex_isolation_env_key(key: str) -> bool:
    key = (key or "").strip()
    if key == "":
        return False
    upper = key.upper()
    if upper == "GIT_CEILING_DIRECTORIES":
        return True
    for needle in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTHORIZATION"):
        if needle in upper:
            return False
    return not upper.startswith(("CODEBUDDY_", "GIT_", "SSH_"))


CodexIsolationEnvKey = codex_isolation_env_key


def with_codex_isolation_env(argv: list[str], overlay: dict[str, str] | None) -> list[str]:
    if not argv or not overlay:
        return argv
    keys = [
        key
        for key, value in overlay.items()
        if codex_isolation_env_key(key) and (value or "").strip() != ""
    ]
    if not keys:
        return argv
    keys.sort()
    extra: list[str] = []
    for key in keys:
        extra.extend(
            ["-c", "shell_environment_policy.set." + key + "=" + go_quote(overlay[key])]
        )
    return [*argv[:-1], *extra, argv[-1]]


WithCodexIsolationEnv = with_codex_isolation_env


def codex_gate_approval_args() -> list[str]:
    return [
        "-c",
        "mcp_servers." + safe_id(GATE_MCP_SERVER_ID) + '.tools.submit_gate_result.approval_mode="approve"',
    ]


CodexGateApprovalArgs = codex_gate_approval_args


def codex_mcp_server_args(server: Any, header_env: dict[str, str]) -> list[str]:
    args: list[str] = []
    prefix = "mcp_servers." + safe_id(str(getattr(server, "id", "") or "")) + "."
    transport = str(getattr(server, "transport", "") or "")
    if transport == "http":
        args.extend(["-c", prefix + "url=" + go_quote(str(getattr(server, "url", "") or ""))])
        headers = http_mcp_headers(server)
        pairs: list[str] = []
        blank: list[str] = []
        for name in sorted(headers.keys()):
            value = headers[name]
            if value.strip(" \t") == "":
                blank.append(f"{go_quote(name)} = {go_quote(value)}")
                continue
            variable = f"AGENTFLOW_CODEX_MCP_HEADER_{len(header_env) + 1}"
            header_env[variable] = value
            pairs.append(f"{go_quote(name)} = {go_quote(variable)}")
        if blank:
            args.extend(["-c", prefix + "http_headers={ " + ", ".join(blank) + " }"])
        if pairs:
            args.extend(["-c", prefix + "env_http_headers={ " + ", ".join(pairs) + " }"])
    else:
        args.extend(
            [
                "-c",
                prefix + "command=" + go_quote(str(getattr(server, "command", "") or "")),
            ]
        )
        cwd = mcp_runtime_working_directory(server)
        if cwd != "":
            args.extend(["-c", prefix + "cwd=" + go_quote(cwd)])
        raw_args = list(getattr(server, "args", None) or [])
        if raw_args:
            parts = [go_quote(str(value)) for value in raw_args]
            args.extend(["-c", prefix + "args=[" + ",".join(parts) + "]"])
        environment = resolve_map(getattr(server, "environment", None) or {})
        if environment:
            keys = sorted(environment.keys())
            pairs = [f"{key} = {go_quote(str(environment[key]))}" for key in keys]
            args.extend(["-c", prefix + "env={ " + ", ".join(pairs) + " }"])
    timeout = int(getattr(server, "timeout_sec", 0) or 0)
    if timeout > 0:
        args.extend(["-c", f"{prefix}tool_timeout_sec={timeout}.0"])
    return args


CodexMCPServerArgs = codex_mcp_server_args


def codex_config_args(
    instructions: str, skill_paths: list[str], servers: list[Any]
) -> tuple[list[str], dict[str, str]]:
    args = [
        "-c",
        "developer_instructions=" + go_quote(instructions),
        "-c",
        CODEX_CORE_SHELL_ENVIRONMENT,
    ]
    if skill_paths:
        entries = [f"{{ path = {go_quote(str(path))}, enabled = true }}" for path in skill_paths]
        args.extend(["-c", "skills.config=[" + ", ".join(entries) + "]"])
    last_server: dict[str, int] = {}
    for index, server in enumerate(servers):
        last_server[safe_id(str(getattr(server, "id", "") or ""))] = index
    header_env: dict[str, str] = {}
    for index, server in enumerate(servers):
        if last_server[safe_id(str(getattr(server, "id", "") or ""))] != index:
            continue
        args.extend(codex_mcp_server_args(server, header_env))
    return args, header_env


CodexConfigArgs = codex_config_args


class codex_provider(BaseProvider):
    def __init__(self) -> None:
        super().__init__(kind="codex", parser=PROTOCOL_CODEX, adapter="codex-jsonl-v1")

    def kind(self) -> str:
        return "codex"

    Kind = kind

    def materialize(self, ctx: Any) -> None:
        content = getattr(ctx, "content", b"")
        if isinstance(content, bytes):
            text = content.decode("utf-8", errors="replace")
        else:
            text = str(content or "")
        args, header_env = codex_config_args(
            text,
            list(getattr(ctx, "skill_paths", None) or []),
            list(getattr(ctx, "mcp_servers", None) or []),
        )
        compiled = ctx.compiled
        compiled.args = [*(getattr(compiled, "args", None) or []), *args]
        if bool(getattr(ctx, "gate_mcp", False)):
            compiled.args = [*compiled.args, *codex_gate_approval_args()]
        compiled.args = [
            *compiled.args,
            *codex_hook_config_args(list(getattr(compiled, "hooks", None) or [])),
        ]
        compiled.codex_mcp_header_env = header_env
        # Compatibility alias used by some callers.
        try:
            compiled.codexMCPHeaderEnv = header_env
        except Exception:
            pass

    Materialize = materialize

    def prepare(self, inv: Any) -> CommandSpec:
        argv = build_provider_args(inv)
        argv = drop_codex_resume_args(argv)
        effort = str(getattr(inv.executor, "effort", "") or "").strip()
        if effort != "" and not codex_has_reasoning_effort(argv):
            argv.extend(["-c", "model_reasoning_effort=" + go_quote(effort)])
        options = inv.options
        context_window = int(
            _opt(options, "codex_context_window", "CodexContextWindow", 0) or 0
        )
        argv = with_codex_context_window(argv, context_window)
        compiled = inv.compiled
        if len(getattr(compiled, "hooks", None) or []) > 0 and not has_arg(
            argv, "--dangerously-bypass-hook-trust"
        ):
            argv.append("--dangerously-bypass-hook-trust")
        if inv.driver in ("docker", "bwrap", "seatbelt"):
            argv = with_codex_sandbox_mode(argv, "danger-full-access")
        session_id = str(_opt(options, "resume_session_id", "ResumeSessionID", "") or "").strip()
        if session_id != "":
            argv.extend(["resume", session_id])
        header_env = dict(
            getattr(compiled, "codex_mcp_header_env", None)
            or getattr(compiled, "codexMCPHeaderEnv", None)
            or {}
        )
        command = CommandSpec(
            argv=[*argv, positional_prompt(inv)],
            provider="codex",
            credential_bindings=[BIND_CODEX, BIND_GIT, BIND_MCP],
            private_home=True,
            environment=dict(header_env),
            credential_env_keys=sorted(header_env.keys()),
        )
        if inv.driver == "seatbelt" and bool(getattr(inv, "sop", False)):
            from .codex_sop import prepare_codex_sop

            return prepare_codex_sop(command, session_id)
        return command

    Prepare = prepare

    def protocol(self, ex: Any, sink: Any) -> Any:
        return make_protocol_adapter(ex, sink, PROTOCOL_CODEX, "codex-jsonl-v1")

    Protocol = protocol

    def sandbox_requirements(self) -> SandboxRequirements:
        return SandboxRequirements(private_home=True)

    SandboxRequirements = sandbox_requirements


def _opt(options: Any, snake: str, pascal: str = "", default: Any = None) -> Any:
    if options is None:
        return default
    if isinstance(options, dict):
        return options.get(snake, options.get(pascal, default))
    if hasattr(options, snake):
        return getattr(options, snake)
    if pascal and hasattr(options, pascal):
        return getattr(options, pascal)
    return default


def codex_git_shell_names(env: dict[str, str]) -> list[str]:
    from .core import _codex_git_shell_names

    return _codex_git_shell_names(env)


CodexGitShellNames = codex_git_shell_names


__all__ = [
    "CODEX_CORE_SHELL_ENVIRONMENT",
    "CodexConfigArgs",
    "CodexGateApprovalArgs",
    "CodexMCPServerArgs",
    "CodexModelContextWindow",
    "WithCodexContextWindow",
    "WithCodexIsolationEnv",
    "WithCodexSandboxMode",
    "codex_config_args",
    "codex_gate_approval_args",
    "codex_git_shell_names",
    "codex_has_reasoning_effort",
    "codex_isolation_env_key",
    "codex_mcp_server_args",
    "codex_model_context_window",
    "codex_provider",
    "drop_codex_resume_args",
    "with_codex_context_window",
    "with_codex_isolation_env",
    "with_codex_sandbox_mode",
]