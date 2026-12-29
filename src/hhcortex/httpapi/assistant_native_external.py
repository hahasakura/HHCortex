"""Native external write detection."""

from __future__ import annotations

import json
import re
from typing import Any

NATIVE_EXTERNAL_WRITES: list[tuple[str, re.Pattern[str]]] = [
    ("git push", re.compile(r"\bgit(\s+(-C|-c)\s+\S+|\s+--?[\w-]+(=\S+)?)*\s+push\b")),
    (
        "GitHub CLI 写操作",
        re.compile(
            r"\bgh\s+(pr|issue|release|repo|gist|label|secret|variable|workflow|run|project|ruleset|cache)"
            r"\s+(create|merge|close|reopen|comment|edit|review|delete|ready|lock|unlock|transfer|pin|unpin|"
            r"develop|rename|archive|unarchive|fork|set|upload|enable|disable|cancel|rerun|sync|item-add|"
            r"item-edit|item-delete)\b"
        ),
    ),
    (
        "GitHub API 写请求",
        re.compile(
            r"\bgh\s+api\b[^;&|\n]*(\s-X\s*|\s--method[\s=]+)['\"]?(POST|PUT|PATCH|DELETE)\b"
            r"|\bgh\s+api\b[^;&|\n]*\s(-f|-F|--field|--raw-field|--input)\b"
        ),
    ),
    (
        "GitLab CLI 写操作",
        re.compile(
            r"\bglab\s+(mr|issue|release|repo|label|variable|ci|schedule|snippet|milestone|incident|deploy-key|"
            r"ssh-key|gpg-key|cluster|stack)\s+(create|merge|close|reopen|note|update|approve|revoke|delete|"
            r"rebase|subscribe|unsubscribe|set|retry|run|cancel|trigger|play|fork|archive|transfer|upload|add|"
            r"remove|save|sync|amend|push|reorder|move)\b"
        ),
    ),
    (
        "GitLab API 写请求",
        re.compile(
            r"\bglab\s+api\b[^;&|\n]*(\s-X\s*|\s--method[\s=]+)['\"]?(POST|PUT|PATCH|DELETE)\b"
            r"|\bglab\s+api\b[^;&|\n]*\s(-f|-F|--field|--raw-field|--input)\b"
        ),
    ),
    (
        "Gitea CLI 写操作",
        re.compile(
            r"\btea\s+(pulls?|pr|issues?|i|releases?|r|labels?|milestones?|ms|repos?|webhooks?|org|organizations?)"
            r"\s+(create|c|merge|m|close|reopen|edit|e|delete|rm|approve|reject|review|fork|migrate)\b"
            r"|\btea\s+(comment|c)\s"
        ),
    ),
    (
        "HTTP 写请求",
        re.compile(
            r"\bcurl\b[^;&|\n]*(\s-X\s*|\s--request[\s=]+)['\"]?(POST|PUT|PATCH|DELETE)\b"
            r"|\bcurl\b[^;&|\n]*\s(-d|--data[a-z-]*|-F|--form[a-z-]*|-T|--upload-file|--json)\b"
            r"|\bwget\b[^;&|\n]*\s--(post-data|post-file|method|body-data|body-file)\b"
        ),
    ),
    (
        "发布软件包",
        re.compile(r"\b(npm|pnpm|yarn|bun|poetry|cargo)\s+publish\b|\btwine\s+upload\b|\bgem\s+push\b"),
    ),
    (
        "推送镜像",
        re.compile(r"\b(docker|podman|buildah)\s+push\b|\bbuildx\s+build\b[^;&|\n]*\s--push\b"),
    ),
    (
        "集群或基础设施变更",
        re.compile(
            r"\bkubectl\s+(apply|create|delete|patch|replace|scale|rollout|set|edit|annotate|label|drain|cordon)\b"
            r"|\bhelm\s+(install|upgrade|uninstall|rollback|push)\b|\bterraform\s+(apply|destroy|import)\b"
        ),
    ),
]

_COMMAND_KEYS = {"command", "cmd", "commands", "argv", "args", "script", "commandline", "command_line"}


def native_command_texts(value: Any, command: bool = False) -> list[str]:
    if isinstance(value, str):
        return [value] if command else []
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            parts.extend(native_command_texts(item, command))
        if command:
            return [" ".join(parts)]
        return parts
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            if str(key).lower() in _COMMAND_KEYS:
                out.extend(native_command_texts(item, True))
            else:
                out.extend(native_command_texts(item, command))
        return out
    return []


def native_external_write(input_data: Any) -> tuple[str, bool]:
    try:
        if isinstance(input_data, (bytes, bytearray)):
            input_data = input_data.decode("utf-8", "replace")
        value = json.loads(input_data) if isinstance(input_data, str) else input_data
    except Exception:
        return "", False
    text = "\n".join(native_command_texts(value, False))
    if text == "":
        return "", False
    for label, pattern in NATIVE_EXTERNAL_WRITES:
        if pattern.search(text):
            return label, True
    return "", False


class AssistantNativeExternalMixin:
    """Native external write helper mixin."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "NATIVE_EXTERNAL_WRITES",
    "AssistantNativeExternalMixin",
    "native_command_texts",
    "native_external_write",
    "register_routes",
]