"""Live configuration helpers for CLI tools."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

LIVE_CLI_ORDER = [
    "codebuddy",
    "codex",
    "claude-code",
    "opencode",
    "cursor",
    "agy",
    "kimi",
    "pi",
    "dsh",
    "zcode",
]


@dataclass
class LiveCLIConfig:
    key: str = ""
    base_url: str = ""
    protocol: str = ""
    model: str = ""
    environment: str = ""

    @classmethod
    def from_wire(cls, data: Any) -> LiveCLIConfig:
        if not isinstance(data, dict):
            raise ValueError("CLI live config entry must be a JSON object")
        return cls(
            key=str(data.get("key") or ""),
            base_url=str(data.get("baseUrl") or ""),
            protocol=str(data.get("protocol") or ""),
            model=str(data.get("model") or ""),
            environment=str(data.get("environment") or ""),
        )


def live_executor_args(kind: str) -> list[str] | None:
    if kind == "codebuddy":
        return [
            "-p",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "-y",
            "--setting-sources",
            "none",
        ]
    if kind == "codex":
        return ["exec", "--json", "--sandbox", "workspace-write", "--skip-git-repo-check"]
    if kind == "claude-code":
        return ["-p", "--output-format", "stream-json", "--permission-mode", "dontAsk"]
    return None


def live_timeout() -> float:
    """Seconds from CLI_LIVE_TIMEOUT, defaulting to 90 when unset or invalid."""
    raw = os.environ.get("CLI_LIVE_TIMEOUT", "").strip()
    try:
        seconds = int(raw)
    except ValueError:
        seconds = 0
    if seconds <= 0:
        seconds = 90
    return float(seconds)


def load_live_config() -> dict[str, LiveCLIConfig]:
    """Load CLI_LIVE_CONFIG; raises instead of calling testing.T.Fatal."""
    path = os.environ.get("CLI_LIVE_CONFIG", "")
    if path == "":
        raise RuntimeError("CLI_LIVE_CONFIG is required")
    with open(path, "r", encoding="utf-8") as handle:
        raw = handle.read()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("CLI_LIVE_CONFIG must contain a JSON object")
    return {str(name): LiveCLIConfig.from_wire(value) for name, value in parsed.items()}


def redact_live(text: str) -> str:
    for prefix in ("sk-", "crsr_", "ck_", "AQ."):
        while True:
            index = text.find(prefix)
            if index < 0:
                break
            end = index + len(prefix)
            while end < len(text) and end < index + len(prefix) + 80:
                char = text[end]
                if char in (' ', '\n', '\t', '"', "'", ',', '\\'):
                    break
                end += 1
            text = text[:index] + "[redacted]" + text[end:]
    return text


def clip_live(text: str) -> str:
    text = text.strip()
    if len(text.encode("utf-8")) > 700:
        encoded = text.encode("utf-8")[:700]
        end = len(encoded)
        while end > 0:
            try:
                clipped = encoded[:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                end -= 1
        else:
            clipped = ""
        return clipped + "…"
    return text