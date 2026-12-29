"""npm-based provider preparation, installation, lockfile checks and validation."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat as stat_module
import tempfile
from typing import Any

from .command import invoke_runner
from .errors import CommandCancelled, CommandError, ManagedCLIError
from .jsonutil import ensure_utc, retry_windows_sharing
from .manifest import prepare_directory, validate_inventory, within
from .models import Installation, Release
from .npm_config import empty_npm_config
from .providers import COMMAND_TIMEOUT, NPM_REGISTRY, PROVIDER_SPECS, ProviderSpec

RELEASE_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
OUTPUT_VERSION = re.compile(
    r"(?:^|[^0-9.])([0-9]+\.[0-9]+\.[0-9]+(?:-(?:rc\.[0-9]+|[a-f0-9]{7,40}))?)(?:$|[^0-9.A-Za-z+-])"
)

outputVersion = OUTPUT_VERSION


def command_environment(manager: Any) -> list[str]:
    """Build the explicit credential-free allowlisted child environment."""

    env: list[str] = []
    for key in (
        "PATH",
        "LANG",
        "LC_ALL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
    ):
        if key == "PATH":
            continue
        if key in os.environ:
            env.append(key + "=" + os.environ[key])
    path = os.environ.get("PATH", "")
    if path == "":
        path = "/usr/local/bin:/usr/bin:/bin"
    if manager.node_binary != "":
        path = os.path.dirname(manager.node_binary) + os.pathsep + path
    home = os.path.join(manager.Root, "updater-home")
    env.extend(
        [
            "PATH=" + path,
            "HOME=" + home,
            "TMPDIR=" + os.path.join(manager.Root, "tmp"),
            "CODEX_HOME=" + os.path.join(home, ".codex"),
            "CLAUDE_CONFIG_DIR=" + os.path.join(home, ".claude"),
            "CODEBUDDY_CONFIG_DIR=" + os.path.join(home, ".codebuddy"),
            "DISABLE_AUTOUPDATER=1",
            "DISABLE_UPDATES=1",
            "OPENCODE_DISABLE_AUTOUPDATE=1",
            "KIMI_CODE_NO_AUTO_UPDATE=1",
            "CI=1",
            "NO_COLOR=1",
            "NPM_CONFIG_USERCONFIG=" + os.path.join(home, "npmrc-user"),
            "NPM_CONFIG_GLOBALCONFIG=" + os.path.join(home, "npmrc-global"),
            "NPM_CONFIG_CACHE=" + os.path.join(manager.Root, "npm-cache"),
        ]
    )
    return env


commandEnvironment = command_environment


def prepare_command_directories(manager: Any) -> None:
    for rel in ("updater-home", "tmp", "npm-cache", "providers"):
        prepare_directory(manager.Root, rel)
    for name in ("npmrc-user", "npmrc-global"):
        empty_npm_config(os.path.join(manager.Root, "updater-home", name))


prepareCommandDirectories = prepare_command_directories


async def command(manager: Any, name: str, args: list[str], dir: str) -> bytes:
    env = command_environment(manager)
    ctx = asyncio.current_task()
    try:
        async with asyncio.timeout(COMMAND_TIMEOUT.total_seconds()):
            return await invoke_runner(manager.RunCommand, ctx, name, args, dir, env)
    except TimeoutError as exc:
        raise CommandCancelled(
            "CLI command timeout/cancellation: context deadline exceeded",
            kind="deadline",
        ) from exc
    except asyncio.CancelledError as exc:
        raise CommandCancelled(
            "CLI command timeout/cancellation: context canceled",
            kind="canceled",
        ) from exc


def _is_executable(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat_module.S_ISREG(info.st_mode):
        return False
    if os.name == "nt":
        return True
    return (info.st_mode & 0o111) != 0


def _look_path(name: str) -> str | None:
    path_env = os.environ.get("PATH", "")
    for directory in path_env.split(os.pathsep):
        if directory == "":
            directory = os.curdir
        candidate = os.path.join(directory, name)
        if _is_executable(candidate):
            return candidate
        if os.name == "nt":
            pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
            for suffix in pathext.split(";"):
                if not suffix:
                    continue
                alt = candidate + suffix
                if _is_executable(alt):
                    return alt
    return None


async def prepare_tools(manager: Any) -> None:
    prepare_command_directories(manager)
    for name, attr in (("node", "node_binary"), ("npm", "npm_binary")):
        if getattr(manager, attr) == "":
            path = _look_path(name)
            if path is None:
                raise ManagedCLIError(f"managed CLI updater requires {name}: executable file not found in $PATH")
            setattr(manager, attr, os.path.abspath(path))
    out = await command(manager, manager.node_binary, ["--version"], manager.Root)
    version = out.decode("utf-8", errors="replace").strip()
    version = version.removeprefix("v")
    if not RELEASE_VERSION.match(version):
        raise ManagedCLIError("cannot identify Node.js version")
    major = int(version.split(".")[0])
    if major < 22:
        raise ManagedCLIError("managed CLI updater requires Node.js 22 or newer")


prepareTools = prepare_tools


def verify_package_lock(dir_path: str, package_name: str, candidate: Release) -> None:
    path = os.path.join(dir_path, "package-lock.json")
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ManagedCLIError("missing or invalid installed npm lockfile") from exc
    if not stat_module.S_ISREG(info.st_mode) or info.st_size > (16 << 20):
        raise ManagedCLIError("missing or invalid installed npm lockfile")
    with open(path, "rb") as handle:
        data = handle.read()
    try:
        lock = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ManagedCLIError(str(exc)) from exc
    packages = lock.get("packages") if isinstance(lock, dict) else None
    actual = packages.get("node_modules/" + package_name) if isinstance(packages, dict) else None
    if (
        not isinstance(actual, dict)
        or actual.get("version") != candidate.version
        or actual.get("integrity") != candidate.dist.integrity
    ):
        raise ManagedCLIError("installed npm package does not match the verified version/integrity")


verifyPackageLock = verify_package_lock


def _write_stage_package_json(path: str) -> None:
    with open(path, "wb") as handle:
        handle.write(b'{"private":true}\n')
    os.chmod(path, 0o600)


async def install_package(
    manager: Any,
    provider: str,
    spec: ProviderSpec,
    candidate: Release,
    stage: str,
) -> None:
    package_json = os.path.join(stage, "package.json")
    await asyncio.to_thread(_write_stage_package_json, package_json)
    engines = "--engine-strict=false" if spec.relax_engines else "--engine-strict"
    args = [
        "install",
        "--prefix",
        stage,
        "--registry",
        NPM_REGISTRY,
        "--no-audit",
        "--no-fund",
        engines,
        "--ignore-scripts",
        "--include=optional",
        "--save-exact",
        spec.package + "@" + candidate.version,
    ]
    try:
        await command(manager, manager.npm_binary, args, stage)
    except Exception as exc:
        raise ManagedCLIError(f"install {provider}: {exc}") from exc
    verify_package_lock(stage, spec.package, candidate)
    rebuild = [
        "rebuild",
        "--prefix",
        stage,
        "--registry",
        NPM_REGISTRY,
        "--no-audit",
        "--no-fund",
    ]
    try:
        await command(manager, manager.npm_binary, rebuild, stage)
    except Exception as exc:
        raise ManagedCLIError(f"build verified CLI dependencies: {exc}") from exc
    verify_package_lock(stage, spec.package, candidate)


installPackage = install_package


async def install(manager: Any, provider: str, candidate: Release) -> Installation:
    spec = PROVIDER_SPECS[provider]
    prepare_directory(manager.Root, os.path.join("providers", provider))
    base = os.path.join(manager.Root, "providers", provider)
    stage = tempfile.mkdtemp(prefix=".staging-", dir=base)
    try:
        if candidate.artifact is not None:
            from .vendor import install_vendor_artifact

            executable = spec.binary
            await install_vendor_artifact(manager, provider, candidate, stage)
        else:
            executable = os.path.join("node_modules", ".bin", spec.binary)
            await install_package(manager, provider, spec, candidate, stage)
        staged = Installation(version=candidate.version, binary=os.path.join(stage, executable))
        validate_inventory(manager.Root, {provider: staged})
        final = os.path.join(base, candidate.version + "-" + os.path.basename(stage)[len(".staging-") :])
        try:
            os.lstat(final)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ManagedCLIError("candidate installation target already exists or is inaccessible") from exc
        else:
            raise ManagedCLIError("candidate installation target already exists or is inaccessible")
        retry_windows_sharing(lambda: os.rename(stage, final))
        installed = Installation(
            version=candidate.version,
            binary=os.path.join(final, executable),
            integrity=candidate.identity(),
            installed_at=ensure_utc(manager.Now()),
        )
        if provider == "cursor":
            installed.published_at = candidate.published
        validate_inventory(manager.Root, {provider: installed})
        return installed
    finally:
        try:
            if (
                within(base, stage)
                and os.path.dirname(stage) == base
                and os.path.basename(stage).startswith(".staging-")
            ):
                info = os.lstat(stage)
                if stat_module.S_ISDIR(info.st_mode) and not stat_module.S_ISLNK(info.st_mode):
                    shutil.rmtree(stage, ignore_errors=True)
        except OSError:
            pass


async def validate_claude_hidden_file_argument(manager: Any, installed: Installation) -> None:
    tmp_root = os.path.join(manager.Root, "tmp")
    probe_dir = tempfile.mkdtemp(prefix="argument-probe-", dir=tmp_root)
    try:
        missing = os.path.join(probe_dir, "nonexistent-system-prompt.txt")
        try:
            os.lstat(missing)
        except FileNotFoundError:
            pass
        else:
            raise ManagedCLIError("hidden-argument probe path unexpectedly exists")
        unknown = "--agentflow-invalid-option-probe"
        negative_err: BaseException | None = None
        negative_out = b""
        try:
            negative_out = await command(manager, installed.binary, [unknown, missing, "--print"], manager.Root)
        except CommandCancelled:
            raise
        except BaseException as exc:
            negative_err = exc
            negative_out = getattr(exc, "output", b"") or b""
        if negative_err is None or (
            "unknown option '" + unknown + "'"
            not in negative_out.decode("utf-8", errors="replace").lower()
        ):
            raise ManagedCLIError(
                "cannot verify hidden --system-prompt-file: unknown-option control was not rejected"
            )
        positive_err: BaseException | None = None
        positive_out = b""
        try:
            positive_out = await command(
                manager,
                installed.binary,
                ["--system-prompt-file", missing, "--print"],
                manager.Root,
            )
        except CommandCancelled:
            raise
        except BaseException as exc:
            positive_err = exc
            positive_out = getattr(exc, "output", b"") or b""
        expected = "Error: System prompt file not found: " + missing
        if positive_err is None or positive_out.decode("utf-8", errors="replace").strip() != expected:
            raise ManagedCLIError(
                "candidate CLI did not confirm required hidden argument --system-prompt-file with the missing-file probe"
            )
    finally:
        try:
            os.rmdir(probe_dir)
        except OSError:
            pass


validateClaudeHiddenFileArgument = validate_claude_hidden_file_argument


async def validate(manager: Any, provider: str, installed: Installation) -> None:
    validate_inventory(manager.Root, {provider: installed})
    try:
        out = await command(manager, installed.binary, ["--version"], manager.Root)
    except Exception as exc:
        raise ManagedCLIError(f"version probe: {exc}") from exc
    text = out.decode("utf-8", errors="replace").strip()
    match = OUTPUT_VERSION.search(text)
    if match is None or match.group(1) != installed.version:
        raise ManagedCLIError("candidate executable reports an unexpected version")
    spec = PROVIDER_SPECS[provider]
    try:
        out = await command(manager, installed.binary, list(spec.help), manager.Root)
    except Exception as exc:
        raise ManagedCLIError(f"argument compatibility probe: {exc}") from exc
    help_text = out.decode("utf-8", errors="replace")
    for flag in spec.flags:
        pattern = re.compile(re.escape(flag) + r"(?:[\s,=<\[\]]|$)")
        if not pattern.search(help_text):
            if provider == "claude-code" and flag == "--system-prompt-file":
                await validate_claude_hidden_file_argument(manager, installed)
                continue
            raise ManagedCLIError(f"candidate CLI does not advertise required argument {flag}")


__all__ = [
    "OUTPUT_VERSION",
    "RELEASE_VERSION",
    "command",
    "commandEnvironment",
    "command_environment",
    "install",
    "installPackage",
    "install_package",
    "outputVersion",
    "prepareCommandDirectories",
    "prepareTools",
    "prepare_command_directories",
    "prepare_tools",
    "validate",
    "validateClaudeHiddenFileArgument",
    "validate_claude_hidden_file_argument",
    "verifyPackageLock",
    "verify_package_lock",
]

# Silence unused import warning for CommandError re-exported for tests.
_ = (CommandError, invoke_runner)