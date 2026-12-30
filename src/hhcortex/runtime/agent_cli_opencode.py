"""OpenCode agent CLI integration helpers."""

from __future__ import annotations

import asyncio
import copy
import os
import re
import shutil
from typing import Any

from .agent_cli import AGENT_CLI_OPEN_CODE
from .cli_version import (
    CLI_VERSION_TIMEOUT,
    cli_installation_version,
    cli_version_from_output,
    probe_host_cli_version,
)
from .core import CommandSpec, merge_environment_maps
from .toolchain import toolchain_exec_env

OPEN_CODE_RUN_ARGS = ["run", "--format", "json", "--thinking"]

OPEN_CODE_APPROVAL_VERSION_ENV = "AGENTFLOW_OPENCODE_APPROVAL_VERSION"

_DECIMAL_INT = re.compile(r"\A[+-]?[0-9]+\Z")


def _option(command: CommandSpec, name: str) -> str:
    """Read an agent CLI option from either AgentCLIOptions carrier."""
    options = getattr(command, "agent_cli", None)
    if options is None:
        return ""
    value = getattr(options, name, None)
    if isinstance(value, str):
        return value
    extra = getattr(options, "extra", None)
    if isinstance(extra, dict):
        value = extra.get(name, "")
        if isinstance(value, str):
            return value
    return ""


def _needs_version(command: CommandSpec) -> bool:
    approval = OPEN_CODE_APPROVAL_VERSION_ENV in (command.environment or {})
    effort = _option(command, "effort")
    argv = command.argv or []
    return (
        command.provider == AGENT_CLI_OPEN_CODE
        and len(argv) >= 2
        and argv[1] == "run"
        and (effort != "" or approval)
    )


def prepare_open_code_command(command: CommandSpec, version: Any) -> CommandSpec:
    """Adapt the V1 variant flag to the selected OpenCode binary version."""
    approval = OPEN_CODE_APPROVAL_VERSION_ENV in (command.environment or {})
    if not _needs_version(command):
        return command
    version_text = version() if callable(version) else str(version or "")
    major, _sep, _rest = version_text.partition(".")
    if not _DECIMAL_INT.match(major):
        return command
    number = int(major, 10)
    if number < 2:
        return command
    out = copy.copy(command)
    out.argv = open_code_v2_variant_argv(command)
    if approval:
        argv_list = list(out.argv)
        argv_list.insert(2, "--standalone")
        out.argv = argv_list
        out.environment = merge_environment_maps(
            out.environment, {OPEN_CODE_APPROVAL_VERSION_ENV: "2"}
        )
    return out


def open_code_v2_variant_argv(command: CommandSpec) -> list[str]:
    argv = command.argv or []
    model_flag = len(OPEN_CODE_RUN_ARGS) + 1
    effort = _option(command, "effort")
    model = _option(command, "model")
    if (
        effort == ""
        or model == ""
        or len(argv) < model_flag + 4
        or argv[1:model_flag] != OPEN_CODE_RUN_ARGS
        or argv[model_flag] != "-m"
        or argv[model_flag + 1] != "agentflow/" + model
    ):
        return argv
    variant = model_flag + 2
    if argv[variant] == "-s":
        variant += 2
    if len(argv) <= variant + 1 or argv[variant] != "--variant" or argv[variant + 1] != effort:
        return argv
    out = list(argv)
    out[model_flag + 1] += "#" + effort
    del out[variant : variant + 2]
    return out


async def prepare_host_open_code_command(ctx: Any, workspace: str, command: CommandSpec) -> CommandSpec:
    """Handle the runner's direct host execution path."""
    return await prepare_native_open_code_command(ctx, None, workspace, command, None)


async def _native_open_code_version(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: CommandSpec,
    profile: dict[str, str] | None,
) -> str:
    binary = command.argv[0]
    if not os.path.isabs(binary):
        if os.sep in binary:
            directory = command.working_dir or workspace
            binary = os.path.join(directory, binary)
        elif sandbox is None:
            path = shutil.which(binary)
            if path is None:
                return ""
            binary = path
    if os.path.isabs(binary):
        version, _source = cli_installation_version(AGENT_CLI_OPEN_CODE, binary)
        if version != "":
            return version
    probe = CommandSpec(
        provider=AGENT_CLI_OPEN_CODE,
        argv=[binary],
        managed_cli_install=command.managed_cli_install,
    )
    env = command.environment or {}
    if "PATH" in env:
        probe.environment = {"PATH": env["PATH"]}
    elif profile and "PATH" in profile:
        probe.environment = {"PATH": profile["PATH"]}
    return await probe_host_cli_version(ctx, sandbox, probe)


async def prepare_native_open_code_command(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: CommandSpec,
    profile: dict[str, str] | None,
) -> CommandSpec:
    if not _needs_version(command):
        return command
    version = await _native_open_code_version(ctx, sandbox, workspace, command, profile)
    return prepare_open_code_command(command, lambda: version)


def _docker_process_argv(probe: CommandSpec) -> list[str]:
    try:
        from .sandbox_docker import docker_process_argv

        return docker_process_argv(probe)
    except Exception:
        if probe.working_dir == "":
            return [
                "sh",
                "-lc",
                (
                    'PATH=$PATH:/opt/hhcortex/conversation-cli/bin'
                    ':/opt/hhcortex/conversation-cli/.local/bin\n'
                    'export PATH\nexec "$0" "$@"'
                ),
                *probe.argv,
            ]
        return [
            "sh",
            "-lc",
            'cd "$1" && shift && exec "$@"',
            "conversation",
            probe.working_dir,
            *probe.argv,
        ]


async def open_code_version(
    sandbox: Any, ctx: Any, command: CommandSpec, cli_path: str
) -> str:
    """Resolve OpenCode's version in the same container and working directory."""
    del ctx
    args = ["exec"]
    env = command.environment or {}
    profile_env = getattr(getattr(sandbox, "profile", None), "environment", None) or {}
    for key in ("PATH", "HOME", "AGENTFLOW_WORKSPACE_GIT_BINS"):
        if key in env:
            args.extend(["-e", key + "=" + env[key]])
        elif key in profile_env:
            args.extend(["-e", key + "=" + profile_env[key]])
    if cli_path != "":
        args.extend(["-e", "AGENTFLOW_RUNTIME_CLI_PATH=" + cli_path])
    method = getattr(sandbox, "toolchain_exec_env", None)
    exec_env = None
    if callable(method):
        try:
            exec_env = method()
        except Exception:
            exec_env = None
    if exec_env is None:
        exec_env = toolchain_exec_env(sandbox)
    if exec_env:
        args.extend(exec_env)
    args.append(sandbox.name)
    probe = CommandSpec(
        argv=["sh", "-c", DOCKER_OPEN_CODE_VERSION, "hhcortex-opencode-version", command.argv[0]],
        working_dir=command.working_dir,
    )
    args.extend(_docker_process_argv(probe))
    from .container_command import resolve_container_argv

    try:
        proc = await asyncio.create_subprocess_exec(
            *resolve_container_argv(["docker", *args]),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError:
        return ""
    try:
        raw, _ = await asyncio.wait_for(
            proc.communicate(), timeout=CLI_VERSION_TIMEOUT
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return ""
    if proc.returncode != 0:
        return ""
    return cli_version_from_output(AGENT_CLI_OPEN_CODE, raw.decode("utf-8", errors="replace"))


DOCKER_OPEN_CODE_VERSION = """set -eu
binary=$(command -v "$1")
case "$binary" in
  /*) ;;
  *) binary="$PWD/$binary" ;;
esac
probe_home=$(mktemp -d /tmp/hhcortex-opencode-version.XXXXXXXX)
trap 'rm -rf -- "$probe_home"' EXIT
cd "$probe_home"
ulimit -f 16
if command -v timeout >/dev/null 2>&1; then
  set -- timeout -k 1 4 "$binary" --version
else
  set -- "$binary" --version
fi
env -i "PATH=$PATH" "HOME=$probe_home" "TMPDIR=$probe_home" "$@" </dev/null >"$probe_home/output" 2>&1
cat "$probe_home/output"
"""


__all__ = [
    "DOCKER_OPEN_CODE_VERSION",
    "OPEN_CODE_APPROVAL_VERSION_ENV",
    "OPEN_CODE_RUN_ARGS",
    "open_code_v2_variant_argv",
    "open_code_version",
    "prepare_host_open_code_command",
    "prepare_native_open_code_command",
    "prepare_open_code_command",
]