"""Issue sub-resource routes and dispatch/delete flows.

The ``issueRoutes`` table and the
terminal ``issue`` dispatcher are mixed into :class:`IssuesHandlers` so the
collection handlers and sub-resource handlers share one instance.
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import conversation_sop
from . import dispatch as dispatch_module
from . import gin_helpers as gh
from . import project_access as pa
from . import runs as runs_module
from .business_permissions import now_utc, repo_call, store_of
from .issue_attachments import attachment_wire
from .issue_deletion_view import _block_wire
from .issue_images import rand_text
from .language import english_error_message, request_language

_SENTINEL = object()


class _DecodeError(ValueError):
    """JSON binding failure with stable error messages."""


def _string_field(data: dict[str, Any], key: str, type_name: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _DecodeError(f"json: cannot unmarshal {type_name} into Go struct field {key} of type string")
    return value


def _bool_field(data: dict[str, Any], key: str, type_name: str) -> bool:
    value = data.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise _DecodeError(f"json: cannot unmarshal {type_name} into Go struct field {key} of type bool")
    return value


@dataclass
class ClarificationSubmission:
    """Clarification submission payload."""

    summary: str = ""
    ready: bool = False
    history: list[Any] = field(default_factory=list)
    questions: list[Any] = field(default_factory=list)
    retry: bool = False

    @classmethod
    def from_wire(cls, data: Any) -> ClarificationSubmission:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _DecodeError(
                f"json: cannot unmarshal {type(data).__name__} into Go value of type httpapi.clarificationSubmission"
            )
        from hhcortex.domain import models

        out = cls(
            summary=_string_field(data, "summary", type(data).__name__),
            ready=_bool_field(data, "ready", type(data).__name__),
            retry=_bool_field(data, "retry", type(data).__name__),
        )
        raw_history = data.get("history")
        if raw_history is not None:
            if not isinstance(raw_history, list):
                raise _DecodeError("json: cannot unmarshal history into Go struct field history of type []domain.ClarificationMessage")
            out.history = [models.ClarificationMessage.from_wire(item) for item in raw_history]
        raw_questions = data.get("questions")
        if raw_questions is not None:
            if not isinstance(raw_questions, list):
                raise _DecodeError(
                    "json: cannot unmarshal questions into Go struct field questions of type []domain.ClarificationQuestion"
                )
            out.questions = [models.ClarificationQuestion.from_wire(item) for item in raw_questions]
        return out


@dataclass
class ChatClarifyHistory:
    role: str = ""
    content: str = ""


@dataclass
class ChatClarifyRequest:
    """Chat clarification request payload."""

    project_id: str = ""
    repository_id: str = ""
    repository_ids: list[str] = field(default_factory=list)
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
    history: list[ChatClarifyHistory] = field(default_factory=list)

    @classmethod
    def from_wire(cls, data: Any) -> ChatClarifyRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _DecodeError(
                f"json: cannot unmarshal {type(data).__name__} into Go value of type httpapi.chatClarifyRequest"
            )
        type_name = type(data).__name__
        out = cls(
            project_id=_string_field(data, "projectId", type_name),
            repository_id=_string_field(data, "repositoryId", type_name),
            base_branch=_string_field(data, "baseBranch", type_name),
            title=_string_field(data, "title", type_name),
            description=_string_field(data, "description", type_name),
            message=_string_field(data, "message", type_name),
            model=_string_field(data, "model", type_name),
            session_id=_string_field(data, "sessionId", type_name),
            job_id=_string_field(data, "jobId", type_name),
        )
        raw_ids = data.get("repositoryIds")
        if raw_ids is not None:
            if not isinstance(raw_ids, list) or any(not isinstance(item, str) for item in raw_ids):
                raise _DecodeError("json: cannot unmarshal repositoryIds into Go struct field repositoryIds")
            out.repository_ids = [str(item) for item in raw_ids]
        raw_branches = data.get("repositoryBranches")
        if raw_branches is not None:
            if not isinstance(raw_branches, dict) or any(not isinstance(v, str) for v in raw_branches.values()):
                raise _DecodeError("json: cannot unmarshal repositoryBranches into Go struct field repositoryBranches")
            out.repository_branches = {str(key): str(value) for key, value in raw_branches.items()}
        raw_history = data.get("history")
        if raw_history is not None:
            if not isinstance(raw_history, list):
                raise _DecodeError("json: cannot unmarshal history into Go struct field history")
            items: list[ChatClarifyHistory] = []
            for entry in raw_history:
                if entry is None:
                    items.append(ChatClarifyHistory())
                    continue
                if not isinstance(entry, dict):
                    raise _DecodeError("json: cannot unmarshal history into Go struct field history")
                items.append(
                    ChatClarifyHistory(
                        role=_string_field(entry, "role", "history"),
                        content=_string_field(entry, "content", "history"),
                    )
                )
            out.history = items
        return out


chatClarifyRequest = ChatClarifyRequest


@dataclass
class IssueSOPUpdateRequest:
    """Issue SOP PUT request payload."""

    playbook_id: str = ""
    bindings: list[Any] | None = None

    @classmethod
    def from_wire(cls, data: Any) -> IssueSOPUpdateRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _DecodeError(f"json: cannot unmarshal {type(data).__name__} into issueSOPs request")
        from hhcortex.domain import models

        out = cls(playbook_id=_string_field(data, "playbookId", type(data).__name__))
        if "bindings" in data and data.get("bindings") is not None:
            raw = data.get("bindings")
            if not isinstance(raw, list):
                raise _DecodeError("json: cannot unmarshal bindings into Go struct field bindings")
            out.bindings = [models.IssueSOPBinding.from_wire(item) for item in raw]
        return out


@dataclass
class DispatchIssueRequest:
    """Issue route dispatch request payload."""

    rerun: bool = False
    workflow_id: str = ""
    reopen: bool = False
    clarification: str = ""

    @classmethod
    def from_wire(cls, data: Any) -> DispatchIssueRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _DecodeError(f"json: cannot unmarshal {type(data).__name__} into dispatch request")
        type_name = type(data).__name__
        return cls(
            rerun=_bool_field(data, "rerun", type_name),
            workflow_id=_string_field(data, "workflowId", type_name),
            reopen=_bool_field(data, "reopen", type_name),
            clarification=_string_field(data, "clarification", type_name),
        )


@dataclass(frozen=True)
class IssueRoute:
    """One /api/issues/:id sub-resource entry."""

    handle: str
    methods: tuple[str, ...]


issueRoutes: dict[str, IssueRoute] = {
    "/api/issues/:id": IssueRoute("issueDetail", ("GET", "DELETE")),
    "/api/issues/:id/images/:imageId": IssueRoute("issueImage", ("GET",)),
    "/api/issues/:id/attachments": IssueRoute("issueAttachments", ("GET", "POST")),
    "/api/issues/:id/attachments/:attachmentId": IssueRoute("issueAttachment", ("GET", "DELETE")),
    "/api/issues/:id/comments": IssueRoute("addIssueComment", ("POST",)),
    "/api/issues/:id/runs": IssueRoute("issueRuns", ("GET",)),
    "/api/issues/:id/clarification": IssueRoute("submitIssueClarification", ("POST",)),
    "/api/issues/:id/chat-clarify": IssueRoute("chatClarifyIssue", ("GET", "POST")),
    "/api/issues/:id/clarify-models": IssueRoute("clarifyModels", ("GET",)),
    "/api/issues/:id/chat-clarify/cancel": IssueRoute("cancelChatClarifyIssue", ("POST",)),
    "/api/issues/:id/reopen": IssueRoute("reopenIssue", ("POST",)),
    "/api/issues/:id/close": IssueRoute("closeIssue", ("POST",)),
    "/api/issues/:id/resync-tapd": IssueRoute("resyncTAPDIssue", ("POST",)),
    "/api/issues/:id/requirement": IssueRoute("issueRequirement", ("GET",)),
    "/api/issues/:id/sops": IssueRoute("issueSOPs", ("GET", "PUT")),
    "/api/issues/:id/dispatch": IssueRoute("dispatchIssueRoute", ("POST",)),
    "/api/issues/:id/dispatch-preflight": IssueRoute("dispatchIssueRoute", ("POST",)),
}


def _request_path(request: Request) -> str:
    try:
        return str(request.url.path or "")
    except Exception:
        scope = getattr(request, "scope", None)
        if isinstance(scope, dict):
            return str(scope.get("path", "") or "")
        return ""


def _request_template(handler: Any, request: Request) -> str:
    server = getattr(handler, "server", None)
    matched = pa._match_template(server, request.method, _request_path(request))
    return matched[0] if matched else ""


def _stream_of(handler: Any) -> Any:
    stream = getattr(handler, "stream", None)
    if stream is not None:
        return stream
    server = getattr(handler, "server", None)
    handlers = getattr(server, "handlers", None)
    if isinstance(handlers, dict):
        candidate = handlers.get("stream")
        if candidate is not None:
            return candidate
    return getattr(server, "stream", None)


def _stream_method(stream: Any, *names: str) -> Any:
    if stream is None:
        return None
    for name in names:
        candidate = getattr(stream, name, None)
        if callable(candidate):
            return candidate
    return None


def _sync_of(handler: Any) -> Any:
    sync = getattr(handler, "sync", None)
    if sync is not None:
        return sync
    return getattr(getattr(handler, "server", None), "sync", None)


def _walk_exception_names(exc: BaseException) -> set[str]:
    names: set[str] = set()
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        names.add(type(current).__name__)
        current = current.__cause__ or current.__context__
    return names


def apply_clarification_submission(issue: Any, request: Any) -> Any:
    """Apply one clarification submission to ``issue``."""
    from .issues import append_clarification_description, promote_clarified_issue_todo

    issue = copy.deepcopy(issue)
    summary = (getattr(request, "summary", "") or "").strip()
    ready = bool(getattr(request, "ready", False))
    retry = bool(getattr(request, "retry", False))
    if ready and not retry and summary == "":
        raise gh.HTTPError(400, "clarification summary is required")
    assessment = copy.deepcopy(issue.clarification)
    if not retry:
        assessment.summary = summary
        assessment.history = copy.deepcopy(list(getattr(request, "history", None) or []))
        assessment.questions = copy.deepcopy(list(getattr(request, "questions", None) or []))
        if ready:
            assessment.status = "ready"
            promote_clarified_issue_todo(issue)
        else:
            assessment.status = "in_progress"
    if ready or retry:
        if (assessment.summary or "").strip() == "":
            raise gh.HTTPError(400, "clarification summary is required")
        fingerprint = hashlib.sha256((assessment.summary or "").encode("utf-8")).hexdigest()
        if assessment.write_back_status != "succeeded" or assessment.write_back_fingerprint != fingerprint:
            assessment.write_back_status = "pending"
            assessment.write_back_error = ""
            assessment.write_back_fingerprint = fingerprint
    issue.clarification = assessment
    if ready or retry:
        issue.description = append_clarification_description(
            assessment.language or "", issue.description, assessment.summary
        )
    return issue


applyClarificationSubmission = apply_clarification_submission


def issue_synced_from_tracker(issue: Any) -> bool:
    return getattr(issue, "external_ref", None) is not None and getattr(issue, "source", "") in (
        "gongfeng",
        "tapd",
    )


issueSyncedFromTracker = issue_synced_from_tracker


async def _build_requirement_snapshot(handler: Any, issue_id: str) -> Any:
    from hhcortex.domain import issue as issue_domain  # noqa: F401 - parity import
    from hhcortex.domain import models
    from hhcortex.repo.requirement import build_requirement_snapshot

    clean = (issue_id or "").strip()
    current = await repo_call(handler, "issues", ("issue", "Issue"), clean, default=None)
    if current is None:
        return None
    raw_runs = await repo_call(
        handler,
        "runs",
        ("run_summaries_for", "RunSummariesFor"),
        models.AnalyticsFilter(),
        current.id,
        default=None,
    )
    runs_list = list(raw_runs or [])
    if len(runs_list) > 0:
        ids = [getattr(run, "id", "") for run in runs_list]
        snapshots = await repo_call(
            handler,
            "analytics",
            ("_query_analytics_workflow_snapshots", "query_analytics_workflow_snapshots"),
            ids,
            default=None,
        )
        if isinstance(snapshots, dict):
            for run in runs_list:
                snapshot = snapshots.get(getattr(run, "id", ""))
                if snapshot is not None:
                    run.workflow_snapshot = snapshot
    workflows: dict[str, Any] = {}
    raw_workflows = await repo_call(handler, "catalog", ("workflows", "Workflows"), default=[])
    for workflow in list(raw_workflows or []):
        workflows[getattr(workflow, "id", "")] = workflow
    raw_tasks = await repo_call(handler, "tasks", ("tasks", "Tasks"), default=[])
    tasks = [task for task in list(raw_tasks or []) if getattr(task, "issue_id", "") == current.id]
    project = await repo_call(
        handler, "projects", ("project", "Project"), current.project_id, default=None
    )
    snapshot = build_requirement_snapshot(current, project, runs_list, tasks, workflows, now_utc())
    conversation = getattr(snapshot, "conversation", None)
    if conversation is not None and str(getattr(conversation, "session_id", "") or "") != "":
        session = await repo_call(
            handler,
            "assistant",
            ("project_assistant_session", "ProjectAssistantSession"),
            conversation.session_id,
            default=None,
        )
        conversation.available = session is not None and getattr(
            session, "project_id", ""
        ) == current.project_id
    return snapshot


class IssueRoutesMixin:
    """Methods for ``/api/issues/:id`` routes, mixed into ``IssuesHandlers``."""

    async def issue(self, request: Request) -> Response:
        params = getattr(request, "path_params", None) or {}
        issue_id = str(params.get("id", "") or "")
        stored = await repo_call(self, "issues", ("issue", "Issue"), issue_id, default=None)
        if stored is None:
            return gh.json_response({"error": "issue not found"}, 404)
        template = _request_template(self, request)
        route = issueRoutes.get(template)
        method = request.method.upper()
        if route is None or method not in route.methods:
            return gh.not_found_text()
        if method == "GET":
            denied = await pa.require_project_reader(request, self.server, stored.project_id)
        else:
            denied = await pa.require_project_writer(request, self.server, stored.project_id)
        if denied is not None:
            return denied
        if template == "/api/issues/:id" and method == "DELETE":
            return await self.deleteIssue(request, stored)
        handler_method = getattr(self, route.handle, None)
        if not callable(handler_method):
            return gh.not_found_text()
        return await gh.await_maybe(handler_method(request, stored))

    async def issueDetail(self, request: Request, issue: Any) -> Response:
        from .issue_deletion_view import issue_deletion_views

        try:
            views = await issue_deletion_views(self, [issue])
            images = await repo_call(
                self, "issues", ("issue_images", "IssueImages"), issue.id, default=[]
            )
            attachments = await repo_call(
                self, "issues", ("issue_attachments", "IssueAttachments"), issue.id, default=[]
            )
            comments = await repo_call(
                self, "issues", ("comments", "Comments"), issue.id, default=[]
            )
        except Exception as exc:
            return gh.respond(exc)
        image_items = [
            {"id": str(getattr(image, "id", "") or ""), "name": str(getattr(image, "name", "") or "")}
            for image in list(images or [])
        ]
        attachment_items = [attachment_wire(item) for item in list(attachments or [])]
        comment_items = list(comments or [])
        payload = {
            "attachments": attachment_items,
            "comments": comment_items,
            "images": image_items,
            "issue": views[0] if views else issue,
        }
        return gh.json_response(payload, 200)

    async def addIssueComment(self, request: Request, issue: Any) -> Response:
        from hhcortex.domain import models

        try:
            comment = await gh.decode(request, models.IssueComment)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(comment, models.IssueComment):
            comment = models.IssueComment.from_wire(comment)
        comment.body = (comment.body or "").strip()
        if comment.body == "":
            return gh.json_response({"error": "请填写评论"}, 400)
        comment.id = "comment-" + rand_text()
        comment.issue_id = issue.id
        comment.created_at = now_utc()
        user = None
        try:
            user = await ac.request_user(request, True, self.server)
        except Exception:
            user = None
        if user is not None and int(getattr(user, "id", 0) or 0) > 0:
            from .issues import actor_label

            comment.author_type = "member"
            comment.author_id, _ = actor_label(user)
        elif comment.author_type == "":
            comment.author_type = "member"
        try:
            result = await repo_call(
                self,
                "issues",
                ("put_comment", "PutComment"),
                comment,
                default=_SENTINEL,
            )
        except Exception as exc:
            return gh.respond(exc)
        if result is _SENTINEL:
            return gh.respond(RuntimeError("issue repository is not configured"))
        return gh.json_response({"comment": comment, "ok": True}, 200)

    async def issueRuns(self, request: Request, issue: Any) -> Response:
        from hhcortex.domain import models

        try:
            all_runs = await repo_call(
                self,
                "runs",
                ("run_summaries_for", "RunSummariesFor"),
                models.AnalyticsFilter(),
                issue.id,
                default=_SENTINEL,
            )
        except Exception as exc:
            return gh.respond(exc)
        if all_runs is _SENTINEL:
            return gh.respond(RuntimeError("runs repository is not configured"))
        filtered = []
        for run in list(all_runs or []):
            context = getattr(run, "execution_context", None)
            if getattr(context, "issue_id", "") == issue.id:
                filtered.append(run)
        return gh.json_response(runs_module.run_summaries(filtered, request_language(request)), 200)

    async def submitIssueClarification(self, request: Request, issue: Any) -> Response:
        try:
            submission = await gh.decode(request, ClarificationSubmission)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(submission, ClarificationSubmission):
            submission = ClarificationSubmission()
        lang = request_language(request)
        issue = copy.deepcopy(issue)
        issue.clarification.language = lang
        try:
            issue = apply_clarification_submission(issue, submission)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        try:
            await repo_call(self, "issues", ("put_issue", "PutIssue"), issue, default=_SENTINEL)
        except Exception as exc:
            return gh.respond(exc)
        assessment = copy.deepcopy(issue.clarification)
        if submission.retry and assessment.write_back_status == "pending":
            if not issue_synced_from_tracker(issue):
                assessment.write_back_status = "skipped"
            else:
                from .issues import clarification_comment

                body = clarification_comment(issue, assessment.summary)
                sync = _sync_of(self)
                method = None
                if sync is not None:
                    method = getattr(sync, "write_back_clarification", None) or getattr(
                        sync, "WriteBackClarification", None
                    )
                try:
                    if not callable(method):
                        raise RuntimeError("TAPD 同步未配置")
                    await gh.await_maybe(method(store_of(self), issue, body))
                except Exception as exc:
                    assessment.write_back_status = "failed"
                    message = str(exc)
                    if lang == "en":
                        message = english_error_message(message, 502)
                    assessment.write_back_error = message
                else:
                    assessment.write_back_status = "succeeded"
                    assessment.write_back_error = ""
                    assessment.write_back_at = now_utc()
            issue.clarification = assessment
            try:
                await repo_call(self, "issues", ("put_issue", "PutIssue"), issue, default=_SENTINEL)
            except Exception as exc:
                return gh.respond(exc)
        elif (
            submission.ready
            and assessment.write_back_status == "pending"
            and not issue_synced_from_tracker(issue)
        ):
            assessment.write_back_status = "skipped"
            issue.clarification = assessment
            try:
                await repo_call(self, "issues", ("put_issue", "PutIssue"), issue, default=_SENTINEL)
            except Exception as exc:
                return gh.respond(exc)
        stored = await repo_call(self, "issues", ("issue", "Issue"), issue.id, default=None)
        return gh.json_response(stored if stored is not None else issue, 200)

    async def chatClarifyIssue(self, request: Request, issue: Any) -> Response:
        stream = _stream_of(self)
        if request.method.upper() == "GET":
            method = _stream_method(stream, "attachIssueClarify", "attach_issue_clarify")
            if method is not None:
                result = await gh.await_maybe(method(request, issue))
                if isinstance(result, Response):
                    return result
                if result is not None:
                    return gh.json_response(result, 200)
            return gh.json_response({"ok": True}, 200)
        try:
            payload = await gh.decode(request, ChatClarifyRequest)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(payload, ChatClarifyRequest):
            payload = ChatClarifyRequest()
        method = _stream_method(stream, "runChatClarify", "run_chat_clarify")
        if method is not None:
            result = await gh.await_maybe(method(request, issue, payload))
            if isinstance(result, Response):
                return result
            if result is not None:
                return gh.json_response(result, 200)
        return gh.json_response({"ok": True}, 200)

    async def cancelChatClarifyIssue(self, request: Request, issue: Any) -> Response:
        stream = _stream_of(self)
        cancelled = False
        method = _stream_method(stream, "cancelClarifyJob", "cancel_clarify_job")
        if method is not None:
            try:
                cancelled = bool(await gh.await_maybe(method(issue.id)))
            except Exception:
                cancelled = False
        return gh.json_response({"cancelled": cancelled}, 200)

    async def reopenIssue(self, request: Request, issue: Any) -> Response:
        from .issues import append_stored_operation, write_issue_view

        try:
            reopened = await repo_call(
                self,
                "delivery",
                ("reopen_delivered_issue", "ReopenDeliveredIssue"),
                issue.id,
                default=_SENTINEL,
            )
            if reopened is _SENTINEL or reopened is None:
                raise RuntimeError("delivery repository is not configured")
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        try:
            saved = await append_stored_operation(self, request, reopened.id, "reopen", "重新打开需求")
        except Exception as exc:
            return gh.respond(exc)
        return await write_issue_view(self, saved if saved is not None else reopened, 200)

    async def closeIssue(self, request: Request, issue: Any) -> Response:
        from hhcortex.domain.issue import issue_manually_closed

        from .issues import append_stored_operation, write_issue_view
        from .tasks import tasks_handlers

        already_closed = issue_manually_closed(issue)
        tasks = tasks_handlers(self.server)
        try:
            await tasks.settle_issue_tasks(issue.id)
        except Exception:
            pass
        try:
            closed = await repo_call(
                self, "issues", ("close_issue", "CloseIssue"), issue.id, default=_SENTINEL
            )
            if closed is _SENTINEL or closed is None:
                raise RuntimeError("issue repository is not configured")
        except Exception as exc:
            status = 409 if "IssueCloseBusyError" in _walk_exception_names(exc) else 500
            return gh.json_response({"error": str(exc)}, status)
        if not already_closed:
            try:
                saved = await append_stored_operation(self, request, closed.id, "close", "手动关闭需求")
            except Exception as exc:
                return gh.respond(exc)
            closed = saved if saved is not None else closed
        return await write_issue_view(self, closed, 200)

    async def resyncTAPDIssue(self, request: Request, issue: Any) -> Response:
        from . import mcp
        from .issues import append_stored_operation, write_issue_view

        external_ref = getattr(issue, "external_ref", None)
        if (
            issue.source != "tapd"
            or external_ref is None
            or str(getattr(external_ref, "external_id", "") or "").strip() == ""
        ):
            return gh.json_response({"error": "仅 TAPD 来源的需求支持重新同步"}, 400)
        sync = _sync_of(self)
        if sync is None:
            return gh.json_response({"error": "TAPD 同步未配置"}, 400)
        await mcp.configure_sync(self.server, store_of(self))
        method = getattr(sync, "resync_tapd_issue", None) or getattr(sync, "ResyncTAPDIssue", None)
        try:
            if not callable(method):
                raise RuntimeError("TAPD 同步未配置")
            updated = await gh.await_maybe(method(store_of(self), issue))
        except Exception as exc:
            return gh.respond(exc)
        try:
            saved = await append_stored_operation(
                self, request, updated.id, "resync-tapd", "从 TAPD 重新同步需求内容"
            )
        except Exception as exc:
            return gh.respond(exc)
        return await write_issue_view(self, saved if saved is not None else updated, 200)

    async def issueRequirement(self, request: Request, issue: Any) -> Response:
        snapshot = await _build_requirement_snapshot(self, issue.id)
        if snapshot is None:
            return gh.json_response({"error": "issue not found"}, 404)
        return gh.json_response(snapshot, 200)

    async def issueSOPs(self, request: Request, issue: Any) -> Response:
        from hhcortex.domain import models, workflow
        from hhcortex.domain.issue import issue_without_sop

        method = request.method.upper()
        if method == "GET":
            project = await repo_call(
                self, "projects", ("project", "Project"), issue.project_id, default=None
            )
            if project is None:
                project = models.Project()
            payload = {
                "bindings": workflow.resolve_sop_bindings(issue, project),
                "playbookId": issue.playbook_id,
                "playbooks": workflow.project_playbooks(project),
            }
            return gh.json_response(payload, 200)
        try:
            update = await gh.decode(request, IssueSOPUpdateRequest)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(update, IssueSOPUpdateRequest):
            update = IssueSOPUpdateRequest()
        project = await repo_call(
            self, "projects", ("project", "Project"), issue.project_id, default=None
        )
        if project is None:
            project = models.Project()
        playbook_id = (update.playbook_id or "").strip()
        if playbook_id != "":
            _, found = workflow.project_playbook(project, playbook_id)
            if not found:
                return gh.json_response({"error": "未知的需求套餐"}, 400)
            issue.playbook_id = playbook_id
            if update.bindings is None:
                issue.sop_bindings = None
            book, ok = workflow.project_playbook(project, playbook_id)
            if ok and len(list(getattr(book, "bindings", None) or [])) > 0:
                issue.workflow_id = book.bindings[0].workflow_id
        if update.bindings is not None:
            try:
                bindings = await self.normalizeIssueSOPBindings(issue.project_id, update.bindings)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
            if bindings is None:
                bindings = []
            issue.sop_bindings = bindings
            if len(bindings) > 0:
                issue.workflow_id = bindings[0].workflow_id
        if issue_without_sop(issue) and (issue.workflow_id or "").strip() != "":
            issue.sop_mode = "sop"
            issue.automation_state = "eligible"
        try:
            await repo_call(self, "issues", ("put_issue", "PutIssue"), issue, default=_SENTINEL)
        except Exception as exc:
            return gh.respond(exc)
        stored = await repo_call(self, "issues", ("issue", "Issue"), issue.id, default=None)
        return gh.json_response(stored if stored is not None else issue, 200)

    async def dispatchIssueRoute(self, request: Request, issue: Any) -> Response:
        try:
            body = await gh.decode_optional(request, DispatchIssueRequest)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, DispatchIssueRequest):
            body = DispatchIssueRequest()
        clarification = body.clarification or ""
        max_bytes = dispatch_module.MAX_DISPATCH_CLARIFICATION_BYTES
        if len(clarification.strip().encode("utf-8")) > max_bytes:
            return gh.json_response(
                {
                    "error": f"clarification 不能超过 {max_bytes} 字节，请只保留确认的结论和答复"
                },
                400,
            )
        trigger_user_id = 0
        try:
            current = await ac.request_user(request, True, self.server)
        except Exception:
            current = None
        if current is not None:
            current_id = int(getattr(current, "id", 0) or 0)
            if current_id > 0:
                trigger_user_id = current_id
        workspace_run_id = await conversation_sop.dispatch_conversation_workspace(
            self.server, request, trigger_user_id, issue.project_id
        )
        req = dispatch_module.DispatchRequest(
            language=request_language(request),
            issue_id=issue.id,
            workflow_id=body.workflow_id,
            rerun=bool(body.rerun),
            trigger_user_id=trigger_user_id,
            clarification=clarification,
            workspace_run_id=workspace_run_id,
        )
        template = _request_template(self, request)
        if template == "/api/issues/:id/dispatch-preflight":
            try:
                loaded, responsible_user_id = await dispatch_module.load_issue_for_dispatch(
                    self.server, issue.id, bool(body.reopen), req.language
                )
                plan = await dispatch_module.plan_issue_dispatch(
                    self.server, req, loaded, responsible_user_id
                )
            except Exception as exc:
                return gh.respond(exc)
            check: Any = None
            error: Exception | None = None
            try:
                check = await runs_module._invoke_engine(
                    self,
                    ("preflight_sop_run", "PreflightSOPRun"),
                    (
                        (request, plan.workflow_id, plan.repositories, plan.execution),
                        (plan.workflow_id, plan.repositories, plan.execution),
                    ),
                )
            except Exception as exc:
                error = exc
            if error is not None:
                check = runs_module._with_blocker(check, str(error))
            if check is None:
                check = {"workflowId": "", "repositories": []}
            return gh.json_response(check, 200, {"Cache-Control": "private, no-store"})
        origin, ok = dispatch_module.bot_start_origin_from(request)
        if ok:
            req.chat_origin = origin
        try:
            task = await dispatch_module.dispatch_issue(self.server, req)
        except Exception as exc:
            return gh.respond(exc)
        try:
            await conversation_sop.link_dispatching_conversation(
                self.server, request, trigger_user_id, issue
            )
        except Exception:
            pass
        from .issues import append_stored_operation
        from .tasks import _public_task

        detail = "重新运行 LOOP" if body.rerun else "触发 LOOP"
        try:
            await append_stored_operation(self, request, issue.id, "dispatch", detail)
        except Exception:
            pass
        return gh.json_response(_public_task(task), 201)

    async def deleteIssue(self, request: Request, issue: Any) -> Response:
        from hhcortex.repo.issues import IssueDeletionMode

        from .tasks import tasks_handlers

        mode = (
            IssueDeletionMode.FORCE
            if gh.query(request, "force", "") == "true"
            else IssueDeletionMode.NORMAL
        )
        tasks = tasks_handlers(self.server)
        try:
            await tasks.settle_issue_tasks(issue.id)
        except Exception:
            pass
        error: Exception | None = None
        ids: list[str] = []
        try:
            result = await repo_call(
                self,
                "issues",
                ("issue_deletion_runs", "IssueDeletionRuns"),
                issue.id,
                mode,
                default=_SENTINEL,
            )
            if result is _SENTINEL:
                raise RuntimeError("issue repository is not configured")
            ids = list(result or [])
        except Exception as exc:
            error = exc
        if error is None:
            for run_id in ids:
                try:
                    await runs_module._invoke_engine(
                        self, ("delete_run", "DeleteRun"), ((run_id,), (request, run_id))
                    )
                except Exception as exc:
                    error = exc
                    break
        if error is None:
            try:
                cleanup = await repo_call(
                    self,
                    "issues",
                    ("delete_issue_after_run_cleanup", "DeleteIssueAfterRunCleanup"),
                    issue.id,
                    mode,
                    default=_SENTINEL,
                )
                if cleanup is _SENTINEL:
                    raise RuntimeError("issue repository is not configured")
            except Exception as exc:
                error = exc
        if error is not None:
            names = _walk_exception_names(error)
            if "IssueForceRequiredError" in names:
                return gh.json_response(
                    {"deletionRequiresForce": True, "error": str(error)}, 409
                )
            if "IssueBusyError" in names:
                try:
                    current = await repo_call(
                        self, "issues", ("issue", "Issue"), issue.id, default=None
                    )
                    if current is not None:
                        states = await repo_call(
                            self,
                            "issues",
                            ("issue_deletion_states", "IssueDeletionStates"),
                            [current],
                            default=None,
                        )
                        if isinstance(states, dict):
                            state = states.get(issue.id)
                            block = getattr(state, "block", None) if state is not None else None
                            if block is not None:
                                return gh.json_response(
                                    {
                                        "deletionBlock": _block_wire(block),
                                        "error": str(getattr(block, "reason", "") or ""),
                                    },
                                    409,
                                )
                except Exception:
                    pass
                return gh.json_response({"error": str(error)}, 409)
            if "IssueNotFoundError" in names:
                return gh.json_response({"error": "issue not found"}, 404)
            return gh.respond(error)
        return gh.empty_response(204)


def register_routes(server: Any) -> None:
    if getattr(server, "_issues_routes_registered", False):
        return
    from .issues import issues_handlers

    handler = issues_handlers(server)
    for path in issueRoutes:
        server.any(path, handler.issue)
    try:
        server._issues_routes_registered = True
    except Exception:
        pass


__all__ = [
    "ChatClarifyRequest",
    "ClarificationSubmission",
    "DispatchIssueRequest",
    "IssueRoute",
    "IssueRoutesMixin",
    "IssueSOPUpdateRequest",
    "applyClarificationSubmission",
    "apply_clarification_submission",
    "chatClarifyRequest",
    "issueRoutes",
    "issueSyncedFromTracker",
    "issue_synced_from_tracker",
    "register_routes",
]