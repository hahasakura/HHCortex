"""Core provider, runner helper, protocol tool and credential tests."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ExecutorDefinition,
    TelemetryEvent,
)
from hhcortex.domain.user import ErrCodeBuddyEnterpriseEndpointRequired
from hhcortex.runtime.codebuddy_credential_error import explain_code_buddy_credential_rejection
from hhcortex.runtime.codebuddy_credentials import (
    bind_code_buddy_credential,
    read_code_buddy_settings,
)
from hhcortex.runtime.core import CodeBuddyCredential, CommandSpec, InvocationOptions
from hhcortex.runtime.materialize import CompiledConfig
from hhcortex.runtime.protocol_tools import (
    clip_tool_msg,
    first_log_line,
    looks_like_source,
    slim_tool_input,
    summarize_tool_call,
    summarize_tool_result,
    tool_input_ready,
    tool_result_text,
)
from hhcortex.runtime.provider import (
    MAX_ARGV_PROMPT_BYTES,
    drop_arg_with_value,
    has_arg,
    merge_sandbox_requirements,
    prepare_provider_command,
    prompt_on_stdin,
    provider_for_kind,
    provider_invocation,
)
from hhcortex.runtime.provider_codebuddy import isolate_code_buddy_flags_with_source
from hhcortex.runtime.runner import (
    ExecutorRunner,
    append_task_prompt_to_system_file,
    clip_executor_output,
    clip_on_rune_boundary,
    executor_reported_error,
    format_go_duration,
    mock_should_submit_gate,
    write_task_prompt_file,
)
from hhcortex.runtime.runner import (
    drop_arg_with_value as runner_drop_arg_with_value,
)
from hhcortex.runtime.runner import (
    has_arg as runner_has_arg,
)


def _has_contiguous(argv: list[str], wanted: list[str]) -> bool:
    for i in range(len(argv) - len(wanted) + 1):
        if argv[i : i + len(wanted)] == wanted:
            return True
    return False


def test_providers_build_final_argv_without_duplicate_managed_flags() -> None:
    cases = [
        ("claude-code", "local", "--system-prompt-file"),
        ("codebuddy", "local", "--permission-mode"),
        ("codex", "docker", "--sandbox"),
    ]
    for kind, driver, key in cases:
        compiled = CompiledConfig(args=[key, "stale", key, "managed"], agent_root=".agentflow/probe")
        if kind == "codex":
            compiled.args = []
        command = provider_for_kind(kind).prepare(
            provider_invocation(
                executor=ExecutorDefinition(kind=kind, binary=kind),
                compiled=compiled,
                prompt="probe",
                driver=driver,
            )
        )
        argv = command.argv
        assert argv.count(key) == 1, (kind, argv)
        assert argv[-1] == "probe", (kind, argv)
        if kind == "codebuddy":
            assert len(argv) >= 2 and argv[-2] == "--", argv


def test_codebuddy_plugin_directory_cannot_consume_prompt() -> None:
    command = provider_for_kind("codebuddy").prepare(
        provider_invocation(
            executor=ExecutorDefinition(kind="codebuddy", binary="codebuddy"),
            compiled=CompiledConfig(agent_root=".agentflow/probe", has_skills=True),
            prompt="create fix-plan.md",
            driver="local",
        )
    )
    argv = command.argv
    assert len(argv) >= 5
    assert argv[-4:] == ["--plugin-dir", ".agentflow/probe", "--", "create fix-plan.md"]


def test_claude_print_mode_adds_verbose_for_stream_json_compatibility() -> None:
    command = provider_for_kind("claude-code").prepare(
        provider_invocation(
            executor=ExecutorDefinition(
                kind="claude-code",
                binary="claude",
                args=["-p", "--output-format", "stream-json"],
            ),
            compiled=CompiledConfig(agent_root=".agentflow/probe"),
            prompt="probe",
            driver="local",
        )
    )
    assert has_arg(command.argv, "--verbose"), command.argv


def test_providers_resume_existing_cli_session() -> None:
    cases = [
        ("codex", "codex", ["exec", "--json"], ["resume", "session-123", "continue"]),
        (
            "claude-code",
            "claude",
            ["-p", "--resume", "stale"],
            ["--resume", "session-123", "continue"],
        ),
        ("codebuddy", "codebuddy", ["-p", "--resume=stale"], ["--resume", "session-123", "--", "continue"]),
    ]
    for kind, binary, args, wanted in cases:
        command = provider_for_kind(kind).prepare(
            provider_invocation(
                executor=ExecutorDefinition(kind=kind, binary=binary, args=list(args)),
                compiled=CompiledConfig(agent_root=".agentflow/probe"),
                prompt="continue",
                options=InvocationOptions(resume_session_id="session-123"),
            )
        )
        assert _has_contiguous(command.argv, wanted), (kind, command.argv)
        assert "stale" not in " ".join(command.argv), (kind, command.argv)


def test_positional_prompt_keeps_short_task_on_argv() -> None:
    command = provider_for_kind("codebuddy").prepare(
        provider_invocation(
            executor=ExecutorDefinition(kind="codebuddy", binary="codebuddy"),
            compiled=CompiledConfig(agent_root=".agentflow/probe"),
            prompt="create fix-plan.md",
            prompt_file=".agentflow/runtime/x/task-prompt.md",
            driver="local",
        )
    )
    assert command.argv[-1] == "create fix-plan.md"


def test_positional_prompt_prefers_task_file_over_inline_body() -> None:
    long_prompt = "上游产物" * 20_000
    command = provider_for_kind("codebuddy").prepare(
        provider_invocation(
            executor=ExecutorDefinition(kind="codebuddy", binary="codebuddy"),
            compiled=CompiledConfig(agent_root=".agentflow/closer"),
            prompt=long_prompt,
            prompt_file=".agentflow/runtime/close-3-1/task-prompt.md",
            driver="local",
        )
    )
    last = command.argv[-1]
    assert long_prompt[:20] not in last
    assert ".agentflow/runtime/close-3-1/task-prompt.md" in last
    assert len(last.encode("utf-8")) <= 400


def test_providers_declare_sandbox_requirements() -> None:
    cases = [
        ("claude-code", True),
        ("codebuddy", True),
        ("codex", False),
        ("mock", False),
    ]
    for kind, bun_fs in cases:
        requirements = provider_for_kind(kind).sandbox_requirements()
        state = requirements.cli_states[0].directory if requirements.cli_states else ""
        assert state == "", (kind, requirements)
        assert requirements.bun_fs is bun_fs, (kind, requirements)


def test_effort_flag_injected_per_provider() -> None:
    cases = [
        ("claude-code", ["--effort", "high"]),
        ("codebuddy", ["--effort", "high"]),
        ("codex", ["-c", 'model_reasoning_effort="high"']),
    ]
    for kind, wanted in cases:
        command = provider_for_kind(kind).prepare(
            provider_invocation(
                executor=ExecutorDefinition(kind=kind, binary=kind, effort="high"),
                compiled=CompiledConfig(agent_root=".agentflow/probe"),
                prompt="probe",
                driver="local",
            )
        )
        assert _has_contiguous(command.argv, wanted), (kind, command.argv)
        assert command.argv[-1] == "probe", (kind, command.argv)


def test_effort_flag_placement_before_codex_resume() -> None:
    command = provider_for_kind("codex").prepare(
        provider_invocation(
            executor=ExecutorDefinition(kind="codex", binary="codex", args=["exec"], effort="xhigh"),
            compiled=CompiledConfig(agent_root=".agentflow/probe"),
            prompt="continue",
            options=InvocationOptions(resume_session_id="session-123"),
        )
    )
    argv = command.argv
    assert 'model_reasoning_effort="xhigh"' in argv
    assert "resume" in argv
    assert argv.index('model_reasoning_effort="xhigh"') < argv.index("resume"), argv


def test_effort_flag_omitted_without_effort_and_not_duplicated() -> None:
    command = provider_for_kind("codebuddy").prepare(
        provider_invocation(
            executor=ExecutorDefinition(
                kind="codebuddy",
                binary="codebuddy",
                args=["--effort", "medium"],
            ),
            compiled=CompiledConfig(agent_root=".agentflow/probe"),
            prompt="probe",
            driver="local",
        )
    )
    assert command.argv.count("--effort") == 1
    assert _has_contiguous(command.argv, ["--effort", "medium"])


def test_prompt_on_stdin_keeps_short_prompt_on_argv() -> None:
    command = CommandSpec(argv=["codebuddy", "-p", "--", "hello"])
    got = prompt_on_stdin(command, "hello")
    assert " ".join(got.argv) == "codebuddy -p -- hello"
    assert got.stdin is None


def test_prompt_on_stdin_moves_oversized_prompt() -> None:
    prompt = "对话历史" * (MAX_ARGV_PROMPT_BYTES // 12 + 100)
    argv = ["codebuddy", "-p", "--output-format", "stream-json", "--", prompt]
    got = prompt_on_stdin(CommandSpec(argv=list(argv), provider="codebuddy"), prompt)
    assert " ".join(got.argv) == "codebuddy -p --output-format stream-json --"
    assert got.stdin is not None
    data = got.stdin.read()
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    assert data == prompt
    assert argv[-1] == prompt, "caller argv must not be modified"


def test_prompt_on_stdin_leaves_other_shapes_alone() -> None:
    prompt = "x" * (MAX_ARGV_PROMPT_BYTES + 1)
    cases = {
        "no terminator": CommandSpec(argv=["cli", "-p", prompt]),
        "different prompt": CommandSpec(argv=["cli", "-p", "--", "summary"]),
        "stdin in use": CommandSpec(
            argv=["cli", "-p", "--", prompt],
            stdin=object(),
        ),
    }
    for name, command in cases.items():
        got = prompt_on_stdin(command, prompt)
        assert got.argv == command.argv, name
        assert got.stdin is command.stdin, name


def test_has_arg_cases() -> None:
    cases = [
        ([], "--model", False),
        (["-p", "--model", "x"], "--model", True),
        (["--Model"], "--model", False),
        (["--model=x"], "--model", False),
        (["a", ""], "", True),
    ]
    for values, wanted, expected in cases:
        assert has_arg(values, wanted) is expected
        assert runner_has_arg(values, wanted) is expected


def test_drop_arg_with_value_removes_every_flag_and_form() -> None:
    original = [
        "cli",
        "--resume",
        "s1",
        "-p",
        "--tools=Read",
        "--model",
        "m",
        "--tools",
        "Bash",
        "--resume=s2",
        "prompt",
    ]
    snapshot = list(original)
    got = drop_arg_with_value(original, "--resume", "--tools")
    assert got == ["cli", "-p", "--model", "m", "prompt"]
    assert runner_drop_arg_with_value(original, "--resume", "--tools") == got
    assert drop_arg_with_value(["cli", "--resume", "s1", "-p"], "--resume") == ["cli", "-p"]
    assert original == snapshot


def test_isolate_code_buddy_flags_replaces_all_isolation_flags() -> None:
    cases = [
        (
            [
                "codebuddy",
                "-p",
                "--plugin-dir",
                "/x",
                "--setting-sources=project",
                "--permission-mode=dontAsk",
                "--output-format",
                "stream-json",
            ],
            [
                "codebuddy",
                "-p",
                "--output-format",
                "stream-json",
                "-y",
                "--permission-mode",
                "bypassPermissions",
                "--setting-sources",
                "none",
            ],
        ),
        (
            ["--dangerously-skip-permissions", "--permission-mode", "plan", "-p"],
            [
                "--dangerously-skip-permissions",
                "-p",
                "--permission-mode",
                "bypassPermissions",
                "--setting-sources",
                "none",
            ],
        ),
        (
            [],
            ["-y", "--permission-mode", "bypassPermissions", "--setting-sources", "none"],
        ),
    ]
    for values, wanted in cases:
        assert isolate_code_buddy_flags_with_source(values, "none") == wanted


def test_summarize_skill_tool_call_includes_skill_name() -> None:
    assert summarize_tool_call("Skill", {"skill": "unit-test"}) == "Skill unit-test"
    attrs = slim_tool_input({"skill": "unit-test", "args": "ignored"})
    assert attrs["input"]["skill"] == "unit-test"


def test_protocol_tool_helper_branches() -> None:
    ready_cases = [
        ({}, False),
        ({"x": 1}, True),
        (" ", False),
        ("x", True),
        (None, False),
        (42, True),
    ]
    for value, ready in ready_cases:
        assert tool_input_ready(value) is ready, value
    for value in (
        None,
        " text ",
        ["a", {"stdout": "b"}],
        {"content": "c"},
        {"output": "d"},
        42,
    ):
        tool_result_text(value)
        slim_tool_input(value)
    for name, failed, content in (
        ("", True, ""),
        ("Bash", True, "boom\nmore"),
        ("Read", False, "package main"),
        ("Shell", False, "ok"),
        ("Other", False, "a\nb"),
        ("Other", False, ""),
    ):
        assert summarize_tool_result(name, failed, content) != ""
    assert looks_like_source("a\nb\nc\nd")
    assert looks_like_source("func x()")
    assert not looks_like_source("plain")
    assert first_log_line(" a\r\nb") == "a"
    assert clip_tool_msg("x" * 200) != "x" * 200


def test_executor_cases_provider_helpers() -> None:
    base = provider_for_kind("custom")
    assert base.kind() == "custom"
    assert base.materialize(object()) is None
    command = base.prepare(
        provider_invocation(
            executor=ExecutorDefinition(kind="custom", binary="tool", model="m"),
            prompt="p",
        )
    )
    assert command.argv[-1] == "p"
    for kind in ("claude-code", "codebuddy", "codex", "custom"):
        prepared = prepare_provider_command(
            ExecutorDefinition(kind=kind, binary=kind),
            "prompt",
            "runner",
            InvocationOptions(),
        )
        assert prepared.argv
    for kind, expected in (
        ("claude-code", "claude-code"),
        ("codebuddy", "codebuddy"),
        ("codex", "codex"),
        ("mock", "mock"),
    ):
        assert provider_for_kind(kind).kind() == expected


def test_merge_sandbox_requirements() -> None:
    from hhcortex.runtime.core import CLIStateRequirement, SandboxRequirements

    merged = merge_sandbox_requirements(
        SandboxRequirements(bun_fs=True, cli_states=[CLIStateRequirement(directory=".a"), CLIStateRequirement()]),
        SandboxRequirements(
            cli_states=[CLIStateRequirement(directory=".a"), CLIStateRequirement(directory=".b")]
        ),
    )
    assert merged.bun_fs
    assert [state.directory for state in merged.cli_states] == [".a", ".b"]


def test_bind_code_buddy_enterprise_credential_preserves_settings(tmp_path: Path) -> None:
    workspace = tmp_path
    config_dir = workspace / ".agentflow" / "config"
    config_dir.mkdir(parents=True)
    original = (
        '{"hooks":{"PreToolUse":[{"matcher":"Bash"}]},"endpoint":"https://old.example",'
        '"env":{"CODEBUDDY_INTERNET_ENVIRONMENT":"internal","EXISTING_SETTING":"keep"}}'
    )
    settings = config_dir / "settings.json"
    settings.write_text(original, encoding="utf-8")
    role_settings = workspace / ".agentflow" / "role-settings.json"
    try:
        if not role_settings.exists():
            os.symlink("config/settings.json", role_settings)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")
    argv = ["codebuddy", "-p", "--settings", ".agentflow/role-settings.json", "--", "prompt"]
    credential = CodeBuddyCredential(
        api_key="ck_fixture",
        base_url="https://enterprise.example/",
        internet_environment="selfhosted",
    )
    for docker in (False, True):
        env = {"CODEBUDDY_AUTH_TOKEN": "other-account"}
        bound = bind_code_buddy_credential(
            list(argv),
            env,
            credential,
            str(workspace),
            "",
            docker,
        )
        assert bound[3:] == ["-p", "--", "prompt"], bound
        path = bound[2]
        if docker:
            assert path.startswith("/workspace/"), path
            path = str(workspace / path[len("/workspace/") :])
        raw = Path(path).read_bytes()
        doc = json.loads(raw)
        assert doc["endpoint"] == "https://enterprise.example"
        assert doc["hooks"] == {"PreToolUse": [{"matcher": "Bash"}]}
        assert doc["env"] == {
            "CODEBUDDY_INTERNET_ENVIRONMENT": "selfhosted",
            "EXISTING_SETTING": "keep",
        }
        assert env["CODEBUDDY_API_KEY"] == "ck_fixture"
        assert env["CODEBUDDY_INTERNET_ENVIRONMENT"] == "selfhosted"
        assert env["CODEBUDDY_AUTH_TOKEN"] == ""
        assert env["CODEBUDDY_BASE_URL"] == ""
        assert "ck_fixture" not in raw.decode("utf-8")
    assert settings.read_text(encoding="utf-8") == original
    credential.base_url = ""
    with pytest.raises(ErrCodeBuddyEnterpriseEndpointRequired) as exc_info:
        bind_code_buddy_credential(list(argv), {}, credential, str(workspace), "", False)
    assert "请填写 CodeBuddy 企业服务地址" in str(exc_info.value)


def test_codebuddy_node_credential_errors_identify_attempted_site() -> None:
    credential = CodeBuddyCredential(internet_environment="ioa")
    err = explain_code_buddy_credential_rejection(credential, "401 Unauthorized", None)
    assert err is not None and "iOA鉴权失败（HTTP 401）" in str(err)
    cli_err = RuntimeError("CodeBuddy provider returned status code 403")
    err = explain_code_buddy_credential_rejection(credential, "", cli_err)
    assert err is not None and "iOA拒绝访问" in str(err)
    git_err = RuntimeError("git fetch failed with HTTP 403")
    assert explain_code_buddy_credential_rejection(credential, "", git_err) is git_err
    assert (
        explain_code_buddy_credential_rejection(
            credential,
            "The endpoint returned HTTP 401 in the test.",
            None,
        )
        is None
    )


def test_read_code_buddy_settings_validates_workspace_paths(tmp_path: Path) -> None:
    workspace = tmp_path
    target = workspace / ".agentflow" / "config" / "settings.json"
    target.parent.mkdir(parents=True)
    target.write_text('{"ok":true}', encoding="utf-8")
    assert read_code_buddy_settings(".agentflow/config/settings.json", str(workspace), "") == b'{"ok":true}'
    with pytest.raises(ValueError):
        read_code_buddy_settings("../outside.json", str(workspace), "")


def test_runner_output_helpers_and_errors() -> None:
    clipped = clip_executor_output("  hello  ")
    assert clipped == "hello"
    big = "a" * (32 << 10) + "é"
    result = clip_executor_output(big)
    assert result.startswith("a" * (32 << 10))
    assert f"\n… [output truncated, {len(big.encode('utf-8'))} bytes]" in result
    assert clip_on_rune_boundary("a" * 10, 10) == "a" * 10
    error = executor_reported_error("401 Unauthorized", "")
    assert "401 Unauthorized" in str(error)
    error = executor_reported_error("first line\nsecond", "")
    assert str(error) == "executor reported an error: first line"
    error = executor_reported_error("   ", "raw")
    assert str(error) == "executor reported an error"
    long_line = "x" * 300
    error = executor_reported_error(long_line, "")
    assert str(error) == "executor reported an error: " + "x" * 240
    assert format_go_duration(0) == "0s"
    assert format_go_duration(90) == "1m30s"
    assert format_go_duration(1800) == "30m0s"


def test_task_prompt_files_and_mock_gate(tmp_path: Path) -> None:
    workspace = tmp_path
    runtime_rel = ".agentflow/runtime/inv"
    prompt_rel = write_task_prompt_file(str(workspace), runtime_rel, "task")
    assert prompt_rel == ".agentflow/runtime/inv/task-prompt.md"
    assert (workspace / prompt_rel).read_text(encoding="utf-8") == "task"
    agent_rel = ".agentflow/agents/a"
    (workspace / agent_rel).mkdir(parents=True)
    (workspace / agent_rel / "agent-system.md").write_text("base", encoding="utf-8")
    append_task_prompt_to_system_file(str(workspace), agent_rel, "任务")
    assert (workspace / agent_rel / "agent-system.md").read_text(encoding="utf-8") == "base\n\n# 本次节点任务书\n\n任务\n"

    gate = ".agentflow/gate.json"
    lost = AgentDefinition(id="lost", prompt="[[mock:session=lost]]")
    options = InvocationOptions(gate_result_path=gate, resume_session_id="session")
    assert not mock_should_submit_gate(str(workspace), lost, options)
    assert not mock_should_submit_gate(str(workspace), lost, options)
    options.resume_session_id = ""
    assert mock_should_submit_gate(str(workspace), lost, options)


class _CapturingSandbox:
    def __init__(self, workspace: str, driver: str = "local") -> None:
        self._workspace = workspace
        self._driver = driver
        self.argv: list[str] = []
        self.command: Any = None

    def id(self) -> str:
        return "capture"

    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return self._driver

    async def exec(self, ctx: Any, command: CommandSpec, sink: Any = None) -> tuple[str, None]:
        self.command = command
        self.argv = list(command.argv)
        return "", None


def test_executor_runner_pins_managed_native_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(root))
    monkeypatch.delenv("AGENTFLOW_PI_BIN", raising=False)
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")

    def publish(version: str) -> str:
        binary = root / "providers" / "pi" / version / "pi"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o700)
        state = {
            "current": {"pi": {"version": version, "binary": str(binary)}},
        }
        (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
        return str(binary)

    runner = ExecutorRunner()
    state_dirs: dict[str, Path] = {}

    def check(driver: str, run_id: str, binary: str, want: str) -> None:
        workspace = tmp_path / f"ws-{driver}-{run_id}-{len(state_dirs)}"
        workspace.mkdir(exist_ok=True)
        sandbox = _CapturingSandbox(str(workspace), driver)
        executor = ExecutorDefinition(kind="pi", binary=binary)
        agent = AgentDefinition(id="agent")
        _, err = asyncio.run(
            runner.run(
                None,
                sandbox,
                "invocation-" + str(len(state_dirs)),
                executor,
                agent,
                AgentAssetBundle(),
                "hello",
                InvocationOptions(run_id=run_id),
                None,
            )
        )
        assert err is None, err
        assert sandbox.argv and sandbox.argv[0] == want, (driver, run_id, sandbox.argv, want)

    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGENTFLOW_RUNNER_AUTH_DIR", str(state_root))
    check("local", "legacy", "pi", "pi")
    first = publish("1.5.2")
    check("local", "legacy", "pi", "pi")
    check("local", "run1", "pi", first)
    second = publish("1.6.0")
    check("local", "run1", "pi", first)
    check("seatbelt", "run2", "", second)
    check("bwrap", "run3", "pi", second)
    override = tmp_path / "pi-override"
    override.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_PI_BIN", str(override))
    check("docker", "run4", "pi", "pi")
    check("local", "run5", "/custom/bin/pi", "/custom/bin/pi")
    if os.name != "nt":
        # On Windows file mode bits report no execute bits, so the override is
        # only honored where file mode bits carry executability.
        check("local", "run6", "pi", str(override))


def test_executor_runner_run_protocol_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    runner = ExecutorRunner()

    class ProtocolSandbox(_CapturingSandbox):
        def __init__(self, lines: list[TelemetryEvent], raw: str = "", error: Exception | None = None) -> None:
            (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
            super().__init__(str(tmp_path / "ws"), "runner")
            self.lines = lines
            self.raw = raw
            self.error = error

        async def exec(self, ctx: Any, command: CommandSpec, sink: Any = None) -> tuple[str, Exception | None]:
            self.command = command
            self.argv = list(command.argv)
            for line in self.lines:
                if sink is not None:
                    sink(line)
            return self.raw, self.error

    got, err = asyncio.run(
        runner.run(
            None,
            ProtocolSandbox([TelemetryEvent(name="process.stdout", message='{"type":"message","text":"hello"}')], "plain output"),
            "inv",
            ExecutorDefinition(kind="custom", binary="custom", protocol="jsonl"),
            AgentDefinition(id="a"),
            AgentAssetBundle(),
            "prompt",
            InvocationOptions(),
            None,
        )
    )
    assert err is None and got == "plain output", (got, err)

    got, err = asyncio.run(
        runner.run(
            None,
            ProtocolSandbox(
                [
                    TelemetryEvent(
                        name="process.stdout",
                        message='{"type":"result","result":"401 Unauthorized","is_error":true}',
                    )
                ]
            ),
            "inv",
            ExecutorDefinition(kind="claude-code", binary="claude", protocol="stream-json"),
            AgentDefinition(id="a"),
            AgentAssetBundle(),
            "prompt",
            InvocationOptions(),
            None,
        )
    )
    assert err is not None and "401" in str(err) and got == "401 Unauthorized", (got, err)

    got, err = asyncio.run(
        runner.run(
            None,
            ProtocolSandbox(
                [
                    TelemetryEvent(
                        name="process.stdout",
                        message='{"type":"result","result":"maximum turns reached","is_error":true}',
                    )
                ]
            ),
            "inv",
            ExecutorDefinition(kind="claude-code", binary="claude", protocol="stream-json"),
            AgentDefinition(id="a"),
            AgentAssetBundle(),
            "prompt",
            InvocationOptions(),
            None,
        )
    )
    assert "max turns" in str(err).lower(), (got, err)

    got, err = asyncio.run(
        runner.run(
            None,
            ProtocolSandbox([], "partial", RuntimeError("exit")),
            "inv",
            ExecutorDefinition(kind="custom", binary="custom", protocol="jsonl"),
            AgentDefinition(id="a"),
            AgentAssetBundle(),
            "prompt",
            InvocationOptions(),
            None,
        )
    )
    assert err is not None and got == "partial", (got, err)

    got, err = asyncio.run(
        runner.run(
            None,
            ProtocolSandbox([]),
            "inv",
            ExecutorDefinition(kind="mock"),
            AgentDefinition(id="a", prompt="[[mock:session=lost]]"),
            AgentAssetBundle(),
            "prompt",
            InvocationOptions(resume_session_id="missing"),
            None,
        )
    )
    assert err is None and "No conversation found" in got, (got, err)

    events: list[TelemetryEvent] = []
    got, err = asyncio.run(
        runner.run(
            None,
            ProtocolSandbox([]),
            "inv",
            ExecutorDefinition(kind="mock"),
            AgentDefinition(id="a"),
            AgentAssetBundle(),
            "prompt",
            InvocationOptions(gate_result_path=".agentflow/gate.json"),
            events.append,
        )
    )
    if os.name == "nt":
        assert err is not None and "unsupported gate MCP" in str(err)
    else:
        assert err is None and got != "" and events, (got, events, err)


def test_prepare_remote_providers_and_builtin_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hhcortex.runtime.runner import RemoteInvocation

    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    runner = ExecutorRunner()
    for kind in ("claude-code", "codebuddy", "codex", "custom"):
        workspace = tmp_path / ("ws-" + kind)
        workspace.mkdir()
        prepared = asyncio.run(
            runner.prepare_remote(
                str(workspace),
                RemoteInvocation(
                    invocation_id="inv-" + kind,
                    executor=ExecutorDefinition(kind=kind, binary=kind, protocol="jsonl"),
                    agent=AgentDefinition(id="agent", name="Agent"),
                    prompt="do work",
                    driver="local",
                ),
            )
        )
        assert not prepared.builtin and prepared.command.argv, (kind, prepared)
    workspace = tmp_path / "mock"
    workspace.mkdir()
    gate = ".agentflow/gate.json"
    if os.name == "nt":
        with pytest.raises(ValueError, match="unsupported gate MCP"):
            asyncio.run(
                runner.prepare_remote(
                    str(workspace),
                    RemoteInvocation(
                        invocation_id="mock",
                        executor=ExecutorDefinition(kind="mock"),
                        agent=AgentDefinition(id="gate-agent", name="Gate"),
                        prompt="ok",
                        options=InvocationOptions(gate_result_path=gate),
                    ),
                )
            )
        return
    prepared = asyncio.run(
        runner.prepare_remote(
            str(workspace),
            RemoteInvocation(
                invocation_id="mock",
                executor=ExecutorDefinition(kind="mock"),
                agent=AgentDefinition(id="gate-agent", name="Gate"),
                prompt="ok",
                options=InvocationOptions(gate_result_path=gate),
            ),
        )
    )
    assert prepared.builtin
    assert (workspace / gate).exists()