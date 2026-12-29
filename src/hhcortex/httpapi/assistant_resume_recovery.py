"""Resume recovery and history compaction helpers."""

from __future__ import annotations

import json
import re
from typing import Any

from .assistant_failure import (
    ERR_ASSISTANT_MISSING_RESULT,
    assistant_failure_generic,
    classify_assistant_failure,
)
from .assistant_unfinished import _truncate

ASSISTANT_HISTORY_MAX_RUNES = 60000
ASSISTANT_HISTORY_MESSAGE_MAX_RUNES = 8000
ASSISTANT_HISTORY_COMPACT_RUNES = 16000
ASSISTANT_HISTORY_COMPACT_MESSAGE_MAX_RUNES = 3000
ASSISTANT_CONTEXT_COMPACT_STATUS = "对话上下文接近上限，已自动压缩早期历史并重建会话继续回答。"
ASSISTANT_WORKSPACE_FALLBACK_STATUS = "工作区启动失败，已回到平台模式，继续本轮对话。"
ASSISTANT_WORKSPACE_FALLBACK_PROMPT = (
    "工作区启动失败。本轮请用平台工具继续处理用户请求，如实说明仍需工作区的步骤。后续轮次有需要时可重新打开工作区。"
)
ASSISTANT_HISTORY_COMPACT_TIERS = (
    (ASSISTANT_HISTORY_MAX_RUNES, ASSISTANT_HISTORY_MESSAGE_MAX_RUNES),
    (ASSISTANT_HISTORY_COMPACT_RUNES, ASSISTANT_HISTORY_COMPACT_MESSAGE_MAX_RUNES),
)
ASSISTANT_RESUME_REJECTED_RE = re.compile(
    r"(?i)(must end with a user message|request parameters were rejected|invalid_request_error|invalid request|"
    r"tool_use[^\n]*without[^\n]*tool_result|unexpected[^\n]*tool_use_id|missing[^\n]*tool_result|"
    r"each tool_use[^\n]*must have[^\n]*tool_result|(?:status|status code|http)[ =:]*(?:400|422)\b|\b(?:400|422) bad request)"
)


class AssistantContextCompactedError(Exception):
    def __init__(self, err: BaseException) -> None:
        self.err = err
        super().__init__(str(err))


def assistant_history_budget_for_level(level: int) -> tuple[int, int]:
    if level <= 0:
        return 0, 0
    level = min(level, len(ASSISTANT_HISTORY_COMPACT_TIERS))
    return ASSISTANT_HISTORY_COMPACT_TIERS[level - 1]


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _content(message: Any) -> str:
    return str(_get(message, "content", default="") or "")


def fit_assistant_history_for_prompt(messages: list[Any], max_runes: int, max_message_runes: int) -> tuple[list[Any], int]:
    try:
        from .assistant_activity import assistant_prompt_messages

        cleaned = assistant_prompt_messages(messages)
    except Exception:
        cleaned = list(messages or [])
    if not cleaned or max_runes <= 0:
        return cleaned, 0
    total = sum(len(_content(msg)) + 64 for msg in cleaned)
    if total <= max_runes:
        return cleaned, 0
    last = cleaned[-1]
    used = len(_content(last)) + 64
    kept_rev = [last]
    omitted = 0
    for index in range(len(cleaned) - 2, -1, -1):
        msg = cleaned[index]
        if max_message_runes > 0 and len(_content(msg)) > max_message_runes:
            content = _truncate(_content(msg), max_message_runes) + "\n…（历史消息过长，已截断）"
            if isinstance(msg, dict):
                msg = dict(msg)
                msg["content"] = content
            else:
                try:
                    from dataclasses import replace

                    msg = replace(msg, content=content)
                except Exception:
                    pass
        cost = len(_content(msg)) + 64
        if used + cost > max_runes:
            omitted = index + 1
            break
        used += cost
        kept_rev.append(msg)
    kept_rev.reverse()
    return kept_rev, omitted


def _wire_messages(messages: list[Any]) -> str:
    out: list[Any] = []
    for msg in messages:
        to_wire = getattr(msg, "to_wire", None)
        if callable(to_wire):
            out.append(to_wire())
        elif isinstance(msg, dict):
            out.append(msg)
        else:
            out.append(
                {
                    "role": _get(msg, "role", default=""),
                    "content": _content(msg),
                }
            )
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def format_assistant_history_for_prompt(messages: list[Any], max_runes: int, max_message_runes: int, lang: str = "zh") -> str:
    kept, omitted = fit_assistant_history_for_prompt(messages, max_runes, max_message_runes)
    history = _wire_messages(kept)
    if omitted > 0:
        if lang == "en":
            return f"Earlier messages omitted to fit context: {omitted}. Continue from the recent messages and current workspace.\n" + history
        return f"（为避免超出模型上下文上限，已省略更早的 {omitted} 条历史消息；以下为最近对话，请基于最新内容和工作区实际状态继续。）\n" + history
    return history


def next_assistant_compact_level(messages: list[Any], current_level: int, from_resume: bool) -> tuple[int, bool]:
    if from_resume:
        if current_level < 1:
            return 1, True
        return current_level, False
    if len(messages) <= 1:
        return current_level, False
    prev_max, prev_msg_max = assistant_history_budget_for_level(current_level)
    prev_len = len(format_assistant_history_for_prompt(messages, prev_max, prev_msg_max))
    for level in range(current_level + 1, len(ASSISTANT_HISTORY_COMPACT_TIERS) + 1):
        next_max, next_msg_max = assistant_history_budget_for_level(level)
        if len(format_assistant_history_for_prompt(messages, next_max, next_msg_max)) < prev_len:
            return level, True
    return current_level, False


def assistant_resume_rejected(text: str) -> bool:
    return bool(ASSISTANT_RESUME_REJECTED_RE.search(text or ""))


def assistant_context_limit_exceeded(ctx_err: str, err: BaseException | None, request: Any = None) -> bool:
    if err is None or ctx_err:
        return False
    return str(getattr(classify_assistant_failure(err, request), "code", "")) == "CONTEXT_LIMIT_EXCEEDED"


def assistant_phase_progress(event: Any) -> bool:
    kind = _get(event, "kind", default="")
    return kind in (
        "tool",
        "toolDone",
        "toolEnd",
        "text",
        "answer",
        "agentText",
        "agentModel",
        "draftStart",
        "draftDelta",
        "thinking",
        "thinkingStart",
    )


def assistant_resume_recoverable(ctx_err: str, err: BaseException | None, request: Any = None) -> bool:
    if err is None or ctx_err:
        return False
    text = str(err)
    if text == ERR_ASSISTANT_SESSION_MISSING:
        return True
    failure = classify_assistant_failure(err, request)
    code = str(getattr(failure, "code", "") or "")
    if code in (
        "EXECUTION_MACHINE_UNAVAILABLE",
        "AUTHENTICATION_FAILED",
        "PERMISSION_DENIED",
        "CLI_NOT_INSTALLED",
        "EXECUTION_LIMIT",
        "EXECUTION_CANCELLED",
        "EXECUTION_TIMEOUT",
        "RATE_LIMITED",
        "QUOTA_EXCEEDED",
    ):
        return False
    if code == "CONTEXT_LIMIT_EXCEEDED":
        return True
    if assistant_resume_rejected(text):
        return assistant_failure_generic(code)
    return code in ("MISSING_RESULT", "CLI_EXIT_NONZERO")


ERR_ASSISTANT_SESSION_MISSING = "assistant native session missing"


def assistant_workspace_startup_failed(ctx_err: str, err: BaseException | None) -> bool:
    if ctx_err or err is None:
        return False
    text = str(err)
    if text in (
        ERR_ASSISTANT_MISSING_RESULT,
        "conversation execution machine unavailable",
        "当前无法使用会话绑定的执行机器，请新建对话或联系机器绑定人恢复共享",
    ):
        return False
    if text == "execution was not started":
        return False
    return any(cls.__name__ == "ConversationWorkspaceSetupError" for cls in type(err).__mro__) and not any(
        cls.__name__ == "ConversationStateError" for cls in type(err).__mro__
    )


def assistant_handoff_outlives_phase_error(ctx_err: str, session: Any, err: BaseException | None) -> bool:
    if err is None or session is None or ctx_err:
        return False
    requested = getattr(session, "requested_mode", None)
    if callable(requested):
        return bool(requested())
    return bool(getattr(session, "requested_mode_", ""))


class AssistantResumeRecoveryMixin:
    def fresh_phase_prompt(self, req: Any, source_root: str, switches: int) -> str:
        return self.fresh_phase_prompt_with_compact_level(req, source_root, switches, 0)

    def fresh_phase_prompt_with_compact_level(self, req: Any, source_root: str, switches: int, compact_level: int) -> str:
        max_runes, max_msg_runes = assistant_history_budget_for_level(compact_level)
        prompt = self.turn_prompt_with_budget(req, source_root, False, max_runes, max_msg_runes)
        lang = getattr(req, "language", None) or _get(req, "language", default="zh")
        en = lang == "en"
        if compact_level > 0:
            prompt += (
                "\nThe original session exceeded its context window and was condensed. Continue from the retained history and current state."
                if en
                else "\n（原原生会话因上下文过长已自动压缩并重建，请基于保留的近期对话与当前状态继续完成用户请求。）"
            )
        if switches > 0:
            prompt += (
                "\nEarlier phases may have taken actions. Check the current workspace and state before repeating them. "
                if en
                else "\n本轮之前的阶段已执行过操作。先核对工作区实际文件与状态，避免重复执行。"
            )
            if _get(req, "workspace_mode", "workspaceMode", False):
                prompt += (
                    "You are now in the workspace. Continue using native file and command tools. Use workbench_platform_mode only when you need to change the environment or manage the platform."
                    if en
                    else "本轮已经进入工作区模式，你现在就在工作区里：直接用原生文件与命令工具继续，不要再调用 workbench_workspace_open 或 workbench_platform_mode，除非任务确实需要换运行环境或回到平台管理。"
                )
            else:
                prompt += (
                    "The turn has returned to platform mode. Continue with platform tools without repeating actions from previous phases."
                    if en
                    else "本轮已经切回平台模式：直接用平台工具继续，不要为重做上一阶段的操作再切换模式。"
                )
        return prompt


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_CONTEXT_COMPACT_STATUS",
    "ASSISTANT_HISTORY_COMPACT_RUNES",
    "ASSISTANT_HISTORY_COMPACT_TIERS",
    "ASSISTANT_HISTORY_MAX_RUNES",
    "ASSISTANT_HISTORY_MESSAGE_MAX_RUNES",
    "ASSISTANT_WORKSPACE_FALLBACK_PROMPT",
    "ASSISTANT_WORKSPACE_FALLBACK_STATUS",
    "AssistantContextCompactedError",
    "AssistantResumeRecoveryMixin",
    "assistant_context_limit_exceeded",
    "assistant_handoff_outlives_phase_error",
    "assistant_history_budget_for_level",
    "assistant_phase_progress",
    "assistant_resume_recoverable",
    "assistant_resume_rejectable",
    "assistant_workspace_startup_failed",
    "fit_assistant_history_for_prompt",
    "format_assistant_history_for_prompt",
    "next_assistant_compact_level",
    "register_routes",
]

assistant_resume_rejectable = assistant_resume_rejected