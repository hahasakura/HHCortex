"""In-process MCP gateway session and registry."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from hhcortex import locale

logger = logging.getLogger("hhcortex.httpapi.agent_tool")

AGENT_TOOL_CLARIFY = "clarify"
AGENT_TOOL_ASSISTANT = "assistant"
AGENT_TOOL_SCHEDULED = "scheduled"
AGENT_TOOL_REPORT = "report"

AGENT_TERMINAL_CLARIFICATION = "clarification"
AGENT_TERMINAL_ASSISTANT = "assistant"
AGENT_TERMINAL_REPORT = "report"

AgentToolClarify = AGENT_TOOL_CLARIFY
AgentToolAssistant = AGENT_TOOL_ASSISTANT
AgentToolScheduled = AGENT_TOOL_SCHEDULED
AgentToolReport = AGENT_TOOL_REPORT

AgentTerminalClarification = AGENT_TERMINAL_CLARIFICATION
AgentTerminalAssistant = AGENT_TERMINAL_ASSISTANT
AgentTerminalReport = AGENT_TERMINAL_REPORT

AGENT_TOOL_SESSION_TOKEN_BYTES = 32
AGENT_TOOL_SESSION_DEFAULT_TTL = 5 * 60.0
AGENT_TOOL_JANITOR_INTERVAL = 30.0
agentToolSessionTokenBytes = AGENT_TOOL_SESSION_TOKEN_BYTES
agentToolSessionDefaultTTL = AGENT_TOOL_SESSION_DEFAULT_TTL
agentToolJanitorInterval = AGENT_TOOL_JANITOR_INTERVAL

NATIVE_REVIEW_BUDGET = 5 * 60 + 15.0
nativeReviewBudget = NATIVE_REVIEW_BUDGET

AGENT_REPLY_SCREENSHOT_LIMIT = 4
AGENT_REPLY_FILE_LIMIT = 4
agentReplyScreenshotLimit = AGENT_REPLY_SCREENSHOT_LIMIT
agentReplyFileLimit = AGENT_REPLY_FILE_LIMIT

ERR_AGENT_TOOL_INVALID_SESSION = "invalid agent tool session"
ERR_AGENT_TOOL_TERMINAL_COMMITTED = "终态已提交，本轮不能再次调用"
errAgentToolInvalidSession = ERR_AGENT_TOOL_INVALID_SESSION
errAgentToolTerminalCommitted = ERR_AGENT_TOOL_TERMINAL_COMMITTED


class AgentToolSessionError(RuntimeError):
    """Session lifecycle error: invalid session or already committed."""


class AgentToolContextCancelled(RuntimeError):
    """Raised when a session is created for an already-cancelled context."""


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _to_datetime(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return dt.datetime.fromtimestamp(float(value), dt.UTC)
    return None


def _ctx_err(ctx: Any) -> Any:
    if ctx is None:
        return None
    if isinstance(ctx, dict):
        if ctx.get("err"):
            return ctx["err"]
        if ctx.get("error"):
            return ctx["error"]
        if ctx.get("cancelled"):
            return AgentToolContextCancelled("context canceled")
        return None
    getter = getattr(ctx, "err", None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return None
    if getter is not None:
        return getter
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return AgentToolContextCancelled("context canceled")
        except Exception:
            return None
    elif cancelled is True:
        return AgentToolContextCancelled("context canceled")
    is_cancelled = getattr(ctx, "is_cancelled", None)
    if callable(is_cancelled):
        try:
            if is_cancelled():
                return AgentToolContextCancelled("context canceled")
        except Exception:
            return None
    event = getattr(ctx, "cancel_event", None)
    if event is not None and callable(getattr(event, "is_set", None)) and event.is_set():
        return AgentToolContextCancelled("context canceled")
    return None


def _ctx_deadline(ctx: Any) -> dt.datetime | None:
    if ctx is None:
        return None
    value: Any = None
    if isinstance(ctx, dict):
        value = ctx.get("deadline")
    else:
        getter = getattr(ctx, "deadline", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:
                value = None
        else:
            value = getter
    return _to_datetime(value)


def _ctx_language(ctx: Any) -> str:
    if ctx is None:
        return ""
    if isinstance(ctx, dict):
        return str(ctx.get("language") or ctx.get("lang") or "")
    value = getattr(ctx, "language", None) or getattr(ctx, "lang", None)
    return str(value or "")


def _ctx_after_func(ctx: Any, callback: Any) -> Any:
    if ctx is None:
        return lambda: None
    after_func = getattr(ctx, "after_func", None)
    if callable(after_func):
        try:
            stop = after_func(callback)
            return stop if callable(stop) else (lambda: None)
        except Exception:
            pass
    if isinstance(ctx, dict):
        callbacks = ctx.get("after_callbacks")
        if callbacks is not None:
            callbacks.append(callback)

            def stop_dict() -> None:
                try:
                    callbacks.remove(callback)
                except ValueError:
                    pass

            return stop_dict
    add_done = getattr(ctx, "add_done_callback", None)
    if callable(add_done):
        state = {"stopped": False}

        def wrapped(*_args: Any) -> None:
            if not state["stopped"]:
                callback()

        try:
            add_done(wrapped)
        except Exception:
            return lambda: None

        def stop_done() -> None:
            state["stopped"] = True
            remover = getattr(ctx, "remove_done_callback", None)
            if callable(remover):
                try:
                    remover(wrapped)
                except Exception:
                    pass

        return stop_done
    for attr in ("cancel_event", "cancelled_event"):
        event = getattr(ctx, attr, None)
        if event is not None and callable(getattr(event, "wait", None)):
            state = {"stopped": False, "done": threading.Event()}

            def watch(state=state, event=event) -> None:
                while not state["stopped"] and not state["done"].is_set():
                    try:
                        if event.wait(0.05):
                            break
                    except Exception:
                        return
                if not state["stopped"]:
                    callback()

            thread = threading.Thread(target=watch, daemon=True)
            thread.start()

            def stop_event(state=state) -> None:
                state["stopped"] = True

            return stop_event
    return lambda: None


def session_language(session: Any) -> str:
    if session is None:
        return locale.CHINESE
    explicit = getattr(session, "_language", "") or getattr(session, "language", "")
    if explicit:
        return str(explicit)
    ctx = getattr(session, "ctx", None)
    if ctx is None:
        return locale.CHINESE
    ctx_lang = _ctx_language(ctx)
    if ctx_lang:
        return ctx_lang
    return locale.from_context()


@dataclass
class AgentTerminalResult:
    kind: Any = AGENT_TOOL_ASSISTANT
    clarification: Any = None
    assistant: Any = None
    report: Any = None

    def __post_init__(self) -> None:
        if not self.kind:
            self.kind = AGENT_TOOL_ASSISTANT
        # Accept string kind constants and enum values with a .value attribute.
        value = getattr(self.kind, "value", self.kind)
        self.kind = str(value)

    @property
    def Kind(self) -> Any:
        return self.kind

    @property
    def Clarification(self) -> Any:
        return self.clarification

    @property
    def Assistant(self) -> Any:
        return self.assistant

    @property
    def Report(self) -> Any:
        return self.report


@dataclass
class AgentReplyFile:
    name: str = ""
    mime_type: str = ""
    data: bytes = b""
    screenshot: bool = False

    @property
    def Name(self) -> str:
        return self.name

    @property
    def MimeType(self) -> str:
        return self.mime_type

    @property
    def Data(self) -> bytes:
        return self.data

    @property
    def Screenshot(self) -> bool:
        return self.screenshot


@dataclass
class AgentNativeReview:
    digest: str = ""
    done: Any = field(default_factory=threading.Event)
    result: Any = None
    task: Any = None

    @property
    def Digest(self) -> str:
        return self.digest


_FIELD_NAMES = (
    "tools_mu",
    "pending_mode",
    "mode_action",
    "knowledge_reads",
    "knowledge_refs",
    "selected_mcp_ids",
    "execution_runner_id",
    "runner_login",
    "transient",
    "runtime_mode",
    "notify",
    "token",
    "user_id",
    "project_id",
    "mode",
    "issue_id",
    "workspace_token",
    "run_id",
    "chat_session_id",
    "chat_owner_id",
    "require_runner_share",
    "project_credential_ids",
    "project_credential_values",
    "turn_messages",
    "sandbox_profile_id",
    "workspace_run_id",
    "workspace_turn",
    "workspace_start_failed",
    "space_id",
    "surface",
    "designer_canvas",
    "control_scope",
    "expires_at",
    "mcp_servers",
    "user",
    "attachment_ids",
    "attachment_owners",
    "exec_mode",
    "approval_reviewer",
    "final",
    "clarify_repos",
    "catalog",
    "terminal_only",
    "run_ids",
    "assets",
    "reply_files",
    "screenshot_seq",
    "dispatches",
    "native_reviews",
    "tool_calls",
    "git_hosts",
    "git_scrubbed",
    "native_phase_closed",
    "closed",
    "committed",
    "ctx",
    "stop_context",
    "cancel_model",
    "language",
)

_ALIASES = {
    "Token": "token",
    "UserID": "user_id",
    "ProjectID": "project_id",
    "Mode": "mode",
    "IssueID": "issue_id",
    "WorkspaceToken": "workspace_token",
    "RunID": "run_id",
    "ChatSessionID": "chat_session_id",
    "ChatOwnerID": "chat_owner_id",
    "SpaceID": "space_id",
    "Surface": "surface",
    "DesignerCanvas": "designer_canvas",
    "ControlScope": "control_scope",
    "ExpiresAt": "expires_at",
    "MCPServers": "mcp_servers",
    "User": "user",
    "AttachmentIDs": "attachment_ids",
    "AttachmentOwners": "attachment_owners",
    "ExecMode": "exec_mode",
    "Final": "final",
    "CancelModel": "cancel_model",
    "RuntimeMode": "runtime_mode",
    "SelectedMCPIDs": "selected_mcp_ids",
    "KnowledgeRefs": "knowledge_refs",
    "ExecutionRunnerID": "execution_runner_id",
    "SandboxProfileID": "sandbox_profile_id",
    "Notify": "notify",
    "ApprovalReviewer": "approval_reviewer",
    "TurnMessages": "turn_messages",
    "ToolCalls": "tool_calls",
    "GitHosts": "git_hosts",
    "GitScrubbed": "git_scrubbed",
    "NativePhaseClosed": "native_phase_closed",
    "Closed": "closed",
    "Committed": "committed",
    "Ctx": "ctx",
    "PendingMode": "pending_mode",
    "Catalog": "catalog",
    "TerminalOnly": "terminal_only",
    "ReplyFiles": "reply_files",
    "Language": "_language",
}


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


class AgentToolSession:
    """Gateway binding for one model turn. Lifetime follows the turn."""

    def __init__(self, **kwargs: Any) -> None:
        for name in _FIELD_NAMES:
            if name == "final":
                continue
            if name in ("tool_calls", "dispatches", "native_reviews", "git_hosts"):
                object.__setattr__(self, name, kwargs.get(name, None))
            elif name in ("reply_files", "git_scrubbed", "run_ids", "assets", "knowledge_reads", "knowledge_refs") or name in ("mcp_servers", "project_credential_ids", "project_credential_values", "turn_messages"):
                object.__setattr__(self, name, kwargs.get(name, [] if kwargs.get(name) is None else kwargs.get(name)))
            elif name in ("token", "project_id", "mode", "issue_id", "workspace_token", "run_id", "chat_session_id",
                          "space_id", "surface", "runtime_mode", "workspace_run_id", "execution_runner_id",
                          "sandbox_profile_id", "pending_mode"):
                object.__setattr__(self, name, kwargs.get(name, "") or "")
            elif name in ("user_id", "chat_owner_id", "screenshot_seq"):
                object.__setattr__(self, name, int(kwargs.get(name, 0) or 0))
            elif name in ("terminal_only", "runner_login", "transient", "require_runner_share",
                          "workspace_start_failed", "native_phase_closed", "closed", "committed"):
                object.__setattr__(self, name, bool(kwargs.get(name, False)))
            elif name == "language":
                pass
            else:
                object.__setattr__(self, name, kwargs.get(name, None))
        # Normalize mutable defaults.
        if object.__getattribute__(self, "tool_calls") is None:
            object.__setattr__(self, "tool_calls", {})
        if object.__getattribute__(self, "dispatches") is None:
            object.__setattr__(self, "dispatches", {})
        if object.__getattribute__(self, "native_reviews") is None:
            object.__setattr__(self, "native_reviews", {})
        if object.__getattribute__(self, "git_hosts") is None:
            object.__setattr__(self, "git_hosts", {})
        if object.__getattribute__(self, "clarify_repos") is None:
            object.__setattr__(self, "clarify_repos", {})
        final = kwargs.get("final")
        if final is None:
            final = queue.Queue(maxsize=1)
        object.__setattr__(self, "final", final)
        object.__setattr__(self, "expires_at", _to_datetime(kwargs.get("expires_at")))
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "tools_mu", threading.RLock())
        object.__setattr__(self, "_workspace_lock", threading.Lock())
        object.__setattr__(self, "_language", str(kwargs.get("language", "") or kwargs.get("_language", "") or ""))
        # Apply aliases passed as keyword arguments.
        for key, value in kwargs.items():
            if key in _ALIASES:
                object.__setattr__(self, _ALIASES[key], value)

    # --- Attribute aliases ---
    def __getattr__(self, name: str) -> Any:
        alias = _ALIASES.get(name)
        if alias is not None:
            try:
                return object.__getattribute__(self, alias)
            except AttributeError:
                raise AttributeError(name) from None
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        alias = _ALIASES.get(name)
        if alias is not None:
            if alias == "_language":
                object.__setattr__(self, "language", value)
                name = "_language"
            else:
                name = alias
        if name == "language":
            object.__setattr__(self, "_language", str(value or ""))
            return
        if name == "expires_at":
            value = _to_datetime(value)
        object.__setattr__(self, name, value)

    # --- Language/context helpers ---------------------------------------
    @property
    def language(self) -> str:
        return object.__getattribute__(self, "_language")

    @language.setter
    def language(self, value: Any) -> None:
        object.__setattr__(self, "_language", str(value or ""))

    @property
    def lock(self) -> threading.RLock:
        return object.__getattribute__(self, "_lock")

    # --- Workspace helpers ----------------------------------------------
    def workspace_run(self) -> str:
        if self.run_id:
            return self.run_id
        with self._workspace_lock:
            return self.workspace_run_id

    def conversation_workspace(self) -> str:
        if self.run_id:
            return ""
        with self._workspace_lock:
            return self.workspace_run_id

    def can_open_conversation_workspace(self) -> bool:
        return (
            self.run_id == ""
            and self.chat_session_id != ""
            and (self.project_id != "" or (self.user_id > 0 and self.chat_owner_id == self.user_id))
        )

    # --- Mode helpers ----------------------------------------------------
    def request_mode(self, mode: str) -> None:
        with self._lock:
            self.pending_mode = mode

    def requested_mode(self) -> str:
        with self._lock:
            return self.pending_mode

    def sop_designer(self) -> bool:
        return self.surface == "sop-designer"

    def control_scope_generation(self) -> str:
        scope = self.control_scope
        value = ""
        if isinstance(scope, dict):
            value = str(scope.get("generationId") or scope.get("generation_id") or "")
        elif scope not in (None, ""):
            value = str(getattr(scope, "generation_id", "") or getattr(scope, "generationId", "") or "")
        if value:
            return value
        if self.ctx is not None:
            try:
                from .run_control import assistant_control_scope_from

                return str(assistant_control_scope_from(self.ctx).generation_id or "")
            except Exception:
                return ""
        return ""

    # --- Native approval review -----------------------------------------
    async def native_review(
        self,
        ctx: Any,
        wait: float,
        review_id: str,
        digest: str,
        review: Any,
    ) -> tuple[Any, bool, bool]:
        with self._lock:
            item = self.native_reviews.get(review_id)
            found = item is not None
            if not found:
                item = AgentNativeReview(digest=digest, done=threading.Event())
                self.native_reviews[review_id] = item
        if item.digest != digest:
            return None, False, False
        if not found:
            async def runner() -> None:
                try:
                    result = review(ctx)
                    if inspect.isawaitable(result):
                        result = await result
                    item.result = result
                except Exception as exc:
                    item.result = exc
                finally:
                    item.done.set()

            try:
                loop = asyncio.get_running_loop()
                item.task = loop.create_task(runner())
            except RuntimeError:
                thread = threading.Thread(target=lambda: asyncio.run(runner()), daemon=True)
                thread.start()
        deadline = time.monotonic() + max(0.0, float(wait))
        while not item.done.is_set():
            if time.monotonic() >= deadline:
                break
            cancelled = _ctx_err(ctx)
            if cancelled:
                break
            await asyncio.sleep(0.005)
        if item.done.is_set():
            return item.result, True, True
        return None, False, True

    def record_project_credential_values(self, env: dict[str, str]) -> None:
        if not env:
            return
        with self._lock:
            values = self.project_credential_values
            if values is None:
                values = []
                self.project_credential_values = values
            for value in env.values():
                if value not in values:
                    values.append(value)

    RecordProjectCredentialValues = record_project_credential_values

    def project_secrets(self) -> list[str]:
        if self is None:
            return []
        with self._lock:
            return list(self.project_credential_values or [])

    ProjectSecrets = project_secrets

    def note_git_scrubbed(self, items: list[str]) -> None:
        if self is None or not items:
            return
        from .agent_tool_git_credential import note_git_scrubbed as _note

        _note(self, list(items))

    NoteGitScrubbed = note_git_scrubbed

    # --- Reply files -----------------------------------------------------
    def add_reply_screenshot(self, mime_type: str, data: bytes) -> None:
        data = bytes(data)
        with self._lock:
            count = 0
            for existing in self.reply_files:
                if not existing.screenshot:
                    continue
                if existing.data == data:
                    return
                count += 1
            if count >= AGENT_REPLY_SCREENSHOT_LIMIT:
                for index, existing in enumerate(self.reply_files):
                    if existing.screenshot:
                        del self.reply_files[index]
                        break
            self.screenshot_seq += 1
            ext = {"image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}.get(mime_type, ".jpg")
            self.reply_files.append(
                AgentReplyFile(
                    name=f"browser-screenshot-{self.screenshot_seq}{ext}",
                    mime_type=mime_type,
                    data=data,
                    screenshot=True,
                )
            )

    def attach_reply_file(self, name: str, mime_type: str, data: bytes) -> None:
        self.add_reply_file(name, mime_type, data, True)

    def add_reply_file(self, name: str, mime_type: str, data: bytes, limited: bool = True, **kwargs: Any) -> None:
        if "limited" not in kwargs and "Limited" in kwargs:
            limited = bool(kwargs["Limited"])
        data = bytes(data)
        with self._lock:
            files = 0
            for index, existing in enumerate(self.reply_files):
                if existing.screenshot:
                    continue
                if existing.name == name:
                    self.reply_files[index] = AgentReplyFile(name=name, mime_type=mime_type, data=data)
                    return
                files += 1
            if limited and files >= AGENT_REPLY_FILE_LIMIT:
                raise ValueError(f"每轮最多附 {AGENT_REPLY_FILE_LIMIT} 个文件")
            self.reply_files.append(AgentReplyFile(name=name, mime_type=mime_type, data=data))

    def take_reply_files(self) -> list[AgentReplyFile]:
        if self is None:
            return []
        with self._lock:
            out = list(self.reply_files)
            self.reply_files = []
            return out

    def set_terminal_only(self) -> None:
        with self._lock:
            self.terminal_only = True
            self.catalog = None
            self.mcp_servers = []

    SetTerminalOnly = set_terminal_only

    def terminal_tools_only(self) -> bool:
        with self._lock:
            return self.terminal_only

    # --- Lifecycle -------------------------------------------------------
    def expired(self, now: Any = None) -> bool:
        if self is None:
            return True
        if self.ctx is not None and _ctx_err(self.ctx):
            return True
        expires = _to_datetime(self.expires_at)
        if expires is None:
            return False
        current = _to_datetime(now) if now is not None else now_utc()
        if current is None:
            current = now_utc()
        return current >= expires

    def shutdown(self) -> None:
        with self._lock:
            if self.closed:
                closing = False
            else:
                self.closed = True
                closing = True
            stop = self.stop_context
            self.stop_context = None
        if stop is not None:
            try:
                stop()
            except Exception:
                pass
        if closing and self.cancel_model is not None:
            try:
                self.cancel_model()
            except Exception:
                pass

    def close(self) -> None:
        agent_tool_sessions.delete(self.token)

    Close = close

    def finished(self) -> bool:
        return self is not None and bool(self.committed)

    def commit_final(self, result: AgentTerminalResult) -> None:
        if self is None:
            raise AgentToolSessionError(ERR_AGENT_TOOL_INVALID_SESSION)
        if self.expired(now_utc()):
            raise AgentToolSessionError(ERR_AGENT_TOOL_INVALID_SESSION)
        with self._lock:
            if self.closed:
                raise AgentToolSessionError(ERR_AGENT_TOOL_TERMINAL_COMMITTED)
            self.closed = True
        try:
            self.final.put_nowait(result)
        except queue.Full:
            pass
        except AttributeError:
            try:
                self.final.append(result)
            except Exception:
                pass
        self.committed = True
        if self.ctx is not None:
            diagnostics = self.diagnostics()
            commit_reply = getattr(diagnostics, "commitReply", None) or getattr(diagnostics, "commit_reply", None)
            if callable(commit_reply):
                try:
                    commit_reply()
                except Exception:
                    pass
        if self.cancel_model is not None:
            try:
                self.cancel_model()
            except Exception:
                pass
        log_agent_tool_event("terminal", "mode=" + str(self.mode), "kind=" + str(result.kind), "ok=1")

    def take_final(self) -> tuple[AgentTerminalResult | None, bool]:
        if self is None or self.final is None:
            return None, False
        try:
            getter = getattr(self.final, "get_nowait", None)
            if callable(getter):
                return getter(), True
        except queue.Empty:
            return None, False
        except Exception:
            return None, False
        try:
            return self.final.pop(0), True
        except (IndexError, AttributeError):
            return None, False

    # --- Dispatch/diagnostics --------------------------------------------
    def track_dispatch(self, event: Any) -> str:
        if self is None:
            return ""
        event_id = str(_get(event, "id", "ID", default="") or "")
        parent = str(_get(event, "parent", "Parent", default="") or "")
        if not event_id or parent:
            return ""
        kind = str(_get(event, "kind", "Kind", default="") or "")
        tool = str(_get(event, "tool", "Tool", default="") or "")
        subagent = str(_get(event, "subagent", "Subagent", default="") or "")
        failed = bool(_get(event, "failed", "Failed", default=False))
        with self._lock:
            if kind == "tool" and tool.lower() in ("agent", "task"):
                if subagent or self.dispatches.get(event_id, "") == "":
                    self.dispatches[event_id] = subagent
            elif kind == "toolDone":
                if event_id in self.dispatches:
                    previous = self.dispatches.pop(event_id)
                    if not failed:
                        return previous
                else:
                    self.dispatches.pop(event_id, None)
        return ""

    def dispatch_running(self) -> bool:
        if self is None:
            return False
        with self._lock:
            return len(self.dispatches) > 0

    def diagnostics(self) -> Any:
        if self is None or self.ctx is None:
            return None
        if isinstance(self.ctx, dict):
            return self.ctx.get("diagnostics")
        return getattr(self.ctx, "diagnostics", None)

    def native_tool_phase_active(self, ctx: Any = None) -> bool:
        if ctx is not None and _ctx_err(ctx):
            return False
        return not self.native_phase_closed and not self.closed and not self.expired(now_utc()) and self.requested_mode() == ""


class AgentToolSessionRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sessions: dict[str, AgentToolSession] = {}

    def create(self, session: AgentToolSession | None) -> None:
        if session is None:
            raise AgentToolSessionError(ERR_AGENT_TOOL_INVALID_SESSION)
        token = (session.token or "").strip()
        if not token:
            token = new_agent_tool_session_token()
            session.token = token
        if session.final is None:
            session.final = queue.Queue(maxsize=1)
        if session.ctx is not None:
            err = _ctx_err(session.ctx)
            if err:
                if isinstance(err, BaseException):
                    raise err
                raise AgentToolContextCancelled("context canceled")
            session.expires_at = _ctx_deadline(session.ctx)
        elif _to_datetime(session.expires_at) is None:
            session.expires_at = now_utc() + dt.timedelta(seconds=AGENT_TOOL_SESSION_DEFAULT_TTL)
        with self._lock:
            self.sessions[token] = session
        if session.ctx is not None:
            with session.lock:
                if not session.closed:
                    session.stop_context = _ctx_after_func(
                        session.ctx, lambda token=token: self.delete(token)
                    )
        ensure_agent_tool_janitor()

    def get(self, token: str) -> tuple[AgentToolSession | None, bool]:
        token = (token or "").strip()
        if not token:
            return None, False
        with self._lock:
            session = self.sessions.get(token)
        if session is None:
            return None, False
        if session.expired(now_utc()):
            self.delete(token)
            return None, False
        return session, True

    def delete(self, token: str) -> None:
        token = (token or "").strip()
        if not token:
            return
        with self._lock:
            session = self.sessions.pop(token, None)
        if session is not None:
            session.shutdown()

    def purge_expired(self, now: Any = None) -> None:
        stale: list[AgentToolSession] = []
        with self._lock:
            for token, session in list(self.sessions.items()):
                if session is None or session.expired(now):
                    del self.sessions[token]
                    if session is not None:
                        stale.append(session)
        for session in stale:
            session.shutdown()

    def janitor(self, stop: threading.Event | None = None) -> None:
        while stop is None or not stop.is_set():
            if stop is not None:
                if stop.wait(AGENT_TOOL_JANITOR_INTERVAL):
                    return
            else:
                time.sleep(AGENT_TOOL_JANITOR_INTERVAL)
            try:
                self.purge_expired(now_utc())
            except Exception:
                pass


def new_agent_tool_session_token() -> str:
    return secrets.token_hex(AGENT_TOOL_SESSION_TOKEN_BYTES)


agentToolSessions = AgentToolSessionRegistry()
# The gateway and ``agent_tool_native`` use the snake_case alias for this
# registry; keep both bound to the same live object.
agent_tool_sessions = agentToolSessions
_janitor_lock = threading.Lock()
_janitor_started = False


def get_agent_tool_sessions() -> AgentToolSessionRegistry:
    return agent_tool_sessions


def ensure_agent_tool_janitor() -> None:
    global _janitor_started
    with _janitor_lock:
        if _janitor_started:
            return
        _janitor_started = True
        thread = threading.Thread(target=lambda: agent_tool_sessions.janitor(), daemon=True)
        thread.start()


def reset_agent_tool_sessions_for_test() -> None:
    # Reset in place so aliases imported elsewhere (and the session.close()
    # path) keep observing the same registry instance.
    global agent_tool_sessions, agentToolSessions
    registry = agent_tool_sessions
    agentToolSessions = registry
    agent_tool_sessions = registry
    with registry._lock:
        sessions = list(registry.sessions.values())
        registry.sessions.clear()
    for session in sessions:
        try:
            session.shutdown()
        except Exception:
            pass


def log_agent_tool_event(event: str, *fields: str) -> None:
    parts = [event]
    for item in fields:
        if not item or not item.strip():
            continue
        lower = item.lower()
        if "authorization" in lower or "token=" in lower or "bearer " in lower:
            continue
        parts.append(item)
    logger.info("agent-tool %s", " ".join(parts))


def _truncate_runes(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit]


def log_agent_protocol_failure(mode: Any, model_id: str, failure_class: str, err: BaseException | str | None = None) -> None:
    reason = failure_class
    if err is not None:
        msg = str(err).strip()
        if msg:
            reason = failure_class + ":" + _truncate_runes(msg, 160)
    log_agent_tool_event(
        "protocol-failure",
        "mode=" + str(mode),
        "model=" + (model_id or "").strip(),
        "class=" + reason,
    )


AgentToolMode = str
AgentTerminalKind = str
agentToolSessionRegistry = AgentToolSessionRegistry
agentToolSessionTokenBytes = AGENT_TOOL_SESSION_TOKEN_BYTES
resetAgentToolSessionsForTest = reset_agent_tool_sessions_for_test
ensureAgentToolJanitor = ensure_agent_tool_janitor
newAgentToolSessionToken = new_agent_tool_session_token
logAgentToolEvent = log_agent_tool_event
logAgentProtocolFailure = log_agent_protocol_failure
sessionLanguage = session_language


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AGENT_REPLY_FILE_LIMIT",
    "AGENT_REPLY_SCREENSHOT_LIMIT",
    "AGENT_TERMINAL_ASSISTANT",
    "AGENT_TERMINAL_CLARIFICATION",
    "AGENT_TERMINAL_REPORT",
    "AGENT_TOOL_ASSISTANT",
    "AGENT_TOOL_CLARIFY",
    "AGENT_TOOL_JANITOR_INTERVAL",
    "AGENT_TOOL_REPORT",
    "AGENT_TOOL_SCHEDULED",
    "AGENT_TOOL_SESSION_DEFAULT_TTL",
    "AgentNativeReview",
    "AgentReplyFile",
    "AgentTerminalAssistant",
    "AgentTerminalClarification",
    "AgentTerminalKind",
    "AgentTerminalReport",
    "AgentTerminalResult",
    "AgentToolAssistant",
    "AgentToolClarify",
    "AgentToolContextCancelled",
    "AgentToolMode",
    "AgentToolReport",
    "AgentToolScheduled",
    "AgentToolSession",
    "AgentToolSessionError",
    "AgentToolSessionRegistry",
    "agentToolSessions",
    "agent_tool_sessions",
    "ensure_agent_tool_janitor",
    "get_agent_tool_sessions",
    "log_agent_protocol_failure",
    "log_agent_tool_event",
    "new_agent_tool_session_token",
    "now_utc",
    "register_routes",
    "resetAgentToolSessionsForTest",
    "reset_agent_tool_sessions_for_test",
    "session_language",
]