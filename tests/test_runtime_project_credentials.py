"""Covers reserved project-credential settings, occupied-name rejection, Codex
shell allowlists (project, Git, and custom endpoint), DeepSeek shell keys and
module, local-sandbox execution/redaction, Git preparation exclusion,
conversation-process credentials, and JSON-preserving redaction.

Overlap: ``tests/test_runtime_workspace_misc.py`` already checks part of the context/conflict, DeepSeek/Codex policy, plain/JSON redaction and reserved-names behavior. This file keeps scenarios including exact allowlist strings, endpoint table-parse cases, Node module loading, local sandbox execution, Git preparation, and conversation-process integration.

Windows adaptations: shell-based child probes use Python child scripts. The Git preparation case uses a test-local ``LocalSandbox`` argv override on Windows (since ``CreateProcess`` does not resolve an extensionless workspace ``git`` shell script); POSIX uses the real workspace ``git`` executable on PATH. The Docker case requires the opt-in Docker script smoke environment (``AGENTFLOW_DOCKER_SCRIPT_SMOKE=1`` plus image/network setup) and is documented as an opt-in gap rather than faked.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex import gitwork
from hhcortex.domain.project import validate_project_credential_variable
from hhcortex.domain.user import DomainError
from hhcortex.runtime import agent_cli, command_binding, workspace_git
from hhcortex.runtime import conversation_process as cp
from hhcortex.runtime import conversation_sandbox as cs
from hhcortex.runtime import project_credentials as pc
from hhcortex.runtime.conversation_process import (
    ConversationCommand,
    ConversationProcessPool,
    ConversationProcessRequest,
)
from hhcortex.runtime.core import (
    BIND_GIT,
    CODEX_CORE_SHELL_ENVIRONMENT,
    CommandSpec,
    RunCredentials,
    with_codex_shell_credentials,
)
from hhcortex.runtime.sandbox_local import LocalSandbox


def _contains_arg_pair(argv: list[str], flag: str, value: str) -> bool:
    return any(
        argv[index] == flag and index + 1 < len(argv) and argv[index + 1] == value
        for index in range(len(argv))
    )


def test_project_credentials_reserve_runtime_settings() -> None:
    reserved = [
        *command_binding.WORKSPACE_GIT_SECRET_ENVIRONMENT,
        *agent_cli.AGENT_CLI_HOST_ENV,
        "ANTHROPIC_BASE_URL",
        "CODEBUDDY_BASE_URL",
        "OPENAI_BASE_URL",
        "HTTPS_PROXY",
        "GIT_SSH_COMMAND",
        "PATH",
    ]
    for name in reserved:
        for spelling in (name, name.lower()):
            with pytest.raises(DomainError):
                validate_project_credential_variable(spelling)
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "SERVICE_API_KEY",
        "PROJECT_GITHUB_TOKEN",
    ):
        validate_project_credential_variable(name)


def test_project_credential_environment_rejects_occupied_names() -> None:
    ctx = pc.with_project_credential_env(None, {"FIXTURE_SETTING": "fixture-value"})
    command = CommandSpec(environment={"FIXTURE_SETTING": ""})
    with pytest.raises(RuntimeError, match="冲突"):
        pc.sandbox_command_environment(ctx, command, None)
    with pytest.raises(RuntimeError, match="冲突"):
        pc.sandbox_command_environment(
            ctx, CommandSpec(), {"fixture_setting": ""}
        )


def test_codex_project_credential_shell_environment() -> None:
    secret = "fixture-project-credential"
    argv = [
        "codex",
        "exec",
        "-c",
        CODEX_CORE_SHELL_ENVIRONMENT,
        "-c",
        'shell_environment_policy.set.ZDOTDIR="/isolation"',
        "resume",
        "session",
        "prompt",
    ]
    command = CommandSpec(
        provider="codex",
        argv=list(argv),
        environment={"CODEX_API_KEY": "fixture-model-credential"},
    )
    ctx = pc.with_project_credential_env(
        None,
        {"PROJECT_TEST_TOKEN": secret, "PROJECT_TEST_SETTING": "fixture-setting"},
    )
    bound = pc.sandbox_command_environment(ctx, command, None)
    assert _contains_arg_pair(
        bound.argv, "-c", 'shell_environment_policy.inherit="all"'
    )
    assert CODEX_CORE_SHELL_ENVIRONMENT not in bound.argv
    expected = (
        'shell_environment_policy.include_only=["HOME","LANG","LC_ALL","LC_CTYPE",'
        '"LOGNAME","PATH","PROJECT_TEST_SETTING","PROJECT_TEST_TOKEN","SHELL",'
        '"TEMP","TMP","TMPDIR","USER","ZDOTDIR"]'
    )
    assert _contains_arg_pair(bound.argv, "-c", expected)
    assert bound.argv[-3:] == argv[-3:]
    assert secret not in " ".join(bound.argv)
    assert CODEX_CORE_SHELL_ENVIRONMENT in command.argv

    unbound = pc.sandbox_command_environment(None, command, None)
    assert unbound.argv == argv
    for policy_args in (
        ["-c", 'shell_environment_policy.filters={PATH = "include"}'],
        ['--config=shell_environment_policy.include_only=["PATH"]'],
    ):
        with_policy = ["codex", "exec", *policy_args, "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"]
        policy_command = CommandSpec(
            provider="codex",
            argv=list(with_policy),
            environment=dict(command.environment),
        )
        got = pc.sandbox_command_environment(ctx, policy_command, None)
        assert got.argv == with_policy

    chat = CommandSpec(provider="codex", argv=["codex", "app-server", "--stdio"])
    bound_chat = pc.sandbox_command_environment(ctx, chat, None)
    assert bound_chat.argv == chat.argv
    assert bound_chat.project_credential_env["PROJECT_TEST_TOKEN"] == secret


def test_codex_git_shell_environment() -> None:
    gateway = "http://127.0.0.1/internal/agent-tools/fixture-session/mcp"
    helper = "!agentflow-helper git-credential"
    command = CommandSpec(
        provider="codex",
        argv=["codex", "exec", "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"],
        credential_bindings=[BIND_GIT],
        environment={
            command_binding.SESSION_GATEWAY_ENV: gateway,
            command_binding.GIT_HOSTS_ENV: "http://git.example.invalid=other",
            command_binding.WORKSPACE_GIT_BINS_ENV: command_binding.DOCKER_GIT_TOOLS_MOUNT
            + "/"
            + command_binding.WORKSPACE_GIT_HTTP_BIN
            + ":"
            + command_binding.DOCKER_GIT_TOOLS_MOUNT
            + "/bin",
            command_binding.WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV: "",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.helper",
            "GIT_CONFIG_VALUE_1": helper,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_KEY_9": "unbound-config",
            "CODEX_API_KEY": "fixture-model-credential",
            "AGENTFLOW_GIT_TOKEN": "fixture-raw-git-token",
        },
    )
    git_names = (
        '"AGENTFLOW_GIT_HOSTS","AGENTFLOW_GIT_HTTP_SYSTEM_GIT",'
        '"AGENTFLOW_SESSION_GATEWAY","AGENTFLOW_WORKSPACE_GIT_BINS",'
        '"GIT_CONFIG_COUNT","GIT_CONFIG_KEY_0","GIT_CONFIG_KEY_1",'
        '"GIT_CONFIG_VALUE_0","GIT_CONFIG_VALUE_1","GIT_EXEC_PATH",'
        '"GIT_TERMINAL_PROMPT"'
    )
    core_before_path = '"HOME","LANG","LC_ALL","LC_CTYPE","LOGNAME","PATH"'
    core_after_path = '"SHELL","TEMP","TMP","TMPDIR","USER"'
    for name, project_env, project_list in (
        ("Git only", None, ""),
        (
            "Git and project",
            {"PROJECT_TEST_TOKEN": "fixture-project-value"},
            ',"PROJECT_TEST_TOKEN"',
        ),
    ):
        ctx = pc.with_project_credential_env(None, project_env)
        got = pc.sandbox_command_environment(ctx, command, None)
        want = (
            "shell_environment_policy.include_only=["
            + git_names
            + ","
            + core_before_path
            + project_list
            + ","
            + core_after_path
            + "]"
        )
        assert _contains_arg_pair(got.argv, "-c", want), name
        assert _contains_arg_pair(
            got.argv, "-c", 'shell_environment_policy.inherit="all"'
        ), name
        joined = " ".join(got.argv)
        for value in (
            gateway,
            helper,
            "fixture-project-value",
            "fixture-model-credential",
            "fixture-raw-git-token",
        ):
            assert value not in joined, name


def test_codex_git_shell_environment_preserves_command_scope() -> None:
    argv = ["codex", "exec", "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"]
    env = {
        "GIT_ALLOW_PROTOCOL": "https:ssh",
        "GIT_SSH_COMMAND": "ssh -F /tmp/fixture-config",
        "GIT_SSH_VARIANT": "ssh",
    }
    command = CommandSpec(
        provider="codex", argv=list(argv), environment=env, credential_bindings=[BIND_GIT]
    )
    ssh = with_codex_shell_credentials(command)
    want = (
        'shell_environment_policy.include_only=["GIT_ALLOW_PROTOCOL",'
        '"GIT_SSH_COMMAND","GIT_SSH_VARIANT","HOME","LANG","LC_ALL","LC_CTYPE",'
        '"LOGNAME","PATH","SHELL","TEMP","TMP","TMPDIR","USER"]'
    )
    assert _contains_arg_pair(ssh.argv, "-c", want)
    for name, case in (
        ("no Git binding", CommandSpec(provider="codex", argv=list(argv), environment=env)),
        (
            "no Git credentials",
            CommandSpec(provider="codex", argv=list(argv), credential_bindings=[BIND_GIT]),
        ),
        (
            "isolated",
            CommandSpec(
                provider="codex",
                argv=list(argv),
                environment=env,
                credential_bindings=[BIND_GIT],
                network_isolated=True,
            ),
        ),
        (
            "explicit policy",
            CommandSpec(
                provider="codex",
                environment=env,
                credential_bindings=[BIND_GIT],
                argv=[
                    "codex",
                    "exec",
                    "-c",
                    CODEX_CORE_SHELL_ENVIRONMENT,
                    "-c",
                    'shell_environment_policy.include_only=["PATH"]',
                    "prompt",
                ],
            ),
        ),
    ):
        original = list(case.argv)
        got = with_codex_shell_credentials(case)
        assert got.argv == original, name


def test_codex_project_credential_shell_with_custom_endpoint() -> None:
    base_url = "https://gateway.example/v1"
    cases = (
        (
            "table replaces earlier name",
            [
                "-c=shell_environment_policy.set={INLINE_FIXTURE = 'enabled'}",
                '-c=shell_environment_policy.set.DOTTED_FIXTURE="enabled"',
            ],
        ),
        (
            "nonstring entry corrected by dotted override",
            [
                "--config=shell_environment_policy.set={INLINE_FIXTURE = 'enabled', DOTTED_FIXTURE = 1}",
                "-c",
                'shell_environment_policy.set.DOTTED_FIXTURE="enabled"',
            ],
        ),
        (
            "malformed table superseded",
            [
                "-c",
                "shell_environment_policy.set={INLINE_FIXTURE = 'old', INLINE_FIXTURE = 'duplicate'}",
                "--config=shell_environment_policy.set={INLINE_FIXTURE = 'enabled'}",
                '-c=shell_environment_policy.set.DOTTED_FIXTURE="enabled"',
            ],
        ),
    )
    for name, args in cases:
        argv = [
            "codex",
            "exec",
            "-c",
            'shell_environment_policy.set.REPLACED_FIXTURE="old"',
            *args,
        ]
        argv = command_binding.codex_user_provider_argv(
            [*argv, "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"], base_url
        )
        command = CommandSpec(
            provider="codex",
            argv=argv,
            environment={"CODEX_API_KEY": "fixture-model-key"},
        )
        ctx = pc.with_project_credential_env(
            None, {"PROJECT_TEST_TOKEN": "fixture-project-token"}
        )
        bound = pc.sandbox_command_environment(ctx, command, None)
        want = (
            'shell_environment_policy.include_only=["DOTTED_FIXTURE","HOME",'
            '"INLINE_FIXTURE","LANG","LC_ALL","LC_CTYPE","LOGNAME","PATH",'
            '"PROJECT_TEST_TOKEN","SHELL","TEMP","TMP","TMPDIR","USER"]'
        )
        assert _contains_arg_pair(bound.argv, "-c", want), name
        assert _contains_arg_pair(
            bound.argv,
            "-c",
            'model_providers.agentflow_user.base_url="' + base_url + '"',
        ), name


def test_deepseek_project_credential_shell_keys() -> None:
    command = CommandSpec(
        provider=agent_cli.AGENT_CLI_DEEP_SEEK,
        environment={agent_cli.AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS: "INHERITED_TOKEN"},
    )
    ctx = pc.with_project_credential_env(
        None,
        {"PROJECT_TEST_TOKEN": "fixture-token", "PROJECT_TEST_SETTING": "fixture-setting"},
    )
    bound = pc.sandbox_command_environment(ctx, command, None)
    assert (
        bound.environment[agent_cli.AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS]
        == "PROJECT_TEST_SETTING,PROJECT_TEST_TOKEN"
    )
    unbound = pc.sandbox_command_environment(None, command, None)
    assert unbound.environment[agent_cli.AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS] == ""


def test_deepseek_project_credential_shell_module() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to load the headless plugin")
    script = """
import assert from 'node:assert/strict';
const { apply } = await import(process.argv[1]);
const shell = { execute(spec) { assert.equal(this, shell); return spec; } };
const execute = shell.execute;
let dispose;
apply({ shell, on(name, fn) { assert.equal(name, 'dispose'); dispose = fn; } });
const spec = { command: 'true', env: { TERM: 'dumb' } };
assert.deepEqual(shell.execute(spec), {
  command: 'true', env: { PROJECT_TEST_TOKEN: 'fixture-value', TERM: 'dumb' },
});
assert.deepEqual(spec.env, { TERM: 'dumb' });
dispose();
assert.equal(shell.execute, execute);
"""
    env = dict(os.environ)
    env[agent_cli.AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS] = "PROJECT_TEST_TOKEN"
    env["PROJECT_TEST_TOKEN"] = "fixture-value"
    env["UNBOUND_TEST_TOKEN"] = "unbound"
    proc = subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            script,
            agent_cli.DSH_PROJECT_CREDENTIAL_MODULE_URL,
        ],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


async def _assert_project_credential_process(ctx: Any, sandbox: Any) -> None:
    secret = "fixture-private-value"
    scoped = pc.with_project_credential_env(ctx, {"PROJECT_TEST_TOKEN": secret})
    scoped_script = (
        "import os, sys\n"
        "value = os.environ.get('PROJECT_TEST_TOKEN') or ''\n"
        "if not value or os.environ.get('AGENTFLOW_PROJECT_CREDENTIAL_KEY'):\n"
        "    sys.exit(1)\n"
        "print(value)\n"
    )
    command = CommandSpec(
        provider="script",
        argv=[sys.executable, "-c", scoped_script],
    )
    logs: list[str] = []

    def sink(event: Any) -> None:
        logs.append(str(getattr(event, "message", event)))

    got, err = await sandbox.exec(scoped, command, sink)
    assert err is None
    assert got.strip() == "[redacted]"
    assert secret not in "\n".join(logs)

    plain_script = (
        "import os, sys\n"
        "if 'PROJECT_TEST_TOKEN' in os.environ:\n"
        "    sys.exit(1)\n"
        "print('clean')\n"
    )
    plain = CommandSpec(provider="script", argv=[sys.executable, "-c", plain_script])
    got, err = await sandbox.exec(ctx, plain, None)
    assert err is None
    assert got.strip() == "clean"


async def test_local_project_credential_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_PROJECT_CREDENTIAL_KEY", "platform-test-key")
    sandbox = LocalSandbox(id="project-credentials", workspace=str(tmp_path))
    await _assert_project_credential_process(None, sandbox)


async def test_sandbox_git_preparation_excludes_project_credential_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if os.name != "nt":
        fake_git = workspace / "git"
        fake_git.write_text(
            "#!/bin/sh\n"
            'test -z "${PROJECT_TEST_TOKEN+x}" && test "$GIT_TERMINAL_PROMPT" = 0 || exit 1\n'
            "printf git-probe\n"
            "printf diagnostic >&2\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o700)
        monkeypatch.setenv(
            "PATH", str(workspace) + os.pathsep + os.environ.get("PATH", "")
        )
        sandbox: Any = LocalSandbox(id="project-credentials", workspace=str(workspace))
    else:
        probe = tmp_path / "fake_git.py"
        probe.write_text(
            "import os, sys\n"
            "if 'PROJECT_TEST_TOKEN' in os.environ:\n"
            "    sys.exit(1)\n"
            "if os.environ.get('GIT_TERMINAL_PROMPT') != '0':\n"
            "    sys.exit(1)\n"
            "sys.stdout.write('git-probe')\n"
            "sys.stderr.write('diagnostic')\n",
            encoding="utf-8",
        )

        class _ProbeLocalSandbox(LocalSandbox):
            def command(self, ctx: Any, command: Any, base: Any = None) -> Any:
                cmd, err = super().command(ctx, command, base)
                if err is None and cmd is not None:
                    cmd["argv"] = [sys.executable, str(probe), *cmd["argv"]]
                return cmd, err

        sandbox = _ProbeLocalSandbox(id="project-credentials", workspace=str(workspace))

    ctx = pc.with_project_credential_env(None, {"PROJECT_TEST_TOKEN": "fixture-value"})
    ctx = workspace_git.with_sandbox_git(ctx, sandbox, RunCredentials())
    out = await gitwork.run_workspace_command(
        ctx,
        str(workspace),
        gitwork.WorkspaceCommand(args=["--version"], stdout_only=True),
    )
    assert out == "git-probe"


@pytest.mark.skipif(
    os.environ.get("AGENTFLOW_DOCKER_SCRIPT_SMOKE") != "1",
    reason=(
        "Docker project credential smoke test is opt-in; Go dockerScriptTestSandbox "
        "requires AGENTFLOW_DOCKER_SCRIPT_SMOKE=1 plus isolated image/network setup"
    ),
)
async def test_docker_project_credential_environment(tmp_path: Path) -> None:
    # The Python suite intentionally does not start a real Docker sandbox here.
    # Keep the case visible and skipped with the same opt-in barrier as the
    # dockerScriptTestSandbox helper; see docs/proposals/python-test-migration-gap.md.
    from hhcortex.domain.models import DockerfileDefinition, SandboxProfile
    from hhcortex.runtime.sandbox_docker import DockerSandbox, IsolatedDockerfile

    os.environ.setdefault("AGENTFLOW_ISOLATED_IMAGE", "alpine:3.20")
    os.environ.setdefault("AGENTFLOW_DOCKER_NETWORK", "none")
    name = f"agentflow-project-cred-{os.getpid()}"
    sandbox = DockerSandbox(
        id=name,
        workspace=str(tmp_path),
        profile=SandboxProfile(driver="docker"),
        dockerfile=DockerfileDefinition(content=IsolatedDockerfile),
        name=name,
    )
    try:
        await _assert_project_credential_process(None, sandbox)
    finally:
        await sandbox.close(None)


async def _conversation_poll(
    pool: ConversationProcessPool, ctx: Any, root: str, process_id: str
) -> str:
    out: list[str] = []
    after = 0
    while True:
        result = await pool.handle(
            ctx,
            root,
            req=ConversationProcessRequest(operation="poll", id=process_id, after=after),
        )
        for event in result.events:
            out.append(event.message)
        after = result.sequence
        if result.done:
            if result.error:
                raise AssertionError(result.error)
            return "".join(out)


class _ConversationProcessSandbox:
    """Minimal native-sandbox stand-in matching conversation CLI detection."""

    def __init__(self, workspace: str) -> None:
        self._workspace = workspace

    @property
    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return "seatbelt"


async def test_conversation_process_uses_project_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    workspace = tmp_path / "workspace"
    install = tmp_path / "install"
    for directory in (root, workspace, install):
        directory.mkdir()
    binary = install / "codebuddy"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    script_path = install / "fake_codebuddy.py"
    script_path.write_text(
        "import json, os, sys\n"
        "token = os.environ.get('CHAT_TEST_TOKEN') or ''\n"
        "if not token:\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':token}), flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cp, "conversation_binary", lambda provider: sys.executable)
    monkeypatch.setattr(cs, "_conversation_binary", lambda provider: sys.executable)
    monkeypatch.setattr(
        cp,
        "install_conversation_approval",
        lambda root, provider, command: command,
    )
    pool = ConversationProcessPool()
    spec = SimpleNamespace(profile=SimpleNamespace(driver="seatbelt"))

    async def factory(ctx: Any, root: str) -> Any:
        del ctx, root
        return _ConversationProcessSandbox(str(workspace)), None

    secret = "fixture-chat-value"
    started = await pool.handle(
        None,
        str(root),
        workspace=str(workspace),
        sandbox=spec,
        req=ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(
                argv=[str(binary), str(script_path)],
                provider="codebuddy",
                project_credential_env={"CHAT_TEST_TOKEN": secret},
            ),
        ),
        factories=[factory],
    )
    output = await _conversation_poll(pool, None, str(root), started.id)
    assert '"result":"[redacted]"' in output
    assert secret not in output


def test_project_credential_redactor_preserves_json() -> None:
    mask = pc.project_credential_redactor({"CREDENTIAL": '"', "PIN": "839265"})
    assert mask is not None
    got = mask('{"type":"result","result":"\\"","pin":839265}')
    event = json.loads(got)
    assert event["type"] == "result"
    assert event["result"] == "[redacted]"
    assert event["pin"] == "[redacted]"
