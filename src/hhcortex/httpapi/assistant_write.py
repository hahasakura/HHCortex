"""Assistant platform write policy and draft application."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import dataclasses
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from . import gin_helpers as gh

ASSISTANT_APPROVAL_AUTO = "auto"
ASSISTANT_APPROVAL_ASSISTED = "assisted"
ASSISTANT_APPROVAL_CONFIRM = "confirm"

ASSISTANT_DEFERRED_SOP_TOOLS = frozenset(
    {
        "issues_dispatch",
        "runs_start",
        "runs_retry",
        "schedule_jobs_run",
        "schedule_jobs_save",
        "schedule_jobs_delete",
        "workflows_publish",
    }
)

_EXEC_MODE: contextvars.ContextVar[AssistantExecMode | None] = contextvars.ContextVar(
    "hhcortex_assistant_exec_mode", default=None
)


@dataclass
class AssistantExecMode:
    auto_write: bool = False
    defer_sop: bool = False
    confirm_dangerous: bool = False
    review_writes: bool = False
    read_only: bool = False


@dataclass
class AssistantMCPCall:
    server: str = ""
    tool: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        return {"server": self.server, "tool": self.tool, "arguments": self.arguments}


def assistant_read_only_exec_mode() -> AssistantExecMode:
    return AssistantExecMode(read_only=True)


def assistant_exec_mode_for_approval(mode: str) -> AssistantExecMode:
    if mode == ASSISTANT_APPROVAL_AUTO:
        return AssistantExecMode(auto_write=True)
    if mode == ASSISTANT_APPROVAL_ASSISTED:
        return AssistantExecMode(auto_write=True, review_writes=True)
    return AssistantExecMode()


def with_assistant_exec_mode(ctx: Any, mode: AssistantExecMode | None = None) -> Any:
    """Bind the policy to a context-like value or the current contextvar.

    When called with a context object it returns a shallow mapping carrying the
    mode; when called with only ``mode`` it sets the current contextvar and
    returns the token.
    """
    if mode is None and isinstance(ctx, AssistantExecMode):
        token = _EXEC_MODE.set(ctx)
        return token
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["assistant_exec_mode"] = mode or AssistantExecMode()
        return out
    token = _EXEC_MODE.set(mode or AssistantExecMode())
    try:
        ctx.assistant_exec_mode = mode or AssistantExecMode()
    except Exception:
        pass
    return token


@contextlib.contextmanager
def assistant_exec_mode_context(mode: AssistantExecMode) -> Iterator[AssistantExecMode]:
    token = _EXEC_MODE.set(mode)
    try:
        yield mode
    finally:
        _EXEC_MODE.reset(token)


def reset_assistant_exec_mode(token: Any) -> None:
    if isinstance(token, contextvars.Token):
        _EXEC_MODE.reset(token)


def assistant_exec_mode_from(ctx: Any = None) -> AssistantExecMode:
    if isinstance(ctx, AssistantExecMode):
        return ctx
    if isinstance(ctx, dict):
        value = ctx.get("assistant_exec_mode")
        if isinstance(value, AssistantExecMode):
            return value
    elif ctx is not None:
        value = getattr(ctx, "assistant_exec_mode", None)
        if isinstance(value, AssistantExecMode):
            return value
    current = _EXEC_MODE.get()
    return current if isinstance(current, AssistantExecMode) else AssistantExecMode()


def assistant_deferred_sop_tool(name: str) -> bool:
    return (name or "").strip() in ASSISTANT_DEFERRED_SOP_TOOLS


def _normalize_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(v) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        wire = getattr(value, "to_wire", None)
        if callable(wire):
            return _normalize_json_value(wire())
        return _normalize_json_value(dataclasses.asdict(value))
    if hasattr(value, "to_wire") and callable(value.to_wire):
        return _normalize_json_value(value.to_wire())
    return value


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from hhcortex.domain._util import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


def _get_issue_sync(repo: Any, issue_id: str) -> Any:
    issue = getattr(repo, "issue", None)
    if callable(issue):
        try:
            value = issue(issue_id)
            if not hasattr(value, "__await__"):
                return value
        except Exception:
            pass
    issues = getattr(repo, "issues", None)
    if issues is not None:
        fn = getattr(issues, "issue", None)
        if callable(fn):
            try:
                value = fn(issue_id)
                if not hasattr(value, "__await__"):
                    return value
            except Exception:
                pass
    return None


async def _get_issue(repo: Any, issue_id: str) -> Any:
    fn = None
    issues = getattr(repo, "issues", None)
    if issues is not None:
        fn = getattr(issues, "issue", None)
    if fn is None:
        fn = getattr(repo, "issue", None)
    if not callable(fn):
        return None
    try:
        return await gh.await_maybe(fn(issue_id))
    except Exception:
        return None


async def merge_issue_save_body(handlers: Any, body: Any, path: dict[str, str] | None) -> Any:
    repo = getattr(handlers, "repo", None)
    if handlers is None or repo is None:
        return body
    patch: dict[str, Any] = {}
    if body is not None:
        try:
            raw = json.dumps(_normalize_json_value(body), ensure_ascii=False, default=str)
            decoded = json.loads(raw)
        except Exception:
            return body
        if not isinstance(decoded, dict):
            return body
        patch = decoded
    raw_id = patch.get("id")
    ident = "" if raw_id is None else str(raw_id).strip()
    if ident in ("", "<nil>", "None"):
        ident = str((path or {}).get("id", "") or "").strip()
        if ident:
            patch["id"] = ident
    if ident in ("", "<nil>", "None"):
        return body
    existing = await _get_issue(repo, ident)
    if existing is None:
        return body
    try:
        base_raw = json.dumps(_normalize_json_value(existing), ensure_ascii=False, default=str)
        base = json.loads(base_raw)
    except Exception:
        return body
    if not isinstance(base, dict):
        return body
    for key, value in patch.items():
        if value is None:
            continue
        if isinstance(value, str) and value.strip() == "":
            continue
        base[key] = value
    return base


def _draft_get(draft: Any, name: str, default: Any = None) -> Any:
    if isinstance(draft, dict):
        if name in draft:
            return draft[name]
        camel = "".join(part if idx == 0 else part.capitalize() for idx, part in enumerate(name.split("_")))
        return draft.get(camel, default)
    return getattr(draft, name, default)


def _draft_set(draft: Any, name: str, value: Any) -> None:
    if isinstance(draft, dict):
        draft[name] = value
        return
    try:
        setattr(draft, name, value)
    except Exception:
        pass


def _copy_draft(draft: Any) -> Any:
    if isinstance(draft, dict):
        return dict(draft)
    if dataclasses.is_dataclass(draft) and not isinstance(draft, type):
        return dataclasses.replace(draft)
    try:
        return copy.copy(draft)
    except Exception:
        return draft


def _draft_body_bytes(draft: Any) -> bytes:
    body = _draft_get(draft, "body")
    if body is None:
        return b""
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    try:
        return json.dumps(_normalize_json_value(body), ensure_ascii=False, default=str).encode("utf-8")
    except Exception:
        return b""


async def _dispatch_call(handlers: Any, ctx: Any, user: Any, project_id: str, call: AssistantMCPCall) -> Any:
    method = getattr(handlers, "dispatch_assistant_mcp_call", None) or getattr(
        handlers, "dispatchAssistantMCPCall", None
    )
    if not callable(method):
        raise RuntimeError("dispatchAssistantMCPCall is unavailable")
    try:
        result = method(ctx, user, project_id, call)
    except TypeError:
        result = method(ctx, user, project_id, call.to_wire())
    return await gh.await_maybe(result)


async def apply_assistant_drafts(
    handlers: Any,
    ctx: Any,
    user: Any,
    project_id: str,
    drafts: list[Any],
) -> list[Any]:
    out: list[Any] = []
    mode = assistant_exec_mode_from(ctx)
    for draft in drafts:
        applied = _copy_draft(draft)
        args: dict[str, Any] = {}
        path = _draft_get(draft, "path")
        if path is not None:
            args["path"] = path
        query = _draft_get(draft, "query")
        if query is not None:
            args["query"] = query
        raw_body = _draft_body_bytes(draft)
        if raw_body:
            try:
                args["body"] = json.loads(raw_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                pass
        tool = str(_draft_get(draft, "tool", "") or "")
        try:
            call = AssistantMCPCall(server="agentflow", tool=tool, arguments=args)
            result = await _dispatch_call(handlers, ctx, user, project_id, call)
            _draft_set(applied, "saved", True)
            _draft_set(applied, "result", result)
        except Exception as err:
            if mode.defer_sop and assistant_deferred_sop_tool(tool):
                _draft_set(applied, "saved", True)
            else:
                _draft_set(applied, "save_error", _truncate_runes(str(err), 300))
        out.append(applied)
    return out


class AssistantWriteMixin:
    """Write policy helpers attached to AssistantHandlers."""

    async def merge_issue_save_body(self, body: Any, path: dict[str, str] | None) -> Any:
        return await merge_issue_save_body(self, body, path)

    async def apply_assistant_drafts(self, ctx: Any, user: Any, project_id: str, drafts: list[Any]) -> list[Any]:
        return await apply_assistant_drafts(self, ctx, user, project_id, drafts)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ASSISTANT_APPROVAL_ASSISTED",
    "ASSISTANT_APPROVAL_AUTO",
    "ASSISTANT_APPROVAL_CONFIRM",
    "ASSISTANT_DEFERRED_SOP_TOOLS",
    "AssistantExecMode",
    "AssistantMCPCall",
    "AssistantWriteMixin",
    "apply_assistant_drafts",
    "assistant_deferred_sop_tool",
    "assistant_exec_mode_context",
    "assistant_exec_mode_for_approval",
    "assistant_exec_mode_from",
    "assistant_read_only_exec_mode",
    "merge_issue_save_body",
    "register_routes",
    "reset_assistant_exec_mode",
    "with_assistant_exec_mode",
]