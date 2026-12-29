"""English descriptions for session tools."""

from __future__ import annotations

import copy
import json
from typing import Any

from hhcortex import locale
from hhcortex.httpapi import gin_helpers as gh

ASSISTANT_MEMORY_TOOL = "workbench_memory_save"
SUBMIT_CLARIFICATION_TOOL = "submit_clarification"
SUBMIT_ASSISTANT_REPLY_TOOL = "submit_assistant_reply"
SUBMIT_NOTIFICATION_REPORT_TOOL = "submit_notification_report"

ENGLISH_SESSION_TOOL_DESCRIPTIONS: dict[str, str] = {
    "workbench_tool_schema": (
        "Read a platform tool's exact parameter schema before submitting a draft. "
        "Use the declared fields and body, path, or query containers."
    ),
    "workbench_platform_mode": (
        "Return to platform mode on the same execution machine, keeping workspace files and conversation history."
    ),
    "workbench_workspace_open": (
        "Open the workspace for files, shell commands, builds, or repository operations. "
        "Pass sandboxProfileId to select a runtime environment or workspaceRunId to reuse a run on the same machine. "
        "The platform provides per-host Git credentials; never reveal them. With handoff=true, reply only “Okay.” "
        "and stop this phase so the session can resume in the workspace. Subagents cannot call this tool."
    ),
    "workbench_preview_service": (
        "Start, inspect, or stop a preview service in the current workspace. "
        "Use a foreground command, provide its port, and verify the result before sharing its URL."
    ),
    "workbench_publish_artifact": (
        "Publish a file from the current workspace as a downloadable conversation artifact. "
        "Use the returned link in the reply."
    ),
    ASSISTANT_MEMORY_TOOL: (
        "Save what you remember about the user across conversations. Pass the complete, tidied memory; "
        "it replaces the old memory, and an empty string clears it. It saves directly to the user's AI assistant "
        "settings without a draft or confirmation. Never store keys, tokens, or passwords."
    ),
    "workbench_browser_navigate": (
        "Open a URL or search in the shared Agent browser. Use action to go back, forward, or reload. "
        "The browser opens on the same execution machine."
    ),
    "workbench_browser_snapshot": (
        "Get the active page URL, title, tabs, visible text, and element references. "
        "Take a snapshot before clicking or typing."
    ),
    "workbench_browser_click": "Click an element by its current snapshot reference. Returns a fresh snapshot.",
    "workbench_browser_type": "Enter text in an element from the snapshot. Set submit=true to press Enter afterward.",
    "workbench_browser_press": "Press a key in the focused element and get a fresh snapshot.",
    "workbench_browser_screenshot": (
        "Capture the active page to check visual details. The screenshot is attached to the reply "
        "and the user can view the same browser."
    ),
    "workbench_browser_tabs": "List tabs, switch by tabId, open a tab, or close the specified or active tab.",
    SUBMIT_CLARIFICATION_TOOL: (
        "Submit findings and specific clarification questions. If ready=true, provide a summary. "
        "For choice questions provide at least two distinct options. "
        "For free-text questions set freeText=true and options=[]."
    ),
    SUBMIT_NOTIFICATION_REPORT_TOOL: (
        "Submit the overall LOOP report based on the supplied material. body is required and supports Markdown. "
        "Correct validation errors and resubmit."
    ),
}

englishSessionToolDescriptions = ENGLISH_SESSION_TOOL_DESCRIPTIONS

_WRITE_PREFIX = "平台写入工具"


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _session_language(session: Any) -> str:
    try:
        from hhcortex.httpapi.agent_tool_session import session_language

        return session_language(session)
    except Exception:
        lang = _get(session, "_language", "language", default="")
        if lang:
            return str(lang)
        return locale.from_context()


def _review_writes(exec_mode: Any) -> bool:
    return bool(_get(exec_mode, "review_writes", "ReviewWrites", default=False))


def _auto_write(exec_mode: Any) -> bool:
    return bool(_get(exec_mode, "auto_write", "AutoWrite", default=False))


def _confirm_dangerous(exec_mode: Any) -> bool:
    return bool(_get(exec_mode, "confirm_dangerous", "ConfirmDangerous", default=False))


def _schema_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace")
    if isinstance(raw, str):
        return raw
    try:
        return json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(raw)


def _marshal_schema(value: Any) -> str:
    try:
        return gh.go_json_marshal(value)
    except Exception:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def localize_tool_schema_copy(schema: Any, lang: str) -> None:
    """Only descriptive schema fields are localized."""
    if isinstance(schema, dict):
        for key in list(schema.keys()):
            value = schema[key]
            if isinstance(value, str) and key == "description":
                schema[key] = locale.translate(lang, value)
                continue
            localize_tool_schema_copy(value, lang)
    elif isinstance(schema, list):
        for item in schema:
            localize_tool_schema_copy(item, lang)


def localize_session_tool(session: Any, tool: Any) -> Any:
    lang = _session_language(session)
    server_id = _get(tool, "server_id", "ServerID", default="")
    if lang != locale.ENGLISH or server_id:
        return tool
    out = copy.copy(tool)
    name = str(_get(tool, "name", "Name", default="") or "")
    exec_mode = _get(session, "exec_mode", "ExecMode", default=None)
    desc = str(_get(tool, "description", "Description", default="") or "")
    if name in ENGLISH_SESSION_TOOL_DESCRIPTIONS:
        desc = ENGLISH_SESSION_TOOL_DESCRIPTIONS[name]
    elif name == SUBMIT_ASSISTANT_REPLY_TOOL:
        if _review_writes(exec_mode):
            desc = (
                "Call platform write tools directly for AI approval. Report the actual decision in text. "
                "This terminal tool is reserved for drafts requiring user confirmation."
            )
        elif _auto_write(exec_mode) and not _confirm_dangerous(exec_mode):
            desc = (
                "Call authorized writes directly in full access mode and report the results in text. "
                "Do not submit a draft."
            )
        else:
            desc = (
                "Submit one pending write draft with complete parameters. Check dependencies before deletion "
                "and explain what the draft will do. It executes only after confirmation."
            )
    if desc.startswith(_WRITE_PREFIX) and "：" in desc:
        _, rest = desc.split("：", 1)
        policy = "Authorized platform write. "
        if _review_writes(exec_mode):
            policy = "Platform write subject to independent AI approval. "
        desc = policy + rest

    schema_attr = "input_schema" if hasattr(tool, "input_schema") else "InputSchema"
    raw_schema = _get(tool, "input_schema", "InputSchema", default=None)
    schema_text = _schema_text(raw_schema)
    if locale.contains_han(schema_text):
        try:
            parsed = json.loads(schema_text)
        except (TypeError, ValueError):
            parsed = None
            ok = False
        else:
            ok = True
        if ok:
            localize_tool_schema_copy(parsed, lang)
            marshaled = _marshal_schema(parsed)
            if isinstance(raw_schema, (bytes, bytearray)):
                marshaled = marshaled.encode("utf-8")
            if hasattr(tool, "input_schema"):
                try:
                    setattr(out, schema_attr, marshaled)
                except Exception:
                    pass
            elif isinstance(out, dict):
                if "InputSchema" in out and "input_schema" not in out:
                    out["InputSchema"] = marshaled
                else:
                    out["input_schema"] = marshaled

    if isinstance(out, dict):
        if "Description" in out and "description" not in out:
            out["Description"] = desc
        else:
            out["description"] = desc
    else:
        try:
            out.description = desc
        except Exception:
            pass
    return out


localizeSessionTool = localize_session_tool
localizeToolSchemaCopy = localize_tool_schema_copy


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ASSISTANT_MEMORY_TOOL",
    "ENGLISH_SESSION_TOOL_DESCRIPTIONS",
    "SUBMIT_ASSISTANT_REPLY_TOOL",
    "SUBMIT_CLARIFICATION_TOOL",
    "SUBMIT_NOTIFICATION_REPORT_TOOL",
    "englishSessionToolDescriptions",
    "localizeSessionTool",
    "localizeToolSchemaCopy",
    "localize_session_tool",
    "localize_tool_schema_copy",
    "register_routes",
]