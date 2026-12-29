"""Approval fast path, redaction, budget and fingerprint helpers."""

from __future__ import annotations

import hashlib
import json
from typing import Any

ASSISTANT_APPROVAL_RULE_MODEL = "rule"
ASSISTANT_APPROVAL_POLICY_MODEL = "policy"
ASSISTANT_APPROVAL_MAX_CONSECUTIVE_DENIES = 3
ASSISTANT_APPROVAL_COMMENT_FAST_MAX_RUNES = 500

assistantApprovalRuleModel = ASSISTANT_APPROVAL_RULE_MODEL
assistantApprovalPolicyModel = ASSISTANT_APPROVAL_POLICY_MODEL
assistantApprovalMaxConsecutiveDenies = ASSISTANT_APPROVAL_MAX_CONSECUTIVE_DENIES
assistantApprovalCommentFastMaxRunes = ASSISTANT_APPROVAL_COMMENT_FAST_MAX_RUNES


def _go_json(value: Any) -> str:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _truncate_runes(value: str, limit: int) -> str:
    text = (value or "").strip()
    runes = list(text)
    if limit <= 0 or len(runes) <= limit:
        return text
    return "".join(runes[:limit]) + "…"


def evaluate_approval_fast_path(
    handler: Any,
    ctx: Any,
    user: Any,
    tool: str,
    args: dict[str, Any] | None,
) -> tuple[Any, bool]:
    del handler
    try:
        from .assistant_approval_review import approval_action_source_from, approvalSourceBuiltinPlatform
    except Exception:
        approval_action_source_from = None
        approvalSourceBuiltinPlatform = "builtin_platform"

    source = approval_action_source_from(ctx) if approval_action_source_from is not None else ""
    tool_name = _trim(tool)
    if source != approvalSourceBuiltinPlatform or tool_name != "issues_comments_add":
        return _empty_review(), False
    if not approval_comment_fast_path_safe(args or {}, user):
        return _empty_review(), False
    review = _make_review(
        {
            "outcome": "allow",
            "risk_level": "low",
            "user_authorization": "high",
            "model": ASSISTANT_APPROVAL_RULE_MODEL,
            "rationale": "项目内简短纯文本评论写入，范围明确且无外链或敏感内容",
        }
    )
    return review, True


def _empty_review() -> Any:
    return _make_review({})


def _make_review(data: dict[str, Any]) -> Any:
    try:
        from .assistant_approval_review import AssistantApprovalReview

        return AssistantApprovalReview.from_wire(data)
    except Exception:
        return dict(data)


def _redact_text(text: str, user: Any) -> str:
    try:
        from .assistant_native_approval import redact_agent_tool_result, redact_secret_values

        return redact_secret_values(redact_agent_tool_result(text, user))
    except Exception:
        return text


def _redact_runner() -> Any:
    try:
        from .assistant_native_approval import redact_json_strings

        return redact_json_strings
    except Exception:
        return lambda value, user, path="", hidden=None: value


def approval_comment_fast_path_safe(args: dict[str, Any], user: Any) -> bool:
    if not args:
        return False
    normalized = normalize_approval_for_redaction(args)
    if not isinstance(normalized, dict):
        return False
    body_map = normalized.get("body")
    if not isinstance(body_map, dict):
        return False
    text = body_map.get("body")
    if not isinstance(text, str):
        text = ""
    if text.strip() == "":
        fallback = body_map.get("content")
        text = fallback if isinstance(fallback, str) else ""
    text = text.strip()
    if text == "" or len(text) > ASSISTANT_APPROVAL_COMMENT_FAST_MAX_RUNES:
        return False
    lower = text.lower()
    for scheme in ("http://", "https://", "ftp://", "mailto:"):
        if scheme in lower:
            return False
    if _redact_text(text, user) != text:
        return False
    hidden: list[str] = []
    _redact_runner()(normalized, user, "", hidden)
    return len(hidden) == 0


def redact_approval_arguments(args: dict[str, Any] | None, user: Any) -> dict[str, Any] | None:
    if not args:
        return None
    normalized = normalize_approval_for_redaction(args)
    hidden: list[str] = []
    redacted = _redact_runner()(normalized, user, "", hidden)
    return redacted if isinstance(redacted, dict) else None


def normalize_approval_for_redaction(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        trimmed = raw.strip()
        if not trimmed:
            return None
        try:
            decoded = json.loads(trimmed.decode("utf-8"))
        except Exception:
            return raw.decode("utf-8", errors="replace")
        return decoded
    if isinstance(value, dict):
        return {str(k): normalize_approval_for_redaction(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_approval_for_redaction(item) for item in value]
    try:
        raw = json.dumps(value, ensure_ascii=False, default=str)
        return json.loads(raw)
    except Exception:
        return str(value)


def _action_wire(action: Any) -> dict[str, Any]:
    if hasattr(action, "to_wire"):
        return action.to_wire()
    if isinstance(action, dict):
        return action
    return {
        "actorId": getattr(action, "actor_id", 0),
        "projectId": getattr(action, "project_id", ""),
        "tool": getattr(action, "tool", ""),
        "description": getattr(action, "description", ""),
        "arguments": getattr(action, "arguments", None),
        "messages": getattr(action, "messages", []),
        "truncated": getattr(action, "truncated", False),
    }


def _action_size(action: Any) -> int | None:
    try:
        return len(_go_json(_action_wire(action)).encode("utf-8"))
    except Exception:
        return None


def _action_get_messages(action: Any) -> list[Any]:
    if isinstance(action, dict):
        return list(action.get("messages") or [])
    return list(getattr(action, "messages", []) or [])


def _action_set_messages(action: Any, messages: list[Any]) -> None:
    if isinstance(action, dict):
        action["messages"] = messages
        return
    action.messages = messages


def _action_set_truncated(action: Any) -> None:
    if isinstance(action, dict):
        action["truncated"] = True
        return
    action.truncated = True


def fit_approval_review_budget(action: Any, max_bytes: int) -> tuple[Any, bool]:
    size = _action_size(action)
    if size is None:
        return action, False
    if size <= max_bytes:
        return action, True
    while len(_action_get_messages(action)) > 1:
        messages = _action_get_messages(action)[1:]
        _action_set_messages(action, messages)
        _action_set_truncated(action)
        size = _action_size(action)
        if size is None:
            return action, False
        if size <= max_bytes:
            return action, True
    return action, False


def approval_action_fingerprint(tool: str, args: dict[str, Any] | None) -> str:
    payload: dict[str, Any] = {"tool": _trim(tool)}
    if args:
        payload["args"] = args
    try:
        raw = _go_json(payload).encode("utf-8")
    except Exception:
        return _trim(tool)
    return hashlib.sha256(raw).hexdigest()


class AssistantApprovalFastpathMixin:
    """Approval fast-path helpers attached to AssistantHandlers."""

    def evaluate_approval_fast_path(self, ctx: Any, user: Any, tool: str, args: dict[str, Any]) -> tuple[Any, bool]:
        return evaluate_approval_fast_path(self, ctx, user, tool, args)

    evaluateApprovalFastPath = evaluate_approval_fast_path


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "ASSISTANT_APPROVAL_COMMENT_FAST_MAX_RUNES",
    "ASSISTANT_APPROVAL_MAX_CONSECUTIVE_DENIES",
    "ASSISTANT_APPROVAL_POLICY_MODEL",
    "ASSISTANT_APPROVAL_RULE_MODEL",
    "AssistantApprovalFastpathMixin",
    "approval_action_fingerprint",
    "approval_comment_fast_path_safe",
    "evaluate_approval_fast_path",
    "fit_approval_review_budget",
    "normalize_approval_for_redaction",
    "redact_approval_arguments",
    "register_routes",
]