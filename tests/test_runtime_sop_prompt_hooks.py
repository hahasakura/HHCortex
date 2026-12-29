"""Step 7 runtime boundary tests: SOP stability, agent prompt staging, hooks.

Execution cases require a POSIX shell and are skipped on hosts without one.

Platform adaptations:
- Windows hosts have no ``sh`` on PATH unless Git Bash is installed. Hook execution tests run the compiled ``python3 '<relative wrapper>'`` argv directly with the current interpreter, exercising the same wrapper/settings/observation contracts without depending on a login shell. ``shell`` hooks need ``sh`` and are skipped when unavailable.
- Hook observation reads the JSONL hook file through ``observability.HookEvent`` and asserts the same start/finish fields.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from hhcortex.domain.constants import ExecutionScopeRepositories
from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    AgentHook,
    ExecutorDefinition,
    RepositoryContext,
)
from hhcortex.observability import HookEvent
from hhcortex.runtime.agent_cli import apply_agent_cli_credential, host_agent_cli_home
from hhcortex.runtime.conversation_assets import conversation_asset
from hhcortex.runtime.core import InvocationOptions
from hhcortex.runtime.hooks import (
    hook_execution_environment,
    merge_agent_hook_definitions,
)
from hhcortex.runtime.materialize import materialize
from hhcortex.runtime.protocol import (
    ProtocolObserver,
    is_submit_gate_tool_name,
)
from hhcortex.runtime.provider import provider_for_kind, provider_invocation
from hhcortex.runtime.provider_agentcli import (
    AgentCLICommandOptions,
    stage_agent_cli_conversation_command,
)

SH = shutil.which("sh")


def test_is_submit_gate_tool_name_accepts_common_mcp_prefixes() -> None:
    accepted = [
        "submit_gate_result",
        " submit_gate_result ",
        "mcp__agentflow-gate__submit_gate_result",
        "agentflow-gate__submit_gate_result",
        "agentflow-gate_submit_gate_result",
        "agentflow-gate:submit_gate_result",
        "agentflow-gate/submit_gate_result",
        "agentflow-gate.submit_gate_result",
    ]
    for name in accepted:
        assert is_submit_gate_tool_name(name) is True, name
    rejected = ["", "other_tool", "__submit_gate_result", "submit_gate_result_v2"]
    for name in rejected:
        assert is_submit_gate_tool_name(name) is False, name


def test_codex_mcp_tool_call_reads_tool_field() -> None:
    from hhcortex.domain.models import TelemetryEvent

    seen: list[TelemetryEvent] = []
    observer = ProtocolObserver(
        ExecutorDefinition(kind="codex", protocol="jsonl"), lambda event: seen.append(event)
    )
    observer.handle(
        TelemetryEvent(
            category="process",
            name="process.stdout",
            message=json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "call-1",
                        "type": "mcp_tool_call",
                        "tool": "agentflow-gate_submit_gate_result",
                        "status": "completed",
                    },
                }
            ),
        )
    )
    found = any(
        event.category == "tool"
        and getattr(getattr(event, "tool", None), "name", "")
        == "agentflow-gate_submit_gate_result"
        for event in seen
    )
    assert found, seen


async def test_sop_drain_deadline_fires_for_non_codebuddy() -> None:
    observer = ProtocolObserver(
        ExecutorDefinition(kind="claude-code", protocol="stream-json"), lambda event: None
    )
    deadline = observer.sop_drain_deadline(None)
    assert deadline is not None
    from hhcortex.domain.models import TelemetryEvent

    observer.handle(
        TelemetryEvent(
            category="process",
            name="process.stdout",
            message='{"type":"result","subtype":"success","result":"done"}',
        )
    )
    await asyncio.wait_for(deadline.wait(), timeout=3.0)


async def test_agent_cli_conversation_long_prompt(tmp_path: Path) -> None:
    prompt = "项目记录 λ\n" * 12_000
    for kind in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode"):
        root = tmp_path / kind
        root.mkdir()
        command, input_state = stage_agent_cli_conversation_command(
            str(root),
            kind,
            AgentCLICommandOptions(chat=True, resume="native-session", prompt=prompt),
        )
        try:
            assert all(len(arg.encode("utf-8")) <= 4096 for arg in command.argv), kind
            if kind == "cursor":
                assert command.argv[-1] == "acp"
                assert input_state.acp_prompt == prompt
                assert command.stdin is None
            elif kind == "kimi":
                assert "native-session" in command.argv and "-p" in command.argv
                prompt_path = input_state.prompt_file
                assert Path(prompt_path).read_text(encoding="utf-8") == prompt
                command.agent_cli.model = "test-model"
                command.agent_cli.approval_command = "existing-approval-hook"
                home = tmp_path / (kind + "-home")
                home.mkdir()
                apply_agent_cli_credential(
                    kind,
                    type("C", (), {"api_key": "test-key"})(),
                    command.agent_cli,
                    host_agent_cli_home(str(home)),
                    str(home),
                    command.argv,
                )
                config = (home / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
                for expected in (
                    'event = "PreToolUse"',
                    "existing-approval-hook",
                    'event = "UserPromptSubmit"',
                    "prompt-1.md",
                ):
                    assert expected in config, (kind, expected)
            elif kind == "zcode":
                text = ""
                for index, arg in enumerate(command.argv[:-1]):
                    if arg != "--attach":
                        continue
                    path = command.argv[index + 1]
                    rel = os.path.relpath(path, root).replace(os.sep, "/")
                    allowed, rewrite = conversation_asset(rel)
                    assert allowed and rewrite, (kind, path)
                    part = Path(path).read_bytes()
                    part.decode("utf-8")
                    text += part.decode("utf-8")
                assert text == prompt
            else:
                assert command.stdin is not None, kind
                data = await command.stdin.read()
                if isinstance(data, str):
                    data = data.encode("utf-8")
                got = data.decode("utf-8")
                if kind == "agy":
                    frame = json.loads(got)
                    assert frame["event"] == "user"
                    assert data.endswith(b"\n")
                    got = frame["message"]["content"]
                assert got == prompt, kind
        finally:
            input_state.close()
        for path in input_state.paths:
            assert not Path(path).exists(), (kind, path)


def test_agent_cli_conversation_short_prompt_uses_argv(tmp_path: Path) -> None:
    prompt = "x" * 4096
    for kind in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode"):
        root = tmp_path / kind
        root.mkdir()
        command, input_state = stage_agent_cli_conversation_command(
            str(root), kind, AgentCLICommandOptions(chat=True, prompt=prompt)
        )
        input_state.close()
        assert prompt in command.argv, kind
        assert command.stdin is None, kind
        assert input_state.acp_prompt is None, kind
        assert input_state.paths == [], kind


def _run_wrapper_direct(
    command: str, workspace: Path, hook_output: str, stdin: str, extra_env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Run the compiled ``python3 '<relative wrapper>'`` argv with this interpreter."""
    import subprocess

    parts = command.split(" ", 1)
    assert len(parts) == 2 and parts[0] == "python3", command
    rel = parts[1]
    if len(rel) >= 2 and rel[0] in ("'", '"') and rel[-1] == rel[0]:
        rel = rel[1:-1]
    wrapper = workspace / rel
    env = dict(os.environ)
    env["AGENTFLOW_HOOK_OUTPUT"] = hook_output
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(wrapper)],
        input=stdin.encode("utf-8"),
        capture_output=True,
        cwd=str(workspace),
        env=env,
        timeout=20,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _read_hook_events(path: Path) -> list:
    raw = path.read_text(encoding="utf-8")
    lines = [line for line in raw.splitlines() if line.strip()]
    out = []
    for line in lines:
        event, ok = HookEvent(line.encode("utf-8"))
        assert ok, line
        out.append(event)
    return out


@pytest.mark.parametrize("kind", ["claude-code", "codebuddy", "codex"])
def test_agent_hooks_compile_for_all_clis_and_stay_invocation_scoped(
    kind: str, tmp_path: Path
) -> None:
    hook = AgentHook(
        id="audit",
        name="Audit",
        event="PreToolUse",
        matcher="Bash",
        language="python",
        script="import json, sys\nprint(json.load(sys.stdin)['hook_event_name'])",
        timeout_sec=7,
    )
    agent = AgentDefinition(id="reviewer", name="Reviewer", hooks=[hook])
    workspace = tmp_path / kind
    workspace.mkdir()
    compiled = asyncio.run(
        materialize(
            str(workspace),
            "invoke-1",
            ExecutorDefinition(kind=kind, binary=kind),
            agent,
            AgentAssetBundle(),
        )
    )
    script = workspace / ".agentflow" / "config" / "reviewer" / "hooks" / "audit.py"
    assert "hook_event_name" in script.read_text(encoding="utf-8")
    wrapper = workspace / ".agentflow" / "config" / "reviewer" / "hooks" / "audit-agentflow.py"
    assert "_agentflow_hook_id" in wrapper.read_text(encoding="utf-8")
    assert compiled.hook_file and compiled.hook_output
    assert compiled.hooks
    code, out, err = _run_wrapper_direct(
        compiled.hooks[0].command,
        workspace,
        compiled.hook_output,
        '{"hook_event_name":"PreToolUse","tool_name":"Bash"}',
    )
    assert code == 0, err
    assert "PreToolUse" in out
    events = _read_hook_events(Path(compiled.hook_file))
    assert len(events) == 2
    started, finished = events
    assert started.name == "hook.start"
    assert finished.name == "hook.finish"
    assert finished.source.provider == kind
    assert finished.attributes.get("hookId") == "audit"
    assert finished.attributes.get("exitCode") == 0
    assert "PreToolUse" in finished.attributes.get("stdout", "")
    if kind == "claude-code":
        settings = workspace / ".agentflow" / "config" / "reviewer" / "claude-settings.json"
        raw = settings.read_text(encoding="utf-8")
        assert "PreToolUse" in raw
        assert "python3 '.agentflow/config/reviewer/hooks/audit-agentflow.py'" in raw
        assert "--settings" in compiled.args
        assert ".agentflow/config/reviewer/claude-settings.json" in compiled.args
    elif kind == "codebuddy":
        settings = workspace / ".agentflow" / "config" / "reviewer" / "codebuddy-settings.json"
        raw = settings.read_text(encoding="utf-8")
        assert "PreToolUse" in raw
        assert "python3 '.agentflow/config/reviewer/hooks/audit-agentflow.py'" in raw
    else:
        joined = " ".join(compiled.args)
        assert "hooks.PreToolUse=" in joined and "audit-agentflow.py" in joined
        codex = provider_for_kind("codex")
        prepared = codex.prepare(
            provider_invocation(
                executor=ExecutorDefinition(kind=kind, binary="codex"),
                compiled=compiled,
                options=InvocationOptions(),
            )
        )
        assert "--dangerously-bypass-hook-trust" in prepared.argv

    plain_workspace = tmp_path / "plain-workspace"
    plain_workspace.mkdir()
    plain = AgentDefinition(id="plain", name="Plain")
    plain_compiled = asyncio.run(
        materialize(
            str(plain_workspace),
            "invoke-2",
            ExecutorDefinition(kind="codex", binary="codex"),
            plain,
            AgentAssetBundle(),
        )
    )
    prepared = provider_for_kind("codex").prepare(
        provider_invocation(
            executor=ExecutorDefinition(kind="codex", binary="codex"),
            compiled=plain_compiled,
            options=InvocationOptions(),
        )
    )
    assert "--dangerously-bypass-hook-trust" not in prepared.argv
    assert "hooks." not in " ".join(prepared.argv)


@pytest.mark.skipif(SH is None, reason="shell-scoped hook execution requires sh")
def test_repository_scoped_hook_runs_in_every_repository(tmp_path: Path) -> None:
    import subprocess

    workspace = tmp_path / "ws"
    workspace.mkdir()
    for name in ("frontend", "backend"):
        (workspace / name).mkdir()
    hook = AgentHook(
        id="repo-audit",
        name="Repository audit",
        event="PreToolUse",
        language="shell",
        execution_scope=ExecutionScopeRepositories,
        script='printf \'%s|%s\' "$AGENTFLOW_REPOSITORY_NAME" "$PWD" > "$AGENTFLOW_WORKSPACE/hook-$AGENTFLOW_REPOSITORY_ID.txt"',
        timeout_sec=7,
    )
    agent = AgentDefinition(id="reviewer", name="Reviewer", hooks=[hook])
    compiled = asyncio.run(
        materialize(
            str(workspace),
            "invoke-repositories",
            ExecutorDefinition(kind="codex", binary="codex"),
            agent,
            AgentAssetBundle(),
        )
    )
    repositories = [
        RepositoryContext(repository_id="frontend-id", name="Frontend", workspace_dir="frontend"),
        RepositoryContext(repository_id="backend-id", name="Backend", workspace_dir="backend"),
    ]
    environment = hook_execution_environment(repositories)
    env = dict(os.environ)
    env["AGENTFLOW_HOOK_OUTPUT"] = compiled.hook_output
    env["AGENTFLOW_REPOSITORIES_JSON"] = environment["AGENTFLOW_REPOSITORIES_JSON"]
    wrapped = compiled.hooks[0].command
    proc = subprocess.run(
        [SH or "sh", "-lc", wrapped],
        input='{"hook_event_name":"PreToolUse","tool_name":"Bash"}',
        capture_output=True,
        cwd=str(workspace),
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == b""
    for repository in repositories:
        content = (workspace / f"hook-{repository.repository_id}.txt").read_text(encoding="utf-8")
        expected = os.path.join(str(workspace), repository.workspace_dir)
        assert expected in content, (repository, content)
    raw_events = Path(compiled.hook_file).read_text(encoding="utf-8")
    lines = [line for line in raw_events.splitlines() if line.strip()]
    assert len(lines) == 4, raw_events
    for index, repository in enumerate(repositories):
        for line in lines[index * 2 : index * 2 + 2]:
            event, ok = HookEvent(line.encode("utf-8"))
            assert ok
            assert event.attributes.get("repositoryId") == repository.repository_id
            assert event.attributes.get("repositoryDir") == repository.workspace_dir


def test_merge_agent_hook_definitions_uses_system_then_role_and_rejects_id_conflicts() -> None:
    system_hook = AgentHook(id="system-audit", event="Stop", language="shell", script="true")
    role_hook = AgentHook(id="role-audit", event="Stop", language="shell", script="true")
    merged = merge_agent_hook_definitions([system_hook], [role_hook])
    assert len(merged) == 2
    assert merged[0].id == system_hook.id
    assert merged[1].id == role_hook.id
    with pytest.raises(ValueError):
        merge_agent_hook_definitions([system_hook], [AgentHook(id=system_hook.id)])
    empty_system = merge_agent_hook_definitions([], [role_hook])
    assert len(empty_system) == 1 and empty_system[0].id == role_hook.id