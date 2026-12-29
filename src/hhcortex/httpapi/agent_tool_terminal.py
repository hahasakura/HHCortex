"""Terminal session tools and argument validation."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from hhcortex import locale
from hhcortex.domain.models import AINotificationContent, ClarificationQuestion
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.agent_tool_language import (
    SUBMIT_ASSISTANT_REPLY_TOOL,
    SUBMIT_CLARIFICATION_TOOL,
    SUBMIT_NOTIFICATION_REPORT_TOOL,
)

AGENT_TOOL_MAX_QUESTIONS = 12
AGENT_TOOL_MAX_OPTIONS = 10
AGENT_TOOL_MAX_QUESTION_LEN = 500
AGENT_TOOL_MAX_OPTION_LEN = 200
AGENT_TOOL_MAX_SUMMARY_LEN = 4000
AGENT_TOOL_MAX_MESSAGE_LEN = 20000
AGENT_TOOL_MAX_PAYLOAD = 256 << 10
AGENT_TOOL_MAX_DRAFTS = 1
AGENT_MAX_BATCH = 1
agentToolMaxQuestions = AGENT_TOOL_MAX_QUESTIONS
agentToolMaxOptions = AGENT_TOOL_MAX_OPTIONS
agentToolMaxQuestionLen = AGENT_TOOL_MAX_QUESTION_LEN
agentToolMaxOptionLen = AGENT_TOOL_MAX_OPTION_LEN
agentToolMaxSummaryLen = AGENT_TOOL_MAX_SUMMARY_LEN
agentToolMaxMessageLen = AGENT_TOOL_MAX_MESSAGE_LEN
agentToolMaxPayload = AGENT_TOOL_MAX_PAYLOAD
agentToolMaxDrafts = AGENT_TOOL_MAX_DRAFTS
assistantMaxBatch = AGENT_MAX_BATCH

submitClarificationTool = SUBMIT_CLARIFICATION_TOOL
submitAssistantReplyTool = SUBMIT_ASSISTANT_REPLY_TOOL
submitNotificationReportTool = SUBMIT_NOTIFICATION_REPORT_TOOL


def _lang_text(lang: Any, zh: str, en: str) -> str:
    return locale.text(str(lang or "zh"), zh, en)


def _sorted_marshal(value: Any) -> str:
    def sort_value(item: Any) -> Any:
        if isinstance(item, dict):
            return {str(key): sort_value(item[key]) for key in sorted(item.keys(), key=str)}
        if isinstance(item, (list, tuple)):
            return [sort_value(entry) for entry in item]
        return item

    return gh.go_json_marshal(sort_value(value))


def _exec_attr(exec_mode: Any, *names: str, default: Any = False) -> Any:
    if exec_mode is None:
        return default
    if isinstance(exec_mode, dict):
        for name in names:
            if name in exec_mode:
                return exec_mode[name]
        return default
    for name in names:
        if hasattr(exec_mode, name):
            return getattr(exec_mode, name)
    return default


def _truncate_runes(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit]


def _schema_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return _sorted_marshal(value).encode("utf-8")


def submit_assistant_reply_description(exec_mode: Any) -> str:
    review_writes = bool(_exec_attr(exec_mode, "review_writes", "ReviewWrites"))
    auto_write = bool(_exec_attr(exec_mode, "auto_write", "AutoWrite"))
    confirm_dangerous = bool(_exec_attr(exec_mode, "confirm_dangerous", "ConfirmDangerous"))
    if review_writes:
        return (
            "本工具仅用于提交待确认写入草稿，成功后立即结束本轮。当前为帮我批准模式，平台写入工具直接调用并由独立 AI "
            "审查后直接决定放行或拒绝，无需人工审批；不要调用本工具，完成操作或收到拒绝后直接用自然语言向用户汇总结果"
            "或说明原因。"
        )
    if auto_write and not confirm_dangerous:
        return (
            "本工具仅用于提交待确认写入草稿，成功后立即结束本轮。当前为完全权限模式，平台写入工具已授权直接调用执行；"
            "完成全部操作后用自然语言汇总实际结果，不要调用本工具，不接受空 drafts 或进度占位回复。"
        )
    if auto_write and confirm_dangerous:
        return (
            "仅用本工具提交待确认写入草稿，成功后立即结束本轮。保存类平台写入工具直接调用即生效；只有被平台拦截的危险写入"
            "（删除/发布/派发/启动）才放入 drafts（每轮最多 1 个，附完整参数，删除类需先自查引用并携带目标 id）供用户确认。"
            "message 汇总实际结果和待确认操作。不接受空 drafts 或进度占位回复；其余情况用自然语言回复并继续完成用户请求。"
        )
    return (
        "仅用本工具提交待确认写入草稿，成功后立即结束本轮。需要写入平台时把操作放入 drafts（每轮最多 1 个草稿，提交删除类"
        "操作前先用只读工具检查引用依赖），用户确认后才会执行。message 说明实际查询结果和待确认操作。不接受空 drafts 或"
        "进度占位回复；普通问答和只读查询用自然语言回复。提交草稿前用 workbench_tool_schema 查询该操作的准确参数，并提供 "
        "body/path/query 包装。"
    )


def submit_clarification_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "questions", "ready"],
        "properties": {
            "summary": {"type": "string", "description": "面向用户的简短分析结论"},
            "questions": {
                "type": "array",
                "maxItems": AGENT_TOOL_MAX_QUESTIONS,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "question", "options", "multiSelect"],
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "question": {"type": "string", "minLength": 1},
                        "options": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                            "maxItems": AGENT_TOOL_MAX_OPTIONS,
                        },
                        "multiSelect": {"type": "boolean"},
                        "freeText": {
                            "type": "boolean",
                            "description": "开放填写题设为 true 且 options=[]；默认是选择题，options 至少提供两个不同的可操作选项",
                        },
                    },
                },
            },
            "ready": {
                "type": "boolean",
                "description": "本需求自身的范围已经足够开工时为 true，并在 summary 给出澄清结论",
            },
        },
    }


def _assistant_write_operations() -> dict[str, Any]:
    try:
        from hhcortex.application.operations import public_operations

        return {op.name: op for op in public_operations() if not op.read_only}
    except Exception:
        return {}


def assistant_write_tool_name_list() -> list[str]:
    return sorted(_assistant_write_operations().keys())


def _assistant_proposal_schema() -> dict[str, Any]:
    try:
        from hhcortex.httpapi.assistant_proposals import assistant_proposal_schema

        return assistant_proposal_schema()
    except Exception:
        return {"type": "object", "additionalProperties": True}


def submit_assistant_reply_schema(exec_mode: Any) -> dict[str, Any]:
    names = assistant_write_tool_name_list()
    tool_schema: dict[str, Any] = {
        "type": "string",
        "description": "必填：本草稿要执行的写入工具名称，如 issues_save、issues_dispatch；不要省略，不带 mcp__ 前缀",
    }
    if names:
        ordered: list[str] = []
        seen: set[str] = set()
        for name in names:
            if name in seen:
                continue
            seen.add(name)
            ordered.append(name)
        if "assistant_tasks_save" not in seen:
            ordered.append("assistant_tasks_save")
        ordered.sort()
        tool_schema["enum"] = ordered
    draft: dict[str, Any] = {
        "tool": tool_schema,
        "path": {"type": "object"},
        "query": {"type": "object"},
        "body": {},
    }
    if not bool(_exec_attr(exec_mode, "auto_write", "AutoWrite")):
        draft["proposal"] = _assistant_proposal_schema()
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["message", "drafts"],
        "properties": {
            "message": {"type": "string", "description": "展示给用户的 Markdown 文本"},
            "drafts": {
                "type": "array",
                "minItems": 1,
                "maxItems": AGENT_TOOL_MAX_DRAFTS,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["tool"],
                    "properties": draft,
                },
            },
        },
    }


def terminal_tool_descriptors(mode: Any, exec_mode: Any) -> list[Any]:
    from hhcortex.httpapi.agent_tool_catalog import AgentToolDescriptor

    mode_name = getattr(mode, "value", mode)
    if mode_name == "report":
        schema = _schema_bytes(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["body"],
                "properties": {
                    "title": {"type": "string", "maxLength": 200},
                    "summary": {"type": "string", "maxLength": 4000},
                    "body": {"type": "string", "minLength": 1, "maxLength": 20000},
                },
            }
        )
        description = (
            "提交本次 LOOP 的整体成果报告。body 必填，可使用 Markdown；只汇总已提供的资料。"
            "校验失败时修正参数重新提交，成功后本轮结束。"
        )
        return [
            AgentToolDescriptor(
                name=SUBMIT_NOTIFICATION_REPORT_TOOL,
                description=description,
                input_schema=schema,
                kind="terminal",
                terminal=True,
                upstream_name=SUBMIT_NOTIFICATION_REPORT_TOOL,
            )
        ]
    if mode_name == "clarify":
        schema = _schema_bytes(submit_clarification_schema())
        description = (
            "调用本工具提交本轮澄清结论。ready=true 时提供 summary；否则必须提供具体问题，不能只在 summary 里描述缺口。"
            "选择题提供至少两个不同的 options；需要用户填写路径、数量等内容时设 freeText=true、options=[]。校验失败时修正"
            "参数重新调用，提交成功才结束本轮。"
        )
        return [
            AgentToolDescriptor(
                name=SUBMIT_CLARIFICATION_TOOL,
                description=description,
                input_schema=schema,
                kind="terminal",
                terminal=True,
                upstream_name=SUBMIT_CLARIFICATION_TOOL,
            )
        ]
    if mode_name == "assistant":
        schema = _schema_bytes(submit_assistant_reply_schema(exec_mode))
        description = submit_assistant_reply_description(exec_mode)
        return [
            AgentToolDescriptor(
                name=SUBMIT_ASSISTANT_REPLY_TOOL,
                description=description,
                input_schema=schema,
                kind="terminal",
                terminal=True,
                upstream_name=SUBMIT_ASSISTANT_REPLY_TOOL,
            )
        ]
    return []


@dataclass
class ClarifyModelResult:
    summary: str = ""
    questions: list[ClarificationQuestion] = field(default_factory=list)
    ready: bool = False
    raw: dict[str, Any] | None = None

    @property
    def Summary(self) -> str:
        return self.summary

    @property
    def Questions(self) -> list[ClarificationQuestion]:
        return self.questions

    @property
    def Ready(self) -> bool:
        return self.ready


@dataclass
class AssistantDraft:
    tool: str = ""
    path: dict[str, Any] | None = None
    query: dict[str, Any] | None = None
    body: Any = ""
    saved: bool = False
    auto: bool = False
    warnings: list[str] = field(default_factory=list)
    save_error: str = ""
    result: str = ""
    review: Any = None
    proposal: Any = None
    decision: str = ""

    @property
    def Tool(self) -> str:
        return self.tool

    @property
    def Path(self) -> dict[str, Any] | None:
        return self.path

    @property
    def Query(self) -> dict[str, Any] | None:
        return self.query

    @property
    def Body(self) -> Any:
        return self.body

    @property
    def Proposal(self) -> Any:
        return self.proposal


@dataclass
class AssistantReply:
    message: str = ""
    drafts: list[AssistantDraft] = field(default_factory=list)
    speaker_name: str = ""
    speaker_agent_id: str = ""
    sources: list[Any] = field(default_factory=list)
    knowledge_reads: list[Any] = field(default_factory=list)
    images: list[Any] = field(default_factory=list)
    session_id: str = ""

    @property
    def Message(self) -> str:
        return self.message

    @property
    def Drafts(self) -> list[AssistantDraft]:
        return self.drafts


# ---------------------------------------------------------------------------
# JSON input helpers


def _raw_bytes(raw: Any) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, str):
        return raw.encode("utf-8")
    if raw is None:
        return b""
    try:
        return json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return str(raw).encode("utf-8")


def _load_json(raw: Any) -> Any:
    data = _raw_bytes(raw)
    if not data.strip():
        raise ValueError("unexpected end of JSON input")
    return json.loads(data.decode("utf-8"))


def reject_oversized_agent_tool_payload(raw: Any) -> None:
    if len(_raw_bytes(raw)) > AGENT_TOOL_MAX_PAYLOAD:
        raise ValueError("工具参数过大")


def json_has_key(raw: Any, key: str) -> bool:
    try:
        obj = json.loads(_raw_bytes(raw).decode("utf-8"))
    except (TypeError, ValueError):
        return False
    return isinstance(obj, dict) and key in obj


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ValueError("invalid string value")


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError("invalid boolean value")


def _parse_question(item: Any) -> ClarificationQuestion:
    if not isinstance(item, dict):
        raise ValueError("invalid clarification question")
    options_raw = item.get("options", [])
    if options_raw is None:
        options_raw = []
    if not isinstance(options_raw, list) or any(not isinstance(opt, str) for opt in options_raw):
        raise ValueError("invalid clarification question options")
    return ClarificationQuestion(
        id=_as_str(item.get("id", "")),
        question=_as_str(item.get("question", "")),
        options=list(options_raw),
        multi_select=_as_bool(item.get("multiSelect", item.get("multi_select", False))),
        free_text=_as_bool(item.get("freeText", item.get("free_text", False))),
    )


def sanitize_clarification_questions(items: list[Any]) -> list[ClarificationQuestion]:
    out: list[ClarificationQuestion] = []
    for raw in items:
        if isinstance(raw, ClarificationQuestion):
            question = ClarificationQuestion(
                id=raw.id,
                question=raw.question,
                options=list(raw.options or []),
                multi_select=raw.multi_select,
                free_text=raw.free_text,
            )
        else:
            question = raw
        question.id = (question.id or "").strip()
        question.question = (question.question or "").strip()
        opts: list[str] = []
        for opt in question.options or []:
            opt = (opt or "").strip()
            if not opt:
                continue
            if len(opt) > AGENT_TOOL_MAX_OPTION_LEN:
                opt = _truncate_runes(opt, AGENT_TOOL_MAX_OPTION_LEN)
            opts.append(opt)
        question.options = opts
        if not question.id and not question.question and not question.options:
            continue
        out.append(question)
    return out


def validate_submit_clarification(lang: Any, result: ClarifyModelResult) -> None:
    summary = (result.summary or "").strip()
    if summary:
        if result.ready:
            return
    elif result.ready:
        raise ValueError(_lang_text(lang, "ready 结论缺少 summary", "A ready result requires summary."))
    if not result.questions:
        raise ValueError(
            _lang_text(
                lang,
                "ready=false 时 questions 至少需要一个具体问题，不能只提交 summary。请补齐问题及选项后重新调用 "
                "submit_clarification；开放填写题使用 freeText=true、options=[]",
                "With ready=false, include at least one specific question. Add the questions and options and call "
                "submit_clarification again. For open answers, use freeText=true and options=[].",
            )
        )
    seen: set[str] = set()
    for q in result.questions:
        ident = (q.id or "").strip()
        if not ident:
            raise ValueError(_lang_text(lang, "问题缺少 id", "A question is missing its id."))
        if ident in seen:
            raise ValueError(_lang_text(lang, "问题 id 重复: %s", "Duplicate question id: %s") % ident)
        seen.add(ident)
        if not (q.question or "").strip():
            raise ValueError(_lang_text(lang, "问题文本为空", "Question text is empty."))
        if len(q.question) > AGENT_TOOL_MAX_QUESTION_LEN:
            raise ValueError(_lang_text(lang, "问题过长", "A question is too long."))
        options = list(q.options or [])
        if len(options) > AGENT_TOOL_MAX_OPTIONS:
            raise ValueError(_lang_text(lang, "单个问题选项过多", "A question contains too many options."))
        if q.free_text:
            if options or q.multi_select:
                raise ValueError(
                    _lang_text(
                        lang,
                        "问题 %s：freeText=true 的填写题应使用 options=[]、multiSelect=false",
                        "Question %s: with freeText=true, use options=[] and multiSelect=false.",
                    )
                    % ident
                )
        else:
            distinct = {opt.strip() for opt in options if opt and opt.strip()}
            if len(distinct) < 2:
                raise ValueError(
                    _lang_text(
                        lang,
                        "问题 %s：选择题 options 至少需要两个不同的选项，请补齐后重新调用 submit_clarification；"
                        "开放填写题使用 freeText=true、options=[]",
                        "Question %s: provide at least two distinct options and call submit_clarification again. "
                        "For an open answer, use freeText=true and options=[].",
                    )
                    % ident
                )
    if len(result.questions) > AGENT_TOOL_MAX_QUESTIONS:
        raise ValueError(
            _lang_text(lang, "问题数量超过 %d", "The result exceeds %d questions.") % AGENT_TOOL_MAX_QUESTIONS
        )


def parse_submit_clarification_args(lang: Any, raw: Any) -> ClarifyModelResult:
    reject_oversized_agent_tool_payload(raw)
    if json_has_key(raw, "mcpCalls"):
        raise ValueError(
            _lang_text(lang, "submit_clarification 不接受 mcpCalls", "submit_clarification does not accept mcpCalls.")
        )
    try:
        decoded = _load_json(raw)
    except (TypeError, ValueError) as exc:
        prefix = _lang_text(lang, "submit_clarification 参数无效: %s", "Invalid submit_clarification arguments: %s")
        raise ValueError(prefix % exc) from exc
    if decoded is None:
        decoded = {}
    if not isinstance(decoded, dict):
        prefix = _lang_text(lang, "submit_clarification 参数无效: %s", "Invalid submit_clarification arguments: %s")
        raise ValueError(prefix % "json: cannot unmarshal into Go value of type struct")
    try:
        summary = _as_str(decoded.get("summary", ""))
        ready = _as_bool(decoded.get("ready", False))
        questions_raw = decoded.get("questions", [])
        if questions_raw is None:
            questions_raw = []
        if not isinstance(questions_raw, list):
            raise ValueError("invalid clarification questions")
        questions = [_parse_question(item) for item in questions_raw]
    except ValueError as exc:
        prefix = _lang_text(lang, "submit_clarification 参数无效: %s", "Invalid submit_clarification arguments: %s")
        raise ValueError(prefix % exc) from exc
    result = ClarifyModelResult(
        summary=summary.strip(),
        questions=sanitize_clarification_questions(questions),
        ready=ready,
    )
    if len(result.summary) > AGENT_TOOL_MAX_SUMMARY_LEN:
        result.summary = _truncate_runes(result.summary, AGENT_TOOL_MAX_SUMMARY_LEN)
    validate_submit_clarification(lang, result)
    result.raw = {
        "summary": result.summary,
        "questions": [q.to_wire() for q in result.questions],
        "ready": result.ready,
    }
    return result


def _draft_from_obj(item: Any) -> AssistantDraft:
    if isinstance(item, AssistantDraft):
        return item
    if not isinstance(item, dict):
        raise ValueError("invalid draft")
    body = item.get("body", "")
    if body is None:
        body = ""
    if not isinstance(body, str) and not isinstance(body, (bytes, bytearray)) and not isinstance(body, (dict, list)):
        # JSON scalar bodies are allowed; keep the raw JSON text.
        body = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(body, (dict, list)):
        body = _sorted_marshal(body)
    elif isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", errors="replace")
    path = item.get("path")
    if path is not None and not isinstance(path, dict):
        raise ValueError("invalid draft path")
    query = item.get("query")
    if query is not None and not isinstance(query, dict):
        raise ValueError("invalid draft query")
    return AssistantDraft(
        tool=_as_str(item.get("tool", "")),
        path=dict(path) if path else None,
        query=dict(query) if query else None,
        body=body,
        saved=_as_bool(item.get("saved", False)),
        auto=_as_bool(item.get("auto", False)),
        warnings=list(item.get("warnings") or []),
        save_error=_as_str(item.get("saveError", item.get("save_error", ""))),
        review=item.get("review"),
        proposal=item.get("proposal"),
        decision=_as_str(item.get("decision", "")),
    )


def _parse_reply_post(raw: Any, payload: dict[str, Any]) -> AssistantReply:
    drafts_raw = payload.get("drafts", [])
    if drafts_raw is None:
        drafts_raw = []
    if not isinstance(drafts_raw, list):
        raise ValueError("invalid drafts")
    drafts = [_draft_from_obj(item) for item in drafts_raw]
    reply = AssistantReply(
        message=_as_str(payload.get("message", "")),
        drafts=drafts,
        speaker_name=_as_str(payload.get("speakerName", "")),
        speaker_agent_id=_as_str(payload.get("speakerAgentId", "")),
        sources=list(payload.get("sources") or []),
        knowledge_reads=list(payload.get("knowledgeReads") or []),
        images=list(payload.get("images") or []),
        session_id=_as_str(payload.get("sessionId", "")),
    )
    return reply


def validate_assistant_batch(reply: AssistantReply) -> None:
    count = len(reply.drafts)
    if count > AGENT_MAX_BATCH:
        raise ValueError(
            f"drafts 每轮最多 {AGENT_MAX_BATCH} 个，当前 {count} 个；每轮只提交 1 个草稿，其余步骤在用户确认后继续"
        )


def _assistant_path_param_names(path: str) -> list[str]:
    names: list[str] = []
    rest = path or ""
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


def _go_sprint(value: Any) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return _sorted_marshal(value)
    return str(value)


def _assistant_path_value(values: dict[str, Any] | None, name: str) -> str:
    if not values:
        return ""
    if name not in values or values[name] is None:
        return ""
    return _go_sprint(values[name]).strip()


def _body_dict(body: Any) -> dict[str, Any] | None:
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    else:
        return None
    if not text.strip():
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _assistant_draft_ref_id(draft: AssistantDraft) -> str:
    for value in (
        _assistant_path_value(draft.path, "id"),
        _assistant_path_value(draft.query, "id"),
        _assistant_path_value(draft.path, "workflowId"),
        _assistant_path_value(draft.query, "workflowId"),
    ):
        if value:
            return value
    obj = _body_dict(draft.body)
    if obj is None:
        return ""
    for key in ("id", "workflowId"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _strip_secret_value(value: Any) -> None:
    if isinstance(value, dict):
        for key in list(value.keys()):
            nested = value[key]
            lower = str(key).strip().lower()
            if (
                lower == "gittoken"
                or lower == "git_token"
                or "apikey" in lower
                or "api_key" in lower
                or lower == "token"
                or lower == "secret"
                or lower == "password"
                or lower == "authorization"
            ):
                del value[key]
                continue
            if lower == "headers":
                if isinstance(nested, dict):
                    for header in list(nested.keys()):
                        if str(header).lower() == "authorization":
                            del nested[header]
                continue
            _strip_secret_value(nested)
    elif isinstance(value, list):
        for nested in value:
            _strip_secret_value(nested)


def strip_assistant_draft_secrets(tool: str, body: Any) -> Any:
    if not body:
        return body
    if tool not in (
        "projects_save",
        "repositories_save",
        "mcp_servers_save",
        "mcp_servers_import",
        "sync_config_save",
    ):
        return body
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    else:
        value = body
        _strip_secret_value(value)
        return _sorted_marshal(value)
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return body
    _strip_secret_value(value)
    return _sorted_marshal(value)


def normalize_assistant_issue_branch_draft(tool: str, body: Any) -> Any:
    if not body or tool not in ("issues_save", "issues_import_tapd"):
        return body
    obj = _body_dict(body)
    if obj is None:
        return body

    def generic(value: Any) -> bool:
        text = value.strip() if isinstance(value, str) else None
        return text in ("master", "main")

    changed = False
    if generic(obj.get("baseBranch")):
        obj["baseBranch"] = ""
        changed = True
    branches = obj.get("repositoryBranches")
    if isinstance(branches, dict):
        for ident in list(branches.keys()):
            if generic(branches.get(ident)):
                del branches[ident]
                changed = True
    if not changed:
        body_text = body if isinstance(body, str) else bytes(body).decode("utf-8", errors="replace")
        return body_text
    return _sorted_marshal(obj)


def _validate_assistant_task_draft(body: Any, project_id: str) -> None:
    obj = _body_dict(body)
    if obj is None:
        raise ValueError("invalid assistant task")
    name = _as_str(obj.get("name", ""))
    prompt = _as_str(obj.get("prompt", ""))
    if not name.strip() or not prompt.strip():
        raise ValueError("invalid assistant task")
    cron = _as_str(obj.get("cron", "")).strip()
    if cron:
        try:
            from hhcortex.httpapi.assistant_cron import parse_assistant_cron

            parse_assistant_cron(cron)
        except Exception as exc:
            raise ValueError("invalid assistant task") from exc
    else:
        try:
            interval = int(obj.get("intervalSec", obj.get("interval_sec", 0)) or 0)
        except (TypeError, ValueError):
            interval = 0
        if interval < 60:
            raise ValueError("invalid assistant task")
    task_project = _as_str(obj.get("projectId", "")).strip()
    if not task_project:
        raise ValueError("invalid assistant task")
    if project_id and task_project != project_id:
        raise ValueError("invalid draft scope")


def validate_assistant_draft(draft: AssistantDraft, project_id: str) -> None:
    draft.tool = (draft.tool or "").strip()
    if not draft.tool:
        raise ValueError(
            "drafts 中每个草稿都必须提供 tool 字段，例如 tool=issues_save 或 tool=issues_dispatch；同时保留对应的 body/path/query 参数"
        )
    try:
        from hhcortex.httpapi.assistant_proposals import validate_assistant_proposal

        validate_assistant_proposal(draft)
    except ValueError:
        raise
    except Exception:
        pass
    if draft.tool == "assistant_tasks_save":
        _validate_assistant_task_draft(draft.body, project_id)
        return
    op = _assistant_write_operations().get(draft.tool)
    if op is None:
        raise ValueError(
            f"草稿 tool={gh.go_quote(_truncate_runes(draft.tool, 160))} 不是可写操作，请用 workbench_tool_schema "
            "查询准确名称；不要填写 mcp__ 前缀"
        )
    for name in _assistant_path_param_names(getattr(op, "path", "")):
        if _assistant_path_value(draft.path, name) == "":
            raise ValueError("missing path parameter")
    if draft.tool.endswith("_delete") and _assistant_draft_ref_id(draft) == "":
        raise ValueError("删除类草稿缺少目标资源 id")
    args: dict[str, Any] = {}
    if draft.path:
        args["path"] = draft.path
    if draft.query:
        args["query"] = draft.query
    if draft.body:
        obj = _body_dict(draft.body)
        if obj is not None:
            args["body"] = obj
        elif isinstance(draft.body, (dict, list)):
            args["body"] = draft.body
        else:
            try:
                decoded = json.loads(
                    draft.body if isinstance(draft.body, str) else bytes(draft.body).decode("utf-8")
                )
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid request body: {exc}") from exc
            args["body"] = decoded
    try:
        from hhcortex.mcpserver.schema import normalize_tool_arguments, validate_tool_input

        normalized = normalize_tool_arguments(op, args)
        validate_tool_input(op, normalized)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    draft.body = strip_assistant_draft_secrets(draft.tool, draft.body)
    draft.body = normalize_assistant_issue_branch_draft(draft.tool, draft.body)
    if not draft.body:
        return
    obj = _body_dict(draft.body)
    if obj is None:
        return
    if obj.get("shared") is True:
        raise ValueError("invalid draft scope")
    if "projectId" in obj:
        got = _go_sprint(obj.get("projectId")).strip()
        if got and (project_id == "" or got != project_id):
            raise ValueError("invalid draft scope")
    if draft.tool == "workflows_save":
        payload = _body_dict(draft.body)
        if payload is None:
            raise ValueError("invalid workflow")
        nodes = payload.get("nodes") or []
        if not isinstance(nodes, list):
            raise ValueError("invalid workflow")
        for node in nodes:
            node_type = str(node.get("type", "")) if isinstance(node, dict) else ""
            if node_type not in ("agent", "script", "command", "approval", "sop"):
                raise ValueError("unsupported node")
    elif draft.tool == "agents_save":
        if _body_dict(draft.body) is None:
            raise ValueError("invalid agent")


def parse_submit_assistant_reply_args(raw: Any, project_id: str) -> AssistantReply:
    reject_oversized_agent_tool_payload(raw)
    try:
        decoded = _load_json(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"submit_assistant_reply 参数无效: {exc}") from exc
    if decoded is None:
        decoded = {}
    if not isinstance(decoded, dict):
        raise ValueError("submit_assistant_reply 参数无效: json: cannot unmarshal into Go value of type assistantReply")
    if json_has_key(raw, "lookups") or json_has_key(raw, "mcpCalls"):
        raise ValueError("submit_assistant_reply 不接受 lookups 或 mcpCalls")
    try:
        reply = _parse_reply_post(raw, decoded)
    except ValueError as exc:
        raise ValueError(f"submit_assistant_reply 参数无效: {exc}") from exc
    reply.message = reply.message.strip()
    if not reply.message:
        raise ValueError("message 不能为空")
    if len(reply.message) > AGENT_TOOL_MAX_MESSAGE_LEN:
        reply.message = _truncate_runes(reply.message, AGENT_TOOL_MAX_MESSAGE_LEN)
    if reply.drafts is None:
        reply.drafts = []
    validate_assistant_batch(reply)
    for draft in reply.drafts:
        validate_assistant_draft(draft, project_id)
    return reply


_REPORT_JSON = json.JSONDecoder()


def parse_submit_notification_report_args(raw: Any) -> AINotificationContent:
    reject_oversized_agent_tool_payload(raw)
    data = _raw_bytes(raw)
    text = data.decode("utf-8", errors="replace")
    try:
        stripped = text.lstrip()
        value, index = _REPORT_JSON.raw_decode(stripped)
        trailing = stripped[index:].strip()
    except (TypeError, ValueError) as exc:
        raise ValueError("报告参数无效") from exc
    if trailing:
        raise ValueError("报告参数必须是单个 JSON 对象")
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("报告参数无效")
    allowed = {"title", "summary", "body", "simulated"}
    fields: dict[str, Any] = {}
    for key, item in value.items():
        lower = str(key).lower()
        if lower not in allowed:
            raise ValueError("报告参数无效")
        if lower == "simulated":
            if not isinstance(item, bool):
                raise ValueError("报告参数无效")
        elif not isinstance(item, str):
            raise ValueError("报告参数无效")
        fields[lower] = item
    report = AINotificationContent(
        title=str(fields.get("title", "")).strip(),
        summary=str(fields.get("summary", "")).strip(),
        body=str(fields.get("body", "")).strip(),
        simulated=bool(fields.get("simulated", False)),
    )
    if not report.body:
        raise ValueError("body 不能为空，请填写整体报告后重新提交")
    if len(report.title) > 200 or len(report.summary) > 4000 or len(report.body) > 20000:
        raise ValueError("报告超过长度限制：title 200、summary 4000、body 20000 字符")
    return report


terminalToolDescriptors = terminal_tool_descriptors
submitAssistantReplyDescription = submit_assistant_reply_description
submitClarificationSchema = submit_clarification_schema
submitAssistantReplySchema = submit_assistant_reply_schema
assistantWriteToolNameList = assistant_write_tool_name_list
parseSubmitClarificationArgs = parse_submit_clarification_args
validateSubmitClarification = validate_submit_clarification
sanitizeClarificationQuestions = sanitize_clarification_questions
parseSubmitAssistantReplyArgs = parse_submit_assistant_reply_args
jsonHasKey = json_has_key
rejectOversizedAgentToolPayload = reject_oversized_agent_tool_payload
parseSubmitNotificationReportArgs = parse_submit_notification_report_args
clarifyModelResult = ClarifyModelResult
assistantReply = AssistantReply
assistantDraft = AssistantDraft
assistant_draft = AssistantDraft
assistantWriteOperations = _assistant_write_operations


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AGENT_TOOL_MAX_DRAFTS",
    "AGENT_TOOL_MAX_MESSAGE_LEN",
    "AGENT_TOOL_MAX_OPTIONS",
    "AGENT_TOOL_MAX_OPTION_LEN",
    "AGENT_TOOL_MAX_PAYLOAD",
    "AGENT_TOOL_MAX_QUESTIONS",
    "AGENT_TOOL_MAX_QUESTION_LEN",
    "AGENT_TOOL_MAX_SUMMARY_LEN",
    "AssistantDraft",
    "AssistantReply",
    "ClarifyModelResult",
    "assistantReply",
    "assistantWriteToolNameList",
    "assistant_draft",
    "assistant_write_tool_name_list",
    "clarifyModelResult",
    "jsonHasKey",
    "json_has_key",
    "parseSubmitAssistantReplyArgs",
    "parseSubmitClarificationArgs",
    "parseSubmitNotificationReportArgs",
    "parse_submit_assistant_reply_args",
    "parse_submit_clarification_args",
    "parse_submit_notification_report_args",
    "register_routes",
    "rejectOversizedAgentToolPayload",
    "reject_oversized_agent_tool_payload",
    "sanitizeClarificationQuestions",
    "sanitize_clarification_questions",
    "submitAssistantReplyDescription",
    "submitAssistantReplySchema",
    "submitClarificationSchema",
    "submit_assistant_reply_description",
    "submit_assistant_reply_schema",
    "submit_clarification_schema",
    "terminalToolDescriptors",
    "terminal_tool_descriptors",
    "validateSubmitClarification",
    "validate_assistant_batch",
    "validate_assistant_draft",
    "validate_submit_clarification",
]
