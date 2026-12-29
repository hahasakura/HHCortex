"""Covers deployment-registered extra credential sources, BindExtra environment
binding and stale-host-value clearing, origin-based compact-command redaction,
Docker exec passing credential values only via its environment, credential
environment key marking, conversation wire/rebuild binding, and
CommandSpecWithCredentialEnv declaration/missing-credential behavior.

Overlap notes:
- Source-listing and merge cases overlap ``test_runtime_workspace_misc.py::test_extra_credentials_registry_and_spec_binding``, keeping source-merge assertions.
- Origin-based credential-env redaction extends checks in ``test_runtime_core_cases.py`` and ``test_runtime_providers_edges.py`` with a credential-origin key.
- Docker exec credential environment passes values by name and overlaps ``test_runtime_sandbox_docker.py`` and ``test_runtime_docker_cases.py`` with direct argv/env assertions.
- Conversation path credential-env binding mirrors the pool-side rebuild without starting a subprocess; the wire/rebuild path is checked directly.
- CommandSpec credential-env cases overlap ``test_runtime_workspace_misc.py`` and ``test_runtime_workspace_preparation.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import DockerfileDefinition, SandboxProfile
from hhcortex.runtime import run_credentials_extra as extra
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime.command_binding import BIND_EXTRA, BIND_GIT, BIND_MCP, bind_command
from hhcortex.runtime.conversation_process import conversation_command_for
from hhcortex.runtime.core import CommandSpec, RunCredentials, SandboxRequirements
from hhcortex.runtime.process import compact_command
from hhcortex.runtime.sandbox_docker import DockerSandbox
from hhcortex.runtime.sandbox_local import LocalSandbox


def test_extra_run_credentials_no_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extra, "_extra_credential_sources", [])
    assert extra.extra_run_credentials(42) is None


def test_extra_run_credentials_merges_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []

    def first(user_id: int) -> dict[str, str]:
        seen.append(user_id)
        assert user_id == 7
        return {"gateway": "g1", "shared": "first"}

    def second(user_id: int) -> dict[str, str]:
        return {"registry": "r1", "shared": "second"}

    monkeypatch.setattr(extra, "_extra_credential_sources", [first, second])
    got = extra.extra_run_credentials(7)
    assert got == {"gateway": "g1", "registry": "r1", "shared": "second"}
    assert seen == [7]


async def test_bind_extra_credential_env(tmp_path: Path) -> None:
    workspace = str(tmp_path)
    sandbox = LocalSandbox(workspace=workspace)
    command = CommandSpec(
        argv=["sh", "-c", "exit 0"],
        credential_bindings=[BIND_EXTRA],
        extra_credential_env={
            "TOOL_GATEWAY_TOKEN": "gateway",
            "TOOL_MISSING_TOKEN": "absent",
        },
    )
    credentials = RunCredentials(extra={"gateway": "tok-1"})
    bound = await bind_command(None, sandbox, workspace, command, credentials)
    assert bound.environment["TOOL_GATEWAY_TOKEN"] == "tok-1"
    # Missing credentials clear the variable so a child never inherits the
    # host process's own value.
    assert bound.environment["TOOL_MISSING_TOKEN"] == ""

    plain = CommandSpec(
        argv=list(command.argv),
        extra_credential_env=dict(command.extra_credential_env),
    )
    bound = await bind_command(None, sandbox, workspace, plain, credentials)
    assert "TOOL_GATEWAY_TOKEN" not in bound.environment


def test_compact_command_redacts_credential_env_keys_by_origin() -> None:
    args = [
        "docker",
        "exec",
        "-e",
        "AWS_SECRET_ACCESS_KEY=super-secret",
        "-e",
        "PATH=/usr/bin",
        "container",
        "sh",
    ]
    got = compact_command(args, "aws_secret_access_key")
    assert "super-secret" not in got
    assert "AWS_SECRET_ACCESS_KEY=<redacted>" in got
    assert "PATH=/usr/bin" in got


async def test_docker_exec_passes_credential_environment_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = DockerSandbox(
        id="fixture",
        workspace=str(tmp_path),
        profile=SandboxProfile(driver="docker"),
        requirements=SandboxRequirements(),
        dockerfile=DockerfileDefinition(content="FROM scratch\n"),
        name="fixture",
    )
    captured: list[Any] = []

    async def run_command(
        invocation: Any, sink: Any, command: Any, ctx: Any
    ) -> tuple[str, BaseException | None]:
        captured.append(invocation)
        return "ok", None

    monkeypatch.setattr(sd, "run_command", run_command)
    command = CommandSpec(
        argv=["true"],
        environment={"BOUND_HEADER": "fixture-header-value"},
        credential_env_keys=["BOUND_HEADER"],
    )
    out, err = await sandbox.exec_once(None, command, None)
    assert out == "ok" and err is None
    invocation = captured[0]
    argv = list(invocation.argv)
    assert any(
        argv[index] == "-e" and argv[index + 1] == "BOUND_HEADER"
        for index in range(len(argv) - 1)
    )
    assert all("fixture-header-value" not in item for item in argv)
    assert invocation.env is not None
    assert "BOUND_HEADER=fixture-header-value" in invocation.env


async def test_bind_extra_marks_credential_env_keys_for_redaction(tmp_path: Path) -> None:
    workspace = str(tmp_path)
    sandbox = LocalSandbox(workspace=workspace)
    command = CommandSpec(
        argv=["sh", "-c", "exit 0"],
        credential_bindings=[BIND_EXTRA],
        extra_credential_env={"AWS_SECRET_ACCESS_KEY": "gateway"},
    )
    bound = await bind_command(
        None,
        sandbox,
        workspace,
        command,
        RunCredentials(extra={"gateway": "tok-1"}),
    )
    assert "AWS_SECRET_ACCESS_KEY" in bound.credential_env_keys


async def test_conversation_path_binds_extra_credential_env(tmp_path: Path) -> None:
    workspace = str(tmp_path)
    sandbox = LocalSandbox(workspace=workspace)
    command = CommandSpec(
        argv=["cli", "--model", "m"],
        provider="codebuddy",
        credential_bindings=[BIND_EXTRA],
        extra_credential_env={"MY_TOOL_TOKEN": "gateway", "MY_ABSENT_TOKEN": "absent"},
    )
    wire = conversation_command_for(
        command, RunCredentials(extra={"gateway": "host-owned-value"})
    )
    assert wire.extra_credential_env["MY_TOOL_TOKEN"] == "gateway"

    rebuilt = CommandSpec(
        argv=list(wire.argv),
        provider=wire.provider,
        credential_bindings=list(wire.bindings),
        extra_credential_env=dict(wire.extra_credential_env),
    )
    bound = await bind_command(None, sandbox, workspace, rebuilt, wire.credentials)
    assert bound.environment["MY_TOOL_TOKEN"] == "host-owned-value"
    assert bound.environment["MY_ABSENT_TOKEN"] == ""


def test_command_spec_with_credential_env_noop_without_declaration() -> None:
    spec = CommandSpec(
        argv=["sh", "-c", "exit 0"], credential_bindings=[BIND_GIT]
    )
    out = extra.command_spec_with_credential_env(spec, None, RunCredentials())
    assert out.credential_bindings == [BIND_GIT]
    assert not out.extra_credential_env


def test_command_spec_with_credential_env_appends_binding() -> None:
    spec = CommandSpec(
        argv=["sh", "-c", "exit 0"], credential_bindings=[BIND_GIT, BIND_MCP]
    )
    env = {"BG_USER_TOKEN": "knotToken"}
    out = extra.command_spec_with_credential_env(
        spec, env, RunCredentials(extra={"knotToken": "tok-1"})
    )
    assert out.credential_bindings == [BIND_GIT, BIND_MCP, BIND_EXTRA]
    assert out.extra_credential_env["BG_USER_TOKEN"] == "knotToken"
    assert spec.credential_bindings == [BIND_GIT, BIND_MCP]


def test_command_spec_with_credential_env_fails_on_missing_credential() -> None:
    spec = CommandSpec(argv=["sh", "-c", "exit 0"])
    env = {"BG_USER_TOKEN": "knotToken"}
    with pytest.raises(RuntimeError, match="knotToken"):
        extra.command_spec_with_credential_env(spec, env, RunCredentials())
