"""Background MR delivery state synchronization."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from hhcortex.domain import constants
from hhcortex.domain import mr as domain_mr
from hhcortex.domain import workflow as domain_workflow

from .merge_mr import (
    gongfeng_mr_merged_at,
    normalize_mr_state,
    parse_gongfeng_mr_records,
    store_call,
    utcnow,
)
from .mr_state_lookup import (
    parse_gongfeng_ref_names,
    parse_gongfeng_source_commit,
)

_LOG = logging.getLogger("hhcortex.tracker")

MR_DELIVERY_SYNC_INTERVAL = dt.timedelta(minutes=5)
MR_DELIVERY_SYNC_INTERVAL_SECONDS = 300
MR_DELIVERY_STALE_AFTER = dt.timedelta(minutes=5)
mrDeliverySyncInterval = MR_DELIVERY_SYNC_INTERVAL
mrDeliveryStaleAfter = MR_DELIVERY_STALE_AFTER


class MRDeliverySyncMixin:
    def start_mr_state_sync(self, store) -> None:
        if store is None:
            return
        existing = getattr(self, "_mr_sync_task", None)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def runner() -> None:
            try:
                await self.sync_mr_delivery_states(store)
                while True:
                    await asyncio.sleep(MR_DELIVERY_SYNC_INTERVAL.total_seconds())
                    await self.sync_mr_delivery_states(store)
            except asyncio.CancelledError:
                return

        self._mr_sync_task = loop.create_task(runner())

    def stop_mr_state_sync(self) -> None:
        task = getattr(self, "_mr_sync_task", None)
        if task is not None:
            task.cancel()
            self._mr_sync_task = None
        self._mr_stop_event = None

    async def sync_mr_delivery_states_once(self, store) -> None:
        if store is None:
            return
        await self.sync_mr_delivery_states(store)

    async def sync_mr_delivery_states(self, store) -> None:
        if store is None:
            return
        if not self.delivery_reconcile_once:
            self.delivery_reconcile_once = True
            for method, label in (
                ("reconcile_merged_mr_deliveries", "mr-delivery reconcile"),
                ("reconcile_completed_deliveries", "delivery reconcile"),
                ("reconcile_unlinked_delivery_mrs", "delivery unlinked-mr reconcile"),
            ):
                try:
                    await store_call(store, method)
                except Exception as exc:
                    _LOG.warning("%s: %s", label, exc)
        try:
            await store_call(store, "reconcile_delivery_mr_states")
        except Exception as exc:
            _LOG.warning("delivery mr-state reconcile: %s", exc)
        try:
            await store_call(store, "discover_mr_delivery_states_from_artifacts")
        except Exception as exc:
            _LOG.warning("mr-delivery discover: %s", exc)
            return
        await self.discover_promote_mrs(store)
        await self.sync_work_commits_on_default_branch(store)
        stale_before = utcnow() - MR_DELIVERY_STALE_AFTER
        try:
            pending = await store_call(store, "mr_delivery_states_needing_refresh", stale_before)
        except Exception as exc:
            _LOG.warning("mr-delivery list: %s", exc)
            return
        pending = list(pending or [])
        if not pending:
            return
        now = utcnow()
        updated = 0
        for row in pending:
            if (row.mr_project or "").startswith("github:"):
                ok, err = await self.refresh_external_delivery(store, row)
                if ok or err is not None:
                    if err is not None:
                        _LOG.warning("GitHub delivery refresh: %s", err)
                    else:
                        updated += 1
                    continue
                try:
                    await self.refresh_github_delivery(store, row.mr_project, row.mriid)
                except Exception as exc:
                    _LOG.warning("GitHub delivery refresh: %s", exc)
                else:
                    updated += 1
                continue
            if (row.mr_project or "").startswith(
                (domain_mr.MRProjectGHE, domain_mr.MRProjectGitLab)
            ):
                ok, err = await self.refresh_external_delivery(store, row)
                if err is not None:
                    _LOG.warning(
                        "mr-delivery refresh %s!%d: %s", row.mr_project, row.mriid, err
                    )
                elif ok:
                    updated += 1
                continue
            try:
                client, _ = await self.gongfeng_client_for_remote_project(row.mr_project)
            except Exception as exc:
                _LOG.warning("mr-delivery auth %s: %s", row.mr_project, exc)
                continue
            cloned = client.clone(5.0) if client is not None else None
            if cloned is not None:
                client = cloned
            state, target, merged_at = await self.lookup_mr_state(
                client, row.mr_project, row.mriid
            )
            if state == "" or state == "unknown":
                continue
            try:
                await store_call(
                    store,
                    "update_mr_delivery_state",
                    row.mr_project,
                    row.mriid,
                    state,
                    target,
                    merged_at,
                    now,
                )
            except Exception as exc:
                _LOG.warning(
                    "mr-delivery update %s!%d: %s", row.mr_project, row.mriid, exc
                )
                continue
            updated += 1
        if updated > 0:
            _LOG.info(
                "mr-delivery sync: refreshed %d/%d MR states", updated, len(pending)
            )

    async def discover_promote_mrs(self, store) -> None:
        if store is None:
            return
        now = utcnow()
        try:
            repositories = await store_call(store, "repositories")
        except Exception:
            repositories = []
        for repo in repositories or []:
            project = (repo.gongfeng_project_id or "").strip()
            if project.startswith("github:"):
                continue
            default_branch = (repo.default_branch or "").strip()
            integrate = domain_workflow.normalize_integrate_branch(repo.integrate_branch)
            if (
                project == ""
                or default_branch == ""
                or integrate == ""
                or domain_mr.same_git_branch(integrate, default_branch)
            ):
                continue
            try:
                client, _ = await self.tracker_client_for_project(
                    "gongfeng", repo.project_id
                )
            except Exception as exc:
                _LOG.warning("mr-delivery auth %s: %s", repo.project_id, exc)
                continue
            if client is not None:
                cloned = client.clone(15.0)
                if cloned is not None:
                    client = cloned
            for state in ("opened", "merged"):
                try:
                    raw = await client.call_tool(
                        "search_merge_request",
                        {
                            "project_id": project,
                            "source_branch": integrate,
                            "target_branch": default_branch,
                            "state": state,
                            "per_page": 8,
                            "order_by": "updated_at",
                            "sort": "desc",
                        },
                    )
                except Exception as exc:
                    _LOG.warning(
                        "mr-delivery discover promote %s %s: %s", project, state, exc
                    )
                    continue
                for mr in parse_gongfeng_mr_records(raw):
                    if mr.iid <= 0:
                        continue
                    url = domain_mr.gongfeng_mr_url(project, mr.iid)
                    try:
                        await store_call(
                            store,
                            "ensure_mr_delivery_state",
                            project,
                            mr.iid,
                            url,
                            domain_mr.BaselinePromoteIssueID
                            if hasattr(domain_mr, "BaselinePromoteIssueID")
                            else constants.BaselinePromoteIssueID,
                        )
                    except Exception as exc:
                        _LOG.warning(
                            "mr-delivery ensure promote %s!%d: %s",
                            project,
                            mr.iid,
                            exc,
                        )
                        continue
                    normalized = normalize_mr_state(mr.state)
                    if normalized == "":
                        normalized = state
                    target = (mr.target_branch or "").strip()
                    if target == "":
                        target = default_branch
                    mr.state = normalized
                    try:
                        await store_call(
                            store,
                            "update_mr_delivery_state",
                            project,
                            mr.iid,
                            normalized,
                            target,
                            gongfeng_mr_merged_at(mr),
                            now,
                        )
                    except Exception as exc:
                        _LOG.warning(
                            "mr-delivery update promote %s!%d: %s",
                            project,
                            mr.iid,
                            exc,
                        )

    async def sync_work_commits_on_default_branch(self, store) -> None:
        if store is None:
            return
        try:
            repositories = await store_call(store, "repositories")
        except Exception:
            repositories = []
        for repo in repositories or []:
            project = (repo.gongfeng_project_id or "").strip()
            if project.startswith("github:"):
                continue
            default_branch = (repo.default_branch or "").strip()
            if project == "" or default_branch == "":
                continue
            try:
                rows = await store_call(store, "merged_work_mrs", project)
            except Exception as exc:
                _LOG.warning("mr-delivery work commits %s: %s", project, exc)
                continue
            try:
                client, _ = await self.tracker_client_for_project(
                    "gongfeng", repo.project_id
                )
            except Exception as exc:
                _LOG.warning(
                    "mr-delivery work commits auth %s: %s", repo.project_id, exc
                )
                continue
            if client is not None:
                cloned = client.clone(15.0)
                if cloned is not None:
                    client = cloned
            for row in rows or []:
                if row.mriid <= 0 or domain_mr.is_baseline_promote_issue_id(row.issue_id):
                    continue
                if domain_mr.is_mainline_branch(row.target_branch, default_branch):
                    continue
                cache_key = f"{project}#{row.mriid}"
                if cache_key in self.landed_on_default:
                    continue
                on_default, ok = await work_commit_on_branch(
                    client, project, row.mriid, default_branch
                )
                if not ok:
                    continue
                try:
                    await store_call(
                        store,
                        "apply_default_branch_landing",
                        row.issue_id,
                        row.mrurl,
                        on_default,
                    )
                except Exception as exc:
                    _LOG.warning(
                        "mr-delivery landing %s!%d: %s", project, row.mriid, exc
                    )
                    continue
                if on_default:
                    self.landed_on_default.add(cache_key)


async def work_commit_on_branch(client, project: str, iid: int, branch: str):
    if client is None or iid <= 0 or (branch or "").strip() == "":
        return False, False
    try:
        raw = await client.call_tool(
            "search_merge_request",
            {
                "project_id": project,
                "iid": iid,
                "per_page": 1,
            },
        )
    except Exception as exc:
        _LOG.warning("mr-delivery source commit %s!%d: %s", project, iid, exc)
        return False, False
    sha = parse_gongfeng_source_commit(raw, iid)
    if sha == "":
        return False, False
    page_size = 100
    for page in range(1, 21):
        try:
            refs_raw = await client.call_tool(
                "get_commit_refs",
                {
                    "project_id": project,
                    "commit_sha": sha,
                    "type": "branch",
                    "page": page,
                    "per_page": page_size,
                },
            )
        except Exception as exc:
            _LOG.warning("mr-delivery commit refs %s %s: %s", project, sha, exc)
            return False, False
        names, parsed = parse_gongfeng_ref_names(refs_raw)
        if not parsed:
            return False, False
        if domain_mr.branch_listed(names or [], branch):
            return True, True
        if len(names or []) < page_size:
            return False, True
    return False, False


__all__ = [
    "MR_DELIVERY_STALE_AFTER",
    "MR_DELIVERY_SYNC_INTERVAL",
    "MR_DELIVERY_SYNC_INTERVAL_SECONDS",
    "MRDeliverySyncMixin",
    "mrDeliveryStaleAfter",
    "mrDeliverySyncInterval",
    "work_commit_on_branch",
]