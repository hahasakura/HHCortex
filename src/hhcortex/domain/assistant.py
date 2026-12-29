"""Assistant session target, activity compaction and preference sanitising."""

from __future__ import annotations

import copy
from dataclasses import replace

from .constants import (
    ApprovalReviewModeAPI,
    ApprovalReviewModeCLI,
    ApprovalReviewModeFollow,
    AssistantModePlatform,
    ExecutionModeCloud,
    SandboxDriverDocker,
    SandboxDriverNative,
)
from .models import (
    AssistantActivityEvent,
    AssistantExecutionTarget,
    AssistantReference,
    AssistantSession,
)
from .user import DomainError


def clone_assistant_references(refs: list[AssistantReference] | None) -> list[AssistantReference] | None:
    """Return an independent copy for persisted task payloads and message construction."""
    if not refs:
        return None
    return [copy.deepcopy(ref) for ref in refs]


def assistant_session_execution(session: AssistantSession) -> AssistantExecutionTarget:
    """Selected execution target; legacy sessions all ran in the cloud pool."""
    if session.execution_target is not None:
        return session.execution_target
    return AssistantExecutionTarget(pool=ExecutionModeCloud)


def assistant_session_execution_locked(session: AssistantSession) -> bool:
    """A draft can change machines until its first turn starts."""
    return (
        session.execution_target_locked
        or len(session.messages) > 0
        or session.run_id != ""
        or session.workspace_run_id != ""
        or len(session.own_workspace_run_ids) > 0
        or session.parent_session_id != ""
        or session.task_id != ""
    )


def assistant_session_mode(session: AssistantSession) -> str:
    if session.runtime_mode != "":
        return session.runtime_mode
    return AssistantModePlatform


# --- Assistant activity ---

AssistantUnfinishedToolLimit = 20


def activity_is_dispatch(event: AssistantActivityEvent) -> bool:
    return event.kind == "tool" and event.tool.casefold() in ("agent", "task")


def activity_belongs_to_dispatch(event: AssistantActivityEvent, id: str) -> bool:
    return (
        id == ""
        or event.parent == id
        or (event.id == id and event.kind in ("tool", "toolDone"))
    )


def compact_assistant_activity(
    events: list[AssistantActivityEvent], recent_tool_count: int
) -> list[AssistantActivityEvent]:
    """Keep reply boundaries and the state used by the subagent list.

    The detailed process and reports can be loaded separately.
    """
    recent_tools = len(events)
    for i in range(len(events) - 1, -1, -1):
        if recent_tool_count <= 0:
            break
        event = events[i]
        if event.kind == "tool" and (event.tool != "" or event.text.strip() != ""):
            recent_tools = i
            recent_tool_count -= 1
    preview: list[AssistantActivityEvent] = []
    tool_is_dispatch: dict[str, bool] = {}
    delivery_tools: dict[str, bool] = {}
    text_open = False
    for i, original in enumerate(events):
        event = copy.copy(original)
        recent_tool = i >= recent_tools and event.kind == "tool"
        if recent_tool and not activity_is_dispatch(event) and event.tool not in ("交付物", "发布产物"):
            event.input = ""
            event.output = ""
            event.detail = ""
            if len(event.text) > 120:
                event.text = event.text[:120]
        if event.parent != "":
            # Older traces can start at a child event without a dispatch row.
            if event.parent not in tool_is_dispatch:
                tool_is_dispatch[event.parent] = True
                if event.kind != "agentModel":
                    preview.append(AssistantActivityEvent(kind="agentModel", parent=event.parent))
                text_open = False
            if event.kind == "agentModel":
                preview.append(event)
            elif event.kind == "tool" and event.tool in ("交付物", "发布产物"):
                delivery_tools[event.id] = True
                event.input = ""
                event.output = ""
                event.text = ""
                preview.append(event)
            elif event.kind == "toolDone" and delivery_tools.get(event.id, False):
                event.input = ""
                event.output = ""
                event.detail = ""
                event.text = ""
                preview.append(event)
            elif recent_tool:
                preview.append(event)
            continue
        if event.kind in ("text", "answer", "answerReset"):
            if event.kind != "answerReset" and event.text == "":
                continue
            preview.append(event)
            text_open = event.kind != "answerReset"
        elif event.kind in ("thinkingStart", "thinking", "tool", "status"):
            if event.kind == "status" and event.text == "":
                continue
            if event.kind == "tool":
                dispatch = activity_is_dispatch(event) or (
                    event.tool == "" and tool_is_dispatch.get(event.id, False)
                )
                tool_is_dispatch[event.id] = dispatch
                if dispatch:
                    event.input = ""
                    event.output = ""
                    event.text = ""
                    preview.append(event)
                    text_open = False
                    continue
                if recent_tool:
                    preview.append(event)
                    text_open = False
                    continue
            if text_open:
                preview.append(AssistantActivityEvent(kind="thinkingStart"))
            text_open = False
        elif event.kind == "toolDone":
            dispatch = tool_is_dispatch.get(event.id, False)
            seen = event.id in tool_is_dispatch
            if dispatch:
                event.input = ""
                event.output = ""
                event.detail = ""
                event.text = ""
                preview.append(event)
            elif not seen and event.failed:
                # An unmatched failure opens its own row in the client.
                tool_is_dispatch[event.id] = False
                if text_open:
                    preview.append(AssistantActivityEvent(kind="thinkingStart"))
                text_open = False
    return preview


# --- Assistant preferences ---

AssistantPreferencesInstructionsMax = 4000
AssistantPreferencesMemoryMax = 4000
AssistantPreferencesSkillsMax = 20


def effective_approval_review_mode(preferences) -> str:
    """Normalized review mode, preserving legacy rows saved without a mode."""
    mode = (preferences.approval_review_mode or "").strip()
    if mode in (ApprovalReviewModeFollow, ApprovalReviewModeCLI, ApprovalReviewModeAPI):
        return mode
    if (preferences.approval_review_model or "").strip() != "":
        return ApprovalReviewModeCLI
    return ApprovalReviewModeFollow


def sanitized_preferences(preferences):
    """Copy safe for API responses: raw review API key stripped, replaced by APIKeyConfigured."""
    out = replace(preferences, skills=list(preferences.skills))
    out.approval_review_mode = effective_approval_review_mode(preferences)
    if preferences.approval_review_api is not None:
        api = copy.copy(preferences.approval_review_api)
        api.api_key_configured = (api.api_key or "").strip() != "" or api.api_key_configured
        api.api_key = ""
        api.api_key_clear = False
        out.approval_review_api = api
    return out


def valid_assistant_workspace_driver(driver: str) -> bool:
    """Drivers a conversation workspace can prefer, plus empty for no preference."""
    return driver in ("", SandboxDriverDocker, SandboxDriverNative)


def validate_assistant_preferences(preferences) -> None:
    """Bounds shared by save paths; mirrors the constants side of the same file."""
    if len((preferences.instructions or "").encode("utf-8")) > AssistantPreferencesInstructionsMax:
        raise DomainError(f"自定义规则不能超过 {AssistantPreferencesInstructionsMax} 字节")
    if len((preferences.memory or "").encode("utf-8")) > AssistantPreferencesMemoryMax:
        raise DomainError(f"记忆内容不能超过 {AssistantPreferencesMemoryMax} 字节")
    if len(preferences.skills) > AssistantPreferencesSkillsMax:
        raise DomainError(f"最多绑定 {AssistantPreferencesSkillsMax} 个技能")
    if not valid_assistant_workspace_driver(preferences.workspace_driver):
        raise DomainError("工作区沙箱类型无效")


__all__ = [
    "AssistantPreferencesInstructionsMax",
    "AssistantPreferencesMemoryMax",
    "AssistantPreferencesSkillsMax",
    "AssistantUnfinishedToolLimit",
    "activity_belongs_to_dispatch",
    "activity_is_dispatch",
    "assistant_session_execution",
    "assistant_session_execution_locked",
    "assistant_session_mode",
    "clone_assistant_references",
    "compact_assistant_activity",
    "effective_approval_review_mode",
    "sanitized_preferences",
    "valid_assistant_workspace_driver",
    "validate_assistant_preferences",
]