"""Delivery analytics helpers."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hhcortex.domain import models
from hhcortex.domain.issue import issue_requirement_tapd_id
from hhcortex.domain.mr import (
    issue_delivery_mr_list,
    parse_gongfeng_mrs,
    resolve_run_delivery_mrs,
)
from hhcortex.domain.run import run_is_workspace

from ._rows import row_str
from .analytics_common import (
    after,
    analytics_is_requirement_issue,
    analytics_issue_matches_source,
    analytics_run_duration,
    analytics_run_execution_duration,
    analytics_run_in_window,
    analytics_run_matches_user,
    analytics_run_user_id,
    analytics_waits_for_approval,
    analytics_workflow_category,
    is_zero,
    ms_between,
    run_reworks,
    usage_cost_known,
    utc_naive,
)
from .delivery import MRRef, requirement_phase_measurements
from .requirement import build_requirement_snapshot
from .runs import run_ended_at


@dataclass
class DeliveryAcc:
    item: models.AnalyticsDelivery = field(
        default_factory=lambda: models.AnalyticsDelivery(mr_state="none")
    )
    latest: Any = None
    latest_run: models.Run = field(default_factory=models.Run)
    mr_at: Any = None
    display_rank: int = 0
    mrs: list[MRRef] = field(default_factory=list)
    exec_duration: int = 0
    run_count: int = 0
    failed_runs: int = 0
    reworks: int = 0
    first_run_at: Any = None
    last_run_at: Any = None
    cost_known: bool = True
    runs: list[models.Run] = field(default_factory=list)
    clarification_duration: int = 0
    development_duration: int = 0
    test_duration: int = 0
    clarification_start: Any = None
    clarification_source: str = ""
    development_start: Any = None
    development_source: str = ""
    development_run_id: str = ""
    phase_samples: models.AnalyticsPhaseSamples = field(
        default_factory=models.AnalyticsPhaseSamples
    )
    phase_evidence: list[models.AnalyticsPhaseEvidence] = field(
        default_factory=list
    )
    unclassified_phase_nodes: int = 0

    def add_mr(
        self,
        project: str,
        iid: int,
        url: str,
        at: Any,
        source_rank: int,
    ) -> None:
        for ref in self.mrs:
            if ref.project == project and ref.iid == iid:
                if url != "" and ref.url == "":
                    ref.url = url
                if after(at, ref.created_at):
                    ref.created_at = utc_naive(at)
                ref.source_rank = max(ref.source_rank, source_rank)
                return
        self.mrs.append(
            MRRef(
                project=project,
                iid=iid,
                url=url,
                created_at=utc_naive(at),
                source_rank=source_rank,
            )
        )

    def add_mrs_from_text(self, text_value: str, at: Any, source_rank: int) -> None:
        for i, ref in enumerate(parse_gongfeng_mrs(text_value)):
            self.add_mr(ref.project, ref.iid, ref.url, at, source_rank)
            if i > 0:
                continue
            if self.item.mrurl != "" and source_rank < self.display_rank:
                continue
            if (
                self.item.mrurl != ""
                and source_rank == self.display_rank
                and not after(at, self.mr_at)
            ):
                continue
            self.display_rank = source_rank
            self.mr_at = at
            self.item.mrurl = ref.url
            self.item.mr_project = ref.project
            self.item.mriid = ref.iid
            self.item.mr_state = "unknown"


def delivery_group_key(
    issue_id: str, issue: models.Issue, run: models.Run
) -> str:
    external_id = issue_requirement_tapd_id(issue)
    if external_id != "":
        project_id = (issue.project_id or "").strip()
        if project_id == "":
            project_id = (run.execution_context.project_id or "").strip()
        return f"tapd\x00{project_id}\x00{external_id}"
    return f"issue\x00{issue_id}"


def delivery_run_issue_id(
    filter: models.AnalyticsFilter,
    run: models.Run,
    issues: dict[str, models.Issue],
) -> tuple[str, bool]:
    issue_id = (run.execution_context.issue_id or "").strip()
    if issue_id == "":
        return "", False
    if filter.workflow_id != "" and run.workflow_id != filter.workflow_id:
        return "", False
    if not analytics_run_in_window(run, filter):
        return "", False
    issue = issues.get(issue_id)
    if issue is None:
        issue = models.Issue()
    if filter.user_id != "" and not analytics_run_matches_user(
        run, filter.user_id, issue
    ):
        return "", False
    if filter.issue_source != "" and not analytics_issue_matches_source(
        issue, filter.issue_source
    ):
        return "", False
    if filter.requirements_only and not analytics_is_requirement_issue(issue):
        return "", False
    return issue_id, True


def count_delivery_groups(
    filter: models.AnalyticsFilter,
    runs: list[models.Run],
    issues: dict[str, models.Issue],
) -> int:
    groups: set[str] = set()
    for run in runs:
        issue_id, ok = delivery_run_issue_id(filter, run, issues)
        if not ok:
            continue
        issue = issues.get(issue_id)
        if issue is None:
            issue = models.Issue()
        groups.add(delivery_group_key(issue_id, issue, run))
    return len(groups)


def run_mr_text(run: models.Run) -> str:
    urls = [mr.url for mr in resolve_run_delivery_mrs(run, None)]
    return "\n".join(urls)


def compact_delivery_lanes(
    lanes: list[models.RequirementLane],
) -> list[models.RequirementLane]:
    if not lanes:
        return []
    out: list[models.RequirementLane] = []
    for lane in lanes:
        out.append(dataclasses.replace(lane, stages=[]))
    return out


class DeliveryQueries:
    """Mixin providing delivery analytics repository methods."""

    engine: Any

    async def _delivery_mr_texts_by_run(
        self, runs: list[models.Run]
    ) -> dict[str, str]:
        out: dict[str, str] = {}
        if not runs:
            return out
        for start in range(0, len(runs), 500):
            batch = runs[start : start + 500]
            ids = [run.id for run in batch]
            by_id: dict[str, models.Run] = {
                run.id: dataclasses.replace(run, artifacts=list(run.artifacts))
                for run in batch
            }
            names = ", ".join(f":r{i}" for i in range(len(ids)))
            params: dict[str, Any] = {f"r{i}": value for i, value in enumerate(ids)}
            params["like"] = "%merge_requests/%"
            params["patch"] = "%patch%"
            params["diff"] = "%diff%"
            sql = (
                "SELECT run_id, name, path, node_id, content FROM run_artifacts "
                f"WHERE run_id IN ({names}) AND content LIKE :like "
                "AND name NOT LIKE :patch AND name NOT LIKE :diff "
                "ORDER BY created_at, id"
            )
            try:
                async with self.engine.connect() as conn:
                    rows = list(
                        (await conn.execute(text(sql), params)).mappings().all()
                    )
            except SQLAlchemyError:
                return out
            for row in rows:
                run_id = row_str(row, "run_id")
                run = by_id.get(run_id)
                if run is None:
                    continue
                run.artifacts.append(
                    models.Artifact(
                        name=row_str(row, "name"),
                        path=row_str(row, "path"),
                        node_id=row_str(row, "node_id"),
                        content=row_str(row, "content"),
                    )
                )
            for run_id, run in by_id.items():
                out[run_id] = run_mr_text(run)
        return out

    async def build_deliveries(
        self,
        filter: models.AnalyticsFilter,
        now: Any,
        runs: list[models.Run],
        workflow_defs: dict[str, models.WorkflowDefinition],
        issues: dict[str, models.Issue] | None,
    ) -> list[models.AnalyticsDelivery]:
        if issues is None:
            issues = {}
            for issue in await self.issues.issues():
                issues[issue.id] = issue
        by_issue: dict[str, DeliveryAcc] = {}
        clarification_by_group: dict[str, Any] = {}
        for issue_id, issue in issues.items():
            started = issue.clarification.started_at if issue.clarification else None
            if is_zero(started):
                continue
            key = delivery_group_key(issue_id, issue, models.Run())
            prior = clarification_by_group.get(key)
            if is_zero(prior) or started < prior:
                clarification_by_group[key] = started
        mr_runs = [
            run
            for run in runs
            if delivery_run_issue_id(filter, run, issues)[1]
        ]
        mr_text = await self._delivery_mr_texts_by_run(mr_runs)
        for run in runs:
            issue_id, ok = delivery_run_issue_id(filter, run, issues)
            if not ok:
                continue
            issue = issues.get(issue_id)
            if issue is None:
                issue = models.Issue()
            group_key = delivery_group_key(issue_id, issue, run)
            acc = by_issue.get(group_key)
            if acc is None:
                acc = DeliveryAcc(
                    item=models.AnalyticsDelivery(
                        issue_id=issue_id, mr_state="none"
                    ),
                    cost_known=True,
                )
                started = clarification_by_group.get(group_key)
                if not is_zero(started):
                    acc.clarification_start = started
                    acc.clarification_source = "recorded"
                by_issue[group_key] = acc
            acc.item.tokens += run.usage.total_tokens
            acc.item.cost_usd += run.usage.cost_usd
            acc.cost_known = acc.cost_known and usage_cost_known(run.usage)
            if run_is_workspace(run):
                if is_zero(acc.first_run_at) or (
                    run.created_at is not None
                    and run.created_at < acc.first_run_at
                ):
                    acc.first_run_at = run.created_at
                if after(run.updated_at, acc.last_run_at):
                    acc.last_run_at = run.updated_at
                if acc.latest_run.id == "" or (
                    run_is_workspace(acc.latest_run)
                    and after(run.created_at, acc.latest)
                ):
                    acc.latest = run.created_at
                    acc.latest_run = run
                    acc.item.issue_id = issue_id
                continue
            nested = (run.execution_context.parent_run_id or "").strip() != ""
            if not nested:
                acc.exec_duration += analytics_run_execution_duration(run)
            fallback = workflow_defs.get(run.workflow_id)
            if fallback is None:
                fallback = models.WorkflowDefinition()
            phase = requirement_phase_measurements(run, fallback)
            acc.development_duration += phase.development
            acc.test_duration += phase.test
            acc.phase_samples.development += phase.samples.development
            acc.phase_samples.testing += phase.samples.testing
            acc.phase_samples.inferred += phase.samples.inferred
            for evidence in phase.evidence:
                if evidence.stage != "clarification":
                    acc.phase_evidence.append(evidence)
            if not is_zero(phase.clarification_start) and (
                is_zero(acc.clarification_start)
                or phase.clarification_start < acc.clarification_start
            ):
                acc.clarification_start = phase.clarification_start
                acc.clarification_source = phase.clarification_start_source
            if not is_zero(phase.development_start) and (
                is_zero(acc.development_start)
                or phase.development_start < acc.development_start
            ):
                acc.development_start = phase.development_start
                acc.development_source = phase.development_start_source
                acc.development_run_id = run.id
            acc.unclassified_phase_nodes += phase.unclassified
            acc.reworks += run_reworks(run)
            if not nested:
                acc.run_count += 1
                if run.status == "failed":
                    acc.failed_runs += 1
            if is_zero(acc.first_run_at) or (
                run.created_at is not None and run.created_at < acc.first_run_at
            ):
                acc.first_run_at = run.created_at
            ended = run_ended_at(run, now)
            if after(ended, acc.last_run_at):
                acc.last_run_at = ended
            latest_nested = (
                (acc.latest_run.execution_context.parent_run_id or "").strip() != ""
            )
            newer = is_zero(acc.latest) or after(run.created_at, acc.latest)
            if (
                acc.latest_run.id == ""
                or run_is_workspace(acc.latest_run)
                or (not nested and (latest_nested or newer))
                or (nested and latest_nested and newer)
            ):
                acc.latest = run.created_at
                acc.latest_run = run
                acc.item.issue_id = issue_id
            acc.runs.append(run)
            text_value = mr_text.get(run.id, "")
            if text_value == "":
                text_value = run_mr_text(run)
            acc.add_mrs_from_text(text_value, run.created_at, 40)
        out: list[models.AnalyticsDelivery] = []
        mrs_by_issue: dict[str, list[MRRef]] = {}
        project_cache: dict[str, models.Project | None] = {}
        project_repo = getattr(self, "projects", None) or getattr(
            self.catalog, "projects", None
        )
        for acc in by_issue.values():
            issue_id = acc.item.issue_id
            run = acc.latest_run
            acc.item.run_id = run.id
            acc.item.run_status = run.status
            acc.item.awaiting_approval = analytics_waits_for_approval(run)
            acc.item.paused = run.status == "waiting" and run.pause_requested
            acc.item.sop_succeeded = (
                not run_is_workspace(run) and run.status == "succeeded"
            )
            acc.item.direct_delivery = run_is_workspace(run)
            acc.item.workflow_id = run.workflow_id
            acc.item.workflow_name = run.workflow_snapshot.name
            if run_is_workspace(run):
                acc.item.workflow_name = "对话改代码"
            if acc.item.workflow_name == "":
                wf = workflow_defs.get(run.workflow_id)
                acc.item.workflow_name = wf.name if wf is not None else ""
            if acc.item.workflow_name == "":
                acc.item.workflow_name = run.workflow_id
            duration, _ = analytics_run_duration(run, now)
            if run_is_workspace(run):
                duration = 0
            acc.item.duration_ms = duration
            acc.item.run_count = acc.run_count
            acc.item.failed_runs = acc.failed_runs
            acc.item.reworks = acc.reworks
            acc.item.execution_duration_ms = acc.exec_duration
            if (
                not is_zero(acc.clarification_start)
                and not is_zero(acc.development_start)
                and acc.development_start >= acc.clarification_start
            ):
                acc.clarification_duration = ms_between(
                    acc.clarification_start, acc.development_start
                )
                acc.phase_samples.clarification = 1
                acc.item.clarification_started_at = acc.clarification_start
                acc.item.development_started_at = acc.development_start
                source = "explicit"
                if (
                    acc.clarification_source == "inferred"
                    or acc.development_source == "inferred"
                ):
                    source = "inferred"
                acc.phase_evidence.append(
                    models.AnalyticsPhaseEvidence(
                        run_id=acc.development_run_id,
                        node_id="clarification-to-development",
                        stage="clarification",
                        source=source,
                        duration_ms=acc.clarification_duration,
                        started_at=acc.clarification_start,
                        finished_at=acc.development_start,
                    )
                )
            acc.item.clarification_duration_ms = acc.clarification_duration
            acc.item.development_duration_ms = acc.development_duration
            acc.item.test_duration_ms = acc.test_duration
            acc.item.phase_samples = acc.phase_samples
            acc.item.phase_evidence = acc.phase_evidence
            acc.item.unclassified_phase_nodes = acc.unclassified_phase_nodes
            acc.item.first_run_at = acc.first_run_at
            acc.item.last_run_at = acc.last_run_at
            if not is_zero(acc.first_run_at) and after(
                acc.last_run_at, acc.first_run_at
            ):
                acc.item.cycle_duration_ms = ms_between(
                    acc.first_run_at, acc.last_run_at
                )
            issue = issues.get(issue_id)
            acc.item.user_id = analytics_run_user_id(
                run, issue if issue is not None else models.Issue()
            )
            fallback_wf = workflow_defs.get(run.workflow_id)
            if fallback_wf is None:
                fallback_wf = models.WorkflowDefinition()
            acc.item.category = analytics_workflow_category(
                run.workflow_snapshot, fallback_wf
            )
            acc.item.cost_known = acc.cost_known
            project: models.Project | None = None
            if issue is not None and project_repo is not None:
                project_id = issue.project_id
                if project_id not in project_cache:
                    project_cache[project_id] = await project_repo.project(
                        project_id
                    )
                project = project_cache[project_id]
            snapshot = build_requirement_snapshot(
                issue if issue is not None else models.Issue(),
                project,
                acc.runs,
                [],
                workflow_defs,
                now,
            )
            acc.item.lanes = compact_delivery_lanes(snapshot.lanes)
            if issue is not None:
                acc.item.title = issue.title
                acc.item.project_id = issue.project_id
                acc.item.issue_number = issue.number
                acc.item.source = issue.source
                if acc.item.source == "":
                    acc.item.source = "local"
                if issue.external_ref is not None:
                    acc.item.external_iid = issue.external_ref.external_iid
                    acc.item.issue_url = issue.external_ref.external_url
                acc.item.external_id = issue_requirement_tapd_id(issue)
                for mr in issue_delivery_mr_list(issue):
                    acc.add_mrs_from_text(
                        mr.url, issue.delivery_updated_at, 100
                    )
            else:
                acc.item.title = issue_id
                acc.item.source = "local"
            if acc.item.mrurl == "":
                acc.item.mr_state = "none"
            mrs_by_issue[issue_id] = acc.mrs
            out.append(acc.item)
        out.sort(
            key=lambda item: (item.delivered, item.sop_succeeded, item.run_id),
            reverse=True,
        )
        await self.delivery.apply_mr_delivery_states(
            out, mrs_by_issue, issues
        )
        return out


__all__ = [
    "DeliveryAcc",
    "DeliveryQueries",
    "compact_delivery_lanes",
    "count_delivery_groups",
    "delivery_group_key",
    "delivery_run_issue_id",
    "run_mr_text",
]