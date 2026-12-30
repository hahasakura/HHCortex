"""CLI version probing helpers."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from typing import Any

from .agent_cli import agent_cli_binary, is_agent_cli
from .claude_install import run_combined
from .cli_ondemand import on_demand_cli_catalog, on_demand_cli_label
from .conversation_docker_process import DOCKER_CONVERSATION_PROCESS_SUPERVISOR
from .toolchain import TOOLCHAIN_PATH_SETUP

CLI_VERSION_EVENT = "cli.version"

CLI_VERSION_OUTPUT_LIMIT = 8 << 10
CLI_VERSION_TIMEOUT = 5.0
_CLI_VERSION_NUMBER = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?"

CLI_VERSION_VALUE = re.compile(r"\A" + _CLI_VERSION_NUMBER + r"\Z")
CLI_VERSION_LINE = re.compile(
    r"(?i)\A(?:([a-z][a-z0-9 -]*?)[ /:]+)?(v?"
    + _CLI_VERSION_NUMBER
    + r")(?:[\t\n\f\r ]+\([^()]+\))?\Z"
)


def normalize_cli_version(value: str) -> str:
    """Accept only a version number, without its display prefix."""
    value = value.strip()
    value = value.removeprefix("v")
    if len(value) <= 80 and CLI_VERSION_VALUE.match(value):
        return value
    return ""


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return False
    return False


def _unwrap_sandbox(sandbox: Any) -> Any:
    try:
        from .sandbox_docker_orphans import unwrap_sandbox

        return unwrap_sandbox(sandbox)
    except Exception:
        unwrap = getattr(sandbox, "unwrap", None)
        if callable(unwrap):
            try:
                return unwrap()
            except Exception:
                return sandbox
        return sandbox


def _class_name(value: Any) -> str:
    if value is None:
        return ""
    return value.__class__.__name__.lower()


def _is_docker_sandbox(sandbox: Any) -> bool:
    return _class_name(sandbox) in ("dockersandbox", "docker_sandbox")


def _is_process_sandbox(sandbox: Any) -> bool:
    return _class_name(sandbox) in ("processsandbox", "process_sandbox", "localsandbox", "local_sandbox")


def observe_cli_version(
    ctx: Any,
    sandbox: Any,
    provider: str,
    binary: str,
    report: Callable[[str, str], None],
) -> Callable[[], None]:
    """Report installation metadata immediately, else probe while running."""

    def noop() -> None:
        return None

    if not os.path.isabs(binary) or _ctx_cancelled(ctx):
        return noop
    if provider not in on_demand_cli_catalog() and not is_agent_cli(provider):
        return noop
    sandbox = _unwrap_sandbox(sandbox)
    if not _is_docker_sandbox(sandbox):
        version, source = cli_installation_version(provider, binary)
        if version != "":
            report(version, source)
            return noop
    if _is_process_sandbox(sandbox):
        with contextlib.suppress(Exception):
            sandbox = copy.copy(sandbox)

    async def probe() -> None:
        version = ""
        if _is_docker_sandbox(sandbox):
            version = await probe_docker_cli_version(ctx, sandbox, provider, binary)
        elif _is_process_sandbox(sandbox) or sandbox is None:
            native = sandbox if _is_process_sandbox(sandbox) else None
            from .core import CommandSpec

            version = await probe_host_cli_version(
                ctx, native, CommandSpec(provider=provider, argv=[binary])
            )
        if version != "" and not _ctx_cancelled(ctx):
            report(version, "version_probe")

    task = asyncio.create_task(probe())

    def cancel() -> None:
        task.cancel()

    return cancel


def _eval_symlinks(path: str) -> str:
    if not os.path.lexists(path):
        raise FileNotFoundError(path)
    resolved = os.path.realpath(path)
    if not os.path.exists(resolved):
        raise FileNotFoundError(path)
    return resolved


def cli_installation_version(provider: str, binary: str) -> tuple[str, str]:
    root = os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT", "").strip()
    if root != "":
        try:
            from ..managedcli import manifest as managedcli_manifest

            inventory = managedcli_manifest.ReadInventory(root)
        except Exception:
            inventory = {}
        install = inventory.get(provider) if hasattr(inventory, "get") else None
        if install is not None and getattr(install, "binary", "") == binary:
            version = normalize_cli_version(getattr(install, "version", ""))
            if version != "":
                return version, "managed_inventory"
    spec = on_demand_cli_catalog().get(provider)
    pkg_name = spec.package if spec is not None else ""
    if pkg_name == "":
        return "", ""
    pin = pkg_name.rfind("@")
    if pin > 0:
        pkg_name = pkg_name[:pin]
    try:
        resolved = _eval_symlinks(binary)
    except OSError:
        return "", ""
    directory = os.path.dirname(resolved)
    for _depth in range(5):
        path = os.path.join(directory, "package.json")
        try:
            info = os.stat(path)
        except OSError:
            directory = os.path.dirname(directory)
            continue
        import stat as stat_module

        if not stat_module.S_ISREG(info.st_mode) or info.st_size > 64 << 10:
            directory = os.path.dirname(directory)
            continue
        name = ""
        version_text = ""
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
            import json

            pkg = json.loads(raw.decode("utf-8"))
            if isinstance(pkg, dict):
                raw_name = pkg.get("name", pkg.get("Name"))
                raw_version = pkg.get("version", pkg.get("Version"))
                if isinstance(raw_name, str):
                    name = raw_name
                if isinstance(raw_version, str):
                    version_text = raw_version
                elif raw_version is not None:
                    name = ""
        except (OSError, ValueError, UnicodeDecodeError):
            name = ""
        if name == pkg_name:
            version = normalize_cli_version(version_text)
            if version != "":
                return version, "package_metadata"
        directory = os.path.dirname(directory)
    return "", ""


def _conversation_binary(provider: str) -> str:
    if provider == "codebuddy":
        return "codebuddy"
    if provider == "codex":
        return "codex"
    if provider == "claude-code":
        return "claude"
    return agent_cli_binary(provider)


def cli_version_from_output(provider: str, output: str) -> str:
    binary = _conversation_binary(provider)
    label = on_demand_cli_label(provider).lower()
    for line in output.split("\n"):
        match = CLI_VERSION_LINE.match(line.strip())
        if match is None:
            continue
        prefix = (match.group(1) or "").lower()
        prefix = prefix.removesuffix(" version")
        if prefix in ("", "version", provider, binary, binary + "-cli", label, label + " cli"):
            return normalize_cli_version(match.group(2))
    return ""


async def run_cli_version_probe(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: float | None = None,
) -> str:
    """Run a version probe, rejecting output larger than 8 KiB or non-zero exits."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd or None,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError:
        return ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return ""
    if len(out) > CLI_VERSION_OUTPUT_LIMIT:
        return ""
    if proc.returncode != 0:
        return ""
    return out.decode("utf-8", errors="replace")


async def probe_host_cli_version(ctx: Any, sandbox: Any, command: Any) -> str:
    del ctx
    try:
        home = tempfile.mkdtemp(prefix="hhcortex-cli-version-")
    except OSError:
        return ""
    try:
        argv = list(command.argv)
        if len(argv) == 0:
            return ""
        argv = [argv[0], "--version"]
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": home,
            "TMPDIR": home,
        }
        del sandbox
        output = await run_cli_version_probe(argv, env=env, cwd=home, timeout=CLI_VERSION_TIMEOUT)
        return cli_version_from_output(command.provider, output)
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def probe_docker_cli_version(ctx: Any, sandbox: Any, provider: str, binary: str) -> str:
    """Probe the CLI version inside a Docker sandbox using exec scripts."""
    try:
        out, err = await run_combined(
            ["docker", "inspect", "--type", "container", "--format", "{{.Id}}", sandbox.name],
            timeout=CLI_VERSION_TIMEOUT + 2.0,
        )
    except OSError:
        return ""
    if err is not None or _ctx_cancelled(ctx):
        return ""
    container_id = out.decode("utf-8", errors="replace").strip()
    try:
        bytes.fromhex(container_id)
    except ValueError:
        return ""
    if len(container_id) != 64:
        return ""
    args = ["docker", "exec", "--workdir", "/tmp"]
    try:
        from .container_command import resolve_container_argv

        args = resolve_container_argv(args)
    except Exception:
        pass
    profile_env = getattr(getattr(sandbox, "profile", None), "environment", None) or {}
    if "PATH" in profile_env:
        args.extend(["-e", "PATH=" + profile_env["PATH"]])
    exec_env = None
    method = getattr(sandbox, "toolchain_exec_env", None)
    if callable(method):
        try:
            exec_env = method()
        except Exception:
            exec_env = None
    if exec_env is None:
        from .toolchain import toolchain_exec_env

        exec_env = toolchain_exec_env(sandbox)
    if exec_env:
        args.extend(exec_env)

    args.extend(
        [
            container_id,
            "sh",
            "-c",
            DOCKER_CLI_VERSION_LAUNCH,
            "hhcortex-cli-version",
            DOCKER_CONVERSATION_PROCESS_SUPERVISOR,
            DOCKER_CLI_VERSION_PROBE,
            binary,
            str(int(CLI_VERSION_TIMEOUT)),
            DOCKER_CLI_VERSION_COMMAND,
        ]
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError:
        return ""
    communicate = asyncio.create_task(proc.communicate())
    deadline = time.monotonic() + CLI_VERSION_TIMEOUT + 2.0
    try:
        while True:
            if _ctx_cancelled(ctx):
                with contextlib.suppress(OSError):
                    proc.kill()
                await proc.wait()
                return ""
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with contextlib.suppress(OSError):
                    proc.kill()
                await proc.wait()
                return ""
            done, _ = await asyncio.wait(
                {communicate}, timeout=min(0.05, remaining)
            )
            if communicate in done:
                raw, _stderr = communicate.result()
                break
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if len(raw) > CLI_VERSION_OUTPUT_LIMIT or proc.returncode != 0:
        return ""
    return cli_version_from_output(provider, raw.decode("utf-8", errors="replace"))


DOCKER_CLI_SHARED_PATH_SETUP = (
    "PATH=/opt/hhcortex/conversation-cli/bin:/opt/hhcortex/conversation-cli/.local/bin:$PATH\n"
    "export PATH\n"
)

DOCKER_CLI_VERSION_LAUNCH = (
    TOOLCHAIN_PATH_SETUP
    + DOCKER_CLI_SHARED_PATH_SETUP
    + """set -eu
dir=$(mktemp -d /tmp/hhcortex-cli-version.XXXXXXXX)
trap 'rm -rf -- "$dir"' EXIT
cd "$dir"
python3 -I -c "$1" "$dir/probe.pid" python3 -I -c "$2" "$3" "$4" "$5"
"""
)

DOCKER_CLI_VERSION_COMMAND = (
    TOOLCHAIN_PATH_SETUP
    + DOCKER_CLI_SHARED_PATH_SETUP
    + """exec env -i "PATH=$PATH" "HOME=$2" "TMPDIR=$2" "$1" --version > "$3" 2>&1
"""
)

DOCKER_CLI_VERSION_PROBE = """import os,resource,subprocess,sys,tempfile
home=os.getcwd()
env={"PATH": os.environ["PATH"], "HOME": home, "TMPDIR": home}
if "AGENTFLOW_TOOLCHAIN" in os.environ:
    env["AGENTFLOW_TOOLCHAIN"]=os.environ["AGENTFLOW_TOOLCHAIN"]
with tempfile.TemporaryFile(dir=home) as output:
    resource.setrlimit(resource.RLIMIT_FSIZE, (8192, 8192))
    try:
        output_path="/proc/self/fd/"+str(output.fileno())
        result=subprocess.run(["sh", "-lc", sys.argv[3], "hhcortex-cli-version", sys.argv[1], home, output_path],
                              env=env, pass_fds=(output.fileno(),), timeout=int(sys.argv[2]),
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        sys.exit(1)
    if result.returncode == 0:
        output.seek(0)
        sys.stdout.buffer.write(output.read())
"""


__all__ = [
    "CLI_VERSION_EVENT",
    "CLI_VERSION_OUTPUT_LIMIT",
    "CLI_VERSION_TIMEOUT",
    "DOCKER_CLI_VERSION_COMMAND",
    "DOCKER_CLI_VERSION_LAUNCH",
    "DOCKER_CLI_VERSION_PROBE",
    "cli_installation_version",
    "cli_version_from_output",
    "normalize_cli_version",
    "observe_cli_version",
    "probe_docker_cli_version",
    "probe_host_cli_version",
    "run_cli_version_probe",
]