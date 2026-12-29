"""Requirements (issues), comments, images and attachments.

The payload column stores the marshalled ``domain.Issue`` while the indexed columns are kept in sync for querying.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import inspect
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import constants, models
from hhcortex.domain import issue as issue_domain
from hhcortex.domain import run_eval as run_eval_domain

from . import catalog as catalog_repo
from ._db import (
    as_datetime,
    execution_context_json_text,
    json_text,
    payload_json_text,
    payload_list,
    payload_one,
    payload_value,
    time_ptr,
    upsert,
    utc_now,
)
from .issue_sidebar import IssueSidebarMixin

ISSUE_ATTACHMENT_KIND_IMAGE = "image"
ISSUE_ATTACHMENT_KIND_MARKDOWN = "markdown"
ISSUE_ATTACHMENT_KIND_HTML = "html"
ISSUE_ATTACHMENT_KIND_FILE = "file"


class IssueNotFoundError(Exception):
    def __init__(self, message: str = "issue not found") -> None:
        super().__init__(message)


class IssueBusyError(Exception):
    def __init__(self, message: str = "需求正在澄清或执行 LOOP，请先停止后再删除") -> None:
        super().__init__(message)


class IssueSucceededError(Exception):
    def __init__(self, message: str = "需求已有成功运行记录，不允许删除") -> None:
        super().__init__(message)


class IssueForceRequiredError(Exception):
    def __init__(self, message: str = "需求已有执行记录或已完成，请确认强制删除") -> None:
        super().__init__(message)


class IssueCloseBusyError(Exception):
    def __init__(self, message: str = "需求正在澄清或执行 LOOP，请先停止后再关闭") -> None:
        super().__init__(message)


class IssueAttachmentCountLimitError(Exception):
    def __init__(self, message: str = "每条需求附件数量超出上限") -> None:
        super().__init__(message)


class IssueAttachmentTotalLimitError(Exception):
    def __init__(self, message: str = "需求附件总大小超出上限") -> None:
        super().__init__(message)


class IssueDeletionMode:
    """Issue deletion mode constants."""

    NORMAL = 0
    FORCE = 1
    # Preserves the cleanup policy of internal callers.
    UNSUCCESSFUL = 2


@dataclass
class IssueImage:
    id: str = ""
    name: str = ""
    media_type: str = ""
    data: bytes = b""


@dataclass
class IssueAttachment:
    id: str = ""
    name: str = ""
    kind: str = ""
    media_type: str = ""
    size: int = 0
    data: bytes = b""


@dataclass
class IssueDeletionBlock:
    code: str = ""
    reason: str = ""
    run_id: str = ""
    task_id: str = ""


@dataclass
class IssueDeletionState:
    block: IssueDeletionBlock | None = None
    has_history: bool = False
    successful: bool = False
    run_ids: list[str] = field(default_factory=list)

    def requires_force(self) -> bool:
        return self.block is None and (self.has_history or self.successful)

    def add_task(self, task_id: str, status: str) -> None:
        """Any task is history; a completed task counts as success."""
        self.has_history = True
        if status in ("completed", "succeeded"):
            self.successful = True
        elif status not in ("failed", "cancelled") and self.block is None:
            self.block = IssueDeletionBlock(
                code="active",
                reason="仍有未结束的任务，请先处理或停止后再删除",
                task_id=task_id,
            )

    def add_run(self, run_id: str, status: str, active_nodes: bool) -> None:
        self.has_history = True
        self.successful = self.successful or status == "succeeded"
        self.run_ids.append(run_id)
        if run_eval_domain.terminal_run_status(status) and not active_nodes:
            return
        # Prefer linking to the active run when the earlier reason was a task.
        if self.block is None or (self.block.code == "active" and self.block.run_id == ""):
            self.block = IssueDeletionBlock(
                code="active", reason="仍有未结束的运行，请先处理或停止后再删除", run_id=run_id
            )


def _issue_from_row(row, *, with_assignee: bool = True) -> models.Issue | None:
    raw = payload_value(row._mapping["payload"])
    if not isinstance(raw, dict):
        return None
    value = models.Issue.from_wire(raw)
    if with_assignee:
        assignee = row._mapping["assignee_user_id"]
        value.assignee_user_id = int(assignee) if assignee is not None else 0
    return value


def preserve_issue_delivery_fields(value: models.Issue, old: models.Issue) -> None:
    """Keep delivery lock metadata when a sync snapshot omitted it."""
    if not (old.delivery_state or "").strip():
        return
    if not (value.delivery_state or "").strip():
        value.delivery_state = old.delivery_state
    if not (value.delivery_mrurl or "").strip():
        value.delivery_mrurl = old.delivery_mrurl
    if not (value.delivery_mr_state or "").strip():
        value.delivery_mr_state = old.delivery_mr_state
    if not value.delivery_mrs and _same_mr(value.delivery_mrurl, old.delivery_mrurl):
        value.delivery_mrs = copy.deepcopy(old.delivery_mrs)
    if value.delivery_updated_at is None:
        value.delivery_updated_at = old.delivery_updated_at


def _same_mr(a: str, b: str) -> bool:
    from hhcortex.domain import mr as mr_domain

    return mr_domain.same_gongfeng_mr(a, b)


def issue_values(value: models.Issue) -> dict[str, Any]:
    external_id = ""
    if value.external_ref is not None:
        external_id = value.external_ref.external_id
    assignee: int | None = value.assignee_user_id if value.assignee_user_id > 0 else None
    return {
        "id": value.id,
        "project_id": value.project_id,
        "number": value.number,
        "title": value.title,
        "status": value.status,
        "kind": value.kind,
        "source": value.source,
        "workflow_id": value.workflow_id,
        "assignee_user_id": assignee,
        "external_id": external_id,
        "payload": json_text(value),
        "created_at": time_ptr(value.created_at),
        "updated_at": time_ptr(value.updated_at),
    }


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


class IssuesRepo(IssueSidebarMixin):
    """IssuesRepo owns issues, their comments, images and attachments."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        projects: Any = None,
        users: Any = None,
        tasks: Any = None,
    ) -> None:
        self.engine = engine
        self._projects = projects
        self._users = users
        self._tasks = tasks
        self._lock = asyncio.Lock()

    # --- plumbing -----------------------------------------------------------

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    def _payload_json(self, path: str) -> str:
        return payload_json_text(path, is_mysql=self._is_mysql())

    def _execution_json(self, path: str) -> str:
        return execution_context_json_text(path, is_mysql=self._is_mysql())

    # --- reads --------------------------------------------------------------

    async def issue_analytics_views(self) -> list[models.Issue]:
        """Load the columns analytics needs without the full payload."""
        sql = (
            "SELECT id, project_id, title, status, kind, source, workflow_id, "
            "assignee_user_id, external_id, created_at, "
            f"{self._payload_json('externalRef.externalUrl')} AS external_url, "
            f"{self._payload_json('tapdId')} AS tapd_id, "
            f"{self._payload_json('clarification.startedAt')} AS clarification_started_at, "
            f"{self._payload_json('deliveryState')} AS delivery_state, "
            f"{self._payload_json('deliveryMrUrl')} AS delivery_mr_url, "
            f"{self._payload_json('deliveryMrState')} AS delivery_mr_state, "
            f"{self._payload_json('deliveryMrs')} AS delivery_mrs "
            "FROM issues"
        )
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql))).fetchall()
        except Exception:
            return []
        out: list[models.Issue] = []
        for row in rows:
            value = row._mapping
            issue = models.Issue(
                id=value["id"] or "",
                project_id=value["project_id"] or "",
                title=value["title"] or "",
                status=value["status"] or "",
                kind=value["kind"] or "",
                source=value["source"] or "",
                tapd_id=(value["tapd_id"] or "").strip(),
                workflow_id=value["workflow_id"] or "",
                delivery_state=(value["delivery_state"] or "").strip(),
                delivery_mrurl=(value["delivery_mr_url"] or "").strip(),
                delivery_mr_state=(value["delivery_mr_state"] or "").strip(),
                created_at=as_datetime(value["created_at"]),
            )
            raw_mrs = (value["delivery_mrs"] or "").strip()
            if raw_mrs:
                import json

                try:
                    decoded = json.loads(raw_mrs)
                except ValueError:
                    decoded = None
                if isinstance(decoded, list):
                    issue.delivery_mrs = [
                        models.DeliveryMR.from_wire(item)
                        for item in decoded
                        if isinstance(item, dict)
                    ]
            started = (value["clarification_started_at"] or "").strip()
            if started:
                try:
                    # Compare in the naive-UTC convention every model uses.
                    issue.clarification.started_at = dt.datetime.fromisoformat(
                        started
                    ).astimezone(dt.UTC).replace(tzinfo=None)
                except ValueError:
                    pass
            if value["assignee_user_id"] is not None:
                issue.assignee_user_id = int(value["assignee_user_id"])
            external_id = (value["external_id"] or "").strip()
            external_url = (value["external_url"] or "").strip()
            if external_id or external_url:
                issue.external_ref = models.ExternalRef(
                    source=issue.source, external_id=external_id, external_url=external_url
                )
            out.append(issue)
        return out

    async def issues(self) -> list[models.Issue]:
        """Every requirement; a read failure is an empty list, never an error."""
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT id, payload, assignee_user_id FROM issues")
                    )
                ).fetchall()
        except Exception:
            return []
        out: list[models.Issue] = []
        for row in rows:
            value = _issue_from_row(row)
            if value is not None:
                out.append(value)
        out.sort(key=lambda item: (item.project_id, -item.number))
        return out

    async def issue(self, issue_id: str) -> models.Issue | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload, assignee_user_id FROM issues WHERE id = :id"),
                    {"id": issue_id},
                )
            ).first()
        if row is None:
            return None
        return _issue_from_row(row)

    async def issue_in_tx(self, conn, issue_id: str) -> models.Issue | None:
        """Read one issue inside a caller-owned transaction."""
        row = (
            await conn.execute(
                text("SELECT payload, assignee_user_id FROM issues WHERE id = :id"),
                {"id": issue_id},
            )
        ).first()
        if row is None:
            return None
        return _issue_from_row(row)

    async def project_issues(self, project_id: str) -> list[models.Issue]:
        """Every requirement of one project, the relation-resolution scope."""
        project_id = (project_id or "").strip()
        if not project_id:
            return []
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload, assignee_user_id FROM issues "
                        "WHERE project_id = :project_id"
                    ),
                    {"project_id": project_id},
                )
            ).fetchall()
        out = [value for row in rows if (value := _issue_from_row(row)) is not None]
        return out

    async def comments(self, issue_id: str) -> list[models.IssueComment]:
        async with self.engine.connect() as conn:
            out = await payload_list(
                conn,
                "issue_comments",
                models.IssueComment.from_wire,
                "issue_id = :issue_id",
                {"issue_id": issue_id},
            )
        return sorted(out, key=lambda comment: comment.created_at or dt.datetime.min)

    # --- writes -------------------------------------------------------------

    async def put_issue(self, value: models.Issue) -> None:
        value = copy.deepcopy(value)
        async with self._lock:
            await self._save_issue(value, from_sync=False, existing_only=False)

    async def put_synced_issue(self, value: models.Issue) -> None:
        """Refresh tracker data without changing the local lifecycle."""
        value = copy.deepcopy(value)
        async with self._lock:
            await self._save_issue(value, from_sync=True, existing_only=False)

    async def patch_issue(self, issue_id: str, fn: Any) -> models.Issue:
        """Load, patch and write back under the same lock as ``put_issue``."""
        issue_id = (issue_id or "").strip()
        if not issue_id:
            raise ValueError("issue id is required")
        if fn is None:
            raise ValueError("patch function is required")
        async with self._lock:
            current = await self.issue(issue_id)
            if current is None:
                raise IssueNotFoundError()
            result = await _maybe_await(fn(current))
            if result is not None and isinstance(result, models.Issue):
                current = result
            await self._save_issue(current, from_sync=False, existing_only=True)
            stored = await self.issue(issue_id)
            return stored if stored is not None else current

    async def _save_issue(
        self, value: models.Issue, *, from_sync: bool, existing_only: bool
    ) -> None:
        prepared = await self._prepare_issue_for_save(
            value, from_sync=from_sync, existing_only=existing_only
        )
        if existing_only:
            columns = issue_values(prepared)
            assignments = ", ".join(f"{name} = :{name}" for name in columns if name != "id")
            async with self.engine.begin() as conn:
                result = await conn.execute(
                    text(f"UPDATE issues SET {assignments} WHERE id = :id"), columns
                )
                if not result.rowcount:
                    raise IssueNotFoundError()
            return
        async with self.engine.begin() as conn:
            await upsert(conn, "issues", issue_values(prepared), is_mysql=self._is_mysql())

    async def _prepare_issue_for_save(
        self, value: models.Issue, *, from_sync: bool, existing_only: bool
    ) -> models.Issue:
        now = utc_now()
        old = await self.issue(value.id)
        if existing_only and old is None:
            raise IssueNotFoundError()
        preserve_status = from_sync and old is not None
        if old is not None:
            if preserve_status:
                value.status = old.status
                value.close_source = old.close_source
                value.automation_state = old.automation_state
                # Trackers know nothing of the platform's requirement breakdown.
                value.parent_id, value.depends_on, value.auto_dispatch = (
                    old.parent_id,
                    old.depends_on,
                    old.auto_dispatch,
                )
            value.created_at = old.created_at
            if value.number == 0:
                value.number = old.number
            if not (value.automation_state or "").strip():
                value.automation_state = old.automation_state
                # sopMode=sop lifts the no-LOOP choice, and with it the
                # "ignored" that choice set.
                if (
                    issue_domain.issue_without_sop(old)
                    and (value.sop_mode or "").strip().lower()
                    == constants.IssueSOPUse
                    and value.automation_state == "ignored"
                ):
                    value.automation_state = "eligible"
            if not value.operations and old.operations:
                value.operations = copy.deepcopy(old.operations)
            if not (value.conversation_session_id or "").strip():
                value.conversation_session_id = old.conversation_session_id
            if not (value.sop_mode or "").strip():
                value.sop_mode = old.sop_mode
            old_started = old.clarification.started_at
            new_started = value.clarification.started_at
            if old_started is not None and (
                new_started is None or new_started > old_started
            ):
                value.clarification.started_at = old_started
            preserve_issue_delivery_fields(value, old)
        else:
            value.created_at = now
            if value.number == 0:
                value.number = 1
                async with self.engine.connect() as conn:
                    maximum = (
                        await conn.execute(
                            text(
                                "SELECT MAX(number) AS max_number FROM issues "
                                "WHERE project_id = :project_id"
                            ),
                            {"project_id": value.project_id},
                        )
                    ).scalar()
                if maximum is not None:
                    value.number = int(maximum) + 1

        if not preserve_status:
            if issue_domain.issue_tracker_closed(value) and value.status != "closed":
                value.status = "closed"
                value.close_source = "external"
            if value.status == "closed":
                if value.close_source == "":
                    if old is not None and old.status == "closed":
                        value.close_source = old.close_source or "manual"
                    elif issue_domain.issue_tracker_closed(value):
                        value.close_source = "external"
                    else:
                        value.close_source = "manual"
            else:
                value.close_source = ""
            if value.status in ("done", "closed", "cancelled") or issue_domain.issue_gongfeng_closed(
                value
            ):
                value.automation_state = "ignored"

        if value.assignee_user_id == 0:
            project = await self._project(value.project_id)
            if project is not None:
                value.assignee_user_id = project.owner_id

        # Completion is a lifecycle event, not an editable client timestamp.
        value.completed_at = None
        if old is not None and issue_domain.issue_completed(value):
            value.completed_at = old.completed_at if issue_domain.issue_completed(old) else now

        if issue_domain.issue_without_sop(value):
            value.sop_mode = constants.IssueSOPNone
            value.workflow_id, value.playbook_id, value.sop_bindings = "", "", None
            value.automation_state = "ignored"
        else:
            value.sop_mode = ""
            catalog_repo.bind_default_workflow(
                value,
                await self._project_workflow_id(value.project_id),
                await self._project_issue_workflow_id(value.project_id),
            )

        issue_domain.normalize_issue_relations(value)
        value.updated_at = now
        return value

    async def put_comment(self, value: models.IssueComment) -> None:
        value = copy.deepcopy(value)
        if value.created_at is None:
            value.created_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "issue_comments",
                {
                    "id": value.id,
                    "issue_id": value.issue_id,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def reserve_issue_dispatch(self, task: models.Task) -> tuple[models.Task, bool]:
        """Hold the issue row lock through task reservation."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(f"SELECT id FROM issues WHERE id = :id{self._lock_clause()}"),
                    {"id": task.issue_id},
                )
            ).first()
            if row is None:
                raise IssueNotFoundError()
            return await self._tasks._create_task_in_tx(conn, copy.deepcopy(task))

    # --- helpers ------------------------------------------------------------

    async def _project(self, project_id: str) -> models.Project | None:
        project_id = (project_id or "").strip()
        if not project_id:
            return None
        async with self.engine.connect() as conn:
            return await payload_one(conn, "projects", project_id, models.Project.from_wire)

    async def _project_workflow_id(self, project_id: str) -> str:
        project = await self._project(project_id)
        return (project.workflow_id or "").strip() if project is not None else ""

    async def _project_issue_workflow_id(self, project_id: str) -> str:
        workflow_id = catalog_repo.project_issue_workflow_id(project_id)
        if not workflow_id:
            return ""
        async with self.engine.connect() as conn:
            existing = await payload_one(
                conn, "workflows", workflow_id, models.WorkflowDefinition.from_wire
            )
        return workflow_id if existing is not None else ""

    async def default_issue_workflow(self, project_id: str, source: str, kind: str) -> str:
        value = models.Issue(project_id=project_id, source=source, kind=kind)
        catalog_repo.bind_default_workflow(
            value,
            await self._project_workflow_id(project_id),
            await self._project_issue_workflow_id(project_id),
        )
        return value.workflow_id

    async def responsible_user(self, value: models.Issue) -> Any:
        """Explicit responsibility first, then the project owner."""
        user_id = value.assignee_user_id
        if user_id == 0:
            project = await self._project(value.project_id)
            if project is None or project.owner_id == 0:
                raise ValueError("项目未配置 Owner，需求也未配置责任人")
            user_id = project.owner_id
        user = await self._users.user(user_id)
        if user is None:
            raise ValueError("需求责任人或项目 Owner 未关联有效用户")
        return user

    async def issue_has_task(self, issue_id: str) -> bool:
        return await self.issue_has_task_for_workflow(issue_id, "")

    async def issue_has_task_for_workflow(self, issue_id: str, workflow_id: str) -> bool:
        issue_id = (issue_id or "").strip()
        if not issue_id:
            return False
        workflow_id = (workflow_id or "").strip()
        for task in await self._tasks.tasks():
            if task.issue_id != issue_id:
                continue
            task_workflow = (task.workflow_id or "").strip()
            # Legacy tasks may carry no workflowId: treat them as already run.
            if workflow_id == "" or task_workflow == "" or task_workflow == workflow_id:
                return True
        if workflow_id != "":
            return False
        value = await self.issue(issue_id)
        return value is not None and (value.latest_task_id or "").strip() != ""

    # --- deletion -----------------------------------------------------------

    async def issue_deletion_runs(
        self, issue_id: str, mode: int = IssueDeletionMode.NORMAL
    ) -> list[str]:
        async with self.engine.begin() as conn:
            return await self._issue_deletion_runs(conn, issue_id, mode)

    async def _issue_deletion_runs(self, conn, issue_id: str, mode: int) -> list[str]:
        row = (
            await conn.execute(
                text(f"SELECT payload FROM issues WHERE id = :id{self._lock_clause()}"),
                {"id": issue_id},
            )
        ).first()
        if row is None:
            raise IssueNotFoundError()
        raw = payload_value(row._mapping["payload"])
        if not isinstance(raw, dict):
            raise TypeError("issue payload is not an object")
        value = models.Issue.from_wire(raw)
        state = (await self._issue_deletion_states(conn, [value]))[value.id]
        if state.block is not None:
            raise IssueBusyError()
        if mode == IssueDeletionMode.NORMAL and state.requires_force():
            raise IssueForceRequiredError()
        if mode == IssueDeletionMode.UNSUCCESSFUL and state.successful:
            raise IssueSucceededError()
        return state.run_ids

    async def delete_issue(self, issue_id: str) -> None:
        await self.delete_issue_after_run_cleanup(issue_id, IssueDeletionMode.UNSUCCESSFUL)

    async def delete_issue_after_run_cleanup(
        self, issue_id: str, mode: int = IssueDeletionMode.UNSUCCESSFUL
    ) -> None:
        """Recheck the conditions and remove the issue atomically."""
        async with self._lock, self.engine.begin() as conn:
            issue_ids = await self._issue_deletion_runs(conn, issue_id, mode)
            if issue_ids:
                raise ValueError("请先清理需求的历史运行记录")
            await self._tasks._delete_issue_tasks_in_tx(conn, issue_id)
            for table in ("issue_comments", "issue_images", "issue_attachments"):
                await conn.execute(
                    text(f"DELETE FROM {table} WHERE issue_id = :issue_id"),
                    {"issue_id": issue_id},
                )
            await conn.execute(text("DELETE FROM issues WHERE id = :id"), {"id": issue_id})

    async def issue_deletion_states(
        self, issues: list[models.Issue]
    ) -> dict[str, IssueDeletionState]:
        async with self.engine.connect() as conn:
            return await self._issue_deletion_states(conn, issues)

    async def _issue_deletion_states(
        self, conn, issues: list[models.Issue]
    ) -> dict[str, IssueDeletionState]:
        """Check complete execution history in two bulk queries."""
        states: dict[str, IssueDeletionState] = {}
        if not issues:
            return states
        ids = [value.id for value in issues]
        for value in issues:
            state = IssueDeletionState(successful=value.status == "done")
            if value.clarification.status == "analyzing":
                state.block = IssueDeletionBlock(
                    code="clarifying", reason="正在澄清，请先停止澄清后再删除"
                )
            states[value.id] = state

        placeholders = ", ".join(f":id{i}" for i in range(len(ids)))
        params = {f"id{i}": value for i, value in enumerate(ids)}
        task_rows = (
            await conn.execute(
                text(
                    "SELECT id, issue_id, run_id, status FROM tasks "
                    f"WHERE issue_id IN ({placeholders})"
                ),
                params,
            )
        ).fetchall()
        # Legacy runs can be linked solely by their Task's RunID.
        run_issues: dict[str, set[str]] = {}
        run_ids: list[str] = []
        for row in task_rows:
            task_id, task_issue, task_run, status = (
                row._mapping["id"],
                row._mapping["issue_id"],
                row._mapping["run_id"] or "",
                row._mapping["status"] or "",
            )
            state = states.get(task_issue)
            if state is None:
                raise ValueError(f"执行任务 {task_id} 的需求编号与记录不一致")
            state.add_task(task_id, status)
            if task_run:
                if task_run not in run_issues:
                    run_issues[task_run] = set()
                    run_ids.append(task_run)
                run_issues[task_run].add(task_issue)

        expr = self._execution_json("issueId")
        sql = (
            "SELECT id, status, "
            f"{expr} AS issue_id, "
            "EXISTS (SELECT 1 FROM run_nodes WHERE run_id = runs.id "
            "AND status IN ('running', 'pending_input')) AS active_nodes "
            "FROM runs "
            f"WHERE {expr} IN ({placeholders})"
        )
        run_params = dict(params)
        if run_ids:
            run_placeholders = ", ".join(f":run{i}" for i in range(len(run_ids)))
            sql += f" OR id IN ({run_placeholders})"
            run_params.update({f"run{i}": value for i, value in enumerate(run_ids)})
        run_rows = (await conn.execute(text(sql), run_params)).fetchall()
        for row in run_rows:
            run_id = row._mapping["id"]
            run_issue = (row._mapping["issue_id"] or "").strip()
            active = bool(row._mapping["active_nodes"])
            linked = run_issues.get(run_id, set())
            for issue_id in linked:
                states[issue_id].add_run(run_id, row._mapping["status"] or "", active)
            state = states.get(run_issue)
            if state is not None and run_issue not in linked:
                state.add_run(run_id, row._mapping["status"] or "", active)
        return states

    async def issue_closure_allowed(
        self, issues: list[models.Issue]
    ) -> dict[str, bool]:
        """Settled execution history is fine; active work is not."""
        states = await self.issue_deletion_states(issues)
        return {issue_id: state.block is None for issue_id, state in states.items()}

    async def close_issue(self, issue_id: str) -> models.Issue:
        async def patch(value: models.Issue) -> None:
            allowed = await self.issue_closure_allowed([copy.deepcopy(value)])
            if not allowed.get(value.id, False):
                raise IssueCloseBusyError()
            value.status = "closed"
            value.close_source = "manual"
            value.automation_state = "ignored"

        return await self.patch_issue((issue_id or "").strip(), patch)

    # --- images -------------------------------------------------------------

    async def issue_images(self, issue_id: str) -> list[IssueImage]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, name FROM issue_images WHERE issue_id = :issue_id "
                        "ORDER BY position"
                    ),
                    {"issue_id": issue_id},
                )
            ).fetchall()
        return [
            IssueImage(id=row._mapping["id"] or "", name=row._mapping["name"] or "")
            for row in rows
        ]

    async def issue_image(self, issue_id: str, image_id: str) -> IssueImage | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, name, media_type, data FROM issue_images "
                        "WHERE issue_id = :issue_id AND id = :id"
                    ),
                    {"issue_id": issue_id, "id": image_id},
                )
            ).first()
        return _image_from_row(row) if row is not None else None

    async def issue_images_with_data(self, issue_id: str) -> list[IssueImage]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, name, media_type, data FROM issue_images "
                        "WHERE issue_id = :issue_id ORDER BY position"
                    ),
                    {"issue_id": issue_id},
                )
            ).fetchall()
        return [_image_from_row(row) for row in rows]

    async def create_issue_with_images(
        self, value: models.Issue, images: list[IssueImage]
    ) -> None:
        await self.create_issue_with_assets(value, images, [])

    async def create_issue_with_assets(
        self,
        value: models.Issue,
        images: list[IssueImage],
        attachments: list[IssueAttachment],
    ) -> None:
        value = copy.deepcopy(value)
        async with self._lock:
            prepared = await self._prepare_issue_for_save(
                value, from_sync=False, existing_only=False
            )
            async with self.engine.begin() as conn:
                await self._create_issue_with_assets(conn, prepared, images, attachments)

    async def put_issue_with_copied_images(
        self, value: models.Issue, previous_id: str
    ) -> None:
        """Save the tracker issue before its local predecessor is removed."""
        value = copy.deepcopy(value)
        async with self._lock:
            prepared = await self._prepare_issue_for_save(
                value, from_sync=False, existing_only=False
            )
            async with self.engine.begin() as conn:
                await upsert(conn, "issues", issue_values(prepared), is_mysql=self._is_mysql())
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, name, media_type, data, position FROM issue_images "
                            "WHERE issue_id = :issue_id"
                        ),
                        {"issue_id": previous_id},
                    )
                ).fetchall()
                for row in rows:
                    await self._insert_ignore(
                        conn,
                        "issue_images",
                        {
                            "issue_id": prepared.id,
                            "id": row._mapping["id"],
                            "name": row._mapping["name"],
                            "media_type": row._mapping["media_type"],
                            "data": row._mapping["data"],
                            "position": row._mapping["position"],
                        },
                    )
                await self._copy_issue_attachments(conn, previous_id, prepared.id)

    async def _create_issue_with_assets(
        self,
        conn,
        value: models.Issue,
        images: list[IssueImage],
        attachments: list[IssueAttachment],
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO issues (id, project_id, number, title, status, kind, source, "
                "workflow_id, assignee_user_id, external_id, payload, created_at, updated_at) "
                "VALUES (:id, :project_id, :number, :title, :status, :kind, :source, "
                ":workflow_id, :assignee_user_id, :external_id, :payload, :created_at, :updated_at)"
            ),
            issue_values(value),
        )
        for position, image in enumerate(images):
            await self._insert_row(
                conn,
                "issue_images",
                {
                    "issue_id": value.id,
                    "id": image.id,
                    "name": image.name,
                    "media_type": image.media_type,
                    "data": image.data,
                    "position": position,
                },
            )
        for position, attachment in enumerate(attachments):
            size = attachment.size or len(attachment.data)
            await self._insert_row(
                conn,
                "issue_attachments",
                {
                    "issue_id": value.id,
                    "id": attachment.id,
                    "name": attachment.name,
                    "kind": attachment.kind,
                    "media_type": attachment.media_type,
                    "size": size,
                    "data": attachment.data,
                    "position": position,
                },
            )

    async def _insert_row(self, conn, table: str, values: dict[str, Any]) -> None:
        columns = sorted(values)
        placeholders = ", ".join(f":{name}" for name in columns)
        await conn.execute(
            text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"), values
        )

    async def _insert_ignore(self, conn, table: str, values: dict[str, Any]) -> None:
        columns = sorted(values)
        placeholders = ", ".join(f":{name}" for name in columns)
        verb = "INSERT IGNORE" if self._is_mysql() else "INSERT OR IGNORE"
        await conn.execute(
            text(f"{verb} INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"), values
        )

    async def _copy_issue_attachments(self, conn, previous_id: str, next_id: str) -> None:
        rows = (
            await conn.execute(
                text(
                    "SELECT id, name, kind, media_type, size, data, position "
                    "FROM issue_attachments WHERE issue_id = :issue_id"
                ),
                {"issue_id": previous_id},
            )
        ).fetchall()
        for row in rows:
            await self._insert_ignore(
                conn,
                "issue_attachments",
                {
                    "issue_id": next_id,
                    "id": row._mapping["id"],
                    "name": row._mapping["name"],
                    "kind": row._mapping["kind"],
                    "media_type": row._mapping["media_type"],
                    "size": row._mapping["size"],
                    "data": row._mapping["data"],
                    "position": row._mapping["position"],
                },
            )

    # --- attachments --------------------------------------------------------

    async def issue_attachments(self, issue_id: str) -> list[IssueAttachment]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, name, kind, media_type, size FROM issue_attachments "
                        "WHERE issue_id = :issue_id ORDER BY position"
                    ),
                    {"issue_id": issue_id},
                )
            ).fetchall()
        return [
            IssueAttachment(
                id=row._mapping["id"] or "",
                name=row._mapping["name"] or "",
                kind=row._mapping["kind"] or "",
                media_type=row._mapping["media_type"] or "",
                size=int(row._mapping["size"] or 0),
            )
            for row in rows
        ]

    async def issue_attachment(
        self, issue_id: str, attachment_id: str
    ) -> IssueAttachment | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, name, kind, media_type, size, data FROM issue_attachments "
                        "WHERE issue_id = :issue_id AND id = :id"
                    ),
                    {"issue_id": issue_id, "id": attachment_id},
                )
            ).first()
        return _attachment_from_row(row) if row is not None else None

    async def issue_attachments_with_data(self, issue_id: str) -> list[IssueAttachment]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, name, kind, media_type, size, data FROM issue_attachments "
                        "WHERE issue_id = :issue_id ORDER BY position"
                    ),
                    {"issue_id": issue_id},
                )
            ).fetchall()
        return [_attachment_from_row(row) for row in rows]

    async def add_issue_attachments(
        self,
        issue_id: str,
        attachments: list[IssueAttachment],
        max_count: int = 0,
        max_total_bytes: int = 0,
    ) -> list[IssueAttachment]:
        async with self._lock, self.engine.begin() as conn:
            await self._lock_issue_attachment_owner(conn, issue_id)
            existing = (
                await conn.execute(
                    text(
                        "SELECT size, position FROM issue_attachments "
                        "WHERE issue_id = :issue_id ORDER BY position"
                    ),
                    {"issue_id": issue_id},
                )
            ).fetchall()
            if max_count > 0 and len(existing) + len(attachments) > max_count:
                raise IssueAttachmentCountLimitError()
            total = 0
            next_position = 0
            for row in existing:
                total += int(row._mapping["size"] or 0)
                if int(row._mapping["position"] or 0) >= next_position:
                    next_position = int(row._mapping["position"]) + 1
            for attachment in attachments:
                total += attachment.size or len(attachment.data)
                if max_total_bytes > 0 and total > max_total_bytes:
                    raise IssueAttachmentTotalLimitError()

            added: list[IssueAttachment] = []
            for offset, attachment in enumerate(attachments):
                meta = copy.deepcopy(attachment)
                meta.size = meta.size or len(meta.data)
                await conn.execute(
                    text(
                        "INSERT INTO issue_attachments "
                        "(issue_id, id, name, kind, media_type, size, data, position) "
                        "VALUES (:issue_id, :id, :name, :kind, :media_type, :size, :data, :position)"
                    ),
                    {
                        "issue_id": issue_id,
                        "id": meta.id,
                        "name": meta.name,
                        "kind": meta.kind,
                        "media_type": meta.media_type,
                        "size": meta.size,
                        "data": meta.data,
                        "position": next_position + offset,
                    },
                )
                added.append(IssueAttachment(
                    id=meta.id,
                    name=meta.name,
                    kind=meta.kind,
                    media_type=meta.media_type,
                    size=meta.size,
                ))
            return added

    async def delete_issue_attachment(self, issue_id: str, attachment_id: str) -> bool:
        async with self._lock, self.engine.begin() as conn:
            await self._lock_issue_attachment_owner(conn, issue_id)
            result = await conn.execute(
                text(
                    "DELETE FROM issue_attachments WHERE issue_id = :issue_id AND id = :id"
                ),
                {"issue_id": issue_id, "id": attachment_id},
            )
            return bool(result.rowcount)

    async def _lock_issue_attachment_owner(self, conn, issue_id: str) -> None:
        row = (
            await conn.execute(
                text(f"SELECT id FROM issues WHERE id = :id{self._lock_clause()}"),
                {"id": issue_id},
            )
        ).first()
        if row is None:
            raise IssueNotFoundError()

    # --- dependency graph ---------------------------------------------------

    async def put_issue_with_relations(
        self,
        value: models.Issue,
        images: list[IssueImage],
        attachments: list[IssueAttachment],
        relate: Any,
    ) -> None:
        """Settle parent/prerequisites while holding the project's row lock."""
        value = copy.deepcopy(value)
        async with self._lock:
            prepared = await self._prepare_issue_for_save(
                value, from_sync=False, existing_only=False
            )
            async with self.engine.begin() as conn:
                locked = (
                    await conn.execute(
                        text(
                            f"SELECT id FROM projects WHERE id = :id{self._lock_clause()}"
                        ),
                        {"id": prepared.project_id},
                    )
                ).first()
                if locked is None:
                    raise LookupError("project not found")
                current = await self._project_issues_in_tx(conn, prepared.project_id)
                result = relate(prepared, current)
                await _maybe_await(result)
                if not images and not attachments:
                    await upsert(
                        conn, "issues", issue_values(prepared), is_mysql=self._is_mysql()
                    )
                    return
                await self._create_issue_with_assets(conn, prepared, images, attachments)

    async def _project_issues_in_tx(self, conn, project_id: str) -> list[models.Issue]:
        rows = (
            await conn.execute(
                text(
                    "SELECT payload, assignee_user_id FROM issues WHERE project_id = :project_id"
                ),
                {"project_id": project_id},
            )
        ).fetchall()
        return [value for row in rows if (value := _issue_from_row(row)) is not None]

    async def unmet_issue_prerequisites(
        self, value: models.Issue
    ) -> list[models.IssuePrerequisite]:
        if not value.depends_on and not await self._issue_has_children(value):
            return []
        return issue_domain.unmet_issue_prerequisites(
            value, await self.project_issues(value.project_id)
        )

    async def _issue_has_children(self, value: models.Issue) -> bool:
        async with self.engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM issues WHERE project_id = :project_id "
                        f"AND {self._payload_json('parentId')} = :id"
                    ),
                    {"project_id": value.project_id, "id": value.id},
                )
            ).scalar()
        return bool(count)


def _image_from_row(row) -> IssueImage:
    return IssueImage(
        id=row._mapping["id"] or "",
        name=row._mapping["name"] or "",
        media_type=row._mapping["media_type"] or "",
        data=row._mapping["data"] or b"",
    )


def _attachment_from_row(row) -> IssueAttachment:
    return IssueAttachment(
        id=row._mapping["id"] or "",
        name=row._mapping["name"] or "",
        kind=row._mapping["kind"] or "",
        media_type=row._mapping["media_type"] or "",
        size=int(row._mapping["size"] or 0),
        data=row._mapping["data"] or b"",
    )


__all__ = [
    "ISSUE_ATTACHMENT_KIND_FILE",
    "ISSUE_ATTACHMENT_KIND_HTML",
    "ISSUE_ATTACHMENT_KIND_IMAGE",
    "ISSUE_ATTACHMENT_KIND_MARKDOWN",
    "IssueAttachment",
    "IssueAttachmentCountLimitError",
    "IssueAttachmentTotalLimitError",
    "IssueBusyError",
    "IssueCloseBusyError",
    "IssueDeletionBlock",
    "IssueDeletionMode",
    "IssueDeletionState",
    "IssueForceRequiredError",
    "IssueImage",
    "IssueNotFoundError",
    "IssueSucceededError",
    "IssuesRepo",
    "issue_values",
    "preserve_issue_delivery_fields",
]