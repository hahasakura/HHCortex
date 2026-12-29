"""Merge-request link parsing, delivery state classification and aggregation."""

from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import urlparse

from .constants import GitPlatformGitHub, GitPlatformGitLab
from .https_host import https_host_scope
from .metrics import (
    MetricCategoryBugfix,
    MetricCategoryOther,
    MetricCategoryRequirement,
    normalize_metric_category,
)
from .models import (
    AnalyticsDelivery,
    AnalyticsDeliverySummary,
    DeliveryMR,
    GongfengMRRef,
    Issue,
    Run,
)
from .project import (
    gongfeng_repository_host,
    is_gongfeng_host,
    is_safe_gongfeng_project_id,
    normalize_gongfeng_project_path,
)
from .user import DomainError

MRProjectGHE = "ghe:"
MRProjectGitLab = "gitlab:"

_HostedReviewURL = re.compile(r"""https?://([^/\s"'<>#]+)/([^\s"'<>#]+)/(pull|merge_requests)/(\d+)""")
_GitHubPRLink = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+/?$")
_ExternalMRHost = re.compile(
    r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:[1-9][0-9]{0,4})?$"
)
_ExternalPRPath = re.compile(r"^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?$")
_ExternalMRPath = re.compile(
    r"^/((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+)/-/merge_requests/([1-9][0-9]*)/?$"
)
_ExternalPathPart = re.compile(r"^[A-Za-z0-9_.-]+$")
_GitHubRepoPath = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

BaselinePromoteIssueID = "__baseline_promote__"


def is_github_pr_url(text: str) -> bool:
    return bool(_GitHubPRLink.match(text.strip()))


def _external_mr_host_scope(host: str) -> tuple[str, bool]:
    if host.startswith("["):
        try:
            return https_host_scope("https://" + host), True
        except DomainError:
            return "", False
    return host, host != "github.com" and bool(_ExternalMRHost.match(host))


def external_mr_project(project: str) -> tuple[str, str, str, bool]:
    if project.startswith(MRProjectGHE):
        platform = GitPlatformGitHub
        rest = project.removeprefix(MRProjectGHE)
    elif project.startswith(MRProjectGitLab):
        platform = GitPlatformGitLab
        rest = project.removeprefix(MRProjectGitLab)
    else:
        return "", "", "", False
    found = "/" in rest
    host, path = rest.split("/", 1) if found else (rest, "")
    host, valid_host = _external_mr_host_scope(host)
    if not found or not valid_host:
        return "", "", "", False
    parts = path.split("/")
    if len(parts) < 2 or (platform == GitPlatformGitHub and len(parts) != 2):
        return "", "", "", False
    for part in parts:
        if not _ExternalPathPart.match(part) or part in (".", ".."):
            return "", "", "", False
    return platform, host, path, True


def parse_delivery_mr_url(text: str) -> tuple[str, int, str, bool]:
    project, iid, url, ok = parse_gongfeng_mr(text)
    if ok:
        return project, iid, url, True
    raw = text.strip()
    try:
        u = urlparse(raw)
    except ValueError:
        return "", 0, "", False
    if u.scheme != "https" or u.username is not None or u.password is not None or "@" in u.netloc:
        return "", 0, "", False
    if u.params or "%" in u.path:
        return "", 0, "", False
    host_raw = u.netloc.lower()
    host_raw = host_raw.removesuffix(":443")
    host, valid_host = _external_mr_host_scope(host_raw)
    if not valid_host:
        return "", 0, "", False
    project = ""
    iid = 0
    match = _ExternalPRPath.match(u.path)
    if match:
        project = MRProjectGHE + host + "/" + match.group(1)
        iid = int(match.group(2))
    else:
        match = _ExternalMRPath.match(u.path)
        if match:
            project = MRProjectGitLab + host + "/" + match.group(1)
            iid = int(match.group(2))
    if not project:
        return "", 0, "", False
    if not external_mr_project(project)[3] or iid <= 0:
        return "", 0, "", False
    return project, iid, gongfeng_mr_url(project, iid), True


def parse_gongfeng_mr(text: str) -> tuple[str, int, str, bool]:
    refs = parse_gongfeng_mrs(text)
    if not refs:
        return "", 0, "", False
    return refs[0].project, refs[0].iid, refs[0].url, True


def parse_gongfeng_mrs(text: str) -> list[GongfengMRRef]:
    out: list[GongfengMRRef] = []
    seen: set[str] = set()
    for match in _HostedReviewURL.finditer(text or ""):
        host, path, kind, number = match.group(1), match.group(2), match.group(3), match.group(4)
        project = ""
        if kind == "pull" and host.casefold() == "github.com" and _GitHubRepoPath.match(path):
            project = "github:" + path
        elif kind == "merge_requests" and is_gongfeng_host(host):
            path = path.removesuffix("/").removesuffix("/-")
            project = normalize_gongfeng_project_path(path)
            if project == "" and is_safe_gongfeng_project_id(path):
                project = path
        iid = int(number)
        if project == "" or iid <= 0:
            continue
        key = _gongfeng_mr_key(project, iid)
        if key in seen:
            continue
        seen.add(key)
        out.append(GongfengMRRef(project=project, iid=iid, url=gongfeng_mr_url(project, iid)))
    return out


def mr_artifact_priority(name: str, path: str, node_id: str) -> int:
    n = (name or "").strip().lower()
    p = (path or "").strip().lower()
    blob = n + " " + p
    if "patch" in blob or "diff" in blob:
        return 0
    if n == "mr-body":
        return 40
    if n == "closeout":
        return 30
    if n == "e2e-report":
        return 20
    if (node_id or "").strip().casefold() == "mr":
        return 10
    if "mr" in n or "closeout" in blob or "e2e-report" in blob:
        return 10
    return 0


def analytics_delivery_mr_list(item: AnalyticsDelivery) -> list[DeliveryMR]:
    if item.mrs:
        return list(item.mrs)
    if item.mrurl == "":
        return []
    return [
        DeliveryMR(
            project=item.mr_project,
            iid=item.mriid,
            url=item.mrurl,
            state=item.mr_state,
        )
    ]


def summarize_deliveries(items: list[AnalyticsDelivery]) -> AnalyticsDeliverySummary:
    out = AnalyticsDeliverySummary(issues=len(items))
    mrs: dict[str, str] = {}
    duration_sum = 0
    duration_n = 0
    exec_sum = 0
    exec_n = 0
    exec_values: list[int] = []
    for item in items:
        if item.sop_succeeded:
            out.sop_succeeded += 1
            out.completed_issues += 1
        category = normalize_metric_category(item.category)
        if category == MetricCategoryRequirement:
            out.requirement_count += 1
        elif category == MetricCategoryBugfix:
            out.bug_fix_count += 1
        if not item.cost_known:
            out.cost_unknown_issues += 1
        if item.execution_duration_ms > 0:
            exec_sum += item.execution_duration_ms
            exec_n += 1
            exec_values.append(item.execution_duration_ms)
        deliveries = analytics_delivery_mr_list(item)
        if deliveries:
            out.with_mr += 1
        if item.direct_delivery:
            out.direct_issues += 1
            if deliveries:
                out.direct_with_mr += 1
            if item.delivered:
                out.direct_delivered += 1
        if _record_delivery_mrs(mrs, deliveries):
            out.issues_with_merged_mr += 1
        if item.delivered:
            out.delivered += 1
        out.total_tokens += item.tokens
        out.total_cost_usd += item.cost_usd
        if item.duration_ms > 0:
            duration_sum += item.duration_ms
            duration_n += 1
    out.total_mrs = len(mrs)
    out.mr_merged, out.mr_integrated = _count_delivery_mr_states(mrs)
    if duration_n > 0:
        out.average_duration_ms = duration_sum // duration_n
    if exec_n > 0:
        out.average_execution_duration_ms = exec_sum // exec_n
        out.p50_execution_duration_ms = _analytics_percentile(exec_values, 50)
        out.p95_execution_duration_ms = _analytics_percentile(exec_values, 95)
    return out


def _record_delivery_mrs(mrs: dict[str, str], items: list[DeliveryMR]) -> bool:
    merged = False
    for mr in items:
        key = _analytics_mr_key(mr)
        if key == "":
            continue
        if key not in mrs or analytics_mr_rank(mr.state) > analytics_mr_rank(mrs[key]):
            mrs[key] = mr.state
        merged = merged or mr.state == "merged"
    return merged


def _count_delivery_mr_states(mrs: dict[str, str]) -> tuple[int, int]:
    merged = 0
    integrated = 0
    for state in mrs.values():
        if state == "merged":
            merged += 1
        elif state == "integrated":
            integrated += 1
    return merged, integrated


def _gongfeng_mr_key(project: str, iid: int) -> str:
    return project.lower() + "#" + str(iid)


def _analytics_mr_key(mr: DeliveryMR) -> str:
    project, iid = mr.project, mr.iid
    p, n, _, ok = parse_delivery_mr_url(mr.url)
    if ok:
        project, iid = p, n
    if project != "" and iid > 0:
        return _gongfeng_mr_key(project, iid)
    return (mr.url or "").strip()


def _analytics_percentile(values: list[int], pct: int) -> int:
    if not values or pct <= 0:
        return 0
    ordered = sorted(values)
    if pct >= 100:
        return ordered[-1]
    idx = (len(ordered) - 1) * pct // 100
    return ordered[idx]


def analytics_percentile(values: list[int], pct: int) -> int:
    return _analytics_percentile(values, pct)


def finalize_analytics_delivery(item: AnalyticsDelivery) -> None:
    if item.mrurl == "" and item.mr_state == "":
        item.mr_state = "none"
    if item.mrurl != "" and item.mr_state == "":
        item.mr_state = "unknown"
    item.delivered = (item.sop_succeeded or item.direct_delivery) and item.mr_state == "merged"


def normalize_branch_name(name: str) -> str:
    name = (name or "").strip()
    name = name.removeprefix("refs/heads/")
    name = name.removeprefix("origin/")
    return name.strip()


def same_git_branch(a: str, b: str) -> bool:
    left = normalize_branch_name(a)
    right = normalize_branch_name(b)
    return left != "" and left.casefold() == right.casefold()


def same_gongfeng_mr(a: str, b: str) -> bool:
    pa, ia, _, oka = parse_delivery_mr_url(a)
    pb, ib, _, okb = parse_delivery_mr_url(b)
    if not oka or not okb:
        left, right = (a or "").strip(), (b or "").strip()
        return left != "" and left.casefold() == right.casefold()
    return ia == ib and pa.casefold() == pb.casefold()


def is_mainline_branch(target: str, default_branch: str) -> bool:
    target = normalize_branch_name(target)
    if target == "":
        return False
    default = normalize_branch_name(default_branch)
    if default != "":
        return same_git_branch(target, default)
    return same_git_branch(target, "master") or same_git_branch(target, "main")


def classify_mr_delivery_state(
    gongfeng_state: str,
    target_branch: str,
    default_branch: str,
    integrate_branch: str,
) -> str:
    state = (gongfeng_state or "").strip().lower()
    if state != "merged":
        if state == "":
            return "unknown"
        return state
    if normalize_branch_name(target_branch) == "":
        return "unknown"
    if is_mainline_branch(target_branch, default_branch):
        return "merged"
    _ = integrate_branch
    return "integrated"


def analytics_mr_rank(state: str) -> int:
    if state == "merged":
        return 3
    if state == "integrated":
        return 2
    if state in ("opened", "reopened", "closed"):
        return 1
    return 0


def is_baseline_promote_issue_id(issue_id: str) -> bool:
    return (issue_id or "").strip() == BaselinePromoteIssueID


def effective_analytics_mr_state(classified: str, issue_delivery_mr_state: str) -> str:
    if classified == "integrated" and (issue_delivery_mr_state or "").strip().casefold() == "merged":
        return "merged"
    return classified


def keep_mainline_delivery_label(current: str, looked_up: str) -> bool:
    if (current or "").strip().casefold() != "merged":
        return False
    return looked_up in ("integrated", "unknown", "")


def branch_listed(names: list[str], branch: str) -> bool:
    if normalize_branch_name(branch) == "":
        return False
    return any(same_git_branch(name, branch) for name in names)


def work_landed_with_promote(work_at, promote_at) -> bool:
    if work_at is None or work_at.year <= 1 or promote_at is None or promote_at.year <= 1:
        return True
    return work_at <= promote_at


# --- Delivery merge requests ---


def gongfeng_mr_url(project: str, iid: int) -> str:
    project = (project or "").strip().strip("/")
    if project == "" or iid <= 0:
        return ""
    if project.startswith("github:"):
        return f"https://github.com/{project.removeprefix('github:')}/pull/{iid}"
    platform, host, path, ok = external_mr_project(project)
    if ok:
        if platform == GitPlatformGitHub:
            return f"https://{host}/{path}/pull/{iid}"
        return f"https://{host}/{path}/-/merge_requests/{iid}"
    return f"https://{gongfeng_repository_host()}/{project}/-/merge_requests/{iid}"


def aggregate_delivery_mr_state(mrs: list[DeliveryMR]) -> str:
    if not mrs:
        return ""

    def norm(state: str) -> str:
        s = (state or "").strip().lower()
        return "unknown" if s == "" else s

    if len(mrs) == 1:
        return norm(mrs[0].state)
    live = 0
    merged = 0
    integrated = 0
    pending = ""
    for mr in mrs:
        st = norm(mr.state)
        if st == "closed":
            continue
        if st == "merged":
            merged += 1
        elif st == "integrated":
            integrated += 1
        elif pending == "" or (pending == "unknown" and st != "unknown"):
            pending = st
        live += 1
    if live == 0:
        return "closed"
    if merged == live:
        return "merged"
    if merged + integrated == live:
        return "integrated"
    return pending


def issue_delivery_mr_list(issue: Issue) -> list[DeliveryMR]:
    if issue.delivery_mrs:
        return list(issue.delivery_mrs)
    url = (issue.delivery_mrurl or "").strip()
    if url == "":
        return []
    mr = DeliveryMR(url=url, state=(issue.delivery_mr_state or "").strip())
    project, iid, _, ok = parse_delivery_mr_url(url)
    if ok:
        mr.project = project
        mr.iid = iid
    return [mr]


def issue_has_delivery_mr(issue: Issue, url: str) -> bool:
    return any(same_gongfeng_mr(mr.url, url) for mr in issue_delivery_mr_list(issue))


def set_issue_delivery_mrs(issue: Issue, mrs: list[DeliveryMR]) -> None:
    out: list[DeliveryMR] = []
    for mr in mrs:
        item = replace(mr)
        item.url = (item.url or "").strip()
        if item.url == "":
            continue
        if any(same_gongfeng_mr(cur.url, item.url) for cur in out):
            continue
        out.append(item)
    if not out:
        issue.delivery_mrs = []
        issue.delivery_mrurl = ""
        issue.delivery_mr_state = ""
        return
    issue.delivery_mrs = out
    issue.delivery_mrurl = out[0].url
    issue.delivery_mr_state = aggregate_delivery_mr_state(out)


def set_issue_delivery_mr_state(issue: Issue, url: str, state: str) -> bool:
    url = (url or "").strip()
    if url == "":
        return False
    items = issue_delivery_mr_list(issue)
    if not items:
        mr = DeliveryMR(url=url, state=state)
        project, iid, _, ok = parse_delivery_mr_url(url)
        if ok:
            mr.project = project
            mr.iid = iid
        set_issue_delivery_mrs(issue, [mr])
        return True
    for idx, item in enumerate(items):
        if same_gongfeng_mr(item.url, url):
            items[idx] = replace(item, state=state)
            set_issue_delivery_mrs(issue, items)
            return True
    return False


def resolve_run_delivery_mrs(run: Run, by_branch=None) -> list[DeliveryMR]:
    candidates = _run_artifact_mr_candidates(run)
    repos = []
    for rc in (run.repositories if run.repositories else ([run.repository] if not _repo_zero(run.repository) else [])):
        if (rc.gongfeng_project_id or "").strip() != "" and not rc.align_only:
            repos.append(rc)
    if not repos:
        out: list[DeliveryMR] = []
        seen: set[str] = set()

        def add(mr: DeliveryMR) -> None:
            project = (mr.project or "").lower()
            if project not in seen:
                seen.add(project)
                out.append(mr)

        if candidates:
            for candidate in candidates:
                add(candidate[0])
            return out
        for obs in run.telemetry or []:
            url = (obs.attributes or {}).get("url")
            if isinstance(url, str):
                project, iid, parsed, ok = parse_delivery_mr_url(url)
                if ok:
                    add(DeliveryMR(project=project, iid=iid, url=parsed))
        return out
    out = []
    for rc in repos:
        project = (rc.gongfeng_project_id or "").strip()
        picked = DeliveryMR()
        found = False
        if by_branch is not None and (rc.work_branch or "").strip() != "":
            picked, found = by_branch(rc)
        if not found:
            for candidate in candidates:
                if (candidate[0].project or "").casefold() == project.casefold():
                    picked, found = candidate[0], True
                    break
        if not found:
            continue
        picked = replace(picked)
        if picked.project == "":
            picked.project = project
        if picked.url == "":
            picked.url = gongfeng_mr_url(picked.project, picked.iid)
        picked.repository_id = rc.repository_id
        picked.repository = rc.name
        out.append(picked)
    return out


def _repo_zero(rc) -> bool:
    return (
        (rc.repository_id or "").strip() == ""
        and (rc.clone_url or "").strip() == ""
        and (rc.gongfeng_project_id or "").strip() == ""
        and (rc.local_path or "").strip() == ""
    )


def _run_artifact_mr_candidates(run: Run) -> list[tuple[DeliveryMR, int, int]]:
    best: dict[str, tuple[DeliveryMR, int, int]] = {}
    for idx, art in enumerate(run.artifacts or []):
        priority = mr_artifact_priority(art.name, art.path, art.node_id)
        if priority <= 0:
            continue
        for ref in parse_gongfeng_mrs(art.content):
            key = f"{ref.project.lower()}#{ref.iid}"
            cur = best.get(key)
            if cur is not None and cur[1] >= priority:
                continue
            best[key] = (DeliveryMR(project=ref.project, iid=ref.iid, url=ref.url), priority, idx)
    out = list(best.values())
    out.sort(key=lambda item: (-item[1], -item[2], -item[0].iid))
    return out


__all__ = [
    "BaselinePromoteIssueID",
    "MRProjectGHE",
    "MRProjectGitLab",
    "MetricCategoryBugfix",
    "MetricCategoryOther",
    "MetricCategoryRequirement",
    "aggregate_delivery_mr_state",
    "analytics_delivery_mr_list",
    "analytics_mr_rank",
    "analytics_percentile",
    "branch_listed",
    "classify_mr_delivery_state",
    "effective_analytics_mr_state",
    "external_mr_project",
    "finalize_analytics_delivery",
    "gongfeng_mr_url",
    "is_baseline_promote_issue_id",
    "is_github_pr_url",
    "is_mainline_branch",
    "issue_delivery_mr_list",
    "issue_has_delivery_mr",
    "keep_mainline_delivery_label",
    "mr_artifact_priority",
    "normalize_branch_name",
    "normalize_metric_category",
    "parse_delivery_mr_url",
    "parse_gongfeng_mr",
    "parse_gongfeng_mrs",
    "resolve_run_delivery_mrs",
    "same_git_branch",
    "same_gongfeng_mr",
    "set_issue_delivery_mr_state",
    "set_issue_delivery_mrs",
    "summarize_deliveries",
    "work_landed_with_promote",
]