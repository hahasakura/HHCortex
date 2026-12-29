"""Issue, image, attachment, deletion-state and dependency repository tests."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from hhcortex import repo
from hhcortex.domain import issue as issue_domain
from hhcortex.domain import models
from hhcortex.domain.user import DomainError
from hhcortex.locale import CHINESE
from hhcortex.repo import catalog as catalog_mod
from hhcortex.repo import issues as issues_mod


async def test_put_issue_defaults_workflow_without_overwriting_explicit_selection():
    st = await repo.open_test()
    try:
        issues = st.issues
        await issues.put_issue(
            models.Issue(
                id="gf-1",
                project_id="platform",
                source="gongfeng",
                title="bug",
                workflow_id=catalog_mod.REQUIREMENT_WORKFLOW_ID,
            )
        )
        await issues.put_issue(
            models.Issue(
                id="tapd-1",
                project_id="platform",
                source="tapd",
                title="story",
                workflow_id=catalog_mod.ISSUE_FIX_WORKFLOW_ID,
            )
        )
        await issues.put_issue(
            models.Issue(id="local-1", project_id="platform", title="local")
        )

        gf = await issues.issue("gf-1")
        assert gf.workflow_id == catalog_mod.REQUIREMENT_WORKFLOW_ID
        assert gf.kind == "issue"

        tapd = await issues.issue("tapd-1")
        assert tapd.workflow_id == catalog_mod.ISSUE_FIX_WORKFLOW_ID

        local = await issues.issue("local-1")
        assert local.workflow_id == catalog_mod.REQUIREMENT_WORKFLOW_ID
    finally:
        await st.close()


async def test_put_issue_classifies_tracker_closure_without_source_hint():
    st = await repo.open_test()
    try:
        issues = st.issues
        issue = models.Issue(
            id="gf-closed-task",
            project_id="platform",
            source="gongfeng",
            status="todo",
            external_ref=models.ExternalRef(source="gongfeng", external_state="opened"),
        )
        await issues.put_issue(issue)
        issue.status = "closed"
        issue.external_ref.external_state = "closed"
        await issues.put_issue(issue)

        got = await issues.issue(issue.id)
        assert got.status == "closed"
        assert got.close_source == "external"
    finally:
        await st.close()


async def test_put_issue_uses_project_default_requirement_workflow():
    st = await repo.open_test()
    try:
        issues = st.issues
        project_sop = "igtm-requirement-dev"
        await st.projects.put_project(
            models.Project(id="igtm", key="IGTM", name="igtm", workflow_id=project_sop)
        )

        await issues.put_issue(
            models.Issue(id="req-1", project_id="igtm", source="tapd", title="story")
        )
        req = await issues.issue("req-1")
        assert req.workflow_id == project_sop

        await issues.put_issue(
            models.Issue(id="req-2", project_id="igtm", title="local requirement")
        )
        req = await issues.issue("req-2")
        assert req.workflow_id == project_sop

        await issues.put_issue(
            models.Issue(id="bug-1", project_id="igtm", source="gongfeng", title="bug")
        )
        bug = await issues.issue("bug-1")
        assert bug.workflow_id == catalog_mod.ISSUE_FIX_WORKFLOW_ID
        assert bug.kind == "issue"

        await st.projects.put_project(
            models.Project(id="gslb", key="GSLB", name="GSLB")
        )
        await st.catalog.put_workflow(
            models.WorkflowDefinition(
                id="gslb-issue-fix", name="GSLB Issue", sandbox_profile_id="test-native"
            )
        )
        await issues.put_issue(
            models.Issue(id="bug-gslb", project_id="gslb", source="gongfeng", title="bug")
        )
        bug = await issues.issue("bug-gslb")
        assert bug.workflow_id == "gslb-issue-fix"

        await issues.put_issue(
            models.Issue(
                id="req-3",
                project_id="igtm",
                source="tapd",
                title="explicit",
                workflow_id="custom-flow",
            )
        )
        req = await issues.issue("req-3")
        assert req.workflow_id == "custom-flow"

        await st.projects.put_project(models.Project(id="bare", key="BARE", name="bare"))
        await issues.put_issue(
            models.Issue(id="req-4", project_id="bare", source="tapd", title="story")
        )
        req = await issues.issue("req-4")
        assert req.workflow_id == catalog_mod.REQUIREMENT_WORKFLOW_ID
    finally:
        await st.close()


async def test_put_issue_binds_generic_project_default_for_all_issues():
    st = await repo.open_test()
    try:
        issues = st.issues
        await st.projects.put_project(
            models.Project(
                id="newproj",
                key="NEW",
                name="new",
                workflow_id=catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID,
            )
        )
        await issues.put_issue(
            models.Issue(id="req-np", project_id="newproj", source="tapd", title="story")
        )
        req = await issues.issue("req-np")
        assert req.workflow_id == catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID

        await issues.put_issue(
            models.Issue(id="bug-np", project_id="newproj", source="gongfeng", title="bug")
        )
        bug = await issues.issue("bug-np")
        assert bug.workflow_id == catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        assert bug.kind == "issue"

        await st.catalog.put_workflow(
            models.WorkflowDefinition(
                id="newproj-issue-fix", name="Newproj fix", sandbox_profile_id="test-native"
            )
        )
        await issues.put_issue(
            models.Issue(
                id="bug-np-2", project_id="newproj", source="gongfeng", title="bug 2"
            )
        )
        bug = await issues.issue("bug-np-2")
        assert bug.workflow_id == "newproj-issue-fix"
    finally:
        await st.close()


async def test_put_issue_preserves_delivery_fields_on_sync_overwrite():
    st = await repo.open_test()
    try:
        issues = st.issues
        delivered_at = dt.datetime(2026, 1, 1, 12, 0, 0)
        await issues.put_issue(
            models.Issue(
                id="gf-5",
                project_id="platform",
                source="gongfeng",
                title="delivered",
                status="done",
                delivery_state="merged",
                delivery_mrurl="https://git.example.com/org/repo/merge_requests/5",
                delivery_mr_state="merged",
                delivery_updated_at=delivered_at,
                external_ref=models.ExternalRef(
                    source="gongfeng", external_iid=5, external_state="closed"
                ),
            )
        )
        await issues.put_issue(
            models.Issue(
                id="gf-5",
                project_id="platform",
                source="gongfeng",
                title="delivered",
                status="done",
                external_ref=models.ExternalRef(
                    source="gongfeng", external_iid=5, external_state="closed"
                ),
            )
        )
        got = await issues.issue("gf-5")
        assert got.delivery_state == "merged"
        assert got.delivery_mr_state == "merged"
    finally:
        await st.close()


def test_restore_tracker_binding_from_stable_id():
    issue = models.Issue()
    repo.restore_tracker_binding(issue, models.Issue(id="tapd-1010000000100001110"))
    assert repo.issue_bound_to_tracker(issue)
    assert issue.source == "tapd"
    assert issue.external_ref.external_id == "1010000000100001110"

    bound = models.Issue(
        source="tapd",
        external_ref=models.ExternalRef(
            source="tapd",
            external_id="keep-me",
            external_url="https://tapd.example.com/x",
        ),
    )
    wiped = models.Issue(id=bound.id)
    repo.restore_tracker_binding(wiped, bound)
    assert wiped.external_ref is not None
    assert wiped.external_ref.external_id == "keep-me"


def test_issue_deletion_state_add_task():
    for status, successful, blocked in (
        ("completed", True, False),
        ("succeeded", True, False),
        ("failed", False, False),
        ("cancelled", False, False),
        ("running", False, True),
        ("queued", False, True),
    ):
        state = issues_mod.IssueDeletionState()
        state.add_task("task-1", status)
        assert state.has_history is True
        assert state.successful is successful
        assert (state.block is not None) is blocked
        if blocked:
            assert state.block.code == "active"
            assert state.block.task_id == "task-1"
            assert state.block.run_id == ""
        assert state.run_ids == []


def test_issue_deletion_state_add_task_keeps_first_block():
    state = issues_mod.IssueDeletionState(
        block=issues_mod.IssueDeletionBlock(code="clarifying")
    )
    state.add_task("task-1", "running")
    assert state.block.code == "clarifying"


def test_issue_deletion_state_add_run():
    for run_status, successful, blocked in (
        ("succeeded", True, False),
        ("failed", False, False),
        ("running", False, True),
    ):
        state = issues_mod.IssueDeletionState()
        state.add_run("r", run_status, False)
        assert state.has_history is True
        assert state.successful is successful
        assert (state.block is not None) is blocked
        assert state.run_ids == ["r"]
        if blocked:
            assert state.block.code == "active"
            assert state.block.run_id == "r"

    state = issues_mod.IssueDeletionState()
    state.add_run("r", "failed", True)
    assert state.block is not None
    assert state.block.code == "active"


def test_issue_deletion_state_add_run_block_priority():
    state = issues_mod.IssueDeletionState()
    state.add_task("task-1", "running")
    state.add_run("run-1", "running", False)
    assert state.block.run_id == "run-1"
    assert state.block.task_id == ""
    state.add_run("run-2", "running", False)
    assert state.block.run_id == "run-1"
    assert state.run_ids == ["run-1", "run-2"]

    clarifying = issues_mod.IssueDeletionState(
        block=issues_mod.IssueDeletionBlock(code="clarifying")
    )
    clarifying.add_run("run-1", "running", False)
    assert clarifying.block.code == "clarifying"

    succeeded = issues_mod.IssueDeletionState(successful=True)
    succeeded.add_run("run-1", "failed", False)
    assert succeeded.successful is True


async def test_create_issue_with_images_rolls_back_on_image_write_failure():
    st = await repo.open_test()
    try:
        issues = st.issues
        issue = models.Issue(
            id="issue-images-rollback", project_id="platform", title="With images"
        )
        image = issues_mod.IssueImage(
            id="duplicate", name="image.png", media_type="image/png", data=b"\x01"
        )
        with pytest.raises(Exception):  # noqa: B017 - duplicate PK must fail
            await issues.create_issue_with_images(issue, [image, image])
        assert await issues.issue(issue.id) is None
        assert await issues.issue_images(issue.id) == []
    finally:
        await st.close()


async def test_issue_attachments_lifecycle_and_limits():
    st = await repo.open_test()
    try:
        issues = st.issues
        bad_issue = models.Issue(
            id="issue-att-rollback", project_id="platform", title="Rollback"
        )
        dup = issues_mod.IssueAttachment(
            id="dup-id",
            name="proto.html",
            kind=issues_mod.ISSUE_ATTACHMENT_KIND_HTML,
            media_type="text/html; charset=utf-8",
            size=6,
            data=b"<h1>Hi</h1>",
        )
        with pytest.raises(Exception):  # noqa: B017 - duplicate PK must fail
            await issues.create_issue_with_assets(bad_issue, [], [dup, dup])
        assert await issues.issue(bad_issue.id) is None
        assert await issues.issue_attachments(bad_issue.id) == []

        issue = models.Issue(
            id="issue-att-1", project_id="platform", title="Rich Requirement"
        )
        img = issues_mod.IssueImage(
            id="img-att-1", name="mock.png", media_type="image/png", data=b"\x89PNG\r\n\x1a\n"
        )
        md = issues_mod.IssueAttachment(
            id="att-md",
            name="spec.md",
            kind=issues_mod.ISSUE_ATTACHMENT_KIND_MARKDOWN,
            media_type="text/markdown; charset=utf-8",
            data=b"# Spec\n\nDetails",
        )
        html = issues_mod.IssueAttachment(
            id="att-html",
            name="proto.html",
            kind=issues_mod.ISSUE_ATTACHMENT_KIND_HTML,
            media_type="text/html; charset=utf-8",
            data=b"<!doctype html><h1>Proto</h1>",
        )
        await issues.create_issue_with_assets(issue, [img], [md, html])

        with_data = await issues.issue_images_with_data(issue.id)
        assert len(with_data) == 1
        assert with_data[0].data == img.data

        assert await issues.add_issue_attachments(issue.id, [], 10, 1024) == []

        meta = await issues.issue_attachments(issue.id)
        assert len(meta) == 2
        assert meta[0].id == "att-md"
        assert meta[0].kind == issues_mod.ISSUE_ATTACHMENT_KIND_MARKDOWN
        assert meta[0].size == len(md.data)
        assert meta[0].data == b""
        assert meta[1].id == "att-html"
        assert meta[1].kind == issues_mod.ISSUE_ATTACHMENT_KIND_HTML
        assert meta[1].data == b""

        full = await issues.issue_attachment(issue.id, "att-html")
        assert full is not None and full.data == html.data

        pdf = issues_mod.IssueAttachment(
            id="att-pdf",
            name="guide.pdf",
            kind=issues_mod.ISSUE_ATTACHMENT_KIND_FILE,
            media_type="application/pdf",
            data=b"%PDF-1.4",
        )
        with pytest.raises(issues_mod.IssueAttachmentCountLimitError):
            await issues.add_issue_attachments(issue.id, [pdf], 2, 1024)
        with pytest.raises(issues_mod.IssueAttachmentTotalLimitError):
            await issues.add_issue_attachments(issue.id, [pdf], 10, 10)

        added = await issues.add_issue_attachments(issue.id, [pdf], 10, 1024)
        assert len(added) == 1
        assert added[0].id == "att-pdf"

        copied = models.Issue(
            id="tapd-issue-att-1", project_id="platform", title="Rich Requirement"
        )
        await issues.put_issue_with_copied_images(copied, issue.id)
        copied_atts = await issues.issue_attachments(copied.id)
        assert len(copied_atts) == 3

        assert await issues.delete_issue_attachment(issue.id, "att-pdf") is True
        assert await issues.delete_issue_attachment(issue.id, "att-pdf") is False

        await issues.delete_issue(issue.id)
        assert await issues.issue_attachments(issue.id) == []
        still = await issues.issue_attachments_with_data(copied.id)
        assert len(still) == 3
    finally:
        await st.close()


async def test_put_issue_with_relations_checks_the_graph_the_save_before_it_wrote():
    st = await repo.open_test()
    try:
        issues = st.issues
        a = models.Issue(id="rel-a", project_id="platform", title="A", status="backlog")
        b = models.Issue(id="rel-b", project_id="platform", title="B", status="backlog")
        for issue in (a, b):
            await issues.put_issue(issue)

        entered = asyncio.Event()
        release = asyncio.Event()

        def validate(value, project_issues):
            return issue_domain.validate_issue_relations(
                value, project_issues, CHINESE
            )

        async def first_relate(value, project_issues):
            entered.set()
            await release.wait()
            validate(value, project_issues)

        async def second_relate(value, project_issues):
            validate(value, project_issues)

        a.depends_on = [b.id]
        first = asyncio.create_task(issues.put_issue_with_relations(a, [], [], first_relate))
        await asyncio.wait_for(entered.wait(), timeout=5)

        b.depends_on = [a.id]
        second = asyncio.create_task(
            issues.put_issue_with_relations(b, [], [], second_relate)
        )
        done, _ = await asyncio.wait({second}, timeout=0.1)
        assert not done, "the second save read the graph before the first one wrote"

        release.set()
        await first
        with pytest.raises(DomainError, match="循环等待"):
            await second

        stored = await issues.issue(b.id)
        assert stored.depends_on == []
    finally:
        await st.close()


async def _put_run_row(
    st: repo.MysqlStore,
    run_id: str,
    status: str,
    *,
    issue_id: str = "",
    active_node: bool = False,
):
    """Fixture that persists a run for tests."""
    nodes: dict[str, models.NodeRun] = {}
    if active_node:
        nodes["pending"] = models.NodeRun(node_id="pending", status="pending_input")
    await st.runs.put_run(
        models.Run(
            id=run_id,
            status=status,
            execution_context=models.TelemetryContext(issue_id=issue_id),
            nodes=nodes,
        )
    )


async def _delete_run_row(st: repo.MysqlStore, run_id: str):
    await st.runs.delete_run(run_id)


async def test_delete_issue_boundaries():
    st = await repo.open_test()
    try:
        issues = st.issues
        for status in (
            "idle",
            "closed",
            "analyzing",
            "running",
            "waiting",
            "queued",
            "succeeded",
            "completed",
            "done",
            "failed",
            "cancelled",
        ):
            issue_id = "delete-boundary-" + status
            issue = models.Issue(
                id=issue_id,
                project_id="platform",
                title="delete test",
                status="backlog",
                source="tapd",
            )
            if status == "done":
                issue.status = "done"
            if status == "closed":
                issue.status = "closed"
                issue.close_source = "manual"
            if status == "analyzing":
                issue.clarification.status = status
            await issues.put_issue(issue)
            await issues.put_comment(
                models.IssueComment(id=issue_id + "-comment", issue_id=issue_id, body="test")
            )

            if status in ("running", "waiting", "succeeded", "failed", "cancelled"):
                await _put_run_row(
                    st, issue_id + "-run", status, issue_id=issue_id
                )
            if status in ("queued", "completed", "failed", "cancelled"):
                await st.tasks.put_task(
                    models.Task(
                        id=issue_id + "-task",
                        issue_id=issue_id,
                        run_id=issue_id + "-run",
                        status=status,
                    )
                )

            states = await issues.issue_deletion_states([issue])
            state = states[issue_id]
            busy = status in ("analyzing", "queued", "running", "waiting")
            assert (state.block is not None) is busy
            assert state.requires_force() is (
                not busy and status not in ("idle", "closed")
            )

            if busy:
                block = state.block
                code = "clarifying" if status == "analyzing" else "active"
                assert block.code == code
                assert block.reason != ""
                if status in ("running", "waiting"):
                    assert block.run_id == issue_id + "-run"
                if status == "queued":
                    assert block.run_id == ""
                    assert block.task_id == issue_id + "-task"

            close_allowed = await issues.issue_closure_allowed([issue])
            assert close_allowed[issue_id] != busy

            if status in ("succeeded", "completed", "done"):
                with pytest.raises(issues_mod.IssueSucceededError):
                    await issues.delete_issue(issue_id)

            if state.requires_force():
                with pytest.raises(issues_mod.IssueForceRequiredError):
                    await issues.issue_deletion_runs(issue_id, issues_mod.IssueDeletionMode.NORMAL)

            mode = issues_mod.IssueDeletionMode.NORMAL
            if state.requires_force() or busy:
                mode = issues_mod.IssueDeletionMode.FORCE
            if busy:
                with pytest.raises(issues_mod.IssueBusyError):
                    await issues.issue_deletion_runs(issue_id, mode)
                assert await issues.issue(issue_id) is not None
                assert len(await issues.comments(issue_id)) == 1
                continue
            run_ids = await issues.issue_deletion_runs(issue_id, mode)
            if run_ids:
                with pytest.raises(ValueError, match="请先清理需求的历史运行记录"):
                    await issues.delete_issue_after_run_cleanup(issue_id, mode)
            for run_id in run_ids:
                await _delete_run_row(st, run_id)
            await issues.delete_issue_after_run_cleanup(issue_id, mode)

            assert await issues.issue(issue_id) is None
            assert await issues.comments(issue_id) == []
            assert await st.tasks.task(issue_id + "-task") is None
            with pytest.raises(issues_mod.IssueNotFoundError):
                await issues.delete_issue(issue_id)
            with pytest.raises(issues_mod.IssueNotFoundError):
                await issues.reserve_issue_dispatch(
                    models.Task(id=issue_id + "-task", issue_id=issue_id, status="queued")
                )
            await st.tasks.update_task_status(
                models.Task(id=issue_id + "-task", issue_id=issue_id, run_id=issue_id + "-run"),
                "completed",
            )
            assert await st.tasks.task(issue_id + "-task") is None
            await issues.put_issue(issue)
            assert await issues.comments(issue_id) == []
    finally:
        await st.close()


async def test_issue_deletion_states_history():
    st = await repo.open_test()
    try:
        issues = st.issues
        issue = models.Issue(
            id="delete-history", project_id="platform", status="closed", close_source="manual"
        )
        await issues.put_issue(issue)

        await _put_run_row(st, "delete-history-old", "succeeded")
        await st.tasks.put_task(
            models.Task(
                id="delete-history-task",
                issue_id=issue.id,
                run_id="delete-history-old",
                status="cancelled",
            )
        )
        await _put_run_row(
            st, "delete-history-latest", "failed", issue_id=issue.id
        )

        ids = await issues.issue_deletion_runs(issue.id, issues_mod.IssueDeletionMode.FORCE)
        assert len(ids) == 2
        with pytest.raises(issues_mod.IssueSucceededError):
            await issues.issue_deletion_runs(
                issue.id, issues_mod.IssueDeletionMode.UNSUCCESSFUL
            )

        await _put_run_row(
            st, "delete-history-active", "failed", issue_id=issue.id, active_node=True
        )
        states = await issues.issue_deletion_states([issue])
        assert states[issue.id].block.code == "active"
        assert states[issue.id].block.run_id == "delete-history-active"
        with pytest.raises(issues_mod.IssueBusyError):
            await issues.issue_deletion_runs(
                issue.id, issues_mod.IssueDeletionMode.FORCE
            )

        issue.clarification.status = "analyzing"
        states = await issues.issue_deletion_states([issue])
        assert states[issue.id].block.code == "clarifying"
        assert states[issue.id].block.run_id == ""
    finally:
        await st.close()