"""Provider metadata, allowlists and version validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

NPM_REGISTRY = "https://registry.npmjs.org"
OBSERVATION_WINDOW = timedelta(hours=24)
MAINTENANCE_TIMEOUT = timedelta(minutes=30)
COMMAND_TIMEOUT = timedelta(minutes=10)
PROVIDER_ALLOWLIST_ENV = "AGENTFLOW_MANAGED_CLIS"


@dataclass(frozen=True)
class ProviderSpec:
    package: str = ""
    binary: str = ""
    help: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    relax_engines: bool = False


PROVIDER_SPECS: dict[str, ProviderSpec] = {
    "agy": ProviderSpec(
        binary="agy",
        help=["--help"],
        flags=["--output-format", "--model", "--settings", "--conversation", "--disable-slash-commands"],
    ),
    "cursor": ProviderSpec(
        binary="cursor-agent",
        help=["--help"],
        flags=["--output-format", "--stream-partial-output", "--model", "--resume"],
    ),
    "dsh": ProviderSpec(
        package="@deepseek-ai/dsh",
        binary="dsh",
        help=["--profile", "headless", "--help"],
        flags=["--json", "--permission-mode", "--approval-policy", "--session-id"],
        relax_engines=True,
    ),
    "kimi": ProviderSpec(
        package="@moonshot-ai/kimi-code",
        binary="kimi",
        help=["--help"],
        flags=["--output-format", "--agent-file", "--session"],
    ),
    "opencode": ProviderSpec(
        package="opencode-ai",
        binary="opencode",
        help=["run", "--help"],
        flags=["--format", "--thinking", "--model", "--session"],
    ),
    "pi": ProviderSpec(
        package="@earendil-works/pi-coding-agent",
        binary="pi",
        help=["--help"],
        flags=[
            "--mode",
            "--session-id",
            "--model",
            "--tools",
            "--exclude-tools",
            "--append-system-prompt",
        ],
    ),
    "codex": ProviderSpec(
        package="@openai/codex",
        binary="codex",
        help=["exec", "--help"],
        flags=["--json", "--sandbox", "--skip-git-repo-check", "--model"],
    ),
    "codebuddy": ProviderSpec(
        package="@tencent-ai/codebuddy-code",
        binary="codebuddy",
        help=["--help"],
        flags=[
            "--print",
            "--output-format",
            "--permission-mode",
            "--setting-sources",
            "--system-prompt-file",
            "--mcp-config",
            "--strict-mcp-config",
            "--settings",
            "--resume",
            "--plugin-dir",
        ],
    ),
    "claude-code": ProviderSpec(
        package="@anthropic-ai/claude-code",
        binary="claude",
        help=["--help"],
        flags=[
            "--print",
            "--output-format",
            "--verbose",
            "--permission-mode",
            "--setting-sources",
            "--system-prompt-file",
            "--mcp-config",
            "--settings",
            "--resume",
            "--plugin-dir",
        ],
    ),
}

providerSpecs = PROVIDER_SPECS
provider_names_list = sorted(PROVIDER_SPECS)

RELEASE_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
CURSOR_BUILD = re.compile(r"^[0-9]{4}\.[0-9]{2}\.[0-9]{2}-[a-f0-9]{7,40}$")
RELEASE_CANDIDATE_NUMBER = re.compile(r"^(0|[1-9][0-9]*)$")


def provider_names() -> list[str]:
    return sorted(PROVIDER_SPECS)


def enabled_providers() -> list[str]:
    """Return the deployment's update allowlist, ignoring empty entries."""

    selected: set[str] = set()
    for item in os.environ.get(PROVIDER_ALLOWLIST_ENV, "").split(","):
        name = item.strip()
        if name == "":
            continue
        if not supports(name):
            raise ValueError(f'{PROVIDER_ALLOWLIST_ENV} contains unsupported CLI "{name}"')
        selected.add(name)
    if not selected:
        if os.environ.get("AGENTFLOW_SKIP_CODEBUDDY_INSTALL") == "1":
            return ["claude-code", "codex"]
        return ["claude-code", "codebuddy", "codex"]
    return sorted(selected)


def auto_update_environment(provider: str) -> dict[str, str] | None:
    if provider in ("claude-code", "codebuddy"):
        return {"DISABLE_AUTOUPDATER": "1", "DISABLE_UPDATES": "1"}
    if provider == "opencode":
        return {"OPENCODE_DISABLE_AUTOUPDATE": "1"}
    if provider == "kimi":
        return {"KIMI_CODE_NO_AUTO_UPDATE": "1"}
    return None


def _valid_date(text: str) -> bool:
    try:
        datetime.strptime(text, "%Y.%m.%d")
    except ValueError:
        return False
    return True


def valid_provider_version(provider: str, version: str) -> bool:
    if provider == "cursor":
        if not CURSOR_BUILD.match(version):
            return False
        return _valid_date(version[:10])
    if provider == "dsh" and "-rc." in version:
        core, candidate = version.split("-rc.", 1)
        return bool(RELEASE_VERSION.match(core)) and bool(RELEASE_CANDIDATE_NUMBER.match(candidate))
    return bool(RELEASE_VERSION.match(version))


def supports(provider: str) -> bool:
    return provider in PROVIDER_SPECS


EnabledProviders = enabled_providers
AutoUpdateEnvironment = auto_update_environment
Supports = supports
validProviderVersion = valid_provider_version

__all__ = [
    "COMMAND_TIMEOUT",
    "MAINTENANCE_TIMEOUT",
    "NPM_REGISTRY",
    "OBSERVATION_WINDOW",
    "PROVIDER_ALLOWLIST_ENV",
    "PROVIDER_SPECS",
    "AutoUpdateEnvironment",
    "EnabledProviders",
    "ProviderSpec",
    "Supports",
    "auto_update_environment",
    "enabled_providers",
    "providerSpecs",
    "provider_names",
    "supports",
    "validProviderVersion",
    "valid_provider_version",
]