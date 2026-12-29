"""Tracker synchronization service."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlparse

from hhcortex.domain import models as domain_models
from hhcortex.gofmt import go_quote

from . import delivery as tracker_delivery
from .catalog import (
    bind_project_owner_tracker_mcp,
    bind_project_user_tracker_mcp,
    bind_tracker_mcp,
)
from .external_mr import ExternalMRMixin
from .github import GitHubMixin
from .mcp_client import new_mcp_client
from .merge_mr import (
    DecodeError,
    MergeMRMixin,
    TrackerError,
    auth_mcp_servers,
    auth_project,
    auth_repositories,
    auth_user,
    decode_go_str,
    lookup_json_key,
    store_call,
    store_found,
    strict_json_loads,
    utcnow,
)
from .mr_delivery_sync import MRDeliverySyncMixin
from .mr_state_lookup import MRStateLookupMixin
from .tapd_url import (
    parse_tapd_story_url,
    tapd_external_type,
    tapd_issue_is_task,
    tapd_work_item_url,
    tapd_workspace_from_url,
)

_LOG = logging.getLogger("hhcortex.tracker")
_EPOCH = dt.datetime(1970, 1, 1)
_INT_RE = re.compile(r"^[+-]?\d+$")

TAPD_STORY_FIELDS = "id,name,description,status,owner,priority,iteration_id,created,modified"
TAPD_BUG_FIELDS = (
    "id,title,description,status,current_owner,severity,priority,iteration_id,created,modified"
)
TAPD_TASK_FIELDS = (
    "id,name,description,status,owner,priority_label,story_id,iteration_id,created,modified"
)
tapdStoryFields = TAPD_STORY_FIELDS
tapdBugFields = TAPD_BUG_FIELDS
tapdTaskFields = TAPD_TASK_FIELDS


def _sync_log_id(started: dt.datetime) -> str:
    return f"sync-{int((started - _EPOCH).total_seconds() * 1_000_000_000)}"


def _copy_sync_config(cfg):
    return copy.copy(cfg)


class SyncConfigHolder:
    """Thread-safe configuration holder."""

    def __init__(self) -> None:
        self._data = domain_models.SyncConfig()

    def get(self):
        return _copy_sync_config(self._data)

    def set(self, cfg) -> None:
        self._data = _copy_sync_config(cfg)

    Get = get
    Set = set


class _ServiceState:
    def __init__(self) -> None:
        self.github_api_base = ""
        self.git_host_api_base = ""
        self.cfg = SyncConfigHolder()
        self.gongfeng = None
        self.tapd = None
        self.auth_token = ""
        self.gf_source = ""
        self.tapd_source = ""
        self.mr_cache: dict[str, object] = {}
        self.landed_on_default: set[str] = set()
        self.logs_: list[domain_models.SyncLog] = []
        self.syncing = False
        self.project_auth = None
        self.delivery_reconcile_once = False
        self._auto_task: asyncio.Task | None = None
        self._mr_sync_task: asyncio.Task | None = None
        self.github_http = None
        self.github_http_factory = None
        self._github_http_factory = None
        self.git_host_http_factory = None
        self._git_host_http_factory = None


def _has_user_directory(obj) -> bool:
    if obj is None:
        return False
    if callable(getattr(obj, "user_by_login_name", None)) and callable(
        getattr(obj, "users", None)
    ):
        return True
    users = getattr(obj, "users", None)
    return users is not None and callable(getattr(users, "user_by_login_name", None))


class Service(
    _ServiceState,
    MergeMRMixin,
    MRStateLookupMixin,
    GitHubMixin,
    ExternalMRMixin,
    MRDeliverySyncMixin,
):
    """Orchestrates bidirectional sync between the store and external trackers."""

    def __init__(self) -> None:
        _ServiceState.__init__(self)

    # --- configuration ---

    def configure(self, cfg) -> None:
        self.configure_with_catalog(cfg, [])

    def configure_with_catalog(self, cfg, servers) -> None:
        self.cfg.set(cfg)
        gf = bind_tracker_mcp("gongfeng", cfg, servers, self.auth_token)
        tapd = bind_tracker_mcp("tapd", cfg, servers, self.auth_token)
        self.gf_source, self.tapd_source = gf.source, tapd.source
        self.gongfeng = (
            new_mcp_client(gf.url, gf.headers) if gf.url != "" else None
        )
        self.tapd = new_mcp_client(tapd.url, tapd.headers) if tapd.url != "" else None

    async def configure_with_store(self, cfg, store) -> None:
        self.project_auth = store
        servers: list = []
        if store is not None:
            servers = await auth_mcp_servers(store)
        self.configure_with_catalog(cfg, servers)

    async def tracker_client_for_project(self, kind: str, project_id: str):
        if self.project_auth is None:
            if (kind or "").strip().lower() == "tapd":
                if self.tapd is None:
                    raise TrackerError("tapd client not configured")
                return self.tapd, self.tapd_source
            if self.gongfeng is None:
                raise TrackerError("gongfeng client not configured")
            return self.gongfeng, self.gf_source
        project, ok = await auth_project(self.project_auth, (project_id or "").strip())
        if not ok or project is None:
            raise TrackerError(f"项目 {project_id} 不存在")
        if project.owner_id <= 0:
            raise TrackerError(f"项目 {project.id} 未设置 Owner")
        owner, ok = await auth_user(self.project_auth, project.owner_id)
        if not ok or owner is None:
            raise TrackerError(f"项目 {project.id} 的 Owner 不存在")
        servers = await auth_mcp_servers(self.project_auth)
        try:
            binding = bind_project_owner_tracker_mcp(
                kind, self.cfg.get(), servers, project.id, owner
            )
        except ValueError as exc:
            raise TrackerError(str(exc)) from exc
        return new_mcp_client(binding.url, binding.headers), binding.source

    async def tracker_client_for_write_back(self, kind: str, project_id: str, issue):
        if self.project_auth is None:
            return await self.tracker_client_for_project(kind, project_id)
        project, ok = await auth_project(self.project_auth, (project_id or "").strip())
        if not ok or project is None:
            raise TrackerError(f"项目 {project_id} 不存在")
        if issue.assignee_user_id > 0:
            user, ok = await auth_user(self.project_auth, issue.assignee_user_id)
            if not ok or user is None:
                raise TrackerError("需求责任人未关联有效用户，无法写回原单")
            servers = await auth_mcp_servers(self.project_auth)
            try:
                binding = bind_project_user_tracker_mcp(
                    kind, self.cfg.get(), servers, project.id, user, "责任人"
                )
            except ValueError as exc:
                raise TrackerError(str(exc)) from exc
            return new_mcp_client(binding.url, binding.headers), binding.source
        return await self.tracker_client_for_project(kind, project.id)

    async def gongfeng_client_for_remote_project(self, remote_project: str):
        if self.project_auth is not None:
            remote_project = (remote_project or "").strip()
            for repo in await auth_repositories(self.project_auth):
                if (repo.gongfeng_project_id or "").strip() == remote_project:
                    return await self.tracker_client_for_project(
                        "gongfeng", repo.project_id
                    )
            raise TrackerError(f"工蜂项目 {remote_project} 未绑定本地项目")
        return await self.tracker_client_for_project("gongfeng", "")

    def set_auth_token(self, token: str) -> None:
        self.auth_token = token

    # --- background sync ---

    def start_auto_sync(self, store) -> None:
        self._cancel_auto_sync()
        cfg = self.cfg.get()
        if not cfg.auto_sync_enabled or cfg.auto_sync_interval_sec <= 0:
            return
        interval = max(float(cfg.auto_sync_interval_sec), 30.0)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def runner() -> None:
            try:
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await self.pull_all(store)
                    except Exception as exc:
                        _LOG.warning("auto-sync error: %s", exc)
            except asyncio.CancelledError:
                return

        self._auto_task = loop.create_task(runner())

    def _cancel_auto_sync(self) -> None:
        task = self._auto_task
        if task is not None:
            task.cancel()
            self._auto_task = None

    def stop_auto_sync(self) -> None:
        self._cancel_auto_sync()

    # --- logs and sync lock ---

    def logs(self) -> list[domain_models.SyncLog]:
        out = list(self.logs_)
        out.reverse()
        return out[:100]

    def add_log(self, entry: domain_models.SyncLog) -> None:
        self.logs_.append(entry)
        if len(self.logs_) > 200:
            self.logs_ = self.logs_[-200:]

    def begin_sync(self) -> bool:
        if self.syncing:
            return False
        self.syncing = True
        return True

    def end_sync(self) -> None:
        self.syncing = False

    def is_syncing(self) -> bool:
        return self.syncing

    # --- pull ---

    async def pull_all(self, store) -> None:
        if not self.begin_sync():
            raise TrackerError("sync already in progress")
        try:
            last_err: Exception | None = None
            repositories = await store_call(store, "repositories")
            for repo in repositories or []:
                if repo.provider == "github":
                    started = utcnow()
                    n = 0
                    err: Exception | None = None
                    try:
                        n = await self.pull_github_issues(store, repo)
                    except Exception as exc:
                        err = exc
                        n = getattr(exc, "count", 0) or 0
                    status = "success"
                    message = f"GitHub: imported {n} work items"
                    if err is not None:
                        status = "failed"
                        message = str(err)
                    self.add_log(
                        domain_models.SyncLog(
                            id=_sync_log_id(started),
                            direction="pull",
                            source="github",
                            action="sync_issues",
                            status=status,
                            message=message,
                            project_id=repo.project_id,
                            started_at=started,
                            finished_at=utcnow(),
                        )
                    )
                    if err is not None:
                        last_err = err
                    continue
                if repo.provider != "gongfeng" or repo.gongfeng_project_id == "":
                    continue
                try:
                    client, source = await self.tracker_client_for_project(
                        "gongfeng", repo.project_id
                    )
                except Exception as exc:
                    last_err = exc
                    continue
                try:
                    await self.pull_gongfeng_issues(client, store, repo)
                except Exception as exc:
                    last_err = TrackerError(self.auth_error("工蜂", source, exc))

            try:
                await self.pull_tapd_stories(store)
            except Exception as exc:
                if last_err is None:
                    last_err = exc
                else:
                    last_err = TrackerError(f"{last_err}；{exc}")

            await prune_duplicate_external_issues(store)

            cfg = self.cfg.get()
            cfg.last_sync_at = utcnow()
            if last_err is not None:
                cfg.last_sync_status = "failed"
                cfg.last_sync_error = str(last_err)
            else:
                cfg.last_sync_status = "success"
                cfg.last_sync_error = ""
            self.cfg.set(cfg)
            try:
                await store_call(store, "put_sync_config", cfg)
            except Exception:
                pass
            if last_err is not None:
                raise last_err
        finally:
            self.end_sync()

    async def pull_schedule_job(self, store, job):
        if not self.begin_sync():
            raise TrackerError("sync already in progress")
        try:
            source = (job.source or "").strip().lower()
            if source == "github":
                return await self._pull_schedule_github(store, job)
            if source == "gongfeng":
                return await self._pull_schedule_gongfeng(store, job)
            if source == "tapd":
                if (
                    (job.tapd_workspace_id or "").strip() == ""
                    or (job.tapd_iteration_id or "").strip() == ""
                ):
                    raise TrackerError("schedule job needs TAPD workspace and iteration")
                return await self.pull_scheduled_tapd_pool(store, job)
            raise TrackerError(f"unknown schedule source {go_quote(job.source)}")
        finally:
            self.end_sync()

    async def _pull_schedule_github(self, store, job):
        count = 0
        last_err: Exception | None = None
        for repo in await store_call(store, "repositories") or []:
            if repo.provider == "github" and (
                job.project_id == "" or repo.project_id == job.project_id
            ):
                try:
                    count += await self.pull_github_issues(store, repo)
                except Exception as exc:
                    count += getattr(exc, "count", 0) or 0
                    last_err = exc
        if last_err is not None:
            if not hasattr(last_err, "count"):
                last_err.count = count  # type: ignore[attr-defined]
            raise last_err
        return count, []

    async def _pull_schedule_gongfeng(self, store, job):
        count = 0
        last_err: Exception | None = None
        for repo in await store_call(store, "repositories") or []:
            if job.project_id != "" and repo.project_id != job.project_id:
                continue
            if repo.provider != "gongfeng" or repo.gongfeng_project_id == "":
                continue
            try:
                client, _ = await self.tracker_client_for_project(
                    "gongfeng", repo.project_id
                )
            except Exception as exc:
                last_err = exc
                continue
            try:
                count += await self.pull_gongfeng_issues(client, store, repo)
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            raise last_err
        return count, []

    # --- Gongfeng issues ---

    async def pull_gongfeng_issues(self, client, store, repo) -> int:
        started = utcnow()
        issues_by_iid: dict[int, GongfengIssue] = {}
        for state in ("opened", "closed"):
            for page in range(1, 21):
                args = {
                    "project_id": repo.gongfeng_project_id,
                    "per_page": 100,
                    "page": page,
                    "state": state,
                    "order_by": "updated_at",
                    "sort": "desc",
                }
                try:
                    raw = await client.call_tool("search_project_issues", args)
                except Exception as exc:
                    self.add_log(
                        domain_models.SyncLog(
                            id=_sync_log_id(started),
                            direction="pull",
                            source="gongfeng",
                            action="sync_issues",
                            status="failed",
                            message=actionable_auth_error("工蜂", exc),
                            project_id=repo.project_id,
                            started_at=started,
                            finished_at=utcnow(),
                        )
                    )
                    raise
                page_issues = parse_gongfeng_issues(raw)
                for issue in page_issues:
                    issues_by_iid[issue.iid] = issue
                if len(page_issues) < 100:
                    break
        issues = list(issues_by_iid.values())
        if len(issues) == 0:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="pull",
                    source="gongfeng",
                    action="sync_issues",
                    status="success",
                    message="工蜂未返回工作项",
                    project_id=repo.project_id,
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            return 0
        count = 0
        for gi in issues:
            existing, found = await find_gongfeng_issue(store, repo, gi)
            issue = gongfeng_synced_issue(repo, gi, existing, found)
            try:
                await store_call(store, "put_synced_issue", issue)
            except Exception as exc:
                _LOG.warning("sync gongfeng issue %d: %s", gi.iid, exc)
                continue
            count += 1
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="pull",
                source="gongfeng",
                action="sync_issues",
                status="success",
                count=count,
                message=f"同步 {count} 条工蜂 issue",
                project_id=repo.project_id,
                started_at=started,
                finished_at=utcnow(),
            )
        )
        return count

    async def create_gongfeng_issue(self, store, issue):
        issue = copy.deepcopy(issue)
        started = utcnow()
        repo, ok = await store_found(store, "repository", issue.repository_id)
        if (
            not ok
            or repo is None
            or repo.provider != "gongfeng"
            or repo.gongfeng_project_id == ""
        ):
            raise TrackerError("issue must bind a valid gongfeng repository")
        client, _ = await self.tracker_client_for_project("gongfeng", repo.project_id)
        args: dict[str, object] = {
            "project_id": repo.gongfeng_project_id,
            "title": issue.title,
            "description": issue.description,
        }
        if issue.priority != "":
            args["labels"] = "priority-" + issue.priority
        try:
            raw = await client.call_tool("create_issue", args)
        except Exception as exc:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="push",
                    source="gongfeng",
                    action="create_issue",
                    status="failed",
                    message=actionable_auth_error("工蜂", exc),
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            raise
        gi, err = decode_created_record(raw, decode_gongfeng_issue, "gongfengIssue")
        if err is not None:
            raise TrackerError(f"decode created issue: {err}") from err
        issue.source = "gongfeng"
        issue.external_ref = domain_models.ExternalRef(
            source="gongfeng",
            external_id=str(gi.id),
            external_iid=gi.iid,
            external_url=_gongfeng_issue_url(repo, gi.iid),
            external_state=gi.state,
            external_type="issue",
            synced_at=utcnow(),
        )
        previous_id = issue.id
        if gi.iid > 0:
            issue.number = gi.iid
            issue.id = f"gf-{repo.id}-{gi.iid}"
        await save_created_tracker_issue(store, issue, previous_id, "gf-")
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="push",
                source="gongfeng",
                action="create_issue",
                status="success",
                count=1,
                message=f"创建工蜂 issue #{gi.iid}: {gi.title}",
                project_id=issue.project_id,
                started_at=started,
                finished_at=utcnow(),
            )
        )
        return issue

    async def write_back_clarification(self, store, issue, body: str) -> None:
        body = (body or "").strip()
        if body == "":
            raise TrackerError("clarification summary is empty")
        if issue.external_ref is None:
            return
        source = (issue.source or "").strip().lower()
        if source == "gongfeng":
            repo, ok = await store_found(store, "repository", issue.repository_id)
            if not ok or repo is None or (repo.gongfeng_project_id or "").strip() == "":
                raise TrackerError("issue must bind a valid gongfeng repository")
            raw_id = (issue.external_ref.external_id or "").strip()
            if not _INT_RE.match(raw_id):
                raise TrackerError("gongfeng external issue id is invalid")
            issue_id = int(raw_id)
            if issue_id <= 0:
                raise TrackerError("gongfeng external issue id is invalid")
            client, _ = await self.tracker_client_for_write_back(
                "gongfeng", repo.project_id, issue
            )
            await client.call_tool(
                "create_issue_note",
                {
                    "project_id": repo.gongfeng_project_id,
                    "issue_id": issue_id,
                    "note_message": body,
                },
            )
        elif source == "tapd":
            project, ok = await store_found(store, "project", issue.project_id)
            if not ok or project is None:
                raise TrackerError(f"project {go_quote(issue.project_id)} does not exist")
            workspace_id = tapd_workspace_from_url(issue.external_ref.external_url or "")
            if workspace_id == "":
                workspace_id = (project.tapd_workspace_id or "").strip()
            if workspace_id == "":
                raise TrackerError(
                    f"project {go_quote(issue.project_id)} needs tapdWorkspaceId configured"
                )
            entry_id = (issue.external_ref.external_id or "").strip()
            if entry_id == "":
                raise TrackerError("tapd external work item id is missing")
            client, _ = await self.tracker_client_for_write_back(
                "tapd", project.id, issue
            )
            await client.call_tool(
                "proxy_execute_tool",
                {
                    "tool_name": "comments_create",
                    "tool_args": {
                        "workspace_id": workspace_id,
                        "entry_type": tapd_external_type(issue),
                        "entry_id": entry_id,
                        "description": body,
                    },
                },
            )

    # --- TAPD ---

    async def tapd_pools(self, store) -> list[TapdPool]:
        pools: list[TapdPool] = []
        seen_key: set[str] = set()
        for project in await store_call(store, "projects") or []:
            ws = (project.tapd_workspace_id or "").strip()
            it = (project.tapd_iteration_id or "").strip()
            if ws == "" or it == "":
                continue
            key = ws + "|" + it
            if key in seen_key:
                continue
            seen_key.add(key)
            pools.append(TapdPool(project_id=project.id, workspace_id=ws, iteration_id=it))
        return pools

    async def pull_tapd_stories(self, store) -> int:
        started = utcnow()
        pools = await self.tapd_pools(store)
        if len(pools) == 0:
            return 0
        seen: dict[str, bool] = {}
        total = 0
        last_err: Exception | None = None
        for pool in pools:
            try:
                client, source = await self.tracker_client_for_project(
                    "tapd", pool.project_id
                )
            except Exception as exc:
                last_err = exc
                self.add_log(
                    domain_models.SyncLog(
                        id=_sync_log_id(started),
                        direction="pull",
                        source="tapd",
                        action="sync_stories",
                        status="failed",
                        count=0,
                        message=actionable_auth_error("TAPD", exc),
                        project_id=pool.project_id,
                        started_at=started,
                        finished_at=utcnow(),
                    )
                )
                continue
            try:
                n = await self.pull_tapd_pool(client, store, pool, seen)
            except Exception as exc:
                last_err = TrackerError(
                    f"项目 {pool.project_id}：{self.auth_error('TAPD', source, exc)}"
                )
                self.add_log(
                    domain_models.SyncLog(
                        id=_sync_log_id(started),
                        direction="pull",
                        source="tapd",
                        action="sync_stories",
                        status="failed",
                        count=0,
                        message=actionable_auth_error("TAPD", exc),
                        project_id=pool.project_id,
                        started_at=started,
                        finished_at=utcnow(),
                    )
                )
                continue
            total += n
        removed = 0
        if last_err is None:
            removed = await reconcile_tapd_issues(store, seen)
        if last_err is not None:
            raise last_err
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="pull",
                source="tapd",
                action="sync_stories",
                status="success",
                count=total,
                message=(
                    f"同步 {len(pools)} 个需求池：拉取 {total} 条（需求+缺陷），"
                    f"清理 {removed} 条"
                ),
                started_at=started,
                finished_at=utcnow(),
            )
        )
        return total

    async def pull_scheduled_tapd_pool(self, store, job):
        started = utcnow()
        project_id = (job.project_id or "").strip() or "platform"
        pool = TapdPool(
            project_id=project_id,
            workspace_id=(job.tapd_workspace_id or "").strip(),
            iteration_id=(job.tapd_iteration_id or "").strip(),
        )
        seen: dict[str, bool] = {}
        client, _ = await self.tracker_client_for_project("tapd", project_id)
        err: Exception | None = None
        count = 0
        try:
            count = await self.pull_tapd_pool(client, store, pool, seen)
        except Exception as exc:
            err = exc
        status = "success"
        message = tapd_pull_message(pool.iteration_id, count, 0)
        if err is not None:
            status = "failed"
            message = actionable_auth_error("TAPD", err)
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="pull",
                source="tapd",
                action="sync_stories",
                status=status,
                count=count,
                message=message,
                project_id=project_id,
                started_at=started,
                finished_at=utcnow(),
            )
        )
        if err is not None:
            raise err
        ids = await scheduled_tapd_issue_ids(store, project_id, seen)
        return count, ids

    async def pull_tapd_pool(self, client, store, pool: TapdPool, seen) -> int:
        page_size = 50
        stories: list[TapdStory] = []
        for page in range(1, 41):
            args = {
                "tool_name": "stories_get",
                "tool_args": {
                    "workspace_id": pool.workspace_id,
                    "iteration_id": pool.iteration_id,
                    "limit": page_size,
                    "page": page,
                    "fields": TAPD_STORY_FIELDS,
                },
            }
            raw = await client.call_tool("proxy_execute_tool", args)
            page_stories = parse_tapd_stories(raw)
            stories.extend(page_stories)
            if len(page_stories) < page_size:
                break
        count = 0
        for st in stories:
            st.id = (st.id or "").strip()
            if st.id == "" or seen.get(st.id):
                continue
            seen[st.id] = True
            try:
                await self.upsert_tapd_story(
                    store, pool.project_id, pool.workspace_id, st, 0, False
                )
            except Exception as exc:
                _LOG.warning("sync tapd story %s: %s", st.id, exc)
                continue
            count += 1
        bug_count = await self.pull_tapd_bugs(client, store, pool, seen, page_size)
        return count + bug_count

    async def pull_tapd_bugs(
        self, client, store, pool: TapdPool, seen, page_size: int
    ) -> int:
        bugs: list[TapdStory] = []
        for page in range(1, 41):
            args = {
                "tool_name": "bugs_get",
                "tool_args": {
                    "workspace_id": pool.workspace_id,
                    "iteration_id": pool.iteration_id,
                    "limit": page_size,
                    "page": page,
                    "fields": TAPD_BUG_FIELDS,
                },
            }
            try:
                raw = await client.call_tool("proxy_execute_tool", args)
            except Exception as exc:
                if is_tapd_empty_error(exc):
                    break
                raise
            page_bugs = parse_tapd_bugs(raw)
            bugs.extend(page_bugs)
            if len(page_bugs) < page_size:
                break
        count = 0
        for bg in bugs:
            bg.id = (bg.id or "").strip()
            if bg.id == "" or seen.get(bg.id):
                continue
            seen[bg.id] = True
            try:
                await self.upsert_tapd_bug(
                    store, pool.project_id, pool.workspace_id, bg, 0, False
                )
            except Exception as exc:
                _LOG.warning("sync tapd bug %s: %s", bg.id, exc)
                continue
            count += 1
        return count

    async def import_tapd_story(
        self, store, project_id: str, raw_url: str, fallback_user_id: int
    ):
        started = utcnow()
        project_id = (project_id or "").strip()
        if project_id == "":
            raise TrackerError("projectId is required")
        project, ok = await store_found(store, "project", project_id)
        if not ok or project is None:
            raise TrackerError(f"项目 {project_id} 不存在")
        ref = parse_tapd_story_url(raw_url)
        try:
            client, _ = await self.tracker_client_for_project("tapd", project_id)
        except Exception as exc:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="pull",
                    source="tapd",
                    action="import_story",
                    status="failed",
                    message=actionable_auth_error("TAPD", exc),
                    project_id=project_id,
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            raise
        try:
            raw = await call_tapd_record_get(client, ref.kind, ref.workspace_id, ref.story_id)
        except Exception as exc:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="pull",
                    source="tapd",
                    action="import_story",
                    status="failed",
                    message=actionable_auth_error("TAPD", exc),
                    project_id=project_id,
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            raise
        st = pick_tapd_record(raw, ref.kind, ref.story_id)
        issue = await self.upsert_tapd_by_kind(
            store, ref.kind, project_id, ref.workspace_id, st, fallback_user_id, True
        )
        label = tapd_record_label(ref.kind)
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="pull",
                source="tapd",
                action="import_story",
                status="success",
                count=1,
                message=f"导入 TAPD {label} {st.id}: {st.name}",
                project_id=project_id,
                started_at=started,
                finished_at=utcnow(),
            )
        )
        return issue

    async def resync_tapd_issue(self, store, issue):
        started = utcnow()
        if (issue.project_id or "").strip() == "":
            raise TrackerError("projectId is required")
        ref = issue.external_ref
        if issue.source != "tapd" or ref is None or (ref.external_id or "").strip() == "":
            raise TrackerError("仅 TAPD 来源的需求支持重新同步")
        kind = tapd_external_type(issue)
        workspace_id = tapd_workspace_from_url(ref.external_url or "")
        if workspace_id == "":
            project, ok = await store_found(store, "project", issue.project_id)
            if ok and project is not None:
                workspace_id = (project.tapd_workspace_id or "").strip()
        if workspace_id == "":
            raise TrackerError("无法确定 TAPD 项目 ID，请先在项目设置中配置 TAPD 工作空间")
        try:
            client, _ = await self.tracker_client_for_project("tapd", issue.project_id)
        except Exception as exc:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="pull",
                    source="tapd",
                    action="resync",
                    status="failed",
                    message=actionable_auth_error("TAPD", exc),
                    project_id=issue.project_id,
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            raise
        try:
            raw = await call_tapd_record_get(
                client, kind, workspace_id, ref.external_id
            )
        except Exception as exc:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="pull",
                    source="tapd",
                    action="resync",
                    status="failed",
                    message=actionable_auth_error("TAPD", exc),
                    project_id=issue.project_id,
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            raise
        st = pick_tapd_record(raw, kind, ref.external_id)
        updated = await self.upsert_tapd_by_kind(
            store, kind, issue.project_id, workspace_id, st, 0, False
        )
        label = tapd_record_label(kind)
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="pull",
                source="tapd",
                action="resync",
                status="success",
                count=1,
                message=f"重新同步 TAPD {label} {st.id}: {st.name}",
                project_id=issue.project_id,
                started_at=started,
                finished_at=utcnow(),
            )
        )
        return updated

    async def upsert_tapd_by_kind(
        self,
        store,
        kind: str,
        project_id: str,
        workspace_id: str,
        st: TapdStory,
        fallback_user_id: int,
        gate_clarification: bool,
    ):
        if kind == "task":
            return await self.upsert_tapd_task(
                store, project_id, workspace_id, st, fallback_user_id, gate_clarification
            )
        if kind == "bug":
            return await self.upsert_tapd_bug(
                store, project_id, workspace_id, st, fallback_user_id, gate_clarification
            )
        return await self.upsert_tapd_story(
            store, project_id, workspace_id, st, fallback_user_id, gate_clarification
        )

    async def upsert_tapd_story(
        self,
        store,
        project_id: str,
        workspace_id: str,
        st: TapdStory,
        fallback_user_id: int,
        gate_clarification: bool,
    ):
        return await self.upsert_tapd_record(
            store,
            project_id,
            workspace_id,
            st,
            "requirement",
            fallback_user_id,
            gate_clarification,
        )

    async def upsert_tapd_bug(
        self,
        store,
        project_id: str,
        workspace_id: str,
        bg: TapdStory,
        fallback_user_id: int,
        gate_clarification: bool,
    ):
        return await self.upsert_tapd_record(
            store,
            project_id,
            workspace_id,
            bg,
            "bug",
            fallback_user_id,
            gate_clarification,
        )

    async def upsert_tapd_task(
        self,
        store,
        project_id: str,
        workspace_id: str,
        task: TapdStory,
        fallback_user_id: int,
        gate_clarification: bool,
    ):
        return await self.upsert_tapd_record(
            store,
            project_id,
            workspace_id,
            task,
            "task",
            fallback_user_id,
            gate_clarification,
        )

    async def upsert_tapd_record(
        self,
        store,
        project_id: str,
        workspace_id: str,
        st: TapdStory,
        kind: str,
        fallback_user_id: int,
        gate_clarification: bool,
    ):
        st.id = (st.id or "").strip()
        if st.id == "":
            raise TrackerError("TAPD 需求缺少 ID")
        external_type = "story"
        issue_kind = kind
        if kind in ("bug", "task"):
            external_type = kind
        if kind == "task":
            issue_kind = "requirement"
        assignee = st.owner
        if kind == "bug":
            assignee = st.current_owner
        status = tapd_status_to_status(st.status)
        priority = tapd_priority(st.priority)
        if kind == "bug":
            status = tapd_bug_status_to_status(st.status)
        elif kind == "task":
            status = tapd_task_status_to_status(st.status)
            priority = tapd_task_priority(st.priority_label)
        existing, found = await find_tapd_record(
            store, st.id, external_type, workspace_id
        )
        issue_id = f"tapd-{st.id}"
        if external_type == "task":
            issue_id = "tapd-task-" + st.id
        if found and existing is not None:
            issue_id = existing.id
        else:
            occupied, _ = await store_found(store, "issue", issue_id)
            if occupied:
                issue_id = f"tapd-{workspace_id}-{external_type}-{st.id}"
                occupied, _ = await store_found(store, "issue", issue_id)
                if occupied:
                    raise TrackerError(f"TAPD 工作项 {st.id} 的本地 ID 已被占用")
        if workspace_id == "" and found and existing is not None and existing.external_ref is not None:
            workspace_id = tapd_workspace_from_url(existing.external_ref.external_url or "")
        issue = domain_models.Issue(
            id=issue_id,
            project_id=project_id,
            title=st.name,
            description=st.description,
            priority=priority,
            status=status,
            close_source=close_source_for_status(status),
            kind=issue_kind,
            source="tapd",
            external_ref=domain_models.ExternalRef(
                source="tapd",
                external_id=st.id,
                external_url=tapd_work_item_url(workspace_id, external_type, st.id),
                external_state=st.status,
                external_type=external_type,
                synced_at=utcnow(),
                imported=gate_clarification,
            ),
        )
        if found and existing is not None:
            apply_existing_issue(issue, existing)
            if issue.assignee_user_id == 0:
                issue.assignee_user_id = await self.resolve_tapd_assignee(
                    store, project_id, assignee, fallback_user_id
                )
        else:
            issue.created_at = parse_time(st.created)
            issue.assignee_user_id = await self.resolve_tapd_assignee(
                store, project_id, assignee, fallback_user_id
            )
        issue.updated_at = utcnow()
        await store_call(store, "put_synced_issue", issue)
        stored, ok = await store_found(store, "issue", issue.id)
        if ok and stored is not None:
            return stored
        return issue

    def tapd_user_directory(self, store):
        if _has_user_directory(store):
            return store
        if _has_user_directory(self.project_auth):
            return self.project_auth
        return None

    async def resolve_tapd_assignee(
        self, store, project_id: str, owner: str, fallback_user_id: int
    ) -> int:
        user = await match_user_by_tapd_owner(self.tapd_user_directory(store), owner)
        if user is not None:
            return user.id
        if fallback_user_id > 0:
            return fallback_user_id
        project, ok = await store_found(store, "project", project_id)
        if ok and project is not None:
            return project.owner_id
        return 0

    async def create_tapd_story(self, store, issue):
        issue = copy.deepcopy(issue)
        started = utcnow()
        workspace_id = ""
        iteration_id = ""
        if issue.project_id != "":
            project, ok = await store_found(store, "project", issue.project_id)
            if ok and project is not None:
                workspace_id = (project.tapd_workspace_id or "").strip()
                iteration_id = (project.tapd_iteration_id or "").strip()
        if workspace_id == "" or iteration_id == "":
            raise TrackerError(
                f"project {go_quote(issue.project_id)} needs "
                "tapdWorkspaceId and tapdIterationId configured"
            )
        client, _ = await self.tracker_client_for_project("tapd", issue.project_id)
        args = {
            "tool_name": "stories_create",
            "tool_args": {
                "workspace_id": workspace_id,
                "name": issue.title,
                "description": issue.description,
                "iteration_id": iteration_id,
            },
        }
        try:
            raw = await client.call_tool("proxy_execute_tool", args)
        except Exception as exc:
            self.add_log(
                domain_models.SyncLog(
                    id=_sync_log_id(started),
                    direction="push",
                    source="tapd",
                    action="create_story",
                    status="failed",
                    message=actionable_auth_error("TAPD", exc),
                    project_id=issue.project_id,
                    started_at=started,
                    finished_at=utcnow(),
                )
            )
            raise
        st, err = decode_created_record(raw, decode_tapd_story, "tapdStory")
        if err is not None:
            st = extract_tapd_story(raw)
            if st.id == "":
                raise TrackerError(f"decode created story: {err}") from err
        if issue.kind == "":
            issue.kind = "requirement"
        issue.source = "tapd"
        issue.external_ref = domain_models.ExternalRef(
            source="tapd",
            external_id=st.id,
            external_url=tapd_work_item_url(workspace_id, "story", st.id),
            external_state=st.status,
            external_type="story",
            synced_at=utcnow(),
            imported=True,
        )
        previous_id = issue.id
        if st.id != "":
            issue.id = f"tapd-{st.id}"
        await save_created_tracker_issue(store, issue, previous_id, "tapd-")
        self.add_log(
            domain_models.SyncLog(
                id=_sync_log_id(started),
                direction="push",
                source="tapd",
                action="create_story",
                status="success",
                count=1,
                message=f"创建 TAPD 需求 {st.id}: {st.name}",
                project_id=issue.project_id,
                started_at=started,
                finished_at=utcnow(),
            )
        )
        return issue

    def auth_error(self, source: str, origin: str, err) -> str:
        message = actionable_auth_error(source, err)
        if origin != "" and "401" in message:
            return message + f"（当前鉴权：{origin}）"
        return message

    def enrich_delivery_mr_states(self, items) -> None:
        tracker_delivery.enrich_delivery_mr_states(items)


# --- Gongfeng issue models / decode ---


@dataclass
class _Party:
    username: str = ""
    name: str = ""


@dataclass
class _Label:
    name: str = ""


@dataclass
class GongfengIssue:
    id: int = 0
    iid: int = 0
    title: str = ""
    description: str = ""
    state: str = ""
    priority: int | None = None
    author: _Party | None = None
    assignee: _Party | None = None
    labels: list[_Label] | None = None
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if self.author is None:
            self.author = _Party()
        if self.labels is None:
            self.labels = []


def _json_kind(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "null"


def _decode_party(value) -> _Party:
    if value is None:
        return _Party()
    if not isinstance(value, dict):
        raise DecodeError(
            f"json: cannot unmarshal {_json_kind(value)} into Go value of type struct"
        )
    present, raw = lookup_json_key(value, "username", "Username")
    username = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "name", "Name")
    name = decode_go_str(raw) if present else ""
    return _Party(username=username, name=name)


def _decode_label(value) -> _Label:
    if value is None:
        return _Label()
    if not isinstance(value, dict):
        raise DecodeError(
            f"json: cannot unmarshal {_json_kind(value)} into Go value of type struct"
        )
    present, raw = lookup_json_key(value, "name", "Name")
    return _Label(name=decode_go_str(raw) if present else "")


def decode_gongfeng_issue(value) -> GongfengIssue:
    if value is None:
        return GongfengIssue()
    if not isinstance(value, dict):
        raise DecodeError(
            f"json: cannot unmarshal {_json_kind(value)} into Go value of type tracker.gongfengIssue"
        )

    def field_str(tag: str, field: str) -> str:
        present, raw = lookup_json_key(value, tag, field)
        if not present:
            return ""
        if raw is not None and not isinstance(raw, str):
            raise DecodeError(
                f"json: cannot unmarshal {_json_kind(raw)} into Go struct field "
                f"gongfengIssue.{tag} of type string"
            )
        return raw or ""

    def field_int(tag: str, field: str) -> int:
        present, raw = lookup_json_key(value, tag, field)
        if not present:
            return 0
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int)):
            raise DecodeError(
                f"json: cannot unmarshal {_json_kind(raw)} into Go struct field "
                f"gongfengIssue.{tag} of type int"
            )
        return raw or 0

    present, raw_priority = lookup_json_key(value, "priority", "Priority")
    priority: int | None = None
    if present and raw_priority is not None:
        if isinstance(raw_priority, bool) or not isinstance(raw_priority, int):
            raise DecodeError(
                f"json: cannot unmarshal {_json_kind(raw_priority)} into Go struct field "
                "gongfengIssue.priority of type int"
            )
        priority = raw_priority
    present, raw_author = lookup_json_key(value, "author", "Author")
    author = _decode_party(raw_author if present else None)
    present, raw_assignee = lookup_json_key(value, "assignee", "Assignee")
    assignee = None
    if present and raw_assignee is not None:
        assignee = _decode_party(raw_assignee)
    present, raw_labels = lookup_json_key(value, "labels", "Labels")
    labels: list[_Label] = []
    if present and raw_labels is not None:
        if not isinstance(raw_labels, list):
            raise DecodeError(
                f"json: cannot unmarshal {_json_kind(raw_labels)} into Go struct field "
                "gongfengIssue.labels of type []struct"
            )
        labels = [_decode_label(item) for item in raw_labels]
    return GongfengIssue(
        id=field_int("id", "ID"),
        iid=field_int("iid", "IID"),
        title=field_str("title", "Title"),
        description=field_str("description", "Description"),
        state=field_str("state", "State"),
        priority=priority,
        author=author,
        assignee=assignee,
        labels=labels,
        created_at=field_str("created_at", "CreatedAt"),
        updated_at=field_str("updated_at", "UpdatedAt"),
    )


def decode_gongfeng_issue_list(value) -> list[GongfengIssue]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError(
            f"json: cannot unmarshal {_json_kind(value)} into Go value of type []tracker.gongfengIssue"
        )
    return [decode_gongfeng_issue(item) for item in value]


def parse_gongfeng_issues(raw: str) -> list[GongfengIssue]:
    try:
        doc = strict_json_loads(raw)
    except (ValueError, TypeError):
        raise TrackerError("could not parse Gongfeng issues response") from None
    direct_error: Exception | None = None
    if doc is None or isinstance(doc, list):
        try:
            return decode_gongfeng_issue_list(doc)
        except ValueError as exc:
            direct_error = exc
    else:
        direct_error = ValueError("direct decode failed")
    if isinstance(doc, dict):
        present_data, raw_data = lookup_json_key(doc, "data", "Data")
        present_issues, raw_issues = lookup_json_key(doc, "issues", "Issues")
        try:
            data = (
                decode_gongfeng_issue_list(raw_data)
                if present_data and raw_data is not None
                else None
            )
            issues = (
                decode_gongfeng_issue_list(raw_issues)
                if present_issues and raw_issues is not None
                else None
            )
        except ValueError as exc:
            raise TrackerError("could not parse Gongfeng issues response") from exc
        if data is not None:
            return data
        if issues is not None:
            return issues
    if direct_error is not None:
        raise TrackerError("could not parse Gongfeng issues response") from direct_error
    raise TrackerError("could not parse Gongfeng issues response")


def gongfeng_synced_issue(repo, gi: GongfengIssue, existing, found: bool):
    issue_id = f"gf-{repo.id}-{gi.iid}"
    if found and existing is not None:
        issue_id = existing.id
    status = gongfeng_state_to_status(gi.state)
    now = utcnow()
    issue = domain_models.Issue(
        id=issue_id,
        project_id=repo.project_id,
        repository_id=repo.id,
        kind="issue",
        title=gi.title,
        description=gi.description,
        priority=gongfeng_priority(gi.priority),
        status=status,
        close_source=close_source_for_status(status),
        source="gongfeng",
        external_ref=domain_models.ExternalRef(
            source="gongfeng",
            external_id=str(gi.id),
            external_iid=gi.iid,
            external_url=_gongfeng_issue_url(repo, gi.iid),
            external_state=gi.state,
            external_type="issue",
            synced_at=now,
        ),
    )
    if found and existing is not None:
        apply_existing_issue(issue, existing)
    else:
        issue.number = gi.iid
        issue.created_at = parse_time(gi.created_at)
    issue.updated_at = utcnow()
    return issue


def _gongfeng_issue_url(repo, iid: int) -> str:
    web = repo.web_url or ""
    web = web.removesuffix("/")
    return web + f"/issues/{iid}"


async def save_created_tracker_issue(store, issue, previous_id: str, tracker_prefix: str):
    if (
        previous_id == ""
        or previous_id == issue.id
        or previous_id.startswith(tracker_prefix)
    ):
        await store_call(store, "put_issue", issue)
        return
    await store_call(store, "put_issue_with_copied_images", issue, previous_id)
    try:
        await store_call(store, "delete_issue", previous_id)
    except Exception:
        pass


# --- TAPD models / parsing ---


@dataclass
class TapdStory:
    id: str = ""
    name: str = ""
    description: str = ""
    status: str = ""
    priority: str = ""
    priority_label: str = ""
    story_id: str = ""
    owner: str = ""
    iteration_id: str = ""
    created: str = ""
    modified: str = ""
    current_owner: str = ""
    severity: str = ""


@dataclass
class TapdPool:
    project_id: str = ""
    workspace_id: str = ""
    iteration_id: str = ""


_TAPD_STORY_FIELDS = (
    ("id", "ID", "id"),
    ("name", "Name", "name"),
    ("description", "Description", "description"),
    ("status", "Status", "status"),
    ("priority", "Priority", "priority"),
    ("priority_label", "PriorityLabel", "priority_label"),
    ("story_id", "StoryID", "story_id"),
    ("owner", "Owner", "owner"),
    ("iteration_id", "IterationID", "iteration_id"),
    ("created", "Created", "created"),
    ("modified", "Modified", "modified"),
    ("current_owner", "CurrentOwner", "current_owner"),
    ("severity", "Severity", "severity"),
)


def decode_tapd_story(value) -> TapdStory:
    if value is None:
        return TapdStory()
    if not isinstance(value, dict):
        raise DecodeError(
            f"json: cannot unmarshal {_json_kind(value)} into Go value of type tracker.tapdStory"
        )
    values: dict[str, str] = {}
    for tag, field, attr in _TAPD_STORY_FIELDS:
        present, raw = lookup_json_key(value, tag, field)
        if not present or raw is None:
            values[attr] = ""
            continue
        if not isinstance(raw, str):
            raise DecodeError(
                f"json: cannot unmarshal {_json_kind(raw)} into Go struct field "
                f"tapdStory.{tag} of type string"
            )
        values[attr] = raw
    return TapdStory(**values)


def decode_tapd_story_list(value) -> list[TapdStory]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError(
            f"json: cannot unmarshal {_json_kind(value)} into Go value of type []tracker.tapdStory"
        )
    return [decode_tapd_story(item) for item in value]


def _fmt_sprint(value) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float, str)):
        return str(value)
    if isinstance(value, list):
        return "[" + " ".join(_fmt_sprint(item) for item in value) + "]"
    if isinstance(value, dict):
        items = " ".join(f"{key}:{_fmt_sprint(val)}" for key, val in value.items())
        return f"map[{items}]"
    return str(value)


def collect_tapd_stories(value) -> list[TapdStory]:
    out: list[TapdStory] = []

    def walk(current) -> None:
        if isinstance(current, list):
            for child in current:
                walk(child)
            return
        if not isinstance(current, dict):
            return
        for key in ("Story", "story", "Bug", "bug", "Task", "task"):
            if key in current:
                walk(current[key])
                return
        if (
            "id" in current
            and _fmt_sprint(current.get("id")) != ""
            and (current.get("name") is not None or current.get("title") is not None)
        ):
            try:
                encoded = json.dumps(current, ensure_ascii=False)
                story = decode_tapd_story(strict_json_loads(encoded))
            except (ValueError, TypeError):
                return
            if story.name == "":
                story.name = _fmt_sprint(current.get("title"))
            out.append(story)
            return
        for key in ("data", "items", "stories", "bugs", "tasks", "results"):
            if key in current:
                walk(current[key])

    walk(value)
    return out


def unique_tapd_stories(stories: list[TapdStory]) -> list[TapdStory]:
    seen: set[str] = set()
    out: list[TapdStory] = []
    for story in stories:
        story.id = (story.id or "").strip()
        if story.id == "" or story.id in seen:
            continue
        seen.add(story.id)
        out.append(story)
    return out


def parse_tapd_records(raw: str, kind: str) -> list[TapdStory]:
    trimmed = (raw or "").strip()
    if trimmed == "" or is_tapd_empty_result(trimmed):
        return []
    try:
        value = strict_json_loads(trimmed)
    except (ValueError, TypeError):
        raise TrackerError(compact_tapd_message(trimmed)) from None
    records = unique_tapd_stories(collect_tapd_stories(value))
    return records


def parse_tapd_stories(raw: str) -> list[TapdStory]:
    return parse_tapd_records(raw, "stories")


def parse_tapd_bugs(raw: str) -> list[TapdStory]:
    return parse_tapd_records(raw, "bugs")


def is_tapd_empty_result(raw: str) -> bool:
    return (
        "未找到匹配的需求记录" in raw
        or "未找到匹配" in raw
        or "未查询到符合条件的" in raw
    )


def is_tapd_empty_error(err) -> bool:
    if err is None:
        return False
    return is_tapd_empty_result(str(err))


def compact_tapd_message(raw: str) -> str:
    line = (raw or "").split("\n", 1)[0].strip()
    if line == "":
        return "TAPD 返回了无法解析的内容"
    if len(line) > 120:
        line = line[:120] + "…"
    return "TAPD：" + line


def tapd_pull_message(iteration_id: str, count: int, removed: int) -> str:
    if count == 0 and removed == 0:
        if iteration_id == "":
            return "该迭代下暂无 TAPD 需求/缺陷"
        return f"迭代 {iteration_id} 下暂无 TAPD 需求/缺陷"
    if count == 0 and removed > 0:
        return f"迭代 {iteration_id} 下暂无 TAPD 需求/缺陷，已移除本地 {removed} 条"
    if removed > 0:
        return f"同步 {count} 条 TAPD 需求/缺陷，移除 {removed} 条已不在该迭代中的项"
    return f"同步 {count} 条 TAPD 需求/缺陷"


def tapd_external_id(issue) -> str:
    if (
        issue.external_ref is not None
        and (issue.external_ref.external_id or "").strip() != ""
    ):
        return issue.external_ref.external_id.strip()
    value = (issue.id or "").removeprefix("tapd-")
    index = value.rfind("-")
    if index >= 0:
        value = value[index + 1 :]
    return value


def retain_imported_tapd_issue(issue) -> bool:
    if issue.external_ref is not None and issue.external_ref.imported:
        return True
    return bool(issue.clarification.gated)


async def reconcile_tapd_issues(store, remote_ids: dict[str, bool]) -> int:
    removed = 0
    for issue in await store_call(store, "issues") or []:
        if issue.source != "tapd":
            continue
        if retain_imported_tapd_issue(issue):
            continue
        if remote_ids.get(tapd_external_id(issue)):
            continue
        try:
            await store_call(store, "delete_issue", issue.id)
        except Exception as exc:
            _LOG.warning("remove stale tapd issue %s: %s", issue.id, exc)
            continue
        removed += 1
    return removed


def tapd_read_tool(kind: str) -> tuple[str, str]:
    if kind == "bug":
        return "bugs_get", TAPD_BUG_FIELDS
    if kind == "task":
        return "tasks_get", TAPD_TASK_FIELDS
    return "stories_get", TAPD_STORY_FIELDS


def tapd_record_label(kind: str) -> str:
    if kind == "bug":
        return "缺陷"
    if kind == "task":
        return "任务"
    return "需求"


def pick_tapd_story(stories: list[TapdStory], story_id: str):
    wanted = (story_id or "").strip()
    for st in stories:
        if (st.id or "").strip() == wanted:
            return st, True
    return TapdStory(), False


def pick_tapd_record(raw: str, kind: str, record_id: str) -> TapdStory:
    records = parse_tapd_records(raw, kind + "s")
    st, ok = pick_tapd_story(records, record_id)
    if not ok:
        raise TrackerError(f"未找到 TAPD {tapd_record_label(kind)} {record_id}")
    return st


async def call_tapd_record_get(client, kind: str, workspace_id: str, record_id: str) -> str:
    tool_name, fields = tapd_read_tool(kind)
    return await client.call_tool(
        "proxy_execute_tool",
        {
            "tool_name": tool_name,
            "tool_args": {
                "workspace_id": workspace_id,
                "id": record_id,
                "limit": 1,
                "page": 1,
                "fields": fields,
            },
        },
    )


def first_tapd_owner(raw: str) -> str:
    for part in (raw or "").split(";"):
        part = part.strip()
        if part != "":
            return part
    return ""


def tapd_owner_match_names(raw: str) -> list[str]:
    owner = first_tapd_owner(raw)
    if owner == "":
        return []
    names = [owner]
    index = owner.rfind("(")
    if index >= 0 and owner.endswith(")"):
        nick = owner[:index].strip()
        login = owner[index + 1 : -1].strip()
        if nick != "" and nick != owner:
            names.append(nick)
        if login != "" and login != owner:
            names.append(login)
    return names


async def match_user_by_tapd_owner(directory, owner: str):
    if directory is None:
        return None
    for name in tapd_owner_match_names(owner):
        user, ok = await store_found(directory, "user_by_login_name", name)
        if ok and user is not None:
            return user
        for candidate in await store_call(directory, "users") or []:
            if (candidate.chinese_name or "").strip().casefold() == name.casefold():
                return candidate
    return None


async def scheduled_tapd_issue_ids(
    store, project_id: str, seen: dict[str, bool]
) -> list[str]:
    issue_ids: list[str] = []
    for story_id in seen:
        issue, ok = await find_tapd_issue(store, story_id)
        if ok and issue.project_id == project_id:
            issue_ids.append(issue.id)
    issue_ids.sort()
    return issue_ids


async def find_tapd_issue(store, story_id: str):
    return await find_tapd_record(store, story_id, "", "")


async def find_tapd_record(store, record_id: str, kind: str, workspace_id: str):
    stable_id = "tapd-" + record_id
    if kind == "task":
        stable_id = "tapd-task-" + record_id

    async def matches(issue) -> bool:
        if issue.source != "tapd" or tapd_external_id(issue) != record_id:
            return False
        if kind != "" and tapd_external_type(issue) != kind:
            return False
        if kind == "" and tapd_issue_is_task(issue):
            return False
        stored_workspace = ""
        if issue.external_ref is not None:
            stored_workspace = tapd_workspace_from_url(issue.external_ref.external_url or "")
        if stored_workspace == "":
            project, ok = await store_found(store, "project", issue.project_id)
            if ok and project is not None:
                stored_workspace = (project.tapd_workspace_id or "").strip()
        return workspace_id == "" or stored_workspace == "" or stored_workspace == workspace_id

    issue, ok = await store_found(store, "issue", stable_id)
    if ok and issue is not None and await matches(issue):
        return issue, True
    for candidate in await store_call(store, "issues") or []:
        if await matches(candidate):
            return candidate, True
    return domain_models.Issue(), False


# --- mappings / helpers ---


def gongfeng_state_to_status(state: str) -> str:
    if state == "opened":
        return "todo"
    if state == "closed":
        return "closed"
    return "backlog"


def gongfeng_priority(priority: int | None) -> str:
    if priority is None:
        return "medium"
    if priority in (1, 2):
        return "urgent"
    if priority == 3:
        return "high"
    if priority == 4:
        return "medium"
    return "low"


def tapd_status_to_status(status: str) -> str:
    value = (status or "").strip().lower()
    if value in ("open", "开发中", "开发-中"):
        return "in_progress"
    if value in ("resolved", "已解决"):
        return "in_review"
    if value in ("closed", "已关闭"):
        return "closed"
    if value in ("done", "status_4", "合入", "已合入", "已完成", "完成"):
        return "done"
    if value in ("rejected", "已拒绝"):
        return "cancelled"
    if value in ("planned", "规划中"):
        return "todo"
    return "backlog"


def tapd_task_status_to_status(status: str) -> str:
    value = (status or "").strip().lower()
    if value == "open":
        return "todo"
    if value == "progressing":
        return "in_progress"
    return tapd_status_to_status(status)


def tapd_task_priority(label: str) -> str:
    value = (label or "").strip().lower()
    if value == "high":
        return "high"
    if value == "low":
        return "low"
    return "medium"


def tapd_bug_status_to_status(status: str) -> str:
    value = (status or "").strip().lower()
    if value in ("new", "新建"):
        return "todo"
    if value in ("in_progress", "处理中", "修复中", "开发中"):
        return "in_progress"
    if value in ("reopened", "重新打开"):
        return "in_progress"
    if value in ("resolved", "已解决"):
        return "in_review"
    if value in ("verified", "已验证"):
        return "in_review"
    if value in ("closed", "已关闭"):
        return "closed"
    if value in ("rejected", "已拒绝", "invalid", "无效"):
        return "cancelled"
    if value in ("postponed", "挂起", "推迟"):
        return "backlog"
    return "backlog"


def close_source_for_status(status: str) -> str:
    return "external" if status == "closed" else ""


def tapd_priority(priority: str) -> str:
    value = (priority or "").lower()
    if value in ("high", "紧急"):
        return "urgent"
    if value in ("middle", "中"):
        return "medium"
    if value in ("low", "低"):
        return "low"
    return "medium"


def parse_time(value: str) -> dt.datetime:
    raw = value if isinstance(value, str) else ""
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = dt.datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is not None:
            return parsed.astimezone(dt.UTC).replace(tzinfo=None)
        return parsed
    if raw:
        candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = dt.datetime.fromisoformat(candidate)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.astimezone(dt.UTC).replace(tzinfo=None)
    return utcnow()


def actionable_auth_error(source: str, err) -> str:
    message = str(err)
    if "401" in message or "unauthorized" in message.lower():
        return (
            source
            + "认证已失效（HTTP 401）。同步应使用资产目录里对应 HTTP MCP 的 Headers，"
            "请检查工蜂/TAPD MCP 资产后重试"
        )
    return message


def extract_tapd_story(raw: str) -> TapdStory:
    try:
        doc = strict_json_loads(raw)
    except (ValueError, TypeError):
        return TapdStory()

    def decode_nested() -> tuple[bool, TapdStory]:
        if doc is None:
            return True, TapdStory()
        if not isinstance(doc, dict):
            return False, TapdStory()
        present, data = lookup_json_key(doc, "data", "Data")
        if not present or data is None:
            return True, TapdStory()
        if not isinstance(data, dict):
            return False, TapdStory()
        present_story, story_value = lookup_json_key(data, "Story", "Story")
        if not present_story or story_value is None:
            return True, TapdStory()
        try:
            return True, decode_tapd_story(story_value)
        except ValueError:
            return False, TapdStory()

    ok, story = decode_nested()
    if ok:
        return story
    if doc is None:
        return TapdStory()
    if isinstance(doc, dict):
        present, value = lookup_json_key(doc, "Story", "Story")
        if present and value is not None:
            try:
                return decode_tapd_story(value)
            except ValueError:
                return TapdStory()
    return TapdStory()


def _go_json_char(ch: str) -> str:
    """Quote one character as a JSON string with single quotes."""
    if ch == "'":
        return "'\\''"
    if ch == '"':
        return "'\"'"
    quoted = go_quote(ch)
    return "'" + quoted[1:-1] + "'"


def _go_json_syntax_error(raw: str, exc: Exception) -> str:
    text = raw.lstrip()
    if text == "":
        return "unexpected end of JSON input"
    for literal, first in (("null", "n"), ("true", "t"), ("false", "f")):
        if text[0] == first:
            for i, expected in enumerate(literal):
                if i >= len(text):
                    return "unexpected end of JSON input"
                if text[i] != expected:
                    return (
                        f"invalid character {_go_json_char(text[i])} in literal {literal} "
                        f"(expecting {_go_json_char(expected)})"
                    )
            rest = text[len(literal) :].lstrip()
            if rest != "":
                return f"invalid character {_go_json_char(rest[0])} after top-level value"
            return str(exc)
    if isinstance(exc, json.JSONDecodeError):
        char = raw[exc.pos] if exc.pos < len(raw) else ""
        if exc.msg == "Extra data":
            if not char:
                char = text[0] if text else ""
            if char:
                return (
                    f"invalid character {_go_json_char(char)} after top-level value"
                )
            return "invalid character after top-level value"
        if char:
            if exc.msg.startswith("Expecting property name"):
                return (
                    f"invalid character {_go_json_char(char)} "
                    "looking for beginning of object key string"
                )
            return (
                f"invalid character {_go_json_char(char)} "
                "looking for beginning of value"
            )
        return "unexpected end of JSON input"
    if text:
        return (
            f"invalid character {_go_json_char(text[0])} "
            "looking for beginning of value"
        )
    return "unexpected end of JSON input"


def decode_created_record(raw: str, decoder, type_name: str = "gongfengIssue"):
    """Decode a create-tool payload: single object or array of records."""
    try:
        doc = strict_json_loads(raw)
    except (ValueError, TypeError) as exc:
        return decoder(None), TrackerError(_go_json_syntax_error(raw, exc))
    if doc is None or isinstance(doc, dict):
        try:
            return decoder(doc), None
        except Exception as exc:
            object_error: Exception = exc
    else:
        object_error = TrackerError(
            f"json: cannot unmarshal {_json_kind(doc)} into Go value of type "
            f"tracker.{type_name}"
        )
    if isinstance(doc, list):
        try:
            records = [decoder(item) for item in doc]
        except Exception:
            records = None
        if records is not None and len(records) > 0:
            return records[0], None
    return decoder(None), TrackerError(str(object_error))


# --- Gongfeng issue lookup helpers ---


async def find_gongfeng_issue(store, repo, gi: GongfengIssue):
    matches: list = []
    seen: set[str] = set()

    def add(issue) -> None:
        if issue is None or issue.id == "" or issue.id in seen:
            return
        if not same_gongfeng_repo(issue, repo, gi.iid):
            return
        seen.add(issue.id)
        matches.append(issue)

    if repo.id != "":
        issue, ok = await store_found(store, "issue", f"gf-{repo.id}-{gi.iid}")
        if ok:
            add(issue)
    issue, ok = await store_found(store, "issue", f"gf-{gi.iid}")
    if ok:
        add(issue)
    for candidate in await store_call(store, "issues") or []:
        if candidate.source != "gongfeng":
            continue
        iid = 0
        if candidate.external_ref is not None:
            iid = candidate.external_ref.external_iid
        if iid == 0:
            iid = parse_gongfeng_iid(candidate.id)
        if iid != gi.iid:
            continue
        add(candidate)
    if len(matches) == 0:
        return domain_models.Issue(), False
    return pick_issue_keeper(matches), True


def same_gongfeng_repo(issue, repo, iid: int) -> bool:
    if (repo.id or "").strip() == "":
        return False
    repo_id = (issue.repository_id or "").strip()
    if repo_id != "":
        return repo_id == repo.id
    if issue.external_ref is not None:
        path = gongfeng_project_path_from_url(issue.external_ref.external_url or "")
        if path != "":
            web = repo.web_url or ""
            web = web.removesuffix("/")
            return path.casefold() == (repo.gongfeng_project_id or "").strip().casefold() or (
                path.casefold()
                == gongfeng_project_path_from_url(web + "/issues/0").casefold()
            )
    parsed_repo, parsed_iid = parse_gongfeng_issue_id(issue.id)
    if parsed_iid == iid and parsed_repo != "":
        return parsed_repo == repo.id
    return False


def stable_issue_fields_for_apply(dst, existing) -> None:
    apply_existing_issue(dst, existing)


def apply_existing_issue(dst, existing) -> None:
    dst.status = existing.status
    dst.close_source = existing.close_source
    dst.id = existing.id
    dst.created_at = existing.created_at
    if existing.number > 0:
        dst.number = existing.number
    dst.assignee_type = existing.assignee_type
    dst.assignee_id = existing.assignee_id
    dst.assignee_user_id = existing.assignee_user_id
    dst.workflow_id = existing.workflow_id
    dst.latest_task_id = existing.latest_task_id
    dst.automation_state = existing.automation_state
    dst.delivery_state = existing.delivery_state
    dst.delivery_mrurl = existing.delivery_mrurl
    dst.delivery_mr_state = existing.delivery_mr_state
    dst.delivery_mrs = copy.deepcopy(existing.delivery_mrs)
    dst.delivery_updated_at = existing.delivery_updated_at
    if existing.kind != "":
        dst.kind = existing.kind
    dst.clarification = copy.deepcopy(existing.clarification)
    if existing.external_ref is not None and existing.external_ref.imported:
        if dst.external_ref is None:
            dst.external_ref = copy.copy(existing.external_ref)
        else:
            dst.external_ref.imported = True
    if existing.project_id != "":
        dst.project_id = existing.project_id
    if existing.repository_id != "":
        dst.repository_id = existing.repository_id
    if existing.repository_ids:
        dst.repository_ids = list(existing.repository_ids)
        if dst.repository_id == "":
            dst.repository_id = existing.repository_ids[0]
    if existing.base_branch != "":
        dst.base_branch = existing.base_branch
    dst.repository_branches = (
        dict(existing.repository_branches)
        if existing.repository_branches is not None
        else None
    )
    dst.execution_runner_id = existing.execution_runner_id


async def prune_duplicate_external_issues(store) -> None:
    groups: dict[str, list] = {}
    for issue in await store_call(store, "issues") or []:
        key = external_issue_key(issue)
        if key == "":
            continue
        groups.setdefault(key, []).append(copy.deepcopy(issue))
    for group in groups.values():
        if len(group) < 2:
            continue
        keeper = pick_issue_keeper(group)
        for extra in group:
            if extra.id == keeper.id:
                continue
            keeper = merge_issue_keep(keeper, extra)
            try:
                await store_call(store, "delete_issue", extra.id)
            except Exception:
                pass
        try:
            await store_call(store, "put_synced_issue", keeper)
        except Exception:
            pass


def external_issue_key(issue) -> str:
    if issue.source == "gongfeng":
        iid = 0
        if issue.external_ref is not None:
            iid = issue.external_ref.external_iid
        if iid == 0:
            iid = parse_gongfeng_iid(issue.id)
        if iid == 0:
            return ""
        scope = gongfeng_issue_scope(issue)
        if scope == "":
            return ""
        return f"gongfeng:{scope}:{iid}"
    if issue.source == "tapd":
        ext_id = tapd_external_id(issue)
        if ext_id == "":
            return ""
        workspace_id = ""
        if issue.external_ref is not None:
            workspace_id = tapd_workspace_from_url(issue.external_ref.external_url or "")
        return f"tapd:{workspace_id}:{tapd_external_type(issue)}:{ext_id}"
    return ""


def _time_key(value: dt.datetime | None) -> dt.datetime:
    return value if value is not None else dt.datetime.min


def pick_issue_keeper(issues):
    best = issues[0]
    for issue in issues[1:]:
        if better_issue(issue, best):
            best = issue
    return copy.deepcopy(best)


def better_issue(a, b) -> bool:
    if (a.latest_task_id != "") != (b.latest_task_id != ""):
        return a.latest_task_id != ""
    if (a.workflow_id != "") != (b.workflow_id != ""):
        return a.workflow_id != ""
    if a.created_at != b.created_at:
        return _time_key(a.created_at) < _time_key(b.created_at)
    if len(a.id) != len(b.id):
        return len(a.id) < len(b.id)
    return a.id < b.id


def parse_gongfeng_iid(issue_id: str) -> int:
    _, iid = parse_gongfeng_issue_id(issue_id)
    return iid


def parse_gongfeng_issue_id(issue_id: str):
    trimmed = (issue_id or "").strip()
    body = trimmed.removeprefix("gf-")
    if body == "" or body == trimmed:
        return "", 0
    if _INT_RE.match(body):
        return "", int(body)
    index = body.rfind("-")
    if index <= 0:
        return "", 0
    suffix = body[index + 1 :]
    if not _INT_RE.match(suffix):
        return "", 0
    number = int(suffix)
    if number <= 0:
        return "", 0
    return body[:index], number


def gongfeng_issue_scope(issue) -> str:
    repo = (issue.repository_id or "").strip()
    if repo != "":
        return repo
    if issue.external_ref is not None:
        path = gongfeng_project_path_from_url(issue.external_ref.external_url or "")
        if path != "":
            return path
    repo, _ = parse_gongfeng_issue_id(issue.id)
    if repo != "":
        return repo
    return ""


def gongfeng_project_path_from_url(raw: str) -> str:
    raw = (raw or "").strip()
    if raw == "":
        return ""
    path = raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        parsed = None
    if parsed is not None and (parsed.path or "").strip() != "":
        path = parsed.path
    parts = [part for part in path.split("/") if part != ""]
    for index, part in enumerate(parts):
        if part != "issues":
            continue
        prefix = parts[:index]
        if prefix and prefix[-1] == "-":
            prefix = prefix[:-1]
        if len(prefix) >= 2:
            return "/".join(prefix)
    return ""


def merge_issue_keep(keeper, extra):
    keeper = copy.deepcopy(keeper)
    if keeper.latest_task_id == "":
        keeper.latest_task_id = extra.latest_task_id
    if keeper.workflow_id == "":
        keeper.workflow_id = extra.workflow_id
    if keeper.assignee_id == "":
        keeper.assignee_id = extra.assignee_id
        keeper.assignee_type = extra.assignee_type
    if keeper.repository_id == "":
        keeper.repository_id = extra.repository_id
    if clarification_empty(keeper.clarification) and not clarification_empty(
        extra.clarification
    ):
        keeper.clarification = copy.deepcopy(extra.clarification)
    if delivery_fields_present(extra) and (
        not delivery_fields_present(keeper)
        or _time_key(extra.delivery_updated_at)
        > _time_key(keeper.delivery_updated_at)
    ):
        keeper = copy_delivery_fields(keeper, extra)
    return keeper


def delivery_fields_present(issue) -> bool:
    return (issue.delivery_state or "").strip() != ""


def copy_delivery_fields(dst, src):
    dst.delivery_state = src.delivery_state
    dst.delivery_mrurl = src.delivery_mrurl
    dst.delivery_mr_state = src.delivery_mr_state
    dst.delivery_mrs = copy.deepcopy(src.delivery_mrs)
    dst.delivery_updated_at = src.delivery_updated_at
    return dst


def clarification_empty(value) -> bool:
    return (
        value.status == ""
        and (value.summary or "").strip() == ""
        and len(value.history) == 0
    )


def new_service() -> Service:
    return Service()


__all__ = [
    "TAPD_BUG_FIELDS",
    "TAPD_STORY_FIELDS",
    "TAPD_TASK_FIELDS",
    "GongfengIssue",
    "Service",
    "SyncConfigHolder",
    "TapdPool",
    "TapdStory",
    "actionable_auth_error",
    "apply_existing_issue",
    "better_issue",
    "call_tapd_record_get",
    "clarification_empty",
    "close_source_for_status",
    "collect_tapd_stories",
    "compact_tapd_message",
    "copy_delivery_fields",
    "decode_created_record",
    "decode_gongfeng_issue",
    "decode_gongfeng_issue_list",
    "decode_tapd_story",
    "decode_tapd_story_list",
    "delivery_fields_present",
    "external_issue_key",
    "extract_tapd_story",
    "find_gongfeng_issue",
    "find_tapd_issue",
    "find_tapd_record",
    "first_tapd_owner",
    "gongfeng_issue_scope",
    "gongfeng_priority",
    "gongfeng_project_path_from_url",
    "gongfeng_state_to_status",
    "gongfeng_synced_issue",
    "is_tapd_empty_error",
    "is_tapd_empty_result",
    "match_user_by_tapd_owner",
    "merge_issue_keep",
    "new_service",
    "parse_gongfeng_iid",
    "parse_gongfeng_issue_id",
    "parse_gongfeng_issues",
    "parse_tapd_bugs",
    "parse_tapd_records",
    "parse_tapd_stories",
    "parse_time",
    "pick_issue_keeper",
    "pick_tapd_record",
    "pick_tapd_story",
    "prune_duplicate_external_issues",
    "reconcile_tapd_issues",
    "retain_imported_tapd_issue",
    "same_gongfeng_repo",
    "save_created_tracker_issue",
    "scheduled_tapd_issue_ids",
    "tapd_bug_status_to_status",
    "tapd_external_id",
    "tapd_owner_match_names",
    "tapd_priority",
    "tapd_pull_message",
    "tapd_read_tool",
    "tapd_record_label",
    "tapd_status_to_status",
    "tapd_task_priority",
    "tapd_task_status_to_status",
    "tapd_workspace_from_url",
    "unique_tapd_stories",
]