"""Provider contract and shared command preparation."""

from __future__ import annotations

import copy
import io
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.user import AgentCLIExecutorKinds

from .core import (
    BIND_AGENT_CLI,
    BIND_GIT,
    BIND_MCP,
    CLIStateRequirement,
    CommandSpec,
    SandboxRequirements,
)
from .protocol import (
    PROTOCOL_GENERIC,
    PROTOCOL_TRANSLATED,
    make_protocol_adapter,
)

MAX_ARGV_PROMPT_BYTES = 96 << 10
maxArgvPromptBytes = MAX_ARGV_PROMPT_BYTES


@dataclass
class provider_materialize_context:
    workspace: str = ""
    agent_id: str = ""
    agent_rel: str = ""
    runtime_rel: str = ""
    config_root: str = ""
    agent_root: str = ""
    content: bytes = b""
    skill_paths: list[str] = field(default_factory=list)
    mcp_servers: list[Any] = field(default_factory=list)
    gate_mcp: bool = False
    assets: Any = None
    compiled: Any = None


providerMaterializeContext = provider_materialize_context


@dataclass
class provider_invocation:
    executor: Any = None
    compiled: Any = None
    prompt: str = ""
    prompt_file: str = ""
    driver: str = ""
    options: Any = None
    sop: bool = False


providerInvocation = provider_invocation


def prompt_fits_argv(byte_count: int) -> bool:
    return byte_count <= MAX_ARGV_PROMPT_BYTES


PromptFitsArgv = prompt_fits_argv


def has_arg(argv: list[str], flag: str) -> bool:
    return any(arg == flag for arg in argv)


HasArg = has_arg


def drop_arg_with_value(argv: list[str], *flags: str) -> list[str]:
    targets = set(flags)
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg in targets:
            skip = True
            continue
        if any(arg.startswith(flag + "=") for flag in targets):
            continue
        out.append(arg)
    return out


DropArgWithValue = drop_arg_with_value


def _options(value: Any) -> Any:
    if value is not None:
        return value
    from .core import InvocationOptions

    return InvocationOptions()


def _trimmed(value: Any) -> str:
    return str(value or "").strip()


def build_provider_args(inv: provider_invocation) -> list[str]:
    executor = inv.executor
    compiled = inv.compiled
    argv: list[str] = [str(getattr(executor, "binary", "") or "")]
    argv.extend(str(item) for item in (getattr(executor, "args", None) or []))
    argv.extend(str(item) for item in (getattr(compiled, "args", None) or []))
    model = getattr(executor, "model", "") or ""
    if model != "" and not has_arg(argv, "--model"):
        argv.extend(["--model", str(model)])
    return argv


BuildProviderArgs = build_provider_args


def append_effort_args(argv: list[str], effort: str) -> list[str]:
    effort = (effort or "").strip()
    if effort == "" or has_arg(argv, "--effort"):
        return argv
    return [*argv, "--effort", effort]


AppendEffortArgs = append_effort_args


def positional_prompt(inv: provider_invocation) -> str:
    rel = _trimmed(inv.prompt_file)
    prompt = inv.prompt or ""
    if rel != "" and len(prompt.encode("utf-8")) > MAX_ARGV_PROMPT_BYTES:
        return "执行系统提示中的「本次节点任务书」（完整正文也在 `" + rel + "`）。不要等待更多输入。"
    return prompt


PositionalPrompt = positional_prompt


def prompt_on_stdin(command: CommandSpec, prompt: str) -> CommandSpec:
    argv = list(command.argv or [])
    n = len(argv)
    if (
        prompt_fits_argv(len((prompt or "").encode("utf-8")))
        or command.stdin is not None
        or n < 3
        or argv[n - 1] != prompt
        or argv[n - 2] != "--"
    ):
        return command
    out = copy.copy(command)
    out.argv = argv[: n - 1]
    out.stdin = io.StringIO(prompt)
    return out


PromptOnStdin = prompt_on_stdin


class BaseProvider:
    def __init__(self, kind: str = "", parser: int = PROTOCOL_GENERIC, adapter: str = "generic-json-v1") -> None:
        self.kind_value = kind
        self.parser = parser
        self.adapter = adapter

    def kind(self) -> str:
        return self.kind_value

    Kind = kind

    def materialize(self, ctx: Any) -> None:
        return None

    Materialize = materialize

    def prepare(self, inv: provider_invocation) -> CommandSpec:
        return CommandSpec(
            argv=[*build_provider_args(inv), positional_prompt(inv)],
            provider=self.kind(),
            private_home=self.sandbox_requirements().private_home,
        )

    Prepare = prepare

    def protocol(self, ex: Any, sink: Any) -> Any:
        return make_protocol_adapter(ex, sink, self.parser, self.adapter)

    Protocol = protocol

    def sandbox_requirements(self) -> SandboxRequirements:
        return SandboxRequirements()

    SandboxRequirements = sandbox_requirements

    async def run_builtin(self, ctx: Any, agent: Any, prompt: str, sink: Any) -> tuple[str, bool, BaseException | None]:
        return "", False, None

    RunBuiltin = run_builtin

    def start_observation(self, ctx: Any, compiled: Any, sink: Any) -> Any:
        return lambda: None

    StartObservation = start_observation

    def system_hooks(self) -> list[Any]:
        return []

    SystemHooks = system_hooks


baseProvider = BaseProvider


def merge_sandbox_requirements(*values: SandboxRequirements) -> SandboxRequirements:
    merged = SandboxRequirements()
    seen: set[str] = set()
    for value in values:
        if value is None:
            continue
        merged.bun_fs = merged.bun_fs or bool(getattr(value, "bun_fs", False))
        merged.runner_login_relay = merged.runner_login_relay or bool(getattr(value, "runner_login_relay", False))
        states = getattr(value, "cli_states", None) or []
        for state in list(states):
            directory = getattr(state, "directory", "")
            if directory == "" or directory in seen:
                continue
            seen.add(directory)
            files = list(getattr(state, "files", None) or [])
            merged.cli_states.append(CLIStateRequirement(directory=directory, files=files))
    return merged


MergeSandboxRequirements = merge_sandbox_requirements


def provider_for_kind(kind: str) -> BaseProvider:
    key = str(kind or "").strip()
    if key == "claude-code":
        from .provider_claude import claude_provider

        return claude_provider()
    if key == "codebuddy":
        from .provider_codebuddy import code_buddy_provider

        return code_buddy_provider()
    if key == "codex":
        from .provider_codex import codex_provider

        return codex_provider()
    if key == "mock":
        from .provider_mock import mock_provider

        return mock_provider()
    if key in AgentCLIExecutorKinds:
        from .provider_agentcli import new_agent_cli_provider

        return new_agent_cli_provider(key)
    return BaseProvider(kind=key, parser=PROTOCOL_GENERIC, adapter="generic-json-v1")


providerForKind = provider_for_kind


def provider_requirements(kind: str) -> SandboxRequirements:
    return provider_for_kind(kind).sandbox_requirements()


ProviderRequirements = provider_requirements


def prepare_provider_command(executor: Any, prompt: str, driver: str, options: Any) -> CommandSpec:
    if getattr(executor, "model", "") == "default":
        executor = copy.copy(executor)
        executor.model = ""
    return provider_for_kind(getattr(executor, "kind", "")).prepare(
        provider_invocation(executor=executor, prompt=prompt, driver=driver, options=options)
    )


PrepareProviderCommand = prepare_provider_command


def bind_claude_code_credential(env: dict[str, str], credential: str, base_url: str) -> bool:
    from .claude_endpoint import bind_claude_code_credential as _bind

    return _bind(env, credential, base_url)


BindClaudeCodeCredential = bind_claude_code_credential


def bind_code_buddy_credential(
    argv: list[str],
    env: dict[str, str],
    credential: Any,
    workspace: str,
    config_root: str,
    docker: bool,
) -> list[str]:
    from .codebuddy_credentials import bind_code_buddy_credential as _bind

    return _bind(argv, env, credential, workspace, config_root, docker)


BindCodeBuddyCredential = bind_code_buddy_credential

# Imported here for symmetry with the provider package-level exports.
from .protocol import PROTOCOL_ANTHROPIC, PROTOCOL_CODEX

__all__ = [
    "BIND_AGENT_CLI",
    "BIND_GIT",
    "BIND_MCP",
    "MAX_ARGV_PROMPT_BYTES",
    "PROTOCOL_ANTHROPIC",
    "PROTOCOL_CODEX",
    "PROTOCOL_GENERIC",
    "PROTOCOL_TRANSLATED",
    "BaseProvider",
    "append_effort_args",
    "baseProvider",
    "bind_claude_code_credential",
    "bind_code_buddy_credential",
    "build_provider_args",
    "drop_arg_with_value",
    "has_arg",
    "maxArgvPromptBytes",
    "merge_sandbox_requirements",
    "positional_prompt",
    "prepare_provider_command",
    "prompt_fits_argv",
    "prompt_on_stdin",
    "providerInvocation",
    "providerMaterializeContext",
    "provider_for_kind",
    "provider_invocation",
    "provider_materialize_context",
    "provider_requirements",
]