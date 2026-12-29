"""Analytics pure helper tests."""

from __future__ import annotations

import datetime as dt

import pytest
from test_repo_analytics_support import utc

from hhcortex.domain import models
from hhcortex.domain.run_timing import RunExecutionInterval
from hhcortex.repo import analytics_accumulators as acc
from hhcortex.repo import analytics_business as biz
from hhcortex.repo import analytics_common as common
from hhcortex.repo import analytics_token_usage as token_usage


def test_analytics_user_entry_reuses_and_defaults_unassigned() -> None:
    values: dict = {}
    first = acc.analytics_user_entry(values, "", "2026-11-13")
    assert first.item.user_id == "unassigned"
    assert first.item.date == "2026-11-13"
    assert first.item.cost_known
    again = acc.analytics_user_entry(values, "unassigned", "2026-11-13")
    assert again is first
    other = acc.analytics_user_entry(values, "unassigned", "2026-11-14")
    assert other is not first
    assert len(values) == 2


def test_analytics_project_entry_reuses_and_defaults_unassigned() -> None:
    values: dict = {}
    first = acc.analytics_project_entry(values, "")
    assert first.item.project_id == "unassigned"
    assert first.item.cost_known
    assert first.issues is not None
    again = acc.analytics_project_entry(values, "unassigned")
    assert again is first
    assert acc.analytics_project_entry(values, "p1") is not first
    assert len(values) == 2


def test_analytics_source_entry_reuses_and_defaults_local() -> None:
    values: dict = {}
    first = acc.analytics_source_entry(values, "")
    assert first.item.key == "local"
    assert first.item.name == "local"
    again = acc.analytics_source_entry(values, "local")
    assert again is first
    assert acc.analytics_source_entry(values, "tapd") is not first
    assert len(values) == 2


def test_accumulate_breakdown_usage_adds_tokens_and_cost_unknown() -> None:
    usage = models.TokenUsage(
        total_tokens=10,
        input_tokens=4,
        output_tokens=6,
        cache_read_tokens=2,
        cache_write_tokens=1,
        cost_usd=0.5,
        cost_status="reported",
    )
    value = acc.AnalyticsAccumulator()
    acc.accumulate_breakdown_usage(value, usage)
    acc.accumulate_breakdown_usage(value, usage)
    assert value.item.tokens == 20
    assert value.item.cost_usd == pytest.approx(1)
    assert value.input_tokens == 8
    assert value.output_tokens == 12
    assert value.cache_read_tokens == 4
    assert value.cache_write_tokens == 2
    assert value.item.cost_unknown_runs == 0

    acc.accumulate_breakdown_usage(value, models.TokenUsage(cost_status="unknown"))
    assert value.item.cost_unknown_runs == 1


@pytest.mark.parametrize(
    ("status", "active", "succeeded", "failed", "cancelled", "active_count"),
    [
        ("succeeded", False, 1, 0, 0, 0),
        ("failed", False, 0, 1, 0, 0),
        ("cancelled", False, 0, 0, 1, 0),
        ("running", True, 0, 0, 0, 1),
        ("waiting", True, 0, 0, 0, 1),
        ("skipped", False, 0, 0, 0, 0),
    ],
)
def test_count_breakdown_status_counts_terminal_states(
    status: str,
    active: bool,
    succeeded: int,
    failed: int,
    cancelled: int,
    active_count: int,
) -> None:
    item = models.AnalyticsBreakdown()
    acc.count_breakdown_status(item, status, active)
    assert item.succeeded == succeeded
    assert item.failed == failed
    assert item.cancelled == cancelled
    assert item.active == active_count


def test_accumulate_breakdown_duration_keeps_samples_in_order() -> None:
    value = acc.AnalyticsAccumulator()
    acc.accumulate_breakdown_duration(value, 100, 40)
    acc.accumulate_breakdown_duration(value, 300, 60)
    assert value.duration == 400
    assert value.exec_duration == 100
    assert value.durations == [100, 300]
    assert value.exec_durations == [40, 60]


def test_accumulate_node_still_counts_failed_nodes() -> None:
    values: dict = {}
    acc.accumulate_node(
        values,
        "n1",
        "节点一",
        models.NodeRun(status="failed", attempt=2, rework_count=1),
        120,
        True,
    )
    value = values["n1"]
    assert value.item.runs == 1
    assert value.item.failed == 1
    assert value.item.failed_nodes == 1
    assert value.retried_nodes == 1
    assert value.rework_nodes == 1
    assert value.node_runs == 1
    assert value.duration == 120
    assert value.item.average_duration_ms == 0


def test_analytics_trend_entry_reuses_bucket_and_sets_date() -> None:
    trends: dict = {}
    first = common.analytics_trend_entry(trends, "2026-11-14")
    assert first is not None
    assert first.date == "2026-11-14"
    first.runs += 1
    again = common.analytics_trend_entry(trends, "2026-11-14")
    assert again is first
    assert again.runs == 1
    other = common.analytics_trend_entry(trends, "2026-11-15")
    assert other is not first
    assert other.date == "2026-11-15"
    assert len(trends) == 2


def test_add_analytics_trend_issue_skips_empty_and_deduplicates() -> None:
    trend_issues: dict[str, set[str]] = {}
    common.add_analytics_trend_issue(trend_issues, "2026-11", "")
    assert len(trend_issues) == 0
    common.add_analytics_trend_issue(trend_issues, "2026-11", "issue-1")
    common.add_analytics_trend_issue(trend_issues, "2026-11", "issue-1")
    common.add_analytics_trend_issue(trend_issues, "2026-11", "issue-2")
    common.add_analytics_trend_issue(trend_issues, "2026-12", "issue-1")
    assert len(trend_issues["2026-11"]) == 2
    assert len(trend_issues["2026-12"]) == 1


@pytest.mark.parametrize(
    ("grain", "bucket"),
    [("month", "2026-11"), ("week", "2026-W46"), ("day", "")],
)
def test_accumulate_conversation_run_uses_grain_bucket(grain: str, bucket: str) -> None:
    summary = models.AnalyticsSummary()
    issues: set[str] = set()
    trends: dict[str, models.AnalyticsTrendPoint] = {}
    trend_issues: dict[str, set[str]] = {}
    users: dict = {}
    projects: dict = {}
    sources: dict = {}
    runs = [
        models.Run(
            id="conv-1",
            created_at=utc(2026, 11, 10, 3),
            usage=models.TokenUsage(total_tokens=100),
        ),
        models.Run(
            id="conv-2",
            created_at=utc(2026, 11, 12, 3),
            usage=models.TokenUsage(total_tokens=50),
        ),
    ]
    for run in runs:
        run.execution_context.issue_id = "issue-1"
        acc.accumulate_conversation_run(
            summary,
            issues,
            trends,
            trend_issues,
            users,
            projects,
            sources,
            run,
            models.Issue(id="issue-1"),
            grain,
        )
    if bucket == "":
        assert len(trends) == 2
        assert trends.get("2026-11-10") is not None
        assert trends.get("2026-11-12") is not None
        assert len(trend_issues) == 2
        assert len(trend_issues["2026-11-10"]) == 1
        assert len(trend_issues["2026-11-12"]) == 1
        return
    point = trends.get(bucket)
    assert len(trends) == 1
    assert point is not None
    assert point.date == bucket
    assert point.conversation_workspaces == 2
    assert point.conversation_tokens == 150
    assert point.tokens == 150
    assert len(trend_issues) == 1
    assert len(trend_issues[bucket]) == 1
    assert "issue-1" in trend_issues[bucket]


def test_union_duration() -> None:
    base = utc(2026, 1, 1)

    def span(start: int, end: int) -> RunExecutionInterval:
        return RunExecutionInterval(
            started_at=base + dt.timedelta(minutes=start),
            finished_at=base + dt.timedelta(minutes=end),
        )

    cases = [
        ("empty", [], dt.timedelta(0)),
        ("single", [span(0, 10)], dt.timedelta(minutes=10)),
        ("disjoint", [span(0, 10), span(20, 25)], dt.timedelta(minutes=15)),
        ("overlapping", [span(0, 10), span(5, 15)], dt.timedelta(minutes=15)),
        ("contained", [span(0, 30), span(5, 10)], dt.timedelta(minutes=30)),
        ("touching", [span(0, 10), span(10, 20)], dt.timedelta(minutes=20)),
        ("unsorted", [span(40, 50), span(0, 10), span(8, 12)], dt.timedelta(minutes=22)),
    ]
    for name, intervals, want in cases:
        assert biz.union_duration(intervals) == want, name


def test_new_business_domain_groups_keeps_order_and_appends_unclassified() -> None:
    groups, order = biz.new_business_domain_groups(
        [
            models.BusinessDomain(id="bd-b", name="支付", active=True),
            models.BusinessDomain(id="bd-a", name="广告", active=False),
        ]
    )
    assert order == ["bd-b", "bd-a", ""]
    assert len(groups) == 3
    want = {
        "bd-b": ("bd-b", "支付", True, True),
        "bd-a": ("bd-a", "广告", False, True),
        "": ("", "未分类", True, True),
    }
    for key, expected in want.items():
        item = groups[key]
        assert item is not None
        assert (item.id, item.name, item.active, item.cost_known) == expected


def test_new_business_domain_groups_without_domains() -> None:
    groups, order = biz.new_business_domain_groups(None)
    assert order == [""]
    assert len(groups) == 1
    assert groups[""].name == "未分类"


def test_add_business_domain_project_usage_sums_and_ands_cost_known() -> None:
    group = models.BusinessDomainUsage(id="bd", cost_known=True)
    biz.add_business_domain_project_usage(
        group,
        models.AnalyticsProjectUsage(
            project_id="p1",
            runs=3,
            success=2,
            failed=1,
            tokens=100,
            cost_usd=1.5,
            cost_cny=10,
            unique_issues=2,
            cost_known=True,
        ),
    )
    biz.add_business_domain_project_usage(
        group,
        models.AnalyticsProjectUsage(
            project_id="p2",
            runs=1,
            success=1,
            tokens=50,
            cost_usd=0.5,
            cost_cny=4,
            unique_issues=1,
            cost_known=False,
        ),
    )
    biz.add_business_domain_project_usage(
        group,
        models.AnalyticsProjectUsage(project_id="p3", cost_known=True),
    )
    assert group.project_count == 3
    assert group.runs == 4
    assert group.success == 3
    assert group.failed == 1
    assert group.tokens == 150
    assert group.cost_usd == pytest.approx(2)
    assert group.cost_cny == pytest.approx(14)
    assert group.unique_issues == 3
    assert not group.cost_known


def test_business_execution_duration() -> None:
    base = utc(2026, 10, 1)

    def at(minutes: int) -> dt.datetime:
        return base + dt.timedelta(minutes=minutes)

    def run(run_id: str, start: int, end: int) -> models.Run:
        return models.Run(
            id=run_id,
            created_at=base,
            updated_at=at(1440),
            status="succeeded",
            nodes={
                "work": models.NodeRun(
                    node_id="work", started_at=at(start), finished_at=at(end)
                )
            },
        )

    parent = run("parent", 0, 1440)
    parent.nodes["work"].child_run_id = "child"
    child = run("child", 10, 300)
    child.execution_context.parent_run_id = parent.id
    child_events = [
        models.RunEvent(node_id="work", type="node.started", timestamp=at(10)),
        models.RunEvent(node_id="work", type="gate.waiting", timestamp=at(12)),
        models.RunEvent(node_id="work", type="node.started", timestamp=at(250)),
        models.RunEvent(node_id="work", type="node.succeeded", timestamp=at(253)),
        models.RunEvent(type="run.succeeded", timestamp=at(300)),
    ]

    def spans(*items: models.Run) -> dict[str, list[models.RunEvent]]:
        out: dict[str, list[models.RunEvent]] = {}
        for item in items:
            node = item.nodes["work"]
            out[item.id] = [
                models.RunEvent(
                    node_id="work", type="node.started", timestamp=node.started_at
                ),
                models.RunEvent(
                    node_id="work", type="node.succeeded", timestamp=node.finished_at
                ),
                models.RunEvent(type="run.succeeded", timestamp=item.updated_at),
            ]
        return out

    cases = [
        (
            "parallel attempts",
            [run("a", 10, 30), run("b", 20, 40)],
            spans(run("a", 10, 30), run("b", 20, 40)),
            30 * 60_000,
            True,
        ),
        ("retries with a wait", [child], {"child": child_events}, 5 * 60_000, True),
        (
            "nested LOOP wait excluded",
            [parent, child],
            {"child": child_events},
            5 * 60_000,
            True,
        ),
        (
            "clip to completion",
            [run("a", 1430, 1450)],
            spans(run("a", 1430, 1450)),
            10 * 60_000,
            True,
        ),
        (
            "observed zero",
            [run("zero", 10, 10)],
            spans(run("zero", 10, 10)),
            0,
            True,
        ),
        ("legacy node rows only", [run("legacy", 10, 1000)], None, 0, False),
        (
            "missing records",
            [models.Run(id="missing", created_at=base)],
            None,
            0,
            False,
        ),
        (
            "partially missing attempts",
            [run("a", 10, 20), models.Run(id="missing", created_at=base)],
            spans(run("a", 10, 20)),
            0,
            False,
        ),
        ("missing child", [parent], None, 0, False),
    ]
    for name, runs, events, want_ms, known in cases:
        item = biz.BusinessIssueTiming(start=base, runs=runs)
        got = biz.business_execution_duration(item, at(1440), events)
        if not known:
            assert got is None, name
        else:
            assert got == want_ms, name


def test_business_completion_to_merge() -> None:
    base = utc(2026, 10, 20)

    def at(hours: int) -> dt.datetime:
        return base + dt.timedelta(hours=hours)

    def make_run(run_id: str, start: int) -> models.Run:
        return models.Run(id=run_id, created_at=at(start), status="succeeded")

    def mr(iid: int) -> models.DeliveryMR:
        return models.DeliveryMR(project="team/repo", iid=iid)

    def event(hours: int) -> list[models.RunEvent]:
        return [models.RunEvent(type="run.succeeded", timestamp=at(hours))]

    cases = [
        (
            "latest completion",
            [make_run("a", 0), make_run("b", 1)],
            {"a": [mr(1)], "b": [mr(1)]},
            {"a": event(2), "b": event(4)},
            models.AnalyticsFilter(),
            None,
            [6],
            0,
            0,
        ),
        (
            "missing success cannot fall back to older round",
            [make_run("a", 0), make_run("b", 1)],
            {"a": [mr(1)], "b": [mr(1)]},
            {"a": event(2)},
            models.AnalyticsFilter(),
            None,
            [],
            1,
            0,
        ),
        (
            "completion order wins over creation order",
            [make_run("a", 0), make_run("b", 1)],
            {"a": [mr(1)], "b": [mr(1)]},
            {"a": event(5), "b": event(4)},
            models.AnalyticsFilter(),
            None,
            [5],
            0,
            0,
        ),
        (
            "later unrelated rerun cannot rewrite cohort",
            [make_run("a", 0), make_run("later", 11)],
            {"a": [mr(1)], "later": [mr(1)]},
            {"a": event(4), "later": event(12)},
            models.AnalyticsFilter(),
            None,
            [6],
            0,
            0,
        ),
        (
            "same Run later retry preserves historical completion",
            [make_run("a", 0)],
            {"a": [mr(1)]},
            {"a": event(4) + event(12)},
            models.AnalyticsFilter(),
            None,
            [6],
            0,
            0,
        ),
        (
            "two MRs have two independent samples",
            [make_run("a", 0)],
            {"a": [mr(1), mr(2)]},
            {"a": event(4)},
            models.AnalyticsFilter(),
            [1, 2],
            [6, 8],
            0,
            0,
        ),
        (
            "another MR still open does not block merged MR",
            [make_run("a", 0)],
            {"a": [mr(1), mr(3)]},
            {"a": event(4)},
            models.AnalyticsFilter(),
            None,
            [6],
            0,
            0,
        ),
        (
            "each MR uses its own merge window",
            [make_run("a", 0)],
            {"a": [mr(1), mr(2)]},
            {"a": event(4)},
            models.AnalyticsFilter(from_=at(10), to=at(11)),
            [1, 2],
            [6],
            0,
            0,
        ),
        (
            "missing association does not discard the other MR",
            [make_run("a", 0)],
            {"a": [mr(1)]},
            {"a": event(4)},
            models.AnalyticsFilter(),
            [1, 2],
            [6],
            1,
            0,
        ),
        (
            "before completion classification is per MR",
            [make_run("a", 0)],
            {"a": [mr(1), mr(2)]},
            {"a": event(11)},
            models.AnalyticsFilter(),
            [1, 2],
            [1],
            0,
            1,
        ),
        (
            "observed zero is valid",
            [make_run("a", 0)],
            {"a": [mr(1)]},
            {"a": event(10)},
            models.AnalyticsFilter(),
            None,
            [0],
            0,
            0,
        ),
        (
            "missing completion is unknown",
            [make_run("a", 0)],
            {"a": [mr(1)]},
            {},
            models.AnalyticsFilter(),
            None,
            [],
            1,
            0,
        ),
        (
            "missing artifact association is unknown",
            [make_run("a", 0)],
            {},
            {"a": event(4)},
            models.AnalyticsFilter(),
            None,
            [],
            1,
            0,
        ),
        (
            "child LOOP cannot complete a requirement",
            [
                models.Run(
                    id="child",
                    created_at=base,
                    execution_context=models.TelemetryContext(parent_run_id="parent"),
                )
            ],
            {"child": [mr(1)]},
            {"child": event(4)},
            models.AnalyticsFilter(),
            None,
            [],
            1,
            0,
        ),
        (
            "outside own merge window has no sample",
            [make_run("a", 0)],
            {"a": [mr(1)]},
            {"a": event(4)},
            models.AnalyticsFilter(from_=at(11), to=at(12)),
            None,
            [],
            0,
            0,
        ),
    ]
    for (
        name,
        runs,
        refs,
        events,
        filt,
        state_ids,
        want_hours,
        want_missing,
        want_before,
    ) in cases:
        ids = state_ids or [1]
        states = {
            ("team/repo", iid): models.MRDeliveryState(
                mr_project="team/repo",
                mriid=iid,
                issue_id="issue",
                state="merged",
                merged_at=at(8 + 2 * iid),
            )
            for iid in ids
        }
        item = biz.BusinessIssueTiming(issue=models.Issue(id="issue"), runs=runs)
        samples = biz.business_completion_to_merge(item, refs, states, events, filt)
        durations: list[int] = []
        missing = before = 0
        for sample in samples:
            if sample.missing:
                missing += 1
            elif sample.before_completion:
                before += 1
            else:
                durations.append(sample.duration // 3_600_000)
        durations.sort()
        assert durations == want_hours, name
        assert missing == want_missing, name
        assert before == want_before, name


def test_analytics_token_usage_unknown_and_external_attribution() -> None:
    cases = [
        (
            "partial",
            {"a": models.NodeRun(model="model-a", usage=models.TokenUsage(total_tokens=30))},
            None,
            {"model-a": 30, "": 70},
        ),
        (
            "conflicting",
            {
                "a": models.NodeRun(
                    model="model-a", usage=models.TokenUsage(total_tokens=120)
                )
            },
            None,
            {"": 100},
        ),
        (
            "external",
            None,
            [
                models.InsightUsage(
                    model="model-a",
                    input_tokens=50,
                    output_tokens=10,
                    cache_read_tokens=40,
                ),
                models.InsightUsage(model="model-b", input_tokens=30, output_tokens=10),
            ],
            {"model-a": 60, "model-b": 40},
        ),
    ]
    for name, nodes, external, want in cases:
        values: dict = {}
        token_usage.accumulate_analytics_token_usage(
            values,
            models.Run(usage=models.TokenUsage(total_tokens=100), nodes=nodes),
            "",
            "2026-11-22",
            external,
        )
        total = 0
        for row in token_usage.finalize_analytics_token_usage(values):
            total += row.tokens
            assert row.user_id == "unassigned", name
            assert row.tokens == want.get(row.model, 0), name
        assert total == 100, name
        assert len(values) == len(want), name