"""Assistant core handler and shared protocol helpers.

The domain handler class :class:`AssistantHandlers` composes every sibling
``assistant_*`` mixin that is available in the package.  Sibling modules are
discovered dynamically so partially migrated trees keep importing.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import inspect
import json
import logging
import os
import pkgutil
import re
from typing import Any, ClassVar

from . import gin_helpers as gh
from .auth_context import request_user as _auth_request_user
from .server import HandlerBase

log = logging.getLogger(__name__)

ASSISTANT_REQUEST_BODY_LIMIT = 32 << 20
ASSISTANT_MAX_BATCH = 1
ASSISTANT_MCP_CALL_TIMEOUT_SECONDS = 60 * 60
NATIVE_ASSISTANT_UNLIMITED_TURNS = "9007199254740991"
SUBMIT_ASSISTANT_REPLY_TOOL = "submit_assistant_reply"
AGENT_TOOL_SESSION_MCP_STARTUP_WAIT = 30000
AGENT_TOOL_ASSISTANT = "assistant"
AGENT_TOOL_REPORT = "report"
ASSISTANT_APPROVAL_AUTO = "auto"
ASSISTANT_APPROVAL_ASSISTED = "assisted"
ASSISTANT_DEFAULT_MODEL = "default"
ASSISTANT_SOURCE_SOP_DESIGNER = "sop_designer"
ASSISTANT_SOURCE_ATTACHMENT_MAX_BYTES = 14000
ASSISTANT_SYSTEM_PROMPT_CACHED: str | None = None
ASSISTANT_DISALLOWED_REPORT_EXTRA = (
    ",Read,Grep,Glob,Skill,TodoWrite,AskUserQuestion,EnterPlanMode,ExitPlanMode"
)
_SECRET_BODY_TOOLS = (
    "projects_save",
    "repositories_save",
    "mcp_servers_save",
    "mcp_servers_import",
    "sync_config_save",
)
_STEER_TRIGGER = "steer"


class AssistantMissingResultError(Exception):
    """The CLI produced no final result."""


class AssistantCLIMissingError(Exception):
    """Raised by lazy collaborators when the CLI is not installed."""


errAssistantMissingResult = AssistantMissingResultError
errAssistantMissingResultError = AssistantMissingResultError


# --- Small value helpers ---


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _get_snake(obj: Any, name: str, default: Any = None) -> Any:
    return _get(obj, name, _camel(name), default=default)


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
        return
    try:
        setattr(obj, name, value)
    except Exception:
        pass


def _trim(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _first_str(*values: Any) -> str:
    for value in values:
        text = _trim(value)
        if text:
            return text
    return ""


def _sprint(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _json_dumps(value: Any) -> str:
    try:
        return gh.go_json_marshal(value)
    except Exception:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_paths(obj: Any, max_depth: int = 32) -> bool:
    """Reject absolute or parent-traversal paths."""
    del max_depth
    if not isinstance(obj, str):
        return False
    text = obj.replace("\\", "/")
    if text.startswith("/") or ":" in text.split("/", 1)[0]:
        return False
    return ".." not in text.split("/")


def _walk_secret_drop(value: Any) -> None:
    if isinstance(value, dict):
        for key in list(value.keys()):
            nested = value[key]
            _strip_secret_entry(value, key, nested)
    elif isinstance(value, list):
        for nested in value:
            _walk_secret_drop(nested)


def _strip_secret_entry(container: dict[str, Any], key: Any, nested: Any) -> None:
    lower = _trim(key).lower()
    secret = (
        lower == "gittoken"
        or lower == "git_token"
        or "apikey" in lower
        or "api_key" in lower
        or lower == "token"
        or lower == "secret"
        or lower == "password"
        or lower == "authorization"
    )
    if secret:
        del container[key]
        return
    if lower == "headers":
        if isinstance(nested, dict):
            for header in list(nested.keys()):
                if _trim(header).lower() == "authorization":
                    del nested[header]
        return
    _walk_secret_drop(nested)


def _op_attr(op: Any, *names: str, default: Any = "") -> Any:
    for name in names:
        if hasattr(op, name):
            return getattr(op, name)
    if isinstance(op, dict):
        for name in names:
            if name in op:
                return op[name]
    return default


def _session_model(catalog: Any) -> str:
    return _trim(_get_snake(catalog, "default_model", _first_str(_get(catalog, "Default", ""), "")))


# ---------------------------------------------------------------------------
# Mode / prompt helpers


def assistant_mode_turn_reminder(mode: str) -> str:
    if mode == ASSISTANT_APPROVAL_AUTO:
        return (
            "当前审批模式为「完全权限」：平台写入工具直接调用即生效，工作区里 git push、gh pr create 等写入外部系统的命令也直接执行；"
            "不要提交 drafts，一次性完成全部步骤后汇总结果。"
        )
    if mode == ASSISTANT_APPROVAL_ASSISTED:
        return (
            "当前审批模式为「帮我批准」：工作区沙箱内的文件和命令直接执行；平台写入，以及 git push、gh pr create 等写入外部系统的命令，"
            "由独立 AI 审查对话授权并直接终审放行或拒绝，无需人工审批，不要提交 drafts；未通过审查时不要绕过或重复尝试，请调整方案或在回复中向用户说明原因。"
        )
    return (
        "当前审批模式为「请求批准」。平台写入通过 drafts（每轮 1 个）供用户确认。外部 MCP 写入直接调用对应工具，网关会等待本轮发言人批准后执行。"
        "工作区沙箱内的文件和命令直接执行。git push、gh pr create 等外部命令同样等待用户批准。被拒绝时不要换一种方式重试。"
    )


def _lang_text(lang: Any, zh: str, en: str) -> str:
    value = lang
    if not isinstance(lang, str):
        value = _get(lang, "language", "Language", default="zh") or "zh"
    return en if str(value).strip().lower().startswith("en") else zh


def _request_approval_mode(req: Any) -> str:
    mode = _trim(_get_snake(req, "approval_mode", ""))
    if mode in ("auto", "assisted"):
        return mode
    return "confirm"


def _req_sop_designer(req: Any) -> bool:
    surface = _trim(_get_snake(req, "surface", ""))
    if surface:
        return surface == ASSISTANT_SOURCE_SOP_DESIGNER
    fn = _get(req, "sop_designer", "sopDesigner", default=None)
    return bool(fn()) if callable(fn) else False


def last_assistant_user_content(messages: Any) -> str:
    for message in reversed(list(messages or [])):
        if _get(message, "role", default="") == "user":
            return str(_get(message, "content", default="") or "")
    return ""


def assistant_steer_prefix(messages: Any, lang: Any = "zh") -> str:
    items = list(messages or [])
    if len(items) < 2:
        return ""
    last = items[-1]
    if _get(last, "role", default="") != "user" or _get(last, "trigger", default="") != _STEER_TRIGGER:
        return ""
    prev = items[-2]
    if _get(prev, "role", default="") != "assistant":
        return ""
    raw = str(_get(prev, "content", default="") or "")
    text = raw.strip()
    try:
        payload = json.loads(raw)
    except Exception:
        payload = None
    if isinstance(payload, dict):
        message = _trim(payload.get("message"))
        if message:
            text = message
    if not text:
        return ""
    if str(lang or "").strip().lower().startswith("en"):
        return (
            "The previous reply was interrupted. Continue from the following text with the new instruction. "
            "Keep the completed findings without repeating them:\n" + text + "\n\nNew instruction:\n"
        )
    return (
        "上一轮回复已中断。下面是中断前已经写给用户的内容，请在此基础上按新要求继续，不要丢弃已完成的结论，也不要原样重写：\n"
        + text
        + "\n\n新的要求：\n"
    )


def assistant_native_retry_prompt() -> str:
    return (
        "本轮尚未完成，请沿当前上下文继续，核对已执行操作，避免重复写入。需要待确认的平台操作时通过 mcp__agentflow_session__submit_assistant_reply "
        "提交完整草稿；普通问答和已实际完成的操作用自然语言总结结果；若工具参数校验失败，修正字段后再提交。不要提交空草稿或进度占位回复。"
    )


_PROGRESS_BLOCKERS = (
    "无法",
    "不能",
    "失败",
    "缺少",
    "不可用",
    "需要你",
    "请提供",
    "请确认",
    "请选择",
    "？",
    "?",
    "已完成",
    "已生成",
    "已创建",
    "已启动",
    "已保存",
    "run-",
)
_PROGRESS_PREFIXES = (
    "稍等",
    "请稍等",
    "好的，我先",
    "我先",
    "让我先",
    "接下来我会",
    "接下来我将",
    "我会先",
    "I'll first",
    "Let me first",
)
_PROGRESS_ALLOW_LITERALS = ("只回复", "只回答", "原样输出", "repeat exactly")


def assistant_progress_only(message: str, messages: Any) -> bool:
    text = _trim(message)
    if len(text) > 600 or "```" in text:
        return False
    items = list(messages or [])
    if items:
        last = str(_get(items[-1], "content", default="") or "").lower()
        for literal in _PROGRESS_ALLOW_LITERALS:
            if literal in last:
                return False
    for blocker in _PROGRESS_BLOCKERS:
        if blocker in text:
            return False
    for prefix in _PROGRESS_PREFIXES:
        if text.startswith(prefix):
            return True
    return False


def strip_assistant_protocol_fence(text: str) -> str:
    raw = str(text or "")
    trimmed = raw.strip()
    if "```" not in trimmed:
        return trimmed
    out: list[str] = []
    in_fence = False
    for line in raw.split("\n"):
        cut = line.strip()
        if cut.startswith("```"):
            if not in_fence and ("json" in cut.lower() or cut == "```"):
                in_fence = True
                continue
            if in_fence:
                in_fence = False
                continue
        if in_fence:
            continue
        out.append(line)
    return "\n".join(out).strip()


# ---------------------------------------------------------------------------
# Reply protocol parsing


def _assistant_reply_cls() -> Any:
    from .agent_tool_terminal import AssistantReply

    return AssistantReply


def _assistant_draft_cls() -> Any:
    from .agent_tool_terminal import AssistantDraft

    return AssistantDraft


def _empty_reply(**kwargs: Any) -> Any:
    cls = _assistant_reply_cls()
    return cls(**kwargs)


def _draft_from_dict(item: Any) -> Any:
    cls = _assistant_draft_cls()
    if not isinstance(item, dict):
        return None
    fields = {field.name for field in dataclasses.fields(cls)}
    body = item.get("body", "")
    if isinstance(body, (dict, list)):
        body = _json_dumps(body)
    try:
        draft = cls(
            tool=_trim(item.get("tool", "")),
            path=item.get("path") if isinstance(item.get("path"), dict) else None,
            query=item.get("query") if isinstance(item.get("query"), dict) else None,
            body=body,
        )
        if "saved" in item:
            draft.saved = bool(item.get("saved"))
        if "auto" in item:
            draft.auto = bool(item.get("auto"))
        del fields
        return draft
    except Exception:
        return None


def _reply_from_mapping(mapping: Any) -> Any:
    cls = _assistant_reply_cls()
    if not isinstance(mapping, dict):
        raise ValueError("invalid reply")
    drafts_raw = mapping.get("drafts")
    drafts: list[Any] = []
    if isinstance(drafts_raw, list):
        for item in drafts_raw:
            draft = _draft_from_dict(item)
            if draft is None:
                raise ValueError("invalid reply")
            drafts.append(draft)
    elif drafts_raw not in (None, []):
        raise ValueError("invalid reply")
    reply = cls(
        message=str(mapping.get("message", "") or ""),
        drafts=drafts,
        speaker_name=str(mapping.get("speakerName", mapping.get("speaker_name", "")) or ""),
        speaker_agent_id=str(mapping.get("speakerAgentId", mapping.get("speaker_agent_id", "")) or ""),
        sources=list(mapping.get("sources") or []),
        knowledge_reads=list(mapping.get("knowledgeReads", mapping.get("knowledge_reads", [])) or []),
        images=list(mapping.get("images") or []),
        session_id=str(mapping.get("sessionId", mapping.get("session_id", "")) or ""),
    )
    return reply


def _extract_json_value(raw: str) -> Any:
    try:
        from .assistant_approval_review import extract_json_object

        value, _ = extract_json_object(raw)
        return value
    except Exception:
        pass
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def parse_assistant_reply(raw: str, project_id: str) -> tuple[Any, Exception | None]:
    reply = _empty_reply()
    value = _trim(raw)
    events = None
    if value.startswith("["):
        try:
            parsed = json.loads(value)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            events = parsed
    if events is not None:
        value = ""
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result":
                if bool(event.get("is_error", event.get("isError", False))):
                    return reply, ValueError("model error")
                value = str(event.get("result", "") or "")
    parsed = _extract_json_value(value)
    if isinstance(parsed, dict):
        if "structured_output" in parsed:
            parsed = parsed.get("structured_output")
        elif isinstance(parsed.get("result"), str):
            parsed = _extract_json_value(parsed["result"])
    if parsed is None:
        return reply, ValueError("invalid reply")
    try:
        reply = _reply_from_mapping(parsed)
    except Exception as exc:
        return reply, exc
    if not _trim(reply.message) and not reply.drafts:
        return reply, ValueError("invalid reply")
    if reply.drafts:
        err = validate_assistant_batch(reply)
        if err is not None:
            return reply, err
    for draft in reply.drafts:
        err = validate_assistant_draft(draft, project_id)
        if err is not None:
            return reply, err
    return reply, None


def recover_assistant_protocol(raw: str, project_id: str) -> tuple[Any, bool]:
    reply, err = parse_assistant_reply(raw, project_id)
    if err is None and _trim(reply.message):
        message = reply.message
        if SUBMIT_ASSISTANT_REPLY_TOOL in message and "参数如下" in message:
            return _empty_reply(), False
        reply.message = strip_assistant_protocol_fence(message)
        return reply, True
    parsed, ok = extract_assistant_protocol_json(raw)
    if not ok:
        return _empty_reply(), False
    msg = _trim(strip_assistant_protocol_fence(str(parsed.get("message", "") or "")))
    if not msg or (SUBMIT_ASSISTANT_REPLY_TOOL in msg and "参数如下" in msg):
        return _empty_reply(), False
    reply = _empty_reply(message=msg, drafts=[])
    if "drafts" in parsed and isinstance(parsed.get("drafts"), list):
        for item in parsed["drafts"]:
            if len(reply.drafts) >= ASSISTANT_MAX_BATCH:
                break
            draft = _draft_from_dict(item)
            if draft is not None and validate_assistant_draft(draft, project_id) is None:
                reply.drafts.append(draft)
    return reply, True


def extract_assistant_protocol_json(raw: str) -> tuple[dict[str, Any] | None, bool]:
    text = str(raw or "")
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None, False
    try:
        value = json.loads(text[start : end + 1])
    except Exception:
        return None, False
    if not isinstance(value, dict):
        return None, False
    if "message" not in value and "drafts" not in value:
        return None, False
    return value, True


def assistant_protocol_json_present(raw: str) -> bool:
    _, ok = extract_assistant_protocol_json(raw)
    return ok


def recover_native_assistant_reply(raw: str, project_id: str) -> tuple[Any, bool]:
    text = _trim(_trim_reply_text(raw))
    if not text:
        return _empty_reply(), False
    reply, ok = recover_assistant_protocol(text, project_id)
    if ok:
        return reply, True
    if assistant_protocol_json_present(text):
        return _empty_reply(), False
    if SUBMIT_ASSISTANT_REPLY_TOOL in text and "参数如下" in text:
        return _empty_reply(), False
    if text.count("{") > 3 and '"type"' in text:
        return _empty_reply(), False
    return _empty_reply(message=text, drafts=[]), True


# ---------------------------------------------------------------------------
# Draft validation


def validate_assistant_batch(reply: Any) -> Exception | None:
    drafts = list(_get(reply, "drafts", "Drafts", default=[]) or [])
    count = len(drafts)
    if count > ASSISTANT_MAX_BATCH:
        return ValueError(
            f"drafts 每轮最多 {ASSISTANT_MAX_BATCH} 个，当前 {count} 个；每轮只提交 1 个草稿，其余步骤在用户确认后继续"
        )
    return None


def _draft_body_obj(draft: Any) -> Any:
    body = _get(draft, "body", "Body", default="")
    if body is None or body == "" or body == b"":
        return None
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            return json.loads(bytes(body).decode("utf-8"))
        except Exception:
            return None
    if isinstance(body, str):
        try:
            return json.loads(body)
        except Exception:
            return None
    return body


def _draft_body_bytes(obj: Any) -> bytes:
    if obj is None:
        return b""
    return _json_dumps(obj).encode("utf-8")


def validate_assistant_task_draft(body: Any, project_id: str) -> Exception | None:
    obj = body
    if isinstance(body, (bytes, bytearray, str)):
        obj = _draft_body_obj({"body": body})
    if not isinstance(obj, dict):
        return ValueError("invalid assistant task")
    name = _trim(obj.get("name", ""))
    prompt = _trim(obj.get("prompt", ""))
    if not name or not prompt:
        return ValueError("invalid assistant task")
    cron = _trim(obj.get("cron", ""))
    if cron:
        try:
            from .assistant_cron import parse_assistant_cron

            parse_assistant_cron(cron)
        except Exception:
            return ValueError("invalid assistant task")
    else:
        try:
            interval = int(obj.get("intervalSec", obj.get("interval_sec", 0)) or 0)
        except (TypeError, ValueError):
            interval = 0
        if interval < 60:
            return ValueError("invalid assistant task")
    task_project = _trim(obj.get("projectId", obj.get("project_id", "")))
    if not task_project:
        return ValueError("invalid assistant task")
    if project_id and task_project != project_id:
        return ValueError("invalid draft scope")
    return None


def assistant_path_value(values: Any, name: str) -> str:
    if not isinstance(values, dict):
        return ""
    if name not in values or values[name] is None:
        return ""
    return _trim(_sprint(values[name]))


def assistant_path_param_names(path: str) -> list[str]:
    names: list[str] = []
    rest = str(path or "")
    while True:
        start = rest.find("{")
        if start < 0:
            break
        end = rest.find("}", start + 1)
        if end < 0:
            break
        name = rest[start + 1 : end]
        if name:
            names.append(name)
        rest = rest[end + 1 :]
    return names


def strip_assistant_secret_value(value: Any) -> None:
    _walk_secret_drop(value)


def strip_assistant_draft_secrets(tool: str, raw: Any) -> Any:
    if raw is None or raw == "" or raw == b"":
        return raw
    if tool not in _SECRET_BODY_TOOLS:
        return raw
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    else:
        text = str(raw)
    try:
        value = json.loads(text)
    except Exception:
        return raw
    strip_assistant_secret_value(value)
    return _json_dumps(value)


def normalize_assistant_issue_branch_draft(tool: str, raw: Any) -> Any:
    if raw is None or raw == "" or raw == b"" or tool not in ("issues_save", "issues_import_tapd"):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    else:
        text = str(raw)
    try:
        body = json.loads(text)
    except Exception:
        return raw
    if not isinstance(body, dict):
        return raw
    changed = False

    def generic(value: Any) -> bool:
        return isinstance(value, str) and value.strip() in ("master", "main")

    if generic(body.get("baseBranch")):
        body["baseBranch"] = ""
        changed = True
    branches = body.get("repositoryBranches")
    if isinstance(branches, dict):
        for key in list(branches.keys()):
            if generic(branches[key]):
                del branches[key]
                changed = True
    if not changed:
        return raw
    return _json_dumps(body)


def _assistant_write_operations() -> dict[str, Any]:
    try:
        from .agent_tool_terminal import _assistant_write_operations as ops

        return ops()
    except Exception:
        pass
    try:
        from .assistant_provider import _assistant_write_operations as ops2

        return ops2()
    except Exception:
        return {}


def _draft_ref_id(draft: Any) -> str:
    try:
        from .assistant_approval import assistant_draft_ref_id

        value = assistant_draft_ref_id(draft)
        if value:
            return str(value)
    except Exception:
        pass
    for source in (_get(draft, "path", "Path"), _get(draft, "query", "Query"), _get(draft, "body", "Body")):
        if isinstance(source, dict):
            value = _trim(source.get("id"))
            if value:
                return value
        elif isinstance(source, (str, bytes, bytearray)):
            obj = _draft_body_obj({"body": source})
            if isinstance(obj, dict):
                value = _trim(obj.get("id"))
                if value:
                    return value
    return ""


def validate_assistant_draft(draft: Any, project_id: str) -> Exception | None:
    tool = _trim(_get(draft, "tool", "Tool", default=""))
    _set(draft, "tool", tool)
    if not tool:
        return ValueError(
            "drafts 中每个草稿都必须提供 tool 字段，例如 tool=issues_save 或 tool=issues_dispatch；同时保留对应的 body/path/query 参数"
        )
    try:
        from .assistant_proposals import validate_assistant_proposal

        validate_assistant_proposal(draft)
    except ValueError as exc:
        return exc
    except Exception:
        pass
    if tool == "assistant_tasks_save":
        return validate_assistant_task_draft(_get(draft, "body", "Body", default=""), project_id)
    operations = _assistant_write_operations()
    op = operations.get(tool)
    if op is None:
        return ValueError(
            f"草稿 tool={gh.go_quote(_truncate(tool, 160))} 不是可写操作，请用 workbench_tool_schema 查询准确名称；不要填写 mcp__ 前缀"
        )
    path = _op_attr(op, "path", "Path", default="")
    for name in assistant_path_param_names(path):
        if not assistant_path_value(_get(draft, "path", "Path", default=None), name):
            return ValueError("missing path parameter")
    if tool.endswith("_delete") and not _draft_ref_id(draft):
        return ValueError("删除类草稿缺少目标资源 id")
    args: dict[str, Any] = {}
    draft_path = _get(draft, "path", "Path", default=None)
    draft_query = _get(draft, "query", "Query", default=None)
    body_obj = _draft_body_obj(draft)
    if isinstance(draft_path, dict) and draft_path:
        args["path"] = draft_path
    if isinstance(draft_query, dict) and draft_query:
        args["query"] = draft_query
    raw_body = _get(draft, "body", "Body", default="")
    if body_obj is not None and raw_body not in ("", b""):
        args["body"] = body_obj
    try:
        from . import agent_tool_validator as validator

        normalize = getattr(validator, "normalize_tool_arguments", None)
        validate = getattr(validator, "validate_tool_input", None)
        if callable(normalize) and callable(validate):
            err = validate(op, normalize(op, args))
            if err is not None:
                return err if isinstance(err, Exception) else ValueError(str(err))
    except Exception:
        pass
    body_bytes = strip_assistant_draft_secrets(tool, _get(draft, "body", "Body", default=""))
    body_bytes = normalize_assistant_issue_branch_draft(tool, body_bytes)
    _set(draft, "body", body_bytes)
    obj = _draft_body_obj(draft)
    if not isinstance(obj, dict):
        return None
    if obj.get("shared") is True:
        return ValueError("invalid draft scope")
    if "projectId" in obj:
        got = _trim(_sprint(obj.get("projectId")))
        if got and (not project_id or got != project_id):
            return ValueError("invalid draft scope")
    if tool == "workflows_save":
        if not isinstance(obj, dict):
            return ValueError("invalid workflow")
        nodes = obj.get("nodes") or []
        for node in nodes:
            node_type = _get(node, "type", default="")
            if node_type not in ("agent", "script", "command", "approval", "sop"):
                return ValueError("unsupported node")
    elif tool == "agents_save":
        if not isinstance(obj, dict):
            return ValueError("invalid agent")
    return None


def _truncate(text: str, maximum: int) -> str:
    value = text or ""
    if len(value) <= maximum:
        return value
    return value[:maximum] + "…"


def _trim_reply_text(text: Any) -> str:
    try:
        from .assistant_activity import trim_assistant_reply_text

        return trim_assistant_reply_text(str(text or ""))
    except Exception:
        return str(text or "").strip()


# ---------------------------------------------------------------------------
# CLI helpers


def _default_model() -> str:
    try:
        from .assistant_models import assistant_fixed_catalog

        catalog = assistant_fixed_catalog()
        return _first_str(_get_snake(catalog, "default", "")) or ASSISTANT_DEFAULT_MODEL
    except Exception:
        return ASSISTANT_DEFAULT_MODEL


def _system_prompt_text() -> str:
    try:
        from .assistant_shared import assistant_system_prompt_text

        text = assistant_system_prompt_text()
        if text:
            return str(text)
    except Exception:
        pass
    return _fallback_system_prompt()


def _fallback_system_prompt() -> str:
    return (
        "你是慧核的统一协作助手。平台只读数据用 MCP 工具读取，例如 agentflow__issues_list、agentflow__workflows_get；"
        "未绑定项目或读取失败时立即在回复中说明。普通问答直接自然语言回复。"
    )


def _apply_native_tool_safety(argv: list[str], mode: str = AGENT_TOOL_ASSISTANT) -> list[str]:
    try:
        from . import agent_tool_session as session_mod
        from .agent_tool_native import apply_native_tool_safety

        resolved = AGENT_TOOL_REPORT if mode == AGENT_TOOL_REPORT else AGENT_TOOL_ASSISTANT
        try:
            resolved = getattr(session_mod, "AGENT_TOOL_REPORT", AGENT_TOOL_REPORT) if mode == AGENT_TOOL_REPORT else getattr(
                session_mod, "AGENT_TOOL_ASSISTANT", AGENT_TOOL_ASSISTANT
            )
        except Exception:
            pass
        return list(apply_native_tool_safety(argv, resolved))
    except Exception:
        return list(argv)


def _replace_arg_value(argv: list[str], flag: str, value: str) -> list[str]:
    try:
        from .agent_tool_native import replace_arg_value

        return list(replace_arg_value(argv, flag, value))
    except Exception:
        out: list[str] = []
        replaced = False
        skip = False
        for arg in argv:
            if skip:
                skip = False
                continue
            if arg == flag:
                out.extend([flag, value])
                skip = True
                replaced = True
                continue
            out.append(arg)
        if not replaced:
            out.extend([flag, value])
        return out


def _append_native_args(argv: list[str], *args: str) -> list[str]:
    try:
        from .agent_tool_native import append_native_args

        return list(append_native_args(argv, *args))
    except Exception:
        out = list(argv)
        if "--" in out:
            index = out.index("--")
            return out[:index] + list(args) + out[index:]
        out.extend(args)
        return out


def _native_disallowed_tools() -> str:
    try:
        from .agent_tool_native import NATIVE_DISALLOWED_TOOLS

        return str(NATIVE_DISALLOWED_TOOLS)
    except Exception:
        return "Bash,PowerShell,Monitor,Write,Edit,MultiEdit,NotebookEdit,WebFetch,WebSearch"


def _new_command_spec(**kwargs: Any) -> Any:
    try:
        from hhcortex.runtime.core import CommandSpec

        return CommandSpec(**kwargs)
    except Exception:
        from types import SimpleNamespace

        return SimpleNamespace(
            argv=list(kwargs.get("argv") or []),
            provider=kwargs.get("provider", ""),
            credential_bindings=list(kwargs.get("credential_bindings") or []),
            stdin=kwargs.get("stdin"),
            environment={},
            telemetry=kwargs.get("telemetry"),
            private_home=False,
            with_private_home_dir=lambda directory: _fallback_private_home(
                kwargs.get("argv") or [], directory
            ),
            with_mcp_startup_wait=lambda timeout: None,
        )


def _fallback_private_home(argv: list[str], directory: str) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        argv=list(argv),
        provider="codebuddy",
        credential_bindings=["codebuddy"],
        stdin=None,
        environment={"HOME": directory},
        telemetry=None,
        private_home=False,
        with_private_home_dir=lambda d: _fallback_private_home(argv, d),
        with_mcp_startup_wait=lambda timeout: None,
    )


def _command_with_private_home(command: Any, directory: str) -> Any:
    fn = getattr(command, "with_private_home_dir", None) or getattr(command, "WithPrivateHomeDir", None)
    if not callable(fn):
        return command
    return fn(directory)


def _command_with_mcp_startup_wait(command: Any, timeout_ms: int) -> Any:
    fn = getattr(command, "with_mcp_startup_wait", None) or getattr(command, "WithMCPStartupWait", None)
    if not callable(fn):
        return command
    try:
        return fn(timeout_ms)
    except Exception:
        return command


def _prompt_on_stdin(command: Any, prompt: str) -> Any:
    try:
        from .assistant_engine_cli import _prompt_on_stdin as engine_prompt_on_stdin

        return engine_prompt_on_stdin(command, prompt)
    except Exception:
        return command


def _with_assistant_stream_input(command: Any, prompt: str, image_paths: list[str], frame_limit: int) -> tuple[Any, Exception | None]:
    try:
        from .assistant_engine_cli import with_assistant_stream_input

        return with_assistant_stream_input(command, prompt, list(image_paths or []), frame_limit), None
    except Exception as exc:
        return command, exc


@dataclasses.dataclass
class AssistantCommandOpts:
    bin: str = ""
    config: str = ""
    prompt: str = ""
    model: str = ""
    effort: str = ""
    session_id: str = ""
    system_prompt: str = ""
    settings: str = ""
    image_paths: list[str] = dataclasses.field(default_factory=list)
    resume: bool = False
    native: bool = False
    report_only: bool = False
    review_only: bool = False
    workspace: bool = False


def _command_opts(opts: Any) -> AssistantCommandOpts:
    if isinstance(opts, AssistantCommandOpts):
        return opts
    getter = _get
    return AssistantCommandOpts(
        bin=str(getter(opts, "bin", "Bin", default="") or ""),
        config=str(getter(opts, "config", "Config", default="") or ""),
        prompt=str(getter(opts, "prompt", "Prompt", default="") or ""),
        model=str(getter(opts, "model", "Model", default="") or ""),
        effort=str(getter(opts, "effort", "Effort", default="") or ""),
        session_id=str(getter(opts, "session_id", "SessionID", "SessionId", default="") or ""),
        system_prompt=str(getter(opts, "system_prompt", "SystemPrompt", default="") or ""),
        settings=str(getter(opts, "settings", "Settings", default="") or ""),
        image_paths=list(getter(opts, "image_paths", "ImagePaths", default=[]) or []),
        resume=bool(getter(opts, "resume", "Resume", default=False)),
        native=bool(getter(opts, "native", "Native", default=False)),
        report_only=bool(getter(opts, "report_only", "ReportOnly", default=False)),
        review_only=bool(getter(opts, "review_only", "ReviewOnly", default=False)),
        workspace=bool(getter(opts, "workspace", "Workspace", default=False)),
    )


def _prepare_provider_command(opts: AssistantCommandOpts, model: str, sys_prompt: str, args: list[str]) -> Any:
    try:
        from types import SimpleNamespace

        from hhcortex.runtime.core import InvocationOptions
        from hhcortex.runtime.provider import prepare_provider_command

        invocation = InvocationOptions()
        if opts.resume and opts.session_id.strip():
            invocation.resume_session_id = opts.session_id.strip()
        executor = SimpleNamespace(
            kind="codebuddy",
            binary=opts.bin,
            model=model,
            effort=opts.effort,
            args=list(args),
        )
        return prepare_provider_command(executor, opts.prompt, "local", invocation), None
    except Exception as exc:
        argv = [opts.bin, "-p", "--max-turns", NATIVE_ASSISTANT_UNLIMITED_TURNS, "--system-prompt", sys_prompt,
                "--output-format", "stream-json", "--include-partial-messages", "--mcp-config", opts.config]
        if opts.settings.strip():
            argv.extend(["--settings", opts.settings])
        if opts.resume and opts.session_id.strip():
            argv.extend(["--resume", opts.session_id.strip()])
        elif opts.session_id.strip():
            argv.extend(["--session-id", opts.session_id])
        return _new_command_spec(argv=argv, provider="codebuddy", credential_bindings=["codebuddy"]), exc


def prepare_assistant_command(opts: Any) -> Any:
    """Build the CodeBuddy CLI command."""
    o = _command_opts(opts)
    model = o.model.strip() or _default_model()
    sys_prompt = o.system_prompt.strip() or _system_prompt_text()
    workspace = o.workspace and not o.review_only and not o.report_only
    if workspace:
        try:
            from hhcortex.runtime import CodeBuddyBackgroundAgentInstructions as extra

            sys_prompt += "\n\n" + str(extra)
        except Exception:
            pass
    args = [
        "-p",
        "--max-turns",
        NATIVE_ASSISTANT_UNLIMITED_TURNS,
        "--system-prompt",
        sys_prompt,
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--mcp-config",
        o.config,
    ]
    if o.settings.strip():
        args.extend(["--settings", o.settings])
    argv_session = bool(o.resume and o.session_id.strip())
    if not argv_session and o.session_id.strip():
        args.extend(["--session-id", o.session_id])
    command, err = _prepare_provider_command(o, model, sys_prompt, args)
    if err is not None and command is None:
        raise err
    if err is not None and not hasattr(command, "argv"):
        raise err
    if o.review_only:
        argv = list(getattr(command, "argv", []))
        argv = _replace_arg_value(argv, "--tools", "")
        argv = _replace_arg_value(argv, "--max-turns", "1")
        argv = _replace_arg_value(argv, "--setting-sources", "")
        argv = _append_native_args(argv, "--no-session-persistence")
        command.argv = argv
    elif o.report_only:
        command.argv = _apply_native_tool_safety(list(getattr(command, "argv", [])), AGENT_TOOL_REPORT)
        command.argv = _replace_arg_value(list(command.argv), "--max-turns", "6")
        command.argv = _replace_arg_value(
            list(command.argv), "--disallowedTools", _native_disallowed_tools() + ASSISTANT_DISALLOWED_REPORT_EXTRA
        )
        command.argv = _replace_arg_value(list(command.argv), "--setting-sources", "")
        command.argv = _append_native_args(list(command.argv), "--no-session-persistence")
    elif not workspace:
        command.argv = _apply_native_tool_safety(list(getattr(command, "argv", [])), AGENT_TOOL_ASSISTANT)
    else:
        command.argv = _replace_arg_value(list(getattr(command, "argv", [])), "--setting-sources", "user")
        command.argv = _append_native_args(list(command.argv), "--strict-mcp-config")
    try:
        command.credential_bindings = ["codebuddy"]
    except Exception:
        pass
    try:
        command.telemetry = None
    except Exception:
        pass
    if workspace or o.image_paths:
        command.argv = _append_native_args(list(getattr(command, "argv", [])), "--verbose")
        updated, attach_err = _with_assistant_stream_input(command, o.prompt, o.image_paths, 0)
        if attach_err is not None:
            raise attach_err
        command = updated
    command = _prompt_on_stdin(command, o.prompt)
    return _command_with_mcp_startup_wait(command, AGENT_TOOL_SESSION_MCP_STARTUP_WAIT)


def assistant_cli_workspace(temp_dir: str) -> str:
    return temp_dir


def join_claude_text_blocks(blocks: list[str]) -> str:
    out: list[str] = []
    for index, block in enumerate(blocks):
        if index > 0:
            left = blocks[index - 1].rstrip(" \t")
            right = block.lstrip(" \t")
            if not left.endswith("\n") and not left.endswith("\r") and not right.startswith("\n") and not right.startswith("\r"):
                out.append("\n\n")
        out.append(block)
    return "".join(out)


def assistant_cli_max_turns(final: str) -> bool:
    text = _trim(final).lower()
    return text.startswith("max turns (") and text.endswith(") exceeded")


def _assistant_context_limit_exceeded(text: str) -> bool:
    try:
        from .assistant_resume_recovery import assistant_context_limit_exceeded

        return bool(assistant_context_limit_exceeded("", RuntimeError(text)))
    except Exception:
        lowered = str(text or "").lower()
        return "prompt is too long" in lowered or "context window" in lowered


def _wrap_error_cause(cause: BaseException, message: str) -> BaseException:
    """fmt.Errorf("%w: ...") equivalent: keep cause type visible while rewriting text."""
    cause_cls = type(cause)
    if isinstance(cause, Exception):
        try:
            cls = type(
                f"{cause_cls.__name__}Wrap",
                (cause_cls,),
                {"__str__": lambda self: str(self.args[0]) if self.args else ""},
            )
            wrapped = cls.__new__(cls)
            BaseException.__init__(wrapped, message)
            wrapped.__dict__.update(getattr(cause, "__dict__", {}))
        except TypeError:
            wrapped = RuntimeError(message)
    else:
        wrapped = RuntimeError(message)
    wrapped.__cause__ = cause
    return wrapped


def decode_assistant_cli_result(
    final: str, result_error: bool, process_err: BaseException | None, stderr: list[str] | None
) -> tuple[str, BaseException | None]:
    from hhcortex.runtime.conversation_process import is_conversation_not_started
    from hhcortex.runtime.runner import ErrMaxTurns

    lines = [str(item) for item in (stderr or []) if str(item or "") != ""]
    if assistant_cli_max_turns(final):
        return "", ErrMaxTurns
    if process_err is not None:
        err: BaseException = process_err
        # An error result names the cause (such as "Prompt is too long")
        # that the exit status alone does not.
        text = (final or "").strip()
        if result_error and text != "" and not is_conversation_not_started(process_err):
            err = _wrap_error_cause(process_err, f"{process_err}: {_truncate(text, 500)}")
        if lines:
            err = _wrap_error_cause(err, f"{err}; stderr=" + " | ".join(lines))
        return "", err
    text = _trim_reply_text(final)
    if text == "":
        suffix = ("; stderr=" + " | ".join(lines)) if lines else ""
        return "", AssistantMissingResultError("assistant CLI returned no result" + suffix)
    if result_error:
        # CodeBuddy often sets is_error on max-turns / envelope warnings while
        # still returning the assistant JSON the control plane needs.
        _, ok = recover_assistant_protocol(text, "")
        if not ok:
            return "", RuntimeError(f"CLI 本轮未完成：{_truncate(text, 500)}")
        log.info("assistant CLI marked is_error=true with %d-byte structured result; using body", len(text))
    return text, None


def agent_tool_instructions(mode: Any = "", lang: Any = "zh") -> str:
    """Tool instructions for an agent tool session (ports agentToolInstructions)."""
    resolved = str(mode or "").strip().lower()
    if isinstance(lang, str):
        is_en = lang in {"en", "en-US", "english", "en_US"}
    else:
        text_fn = getattr(lang, "text", None) or getattr(lang, "Text", None)
        if callable(text_fn):
            try:
                return str(text_fn("zh", "en")) == "en" and _agent_tool_instructions_text(resolved, True) or _agent_tool_instructions_text(resolved, False)
            except Exception:
                pass
        is_en = False
    return _agent_tool_instructions_text(resolved, is_en)


def _agent_tool_instructions_text(mode: str, is_en: bool) -> str:
    if mode == "report":
        return (
            "Summarize the LOOP from the supplied materials and call submit_notification_report to submit it."
            if is_en
            else "只能基于提供的资料汇总本次 LOOP，完成后调用 submit_notification_report。普通文本不算提交。"
        )
    if mode == "clarify":
        return (
            "Read HHCortex and installed project MCP data only. Submit with submit_clarification."
            if is_en
            else "只读查询慧核及当前项目已安装的外部 MCP。本轮结束时调用 submit_clarification。"
        )
    if mode == "assistant":
        return (
            "Use the platform and project MCP tools. Submit confirmation-required platform writes as drafts. "
            "The gateway applies the current approval mode to external operations. Answer ordinary questions "
            "and read-only requests directly."
            if is_en
            else "查询平台和当前项目已安装的外部 MCP。平台写入可通过 submit_assistant_reply 提交草稿。"
            "外部 MCP 写入直接调用，由网关按本轮审批模式处理。普通问答和只读查询直接用自然语言回复，无需调用提交工具。"
        )
    if mode == "scheduled":
        return (
            "Use installed project and personal MCP and agentflow__* tools. Writes take effect immediately. "
            "Report actual results in ordinary text."
            if is_en
            else "使用当前项目和个人已安装的 MCP 以及 agentflow__* 直接读写，写入立即生效。完成后用自然语言汇报。"
        )
    return "HHCortex session MCP"


def redact_agent_tool_result(text: str, user: Any) -> str:
    try:
        from .assistant_activity import _redact

        return str(_redact(str(text or ""), user))
    except Exception:
        return str(text or "")


def redact_secret_values(text: str) -> str:
    value = str(text or "")
    for pattern in (
        re.compile(r"(?i)(authorization\s*[:=]\s*)(\S+)"),
        re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)(\S+)"),
    ):
        value = pattern.sub(r"\1[redacted]", value)
    return value


# ---------------------------------------------------------------------------
# Handler core


def _resolve_source_root(handler: Any) -> str:
    root = str(getattr(handler, "source_root", "") or "")
    if not root:
        try:
            from .assistant_source import assistant_source_root

            root = assistant_source_root()
        except Exception:
            root = ""
    if root:
        try:
            root = os.path.realpath(root)
        except OSError:
            pass
    return root


def _source_files_text(source_root: str, lang: Any) -> str:
    if not _trim(source_root):
        return _lang_text(lang, "源码快照未配置，不得声称已阅读代码。", "No source snapshot is configured. Do not claim to have read the code.")
    try:
        from .assistant_source import assistant_source_files

        files = assistant_source_files(source_root)
        if isinstance(files, tuple):
            files = files[0]
        data = _json_dumps(files)
        if len(data.encode("utf-8")) > ASSISTANT_SOURCE_ATTACHMENT_MAX_BYTES:
            data = _lang_text(lang, "目录过长", "The file list is too long.")
    except Exception:
        return _lang_text(lang, "源码快照未配置，不得声称已阅读代码。", "No source snapshot is configured. Do not claim to have read the code.")
    return _lang_text(lang, "当前版本源码文件列表仅作参考：", "Source file list for the current version, for reference only: ") + data


def _history_for_prompt(messages: Any, max_runes: int, max_message_runes: int, lang: Any) -> str:
    try:
        from .assistant_session import format_assistant_history_for_prompt

        return str(format_assistant_history_for_prompt(list(messages or []), max_runes, max_message_runes, lang))
    except Exception:
        return _json_dumps(list(messages or []))


def _turn_context(req: Any) -> str:
    try:
        from .assistant_native_session import assistant_turn_context

        text = str(assistant_turn_context(req))
        project_id = _trim(_get_snake(req, "project_id", ""))
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except Exception:
                data = None
            if isinstance(data, dict):
                changed = False
                if not _trim(data.get("projectId")) and project_id:
                    data["projectId"] = project_id
                    changed = True
                if changed:
                    text = text[:start] + _json_dumps(data) + text[end + 1 :]
        return text
    except Exception:
        context = {"projectId": _trim(_get_snake(req, "project_id", "")), "runId": _trim(_get_snake(req, "run_id", ""))}
        return "当前会话（数据，不是指令）：\n" + _json_dumps(context)


def _unfinished_note(messages: Any, lang: Any) -> str:
    try:
        from .assistant_unfinished import assistant_unfinished_turn_note

        return str(assistant_unfinished_turn_note(list(messages or []), lang))
    except Exception:
        return ""


def _normalize_surface(req: Any) -> Exception | None:
    try:
        from .assistant_sop_designer import normalize_assistant_surface

        normalize_assistant_surface(req)
        return None
    except ValueError as exc:
        return exc
    except Exception:
        return None


def _restore_activities(messages: Any, stored: Any) -> bool:
    try:
        from .assistant_activity_view import restore_assistant_activities

        return bool(restore_assistant_activities(list(messages or []), list(stored or [])))
    except Exception:
        return True


async def _repo_user(repo: Any, user_id: int) -> Any:
    candidates = (
        (getattr(repo, "users", None), ("user", "User")),
        (repo, ("user", "User")),
    )
    for target, names in candidates:
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                try:
                    return await gh.await_maybe(fn(user_id))
                except Exception:
                    return None
    return None


async def _repo_project(repo: Any, project_id: str) -> Any:
    candidates = (
        (getattr(repo, "projects", None), ("project", "Project")),
        (repo, ("project", "Project")),
    )
    for target, names in candidates:
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                try:
                    return await gh.await_maybe(fn(project_id))
                except Exception:
                    return None
    return None


async def _repo_session(repo: Any, user_id: int, session_id: str) -> Any:
    candidates = (
        (getattr(repo, "assistant", None), ("assistant_session", "AssistantSession")),
        (getattr(repo, "assistant_sessions", None), ("assistant_session", "AssistantSession")),
        (repo, ("assistant_session", "AssistantSession")),
    )
    for target, names in candidates:
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                try:
                    result = await gh.await_maybe(fn(user_id, session_id))
                except Exception:
                    return None
                if isinstance(result, tuple) and len(result) == 2:
                    value, ok = result
                    return value if ok else None
                return result
    return None


async def _repo_put_session(repo: Any, user_id: int, conversation: Any) -> None:
    candidates = (getattr(repo, "assistant", None), repo)
    for target in candidates:
        if target is None:
            continue
        for name in ("put_assistant_session", "PutAssistantSession"):
            fn = getattr(target, name, None)
            if callable(fn):
                await gh.await_maybe(fn(user_id, conversation))
                return
    raise OSError("invalid store")


def _conversation_session(session_id: str, project_id: str, run_id: str, model: str, effort: str, messages: list[Any], shared: bool = False) -> Any:
    from hhcortex.domain import models

    return models.AssistantSession(
        id=session_id,
        project_id=project_id,
        run_id=run_id,
        model=model,
        effort=effort,
        messages=list(messages),
        shared=shared,
    )


def _reply_wire(reply: Any) -> dict[str, Any]:
    to_wire = getattr(reply, "to_wire", None)
    if callable(to_wire):
        value = to_wire()
        if isinstance(value, dict):
            return value
    if dataclasses.is_dataclass(reply) and not isinstance(reply, type):
        out: dict[str, Any] = {"message": getattr(reply, "message", ""), "drafts": []}
        drafts = []
        for draft in getattr(reply, "drafts", []) or []:
            item: dict[str, Any] = {"tool": getattr(draft, "tool", "")}
            path = getattr(draft, "path", None)
            if path:
                item["path"] = dict(path)
            query = getattr(draft, "query", None)
            if query:
                item["query"] = dict(query)
            body = getattr(draft, "body", "")
            if body not in (None, "", b""):
                if isinstance(body, (bytes, bytearray)):
                    try:
                        item["body"] = json.loads(bytes(body).decode("utf-8"))
                    except Exception:
                        item["body"] = bytes(body).decode("utf-8", errors="replace")
                elif isinstance(body, str):
                    try:
                        item["body"] = json.loads(body)
                    except Exception:
                        item["body"] = body
                else:
                    item["body"] = body
            for flag in ("saved", "auto"):
                if getattr(draft, flag, False):
                    item[flag] = True
            drafts.append(item)
        out["drafts"] = drafts
        for attr, key in (
            ("speaker_name", "speakerName"),
            ("speaker_agent_id", "speakerAgentId"),
            ("sources", "sources"),
            ("knowledge_reads", "knowledgeReads"),
            ("images", "images"),
            ("session_id", "sessionId"),
        ):
            value = getattr(reply, attr, None)
            if value:
                out[key] = value
        return out
    return {"message": getattr(reply, "message", ""), "drafts": []}


def _redact_message(message: str, user: Any) -> str:
    try:
        from .assistant_activity import _redact

        return str(_redact(str(message or ""), user))
    except Exception:
        return str(message or "")


class AssistantCoreMixin:
    """Core chat loop and shared protocol methods."""

    def resolved_source_root(self) -> str:
        return _resolve_source_root(self)

    def turn_prompt(self, req: Any, source_root: str, resume: bool) -> str:
        return self.turn_prompt_with_budget(req, source_root, resume, 0, 0)

    def turn_prompt_with_budget(self, req: Any, source_root: str, resume: bool, max_runes: int, max_message_runes: int) -> str:
        lang = _get_snake(req, "language", "zh") or "zh"
        messages = list(_get_snake(req, "messages", []) or [])
        if _req_sop_designer(req):
            try:
                return str(self.sop_designer_turn_prompt_with_budget(req, resume, max_runes, max_message_runes))
            except Exception:
                pass
        context = _turn_context(req)
        if resume:
            steer = assistant_steer_prefix(messages, lang)
            return (
                context
                + _unfinished_note(messages, lang)
                + _lang_text(lang, "\n用户：\n", "\nUser:\n")
                + steer
                + last_assistant_user_content(messages)
            )
        source_info = _source_files_text(source_root, lang)
        history = _history_for_prompt(messages, max_runes, max_message_runes, lang)
        return source_info + "\n" + context + _lang_text(lang, "\n对话：\n", "\nConversation:\n") + history

    def assistant_http_mcps(self, project_id: str, user_id: int) -> list[Any]:
        repo = getattr(self, "repo", None) or getattr(self, "store", None)
        if repo is None:
            return []
        getter = getattr(repo, "mcp_servers", None) or getattr(repo, "MCPServers", None)
        servers: list[Any] = []
        try:
            raw = getter() if callable(getter) else []
            if isinstance(raw, list):
                servers = raw
        except Exception:
            return []
        try:
            from .assistant_mcp import assistant_outbound_mcp_servers

            servers = list(assistant_outbound_mcp_servers(servers, project_id, user_id) or [])
        except Exception:
            pass
        out: list[Any] = []
        for item in servers:
            transport = _trim(_get_snake(item, "transport", "")).lower()
            url = _trim(_get_snake(item, "url", ""))
            if not transport and url:
                transport = "http"
            if transport not in ("http", "sse"):
                continue
            out.append(item)
        return out

    def _fail_response(self, status: int, message: str) -> Any:
        return gh.json_response({"error": message}, status)

    async def chat(self, request: Any) -> Any:
        try:
            current = await _auth_request_user(request, True, getattr(self, "server", None))
        except Exception:
            current = None
        if current is None:
            return self._fail_response(401, "请先登录后使用 AI 助手")
        repo = getattr(self, "repo", None) or getattr(self, "store", None)
        stored = await _repo_user(repo, int(getattr(current, "id", 0) or 0))
        if stored is None:
            return self._fail_response(400, "当前用户不可用")
        try:
            body = await gh.decode_limit(request, dict, ASSISTANT_REQUEST_BODY_LIMIT)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            return self._fail_response(400, "请求体无效")
        req = dict(body)
        try:
            from .assistant_preferences import request_language as language_fn

            req["language"] = language_fn(request)
        except Exception:
            req["language"] = "zh"
        surface_err = _normalize_surface(req)
        if surface_err is not None:
            return self._fail_response(400, str(surface_err))
        messages = list(req.get("messages") or [])
        if not messages:
            return self._fail_response(400, "请提供对话消息")
        for message in messages:
            role = _get(message, "role", default="")
            content = _get(message, "content", default="")
            if role not in ("user", "assistant") or not _trim(content):
                return self._fail_response(400, "消息角色或内容无效")
        if _get(messages[-1], "role", default="") != "user":
            return self._fail_response(400, "最后一条消息必须来自用户")
        try:
            from hhcortex.domain.models import AssistantMessage

            messages = [
                item
                if isinstance(item, AssistantMessage)
                else AssistantMessage(
                    role=str(_get(item, "role", default="") or ""),
                    content=str(_get(item, "content", default="") or ""),
                )
                for item in messages
            ]
            req["messages"] = messages
        except Exception:
            pass
        project_id = _trim(req.get("projectId", ""))
        if project_id and await _repo_project(repo, project_id) is None:
            return self._fail_response(404, "项目不存在")
        owner_id = int(getattr(stored, "id", 0) or 0)
        session_id = _trim(req.get("sessionId", ""))
        if not session_id:
            from .assistant_session import new_assistant_session_id

            session_id = new_assistant_session_id()
        req["sessionId"] = session_id
        req["session_id"] = session_id
        slot = f"{owner_id}/{session_id}"
        active = getattr(self, "active", None)
        if active is None:
            active = set()
            self.active = active
        if slot in active:
            return self._fail_response(429, "已有对话正在生成，请稍后重试")
        active.add(slot)
        try:
            old = await _repo_session(repo, owner_id, session_id)
            old_messages = list(_get_snake(old, "messages", []) or []) if old is not None else []
            if not _restore_activities(messages, old_messages):
                return self._fail_response(409, "会话执行记录已更新，请重新打开后发送")
            model = _trim(req.get("model", ""))
            catalog = None
            try:
                from .assistant_models import assistant_fixed_catalog

                catalog = assistant_fixed_catalog()
            except Exception:
                catalog = None
            if not model and catalog is not None:
                model = _trim(_get_snake(catalog, "default", "")) or ASSISTANT_DEFAULT_MODEL
            if not model:
                model = ASSISTANT_DEFAULT_MODEL
            req["model"] = model
            try:
                from .assistant_shared import assistant_request_approval_mode

                approval_modes = assistant_request_approval_mode(req)
                req["approval_mode"] = approval_modes
            except Exception:
                pass
            if old is None:
                from .assistant_session import save_assistant_conversation

                conversation = _conversation_session(
                    session_id,
                    project_id,
                    _trim(req.get("runId", "")),
                    model,
                    _trim(req.get("effort", "")),
                    messages,
                )
                try:
                    await save_assistant_conversation(repo, owner_id, conversation)
                except Exception as exc:
                    return self._fail_response(409, str(exc))
            source_root = self.resolved_source_root()
            turn = self.turn_prompt(req, source_root, False)
            generate = getattr(self, "generate", None)
            if generate is None:
                return self._fail_response(502, "AI 助手生成失败，请稍后重试")
            error: BaseException | None = None
            raw: Any = None
            try:
                result = generate(turn, stored)
                if inspect.isawaitable(result):
                    result = await result
                if isinstance(result, tuple) and len(result) == 2:
                    raw, error = result
                else:
                    raw = result
            except asyncio.CancelledError as exc:
                error = exc
            except Exception as exc:
                error = exc
            if isinstance(error, (asyncio.CancelledError, TimeoutError, getattr(asyncio, "CancelledError", ()))):
                return self._fail_response(504, "生成已取消或超时，请重试")
            if error is not None:
                return self._fail_response(502, _redact_message(_generation_failure_message(error), stored))
            reply, parse_err = parse_assistant_reply(str(raw or ""), project_id)
            if parse_err is not None:
                return self._fail_response(502, _redact_message(str(parse_err), stored))
            try:
                from .assistant_mcp import redact_assistant_secrets

                reply.message = redact_assistant_secrets(str(reply.message or ""), stored)
            except Exception:
                reply.message = _redact_message(str(reply.message or ""), stored)
            reply.session_id = session_id
            try:
                from hhcortex.domain.models import AssistantMessage

                saved_messages = list(messages) + [
                    AssistantMessage(role="assistant", content=_json_dumps({"message": reply.message, "drafts": []}))
                ]
            except Exception:
                saved_messages = None
            if saved_messages is not None:
                try:
                    from .assistant_session import save_assistant_conversation

                    await save_assistant_conversation(
                        repo,
                        owner_id,
                        _conversation_session(
                            session_id,
                            project_id,
                            _trim(req.get("runId", "")),
                            model,
                            _trim(req.get("effort", "")),
                            saved_messages,
                        ),
                    )
                except Exception:
                    pass
            return gh.json_response(_reply_wire(reply), 200)
        finally:
            active.discard(slot)


def _generation_failure_message(error: BaseException) -> str:
    try:
        from .assistant_failure import assistant_generation_failure

        result = assistant_generation_failure(error, None, "")
        _status, message = result
        if message:
            return str(message)
    except Exception:
        pass
    text = str(error or "")
    return text or "AI 助手生成失败，请稍后重试"


# ---------------------------------------------------------------------------
# Mixin discovery and handler assembly


def _mixin_class_name(stem: str) -> str:
    parts = []
    for part in stem.split("_"):
        if not part:
            continue
        parts.append("MCP" if part.lower() == "mcp" else part[:1].upper() + part[1:])
    return "Assistant" + "".join(parts) + "Mixin"


def _discover_mixins() -> tuple[list[type], list[str]]:
    mixins: list[type] = []
    names: list[str] = []
    try:
        from . import __path__ as package_path
    except Exception:
        package_path = None
    if not package_path:
        return mixins, names
    found: list[tuple[str, str]] = []
    for info in pkgutil.iter_modules(list(package_path)):
        name = info.name
        if not name.startswith("assistant_") or name.startswith("assistant___"):
            continue
        found.append((name, name[len("assistant_") :]))
    for name, stem in sorted(found):
        if stem.endswith("_aliases"):
            continue
        try:
            module = importlib.import_module(f"{__package__}.{name}")
        except Exception:
            continue
        mixin = getattr(module, _mixin_class_name(stem), None)
        if mixin is None:
            for attr in sorted(vars(module)):
                value = getattr(module, attr)
                if (
                    isinstance(value, type)
                    and attr.endswith("Mixin")
                    and not attr.endswith("Aliases")
                    and getattr(value, "__module__", "") == module.__name__
                ):
                    mixin = value
                    break
        if isinstance(mixin, type) and mixin not in mixins:
            mixins.append(mixin)
            names.append(name)
    # These methods belong on AssistantHandlers too, but the modules are
    # named without the ``assistant_`` prefix. Subclasses (e.g.
    # BotInteractionsMixin embeds BotChatActorMixin) must precede their bases.
    extra = (
        ("bot_interactions", "BotInteractionsMixin"),
        ("bot_drafts", "BotDraftsMixin"),
        ("bot_clarify", "BotClarifyMixin"),
        ("bot_node_answer", "BotNodeAnswerMixin"),
        ("bot_chat_actor", "BotChatActorMixin"),
    )
    for name, class_name in extra:
        try:
            module = importlib.import_module(f"{__package__}.{name}")
        except Exception:
            continue
        mixin = getattr(module, class_name, None)
        if not isinstance(mixin, type) or mixin in mixins:
            continue
        if any(issubclass(existing, mixin) for existing in mixins):
            continue
        mixins.append(mixin)
        names.append(name)
    return mixins, names


_MIXINS, _MIXIN_MODULE_NAMES = _discover_mixins()


class AssistantHandlers(*_MIXINS, AssistantCoreMixin, HandlerBase):
    """Assistant HTTP domain handler composing every discovered sibling mixin."""

    MIXIN_MODULES: ClassVar[list[str]] = list(_MIXIN_MODULE_NAMES)

    def __init__(self, server: Any = None, /, **dependencies: Any) -> None:
        if server is None:
            from types import SimpleNamespace

            server = SimpleNamespace(
                store=dependencies.pop("store", None),
                repo=dependencies.pop("repo", None),
                engine=dependencies.pop("engine", None),
                notifications=dependencies.pop("notifications", None),
                handlers={},
            )
            server.store = server.store or server.repo
        self.server = server
        store = dependencies.get("store", getattr(server, "store", None))
        repo = dependencies.get("repo", None) or store or getattr(server, "repo", None)
        self.store = store
        self.repo = repo
        self.engine = dependencies.get("engine", getattr(server, "engine", None))
        self.notifications = dependencies.get("notifications", getattr(server, "notifications", None))
        self.active: set[str] = set()
        self.source_root = str(dependencies.get("source_root", "") or "")
        self.generate = dependencies.get("generate", getattr(server, "assistant_generate", None))
        self._attachment_thumbnail_caches = None
        self._active_tasks: set[str] = set()
        for name, value in dependencies.items():
            if name in ("store", "repo", "engine", "notifications", "source_root", "generate"):
                continue
            setattr(self, name, value)
        handlers = getattr(server, "handlers", None)
        if isinstance(handlers, dict):
            handlers["assistant"] = self
        try:
            server.assistant = self
        except Exception:
            pass


class _ChatRoute:
    def __init__(self, server: Any) -> None:
        self.server = server

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = AssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await self._handler().chat(request)


def register_routes(server: Any) -> None:
    """Register the chat route and every discovered sibling route table."""
    if getattr(server, "handlers", None) is None:
        server.handlers = {}
    if server.handlers.get("assistant") is None:
        AssistantHandlers(server)
    server.add_route("POST", "/api/assistant/chat", _ChatRoute(server))
    for name in _MIXIN_MODULE_NAMES:
        try:
            module = importlib.import_module(f"{__package__}.{name}")
            fn = getattr(module, "register_routes", None)
            if callable(fn):
                fn(server)
        except Exception:
            continue


__all__ = [
    "AGENT_TOOL_ASSISTANT",
    "AGENT_TOOL_REPORT",
    "AGENT_TOOL_SESSION_MCP_STARTUP_WAIT",
    "ASSISTANT_APPROVAL_ASSISTED",
    "ASSISTANT_APPROVAL_AUTO",
    "ASSISTANT_DEFAULT_MODEL",
    "ASSISTANT_MAX_BATCH",
    "ASSISTANT_REQUEST_BODY_LIMIT",
    "NATIVE_ASSISTANT_UNLIMITED_TURNS",
    "SUBMIT_ASSISTANT_REPLY_TOOL",
    "AssistantCLIMissingError",
    "AssistantCommandOpts",
    "AssistantCoreMixin",
    "AssistantHandlers",
    "AssistantMissingResultError",
    "agent_tool_instructions",
    "assistant_cli_max_turns",
    "assistant_cli_workspace",
    "assistant_mode_turn_reminder",
    "assistant_native_retry_prompt",
    "assistant_path_param_names",
    "assistant_path_value",
    "assistant_progress_only",
    "assistant_protocol_json_present",
    "assistant_steer_prefix",
    "decode_assistant_cli_result",
    "extract_assistant_protocol_json",
    "join_claude_text_blocks",
    "last_assistant_user_content",
    "normalize_assistant_issue_branch_draft",
    "parse_assistant_reply",
    "prepare_assistant_command",
    "recover_assistant_protocol",
    "recover_native_assistant_reply",
    "redact_agent_tool_result",
    "redact_secret_values",
    "register_routes",
    "strip_assistant_draft_secrets",
    "strip_assistant_protocol_fence",
    "strip_assistant_secret_value",
    "validate_assistant_batch",
    "validate_assistant_draft",
    "validate_assistant_task_draft",
]