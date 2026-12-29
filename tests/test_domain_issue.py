"""Issue identity and dependency tests."""

from __future__ import annotations

import pytest

from hhcortex import locale
from hhcortex.domain.issue import (
    ClarificationAnalyzing,
    IssuePrerequisiteChild,
    IssuePrerequisiteDependency,
    IssueSOPNone,
    append_issue_operation,
    issue_completed,
    issue_delivery_locked,
    issue_delivery_locked_label,
    issue_effective_repository_ids,
    issue_execution_blocked_reason,
    issue_gongfeng_closed,
    issue_has_identity_block,
    issue_identity_block,
    issue_identity_block_for,
    issue_manually_closed,
    issue_prerequisites_blocked_reason,
    issue_requirement_tapd_id,
    issue_tracker_closed,
    issue_without_sop,
    issue_work_branch_for_repository,
    normalize_issue_relations,
    should_resume_clarification,
    unmet_issue_prerequisites,
    validate_issue_relations,
)
from hhcortex.domain.models import (
    ExternalRef,
    Issue,
    IssueOperation,
    IssuePrerequisite,
)
from hhcortex.domain.user import DomainError


def test_gongfeng_closed():
    closed = Issue(source="gongfeng", external_ref=ExternalRef(external_state="closed"))
    assert issue_gongfeng_closed(closed)
    opened = Issue(source="gongfeng", external_ref=ExternalRef(external_state="opened"))
    assert not issue_gongfeng_closed(opened)
    local_done = Issue(source="gongfeng", status="done")
    assert not issue_gongfeng_closed(local_done)
    tapd = Issue(source="tapd", external_ref=ExternalRef(external_state="closed"))
    assert not issue_gongfeng_closed(tapd)


def test_issue_close_source():
    manual = Issue(status="closed", close_source="manual")
    assert issue_manually_closed(manual)
    assert not issue_tracker_closed(manual)
    legacy = Issue(status="closed")
    assert issue_manually_closed(legacy)
    external = Issue(
        source="tapd",
        status="closed",
        close_source="external",
        external_ref=ExternalRef(external_state="已关闭"),
    )
    assert not issue_manually_closed(external)
    assert issue_tracker_closed(external)
    assert "外部系统" in issue_execution_blocked_reason(external)


def test_merged_delivery_blocks_until_reopened():
    merged = Issue(source="tapd", delivery_state="merged")
    assert issue_delivery_locked(merged)
    assert issue_execution_blocked_reason(merged) != ""
    assert "交付闭环" in issue_execution_blocked_reason(merged)
    assert issue_delivery_locked_label(merged) == "交付闭环"
    merged.delivery_mrurl = "https://git.example.com/org/repo/merge_requests/1"
    merged.delivery_mr_state = "opened"
    assert "MR 已合入" not in issue_execution_blocked_reason(merged)
    merged.delivery_mr_state = "merged"
    assert "MR 已合入" in issue_execution_blocked_reason(merged)
    assert issue_delivery_locked_label(merged) == "MR 已合入"
    merged.delivery_mr_state = "integrated"
    assert issue_delivery_locked_label(merged) == "已合入基线"
    assert "已合入基线" in issue_execution_blocked_reason(merged)
    merged.delivery_mr_state = "closed"
    assert issue_delivery_locked_label(merged) == "MR 已关闭"
    no_link = Issue(status="done", delivery_state="merged", delivery_mr_state="closed")
    assert issue_delivery_locked_label(no_link) == "已关闭"
    assert "工作项已关闭" in issue_execution_blocked_reason(no_link)
    assert "MR 已关闭" in issue_execution_blocked_reason(merged)
    merged.status = "closed"
    assert issue_delivery_locked_label(merged) == "关闭"
    assert "工作项已关闭" in issue_execution_blocked_reason(merged)
    merged.status = "done"
    merged.delivery_state = "reopened"
    assert not issue_delivery_locked(merged)
    assert issue_execution_blocked_reason(merged) == ""


def test_issue_completed():
    for status in ("done", "closed", "completed", " DONE ", "Closed"):
        assert issue_completed(Issue(status=status))
    for status in ("", "todo", "in_progress", "blocked", "cancelled"):
        assert not issue_completed(Issue(status=status))


def test_requirement_tapd_id():
    synced = Issue(source="tapd", external_ref=ExternalRef(source="tapd", external_id=" 12345 "))
    assert issue_requirement_tapd_id(synced) == "12345"
    ref_empty = Issue(source="tapd", external_ref=ExternalRef(source="tapd", external_id=""), tapd_id="999")
    assert issue_requirement_tapd_id(ref_empty) == ""
    gongfeng = Issue(source="gongfeng", tapd_id="999")
    assert issue_requirement_tapd_id(gongfeng) == ""
    other_ref = Issue(source="local", external_ref=ExternalRef(source="gongfeng"), tapd_id="999")
    assert issue_requirement_tapd_id(other_ref) == ""
    manual = Issue(source="local", tapd_id=" 777 ")
    assert issue_requirement_tapd_id(manual) == "777"


def test_append_operation():
    issue = Issue()
    append_issue_operation(issue, IssueOperation(action="  "))
    assert issue.operations == []
    append_issue_operation(issue, IssueOperation(action=" create ", detail="x"))
    assert len(issue.operations) == 1
    assert issue.operations[0].action == "create"
    assert issue.operations[0].at is not None
    for i in range(250):
        append_issue_operation(issue, IssueOperation(action=f"a{i}"))
    assert len(issue.operations) == 200
    assert issue.operations[-1].action == "a249"


def test_effective_repository_ids_and_branch():
    issue = Issue(repository_ids=[" r1 ", "r2", "r1", ""], repository_id="r3")
    assert issue_effective_repository_ids(issue) == ["r1", "r2", "r3"]
    single = Issue(repository_id="r1", base_branch=" feat/x ")
    assert issue_work_branch_for_repository(single, "r1") == "feat/x"
    assert issue_work_branch_for_repository(single, "r2") == ""
    multi = Issue(repository_ids=["r1", "r2"], base_branch="feat/x")
    assert issue_work_branch_for_repository(multi, "r1") == ""
    chosen = Issue(
        repository_ids=["r1", "r2"],
        base_branch="feat/x",
        repository_branches={"r2": " feat/y "},
    )
    assert issue_work_branch_for_repository(chosen, "r2") == "feat/y"
    assert issue_work_branch_for_repository(chosen, "r1") == ""


def test_identity_block_tapd():
    issue = Issue(
        id="tapd-1010000000100001887",
        source="tapd",
        external_ref=ExternalRef(
            source="tapd",
            external_id="1010000000100001887",
            external_type="story",
            external_url="https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001887",
        ),
    )
    got = issue_identity_block(issue)
    for want in (
        "需求身份（平台权威，禁止忽略）",
        "平台工作项：tapd-1010000000100001887",
        "来源：TAPD",
        "类型：story",
        "外部 ID：1010000000100001887",
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001887",
    ):
        assert want in got, got
    assert "回写" not in got
    assert issue_has_identity_block(got)


def test_identity_block_local():
    got = issue_identity_block(Issue(id="iss-local"))
    assert "来源：本地" in got
    assert "外部 ID：无" in got
    assert "回写" not in got
    assert not issue_has_identity_block("nothing")


def test_identity_block_english_and_extras():
    issue = Issue(
        id="g-1",
        source="gongfeng",
        external_ref=ExternalRef(
            source="gongfeng",
            external_id="abc",
            external_iid=42,
            external_type="issue",
            external_url="https://git.example.com/g/r/issues/42",
        ),
    )
    got = issue_identity_block_for(issue, locale.ENGLISH)
    assert "Requirement identity" in got
    assert "Platform work item: g-1" in got
    assert "Source: Gongfeng" in got
    assert "Type: issue" in got
    assert "External ID: abc" in got
    assert "External number: 42" in got
    assert "URL: https://git.example.com/g/r/issues/42" in got
    assert issue_has_identity_block(got)
    assert issue_identity_block_for(Issue(id="  "), locale.ENGLISH) == ""
    tapd_link = Issue(id="x", source="local", tapd_id="55")
    zh = issue_identity_block(tapd_link)
    assert "统计关联 TAPD ID：55" in zh
    assert "外部 ID：无" not in zh
    en = issue_identity_block_for(tapd_link, locale.ENGLISH)
    assert "TAPD ID for reporting: 55" in en


def test_without_sop_and_resume_clarification():
    assert issue_without_sop(Issue(sop_mode=" NONE "))
    assert issue_without_sop(Issue(sop_mode=IssueSOPNone))
    assert not issue_without_sop(Issue(sop_mode="sop"))
    assert not issue_without_sop(Issue())
    assert should_resume_clarification(Issue(id="i", clarification=_clarification(ClarificationAnalyzing)))
    assert not should_resume_clarification(Issue(id=" ", clarification=_clarification(ClarificationAnalyzing)))
    assert not should_resume_clarification(Issue(id="i", clarification=_clarification("ready")))


def _clarification(status: str):
    from hhcortex.domain.models import ClarificationAssessment

    return ClarificationAssessment(status=status)


def test_normalize_issue_relations():
    issue = Issue(parent_id=" p1 ", depends_on=[" a ", "", "a", "b"])
    normalize_issue_relations(issue)
    assert issue.parent_id == "p1"
    assert issue.depends_on == ["a", "b"]


def test_unmet_issue_prerequisites():
    parent = Issue(id="parent", project_id="p", number=1, title="父", status="in_progress")
    dep = Issue(id="dep", project_id="p", number=2, title="依赖", status="todo")
    done = Issue(id="done", project_id="p", number=3, title="完成", status="done")
    child_b = Issue(id="cb", project_id="p", number=5, title="子B", status="todo", parent_id="parent")
    child_a = Issue(id="ca", project_id="p", number=4, title="子A", status="in_progress", parent_id="parent")
    cancelled_child = Issue(id="cc", project_id="p", number=6, title="取消", status="cancelled", parent_id="parent")
    other_project = Issue(id="x", project_id="other", number=7, title="别的项目", status="todo")
    parent.depends_on = ["dep", "done", "ghost", "parent"]
    issues = [parent, dep, done, child_b, child_a, cancelled_child, other_project]
    unmet = unmet_issue_prerequisites(parent, issues)
    assert [(u.id, u.relation) for u in unmet] == [
        ("dep", IssuePrerequisiteDependency),
        ("ca", IssuePrerequisiteChild),
        ("cb", IssuePrerequisiteChild),
    ]
    assert unmet[0].number == 2 and unmet[0].status == "todo"


def test_issue_prerequisites_blocked_reason():
    unmet = [
        IssuePrerequisite(id="a", number=1, title="很长的标题" * 20, status="in_progress", relation="dependency"),
        IssuePrerequisite(id="b", number=2, title="短标题", status="", relation="dependency"),
        IssuePrerequisite(id="c", number=3, title="子", status="blocked", relation="child"),
    ]
    zh = issue_prerequisites_blocked_reason(unmet, locale.CHINESE)
    assert zh.startswith("前置需求未完成：#1 ")
    assert "（进行中）" in zh
    assert "…" in zh
    assert "（未开始）" in zh
    assert "；子需求未完成：#3 子（已阻塞）" in zh
    assert "、#2" in zh
    en = issue_prerequisites_blocked_reason(unmet, locale.ENGLISH)
    assert en.startswith("Prerequisites not completed: #1 ")
    assert " (In progress)" in en
    assert "; Child requirements not completed: #3 子 (Blocked)" in en
    assert issue_prerequisites_blocked_reason([], locale.CHINESE) == ""
    assert issue_prerequisites_blocked_reason([], locale.ENGLISH) == ""


def test_short_issue_title_and_status_text():
    from hhcortex.domain.issue import _issue_status_text, _short_issue_title

    exact = "a" * 40
    assert _short_issue_title(exact) == exact
    assert _short_issue_title("  " + "a" * 40 + "  ") == exact
    assert _short_issue_title("a" * 41) == "a" * 40 + "…"
    assert _issue_status_text("weird", locale.CHINESE) == "weird"
    assert _issue_status_text("in_review", locale.ENGLISH) == "In review"


def test_validate_issue_relations():
    base = Issue(id="a", project_id="p", number=1)
    b = Issue(id="b", project_id="p", number=2)
    c = Issue(id="c", project_id="p", number=3)

    issue = Issue(id="a", project_id="p", depends_on=["b"])
    validate_issue_relations(issue, [base, b, c], locale.CHINESE)
    assert issue.number == 1

    too_many = Issue(id="a", project_id="p", depends_on=[f"x{i}" for i in range(51)])
    with pytest.raises(DomainError, match="前置需求最多 50 条"):
        validate_issue_relations(too_many, [base], locale.CHINESE)
    with pytest.raises(DomainError, match="at most 50 prerequisites"):
        validate_issue_relations(too_many, [base], locale.ENGLISH)

    self_parent = Issue(id="a", project_id="p", parent_id="a")
    with pytest.raises(DomainError, match="父需求不能是它自己"):
        validate_issue_relations(self_parent, [base], locale.CHINESE)

    missing_parent = Issue(id="a", project_id="p", parent_id="ghost")
    with pytest.raises(DomainError, match="父需求不存在或不属于当前项目：ghost"):
        validate_issue_relations(missing_parent, [base], locale.CHINESE)

    other_project_parent = Issue(id="z", project_id="other")
    with pytest.raises(DomainError):
        validate_issue_relations(Issue(id="a", project_id="p", parent_id="z"), [base, other_project_parent], locale.CHINESE)

    # a is parent of b, b is parent of c: c cannot be parent of a.
    parent_a = Issue(id="a", project_id="p", number=1)
    parent_b = Issue(id="b", project_id="p", number=2, parent_id="a")
    parent_c = Issue(id="c", project_id="p", number=3, parent_id="b")
    with pytest.raises(DomainError, match="不能把需求挂到它自己的子需求下面"):
        validate_issue_relations(Issue(id="a", project_id="p", parent_id="c"), [parent_a, parent_b, parent_c], locale.CHINESE)

    with pytest.raises(DomainError, match="需求不能依赖它自己"):
        validate_issue_relations(Issue(id="a", project_id="p", depends_on=["a"]), [base], locale.CHINESE)

    with pytest.raises(DomainError, match="前置需求不存在或不属于当前项目：ghost"):
        validate_issue_relations(Issue(id="a", project_id="p", depends_on=["ghost"]), [base], locale.CHINESE)

    # b depends on c, a depends on b, b parent-child... cycle through wait graph.
    cyc_b = Issue(id="b", project_id="p", number=2, depends_on=["a"])
    with pytest.raises(DomainError, match="依赖会形成循环等待：#1 → #2 → #1"):
        validate_issue_relations(Issue(id="a", project_id="p", number=1, depends_on=["b"]), [base, cyc_b], locale.CHINESE)

    # Parent waits for children, so a child waiting on its parent is a cycle: a waits b (child),
    # b depends on a.
    child_b = Issue(id="b", project_id="p", number=2, parent_id="a", depends_on=["a"])
    with pytest.raises(DomainError, match="依赖会形成循环等待：#1 → #2 → #1"):
        validate_issue_relations(Issue(id="a", project_id="p", number=1), [base, child_b], locale.CHINESE)

    # Existing stored parent cycle unrelated to edited issue shouldn't block forever (seen guard).
    stored_a = Issue(id="a", project_id="p", number=1, parent_id="b")
    stored_b = Issue(id="b", project_id="p", number=2, parent_id="a")
    validate_issue_relations(Issue(id="c", project_id="p", number=3), [stored_a, stored_b], locale.CHINESE)
    assert Issue(id="x", project_id="p").number == 0


def test_issue_wait_cycle_direct():
    from hhcortex.domain.issue import _issue_wait_cycle

    assert _issue_wait_cycle("", {}) == []
    by_id = {
        "a": Issue(id="a", depends_on=["b"]),
        "b": Issue(id="b", depends_on=["a"]),
    }
    assert _issue_wait_cycle("a", by_id) == ["a", "b", "a"]
    assert _issue_wait_cycle("missing", by_id) == []