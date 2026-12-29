"""SOP (child LOOP) node tests."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from collections.abc import Callable

import pytest
from test_sandbox_support import FakeSandboxManager

from hhcortex import repo as repo_mod
from hhcortex.domain.models import (
    Artifact,
    ArtifactContract,
    Issue,
    Run,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.domain.run_eval import terminal_run_status
from hhcortex.engine import Engine
from hhcortex.engine.sop_node import import_child_artifacts

SANDBOX_PROFILE_ID = "test-native"


async def _open_store(tmp_path):
    return await repo_mod.open_test(tmp_path / "hhcortex.db")


def _engine(store, root) -> Engine:
    return Engine(store, FakeSandboxManager(str(root)))


async def _close_engine(engine: Engine) -> None:
    with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
        await asyncio.wait_for(engine.drain(), timeout=2.0)
    tasks = [
        task
        for task in list(getattr(engine, "_scheduler_tasks", ()) or ())
        if not task.done()
    ]
    if tasks:
        with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=2.0
            )


async def _cleanup(store, engines: list[Engine]) -> None:
    for engine in engines:
        await _close_engine(engine)
    await store.close()


async def _wait_run(
    store,
    run_id: str,
    predicate: Callable[[Run], bool],
    *,
    timeout: float = 5.0,
    label: str = "",
) -> Run:
    deadline = asyncio.get_running_loop().time() + timeout
    last: Run | None = None
    while asyncio.get_running_loop().time() < deadline:
        current = await store.runs.run_state(run_id)
        if current is not None:
            last = current
            if predicate(current):
                return current
        await asyncio.sleep(0.02)
    nodes = [
        (key, value.status, getattr(value, "error", ""))
        for key, value in ((last.nodes or {}) if last is not None else {}).items()
    ]
    raise AssertionError(
        "run %s did not reach %s state: status=%r nodes=%r"
        % (run_id, label or "expected", getattr(last, "status", None), nodes)
    )


async def _child_runs_of(store, parent_id: str) -> int:
    count = 0
    for run in await store.runs.runs():
        if (run.execution_context.parent_run_id or "") == parent_id:
            count += 1
    return count


async def _child_running(
    store,
    parent_id: str,
    *,
    node_id: str = "sub",
    child_node_id: str = "wait",
    timeout: float = 5.0,
) -> str:
    deadline = asyncio.get_running_loop().time() + timeout
    last_child_id = ""
    while asyncio.get_running_loop().time() < deadline:
        parent = await store.runs.run_state(parent_id)
        nr = (parent.nodes or {}).get(node_id) if parent is not None else None
        child_id = (getattr(nr, "child_run_id", "") or "").strip()
        if child_id:
            last_child_id = child_id
            child = await store.runs.run_state(child_id)
            cn = (
                (child.nodes or {}).get(child_node_id)
                if child is not None
                else None
            )
            if cn is not None and cn.status == "running":
                return child_id
        await asyncio.sleep(0.02)
    raise AssertionError(
        "child node %s/%s did not start running (last child=%s)"
        % (node_id, child_node_id, last_child_id)
    )


def _wait_command(marker) -> str:
    return "while [ ! -e " + str(marker) + " ]; do sleep 0.05; done"


def _sop_artifact_workflows() -> tuple[WorkflowDefinition, WorkflowDefinition]:
    child = WorkflowDefinition(
        id="child-prd",
        name="Child PRD",
        sandbox_profile_id=SANDBOX_PROFILE_ID,
        nodes=[
            WorkflowNode(
                id="write",
                name="Write",
                type="script",
                script_language="shell",
                script="printf '# PRD\\nready\\n' > prd.md",
                max_attempts=1,
                artifact_outputs=[
                    ArtifactContract(
                        name="test-branch-merge", path="prd.md", required=True
                    )
                ],
            )
        ],
    )
    parent = WorkflowDefinition(
        id="req-flow",
        name="Requirement flow",
        sandbox_profile_id=SANDBOX_PROFILE_ID,
        nodes=[
            WorkflowNode(
                id="prd-sop",
                name="产品 LOOP",
                type="sop",
                sop_workflow_id=child.id,
                max_attempts=2,
                artifact_outputs=[
                    ArtifactContract(
                        name="test-branch-merge", path="prd.md", required=True
                    )
                ],
            ),
            WorkflowNode(
                id="use",
                name="Use",
                type="script",
                script_language="shell",
                script="test -f .agentflow/inputs/prd-sop/test-branch-merge.md",
                max_attempts=1,
            ),
        ],
        edges=[
            WorkflowEdge(id="e1", source="prd-sop", target="use", when="success")
        ],
    )
    return child, parent


async def _start_sop_artifact_handoff(store, engine: Engine) -> Run:
    child, parent = _sop_artifact_workflows()
    await store.catalog.put_workflow(child)
    await store.catalog.put_workflow(parent)
    return await engine.start(parent.id, "做徽章")


async def test_sop_node_runs_child_and_hands_off_artifacts(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        run = await _start_sop_artifact_handoff(store, engine)
        await _wait_run(store, run.id, lambda r: r.status == "succeeded", label="succeeded")
        finished = await store.runs.run(run.id)
        assert finished is not None
        sop_node = (finished.nodes or {}).get("prd-sop")
        assert sop_node is not None
        assert (
            sop_node.status == "succeeded"
            and (sop_node.child_run_id or "").strip() != ""
        ), "sop node=%r" % (sop_node,)
        use_node = (finished.nodes or {}).get("use")
        assert use_node is not None and use_node.status == "succeeded", (
            "downstream node=%r" % (use_node,)
        )
        for artifact in finished.artifacts or []:
            if (
                artifact.node_id == "prd-sop"
                and artifact.name == "test-branch-merge"
                and "ready" in (artifact.content or "")
            ):
                assert len(artifact.id) <= 64, (
                    "imported artifact ID exceeds run_artifacts.id width: %r"
                    % (artifact.id,)
                )
                return
        raise AssertionError(
            "parent did not inherit child artifact: %r" % (finished.artifacts,)
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_node_artifact_write_failure_keeps_successful_child(
    tmp_path,
) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        from sqlalchemy import text

        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER reject_import BEFORE INSERT ON run_artifacts "
                    "WHEN NEW.node_id = 'prd-sop' BEGIN "
                    "SELECT RAISE(ABORT, 'artifact write rejected'); END"
                )
            )
        run = await _start_sop_artifact_handoff(store, engine)
        finished = await _wait_run(store, run.id, lambda r: r.status == "failed", label="failed")
        node = (finished.nodes or {}).get("prd-sop")
        assert node is not None
        assert (
            node.status == "failed"
            and node.attempt == 1
            and "artifact write rejected" in (node.error or "")
        ), "sop node did not report the first attempt's write error: %r" % (node,)
        child = await store.runs.run_state(node.child_run_id)
        assert child is not None and child.status == "succeeded", (
            "parent did not retain its only successful child: %r (%s)"
            % (node.child_run_id, getattr(child, "status", None))
        )
        assert await _child_runs_of(store, run.id) == 1
        page = await store.runs.query_run_telemetry(
            run.id,
            "prd-sop",
            "",
            0,
            0,
            after_set=False,
            before_set=False,
            limit=200,
        )
        for event in page.events:
            assert event.name != "artifact.published", (
                "rolled back artifact was reported as published: %r" % (event,)
            )
    finally:
        await _cleanup(store, [engine])


async def test_sop_child_success_does_not_deliver_parent_issue(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        issue = Issue(
            id="issue-sop-child",
            project_id="p",
            title="t",
            status="todo",
            kind="requirement",
        )
        await store.issues.put_issue(issue)
        child = WorkflowDefinition(
            id="child-ok",
            name="Child",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="ok",
                    name="OK",
                    type="script",
                    script_language="shell",
                    script="true",
                    max_attempts=1,
                )
            ],
        )
        parent = WorkflowDefinition(
            id="parent-fails",
            name="Parent",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="sub",
                    name="Sub",
                    type="sop",
                    sop_workflow_id=child.id,
                    max_attempts=1,
                ),
                WorkflowNode(
                    id="boom",
                    name="Boom",
                    type="script",
                    script_language="shell",
                    script="exit 1",
                    max_attempts=1,
                ),
            ],
            edges=[
                WorkflowEdge(id="e1", source="sub", target="boom", when="success")
            ],
        )
        for wf in (child, parent):
            await store.catalog.put_workflow(wf)
        run = await engine.start_with_repositories_context(
            parent.id, "x", None, TelemetryContext(issue_id=issue.id)
        )
        finished = await _wait_run(store, run.id, lambda r: r.status == "failed", label="failed")
        sub = (finished.nodes or {}).get("sub")
        assert sub is not None
        child_run = await store.runs.run(sub.child_run_id)
        assert child_run is not None and child_run.status == "succeeded", (
            "child run status = %s" % (getattr(child_run, "status", None),)
        )
        got = await store.issues.issue(issue.id)
        assert got is not None
        assert got.delivery_state != "merged" and got.status != "done", (
            "child success delivered the issue: status=%s delivery=%s"
            % (got.status, got.delivery_state)
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_node_reattaches_child_after_drain(tmp_path) -> None:
    store = await _open_store(tmp_path)
    marker = tmp_path / "go"
    child = WorkflowDefinition(
        id="slow-child",
        name="Slow child",
        sandbox_profile_id=SANDBOX_PROFILE_ID,
        nodes=[
            WorkflowNode(
                id="wait",
                name="Wait",
                type="command",
                command=_wait_command(marker),
                max_attempts=3,
            )
        ],
    )
    parent = WorkflowDefinition(
        id="parent-drain",
        name="Parent",
        sandbox_profile_id=SANDBOX_PROFILE_ID,
        nodes=[
            WorkflowNode(
                id="sub",
                name="Sub",
                type="sop",
                sop_workflow_id=child.id,
                max_attempts=3,
            )
        ],
    )
    for wf in (child, parent):
        await store.catalog.put_workflow(wf)
    root = tmp_path / "shared-root"
    engine_a = _engine(store, root)
    engine_a.configure_execution("worker-a", "shared-host", dt.timedelta(seconds=2), True)
    engine_b = _engine(store, root)
    engine_b.configure_execution("worker-b", "shared-host", dt.timedelta(seconds=2), True)
    try:
        run = await engine_a.start(parent.id, "")
        child_id = await _child_running(store, run.id)
        await asyncio.wait_for(engine_a.drain(), timeout=3.0)
        child_state = await store.runs.run_state(child_id)
        assert child_state is not None
        assert child_state.status != "cancelled" and not child_state.cancel_requested, (
            "drain cancelled the child LOOP: %s" % (child_state.status,)
        )

        claimed = await engine_b.resume_interrupted_runs()
        assert len(claimed) == 2, "claimed %r" % (claimed,)
        marker.write_text("", encoding="utf-8")
        got = await _wait_run(
            store, run.id, lambda r: r.status == "succeeded", label="succeeded"
        )
        sub = (got.nodes or {}).get("sub")
        assert sub is not None
        assert sub.child_run_id == child_id, (
            "parent started a new child %s instead of %s"
            % (sub.child_run_id, child_id)
        )
        children = await _child_runs_of(store, run.id)
        assert children == 1, "child runs = %d, want 1" % (children,)
        page = await store.runs.query_run_telemetry(
            run.id,
            "sub",
            "",
            0,
            0,
            after_set=False,
            before_set=False,
            limit=200,
        )
        assert any(event.name == "sop.child.reattached" for event in page.events), (
            "reattaching the child must be visible in the parent trace: %r"
            % (list(page.events),)
        )
    finally:
        await _cleanup(store, [engine_a, engine_b])


async def test_sop_node_pause_cascades_and_reuses_finished_child(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        marker = tmp_path / "go"
        child = WorkflowDefinition(
            id="pause-child",
            name="Child",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="wait",
                    name="Wait",
                    type="command",
                    command=_wait_command(marker),
                    max_attempts=1,
                )
            ],
        )
        parent = WorkflowDefinition(
            id="pause-parent",
            name="Parent",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="sub",
                    name="Sub",
                    type="sop",
                    sop_workflow_id=child.id,
                    max_attempts=1,
                )
            ],
        )
        for wf in (child, parent):
            await store.catalog.put_workflow(wf)
        run = await engine.start(parent.id, "")
        child_id = await _child_running(store, run.id)
        await engine.pause(run.id)
        await _wait_run(
            store,
            run.id,
            lambda r: r.status == "waiting" and r.pause_requested,
            label="paused parent",
        )
        await _wait_run(
            store,
            child_id,
            lambda r: r.status == "waiting" and r.pause_requested,
            label="paused child",
        )

        # The operator continues only the child; it finishes while the parent is still paused.
        await engine.resume_paused(child_id, "")
        marker.write_text("", encoding="utf-8")
        await _wait_run(
            store, child_id, lambda r: r.status == "succeeded", label="succeeded child"
        )
        parent_state = await store.runs.run_state(run.id)
        assert parent_state is not None and parent_state.status == "waiting", (
            "parent status = %s, want still paused"
            % (getattr(parent_state, "status", None),)
        )
        await engine.resume_paused(run.id, "")
        got = await _wait_run(
            store, run.id, lambda r: r.status == "succeeded", label="succeeded parent"
        )
        sub = (got.nodes or {}).get("sub")
        assert sub is not None
        children = await _child_runs_of(store, run.id)
        assert sub.child_run_id == child_id and children == 1, (
            "parent restarted the finished child: node child=%s runs=%d"
            % (sub.child_run_id, children)
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_node_repointed_while_paused_starts_new_child(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        marker = tmp_path / "go"
        old_child = WorkflowDefinition(
            id="old-child",
            name="Old",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="wait",
                    name="Wait",
                    type="command",
                    command=_wait_command(marker),
                    max_attempts=1,
                )
            ],
        )
        new_child = WorkflowDefinition(
            id="new-child",
            name="New",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="ok",
                    name="OK",
                    type="command",
                    command="true",
                    max_attempts=1,
                )
            ],
        )
        parent = WorkflowDefinition(
            id="repoint-parent",
            name="Parent",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="sub",
                    name="Sub",
                    type="sop",
                    sop_workflow_id=old_child.id,
                    max_attempts=1,
                )
            ],
        )
        for wf in (old_child, new_child, parent):
            await store.catalog.put_workflow(wf)
        run = await engine.start(parent.id, "")
        old_id = await _child_running(store, run.id)
        await engine.pause(run.id)
        await _wait_run(
            store,
            old_id,
            lambda r: r.status == "waiting" and r.pause_requested,
            label="paused old child",
        )
        await _wait_run(
            store,
            run.id,
            lambda r: r.status == "waiting",
            label="paused parent",
        )
        await engine.resume_paused(old_id, "")
        marker.write_text("", encoding="utf-8")
        await _wait_run(
            store, old_id, lambda r: r.status == "succeeded", label="succeeded old child"
        )

        wf = await store.catalog.workflow(parent.id)
        assert wf is not None
        wf.nodes[0].sop_workflow_id = new_child.id
        await store.catalog.put_workflow(wf)
        await engine.refresh_run_sop(run.id)
        await engine.resume_paused(run.id, "")
        got = await _wait_run(
            store,
            run.id,
            lambda r: terminal_run_status(r.status),
            label="terminal parent",
        )
        assert got.status == "succeeded", "parent = %s" % (got.status,)
        sub = (got.nodes or {}).get("sub")
        assert sub is not None
        child = await store.runs.run_state(sub.child_run_id)
        assert child is not None
        assert child.id != old_id and child.workflow_id == new_child.id, (
            "parent reused the old LOOP's child %s (workflow %s)"
            % (child.id, child.workflow_id)
        )
    finally:
        await _cleanup(store, [engine])


async def _pause_parent_then(tmp_path, cancel_instead: bool) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        marker = tmp_path / "go"
        child = WorkflowDefinition(
            id="resume-child",
            name="Child",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="wait",
                    name="Wait",
                    type="command",
                    command=_wait_command(marker),
                    max_attempts=1,
                )
            ],
        )
        parent = WorkflowDefinition(
            id="resume-parent",
            name="Parent",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="sub",
                    name="Sub",
                    type="sop",
                    sop_workflow_id=child.id,
                    max_attempts=1,
                )
            ],
        )
        for wf in (child, parent):
            await store.catalog.put_workflow(wf)
        run = await engine.start(parent.id, "")
        child_id = await _child_running(store, run.id)
        await engine.pause(run.id)
        await _wait_run(
            store,
            child_id,
            lambda r: r.status == "waiting" and r.pause_requested,
            label="paused child",
        )
        await _wait_run(
            store,
            run.id,
            lambda r: r.status == "waiting",
            label="paused parent",
        )
        if cancel_instead:
            await engine.cancel(run.id)
            await _wait_run(
                store, child_id, lambda r: r.status == "cancelled", label="cancelled child"
            )
            return
        await engine.resume_paused(run.id, "")
        await _wait_run(
            store, child_id, lambda r: r.status == "running", label="running child"
        )
        marker.write_text("", encoding="utf-8")
        got = await _wait_run(
            store, run.id, lambda r: r.status == "succeeded", label="succeeded parent"
        )
        sub = (got.nodes or {}).get("sub")
        assert sub is not None
        children = await _child_runs_of(store, run.id)
        assert sub.child_run_id == child_id and children == 1, (
            "child=%s runs=%d" % (sub.child_run_id, children)
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_node_resume_parent_resumes_paused_child(tmp_path) -> None:
    await _pause_parent_then(tmp_path, False)


async def test_sop_node_cancel_paused_parent_cancels_child(tmp_path) -> None:
    await _pause_parent_then(tmp_path, True)


async def test_sop_child_retry_resumes_failed_parent(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        marker = tmp_path / "ok"
        child = WorkflowDefinition(
            id="flaky-child",
            name="Child",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="check",
                    name="Check",
                    type="command",
                    command="test -e " + str(marker),
                    max_attempts=1,
                )
            ],
        )
        parent = WorkflowDefinition(
            id="flaky-parent",
            name="Parent",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="sub",
                    name="Sub",
                    type="sop",
                    sop_workflow_id=child.id,
                    max_attempts=1,
                ),
                WorkflowNode(
                    id="after",
                    name="After",
                    type="command",
                    command="true",
                    max_attempts=1,
                ),
            ],
            edges=[
                WorkflowEdge(id="e1", source="sub", target="after", when="success")
            ],
        )
        for wf in (child, parent):
            await store.catalog.put_workflow(wf)
        run = await engine.start(parent.id, "")
        failed = await _wait_run(
            store, run.id, lambda r: r.status == "failed", label="failed parent"
        )
        sub = (failed.nodes or {}).get("sub")
        assert sub is not None
        child_id = sub.child_run_id
        child_state = await store.runs.run_state(child_id)
        assert child_state is not None
        assert child_state.status == "failed", "child status = %s" % (
            child_state.status,
        )
        marker.write_text("", encoding="utf-8")
        await engine.retry(child_id, "check", "", "")
        got = await _wait_run(
            store, run.id, lambda r: r.status == "succeeded", label="succeeded parent"
        )
        sub = (got.nodes or {}).get("sub")
        assert sub is not None
        children = await _child_runs_of(store, run.id)
        assert sub.child_run_id == child_id and children == 1, (
            "child=%s runs=%d" % (sub.child_run_id, children)
        )
        after = (got.nodes or {}).get("after")
        assert after is not None and after.status == "succeeded", (
            "downstream = %r" % (after,)
        )
    finally:
        await _cleanup(store, [engine])


async def _start_paused_parent_with_child(
    store,
    engine: Engine,
    tmp_path,
    prefix: str,
    before: bool,
) -> tuple[str, str, str]:
    marker = tmp_path / "go"
    child = WorkflowDefinition(
        id=prefix + "-child",
        name="Child",
        sandbox_profile_id=SANDBOX_PROFILE_ID,
        nodes=[
            WorkflowNode(
                id="wait",
                name="Wait",
                type="command",
                command=_wait_command(marker),
                max_attempts=1,
            )
        ],
    )
    parent = WorkflowDefinition(
        id=prefix + "-parent",
        name="Parent",
        sandbox_profile_id=SANDBOX_PROFILE_ID,
        nodes=[
            WorkflowNode(
                id="sub",
                name="Sub",
                type="sop",
                sop_workflow_id=child.id,
                max_attempts=1,
            )
        ],
    )
    if before:
        parent.nodes = [
            WorkflowNode(
                id="first",
                name="First",
                type="command",
                command="true",
                max_attempts=1,
            )
        ] + list(parent.nodes)
        parent.edges = [
            WorkflowEdge(id="e1", source="first", target="sub", when="success")
        ]
    for wf in (child, parent):
        await store.catalog.put_workflow(wf)
    run = await engine.start(parent.id, "")
    child_id = await _child_running(store, run.id)
    await engine.pause(run.id)
    await _wait_run(
        store,
        child_id,
        lambda r: r.status == "waiting" and r.pause_requested,
        label="paused child",
    )
    await _wait_run(
        store, run.id, lambda r: r.status == "waiting", label="paused parent"
    )
    return run.id, child_id, str(marker)


async def test_sop_node_follows_cancelled_child_on_resume(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        parent_id, child_id, _marker = await _start_paused_parent_with_child(
            store, engine, tmp_path, "cancelled", False
        )
        await engine.cancel(child_id)
        await _wait_run(
            store, child_id, lambda r: r.status == "cancelled", label="cancelled child"
        )
        await engine.resume_paused(parent_id, "")
        got = await _wait_run(
            store,
            parent_id,
            lambda r: terminal_run_status(r.status),
            label="terminal parent",
        )
        children = await _child_runs_of(store, parent_id)
        assert got.status == "failed" and children == 1, (
            "parent=%s children=%d, want failed with the one cancelled child"
            % (got.status, children)
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_retry_earlier_node_cancels_live_child(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        parent_id, old_child, marker = await _start_paused_parent_with_child(
            store, engine, tmp_path, "orphan", True
        )
        await engine.retry(parent_id, "first", "", "")
        await _wait_run(
            store,
            old_child,
            lambda r: r.status == "cancelled",
            label="cancelled old child",
        )
        with open(marker, "w", encoding="utf-8"):
            pass
        got = await _wait_run(
            store,
            parent_id,
            lambda r: terminal_run_status(r.status),
            label="terminal parent",
        )
        sub = (got.nodes or {}).get("sub")
        assert sub is not None
        assert got.status == "succeeded" and sub.child_run_id != old_child, (
            "parent=%s child=%s" % (got.status, sub.child_run_id)
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_child_pass_resumes_failed_parent(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        child = WorkflowDefinition(
            id="pass-child",
            name="Child",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="check",
                    name="Check",
                    type="command",
                    command="false",
                    max_attempts=1,
                )
            ],
        )
        parent = WorkflowDefinition(
            id="pass-parent",
            name="Parent",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="sub",
                    name="Sub",
                    type="sop",
                    sop_workflow_id=child.id,
                    max_attempts=1,
                ),
                WorkflowNode(
                    id="after",
                    name="After",
                    type="command",
                    command="true",
                    max_attempts=1,
                ),
            ],
            edges=[
                WorkflowEdge(id="e1", source="sub", target="after", when="success")
            ],
        )
        for wf in (child, parent):
            await store.catalog.put_workflow(wf)
        run = await engine.start(parent.id, "")
        failed = await _wait_run(
            store, run.id, lambda r: r.status == "failed", label="failed parent"
        )
        sub = (failed.nodes or {}).get("sub")
        assert sub is not None
        child_id = sub.child_run_id
        await _wait_run(
            store, child_id, lambda r: r.status == "failed", label="failed child"
        )
        await engine.pass_(child_id, "check", "")
        got = await _wait_run(
            store, run.id, lambda r: r.status == "succeeded", label="succeeded parent"
        )
        sub = (got.nodes or {}).get("sub")
        after = (got.nodes or {}).get("after")
        children = await _child_runs_of(store, run.id)
        assert sub is not None and after is not None
        assert (
            sub.child_run_id == child_id
            and children == 1
            and after.status == "succeeded"
        ), "child=%s runs=%d after=%s" % (
            sub.child_run_id,
            children,
            after.status,
        )
    finally:
        await _cleanup(store, [engine])


async def test_sop_node_rejects_self_reference(tmp_path) -> None:
    store = await _open_store(tmp_path)
    engine = _engine(store, tmp_path / "sandbox")
    try:
        wf = WorkflowDefinition(
            id="loop",
            name="Loop",
            sandbox_profile_id=SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="self",
                    name="Self",
                    type="sop",
                    sop_workflow_id="loop",
                    max_attempts=1,
                )
            ],
        )
        await store.catalog.put_workflow(wf)
        with pytest.raises(Exception) as excinfo:
            await engine.start(wf.id, "")
        assert "own workflow" in str(excinfo.value), (
            "want self-reference error, got %s" % (excinfo.value,)
        )
    finally:
        await _cleanup(store, [engine])


async def test_import_child_artifacts_takes_newest_attempt() -> None:
    t0 = dt.datetime.now(dt.UTC)
    child = Run(
        artifacts=[
            Artifact(
                name="plan",
                content="v2",
                attempt=2,
                created_at=t0 + dt.timedelta(minutes=1),
            ),
            Artifact(
                name="plan",
                content="v1",
                attempt=1,
                created_at=t0,
            ),
            Artifact(name="repository-patch", content="diff", created_at=t0),
        ]
    )
    got = import_child_artifacts("parent", WorkflowNode(id="sub"), 1, child)
    assert len(got) == 1 and got[0].content == "v2", (
        "imported %r, want only the newest plan" % (got,)
    )
