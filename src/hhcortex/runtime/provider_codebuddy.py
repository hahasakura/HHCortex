"""CodeBuddy provider."""

from __future__ import annotations

import json
import os
from typing import Any

from .core import (
    BIND_CODEBUDDY,
    BIND_GIT,
    BIND_MCP,
    CommandSpec,
    SandboxRequirements,
)
from .hooks import merge_hook_settings
from .managed_files import read_workspace_file, to_slash, write_managed_file
from .materialize import ensure_control_directory, replace_relative_symlink
from .protocol import PROTOCOL_ANTHROPIC, make_protocol_adapter
from .provider import (
    BaseProvider,
    append_effort_args,
    build_provider_args,
    drop_arg_with_value,
    has_arg,
    positional_prompt,
)
from .provider_claude import materialize_claude_plugin


def isolate_code_buddy_flags_with_source(args: list[str], setting_source: str) -> list[str]:
    out = drop_arg_with_value(args, "--setting-sources", "--permission-mode", "--plugin-dir")
    if not has_arg(out, "-y") and not has_arg(out, "--dangerously-skip-permissions"):
        out.append("-y")
    out.extend(["--permission-mode", "bypassPermissions"])
    out.extend(["--setting-sources", setting_source])
    return out


IsolateCodeBuddyFlagsWithSource = isolate_code_buddy_flags_with_source


def isolate_code_buddy_flags(args: list[str]) -> list[str]:
    return isolate_code_buddy_flags_with_source(args, "user")


IsolateCodeBuddyFlags = isolate_code_buddy_flags


class code_buddy_provider(BaseProvider):
    def __init__(self) -> None:
        super().__init__(kind="codebuddy", parser=PROTOCOL_ANTHROPIC, adapter="anthropic-stream-v1")

    def kind(self) -> str:
        return "codebuddy"

    Kind = kind

    def materialize(self, ctx: Any) -> None:
        materialize_claude_plugin(ctx)
        workspace = str(getattr(ctx, "workspace", "") or "")
        ensure_control_directory(workspace, "hooks", "codebuddy")
        from hhcortex.observability import write_code_buddy_hook_bridge_at

        write_code_buddy_hook_bridge_at(workspace, os.path.join(".agentflow", "hooks", "codebuddy"))
        base = read_workspace_file(
            workspace, os.path.join(workspace, ".agentflow", "hooks", "codebuddy-settings.json")
        )
        config_root = str(getattr(ctx, "config_root", "") or "")
        agent_root = str(getattr(ctx, "agent_root", "") or "")
        agent_id = str(getattr(ctx, "agent_id", "") or "")
        compiled = ctx.compiled
        settings_path = os.path.join(config_root, "codebuddy-settings.json")
        write_managed_file(workspace, settings_path, base, 0o600)
        merge_hook_settings(workspace, settings_path, list(getattr(compiled, "hooks", None) or []))
        replace_relative_symlink(
            os.path.join(agent_root, "hooks"),
            os.path.join("..", "hooks", "codebuddy"),
        )
        replace_relative_symlink(
            os.path.join(agent_root, "codebuddy-settings.json"),
            os.path.join("..", "config", agent_id, "codebuddy-settings.json"),
        )
        agent_rel = str(getattr(ctx, "agent_rel", "") or "")
        args = list(getattr(compiled, "args", None) or [])
        args.extend(
            [
                "--mcp-config",
                to_slash(os.path.join(".agentflow", "config", agent_id, "mcp.json")),
                "--system-prompt-file",
                to_slash(os.path.join(agent_rel, "agent-system.md")),
                "--settings",
                to_slash(os.path.join(agent_rel, "codebuddy-settings.json")),
            ]
        )
        compiled.args = args

    Materialize = materialize

    def prepare(self, inv: Any) -> CommandSpec:
        argv = build_provider_args(inv)
        argv = drop_arg_with_value(argv, "--resume")
        argv = isolate_code_buddy_flags_with_source(argv, "none")
        if inv.sop:
            if not has_arg(argv, "-p") and not has_arg(argv, "--print"):
                argv.append("-p")
            argv = drop_arg_with_value(argv, "--input-format", "--output-format")
            argv.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
        executor = inv.executor
        argv = append_effort_args(argv, str(getattr(executor, "effort", "") or ""))
        compiled = inv.compiled
        if bool(getattr(compiled, "has_mcp", False)):
            argv = drop_arg_with_value(argv, "--tools")
        if not has_arg(argv, "--strict-mcp-config"):
            argv.append("--strict-mcp-config")
        if bool(getattr(compiled, "has_skills", False)):
            argv.extend(["--plugin-dir", str(getattr(compiled, "agent_root", "") or "")])
        options = inv.options
        session_id = str(getattr(options, "resume_session_id", "") or "").strip()
        if session_id != "":
            argv.extend(["--resume", session_id])
        command = CommandSpec(
            argv=[*argv, "--"],
            provider="codebuddy",
            credential_bindings=[BIND_CODEBUDDY, BIND_GIT, BIND_MCP],
            private_home=True,
            hook_output=str(getattr(compiled, "hook_output", "") or ""),
            telemetry=options,
        )
        prompt = positional_prompt(inv)
        if not inv.sop:
            command.argv = [*command.argv, prompt]
            return command
        payload = {"type": "user", "message": {"role": "user", "content": prompt}}
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        command.code_buddy_sop_input = raw
        return command

    Prepare = prepare

    def protocol(self, ex: Any, sink: Any) -> Any:
        return make_protocol_adapter(ex, sink, PROTOCOL_ANTHROPIC, "anthropic-stream-v1")

    Protocol = protocol

    def sandbox_requirements(self) -> SandboxRequirements:
        return SandboxRequirements(private_home=True, bun_fs=True)

    SandboxRequirements = sandbox_requirements


__all__ = [
    "code_buddy_provider",
    "isolate_code_buddy_flags",
    "isolate_code_buddy_flags_with_source",
]