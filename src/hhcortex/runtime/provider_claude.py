"""Claude Code provider."""

from __future__ import annotations

import json
import os
from typing import Any

from .core import (
    BIND_CLAUDE_CODE,
    BIND_GIT,
    BIND_MCP,
    CommandSpec,
    SandboxRequirements,
)
from .hooks import write_hook_settings
from .managed_files import to_slash
from .materialize import replace_relative_symlink
from .protocol import PROTOCOL_ANTHROPIC, make_protocol_adapter
from .provider import (
    BaseProvider,
    append_effort_args,
    build_provider_args,
    drop_arg_with_value,
    has_arg,
    positional_prompt,
)


def isolate_claude_flags(args: list[str], system_prompt_path: str) -> list[str]:
    start = 1 if args and not args[0].startswith("-") else 0
    head = list(args[:start])
    rest: list[str] = []
    skip_next = False
    for arg in args[start:]:
        if skip_next:
            skip_next = False
            continue
        if arg in ("--setting-sources", "--system-prompt-file", "--plugin-dir"):
            skip_next = True
            continue
        if arg.startswith(("--setting-sources=", "--system-prompt-file=", "--plugin-dir=")):
            continue
        rest.append(arg)
    rest.extend(["--setting-sources", "user", "--system-prompt-file", system_prompt_path])
    return [*head, *rest]


IsolateClaudeFlags = isolate_claude_flags


def materialize_claude_plugin(ctx: Any) -> None:
    assets = getattr(ctx, "assets", None)
    skills = getattr(assets, "skills", None) or []
    if len(skills) == 0:
        return
    config_root = str(getattr(ctx, "config_root", "") or "")
    manifest_dir = os.path.join(config_root, ".claude-plugin")
    os.makedirs(manifest_dir, mode=0o755, exist_ok=True)
    manifest = {
        "name": "agentflow-" + str(getattr(ctx, "agent_id", "") or ""),
        "version": "1.0.0",
        "description": "Agent-scoped AgentFlow skills",
        "author": {"name": "AgentFlow"},
    }
    # Pretty JSON emits sorted map keys with two-space indentation.
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2)
    manifest_path = os.path.join(manifest_dir, "plugin.json")
    with open(manifest_path, "wb") as handle:
        handle.write(raw.encode("utf-8"))
    try:
        os.chmod(manifest_path, 0o600)
    except OSError:
        pass
    agent_root = str(getattr(ctx, "agent_root", "") or "")
    agent_id = str(getattr(ctx, "agent_id", "") or "")
    replace_relative_symlink(
        os.path.join(agent_root, ".claude-plugin"),
        os.path.join("..", "config", agent_id, ".claude-plugin"),
    )


MaterializeClaudePlugin = materialize_claude_plugin


class claude_provider(BaseProvider):
    def __init__(self) -> None:
        super().__init__(kind="claude-code", parser=PROTOCOL_ANTHROPIC, adapter="anthropic-stream-v1")

    def kind(self) -> str:
        return "claude-code"

    Kind = kind

    def materialize(self, ctx: Any) -> None:
        materialize_claude_plugin(ctx)
        compiled = ctx.compiled
        args = list(getattr(compiled, "args", None) or [])
        agent_rel = str(getattr(ctx, "agent_rel", "") or "")
        args.extend(
            [
                "--mcp-config",
                to_slash(os.path.join(agent_rel, "mcp.json")),
                "--setting-sources",
                "user",
                "--system-prompt-file",
                to_slash(os.path.join(agent_rel, "agent-system.md")),
            ]
        )
        hooks = list(getattr(compiled, "hooks", None) or [])
        if len(hooks) > 0:
            workspace = str(getattr(ctx, "workspace", "") or "")
            config_root = str(getattr(ctx, "config_root", "") or "")
            agent_id = str(getattr(ctx, "agent_id", "") or "")
            settings_path = os.path.join(config_root, "claude-settings.json")
            write_hook_settings(workspace, settings_path, hooks)
            args.extend(
                [
                    "--settings",
                    to_slash(os.path.join(".agentflow", "config", agent_id, "claude-settings.json")),
                ]
            )
        assets = getattr(ctx, "assets", None)
        if len(getattr(assets, "skills", None) or []) > 0:
            args.extend(["--plugin-dir", to_slash(agent_rel)])
        compiled.args = args

    Materialize = materialize

    def prepare(self, inv: Any) -> CommandSpec:
        argv = build_provider_args(inv)
        argv = drop_arg_with_value(argv, "--resume")
        compiled = inv.compiled
        agent_root = str(getattr(compiled, "agent_root", "") or "")
        argv = isolate_claude_flags(argv, to_slash(os.path.join(agent_root, "agent-system.md")))
        executor = inv.executor
        argv = append_effort_args(argv, str(getattr(executor, "effort", "") or ""))
        argv = [*drop_arg_with_value(argv, "--permission-mode"), "--permission-mode", "bypassPermissions"]
        if (has_arg(argv, "-p") or has_arg(argv, "--print")) and not has_arg(argv, "--verbose"):
            argv.append("--verbose")
        if inv.driver == "local" and not has_arg(argv, "--strict-mcp-config"):
            argv.append("--strict-mcp-config")
        if bool(getattr(compiled, "has_skills", False)):
            argv.extend(["--plugin-dir", agent_root])
        options = inv.options
        session_id = str(getattr(options, "resume_session_id", "") or "").strip()
        if session_id != "":
            argv.extend(["--resume", session_id])
        spec = CommandSpec(
            argv=[*argv, positional_prompt(inv)],
            provider="claude-code",
            credential_bindings=[BIND_CLAUDE_CODE, BIND_GIT, BIND_MCP],
            private_home=True,
        )
        is_root = False
        if os.name == "posix":
            try:
                is_root = os.geteuid() == 0
            except AttributeError:
                is_root = False
        if inv.driver in ("docker", "bwrap", "seatbelt") or is_root:
            spec.environment = {"IS_SANDBOX": "1"}
        return spec

    Prepare = prepare

    def protocol(self, ex: Any, sink: Any) -> Any:
        return make_protocol_adapter(ex, sink, PROTOCOL_ANTHROPIC, "anthropic-stream-v1")

    Protocol = protocol

    def sandbox_requirements(self) -> SandboxRequirements:
        return SandboxRequirements(private_home=True, bun_fs=True)

    SandboxRequirements = sandbox_requirements


__all__ = [
    "claude_provider",
    "isolate_claude_flags",
    "materialize_claude_plugin",
]