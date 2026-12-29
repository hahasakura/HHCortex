"""Knowledge usage helpers."""

from __future__ import annotations

import datetime as dt
import hashlib
import re

from .constants import (
    KnowledgeCallerChat,
    KnowledgeCallerClarify,
    KnowledgeCallerReport,
    KnowledgeCallerScheduled,
    KnowledgeCallerSOP,
    KnowledgeCallerSpace,
)
from .models import KnowledgeUsageCaller

KNOWLEDGE_USAGE_EVENT_RETENTION_DAYS = 30
KNOWLEDGE_USAGE_EVENT_MAX_PER_USER = 2000
KNOWLEDGE_TOP_CALLERS_PER_DOC = 3
KNOWLEDGE_USAGE_PRUNE_MIN_INTERVAL = dt.timedelta(minutes=5)


def clip_usage_field(value: str, max_bytes: int) -> str:
    """Trim surrounding space and clip on a UTF-8 rune boundary."""
    value = (value or "").strip()
    data = value.encode("utf-8")
    if len(data) <= max_bytes:
        return value
    cut = max_bytes
    while cut > 0 and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return data[:cut].decode("utf-8", "strict")


def build_knowledge_document_key(source_id: str, document_id: str) -> str:
    raw = f"{source_id}::{document_id}"
    if len(raw) <= 255:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return "sha256:" + digest


def escape_sql_like(value: str) -> str:
    return re.sub(r"([!%_])", r"!\1", value)


def normalize_usage_caller(caller: KnowledgeUsageCaller) -> KnowledgeUsageCaller:
    """Fill a missing kind from the strongest caller signal, then clip fields."""
    kind = (caller.kind or "").strip().lower()
    if kind == "":
        if (caller.run_id or "").strip() or (caller.workflow_id or "").strip():
            kind = KnowledgeCallerSOP
        elif (caller.space_id or "").strip():
            kind = KnowledgeCallerSpace
        elif (caller.issue_id or "").strip():
            kind = KnowledgeCallerClarify
        elif (caller.session_id or "").strip():
            kind = KnowledgeCallerChat
    return KnowledgeUsageCaller(
        kind=clip_usage_field(kind, 32),
        workflow_id=clip_usage_field(caller.workflow_id, 64),
        workflow_name=clip_usage_field(caller.workflow_name, 255),
        run_id=clip_usage_field(caller.run_id, 64),
        node_id=clip_usage_field(caller.node_id, 64),
        node_name=clip_usage_field(caller.node_name, 255),
        agent_id=clip_usage_field(caller.agent_id, 64),
        agent_name=clip_usage_field(caller.agent_name, 255),
        session_id=clip_usage_field(caller.session_id, 64),
        session_title=clip_usage_field(caller.session_title, 255),
        space_id=clip_usage_field(caller.space_id, 64),
        space_title=clip_usage_field(caller.space_title, 255),
        issue_id=clip_usage_field(caller.issue_id, 64),
        issue_title=clip_usage_field(caller.issue_title, 255),
        project_id=clip_usage_field(caller.project_id, 64),
    )


def _first_non_empty(*values: str) -> str:
    for value in values:
        text = (value or "").strip()
        if text:
            return text
    return ""


def caller_summary_identity(caller: KnowledgeUsageCaller) -> tuple[str, str, str]:
    """Group key, label and sub-label of one caller."""
    kind = caller.kind
    if kind == KnowledgeCallerSOP:
        wf_key = _first_non_empty(caller.workflow_id, caller.workflow_name, caller.run_id)
        agent_key = _first_non_empty(caller.agent_id, caller.agent_name)
        node_key = _first_non_empty(caller.node_id, caller.node_name)
        key = f"sop|{wf_key}|{agent_key}|{node_key}"
        label = _first_non_empty(caller.workflow_name, caller.workflow_id, "SOP 运行")
        parts = [
            part
            for part in (
                _first_non_empty(caller.agent_name, caller.agent_id),
                _first_non_empty(caller.node_name, caller.node_id),
            )
            if part
        ]
        return key, label, " · ".join(parts)
    if kind == KnowledgeCallerSpace:
        key = "space|" + _first_non_empty(caller.space_id, caller.space_title)
        label = _first_non_empty(caller.space_title, caller.space_id, "协作空间")
        return key, label, "协作空间"
    if kind == KnowledgeCallerClarify:
        key = "clarify|" + _first_non_empty(
            caller.issue_id, caller.session_id, caller.issue_title
        )
        label = _first_non_empty(
            caller.issue_title, caller.session_title, caller.issue_id, "需求澄清"
        )
        return key, label, "需求澄清"
    if kind == KnowledgeCallerScheduled:
        key = "scheduled|" + _first_non_empty(caller.session_id, caller.session_title)
        label = _first_non_empty(caller.session_title, "定时任务")
        return key, label, "定时任务"
    if kind == KnowledgeCallerReport:
        key = "report|" + _first_non_empty(
            caller.issue_id, caller.session_id, caller.session_title
        )
        label = _first_non_empty(caller.session_title, caller.issue_title, "分析报告")
        return key, label, "分析报告"
    key = "chat|" + _first_non_empty(caller.session_id, caller.session_title)
    label = _first_non_empty(caller.session_title, "个人对话")
    return key, label, "个人对话"


# The "chat" filter also covers the nearby personal-assistant sources.
CHAT_CALLER_KINDS = (
    KnowledgeCallerChat,
    KnowledgeCallerSpace,
    KnowledgeCallerClarify,
    KnowledgeCallerScheduled,
    KnowledgeCallerReport,
)


__all__ = [
    "CHAT_CALLER_KINDS",
    "KNOWLEDGE_TOP_CALLERS_PER_DOC",
    "KNOWLEDGE_USAGE_EVENT_MAX_PER_USER",
    "KNOWLEDGE_USAGE_EVENT_RETENTION_DAYS",
    "KNOWLEDGE_USAGE_PRUNE_MIN_INTERVAL",
    "build_knowledge_document_key",
    "caller_summary_identity",
    "clip_usage_field",
    "escape_sql_like",
    "normalize_usage_caller",
]