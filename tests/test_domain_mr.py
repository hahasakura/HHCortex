"""Merge request classification, keys and summary tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex.domain import constants, mr
from hhcortex.domain.models import (
    AnalyticsDelivery,
    Artifact,
    DeliveryMR,
    Issue,
    RepositoryContext,
    Run,
    TelemetryEvent,
)


@pytest.fixture(autouse=True)
def _gongfeng_host(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.example.com")


def test_parse_gongfeng_mr():
    project, iid, url, ok = mr.parse_gongfeng_mr(
        "MR URL: https://git.example.com/example/team-project/-/merge_requests/138\nHEAD abc"
    )
    assert ok and project == "example/team-project" and iid == 138
    assert "merge_requests/138" in url
    project, iid, _, ok = mr.parse_gongfeng_mr("https://git.example.com/x/y/merge_requests/1")
    assert ok and project == "x/y" and iid == 1
    assert not mr.parse_gongfeng_mr("no mr here")[3]


def test_parse_gongfeng_mr_accepts_http_and_canonicalizes():
    raw = "创建结果：http://git.example.com/example/dns/dns-service/merge_requests/557"
    project, iid, url, ok = mr.parse_gongfeng_mr(raw)
    want = "https://git.example.com/example/dns/dns-service/-/merge_requests/557"
    assert ok and project == "example/dns/dns-service" and iid == 557 and url == want
    assert mr.same_gongfeng_mr(raw, "https://git.example.com/example/dns/dns-service/-/merge_requests/557")


def test_same_gongfeng_mr_ignores_url_form():
    a = "https://git.example.com/example/team-project/merge_requests/248"
    b = "https://git.example.com/example/team-project/-/merge_requests/248"
    assert mr.same_gongfeng_mr(a, b)
    assert not mr.same_gongfeng_mr(a, "https://git.example.com/example/team-project/merge_requests/183")


def test_parse_gongfeng_mrs_keeps_order_and_dedups():
    refs = mr.parse_gongfeng_mrs(
        "-https://git.example.com/org/repo/merge_requests/282\n"
        "+https://git.example.com/org/repo/-/merge_requests/286\n"
        "https://git.example.com/org/repo/merge_requests/282"
    )
    assert [r.iid for r in refs] == [282, 286]


def test_mr_artifact_priority_ignores_patches():
    assert mr.mr_artifact_priority("repository-patch", "", "mr") == 0
    assert mr.mr_artifact_priority("mr-body", "", "mr") > mr.mr_artifact_priority("closeout", "", "close")
    assert mr.mr_artifact_priority("notes", "", "verify") == 0


def test_is_github_pr_url():
    for ok in ("https://github.com/acme/web/pull/9", " https://github.com/acme/web.go/pull/12/ "):
        assert mr.is_github_pr_url(ok), ok
    for bad in (
        "https://git.example.com/team/web/merge_requests/7",
        "http://github.com/acme/web/pull/9",
        "https://github.com.evil.example/acme/web/pull/9",
        "https://github.com/acme/web/pull/9#discussion",
        "see https://github.com/acme/web/pull/9",
        "https://github.com/acme/web/issues/9",
    ):
        assert not mr.is_github_pr_url(bad), bad


def test_gongfeng_mr_key():
    assert mr._gongfeng_mr_key("Team/Frontend", 7) == "team/frontend#7"


def test_analytics_mr_key():
    cases = [
        (
            "url wins over fields",
            DeliveryMR(project="other/repo", iid=9, url="http://git.example.com/Team/Frontend/merge_requests/1"),
            "team/frontend#1",
        ),
        ("fields when url unparseable", DeliveryMR(project="Team/Backend", iid=2, url="local"), "team/backend#2"),
        ("trimmed url fallback", DeliveryMR(url="  local-mr  "), "local-mr"),
        ("invalid iid falls back to url", DeliveryMR(project="team/x", url="a"), "a"),
        ("empty", DeliveryMR(), ""),
    ]
    for name, item, want in cases:
        assert mr._analytics_mr_key(item) == want, name


def test_parse_delivery_mr_url():
    cases = [
        ("https://github.com/acme/web/pull/9", "github:acme/web", "https://github.com/acme/web/pull/9", 9),
        (
            "http://git.example.com/team/app/merge_requests/2",
            "team/app",
            "https://git.example.com/team/app/-/merge_requests/2",
            2,
        ),
        (
            " https://GHE.Example.com:443/team/svc/pull/4/ ",
            "ghe:ghe.example.com/team/svc",
            "https://ghe.example.com/team/svc/pull/4",
            4,
        ),
        (
            "https://gitlab.example.org/group/sub/app/-/merge_requests/3",
            "gitlab:gitlab.example.org/group/sub/app",
            "https://gitlab.example.org/group/sub/app/-/merge_requests/3",
            3,
        ),
        (
            "https://gitlab.example.org:8443/g/r/-/merge_requests/1",
            "gitlab:gitlab.example.org:8443/g/r",
            "https://gitlab.example.org:8443/g/r/-/merge_requests/1",
            1,
        ),
        (
            "https://[FD00:0:0::2]:8443/g/sub/r/-/merge_requests/2",
            "gitlab:[fd00::2]:8443/g/sub/r",
            "https://[fd00::2]:8443/g/sub/r/-/merge_requests/2",
            2,
        ),
        (
            "https://[fd00::2]:443/g/r/-/merge_requests/3",
            "gitlab:[fd00::2]/g/r",
            "https://[fd00::2]/g/r/-/merge_requests/3",
            3,
        ),
    ]
    for raw, project, iid, url in [(c[0], c[1], c[3], c[2]) for c in cases]:
        got_project, got_iid, got_url, ok = mr.parse_delivery_mr_url(raw)
        assert ok, raw
        assert (got_project, got_iid, got_url) == (project, iid, url), raw
        assert mr.gongfeng_mr_url(project, iid) == url, raw
    for bad in (
        "http://ghe.example.com/team/svc/pull/4",
        "https://user:tok@ghe.example.com/team/svc/pull/4",
        "https://ghe.example.com/a/b/c/pull/4",
        "https://ghe.example.com/team/svc/pull/0",
        "see https://ghe.example.com/team/svc/pull/4",
        "https://gitlab.example.org/g/../r/-/merge_requests/1",
        "https://gitlab.example.org/g%2Fr/-/merge_requests/1",
        "https://localhost/g/r/-/merge_requests/1",
        "https://[::ffff:10.0.0.1]/g/r/-/merge_requests/1",
        "https://[fd00::2]:65536/g/r/-/merge_requests/1",
        "https://github.com/g/r/-/merge_requests/1",
    ):
        assert not mr.parse_delivery_mr_url(bad)[3], bad


def test_external_mr_project():
    platform, host, path, ok = mr.external_mr_project("gitlab:gitlab.example.org/g/s/r")
    assert ok and platform == constants.GitPlatformGitLab and host == "gitlab.example.org" and path == "g/s/r"
    for project in (
        "github:acme/web",
        "team/app",
        "ghe:github.com/a/b",
        "ghe:ghe.example.com/a/b/c",
        "gitlab:gitlab.example.org/r",
        "gitlab:gitlab.example.org/../r",
    ):
        assert not mr.external_mr_project(project)[3], project


def test_record_delivery_mrs_dedups_and_keeps_best_state():
    mrs: dict[str, str] = {}
    opened = DeliveryMR(project="team/frontend", iid=1, url=mr.gongfeng_mr_url("team/frontend", 1), state="opened")
    assert not mr._record_delivery_mrs(mrs, [opened])
    alias = DeliveryMR(
        project=opened.project,
        iid=opened.iid,
        url="http://git.example.com/team/frontend/merge_requests/1",
        state="merged",
    )
    assert mr._record_delivery_mrs(mrs, [alias])
    assert mrs == {"team/frontend#1": "merged"}
    integrated = DeliveryMR(project=opened.project, iid=opened.iid, url=opened.url, state="integrated")
    assert not mr._record_delivery_mrs(mrs, [integrated])
    assert mrs["team/frontend#1"] == "merged"


def test_record_delivery_mrs_skips_mrs_without_identity():
    mrs: dict[str, str] = {}
    assert not mr._record_delivery_mrs(mrs, [DeliveryMR(state="merged")])
    assert mrs == {}
    assert not mr._record_delivery_mrs(mrs, [])


def test_count_delivery_mr_states():
    assert mr._count_delivery_mr_states(
        {"a#1": "merged", "b#1": "merged", "c#1": "integrated", "d#1": "opened", "e#1": ""}
    ) == (2, 1)
    assert mr._count_delivery_mr_states({}) == (0, 0)


def test_classify_mr_delivery_state():
    cases = [
        ("merged", "master", "master", "", "merged"),
        ("merged", "origin/master", "master", "", "merged"),
        ("merged", "release/2.0", "release/2.0", "", "merged"),
        ("merged", "agentflow/integration", "master", "agentflow/integration", "integrated"),
        ("merged", "feature/x", "master", "", "integrated"),
        ("merged", "", "master", "", "unknown"),
        ("opened", "master", "master", "", "opened"),
        ("closed", "agentflow/integration", "master", "", "closed"),
        ("", "master", "master", "", "unknown"),
        ("merged", "main", "", "", "merged"),
        ("merged", "master", "", "", "merged"),
        ("merged", "agentflow/integration", "", "", "integrated"),
    ]
    for state, target, default, integrate, want in cases:
        assert mr.classify_mr_delivery_state(state, target, default, integrate) == want


def test_finalize_analytics_delivery_requires_mainline():
    merged = AnalyticsDelivery(sop_succeeded=True, mrurl="http://x", mr_state="merged")
    mr.finalize_analytics_delivery(merged)
    assert merged.delivered
    integrated = AnalyticsDelivery(sop_succeeded=True, mrurl="http://x", mr_state="integrated")
    mr.finalize_analytics_delivery(integrated)
    assert not integrated.delivered


def test_effective_analytics_mr_state_promotes_integrated():
    assert mr.effective_analytics_mr_state("integrated", "merged") == "merged"
    assert mr.effective_analytics_mr_state("integrated", "integrated") == "integrated"
    assert mr.effective_analytics_mr_state("opened", "merged") == "opened"


def test_keep_mainline_delivery_label():
    assert mr.keep_mainline_delivery_label("merged", "integrated")
    assert mr.keep_mainline_delivery_label("merged", "unknown")
    assert not mr.keep_mainline_delivery_label("merged", "closed")
    assert not mr.keep_mainline_delivery_label("integrated", "merged")


def test_branch_listed():
    refs = ["agentflow/integration", "feature/fix-issue-77", "origin/master"]
    assert mr.branch_listed(refs, "master")
    assert not mr.branch_listed(refs, "release")


def test_work_landed_with_promote():
    promote = dt.datetime(2026, 9, 4, 8, 0, 0)
    assert mr.work_landed_with_promote(promote - dt.timedelta(hours=1), promote)
    assert not mr.work_landed_with_promote(promote + dt.timedelta(hours=1), promote)
    assert mr.work_landed_with_promote(None, promote)


def test_summarize_deliveries_splits_mainline_and_baseline():
    summary = mr.summarize_deliveries(
        [
            AnalyticsDelivery(sop_succeeded=True, mrurl="a", mr_state="merged", delivered=True),
            AnalyticsDelivery(sop_succeeded=True, mrurl="b", mr_state="integrated", delivered=False),
        ]
    )
    assert summary.mr_merged == 1 and summary.mr_integrated == 1 and summary.delivered == 1


def test_summarize_deliveries_counts_mrs_separately_from_issues():
    a = DeliveryMR(project="team/frontend", iid=1, url=mr.gongfeng_mr_url("team/frontend", 1), state="merged")
    b = DeliveryMR(project="team/backend", iid=1, url=mr.gongfeng_mr_url("team/backend", 1), state="merged")
    alias = DeliveryMR(
        project=a.project, iid=a.iid, url="http://git.example.com/team/frontend/merge_requests/1", state="merged"
    )
    item = AnalyticsDelivery(
        issue_id="one",
        sop_succeeded=True,
        mrurl=a.url,
        mr_state="merged",
        mrs=[a, alias, b],
        tokens=100,
        cost_usd=0.5,
    )
    summary = mr.summarize_deliveries([item])
    assert summary.total_mrs == 2 and summary.mr_merged == 2 and summary.with_mr == 1
    assert summary.issues_with_merged_mr == 1 and summary.issues == 1
    assert summary.total_tokens == 100 and summary.total_cost_usd == 0.5
    summary = mr.summarize_deliveries([item, AnalyticsDelivery(issue_id="two", mrs=[alias])])
    assert summary.total_mrs == 2 and summary.mr_merged == 2


def test_aggregate_delivery_mr_state():
    def make(*states: str) -> list[DeliveryMR]:
        return [DeliveryMR(url=mr.gongfeng_mr_url("g/r", i + 1), state=s) for i, s in enumerate(states)]

    cases = [
        ("none", [], ""),
        ("single empty is unknown", make(""), "unknown"),
        ("single closed", make("closed"), "closed"),
        ("all merged", make("merged", "merged"), "merged"),
        ("merged and integrated", make("merged", "integrated"), "integrated"),
        ("one still open", make("merged", "opened"), "opened"),
        ("open beats unknown", make("unknown", "opened"), "opened"),
        ("closed ignored when others live", make("closed", "merged"), "merged"),
        ("all closed", make("closed", "closed"), "closed"),
    ]
    for name, items, want in cases:
        assert mr.aggregate_delivery_mr_state(items) == want, name


def test_issue_delivery_mrs_keep_legacy_fields():
    legacy = Issue(delivery_mrurl="https://git.example.com/g/a/-/merge_requests/3", delivery_mr_state="opened")
    items = mr.issue_delivery_mr_list(legacy)
    assert len(items) == 1 and items[0].project == "g/a" and items[0].iid == 3 and items[0].state == "opened"
    issue = Issue()
    mr.set_issue_delivery_mrs(
        issue,
        [
            DeliveryMR(url="https://git.example.com/g/a/-/merge_requests/3", state="merged"),
            DeliveryMR(url="https://git.example.com/g/a/merge_requests/3", state="opened"),
            DeliveryMR(url="https://git.example.com/g/b/-/merge_requests/9", state="opened"),
        ],
    )
    assert len(issue.delivery_mrs) == 2
    assert issue.delivery_mrurl == "https://git.example.com/g/a/-/merge_requests/3"
    assert issue.delivery_mr_state == "opened"
    assert mr.set_issue_delivery_mr_state(issue, "https://git.example.com/g/b/merge_requests/9", "merged")
    assert issue.delivery_mr_state == "merged"
    assert not mr.set_issue_delivery_mr_state(issue, "https://git.example.com/g/c/-/merge_requests/1", "merged")


def test_resolve_run_delivery_mrs_per_repository():
    run = Run(
        repositories=[
            RepositoryContext(repository_id="repo-a", name="a", gongfeng_project_id="g/a", work_branch="feature/x"),
            RepositoryContext(repository_id="repo-b", name="b", gongfeng_project_id="g/b", work_branch="feature/x"),
            RepositoryContext(repository_id="repo-c", name="c", gongfeng_project_id="g/c", work_branch="feature/x"),
            RepositoryContext(repository_id="repo-d", name="d", gongfeng_project_id="g/d", align_only=True),
        ],
        artifacts=[
            Artifact(name="repository-patch", content="https://git.example.com/g/c/-/merge_requests/77"),
            Artifact(name="design", content="https://git.example.com/g/c/-/merge_requests/78"),
            Artifact(
                name="mr-body",
                node_id="mr",
                content=(
                    "https://git.example.com/g/a/-/merge_requests/1 https://git.example.com/g/b/-/merge_requests/5 "
                    "https://git.example.com/g/d/-/merge_requests/2"
                ),
            ),
            Artifact(name="closeout", content="https://git.example.com/g/b/-/merge_requests/4"),
        ],
    )

    def by_branch(rc: RepositoryContext) -> tuple[DeliveryMR, bool]:
        if rc.gongfeng_project_id == "g/a":
            return DeliveryMR(iid=12, gongfeng_state="opened", target_branch="master"), True
        return DeliveryMR(), False

    got = mr.resolve_run_delivery_mrs(run, by_branch)
    assert len(got) == 2, got
    assert got[0].repository_id == "repo-a" and got[0].iid == 12
    assert got[0].url == "https://git.example.com/g/a/-/merge_requests/12" and got[0].repository == "a"
    assert got[1].repository_id == "repo-b" and got[1].iid == 5


def test_resolve_run_delivery_mrs_accepts_http_artifact_url():
    run = Run(
        repositories=[
            RepositoryContext(
                repository_id="demodns",
                name="dns-service",
                gongfeng_project_id="example/dns/dns-service",
                work_branch="feature/story-1",
            )
        ],
        artifacts=[
            Artifact(
                node_id="mr",
                name="mr-body",
                content="MR: http://git.example.com/example/dns/dns-service/merge_requests/558",
            )
        ],
    )
    got = mr.resolve_run_delivery_mrs(run, lambda rc: (DeliveryMR(), False))
    assert len(got) == 1 and got[0].iid == 558 and got[0].repository_id == "demodns"
    assert got[0].url == "https://git.example.com/example/dns/dns-service/-/merge_requests/558"


def test_resolve_run_delivery_mrs_without_gongfeng_repository():
    run = Run(
        artifacts=[
            Artifact(name="repository-patch", content="https://git.example.com/x/y/-/merge_requests/1"),
            Artifact(name="e2e-report", content="https://git.example.com/x/y/-/merge_requests/2"),
            Artifact(name="mr-body", content="https://git.example.com/x/y/-/merge_requests/3"),
        ]
    )
    got = mr.resolve_run_delivery_mrs(run, None)
    assert len(got) == 1 and got[0].iid == 3
    run = Run(
        telemetry=[
            TelemetryEvent(attributes={"url": "https://git.example.com/x/y/-/merge_requests/8"}),
        ]
    )
    got = mr.resolve_run_delivery_mrs(run, None)
    assert len(got) == 1 and got[0].iid == 8


def test_resolve_run_delivery_mrs_legacy_multi_repository():
    run = Run(
        artifacts=[
            Artifact(name="mr-body", content=mr.gongfeng_mr_url("team/frontend", 1)),
            Artifact(name="mr-body", content=mr.gongfeng_mr_url("team/backend", 1)),
            Artifact(name="closeout", content=mr.gongfeng_mr_url("team/frontend", 2)),
            Artifact(name="repository-patch", content=mr.gongfeng_mr_url("unrelated/repo", 99)),
        ]
    )
    got = mr.resolve_run_delivery_mrs(run, None)
    assert len(got) == 2 and got[0].iid == 1 and got[1].iid == 1 and got[0].project != got[1].project