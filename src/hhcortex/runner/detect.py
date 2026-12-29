"""Local Agent CLI discovery and version probing."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import stat
import subprocess
from dataclasses import dataclass, field

from hhcortex.domain.constants import (
    RuntimeCapabilityManagedUpdate,
    RuntimeCapabilityNativeUpdate,
    RuntimeStatusDisabled,
    RuntimeStatusOnline,
)
from hhcortex.domain.models import RunnerRuntime

log = logging.getLogger(__name__)


@dataclass
class ProviderSpec:
    kind: str
    binary: str
    update: str = ""
    version_flags: list[str] = field(default_factory=list)


default_providers: list[ProviderSpec] = [
    ProviderSpec("claude-code", "claude", "update"),
    ProviderSpec("codex", "codex", "update"),
    ProviderSpec("codebuddy", "codebuddy", "update"),
    ProviderSpec("opencode", "opencode", "upgrade"),
    ProviderSpec("cursor", "cursor-agent", "update"),
    ProviderSpec("agy", "agy", "update"),
    ProviderSpec("kimi", "kimi"),
    ProviderSpec("pi", "pi"),
    ProviderSpec("dsh", "dsh"),
    ProviderSpec("zcode", "zcode", version_flags=["--output-format", "stream-json", "--mode", "yolo"]),
]

terminal_provider_kind = "terminal"
mock_provider_kind = "mock"


def goos() -> str:
    value = platform.system().lower()
    if value == "windows":
        return "windows"
    if value == "darwin":
        return "darwin"
    return value or "linux"


def goarch() -> str:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "x86": "386",
        "i386": "386",
        "i686": "386",
    }
    return mapping.get(machine, machine)


def _home_dir() -> str:
    try:
        return os.path.expanduser("~")
    except Exception:
        return ""


def extra_search_paths() -> list[str]:
    home = _home_dir()
    if not home.strip():
        return []
    paths = [
        os.path.join(home, ".local", "bin"),
        os.path.join(home, "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    nvm = os.path.join(home, ".nvm", "versions", "node")
    try:
        entries = sorted(os.listdir(nvm))
    except OSError:
        entries = []
    for name in entries:
        candidate = os.path.join(nvm, name)
        if os.path.isdir(candidate) and not os.path.islink(candidate):
            paths.append(os.path.join(candidate, "bin"))
    return paths


def _is_executable_file(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return bool(info.st_mode & 0o111)


def lookup_cli(binary: str) -> tuple[str, bool]:
    path = shutil.which(binary)
    if path and path.strip():
        return path, True
    for directory in extra_search_paths():
        candidate = os.path.join(directory, binary)
        if _is_executable_file(candidate):
            return candidate, True
    return "", False


def _inventory_binary_for(inventory, provider: str) -> tuple[str, bool]:
    if inventory is None:
        return "", False
    getter = getattr(inventory, "binary_for", None)
    if getter is None:
        getter = getattr(inventory, "BinaryFor", None)
    if getter is None:
        try:
            value = inventory.get(provider)
        except Exception:
            value = None
        if value is None:
            return "", False
        binary = getattr(value, "binary", "") or (value.get("binary", "") if isinstance(value, dict) else "")
        return binary, bool(binary)
    result = getter(provider)
    if isinstance(result, tuple) and len(result) == 2:
        return result[0], bool(result[1])
    if isinstance(result, str):
        return result, bool(result)
    return "", False


def detect_runtimes(ctx=None, extra_binaries: dict[str, str] | None = None, inventory=None) -> list[RunnerRuntime]:
    specs = runtime_provider_specs(extra_binaries or {})
    enabled_providers: list[str] = []
    if inventory is not None:
        try:
            from hhcortex.managedcli.providers import enabled_providers as _enabled_providers

            enabled_providers = list(_enabled_providers())
        except Exception as exc:
            log.info("managed CLI updates disabled: %s", exc)
    out = list(builtin_runtimes())
    for spec in specs:
        binary, managed = _inventory_binary_for(inventory, spec.kind)
        if not managed:
            binary = spec.binary
        explicit = (extra_binaries or {}).get(spec.kind, "").strip()
        if explicit:
            binary, managed = explicit, False
        path, ok = lookup_cli(binary)
        if not ok:
            continue
        env: dict[str, str] | None = None
        if managed:
            try:
                from hhcortex.managedcli.providers import auto_update_environment

                env = auto_update_environment(spec.kind)
            except Exception:
                env = None
        version = probe_version(ctx, path, spec.version_flags, env) if env is not None else probe_version(ctx, path, spec.version_flags)
        if version == "" and spec.version_flags:
            continue
        capabilities = ["non_interactive"]
        if managed and spec.kind in enabled_providers:
            capabilities.append(RuntimeCapabilityManagedUpdate)
        elif not managed and spec.update:
            capabilities.append(RuntimeCapabilityNativeUpdate)
        out.append(
            RunnerRuntime(
                provider=spec.kind,
                binary_path=path,
                version=version,
                capabilities=capabilities,
                status=RuntimeStatusOnline,
            )
        )
    return out


def runtime_provider_specs(extra_binaries: dict[str, str] | None = None) -> list[ProviderSpec]:
    extras = extra_binaries or {}
    specs: list[ProviderSpec] = []
    seen: set[str] = set()
    for spec in default_providers:
        specs.append(spec)
        seen.add(spec.kind)
    for kind in sorted(extras.keys()):
        if kind not in seen:
            specs.append(ProviderSpec(kind, extras[kind]))
            seen.add(kind)
    return specs


def builtin_runtimes() -> list[RunnerRuntime]:
    return [
        RunnerRuntime(
            provider=mock_provider_kind,
            binary_path="(builtin)",
            capabilities=["non_interactive"],
            status=RuntimeStatusOnline,
        ),
        RunnerRuntime(
            provider=terminal_provider_kind,
            binary_path="(builtin)",
            capabilities=["terminal"],
            status=RuntimeStatusOnline,
        ),
    ]


def _probe_env(environments: tuple[dict[str, str] | None, ...]) -> dict[str, str] | None:
    extra = environments[0] if environments and environments[0] else None
    if not extra:
        return None
    env = dict(os.environ)
    env.update(extra)
    return env


def probe_version(ctx, path: str, flags: list[str] | None, environments: dict[str, str] | None = None) -> str:
    argv = [path, *(flags or []), "--version"]
    env = _probe_env((environments,))
    try:
        completed = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    try:
        text = completed.stdout.decode("utf-8", errors="replace")
    except Exception:
        return ""
    line = text.strip()
    idx = line.find("\n")
    if idx >= 0:
        line = line[:idx].strip()
    return line[:128]


def provider_binary_path(runtimes: list[RunnerRuntime], provider: str) -> tuple[str, bool]:
    wanted = provider.casefold()
    for runtime in runtimes:
        if runtime.provider.casefold() == wanted and runtime.status != RuntimeStatusDisabled:
            return runtime.binary_path, True
    return "", False


def provider_argv(provider: str, binary: str, prompt: str, extra_args: list[str] | None) -> list[str]:
    args = list(extra_args or [])
    name = provider.strip()
    if name == "claude-code":
        return [binary, *args, "-p", "--output-format", "text", prompt]
    if name == "codex":
        return [binary, *args, "exec", "--skip-git-repo-check", prompt]
    if name == "codebuddy":
        return [
            binary,
            *args,
            "-y",
            "--permission-mode",
            "bypassPermissions",
            "--setting-sources",
            "user",
            "--",
            prompt,
        ]
    raise ValueError(f'provider "{provider}" is not supported by this runner ({goos()}/{goarch()})')


def detect_runtimes_public(ctx=None, extra_binaries: dict[str, str] | None = None) -> list[RunnerRuntime]:
    return detect_runtimes(ctx, extra_binaries, None)


__all__ = [
    "ProviderSpec",
    "builtin_runtimes",
    "default_providers",
    "detect_runtimes",
    "extra_search_paths",
    "lookup_cli",
    "mock_provider_kind",
    "probe_version",
    "provider_argv",
    "provider_binary_path",
    "runtime_provider_specs",
    "terminal_provider_kind",
]