"""Clarification jobs, hub, SSE streaming and clarify HTTP handlers."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from . import auth_context as ac
from . import clarify_mcp, clarify_session, dispatch, feature_model, issue_base_branch, language, runs_helpers
from . import gin_helpers as gh
from .server import HandlerBase

logger = logging.getLogger(__name__)

CLARIFY_JOB_TIMEOUT_SECONDS = 10 * 60
CLARIFY_MAX_INFLIGHT = 2
CLARIFY_THOUGHT_CAP = 80
COMPOSER_JOB_PREFIX = "composer:"

CLARIFY_QUEUE_CAP = 16
CLARIFY_HEARTBEAT_SECONDS = 15
CLARIFY_REMOVAL_DELAY_SECONDS = 120

SSE_HEADERS = {
    "content-type": "text/event-stream; charset=utf-8",
    "cache-control": "no-cache, no-transform",
    "connection": "keep-alive",
    "x-accel-buffering": "no",
}

_GIT_CLI_COLOR_RE = re.compile(r"\x1b\[[0-9;]*m|\[[0-9]{1,3}(?:;[0-9]{1,3})*m")

_clarify_exec_override: Any = None

# ---------------------------------------------------------------------------
# Language / locale helpers


def _lang_of(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text == "en" or text.startswith(("en-", "en_")):
        return "en"
    return "zh"


def _text(lang: Any, zh: str, en: str) -> str:
    return en if _lang_of(lang) == "en" else zh


def _request_lang(request: Any) -> str:
    try:
        return language.request_language(request)
    except Exception:
        return "zh"


# ---------------------------------------------------------------------------
# Context, job, hub


class ClarifyCanceledError(Exception):
    """Cancellation sentinel error."""

    def __init__(self) -> None:
        super().__init__("context canceled")


class ClarifyDeadlineError(Exception):
    """Deadline-exceeded sentinel error."""

    def __init__(self) -> None:
        super().__init__("context deadline exceeded")


class ClarifyJobContext:
    """Minimal context.Context replacement for clarification jobs."""

    def __init__(self, language_code: str = "", timeout: float = CLARIFY_JOB_TIMEOUT_SECONDS) -> None:
        self._requested_language = language_code
        self._loop = asyncio.get_running_loop()
        self.deadline = self._loop.time() + float(timeout)
        self._reason: str = ""
        self._event = asyncio.Event()
        token = _locale_language_context(language_code)
        try:
            self.language = _locale_from_context()
        finally:
            if token is not None:
                _locale_reset_context(token)
        if not self.language:
            self.language = _lang_of(language_code)

    @property
    def lang(self) -> str:
        return self.language

    def err(self) -> str | None:
        if self._reason == "canceled":
            return "context canceled"
        if self._reason == "deadline":
            return "context deadline exceeded"
        if self._loop.time() >= self.deadline:
            self._reason = "deadline"
            self._event.set()
            return "context deadline exceeded"
        return None

    def error(self) -> Exception | None:
        current = self.err()
        if current == "context canceled":
            return ClarifyCanceledError()
        if current == "context deadline exceeded":
            return ClarifyDeadlineError()
        return None

    def done(self) -> bool:
        return self.err() is not None

    def cancel(self) -> None:
        if self._reason == "":
            self._reason = "canceled"
        self._event.set()

    def set_deadline_exceeded(self) -> None:
        if self._reason == "":
            self._reason = "deadline"
        self._event.set()

    async def wait_terminated(self) -> Exception:
        current = self.error()
        if current is not None:
            return current
        remaining = max(0.0, self.deadline - self._loop.time())
        try:
            await asyncio.wait_for(self._event.wait(), timeout=remaining)
        except TimeoutError:
            self.set_deadline_exceeded()
        return self.error() or ClarifyCanceledError()


def _locale_language_context(lang: Any) -> Any:
    try:
        from hhcortex import locale as _locale

        return _locale.language_context(str(lang or ""))
    except Exception:
        return None


def _locale_reset_context(token: Any) -> None:
    try:
        from hhcortex import locale as _locale

        _locale.reset_context(token)
    except Exception:
        return


def _locale_from_context() -> str:
    try:
        from hhcortex import locale as _locale

        return str(_locale.from_context() or "zh")
    except Exception:
        return "zh"


@dataclasses.dataclass
class ClarifyJobEvent:
    seq: int
    type: str
    payload: Any


class ClarifyJob:
    """One running or finished clarification round."""

    def __init__(self, issue_id: str = "", cancel: Any = None, started_at: Any = None) -> None:
        self.issue_id = issue_id
        self.started_at = _normalize_started_at(started_at)
        self.seq = 0
        self.events: list[ClarifyJobEvent] = []
        self.subs: dict[asyncio.Queue[ClarifyJobEvent], None] = {}
        self.cancel: Callable[[], None] = cancel if callable(cancel) else (lambda: None)
        self.done = asyncio.Event()
        self.err = ""
        self.err_status = 0
        self.result: dict[str, Any] | None = None
        self.ctx: ClarifyJobContext | None = None
        self.task: asyncio.Task[Any] | None = None

    @property
    def issueID(self) -> str:
        return self.issue_id

    def started_at_wire(self) -> str:
        value = self.started_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        value = value.astimezone(dt.UTC)
        text = value.strftime("%Y-%m-%dT%H:%M:%S")
        if value.microsecond:
            text += f".{value.microsecond:06d}".rstrip("0")
        return text + "Z"

    def finished(self) -> bool:
        return self.done.is_set()

    def fail(self, status: int, msg: str) -> None:
        self.err = msg
        self.err_status = int(status)

    def publish(self, event: str, payload: Any) -> None:
        self.seq += 1
        item = ClarifyJobEvent(seq=self.seq, type=event, payload=payload)
        if event in ("thought", "open"):
            self.events.append(item)
            if len(self.events) > CLARIFY_THOUGHT_CAP:
                self.events = self.events[-CLARIFY_THOUGHT_CAP:]
        for queue in list(self.subs):
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> tuple[asyncio.Queue[ClarifyJobEvent], list[ClarifyJobEvent], Any, str, bool]:
        queue: asyncio.Queue[ClarifyJobEvent] = asyncio.Queue(maxsize=CLARIFY_QUEUE_CAP)
        replay = list(self.events)
        result = self.result
        err_msg = self.err
        done = self.finished()
        if not done:
            self.subs[queue] = None
        return queue, replay, result, err_msg, done

    def unsubscribe(self, queue: asyncio.Queue[ClarifyJobEvent]) -> None:
        self.subs.pop(queue, None)


def _normalize_started_at(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)
    return dt.datetime.now(dt.UTC)


class ClarifyJobOptions:
    """Options for one clarification job."""

    def __init__(self, hold_ready: bool = False, on_done: Any = None) -> None:
        self.hold_ready = bool(hold_ready)
        self.on_done = on_done

    @property
    def HoldReady(self) -> bool:
        return self.hold_ready

    @property
    def OnDone(self) -> Any:
        return self.on_done


class ClarifyHub:
    """Registry of clarify jobs with a bounded in-flight token pool."""

    def __init__(self, h: Any = None, repo: Any = None, sync: Any = None) -> None:
        self.h = h
        self.repo = repo if repo is not None else _owner_repo(h)
        if sync is None and h is not None:
            sync = getattr(h, "sync", None)
            if sync is None:
                server = getattr(h, "server", None)
                sync = getattr(server, "sync", None) if server is not None else None
        self.sync = sync
        self.jobs: dict[str, ClarifyJob] = {}
        self.tokens: asyncio.Queue[None] = asyncio.Queue(maxsize=CLARIFY_MAX_INFLIGHT)
        for _ in range(CLARIFY_MAX_INFLIGHT):
            self.tokens.put_nowait(None)
        self.exec: Any = None

    def runner(self) -> Any:
        if self.exec is not None:
            return self.exec
        h = self.h
        if h is not None:
            for name in ("clarify_run", "clarifyRun", "execute_clarify"):
                candidate = getattr(h, name, None)
                if callable(candidate):
                    return candidate
        return test_clarify_exec

    def add_inflight(self, job: ClarifyJob, coro: Any) -> asyncio.Task[Any]:
        async def _wrapped() -> None:
            token = None
            ctx = getattr(job, "ctx", None)
            if ctx is not None:
                token = _locale_language_context(ctx.language)
            try:
                await coro
            finally:
                if token is not None:
                    _locale_reset_context(token)
                _inflight_discard(task)

        task = asyncio.create_task(_wrapped())
        task.add_done_callback(_inflight_discard)
        _inflight_add(task)
        job.task = task
        return task


_inflight_tasks: set[asyncio.Task[Any]] = set()


def _inflight_add(task: asyncio.Task[Any]) -> None:
    _inflight_tasks.add(task)


def _inflight_discard(task: Any) -> None:
    if isinstance(task, asyncio.Task):
        _inflight_tasks.discard(task)


def set_clarify_exec_for_test(fn: Any) -> None:
    global _clarify_exec_override
    _clarify_exec_override = fn


def current_clarify_exec() -> Any:
    return _clarify_exec_override


async def test_clarify_exec(ctx: Any, issue: Any, request: Any, emit: Any = None) -> tuple[Any, str, dict[str, Any], None]:
    override = _clarify_exec_override
    if override is not None:
        return await gh.await_maybe(override(ctx, issue, request, emit))
    if callable(emit):
        result = emit("thought", {"kind": "thinking", "text": "test-analyze " + str(getattr(issue, "title", "") or "")})
        await gh.await_maybe(result)
    parsed = {
        "summary": "需要补充可验证的验收标准",
        "questions": [
            {
                "id": "q1",
                "question": "验收怎么确认？",
                "options": ["接口回归", "手工验收"],
                "multiSelect": False,
            }
        ],
        "ready": False,
    }
    raw = gh.go_json_marshal(parsed)
    return parsed, raw, {"analyzed": False, "reason": "test"}, None


def new_clarify_hub(h: Any) -> ClarifyHub:
    return ClarifyHub(h)


# ---------------------------------------------------------------------------
# Owner / repository helpers


def _resolve_hub(owner: Any) -> ClarifyHub | None:
    if isinstance(owner, ClarifyHub):
        return owner
    hub = getattr(owner, "jobs", None)
    if isinstance(hub, ClarifyHub):
        return hub
    return None


def _owner_repo(owner: Any) -> Any:
    if owner is None:
        return None
    if isinstance(owner, ClarifyHub):
        if owner.repo is not None:
            return owner.repo
        return _owner_repo(owner.h)
    if hasattr(owner, "issues") and hasattr(owner, "projects") and not isinstance(owner, type):
        return owner
    for name in ("repo", "store", "repository"):
        candidate = getattr(owner, name, None)
        if candidate is not None and callable(getattr(candidate, "issues", None)) is False:
            return candidate
    for name in ("repo", "store"):
        candidate = getattr(owner, name, None)
        if candidate is not None:
            return candidate
    server = getattr(owner, "server", None)
    if server is not None:
        store = getattr(server, "store", None)
        if store is None:
            store = getattr(server, "repo", None)
        if store is not None:
            return store
    return None


def _owner_sync(owner: Any) -> Any:
    if owner is None:
        return None
    if isinstance(owner, ClarifyHub):
        if owner.sync is not None:
            return owner.sync
        return _owner_sync(owner.h)
    sync = getattr(owner, "sync", None)
    if sync is not None:
        return sync
    server = getattr(owner, "server", None)
    if server is not None and getattr(server, "sync", None) is not None:
        return server.sync
    return None


def _issues_repo(owner: Any) -> Any:
    store = _owner_repo(owner)
    return getattr(store, "issues", None) if store is not None else None


async def _repo_issue(owner: Any, issue_id: str) -> Any:
    issues = _issues_repo(owner)
    if issues is None:
        return None
    issue_id = (issue_id or "").strip()
    if issue_id == "":
        return None
    try:
        return await gh.await_maybe(issues.issue(issue_id))
    except Exception:
        return None


async def _repo_issues(owner: Any) -> list[Any]:
    issues = _issues_repo(owner)
    if issues is None:
        return []
    try:
        values = await gh.await_maybe(issues.issues())
    except Exception:
        return []
    return list(values or [])


async def _repo_patch_issue(owner: Any, issue_id: str, fn: Any) -> Any:
    issues = _issues_repo(owner)
    if issues is None:
        raise ValueError("issue repository is not available")
    return await gh.await_maybe(issues.patch_issue(issue_id, fn))


async def _repo_put_issue(owner: Any, issue: Any) -> Any:
    issues = _issues_repo(owner)
    if issues is None:
        raise ValueError("issue repository is not available")
    return await gh.await_maybe(issues.put_issue(issue))


# ---------------------------------------------------------------------------
# Request helpers


@dataclasses.dataclass
class ClarifyTurn:
    role: str = ""
    content: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"role": self.role, "content": self.content}


@dataclasses.dataclass
class ChatClarifyRequest:
    project_id: str = ""
    repository_id: str = ""
    repository_ids: list[str] = dataclasses.field(default_factory=list)
    base_branch: str = ""
    repository_branches: dict[str, str] | None = None
    title: str = ""
    description: str = ""
    message: str = ""
    model: str = ""
    session_id: str = ""
    job_id: str = ""
    actor_user_id: int = 0
    language: str = ""
    history: list[ClarifyTurn] = dataclasses.field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "projectId": self.project_id,
            "title": self.title,
            "description": self.description,
            "message": self.message,
        }
        if self.repository_id:
            out["repositoryId"] = self.repository_id
        if self.repository_ids:
            out["repositoryIds"] = list(self.repository_ids)
        if self.base_branch:
            out["baseBranch"] = self.base_branch
        if self.repository_branches is not None:
            out["repositoryBranches"] = dict(self.repository_branches)
        if self.model:
            out["model"] = self.model
        if self.session_id:
            out["sessionId"] = self.session_id
        if self.job_id:
            out["jobId"] = self.job_id
        if self.history:
            out["history"] = [item.to_wire() for item in self.history]
        return out


@dataclasses.dataclass
class ClarificationSubmission:
    summary: str = ""
    ready: bool = False
    history: list[Any] = dataclasses.field(default_factory=list)
    questions: list[Any] = dataclasses.field(default_factory=list)
    retry: bool = False


_REQ_ALIASES: dict[str, tuple[str, ...]] = {
    "project_id": ("project_id", "projectId", "ProjectID"),
    "repository_id": ("repository_id", "repositoryId", "RepositoryID"),
    "repository_ids": ("repository_ids", "repositoryIds", "RepositoryIDs"),
    "base_branch": ("base_branch", "baseBranch", "BaseBranch"),
    "repository_branches": ("repository_branches", "repositoryBranches", "RepositoryBranches"),
    "title": ("title", "Title"),
    "description": ("description", "Description"),
    "message": ("message", "Message"),
    "model": ("model", "Model"),
    "session_id": ("session_id", "sessionId", "SessionID"),
    "job_id": ("job_id", "jobId", "JobID"),
    "actor_user_id": ("actor_user_id", "actorUserId", "ActorUserID"),
    "language": ("language", "Language"),
    "history": ("history", "History"),
    "summary": ("summary", "Summary"),
    "ready": ("ready", "Ready"),
    "questions": ("questions", "Questions"),
    "retry": ("retry", "Retry"),
}


def _req(request: Any, key: str, default: Any = None) -> Any:
    if request is None:
        return default
    aliases = _REQ_ALIASES.get(key, (key,))
    if isinstance(request, dict):
        for name in aliases:
            if name in request:
                value = request[name]
                return default if value is None else value
        return default
    for name in aliases:
        if hasattr(request, name):
            value = getattr(request, name)
            return default if value is None else value
    return default


def _req_str(request: Any, key: str, default: str = "") -> str:
    value = _req(request, key, None)
    if value is None:
        return default
    return value if isinstance(value, str) else str(value)


def _req_bool(request: Any, key: str) -> bool:
    value = _req(request, key, False)
    return bool(value)


def _req_int(request: Any, key: str) -> int:
    value = _req(request, key, 0)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _turn_from_any(item: Any) -> ClarifyTurn:
    if isinstance(item, ClarifyTurn):
        return ClarifyTurn(role=item.role, content=item.content)
    if isinstance(item, dict):
        return ClarifyTurn(
            role=str(item.get("role") or ""),
            content=str(item.get("content") or ""),
        )
    return ClarifyTurn(
        role=str(getattr(item, "role", "") or ""),
        content=str(getattr(item, "content", "") or ""),
    )


def _request_history(request: Any) -> list[ClarifyTurn]:
    raw = _req(request, "history", None)
    if not raw:
        return []
    out: list[ClarifyTurn] = []
    try:
        for item in raw:
            out.append(_turn_from_any(item))
    except TypeError:
        return []
    return out


def _request_language(request: Any) -> str:
    return _req_str(request, "language", "")


def _normalize_chat_request(request: Any) -> ChatClarifyRequest:
    if isinstance(request, ChatClarifyRequest):
        return request
    branches = _req(request, "repository_branches", None)
    if isinstance(branches, dict):
        branches_map: dict[str, str] | None = {str(k): str(v or "") for k, v in branches.items()}
    else:
        branches_map = None
    repo_ids_raw = _req(request, "repository_ids", None) or []
    repo_ids = [str(item or "") for item in repo_ids_raw] if isinstance(repo_ids_raw, (list, tuple)) else []
    return ChatClarifyRequest(
        project_id=_req_str(request, "project_id"),
        repository_id=_req_str(request, "repository_id"),
        repository_ids=repo_ids,
        base_branch=_req_str(request, "base_branch"),
        repository_branches=branches_map,
        title=_req_str(request, "title"),
        description=_req_str(request, "description"),
        message=_req_str(request, "message"),
        model=_req_str(request, "model"),
        session_id=_req_str(request, "session_id"),
        job_id=_req_str(request, "job_id"),
        actor_user_id=_req_int(request, "actor_user_id"),
        language=_request_language(request),
        history=_request_history(request),
    )


def chat_clarify_request_from_body(body: Any) -> ChatClarifyRequest:
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise gh.HTTPError(400, "invalid request body")
    return _normalize_chat_request(body)


def clarification_submission_from_body(body: Any) -> ClarificationSubmission:
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise gh.HTTPError(400, "invalid request body")
    from hhcortex.domain.models import ClarificationMessage, ClarificationQuestion

    history: list[Any] = []
    raw_history = body.get("history")
    if isinstance(raw_history, list):
        for item in raw_history:
            if isinstance(item, dict):
                history.append(ClarificationMessage(role=str(item.get("role") or ""), content=str(item.get("content") or "")))
    questions: list[Any] = []
    raw_questions = body.get("questions")
    if isinstance(raw_questions, list):
        for item in raw_questions:
            if isinstance(item, dict):
                try:
                    questions.append(ClarificationQuestion.from_wire(item))
                except Exception:
                    pass
    return ClarificationSubmission(
        summary=str(body.get("summary") or ""),
        ready=bool(body.get("ready")),
        history=history,
        questions=questions,
        retry=bool(body.get("retry")),
    )


# ---------------------------------------------------------------------------
# Job keys / history helpers


def composer_job_key(raw: str) -> str:
    raw = (raw or "").strip()
    raw = raw.removeprefix(COMPOSER_JOB_PREFIX)
    filtered = "".join(ch for ch in raw if ch.isascii() and (ch.isalnum() or ch in "-_"))
    if filtered == "":
        filtered = str(time.time_ns())
    if len(filtered) > 80:
        filtered = filtered[:80]
    return COMPOSER_JOB_PREFIX + filtered


def composer_public_job_id(job_id: str) -> str:
    value = job_id or ""
    if value.startswith(COMPOSER_JOB_PREFIX):
        return value[len(COMPOSER_JOB_PREFIX):]
    return value


def history_to_clarify(history: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in history or []:
        if isinstance(item, dict):
            out.append({"role": str(item.get("role") or ""), "content": str(item.get("content") or "")})
        else:
            out.append(
                {
                    "role": str(getattr(item, "role", "") or ""),
                    "content": str(getattr(item, "content", "") or ""),
                }
            )
    return out


# ---------------------------------------------------------------------------
# Token pool helpers


async def _token_wait(hub: ClarifyHub, ctx: ClarifyJobContext | None) -> bool:
    queue = hub.tokens
    try:
        queue.get_nowait()
        return True
    except asyncio.QueueEmpty:
        pass
    if ctx is None:
        await queue.get()
        return True
    get_task = asyncio.create_task(queue.get())
    ctx_task = asyncio.create_task(ctx.wait_terminated())
    try:
        done, _ = await asyncio.wait({get_task, ctx_task}, return_when=asyncio.FIRST_COMPLETED)
        if get_task in done:
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task
            return True
        get_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await get_task
        # A token that arrived at the same moment is still respected.
        try:
            queue.get_nowait()
            return True
        except asyncio.QueueEmpty:
            return False
    finally:
        for task in (get_task, ctx_task):
            if not task.done():
                task.cancel()


def _token_release(hub: ClarifyHub) -> None:
    with contextlib.suppress(asyncio.QueueFull):
        hub.tokens.put_nowait(None)


def _strip_git_cli_noise(value: str) -> str:
    stripped = _GIT_CLI_COLOR_RE.sub("", value or "")
    return " ".join(stripped.split())


# ---------------------------------------------------------------------------
# Stream-json extraction and clarification protocol parsing


def _json_reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def _json_loads(text: str) -> Any:
    return json.loads(text, parse_constant=_json_reject_constant)


def strip_json_fence(s: str) -> str:
    value = (s or "").strip()
    value = value.removeprefix("```json")
    value = value.removeprefix("```")
    value = value.removesuffix("```")
    return value.strip()


def _brace_object_parser(s: str) -> tuple[Any, bool]:
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None, False
    try:
        inner = _json_loads(s[start:end + 1])
    except (ValueError, TypeError):
        return None, False
    return inner, True


def unwrap_stream_json_envelope(v: Any) -> tuple[Any, bool]:
    if not isinstance(v, dict):
        return v, True
    kind = v.get("type")
    if kind == "result":
        result = v.get("result")
        if isinstance(result, str):
            start = result.find("{")
            end = result.rfind("}")
            if start >= 0 and end > start:
                try:
                    inner = _json_loads(result[start:end + 1])
                except (ValueError, TypeError):
                    inner = None
                if inner is not None:
                    return unwrap_stream_json_envelope(inner)
        elif isinstance(result, dict):
            return unwrap_stream_json_envelope(result)
    elif kind in ("assistant", "user"):
        message = v.get("message")
        if isinstance(message, dict):
            inner, _, ok = extract_clarify_json_from_event(message, _brace_object_parser)
            if ok:
                return inner, True
    return v, True


def parse_stream_json_object(s: str) -> tuple[Any, bool]:
    value = strip_json_fence(s)
    start = value.find("{")
    end = value.rfind("}")
    if start < 0 or end <= start:
        return None, False
    try:
        parsed = _json_loads(value[start:end + 1])
    except (ValueError, TypeError):
        return None, False
    return unwrap_stream_json_envelope(parsed)


def extract_clarify_json_from_event(event: dict[str, Any], try_parse: Callable[[str], tuple[Any, bool]]) -> tuple[Any, str, bool]:
    contents = event.get("content")
    if isinstance(contents, list):
        for block in reversed(contents):
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if isinstance(text, str):
                parsed, ok = try_parse(text)
                if ok:
                    return parsed, text, True
            content = block.get("content")
            if isinstance(content, str):
                parsed, ok = try_parse(content)
                if ok:
                    return parsed, content, True
    for key in ("result", "text", "content"):
        value = event.get(key)
        if isinstance(value, str):
            parsed, ok = try_parse(value)
            if ok:
                return parsed, value, True
    return None, "", False


def extract_clarify_result_json(raw: str) -> tuple[Any, str]:
    text = (raw or "").strip()

    def protocol(candidate: str) -> tuple[Any, bool]:
        value, ok = parse_stream_json_object(candidate)
        if not ok or not clarify_session.is_clarify_protocol_object(value):
            return None, False
        return value, True

    result_val: Any = None
    result_raw = ""
    fallback: Any = None
    fallback_raw = ""
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if line == "":
            continue
        try:
            event = _json_loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type in ("assistant", "user"):
            message = event.get("message")
            if isinstance(message, dict):
                value, source, ok = extract_clarify_json_from_event(message, protocol)
                if ok:
                    fallback, fallback_raw = value, source
        elif event_type == "result":
            message = event.get("result")
            if isinstance(message, str):
                value, ok = protocol(message)
                if ok:
                    result_val, result_raw = value, message
            elif isinstance(message, dict):
                value, ok = unwrap_stream_json_envelope(message)
                if ok and clarify_session.is_clarify_protocol_object(value):
                    result_val, result_raw = value, line
            if result_val is None:
                value, source, ok = extract_clarify_json_from_event(event, protocol)
                if ok:
                    result_val, result_raw = value, source
    if result_val is not None:
        return result_val, result_raw
    if fallback is not None:
        return fallback, fallback_raw
    value, ok = protocol(text)
    if ok:
        return value, text
    return None, ""


def clarify_summary_fallback(text: str) -> dict[str, Any]:
    return {"summary": text, "questions": [], "ready": False}


def clarify_thought_should_hide(s: str) -> bool:
    value = strip_json_fence(s)
    if value == "":
        return False
    if value[0] in ("{", "["):
        return True
    if '"questions"' in value and ('"summary"' in value or '"mcpCalls"' in value):
        return True
    start = value.find("{")
    end = value.rfind("}")
    if start < 0 or end <= start:
        return False
    try:
        parsed = _json_loads(value[start:end + 1])
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    has_summary = "summary" in parsed
    has_questions = "questions" in parsed
    has_calls = "mcpCalls" in parsed
    has_title = "suggestedTitle" in parsed
    return has_calls or has_title or (has_summary and has_questions)


def extract_clarify_protocol_object(s: str) -> dict[str, Any] | None:
    value = strip_json_fence(s)
    start = value.find("{")
    end = value.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = _json_loads(value[start:end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    has_summary = "summary" in parsed
    has_questions = "questions" in parsed
    has_calls = "mcpCalls" in parsed
    if has_calls or (has_summary and has_questions):
        return parsed
    return None


def clarify_tool_detail(name: str, input_value: Any) -> str:
    try:
        from .assistant_stream import _clarify_tool_detail
    except Exception:
        return ""
    return _clarify_tool_detail(name or "", input_value)


def clarify_stream_events(line: str) -> list[dict[str, str]]:
    try:
        event = _json_loads(line)
    except (ValueError, TypeError):
        return []
    if not isinstance(event, dict) or event.get("type") != "assistant":
        return []
    message = event.get("message")
    contents = message.get("content") if isinstance(message, dict) else None
    out: list[dict[str, str]] = []
    if not isinstance(contents, list):
        return out
    for block in contents:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking":
            raw = block.get("thinking")
            text = raw.strip() if isinstance(raw, str) else ""
            if text != "" and not clarify_thought_should_hide(text):
                out.append({"kind": "thinking", "text": text})
        elif kind == "text":
            raw = block.get("text")
            text = raw.strip() if isinstance(raw, str) else ""
            if text != "" and not clarify_thought_should_hide(text):
                out.append({"kind": "thinking", "text": text})
        elif kind == "tool_use":
            name = block.get("name")
            tool_name = name if isinstance(name, str) else ""
            out.append(
                {
                    "kind": "tool",
                    "tool": tool_name,
                    "detail": clarify_tool_detail(tool_name, block.get("input")),
                }
            )
    return out


# ---------------------------------------------------------------------------
# Option / question coercion


def first_non_empty(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


def any_slice(v: Any) -> tuple[list[Any] | None, bool]:
    if isinstance(v, list):
        return v, True
    if isinstance(v, tuple):
        return list(v), True
    return None, False


def _go_sprint(value: Any) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def string_value_of(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    text = _go_sprint(v).strip()
    if text == "" or text == "<nil>":
        return ""
    return text


def looks_like_json_dump(s: str) -> bool:
    value = (s or "").strip()
    if len(value) < 2:
        return False
    if value[0] not in ("{", "["):
        return False
    try:
        _json_loads(value)
    except (ValueError, TypeError):
        return False
    return True


def clarify_option_label(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        value = v.strip()
        if value == "":
            return ""
        if looks_like_json_dump(value):
            try:
                inner = _json_loads(value)
            except (ValueError, TypeError):
                return ""
            label = clarify_option_label(inner)
            if label != "":
                return label
            return ""
        return value
    if isinstance(v, dict):
        for key in ("label", "text", "value", "title", "question", "name"):
            label = clarify_option_label(v.get(key))
            if label != "":
                return label
        return ""
    if isinstance(v, (list, tuple)):
        return ""
    value = _go_sprint(v).strip()
    if looks_like_json_dump(value):
        return ""
    return value


def coerce_clarify_options(src: Any) -> list[str] | None:
    if src is None:
        return None
    if isinstance(src, str):
        value = src.strip()
        if value == "":
            return None
        try:
            decoded = _json_loads(value)
        except (ValueError, TypeError):
            decoded = None
            parsed_ok = False
        else:
            parsed_ok = isinstance(decoded, (list, tuple)) or decoded is None
        if parsed_ok:
            if decoded is None:
                return None
            items, ok = any_slice(decoded)
            if ok:
                return coerce_clarify_options(items)
        label = clarify_option_label(value)
        if label != "":
            return [label]
        return None
    items, ok = any_slice(src)
    if not ok:
        label = clarify_option_label(src)
        if label != "":
            return [label]
        return None
    out: list[str] = []
    for item in items:
        nested = coerce_clarify_options(item)
        if nested:
            out.extend(nested)
    return out


def _new_question(ident: str = "", question: str = "", options: Any = None, multi: bool = False, free: bool = False) -> Any:
    from hhcortex.domain.models import ClarificationQuestion

    return ClarificationQuestion(
        id=ident,
        question=question,
        options=list(options or []),
        multi_select=bool(multi),
        free_text=bool(free),
    )


def coerce_clarify_question_list(src: Any) -> list[Any] | None:
    items, ok = any_slice(src)
    if not ok or items is None:
        return None
    out: list[Any] = []
    for index, item in enumerate(items):
        ident = f"q{index + 1}"
        question = ""
        options: list[str] | None = None
        multi = False
        free = False
        if isinstance(item, str):
            question = item.strip()
        elif isinstance(item, dict):
            ident = first_non_empty(string_value_of(item.get("id")), ident)
            question = first_non_empty(
                string_value_of(item.get("question")),
                string_value_of(item.get("prompt")),
                string_value_of(item.get("text")),
            )
            options = coerce_clarify_options(item.get("options"))
            if isinstance(item.get("multiSelect"), bool):
                multi = bool(item.get("multiSelect"))
            if isinstance(item.get("freeText"), bool):
                free = bool(item.get("freeText"))
        else:
            continue
        if question.strip() == "" and len(options or []) == 0:
            continue
        out.append(_new_question(ident, question, options, multi, free))
    return out


def coerce_clarify_questions(typed: Any, raw: dict[str, Any] | None, parsed: Any) -> list[Any] | None:
    src: Any = None
    if isinstance(raw, dict):
        src = raw.get("questions")
    if src is None and isinstance(parsed, dict):
        src = parsed.get("questions")
    if src is None and typed:
        out: list[Any] = []
        for item in typed:
            options = coerce_clarify_options(getattr(item, "options", None))
            item.options = options if options is not None else []
            question = str(getattr(item, "question", "") or "")
            if question.strip() == "" and len(item.options) == 0:
                continue
            out.append(item)
        return out
    return coerce_clarify_question_list(src)


# ---------------------------------------------------------------------------
# Clarify model result


@dataclasses.dataclass
class ClarifyModelResult:
    summary: str = ""
    questions: Any = dataclasses.field(default_factory=list)
    ready: bool = False
    raw: dict[str, Any] | None = None

    @property
    def Summary(self) -> str:
        return self.summary

    @property
    def Questions(self) -> Any:
        return self.questions

    @property
    def Ready(self) -> bool:
        return self.ready

    def user_facing_ok(self) -> None:
        if self.raw is None:
            raise ValueError("模型未返回 JSON")
        if "mcpCalls" in self.raw and not self.ready and len(self.questions or []) == 0:
            raise ValueError("既没有 questions 也没有结论")
        if self.ready:
            if (self.summary or "").strip() == "":
                raise ValueError("ready 结论缺少 summary")
            return
        from .agent_tool_terminal import validate_submit_clarification

        validate_submit_clarification("zh", self)
        return

    def userFacingOK(self) -> None:
        return self.user_facing_ok()


def _normalize_json_value(value: Any) -> Any:
    try:
        encoded = gh.go_json_marshal(value)
        return _json_loads(encoded)
    except Exception:
        return None


def _fill_model_from_dict(result: ClarifyModelResult, value: dict[str, Any]) -> None:
    from hhcortex.domain.models import ClarificationQuestion

    summary = value.get("summary")
    result.summary = summary if isinstance(summary, str) else ""
    ready = value.get("ready")
    result.ready = bool(ready) if isinstance(ready, bool) else False
    questions: list[Any] | None = None
    raw_questions = value.get("questions")
    if isinstance(raw_questions, list):
        questions = []
        for item in raw_questions:
            if not isinstance(item, dict):
                break
            try:
                questions.append(ClarificationQuestion.from_wire(item))
            except Exception:
                break
    result.questions = questions
    try:
        result.raw = _json_loads(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    except Exception:
        result.raw = None


def parse_clarify_model(parsed: Any, raw: str) -> ClarifyModelResult:
    result = ClarifyModelResult(questions=None)
    if parsed is not None:
        normalized = _normalize_json_value(parsed)
        if isinstance(normalized, dict):
            _fill_model_from_dict(result, normalized)
    if result.raw is None:
        extracted, extracted_raw = extract_clarify_result_json(raw or "")
        if extracted is not None and extracted_raw != "":
            normalized = _normalize_json_value(extracted)
            if isinstance(normalized, dict):
                _fill_model_from_dict(result, normalized)
    result.questions = coerce_clarify_questions(result.questions, result.raw, parsed)
    proto = extract_clarify_protocol_object(result.summary)
    if isinstance(proto, dict):
        if not result.questions:
            result.questions = coerce_clarify_questions(None, proto, proto)
        proto_summary = proto.get("summary")
        if isinstance(proto_summary, str) and proto_summary.strip() != "" and not clarify_thought_should_hide(proto_summary):
            result.summary = proto_summary.strip()
    if clarify_thought_should_hide(result.summary):
        result.summary = ""
    if result.raw is None:
        return result
    result.raw["summary"] = result.summary
    if result.questions is None:
        result.raw["questions"] = None
    else:
        result.raw["questions"] = [
            item.to_wire() if callable(getattr(item, "to_wire", None)) else item for item in result.questions
        ]
    result.raw["ready"] = result.ready
    result.raw.pop("assessment", None)
    return result


def recover_native_clarification(raw: str) -> tuple[Any, str, bool]:
    parsed, extracted = extract_clarify_result_json((raw or "").strip())
    model = parse_clarify_model(parsed, extracted)
    try:
        model.user_facing_ok()
    except Exception:
        return None, raw, False
    if model.raw is None:
        return None, raw, False
    return model.raw, extracted, True


def clarification_api_payload(assessment: Any) -> dict[str, Any]:
    questions = [
        item.to_wire() if callable(getattr(item, "to_wire", None)) else item
        for item in (getattr(assessment, "questions", None) or [])
    ]
    return {
        "summary": str(getattr(assessment, "summary", "") or ""),
        "questions": questions,
        "ready": getattr(assessment, "status", "") == "ready",
    }


# ---------------------------------------------------------------------------
# Clarification persistence and submission helpers


def _now_utc_naive() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def promote_clarified_issue_todo(issue: Any) -> None:
    status = str(getattr(issue, "status", "") or "").strip().lower()
    if status in ("", "backlog"):
        issue.status = "todo"


def append_clarification_description(lang: Any, description: str, summary: str) -> str:
    summary = (summary or "").strip()
    if summary == "":
        return description
    heading = _text(lang, "## 慧核 澄清结论", "## HHCortex clarification conclusion")
    block = heading + "\n\n" + summary
    desc, _ = dispatch.split_clarification_description(description or "")
    desc = desc.rstrip(" \t\r\n")
    if desc == "":
        return block
    return desc + "\n\n" + block


def clarification_comment(issue: Any, summary: str) -> str:
    lang = getattr(getattr(issue, "clarification", None), "language", "") or ""
    source = _text(lang, "工作项", "work item")
    issue_source = str(getattr(issue, "source", "") or "")
    if issue_source == "gongfeng":
        source = _text(lang, "工蜂 Issue", "Gongfeng issue")
    elif issue_source == "tapd":
        source = _text(lang, "TAPD 需求", "TAPD requirement")
    heading = _text(lang, "## 慧核 澄清结论", "## HHCortex clarification conclusion")
    template = _text(
        lang,
        "%s\n\n%s\n\n---\n来源：%s `%s`，由慧核基于当前描述和用户回答生成。",
        "%s\n\n%s\n\n---\nHHCortex generated this conclusion for %s `%s` from the current description and answers.",
    )
    return template % (heading, (summary or "").strip(), source, str(getattr(issue, "id", "") or ""))


def issue_synced_from_tracker(issue: Any) -> bool:
    return getattr(issue, "external_ref", None) is not None and str(getattr(issue, "source", "") or "") in (
        "gongfeng",
        "tapd",
    )


def _submission_history(values: Any) -> list[Any]:
    if not values:
        return []
    from hhcortex.domain.models import ClarificationMessage

    out: list[Any] = []
    for item in values:
        if isinstance(item, ClarificationMessage):
            out.append(item)
        elif isinstance(item, dict):
            out.append(ClarificationMessage(role=str(item.get("role") or ""), content=str(item.get("content") or "")))
        else:
            out.append(
                ClarificationMessage(
                    role=str(getattr(item, "role", "") or ""),
                    content=str(getattr(item, "content", "") or ""),
                )
            )
    return out


def _submission_questions(values: Any) -> list[Any]:
    if not values:
        return []
    from hhcortex.domain.models import ClarificationQuestion

    out: list[Any] = []
    for item in values:
        if isinstance(item, ClarificationQuestion):
            out.append(item)
        elif isinstance(item, dict):
            try:
                out.append(ClarificationQuestion.from_wire(item))
            except Exception:
                pass
        else:
            out.append(item)
    return out


def apply_clarification_submission(issue: Any, request: Any) -> tuple[Any, None]:
    summary = _req_str(request, "summary", "").strip()
    ready = _req_bool(request, "ready")
    retry = _req_bool(request, "retry")
    if ready and not retry and summary == "":
        raise gh.HTTPError(400, "clarification summary is required")
    assessment = issue.clarification
    if not retry:
        assessment.summary = summary
        assessment.history = _submission_history(_req(request, "history", None))
        assessment.questions = _submission_questions(_req(request, "questions", None))
        if ready:
            assessment.status = "ready"
            promote_clarified_issue_todo(issue)
        else:
            assessment.status = "in_progress"
    if ready or retry:
        if (assessment.summary or "").strip() == "":
            raise gh.HTTPError(400, "clarification summary is required")
        fingerprint = _sha256_hex(assessment.summary)
        if assessment.write_back_status != "succeeded" or assessment.write_back_fingerprint != fingerprint:
            assessment.write_back_status = "pending"
            assessment.write_back_error = ""
            assessment.write_back_fingerprint = fingerprint
    issue.clarification = assessment
    if ready or retry:
        issue.description = append_clarification_description(
            assessment.language, issue.description, assessment.summary
        )
    return issue, None


def raw_summary_fallback(raw: dict[str, Any] | None) -> str:
    if not isinstance(raw, dict):
        return ""
    summary = raw.get("summary")
    return summary if isinstance(summary, str) else ""


def _stripped_raw_json(raw: dict[str, Any] | None) -> str:
    payload = copy.deepcopy(raw) if raw is not None else {}
    clarify_mcp.strip_clarify_mcp_calls(payload)
    return gh.go_json_marshal(payload)


async def hold_clarify_conclusion(owner: Any, issue_id: str, model: ClarifyModelResult) -> Any:
    try:
        model.user_facing_ok()
    except Exception as exc:
        raise ValueError(f"澄清结果无效，未保存原文: {exc}") from exc
    encoded = _stripped_raw_json(model.raw)

    async def patch(issue: Any) -> None:
        from hhcortex.domain.models import ClarificationMessage

        history = list(issue.clarification.history or [])
        history.append(ClarificationMessage(role="assistant", content=encoded))
        issue.clarification.history = history
        issue.clarification.questions = []
        issue.clarification.status = "in_progress"

    return await _repo_patch_issue(owner, issue_id, patch)


async def save_clarification_assessment(owner: Any, issue_id: str, result: ClarifyModelResult) -> Any:
    encoded = _stripped_raw_json(result.raw)

    async def patch(issue: Any) -> None:
        from hhcortex.domain.models import ClarificationMessage

        history = list(issue.clarification.history or [])
        history.append(ClarificationMessage(role="assistant", content=encoded))
        assessment = issue.clarification
        assessment.summary = (result.summary or "").strip()
        assessment.history = history
        assessment.questions = result.questions if result.questions is not None else []
        if result.ready:
            if assessment.summary == "":
                assessment.summary = raw_summary_fallback(result.raw).strip()
            if assessment.summary == "":
                raise ValueError("clarification summary is required")
            assessment.status = "ready"
            issue.description = append_clarification_description(
                assessment.language, issue.description, assessment.summary
            )
            promote_clarified_issue_todo(issue)
            fingerprint = _sha256_hex(assessment.summary)
            if assessment.write_back_status != "succeeded" or assessment.write_back_fingerprint != fingerprint:
                assessment.write_back_status = "pending"
                assessment.write_back_error = ""
                assessment.write_back_fingerprint = fingerprint
        else:
            assessment.status = "in_progress"
        issue.clarification = assessment

    return await _repo_patch_issue(owner, issue_id, patch)


async def persist_clarify_outcome(owner: Any, issue_id: str, parsed: Any, raw: str) -> Any:
    model = parse_clarify_model(parsed, raw)
    try:
        model.user_facing_ok()
    except Exception as exc:
        raise ValueError(f"澄清结果无效，未保存原文: {exc}") from exc
    stored = await save_clarification_assessment(owner, issue_id, model)
    if getattr(stored.clarification, "status", "") != "ready":
        return stored
    sync = _owner_sync(owner)
    source = str(getattr(stored, "source", "") or "")
    if (
        (getattr(stored, "external_ref", None) is None or source not in ("gongfeng", "tapd") or sync is None)
        and getattr(stored.clarification, "write_back_status", "") == "pending"
    ):
        async def patch(issue: Any) -> None:
            issue.clarification.write_back_status = "skipped"

        return await _repo_patch_issue(owner, issue_id, patch)
    return stored


# ---------------------------------------------------------------------------
# Analyzing state helpers


async def mark_issue_analyzing(owner: Any, issue_id: str, message: str, request: Any) -> Any:
    from hhcortex.domain.models import ClarificationMessage

    request_history = _request_history(request)
    language_code = _request_language(request)

    async def patch(issue: Any) -> None:
        started = issue.clarification.started_at
        if started is None or (isinstance(started, dt.datetime) and started.year <= 1):
            issue.clarification.started_at = _now_utc_naive()
        history = list(issue.clarification.history or [])
        if request_history:
            history = [ClarificationMessage(role=item.role, content=item.content) for item in request_history]
        if message != "" and (
            not history
            or str(history[-1].role or "").casefold() != "user"
            or str(history[-1].content or "") != message
        ):
            history.append(ClarificationMessage(role="user", content=message))
        issue.clarification.history = history
        issue.clarification.status = "analyzing"
        issue.clarification.language = str(language_code or "")

    return await _repo_patch_issue(owner, issue_id, patch)


def _benign_revert_cause(cause: Any) -> bool:
    if cause is None:
        return True
    if isinstance(cause, (ClarifyCanceledError, ClarifyDeadlineError)):
        return True
    text = str(cause)
    return text in ("context canceled", "context deadline exceeded")


async def revert_analyzing(owner: Any, issue_id: str, cause: Any) -> None:
    benign = _benign_revert_cause(cause)
    cause_text = "" if benign or cause is None else str(cause)

    async def patch(issue: Any) -> None:
        if issue.clarification.status != "analyzing":
            return
        if issue.clarification.questions:
            issue.clarification.status = "in_progress"
        else:
            issue.clarification.status = "needs_user"
        if not benign:
            issue.clarification.write_back_error = cause_text
        return

    try:
        await _repo_patch_issue(owner, issue_id, patch)
    except Exception:
        pass


async def remember_clarify_session(owner: Any, issue_id: str, session_id: str, user_id: int) -> None:
    issue_id = (issue_id or "").strip()
    session_id = (session_id or "").strip()
    if issue_id == "" or session_id == "":
        return
    if _owner_repo(owner) is None:
        return

    async def patch(issue: Any) -> None:
        issue.clarification.session_id = session_id
        issue.clarification.session_user_id = int(user_id or 0)

    try:
        await _repo_patch_issue(owner, issue_id, patch)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Job failure / completion helpers


def clarify_job_failure(ctx: ClarifyJobContext | None, err: Any) -> tuple[int, str]:
    lang = ctx.language if ctx is not None else _locale_from_context()
    ctx_err = ctx.err() if ctx is not None else None
    if ctx_err == "context deadline exceeded":
        return 504, _text(
            lang,
            "AI 分析超时（10 分钟），请重试或简化需求描述",
            "Analysis timed out after 10 minutes. Try again or simplify the work item description.",
        )
    if ctx_err == "context canceled":
        return 500, _text(lang, "澄清已取消", "Clarification was canceled.")
    message = str(err) if err is not None else ""
    if _lang_of(lang) == "en":
        message = language.english_error_message(message, 500)
    return 500, message


def _empty_model() -> ClarifyModelResult:
    return ClarifyModelResult(questions=None)


def _opt_hold_ready(opts: Any) -> bool:
    if opts is None:
        return False
    if isinstance(opts, dict):
        if "hold_ready" in opts:
            return bool(opts.get("hold_ready"))
        return bool(opts.get("HoldReady"))
    value = getattr(opts, "hold_ready", None)
    if value is None:
        value = getattr(opts, "HoldReady", False)
    return bool(value)


def _opt_on_done(opts: Any) -> Any:
    if opts is None:
        return None
    if isinstance(opts, dict):
        return opts.get("on_done", opts.get("OnDone"))
    callback = getattr(opts, "on_done", None)
    if callback is None:
        callback = getattr(opts, "OnDone", None)
    return callback


async def _call_on_done(callback: Any, model: ClarifyModelResult, err: Exception | None) -> None:
    if not callable(callback):
        return
    try:
        await gh.await_maybe(callback(model, err))
    except Exception:
        logger.exception("clarify job onDone callback failed")


def _schedule_job_removal(hub: ClarifyHub | None, issue_id: str, job: ClarifyJob) -> None:
    if hub is None:
        return

    def _remove() -> None:
        if hub.jobs.get(issue_id) is job:
            hub.jobs.pop(issue_id, None)

    try:
        loop = asyncio.get_running_loop()
        handle = loop.call_later(CLARIFY_REMOVAL_DELAY_SECONDS, _remove)
        job.removal_handle = handle
    except RuntimeError:
        return


def _finish_job(hub: ClarifyHub | None, issue_id: str, job: ClarifyJob) -> None:
    with contextlib.suppress(Exception):
        job.cancel()
    job.done.set()
    _schedule_job_removal(hub, issue_id, job)


async def _invoke_exec(
    hub: ClarifyHub,
    ctx: ClarifyJobContext,
    issue: Any,
    request: Any,
    emit: Any,
) -> tuple[Any, str, Any, Exception | None]:
    runner = hub.runner()

    async def _call() -> Any:
        return await gh.await_maybe(runner(ctx, issue, request, emit))

    task = asyncio.create_task(_call())
    ctx_task = asyncio.create_task(ctx.wait_terminated())
    try:
        done, _ = await asyncio.wait({task, ctx_task}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task
            try:
                result = task.result()
            except asyncio.CancelledError as exc:
                if ctx.error() is not None:
                    return None, "", None, ctx.error()
                return None, "", None, ClarifyCanceledError() if not isinstance(exc, Exception) else exc
            except Exception as exc:
                return None, "", None, exc
            if isinstance(result, tuple) and len(result) == 4:
                parsed, raw, repo_info, err = result
                error = err if isinstance(err, BaseException) else (Exception(str(err)) if err else None)
                return parsed, str(raw or ""), repo_info, error
            if isinstance(result, tuple) and len(result) == 3:
                parsed, raw, repo_info = result
                return parsed, str(raw or ""), repo_info, None
            return result, "", None, None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        error = ctx_task.result() if ctx_task.done() and not ctx_task.cancelled() else None
        if not isinstance(error, Exception):
            error = ctx.error() or ClarifyCanceledError()
        return None, "", None, error
    finally:
        for pending in (task, ctx_task):
            if not pending.done():
                pending.cancel()


def _make_emit(job: ClarifyJob) -> Callable[[str, Any], None]:
    def emit(event: str, payload: Any) -> None:
        if event in ("thought", "open"):
            job.publish(event, payload)

    return emit


async def run_clarify_job(
    owner: Any,
    ctx: ClarifyJobContext,
    job: ClarifyJob,
    issue_id: str,
    request: Any,
    opts: Any = None,
) -> None:
    hub = _resolve_hub(owner)
    if hub is None:
        hub = ClarifyHub(owner)
        with contextlib.suppress(Exception):
            owner.jobs = hub
    normalized_request = _normalize_chat_request(request)
    hold_ready = _opt_hold_ready(opts)
    on_done = _opt_on_done(opts)
    acquired = False
    pending_done: tuple[ClarifyModelResult, Exception | None] | None = None
    try:
        try:
            hub.tokens.get_nowait()
            acquired = True
        except asyncio.QueueEmpty:
            acquired = await _token_wait(hub, ctx)
            if not acquired:
                status, msg = clarify_job_failure(ctx, ctx.error())
                job.fail(status, msg)
                await revert_analyzing(owner, issue_id, ctx.error() or ctx.err())
                await _call_on_done(on_done, _empty_model(), Exception(msg))
                return
        issue = await _repo_issue(owner, issue_id)
        if issue is None:
            job.fail(500, "issue not found")
            await _call_on_done(
                on_done,
                _empty_model(),
                Exception(_text(ctx.language, "需求不存在", "Work item not found.")),
            )
            return
        emit = _make_emit(job)
        parsed, raw, repo_info, err = await _invoke_exec(hub, ctx, issue, normalized_request, emit)
        if err is not None:
            status, msg = clarify_job_failure(ctx, err)
            job.fail(status, msg)
            if ctx.err() is not None:
                await revert_analyzing(owner, issue_id, ctx.error() or ctx.err())
            else:
                await revert_analyzing(owner, issue_id, Exception(msg))
            job.publish("error", {"error": msg})
            await _call_on_done(on_done, _empty_model(), Exception(msg))
            return
        model = parse_clarify_model(parsed, raw)
        try:
            if hold_ready and model.ready:
                stored = await hold_clarify_conclusion(owner, issue_id, model)
            else:
                stored = await persist_clarify_outcome(owner, issue_id, parsed, raw)
        except Exception as persist_err:
            if hold_ready:
                await revert_analyzing(owner, issue_id, None)
            status, msg = clarify_job_failure(ctx, persist_err)
            job.fail(status, msg)
            job.publish("error", {"error": msg})
            await _call_on_done(on_done, _empty_model(), Exception(msg))
            return
        pending_done = (model, None)
        stored_clarification = getattr(stored, "clarification", None)
        result = {
            "result": raw,
            "parsed": clarification_api_payload(stored_clarification) if stored_clarification is not None else {},
            "repository": repo_info,
            "issue": stored,
        }
        job.result = result
        job.publish("done", result)
    finally:
        if pending_done is not None:
            await _call_on_done(on_done, pending_done[0], pending_done[1])
        if acquired:
            _token_release(hub)
        _finish_job(hub, issue_id, job)


async def run_composer_clarify_job(
    owner: Any,
    ctx: ClarifyJobContext,
    job: ClarifyJob,
    issue: Any,
    request: Any,
) -> None:
    hub = _resolve_hub(owner)
    if hub is None:
        hub = ClarifyHub(owner)
    normalized_request = _normalize_chat_request(request)
    lang = ctx.language
    acquired = False
    try:
        try:
            hub.tokens.get_nowait()
            acquired = True
        except asyncio.QueueEmpty:
            job.publish(
                "thought",
                {"kind": "status", "text": _text(lang, "分析排队中…", "Analysis queued…")},
            )
            acquired = await _token_wait(hub, ctx)
            if not acquired:
                status, msg = clarify_job_failure(ctx, ctx.error())
                if ctx.err() == "context canceled":
                    msg = _text(lang, "分析已取消", "Analysis was canceled.")
                job.fail(status, msg)
                return
        emit = _make_emit(job)
        parsed, raw, repo_info, err = await _invoke_exec(hub, ctx, issue, normalized_request, emit)
        if err is not None:
            status, msg = clarify_job_failure(ctx, err)
            ctx_err = ctx.err()
            if ctx_err == "context canceled":
                msg = _text(lang, "分析已取消", "Analysis was canceled.")
            elif ctx_err is None:
                msg = _text(lang, "AI 分析失败: ", "AI analysis failed: ") + msg
            job.fail(status, msg)
            job.publish("error", {"error": msg})
            return
        session_id = ""
        if isinstance(repo_info, dict) and isinstance(repo_info.get("sessionId"), str):
            session_id = repo_info.get("sessionId") or ""
        result = {
            "result": raw,
            "parsed": parsed,
            "repository": repo_info,
            "sessionId": session_id,
            "jobId": composer_public_job_id(job.issue_id),
            "startedAt": job.started_at_wire(),
        }
        job.result = result
        job.publish("done", result)
    finally:
        if acquired:
            _token_release(hub)
        _finish_job(hub, job.issue_id, job)


# ---------------------------------------------------------------------------
# Job start / cancel / lifecycle


def _clarification_kickoff() -> str:
    try:
        from hhcortex.domain.issue import ClarificationKickoff

        return ClarificationKickoff
    except Exception:
        return "请先检查这张工作项的描述和相关代码，告诉我还缺哪些关键信息。"


def _predecessor_active(owner: Any) -> bool:
    hub = _resolve_hub(owner)
    predicate = None
    for candidate in (owner, hub.h if hub is not None else None, getattr(owner, "server", None)):
        if candidate is None:
            continue
        value = getattr(candidate, "predecessor", None)
        if value is not None:
            predicate = value
            break
    if predicate is None:
        return False
    if isinstance(predicate, bool):
        return predicate
    for name in ("is_set", "done"):
        method = getattr(predicate, name, None)
        if callable(method):
            try:
                return not bool(method())
            except Exception:
                break
    try:
        return not bool(predicate)
    except Exception:
        return False


def predecessor_active(owner: Any) -> bool:
    return _predecessor_active(owner)


def job_running(owner: Any, issue_id: str) -> bool:
    if owner is None or not issue_id:
        return False
    hub = _resolve_hub(owner)
    if hub is None:
        return False
    job = hub.jobs.get(issue_id)
    return job is not None and not job.finished()


async def ensure_clarify_job(owner: Any, issue: Any, request: Any) -> ClarifyJob:
    return await start_clarify_job(owner, issue, request, None)


async def start_clarify_job(owner: Any, issue: Any, request: Any, opts: Any = None) -> ClarifyJob:
    issue_id = str(getattr(issue, "id", "") or "")
    if issue_id.strip() == "":
        raise ValueError("issue id is required")
    hub = _resolve_hub(owner)
    if hub is None:
        hub = ClarifyHub(owner)
        with contextlib.suppress(Exception):
            owner.jobs = hub
    existing = hub.jobs.get(issue_id)
    if existing is not None and not existing.finished():
        return existing
    if _predecessor_active(owner):
        current = await _repo_issue(owner, issue_id)
        if current is not None and getattr(current.clarification, "status", "") == "analyzing":
            raise ValueError("澄清仍在进行（服务升级中），请稍后刷新查看结果")
    normalized = _normalize_chat_request(request)
    ctx = ClarifyJobContext(normalized.language, CLARIFY_JOB_TIMEOUT_SECONDS)
    job = ClarifyJob(issue_id=issue_id, cancel=ctx.cancel, started_at=_normalize_started_at(None))
    job.ctx = ctx
    hub.jobs[issue_id] = job
    message = (normalized.message or "").strip()
    if message == "":
        message = clarify_session.clarify_message_text(
            normalized.language, _clarification_kickoff()
        )
    run_request = dataclasses.replace(normalized, message=message)
    try:
        await mark_issue_analyzing(owner, issue_id, message, run_request)
    except Exception:
        ctx.cancel()
        if hub.jobs.get(issue_id) is job:
            hub.jobs.pop(issue_id, None)
        raise
    hub.add_inflight(job, run_clarify_job(owner, ctx, job, issue_id, run_request, opts))
    return job


async def ensure_composer_job(owner: Any, issue: Any, request: Any) -> ClarifyJob:
    hub = _resolve_hub(owner)
    if owner is None or hub is None:
        raise ValueError("clarify hub not ready")
    normalized = _normalize_chat_request(request)
    job_id = composer_job_key(normalized.job_id)
    existing = hub.jobs.get(job_id)
    if existing is not None and not existing.finished():
        return existing
    ctx = ClarifyJobContext(normalized.language, CLARIFY_JOB_TIMEOUT_SECONDS)
    job = ClarifyJob(issue_id=job_id, cancel=ctx.cancel, started_at=_normalize_started_at(None))
    job.ctx = ctx
    hub.jobs[job_id] = job
    hub.add_inflight(job, run_composer_clarify_job(owner, ctx, job, issue, normalized))
    return job


def cancel_clarify_job(owner: Any, issue_id: str) -> bool:
    hub = _resolve_hub(owner)
    if hub is None:
        return False
    job = hub.jobs.get(issue_id)
    if job is None or job.finished():
        return False
    job.cancel()
    return True


async def _active_bot_clarify_issue(owner: Any, issue_id: str) -> bool:
    store = _owner_repo(owner)
    if store is None:
        return False
    assistant = None
    with contextlib.suppress(Exception):
        assistant = getattr(store, "assistant", None)
    method = getattr(assistant, "active_bot_clarify_issue", None) if assistant is not None else None
    if not callable(method):
        return False
    try:
        return bool(await gh.await_maybe(method(issue_id)))
    except Exception:
        return False


async def resume_clarify_issue(owner: Any, issue_id: str) -> None:
    issue_id = (issue_id or "").strip()
    if issue_id == "" or owner is None or _owner_repo(owner) is None:
        return
    if await _active_bot_clarify_issue(owner, issue_id):
        return
    issue = await _repo_issue(owner, issue_id)
    if issue is None:
        return
    try:
        from hhcortex.domain.issue import should_resume_clarification

        should_resume = bool(should_resume_clarification(issue))
    except Exception:
        should_resume = issue_id.strip() != "" and getattr(issue.clarification, "status", "") == "analyzing"
    if not should_resume:
        return
    if job_running(owner, issue_id):
        return
    history = [
        ClarifyTurn(role=item.get("role", ""), content=item.get("content", ""))
        for item in history_to_clarify(getattr(issue.clarification, "history", None))
    ]
    request = ChatClarifyRequest(
        message=_clarification_kickoff(),
        history=history,
        language=str(getattr(issue.clarification, "language", "") or ""),
    )
    try:
        await ensure_clarify_job(owner, issue, request)
    except Exception as exc:
        logger.info("resume clarify %s: %s", issue_id, exc)


async def recover_clarify_jobs(owner: Any) -> None:
    if owner is None or _owner_repo(owner) is None:
        return
    for issue in await _repo_issues(owner):
        if getattr(getattr(issue, "clarification", None), "status", "") == "analyzing":
            await resume_clarify_issue(owner, getattr(issue, "id", ""))


# ---------------------------------------------------------------------------
# SSE streaming


def _sse_frame(event: str, payload: Any) -> bytes:
    try:
        raw = gh.go_json_marshal(payload)
    except Exception:
        return b""
    return f"event: {event}\ndata: {raw}\n\n".encode()


async def _is_disconnected(request: Any) -> bool:
    fn = getattr(request, "is_disconnected", None)
    if not callable(fn):
        return False
    try:
        return bool(await gh.await_maybe(fn()))
    except Exception:
        return False


def _after_param(request: Any) -> int:
    raw = gh.query(request, "after", "")
    try:
        return int((raw or "").strip())
    except (TypeError, ValueError):
        return 0


async def stream_clarify_job_chunks(owner: Any, request: Any, job: ClarifyJob):
    """Yield SSE frames for one clarify job."""
    after = _after_param(request)
    queue, replay, result, err_msg, done = job.subscribe()
    try:
        if job.issue_id.startswith(COMPOSER_JOB_PREFIX):
            frame = _sse_frame(
                "job",
                {"jobId": composer_public_job_id(job.issue_id), "startedAt": job.started_at_wire()},
            )
            if frame:
                yield frame
        for item in replay:
            if item.seq <= after:
                continue
            frame = _sse_frame(item.type, item.payload)
            if frame:
                yield frame
        if done:
            if err_msg != "":
                frame = _sse_frame("error", {"error": err_msg})
                if frame:
                    yield frame
                return
            if result is not None:
                frame = _sse_frame("done", result)
                if frame:
                    yield frame
            return
        loop = asyncio.get_running_loop()
        next_ping = loop.time() + CLARIFY_HEARTBEAT_SECONDS
        while True:
            if await _is_disconnected(request):
                return
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                if job.done.is_set():
                    if job.err != "":
                        frame = _sse_frame("error", {"error": job.err})
                        if frame:
                            yield frame
                        return
                    if job.result is not None:
                        frame = _sse_frame("done", job.result)
                        if frame:
                            yield frame
                    return
                now = loop.time()
                if now >= next_ping:
                    yield b": heartbeat\n\n"
                    next_ping = now + CLARIFY_HEARTBEAT_SECONDS
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.05)
                except TimeoutError:
                    continue
            if item is None:
                continue
            if item.seq <= after:
                continue
            frame = _sse_frame(item.type, item.payload)
            if frame:
                yield frame
            if item.type in ("done", "error"):
                return
            if loop.time() >= next_ping:
                yield b": heartbeat\n\n"
                next_ping = loop.time() + CLARIFY_HEARTBEAT_SECONDS
    finally:
        job.unsubscribe(queue)


def subscribe_clarify_sse(owner: Any, request: Any, job: ClarifyJob) -> Response:
    return StreamingResponse(
        stream_clarify_job_chunks(owner, request, job),
        status_code=200,
        headers=dict(SSE_HEADERS),
    )


async def _wait_job_or_disconnect(request: Any, job: ClarifyJob) -> bool:
    while not job.done.is_set():
        if await _is_disconnected(request):
            return False
        try:
            await asyncio.wait_for(job.done.wait(), timeout=0.05)
        except TimeoutError:
            continue
    return True


async def follow_predecessor_clarify(owner: Any, request: Any, issue_id: str) -> Response:
    async def _generate():
        yield _sse_frame(
            "thought",
            {
                "kind": "status",
                "text": _text(
                    _request_lang(request),
                    "服务升级中，澄清仍在继续…",
                    "Clarification is continuing during the service upgrade…",
                ),
            },
        )
        loop = asyncio.get_running_loop()
        poll = 1.0
        next_poll = loop.time() + poll
        next_ping = loop.time() + CLARIFY_HEARTBEAT_SECONDS
        while True:
            if await _is_disconnected(request):
                return
            now = loop.time()
            if now >= next_ping:
                yield b": heartbeat\n\n"
                next_ping = now + CLARIFY_HEARTBEAT_SECONDS
            if now < next_poll:
                await asyncio.sleep(min(0.05, next_poll - now))
                continue
            next_poll = loop.time() + poll
            issue = await _repo_issue(owner, issue_id)
            if issue is None:
                yield _sse_frame("error", {"error": "issue not found"})
                return
            if getattr(issue.clarification, "status", "") != "analyzing":
                yield _sse_frame(
                    "done",
                    {"parsed": clarification_api_payload(issue.clarification), "issue": issue},
                )
                return
            hub = _resolve_hub(owner)
            job = hub.jobs.get(issue_id) if hub is not None else None
            if job is not None:
                async for chunk in stream_clarify_job_chunks(owner, request, job):
                    yield chunk
                return

    return StreamingResponse(_generate(), status_code=200, headers=dict(SSE_HEADERS))


# ---------------------------------------------------------------------------
# HTTP handlers


def _install_hub(owner: Any) -> ClarifyHub:
    hub = _resolve_hub(owner)
    if hub is None:
        hub = ClarifyHub(owner)
        with contextlib.suppress(Exception):
            owner.jobs = hub
    return hub


async def _decode_clarify_request(request: Request) -> ChatClarifyRequest | Response:
    try:
        body = await gh.decode(request)
    except gh.HTTPError as exc:
        return gh.respond(exc)
    try:
        return chat_clarify_request_from_body(body)
    except gh.HTTPError as exc:
        return gh.respond(exc)


async def handle_issue_clarify(owner: Any, request: Request, issue: Any, clarify_request: Any) -> Response:
    normalized = _normalize_chat_request(clarify_request)
    normalized.language = _request_lang(request)
    _install_hub(owner)
    try:
        job = await ensure_clarify_job(owner, issue, normalized)
    except Exception as exc:
        message = str(exc)
        status = 400
        if "not found" in message:
            status = 404
        elif "项目未配置" in message or "责任人" in message:
            status = 409
        return gh.json_response({"error": message}, status)
    accept = (gh.header(request, "accept", "") or "").lower()
    if "text/event-stream" in accept:
        return subscribe_clarify_sse(owner, request, job)
    completed = await _wait_job_or_disconnect(request, job)
    if not completed:
        return Response(status_code=200)
    if job.err != "":
        return gh.json_response({"error": job.err}, job.err_status or 500)
    return gh.json_response(job.result if job.result is not None else None, 200)


async def handle_composer_clarify(owner: Any, request: Request, issue: Any, clarify_request: Any) -> Response:
    normalized = _normalize_chat_request(clarify_request)
    normalized.language = _request_lang(request)
    try:
        job = await ensure_composer_job(owner, issue, normalized)
    except Exception as exc:
        return gh.json_response({"error": str(exc)}, 400)
    accept = (gh.header(request, "accept", "") or "").lower()
    if "text/event-stream" in accept:
        return subscribe_clarify_sse(owner, request, job)
    completed = await _wait_job_or_disconnect(request, job)
    if not completed:
        return Response(status_code=200)
    if job.err != "":
        return gh.json_response({"error": job.err}, job.err_status or 500)
    return gh.json_response(job.result if job.result is not None else None, 200)


async def run_chat_clarify(owner: Any, request: Request, issue: Any, clarify_request: Any) -> Response:
    normalized = _normalize_chat_request(clarify_request)
    try:
        feature_model.normalize_feature_model(normalized.model)
    except Exception as exc:
        return gh.json_response({"error": str(exc)}, 400)
    if str(getattr(issue, "id", "") or "").strip() != "":
        return await handle_issue_clarify(owner, request, issue, normalized)
    return await handle_composer_clarify(owner, request, issue, normalized)


async def chat_clarify(owner: Any, request: Request) -> Response:
    decoded = await _decode_clarify_request(request)
    if isinstance(decoded, Response):
        return decoded
    clarify_request = decoded
    if clarify_request.project_id == "":
        return gh.json_response({"error": "projectId is required"}, 400)
    store = _owner_repo(owner)
    projects = getattr(store, "projects", None) if store is not None else None
    project = None
    if projects is not None:
        try:
            project = await gh.await_maybe(projects.project(clarify_request.project_id))
        except Exception:
            project = None
    if project is None:
        return gh.json_response({"error": "project not found"}, 400)
    seen: set[str] = set()
    repo_ids: list[str] = []
    for raw_id in [*clarify_request.repository_ids, clarify_request.repository_id]:
        ident = str(raw_id or "").strip()
        if ident == "" or ident in seen:
            continue
        seen.add(ident)
        repo_ids.append(ident)
    from hhcortex.domain.issue import issue_effective_repository_ids
    from hhcortex.domain.models import Issue

    issue = Issue(
        project_id=clarify_request.project_id,
        repository_ids=repo_ids,
        base_branch=clarify_request.base_branch,
        repository_branches=clarify_request.repository_branches,
        title=clarify_request.title,
        description=clarify_request.description,
    )
    if repo_ids:
        issue.repository_id = repo_ids[0]
    if issue.base_branch != "" or issue.repository_branches is not None:
        ids = list(issue_effective_repository_ids(issue))
        if len(ids) == 0:
            default_repo = str(getattr(project, "default_repository_id", "") or "")
            if default_repo != "":
                ids = [default_repo]
        catalog = getattr(store, "catalog", None) if store is not None else None
        repositories: list[Any] = []
        for repository_id in ids:
            repository = None
            if catalog is not None:
                try:
                    repository = await gh.await_maybe(catalog.repository(repository_id))
                except Exception:
                    repository = None
            if repository is None or getattr(repository, "project_id", "") != issue.project_id:
                return gh.json_response({"error": "repository must belong to issue project"}, 400)
            repositories.append(repository)
        try:
            issue_base_branch.normalize_issue_repository_branches(issue, repositories)
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 400)
    if issue.title == "":
        issue.title = clarify_request.message
    if issue.description == "":
        issue.description = clarify_request.message
    extras = clarify_mcp.clarify_request_texts(clarify_request)
    clarify_mcp.hydrate_clarify_issue_from_text(issue, *extras)
    return await run_chat_clarify(owner, request, issue, clarify_request)


async def attach_chat_clarify(owner: Any, request: Request) -> Response:
    raw_id = (gh.query(request, "jobId", "") or "").strip()
    if raw_id == "":
        return gh.json_response({"error": "jobId is required"}, 400)
    hub = _resolve_hub(owner)
    if hub is None:
        return gh.json_response({"error": "没有正在进行的分析"}, 404)
    job_id = composer_job_key(raw_id)
    job = hub.jobs.get(job_id)
    if job is None:
        return gh.json_response({"error": "没有正在进行的分析"}, 404)
    return subscribe_clarify_sse(owner, request, job)


async def attach_issue_clarify(owner: Any, request: Request, issue: Any) -> Response:
    hub = _resolve_hub(owner)
    job = hub.jobs.get(getattr(issue, "id", "")) if hub is not None else None
    if job is None or job.finished():
        if getattr(issue.clarification, "status", "") == "analyzing" and _predecessor_active(owner):
            return await follow_predecessor_clarify(owner, request, getattr(issue, "id", ""))
        if getattr(issue.clarification, "status", "") == "analyzing":
            language_code = str(getattr(issue.clarification, "language", "") or "")
            if language_code == "":
                language_code = _request_lang(request)
            history = [
                ClarifyTurn(role=item.get("role", ""), content=item.get("content", ""))
                for item in history_to_clarify(getattr(issue.clarification, "history", None))
            ]
            clarify_request = ChatClarifyRequest(
                message=_clarification_kickoff(),
                history=history,
                language=language_code,
            )
            try:
                job = await ensure_clarify_job(owner, issue, clarify_request)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 409)
        else:
            return gh.json_response({"error": "没有正在进行的澄清"}, 404)
    return subscribe_clarify_sse(owner, request, job)


async def chat_clarify_cancel(owner: Any, request: Request) -> Response:
    body: Any = None
    try:
        body = await gh.decode_optional(request)
    except Exception:
        body = None
    job_id = ""
    if isinstance(body, dict):
        raw = body.get("jobId")
        job_id = str(raw or "").strip()
    if job_id == "":
        job_id = (gh.query(request, "jobId", "") or "").strip()
    if job_id != "":
        cancelled = cancel_clarify_job(owner, composer_job_key(job_id))
        return gh.json_response({"cancelled": bool(cancelled)}, 200)
    server = getattr(owner, "server", None) or owner
    if ac.auth_required() and not await ac.is_platform_admin(request, server):
        return gh.json_response({"cancelled": False}, 200)
    hub = _resolve_hub(owner)
    cancels = getattr(owner, "clarify_cancels", None)
    if not isinstance(cancels, dict) and hub is not None and hub.h is not None:
        cancels = getattr(hub.h, "clarify_cancels", None)
    if isinstance(cancels, dict):
        for callback in list(cancels.values()):
            if callable(callback):
                with contextlib.suppress(Exception):
                    callback()
        cancels.clear()
    if hub is not None:
        ids = [key for key in list(hub.jobs) if str(key).startswith(COMPOSER_JOB_PREFIX)]
        for key in ids:
            cancel_clarify_job(owner, key)
    return gh.json_response({"cancelled": True}, 200)


async def _issue_from_request(owner: Any, request: Request) -> Any:
    issue_id = runs_helpers.path_param(request, "id", "")
    if not issue_id:
        scope = getattr(request, "scope", None) or {}
        params = scope.get("path_params") or {}
        issue_id = str(params.get("id") or "")
    if not issue_id:
        state = getattr(request, "state", None)
        params = getattr(state, "path_params", None) or {}
        issue_id = str(params.get("id") or "")
    if not issue_id:
        return None
    return await _repo_issue(owner, issue_id)


async def chat_clarify_issue(owner: Any, request: Request, issue: Any = None) -> Response:
    if issue is None:
        issue = await _issue_from_request(owner, request)
    if issue is None:
        return gh.json_response({"error": "issue not found"}, 404)
    if request.method.upper() == "GET":
        return await attach_issue_clarify(owner, request, issue)
    decoded = await _decode_clarify_request(request)
    if isinstance(decoded, Response):
        return decoded
    return await run_chat_clarify(owner, request, issue, decoded)


async def cancel_chat_clarify_issue(owner: Any, request: Request, issue: Any = None) -> Response:
    if issue is None:
        issue = await _issue_from_request(owner, request)
    issue_id = ""
    if issue is not None:
        issue_id = str(getattr(issue, "id", "") or "")
    if issue_id == "":
        issue_id = runs_helpers.path_param(request, "id", "")
    cancelled = cancel_clarify_job(owner, issue_id)
    return gh.json_response({"cancelled": bool(cancelled)}, 200)


async def run_assistant_cli(
    prompt: str,
    model: str = "",
    system_prompt: str = "",
    user_id: int = 0,
    **kwargs: Any,
) -> str:
    """Duck-typed bridge to the assistant CLI runner, loaded lazily."""
    for module_name in ("hhcortex.httpapi.assistant", "hhcortex.httpapi.assistant_cli"):
        try:
            module = __import__(module_name, fromlist=["run_assistant_cli"])
        except Exception:
            logger.debug("optional collaborator %s unavailable", module_name, exc_info=True)
            continue
        fn = getattr(module, "run_assistant_cli", None)
        if callable(fn):
            result = await gh.await_maybe(
                fn(prompt, model=model, system_prompt=system_prompt, user_id=user_id, **kwargs)
            )
            if isinstance(result, tuple):
                return str(result[0] or "")
            return str(result or "")
    raise RuntimeError("assistant CLI runner is not available")


# Restricted on purpose: only helpers that are safe for other lanes live here.
def _generate_job_id() -> str:
    return secrets.token_hex(8)


def _truncate_clarify(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------------------
# Mixin


class StreamClarifyJobsMixin:
    """Clarification hub/job/SSE helpers mixed into the stream handlers."""

    def clarify_hub(self) -> ClarifyHub:
        hub = getattr(self, "jobs", None)
        if not isinstance(hub, ClarifyHub):
            hub = ClarifyHub(self)
            self.jobs = hub
        return hub

    def job_running(self, issue_id: str) -> bool:
        return job_running(self, issue_id)

    def jobRunning(self, issue_id: str) -> bool:
        return job_running(self, issue_id)

    async def resume_clarify_issue(self, issue_id: str) -> None:
        await resume_clarify_issue(self, issue_id)

    async def resumeClarifyIssue(self, issue_id: str) -> None:
        await resume_clarify_issue(self, issue_id)

    async def recover_clarify_jobs(self) -> None:
        await recover_clarify_jobs(self)

    async def recoverClarifyJobs(self) -> None:
        await recover_clarify_jobs(self)

    async def ensure_clarify_job(self, issue: Any, request: Any) -> ClarifyJob:
        return await ensure_clarify_job(self, issue, request)

    async def ensureClarifyJob(self, issue: Any, request: Any) -> ClarifyJob:
        return await ensure_clarify_job(self, issue, request)

    async def start_clarify_job(self, issue: Any, request: Any, opts: Any = None) -> ClarifyJob:
        return await start_clarify_job(self, issue, request, opts)

    async def startClarifyJob(self, issue: Any, request: Any, opts: Any = None) -> ClarifyJob:
        return await start_clarify_job(self, issue, request, opts)

    async def ensure_composer_job(self, issue: Any, request: Any) -> ClarifyJob:
        return await ensure_composer_job(self, issue, request)

    async def ensureComposerJob(self, issue: Any, request: Any) -> ClarifyJob:
        return await ensure_composer_job(self, issue, request)

    async def run_clarify_job(
        self,
        ctx: ClarifyJobContext,
        job: ClarifyJob,
        issue_id: str,
        request: Any,
        opts: Any = None,
    ) -> None:
        await run_clarify_job(self, ctx, job, issue_id, request, opts)

    async def runClarifyJob(
        self,
        ctx: ClarifyJobContext,
        job: ClarifyJob,
        issue_id: str,
        request: Any,
        *opts: Any,
    ) -> None:
        opt = opts[0] if opts else None
        await run_clarify_job(self, ctx, job, issue_id, request, opt)

    async def run_composer_clarify_job(
        self,
        ctx: ClarifyJobContext,
        job: ClarifyJob,
        issue: Any,
        request: Any,
    ) -> None:
        await run_composer_clarify_job(self, ctx, job, issue, request)

    async def runComposerClarifyJob(
        self,
        ctx: ClarifyJobContext,
        job: ClarifyJob,
        issue: Any,
        request: Any,
    ) -> None:
        await run_composer_clarify_job(self, ctx, job, issue, request)

    def cancel_clarify_job(self, issue_id: str) -> bool:
        return cancel_clarify_job(self, issue_id)

    def cancelClarifyJob(self, issue_id: str) -> bool:
        return cancel_clarify_job(self, issue_id)

    async def mark_issue_analyzing(self, issue_id: str, message: str, request: Any) -> Any:
        return await mark_issue_analyzing(self, issue_id, message, request)

    async def markIssueAnalyzing(self, issue_id: str, message: str, request: Any) -> Any:
        return await mark_issue_analyzing(self, issue_id, message, request)

    async def revert_analyzing(self, issue_id: str, cause: Any) -> None:
        await revert_analyzing(self, issue_id, cause)

    async def revertAnalyzing(self, issue_id: str, cause: Any) -> None:
        await revert_analyzing(self, issue_id, cause)

    async def remember_clarify_session(self, issue_id: str, session_id: str, user_id: int) -> None:
        await remember_clarify_session(self, issue_id, session_id, user_id)

    async def rememberClarifySession(self, issue_id: str, session_id: str, user_id: int) -> None:
        await remember_clarify_session(self, issue_id, session_id, user_id)

    async def hold_clarify_conclusion(self, issue_id: str, model: ClarifyModelResult) -> Any:
        return await hold_clarify_conclusion(self, issue_id, model)

    async def holdClarifyConclusion(self, issue_id: str, model: ClarifyModelResult) -> Any:
        return await hold_clarify_conclusion(self, issue_id, model)

    async def persist_clarify_outcome(self, issue_id: str, parsed: Any, raw: str) -> Any:
        return await persist_clarify_outcome(self, issue_id, parsed, raw)

    async def persistClarifyOutcome(self, issue_id: str, parsed: Any, raw: str) -> Any:
        return await persist_clarify_outcome(self, issue_id, parsed, raw)

    async def save_clarification_assessment(self, issue_id: str, result: ClarifyModelResult) -> Any:
        return await save_clarification_assessment(self, issue_id, result)

    async def saveClarificationAssessment(self, issue_id: str, result: ClarifyModelResult) -> Any:
        return await save_clarification_assessment(self, issue_id, result)

    def predecessor_active(self) -> bool:
        return _predecessor_active(self)

    def predecessorActive(self) -> bool:
        return _predecessor_active(self)

    async def chat_clarify(self, request: Request) -> Response:
        return await chat_clarify(self, request)

    async def chatClarify(self, request: Request) -> Response:
        return await chat_clarify(self, request)

    async def run_chat_clarify(self, request: Request, issue: Any, clarify_request: Any) -> Response:
        return await run_chat_clarify(self, request, issue, clarify_request)

    async def runChatClarify(self, request: Request, issue: Any, clarify_request: Any) -> Response:
        return await run_chat_clarify(self, request, issue, clarify_request)

    async def handle_issue_clarify(self, request: Request, issue: Any, clarify_request: Any) -> Response:
        return await handle_issue_clarify(self, request, issue, clarify_request)

    async def handleIssueClarify(self, request: Request, issue: Any, clarify_request: Any) -> Response:
        return await handle_issue_clarify(self, request, issue, clarify_request)

    async def handle_composer_clarify(self, request: Request, issue: Any, clarify_request: Any) -> Response:
        return await handle_composer_clarify(self, request, issue, clarify_request)

    async def handleComposerClarify(self, request: Request, issue: Any, clarify_request: Any) -> Response:
        return await handle_composer_clarify(self, request, issue, clarify_request)

    async def attach_chat_clarify(self, request: Request) -> Response:
        return await attach_chat_clarify(self, request)

    async def attachChatClarify(self, request: Request) -> Response:
        return await attach_chat_clarify(self, request)

    async def attach_issue_clarify(self, request: Request, issue: Any) -> Response:
        return await attach_issue_clarify(self, request, issue)

    async def attachIssueClarify(self, request: Request, issue: Any) -> Response:
        return await attach_issue_clarify(self, request, issue)

    async def chat_clarify_issue(self, request: Request, issue: Any = None) -> Response:
        return await chat_clarify_issue(self, request, issue)

    async def chatClarifyIssue(self, request: Request, issue: Any = None) -> Response:
        return await chat_clarify_issue(self, request, issue)

    async def cancel_chat_clarify_issue(self, request: Request, issue: Any = None) -> Response:
        return await cancel_chat_clarify_issue(self, request, issue)

    async def cancelChatClarifyIssue(self, request: Request, issue: Any = None) -> Response:
        return await cancel_chat_clarify_issue(self, request, issue)

    async def chat_clarify_cancel(self, request: Request) -> Response:
        return await chat_clarify_cancel(self, request)

    async def chatClarifyCancel(self, request: Request) -> Response:
        return await chat_clarify_cancel(self, request)

    async def follow_predecessor_clarify(self, request: Request, issue_id: str) -> Response:
        return await follow_predecessor_clarify(self, request, issue_id)

    async def followPredecessorClarify(self, request: Request, issue_id: str) -> Response:
        return await follow_predecessor_clarify(self, request, issue_id)

    def subscribe_clarify_sse(self, request: Request, job: ClarifyJob) -> Response:
        return subscribe_clarify_sse(self, request, job)

    def subscribeClarifySSE(self, request: Request, job: ClarifyJob) -> Response:
        return subscribe_clarify_sse(self, request, job)

    def stream_clarify_job(self, request: Request, job: ClarifyJob) -> Response:
        return subscribe_clarify_sse(self, request, job)

    def streamClarifyJob(self, request: Request, job: ClarifyJob) -> Response:
        return subscribe_clarify_sse(self, request, job)

    def composer_job_key(self, raw: str) -> str:
        return composer_job_key(raw)

    def composerJobKey(self, raw: str) -> str:
        return composer_job_key(raw)


# ---------------------------------------------------------------------------
# Standalone fallback handler and route registration


class ClarifyJobsHandler(HandlerBase, StreamClarifyJobsMixin):
    """Standalone handler combining HandlerBase with the clarify jobs mixin."""

    def __init__(self, server: Any, /, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        repo = dependencies.get("repo")
        if repo is None:
            repo = getattr(server, "store", None) or getattr(server, "repo", None)
        sync = dependencies.get("sync")
        if sync is None:
            sync = getattr(server, "sync", None)
        self.repo = repo
        self.sync = sync
        self.jobs = dependencies.get("jobs") or ClarifyHub(self, repo=repo, sync=sync)
        if server is not None:
            with contextlib.suppress(Exception):
                server.handlers.setdefault("clarify_hub", self.jobs)


def register_routes(server: Any) -> None:
    """No dedicated routes are registered here.

    Hub contract: the server shares one :class:`ClarifyHub` instance between
    sibling lanes through ``server.handlers["clarify_hub"]`` (and each handler
    keeps a ``jobs`` attribute referencing the same hub). Route owners wire
    ``/api/chat-clarify``, ``/api/chat-clarify/cancel`` and
    ``/api/issues/:id/chat-clarify[/cancel]`` to the mixin methods, or attach
    a :class:`ClarifyJobsHandler` themselves.
    """
    return


clarifyJobTimeout = CLARIFY_JOB_TIMEOUT_SECONDS
clarifyMaxInflight = CLARIFY_MAX_INFLIGHT
clarifyThoughtCap = CLARIFY_THOUGHT_CAP
composerJobPrefix = COMPOSER_JOB_PREFIX
clarifyJobOptions = ClarifyJobOptions
clarifyJobEvent = ClarifyJobEvent
clarifyModelResult = ClarifyModelResult
clarifyHub = ClarifyHub
clarifyJob = ClarifyJob
setClarifyExecForTest = set_clarify_exec_for_test
testClarifyExec = test_clarify_exec
newClarifyHub = new_clarify_hub
composerJobKey = composer_job_key
composerPublicJobID = composer_public_job_id
historyToClarify = history_to_clarify
parseClarifyModel = parse_clarify_model
extractClarifyResultJSON = extract_clarify_result_json
parseStreamJSONObject = parse_stream_json_object
unwrapStreamJSONEnvelope = unwrap_stream_json_envelope
extractClarifyJSONFromEvent = extract_clarify_json_from_event
clarifyStreamEvents = clarify_stream_events
clarifyThoughtShouldHide = clarify_thought_should_hide
extractClarifyProtocolObject = extract_clarify_protocol_object
clarifyToolDetail = clarify_tool_detail
clarifySummaryFallback = clarify_summary_fallback
stripJSONFence = strip_json_fence
coerceClarifyQuestions = coerce_clarify_questions
coerceClarifyQuestionList = coerce_clarify_question_list
coerceClarifyOptions = coerce_clarify_options
clarifyOptionLabel = clarify_option_label
looksLikeJSONDump = looks_like_json_dump
anySlice = any_slice
stringValueOf = string_value_of
firstNonEmpty = first_non_empty
recoverNativeClarification = recover_native_clarification
clarificationAPIPayload = clarification_api_payload
clarifyJobFailure = clarify_job_failure
promoteClarifiedIssueTodo = promote_clarified_issue_todo
appendClarificationDescription = append_clarification_description
clarificationComment = clarification_comment
issueSyncedFromTracker = issue_synced_from_tracker
applyClarificationSubmission = apply_clarification_submission
rawSummaryFallback = raw_summary_fallback
stripGitCLINoise = _strip_git_cli_noise
markIssueAnalyzing = mark_issue_analyzing
revertAnalyzing = revert_analyzing
rememberClarifySession = remember_clarify_session
holdClarifyConclusion = hold_clarify_conclusion
persistClarifyOutcome = persist_clarify_outcome
saveClarificationAssessment = save_clarification_assessment
ensureClarifyJob = ensure_clarify_job
startClarifyJob = start_clarify_job
ensureComposerJob = ensure_composer_job
cancelClarifyJob = cancel_clarify_job
jobRunning = job_running
runClarifyJob = run_clarify_job
runComposerClarifyJob = run_composer_clarify_job
resumeClarifyIssue = resume_clarify_issue
recoverClarifyJobs = recover_clarify_jobs
attachIssueClarify = attach_issue_clarify
attachChatClarify = attach_chat_clarify
followPredecessorClarify = follow_predecessor_clarify
chatClarify = chat_clarify
runChatClarify = run_chat_clarify
handleIssueClarify = handle_issue_clarify
handleComposerClarify = handle_composer_clarify
chatClarifyIssue = chat_clarify_issue
cancelChatClarifyIssue = cancel_chat_clarify_issue
chatClarifyCancel = chat_clarify_cancel
predecessorActive = predecessor_active
runAssistantCLI = run_assistant_cli
streamGitCLINoise = _strip_git_cli_noise

__all__ = [
    "CLARIFY_HEARTBEAT_SECONDS",
    "CLARIFY_JOB_TIMEOUT_SECONDS",
    "CLARIFY_MAX_INFLIGHT",
    "CLARIFY_QUEUE_CAP",
    "CLARIFY_REMOVAL_DELAY_SECONDS",
    "CLARIFY_THOUGHT_CAP",
    "COMPOSER_JOB_PREFIX",
    "ChatClarifyRequest",
    "ClarificationSubmission",
    "ClarifyCanceledError",
    "ClarifyDeadlineError",
    "ClarifyHub",
    "ClarifyJob",
    "ClarifyJobContext",
    "ClarifyJobEvent",
    "ClarifyJobOptions",
    "ClarifyJobsHandler",
    "ClarifyModelResult",
    "ClarifyTurn",
    "StreamClarifyJobsMixin",
    "any_slice",
    "append_clarification_description",
    "apply_clarification_submission",
    "attach_chat_clarify",
    "attach_issue_clarify",
    "cancel_chat_clarify_issue",
    "cancel_clarify_job",
    "chat_clarify",
    "chat_clarify_cancel",
    "chat_clarify_issue",
    "chat_clarify_request_from_body",
    "clarification_api_payload",
    "clarification_comment",
    "clarification_submission_from_body",
    "clarify_job_failure",
    "clarify_option_label",
    "clarify_stream_events",
    "clarify_summary_fallback",
    "clarify_thought_should_hide",
    "clarify_tool_detail",
    "coerce_clarify_options",
    "coerce_clarify_question_list",
    "coerce_clarify_questions",
    "composer_job_key",
    "composer_public_job_id",
    "current_clarify_exec",
    "ensure_clarify_job",
    "ensure_composer_job",
    "extract_clarify_json_from_event",
    "extract_clarify_protocol_object",
    "extract_clarify_result_json",
    "first_non_empty",
    "follow_predecessor_clarify",
    "handle_composer_clarify",
    "handle_issue_clarify",
    "history_to_clarify",
    "hold_clarify_conclusion",
    "issue_synced_from_tracker",
    "job_running",
    "looks_like_json_dump",
    "mark_issue_analyzing",
    "new_clarify_hub",
    "parse_clarify_model",
    "parse_stream_json_object",
    "persist_clarify_outcome",
    "predecessor_active",
    "promote_clarified_issue_todo",
    "raw_summary_fallback",
    "recover_clarify_jobs",
    "recover_native_clarification",
    "register_routes",
    "remember_clarify_session",
    "resume_clarify_issue",
    "revert_analyzing",
    "run_assistant_cli",
    "run_chat_clarify",
    "run_clarify_job",
    "run_composer_clarify_job",
    "save_clarification_assessment",
    "set_clarify_exec_for_test",
    "start_clarify_job",
    "stream_clarify_job_chunks",
    "strip_json_fence",
    "subscribe_clarify_sse",
    "test_clarify_exec",
    "unwrap_stream_json_envelope",
]