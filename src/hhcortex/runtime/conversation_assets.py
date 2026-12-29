"""Conversation asset paths and state validation."""

from __future__ import annotations

import os
import stat
from typing import Any

from hhcortex.gofmt import go_quote

CONVERSATION_PROMPT_INPUT_DIR = "prompt-input"
CONVERSATION_CURSOR_ROLE_PLUGIN = "home/.cursor/hhcortex-roles"
CONVERSATION_DEEPSEEK_ROLE_DIR = "home/.dsh/hhcortex-roles"
CONVERSATION_DEEPSEEK_ROLE_PATCH = CONVERSATION_DEEPSEEK_ROLE_DIR + "/patch.json"

AGENT_CLI_CURSOR = "cursor"
AGENT_CLI_OPENCODE = "opencode"
AGENT_CLI_ANTIGRAVITY = "agy"
AGENT_CLI_KIMI = "kimi"
AGENT_CLI_ZCODE = "zcode"

CONVERSATION_MANAGED_FILES = [
    "home/tmp",
    "home/.agents/agents",
    "home/.pi/agent/agents",
    "home/.config/opencode/opencode.json",
    "home/.cursor/mcp.json",
    "home/.cursor/cli-config.json",
    "home/.gemini/config/mcp_config.json",
    "home/.gemini/antigravity-cli/settings.json",
    "home/.kimi-code/mcp.json",
    "home/.pi/agent/mcp.json",
    "home/.pi/agent/models.json",
    "home/.dsh/agentflow-mcp.json",
    "home/.dsh/agentflow-model.json",
    "dsh-approval.mjs",
    "dsh-approval.json",
    "home/.zcode/v2",
    "home/.codex/auth.json",
    "home/.claude/.credentials.json",
]

CONVERSATION_SKILL_TREES = [
    "home/.codebuddy/skills",
    "home/.claude/skills",
    "home/.codex/skills",
    "home/.agents/skills",
    "home/.pi/agent/skills",
    "home/.gemini/config/skills",
]

AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES = {
    AGENT_CLI_CURSOR: CONVERSATION_CURSOR_ROLE_PLUGIN + "/agents",
    AGENT_CLI_OPENCODE: "home/.config/opencode/agents",
    AGENT_CLI_ANTIGRAVITY: "home/.gemini/config/agents",
    AGENT_CLI_KIMI: "home/.kimi-code/agents",
    AGENT_CLI_ZCODE: "home/.zcode/agents",
}

AGENT_CLI_CONVERSATION_ROLE_TREES = [
    CONVERSATION_CURSOR_ROLE_PLUGIN,
    CONVERSATION_DEEPSEEK_ROLE_DIR,
    AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES[AGENT_CLI_OPENCODE],
    AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES[AGENT_CLI_ANTIGRAVITY],
    AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES[AGENT_CLI_KIMI],
    AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES[AGENT_CLI_ZCODE],
]

CONVERSATION_ASSET_TREES = [
    "home/.codebuddy/agents",
    "home/.claude/agents",
    "home/.codex/agents",
    "attachments",
    CONVERSATION_PROMPT_INPUT_DIR,
    *CONVERSATION_SKILL_TREES,
    *AGENT_CLI_CONVERSATION_ROLE_TREES,
]

CONVERSATION_GUARD_FILES = [
    "home/.cursor/hooks.json",
    "home/.gemini/config/hooks.json",
    "home/.kimi-code/config.toml",
    "home/.config/opencode/opencode.json",
    "home/.config/opencode/plugins/hhcortex-approval.js",
    "home/.pi/agent/extensions/hhcortex-approval.ts",
    "home/.zcode/cli/config.json",
]

CONVERSATION_ASSET_FILES = [
    "current-mcp.json",
    "current-settings.json",
    "claude-mcp.json",
    "claude-settings.json",
    "mcp.json",
    "codex-native-guard.py",
    "kimi-agent.md",
    "home/.config/opencode/opencode.json",
    "home/.cursor/mcp.json",
    "home/.cursor/cli-config.json",
    "home/.gemini/config/mcp_config.json",
    "home/.kimi-code/mcp.json",
    "home/.pi/agent/mcp.json",
    "home/.dsh/agentflow-mcp.json",
    "home/.zcode/cli/config.json",
]


class ConversationStateError(Exception):
    """Preparation failure that hides the host path of the conversation."""

    def __init__(
        self,
        operation: str = "",
        path: str = "",
        cause: BaseException | None = None,
        *,
        message: str | None = None,
    ) -> None:
        if message is None and path == "" and cause is None and operation != "":
            message = operation
        if message is not None:
            message = str(message)
            super().__init__(message)
            self.message = message
            self.cause = None
            return
        reason: Any = cause
        if isinstance(cause, OSError) and cause.strerror:
            reason = cause.strerror
        elif cause is None:
            reason = ""
        message = f"{operation} {go_quote(path)} 失败（{reason}）"
        super().__init__(message)
        self.message = message
        self.cause = cause


def new_conversation_state_error(operation: str, path: str, cause: BaseException | None) -> ConversationStateError:
    return ConversationStateError(operation, path, cause)


def _conversation_skill_path(rel: str) -> bool:
    return any(rel == tree or rel.startswith(tree + "/") for tree in CONVERSATION_SKILL_TREES)


def _conversation_managed_path(rel: str) -> bool:
    if "/" not in rel:
        return True
    for paths in (CONVERSATION_ASSET_TREES, CONVERSATION_GUARD_FILES, CONVERSATION_MANAGED_FILES):
        for path in paths:
            if rel == path or path.startswith(rel + "/"):
                return True
    for tree in CONVERSATION_ASSET_TREES:
        if rel.startswith(tree + "/"):
            return True
    return False


def _scan_conversation_root(root: str, collect_skill_links: bool) -> list[str]:
    links: list[str] = []

    def rel_of(path: str) -> str:
        rel = os.path.relpath(path, root)
        return rel.replace(os.sep, "/") if os.sep != "/" else rel

    def visit(path: str) -> None:
        nonlocal links
        rel = rel_of(path)
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise new_conversation_state_error("检查会话路径", rel, exc) from exc
        if not _conversation_managed_path(rel):
            return
        if stat.S_ISLNK(info.st_mode):
            if collect_skill_links and _conversation_skill_path(rel):
                links.append(rel)
                return
            raise new_conversation_state_error("检查会话路径", rel, OSError("不支持符号链接"))
        if stat.S_ISDIR(info.st_mode):
            if os.path.abspath(path) == os.path.abspath(os.path.join(root, "ws")):
                return
            try:
                names = sorted(os.listdir(path))
            except OSError as exc:
                raise new_conversation_state_error("检查会话路径", rel, exc) from exc
            for name in names:
                visit(os.path.join(path, name))

    try:
        root_info = os.lstat(root)
    except FileNotFoundError:
        return links
    except OSError as exc:
        raise new_conversation_state_error("检查会话路径", ".", exc) from exc
    if stat.S_ISLNK(root_info.st_mode):
        raise new_conversation_state_error("检查会话路径", ".", OSError("不支持符号链接"))
    if not stat.S_ISDIR(root_info.st_mode):
        raise new_conversation_state_error("检查会话路径", ".", OSError("not a directory"))
    visit(root)
    return links


def validate_conversation_root(root: str) -> None:
    _scan_conversation_root(root, False)


def conversation_skill_links(root: str) -> list[str]:
    return _scan_conversation_root(root, True)


def remove_conversation_skill_links(root: str) -> list[str]:
    links = conversation_skill_links(root)
    if not links:
        return []
    try:
        os.stat(root)
    except OSError as exc:
        raise new_conversation_state_error("打开会话目录", ".", exc) from exc
    removed: list[str] = []
    for link in links:
        full = os.path.join(root, link.replace("/", os.sep))
        try:
            info = os.lstat(full)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise new_conversation_state_error("检查技能链接", link, exc) from exc
        if not stat.S_ISLNK(info.st_mode):
            continue
        try:
            os.unlink(full)
        except FileNotFoundError:
            continue
        except OSError as exc:
            err = new_conversation_state_error("移除技能链接", link, exc)
            err.removed = removed
            raise err from exc
        removed.append(link)
    return removed


def agent_cli_conversation_role_directory(kind: str) -> str:
    return AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES.get(kind, "")


def conversation_agent_cli_role_asset(rel: str) -> bool:
    return any(rel.startswith(directory + "/") for directory in AGENT_CLI_CONVERSATION_ROLE_TREES)


def conversation_asset_directory(rel: str) -> bool:
    if rel == ".":
        return True
    for directory in CONVERSATION_ASSET_TREES:
        if rel == directory or directory.startswith(rel + "/") or rel.startswith(directory + "/"):
            return True
    for path in CONVERSATION_ASSET_FILES:
        if path.startswith(rel + "/"):
            return True
    return False


def conversation_asset(rel: str) -> tuple[bool, bool]:
    for directory in CONVERSATION_ASSET_TREES:
        if rel.startswith(directory + "/"):
            return True, directory == CONVERSATION_PROMPT_INPUT_DIR
    for path in CONVERSATION_ASSET_FILES:
        if rel == path:
            return True, True
    if "/" not in rel and rel.endswith("-system.md"):
        return True, True
    return False, False


def conversation_prompt_input_asset(rel: str) -> bool:
    return rel.startswith(CONVERSATION_PROMPT_INPUT_DIR + "/")


def _rune_start(byte: int) -> bool:
    return (byte & 0xC0) != 0x80


def conversation_text_chunk_len(data: Any, limit: int, *paths: str) -> int:
    """Return a safe chunk length.

    For bytes, operates on raw UTF-8 bytes. For str, returns the character
    count whose UTF-8 prefix fits the same boundary.
    """
    is_text = isinstance(data, str)
    raw = data.encode("utf-8") if is_text else bytes(data)
    limit = max(1, int(limit))
    if len(raw) <= limit:
        return len(data) if is_text else len(raw)
    end = limit

    while end > max(1, limit - 3) and not _rune_start(raw[end]):
        end -= 1
    encoded_paths = [path.encode("utf-8") for path in paths]
    for path in encoded_paths:
        if len(path) > 1 and len(path) < end:
            start = end - len(path) + 1
            window_end = min(len(raw), end + len(path) - 1)
            index = raw.find(path, start, window_end)
            if index >= 0 and index < end:
                end = index
    if is_text:
        return len(raw[:end].decode("utf-8", errors="ignore"))
    return end


__all__ = [
    "AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES",
    "AGENT_CLI_CONVERSATION_ROLE_TREES",
    "CONVERSATION_ASSET_FILES",
    "CONVERSATION_ASSET_TREES",
    "CONVERSATION_PROMPT_INPUT_DIR",
    "CONVERSATION_SKILL_TREES",
    "ConversationStateError",
    "agent_cli_conversation_role_directory",
    "conversation_agent_cli_role_asset",
    "conversation_asset",
    "conversation_asset_directory",
    "conversation_prompt_input_asset",
    "conversation_skill_links",
    "conversation_text_chunk_len",
    "new_conversation_state_error",
    "remove_conversation_skill_links",
    "validate_conversation_root",
]