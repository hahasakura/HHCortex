"""Additional domain behaviour tests.

Focuses on scenarios not represented in the existing ``test_domain_*.py`` modules:

- Effective SOP bindings, normalization, lookup, project resolution and playbook wrapping/picking.
- Conflict-block extraction, skill/file-reference validation branches, schedule-job dispatch workflow helpers, SOP lane labels, and SOP binding inheritance branches.
- TAPD metrics-only issue assertions and the delivery MR / sandbox migration coverage already mirrored in the dedicated domain test modules.

All tests are pure in-process/fake filesystem (``tmp_path``); no network,
MySQL or Docker is used and behavior is portable on win32.
"""

from __future__ import annotations

import pytest

from hhcortex.domain import assets, conflict_blocks, constants, workflow
from hhcortex.domain.models import (
    Issue,
    IssueSOPBinding,
    Project,
    ScheduleJob,
    SkillFileRef,
    SOPPlaybook,
)
from hhcortex.domain.user import DomainError


def test_effective_sop_bindings_falls_back_to_workflow_id():
    issue = Issue(id="iss", workflow_id="wf-backend", assignee_user_id=9)
    got = workflow.issue_effective_sop_bindings(issue)
    assert len(got) == 1
    assert got[0].workflow_id == "wf-backend"
    assert got[0].assignee_user_id == 9


def test_normalize_sop_bindings_keeps_order_and_unique_workflows():
    got = workflow.normalize_sop_bindings(
        [
            IssueSOPBinding(workflow_id="design", order=20, assignee_user_id=2),
            IssueSOPBinding(
                workflow_id="backend",
                order=10,
                assignee_user_id=2,
                handoff=["prd.md", ""],
            ),
            IssueSOPBinding(workflow_id="backend", order=99),
            IssueSOPBinding(workflow_id="  "),
        ]
    )
    assert len(got) == 2
    assert got[0].workflow_id == "backend"
    assert got[0].order == 1
    assert got[0].assignee_user_id == 2
    assert got[1].workflow_id == "design"
    assert got[1].order == 2
    assert got[0].handoff == ["prd.md"]


def test_sop_binding_for_workflow():
    issue = Issue(sop_bindings=[IssueSOPBinding(workflow_id="wf-fe", assignee_user_id=3)])
    got, ok = workflow.issue_sop_binding_for_workflow(issue, "wf-fe")
    assert ok and got.assignee_user_id == 3
    _, ok = workflow.issue_sop_binding_for_workflow(issue, "wf-be")
    assert not ok


def test_resolve_sop_bindings_follows_bound_workflow():
    project = Project(
        id="p",
        workflow_id="wf-old",
        sop_bindings=[
            IssueSOPBinding(workflow_id="wf-product", order=1),
            IssueSOPBinding(workflow_id="wf-backend", order=2, assignee_user_id=4),
        ],
    )
    issue = Issue(
        id="iss",
        project_id="p",
        kind="requirement",
        workflow_id="wf-old",
        assignee_user_id=9,
    )
    got = workflow.resolve_sop_bindings(issue, project)
    assert len(got) == 1
    assert got[0].workflow_id == "wf-old"
    assert got[0].assignee_user_id == 9

    issue.sop_bindings = [IssueSOPBinding(workflow_id="wf-design")]
    got = workflow.resolve_sop_bindings(issue, project)
    assert len(got) == 1
    assert got[0].workflow_id == "wf-design"

    bug = Issue(id="bug", kind="issue", source="gongfeng", workflow_id="wf-fix")
    got = workflow.resolve_sop_bindings(bug, project)
    assert len(got) == 1
    assert got[0].workflow_id == "wf-fix"


def test_playbooks_wrap_legacy_bindings_and_pick_named():
    legacy = Project(
        id="p",
        workflow_id="wf-old",
        sop_bindings=[
            IssueSOPBinding(workflow_id="wf-product", order=1),
            IssueSOPBinding(workflow_id="wf-backend", order=2),
        ],
    )
    books = workflow.project_playbooks(legacy)
    assert len(books) == 1
    assert books[0].id == "default"
    assert books[0].default
    assert len(books[0].bindings) == 2

    project = Project(
        id="p",
        sop_playbooks=[
            SOPPlaybook(
                id="full",
                name="完整需求",
                default=True,
                bindings=[
                    IssueSOPBinding(workflow_id="wf-product"),
                    IssueSOPBinding(workflow_id="wf-frontend"),
                    IssueSOPBinding(workflow_id="wf-backend"),
                ],
            ),
            SOPPlaybook(id="be", name="仅后端", bindings=[IssueSOPBinding(workflow_id="wf-backend")]),
        ],
    )
    issue = Issue(
        id="iss",
        project_id="p",
        kind="requirement",
        workflow_id="wf-backend",
        playbook_id="be",
    )
    got = workflow.resolve_sop_bindings(issue, project)
    assert len(got) == 1
    assert got[0].workflow_id == "wf-backend"

    issue.playbook_id = ""
    issue.workflow_id = "wf-frontend"
    got = workflow.resolve_sop_bindings(issue, project)
    assert len(got) == 1
    assert got[0].workflow_id == "wf-frontend"


def test_domain_cases_sop_binding_inheritance_branches():
    issue = Issue(workflow_id=" legacy ", assignee_user_id=7)
    got = workflow.issue_effective_sop_bindings(issue)
    assert len(got) == 1
    assert got[0].workflow_id == "legacy"
    assert got[0].assignee_user_id == 7

    issue.sop_bindings = [
        IssueSOPBinding(workflow_id="b", order=2),
        IssueSOPBinding(workflow_id="a", order=1, depends_on=["missing", "sop-b"]),
    ]
    got = workflow.issue_effective_sop_bindings(issue)
    assert len(got) == 2
    assert got[0].workflow_id == "a"
    assert got[0].depends_on == ["sop-b"]

    project = Project(workflow_id="project-wf")
    got = workflow.project_effective_sop_bindings(project)
    assert len(got) == 1
    assert got[0].workflow_id == "project-wf"

    binding, ok = workflow.resolve_sop_binding(issue, project, "b")
    assert ok and binding.workflow_id == "b"
    _, ok = workflow.resolve_sop_binding(issue, project, "")
    assert not ok

    books = workflow.normalize_sop_playbooks(
        [
            SOPPlaybook(name=""),
            SOPPlaybook(id="x", default=True),
            SOPPlaybook(id="x", default=True),
        ]
    )
    assert len(books) == 2
    assert books[1].default
    assert books[0].name != ""
    assert not books[0].default


def test_extract_conflict_blocks_skips_missing_and_binary_and_clips_malformed(tmp_path):
    content = "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> main\n"
    (tmp_path / "conflict.txt").write_bytes(content.encode("utf-8"))
    (tmp_path / "binary").write_bytes(b"\x00\x01")
    blocks = conflict_blocks.extract_conflict_blocks(
        str(tmp_path), ["missing", "binary", "conflict.txt"]
    )
    assert len(blocks) == 1
    assert blocks[0].ours == "ours"
    assert blocks[0].theirs == "theirs"

    lines = ["x" * 50 for _ in range(45)]
    malformed = (
        "<<<<<<< one\n"
        + "\n".join(lines)
        + "\n=======\ntheirs\n<<<<<<< nested\nours2\n=======\ntheirs2\n>>>>>>> end"
    )
    got = conflict_blocks.parse_conflict_markers("f", malformed.encode("utf-8"), 1)
    assert len(got) == 1
    assert "截断" in got[0].ours


def test_asset_validation_branches():
    with pytest.raises(DomainError):
        assets.validate_skill_file_refs(
            [SkillFileRef(path="x", size=constants.SkillFileMaxBytes + 1)]
        )
    for path in ("", ".", "/abs", "C:x", "a//b", "a/../b"):
        with pytest.raises(DomainError):
            assets.validate_relative_file_path(path)
    assets.validate_skill_file_refs([SkillFileRef(path="dir/a", size=2)])
    assert assets.normalize_skill_file_mode(0) == 0o644
    assert assets.normalize_skill_file_mode(0o1755) == 0o755


def test_schedule_job_resolve_and_dispatch_helpers():
    job = ScheduleJob(workflow_id="default", use_issue_workflow=True)
    assert workflow.schedule_job_resolve_workflow(job, Issue(workflow_id=" issue ")) == "issue"
    assert workflow.schedule_job_dispatches_sop(job)
    assert workflow.schedule_job_dispatch_limit(job) == workflow.MaxScheduleDispatch
    no_workflow = ScheduleJob(workflow_id=" ")
    assert not workflow.schedule_job_dispatches_sop(no_workflow)
    assert workflow.schedule_job_dispatch_limit(ScheduleJob(max_dispatch=3)) == 3
    assert workflow.schedule_job_dispatch_limit(ScheduleJob(max_dispatch=99)) == workflow.MaxScheduleDispatch


def test_sop_lane_labels_and_normalization():
    labels = {
        "product": "产品",
        "frontend": "前端",
        "backend": "后端",
        "design": "设计",
        "repair": "修复",
        "other": "其他",
    }
    for lane, label in labels.items():
        assert workflow.sop_lane_label(lane) == label
    assert workflow.sop_lane_label("prd") == "产品"
    assert workflow.sop_lane_label("uiux") == "设计"
    assert workflow.sop_lane_label("bugfix") == "修复"
    for lane in ("product", "front", "back", "uiux", "bugfix", "other"):
        assert workflow.sop_lane_label(lane) != ""
        assert workflow.normalize_sop_lane(lane) in labels