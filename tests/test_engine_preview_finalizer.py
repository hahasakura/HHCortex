"""Preview finalizer tests."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from test_preview_support import PreviewRepoFacade
from test_sandbox_support import FakeSandboxManager

from hhcortex import repo as repo_mod
from hhcortex.domain import constants
from hhcortex.domain.models import (
    Artifact,
    NodeRun,
    PreviewContract,
    RepositoryContext,
    Run,
    Runner,
    RunPreview,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.repository_preview import (
    repository_preview_build_artifact,
    repository_preview_site_dir,
    run_built_preview_source,
    run_repository_preview_build,
)
from hhcortex.engine import Engine
from hhcortex.engine.assets import workflow_agent
from hhcortex.preview import Config, Service
from hhcortex.preview import path as preview_path
from hhcortex.runtime.sandbox_manager import new_manager


def enable_preview(engine: Engine, store: repo_mod.Store) -> Service:
    cfg = Config(
        public_scheme="http",
        frame_ancestors="'self'",
        max_files=50,
        max_compressed=1 << 20,
        max_expanded=4 << 20,
        default_retention=24 * 3600.0,
        finalization_timeout=60.0,
        session_ttl=60.0,
    )
    svc = Service(PreviewRepoFacade(store), None, cfg)
    engine.set_preview(svc)
    return svc


async def _close_preview_engine(engine: Engine, store: repo_mod.Store) -> None:
    svc = getattr(engine, "preview", None)
    if svc is not None:
        tasks = [task for task in list(getattr(svc, "_tasks", ()) or ()) if not task.done()]
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=5
                )
    with contextlib.suppress(asyncio.CancelledError, TimeoutError):
        await asyncio.wait_for(engine.drain(), timeout=2)
    await store.close()


@asynccontextmanager
async def _preview_engine(
    root: str | None = None,
) -> AsyncIterator[tuple[Engine, repo_mod.Store]]:
    if root is None:
        root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    store = await repo_mod.open_test(os.path.join(root, "hhcortex.db"))
    engine = Engine(store, new_manager(root))
    try:
        yield engine, store
    finally:
        await _close_preview_engine(engine, store)


def _is_zero(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


async def _wait_preview_status(
    store: repo_mod.Store, run_id: str, statuses: tuple[str, ...], timeout: float = 5.0
) -> RunPreview:
    deadline = asyncio.get_running_loop().time() + timeout
    last: RunPreview | None = None
    while asyncio.get_running_loop().time() < deadline:
        preview = await store.previews.preview_by_run(run_id)
        if preview is not None:
            last = preview
            if preview.status in statuses:
                return preview
        await asyncio.sleep(0.02)
    assert last is not None, "preview row was not created"
    return last


async def _wait_background(tasks_getter, timeout: float = 15.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        pending = [task for task in list(tasks_getter() or ()) if not task.done()]
        if not pending:
            return
        remaining = deadline - loop.time()
        assert remaining > 0, "background tasks did not finish in time"
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True), timeout=remaining
        )


async def _wait_scheduler_tasks(engine: Engine, timeout: float = 15.0) -> None:
    await _wait_background(lambda: getattr(engine, "_scheduler_tasks", ()), timeout)


async def _wait_preview_tasks(svc: Service, timeout: float = 15.0) -> None:
    await _wait_background(lambda: getattr(svc, "_tasks", ()), timeout)


async def test_pending_preview_holds_workspace_cleanup() -> None:
    async with _preview_engine() as (engine, store):
        enable_preview(engine, store)
        run = Run(
            id="preview-hold",
            status="succeeded",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(enabled=True, kind="static", source_path="dist")
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        await store.previews.put_preview(
            RunPreview(
                id="preview-preview-hold",
                run_id=run.id,
                kind="static",
                status=constants.PreviewPending,
                source_path="dist",
                entry_file="index.html",
            )
        )
        await store.previews.set_run_workspace_cleanup_hold(
            run.id, dt.datetime.now(dt.UTC) + dt.timedelta(minutes=15)
        )

        await engine.reconcile_terminal_workspace_cleanup()

        kept = await store.runs.run(run.id)
        assert kept is not None
        assert _is_zero(kept.workspace_cleaned_at), "pending preview must hold workspace cleanup"


async def test_ready_preview_releases_workspace_cleanup() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        svc = enable_preview(engine, store)
        run = Run(
            id="preview-ready",
            status="succeeded",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(os.path.join(workspace, "dist"), mode=0o755, exist_ok=True)
        with open(os.path.join(workspace, "dist", "index.html"), "w", encoding="utf-8") as handle:
            handle.write("<html>ok</html>")
        assert await svc.begin_finalization(run), "expected preview finalization to hold cleanup"

        preview = await _wait_preview_status(store, run.id, (constants.PreviewReady,))
        assert preview.status == constants.PreviewReady, "preview not ready: %r" % (preview,)

        deadline = asyncio.get_running_loop().time() + 5.0
        cleaned: Run | None = None
        while asyncio.get_running_loop().time() < deadline:
            await engine.reconcile_terminal_workspace_cleanup()
            cleaned = await store.runs.run(run.id)
            if cleaned is not None and not _is_zero(cleaned.workspace_cleaned_at):
                break
            await asyncio.sleep(0.02)
        assert cleaned is not None
        assert not _is_zero(cleaned.workspace_cleaned_at), "ready preview should release workspace cleanup"


async def test_begin_finalization_skips_non_frontend_workspace() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        svc = enable_preview(engine, store)
        run = Run(
            id="preview-skip-go",
            status="succeeded",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(workspace, mode=0o755, exist_ok=True)
        with open(os.path.join(workspace, "go.mod"), "w", encoding="utf-8") as handle:
            handle.write("module inventory-api\n")
        with open(os.path.join(workspace, "main.go"), "w", encoding="utf-8") as handle:
            handle.write("package main\nfunc main() {}\n")
        assert not await svc.begin_finalization(run), "non-frontend workspace must not hold cleanup for archive"
        preview = await store.previews.preview_by_run(run.id)
        assert preview is not None and preview.status == constants.PreviewSkipped, (
            "preview status = %r" % (preview,)
        )
        assert not await svc.begin_finalization(run), "skipped preview must not hold cleanup on a second pass"
        again = await store.previews.preview_by_run(run.id)
        assert again is not None and again.status == constants.PreviewSkipped, (
            "second finalization revived skip: %r" % (again,)
        )
        await engine.reconcile_terminal_workspace_cleanup()
        cleaned = await store.runs.run(run.id)
        assert cleaned is not None
        assert not _is_zero(cleaned.workspace_cleaned_at), "skipped preview should still clean the workspace"


async def test_start_injects_preview_build_node() -> None:
    async with _preview_engine() as (engine, store):
        wf = WorkflowDefinition(
            id="preview-auto-build",
            name="preview",
            sandbox_profile_id="test-native",
            preview=PreviewContract(enabled=True, model="gpt-5.6-terra"),
            nodes=[
                WorkflowNode(
                    id="impl",
                    name="实现",
                    type="script",
                    script_language="shell",
                    script="printf ok\n",
                    max_attempts=1,
                )
            ],
        )
        await store.catalog.put_workflow(wf)
        engine.configure_execution("test-instance", "localhost", dt.timedelta(minutes=1), False)
        run = await engine.start(wf.id, "")
        assert len(run.workflow_snapshot.nodes) == 2, "want injected preview-build"
        last = run.workflow_snapshot.nodes[1]
        assert last.id == constants.PreviewBuildNodeID and last.agent_id == constants.PreviewBuildAgentID, (
            "injected node = %r" % (last,)
        )
        node_run = run.nodes.get(constants.PreviewBuildNodeID)
        assert node_run is not None and node_run.status == "pending", (
            "preview-build node run = %r" % (node_run,)
        )
        stored = await store.catalog.workflow(wf.id)
        assert stored is not None and len(stored.nodes) == 1, (
            "catalog LOOP must stay without the injected node: %r" % (stored,)
        )
        agent = await workflow_agent(store, run.workflow_snapshot, constants.PreviewBuildAgentID)
        assert agent is not None, "synthetic agent missing"
        assert agent.executor_id == constants.PreviewBuildExecutor and agent.model == "gpt-5.6-terra", (
            "synthetic agent = %r" % (agent,)
        )


async def test_cancelled_run_does_not_create_preview() -> None:
    async with _preview_engine() as (engine, store):
        enable_preview(engine, store)
        run = Run(
            id="preview-cancel",
            status="cancelled",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(enabled=True, kind="static", source_path="dist")
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        await engine.reconcile_terminal_workspace_cleanup()
        assert await store.previews.preview_by_run(run.id) is None, (
            "cancelled run must not create a preview"
        )
        cleaned = await store.runs.run(run.id)
        assert cleaned is not None
        assert not _is_zero(cleaned.workspace_cleaned_at), "cancelled run should still clean immediately"


async def test_recover_missing_preview_finalizer_holds_workspace() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        enable_preview(engine, store)
        run = Run(
            id="preview-crash-gap",
            status="succeeded",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(os.path.join(workspace, "dist"), mode=0o755, exist_ok=True)
        index = os.path.join(workspace, "dist", "index.html")
        with open(index, "w", encoding="utf-8") as handle:
            handle.write("<html>ok</html>")

        await engine.recover_missing_preview_finalizers()
        assert await store.previews.preview_by_run(run.id) is not None, (
            "crash recovery must create the missing preview row"
        )
        await engine.reconcile_terminal_workspace_cleanup()
        preview = await store.previews.preview_by_run(run.id)
        assert preview is not None
        if preview.status in (constants.PreviewPending, constants.PreviewArchiving):
            assert os.path.exists(index), "workspace must survive cleanup until archive finishes"
            kept = await store.runs.run(run.id)
            assert kept is not None
            assert _is_zero(kept.workspace_cleaned_at), (
                "recovered pending preview must hold workspace cleanup"
            )

        preview = await _wait_preview_status(store, run.id, (constants.PreviewReady,))
        assert preview.status == constants.PreviewReady, (
            "recovered preview never became ready: %r" % (preview,)
        )


async def test_succeeded_preview_without_record_loses_workspace_without_recover() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        enable_preview(engine, store)
        run = Run(
            id="preview-lost-without-recover",
            status="succeeded",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(enabled=True, kind="static", source_path="dist")
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(os.path.join(workspace, "dist"), mode=0o755, exist_ok=True)
        index = os.path.join(workspace, "dist", "index.html")
        with open(index, "w", encoding="utf-8") as handle:
            handle.write("<html>ok</html>")

        await engine.reconcile_terminal_workspace_cleanup()
        assert not os.path.exists(index), "without recovery, terminal cleanup deletes the workspace"
        assert await store.previews.preview_by_run(run.id) is None, (
            "cleanup-only path must not invent a preview"
        )


async def test_delete_run_revokes_preview_session() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        svc = enable_preview(engine, store)
        run = Run(
            id="preview-delete-run",
            status="succeeded",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(os.path.join(workspace, "dist"), mode=0o755, exist_ok=True)
        with open(os.path.join(workspace, "dist", "index.html"), "w", encoding="utf-8") as handle:
            handle.write("<html>ok</html>")
        assert await svc.begin_finalization(run), "expected preview finalization"
        ready = await _wait_preview_status(store, run.id, (constants.PreviewReady,))
        assert ready.status == constants.PreviewReady, "preview not ready: %r" % (ready,)

        session, url_str = await svc.create_session(ready, None, "")
        assert url_str != "" and session.id != "", "session %r %s" % (session, url_str)
        parts = urlsplit(url_str)
        plain, _remainder, ok = preview_path.parse_preview_path(parts.path)
        assert ok, "token from %s" % url_str
        _session2, _preview2, live = await svc.lookup_session(plain)
        assert live, "session should be live before delete: %s" % url_str

        await engine.delete_run(run.id)
        assert await store.previews.preview_by_run(run.id) is None, (
            "preview metadata survived run delete"
        )
        _session3, _preview3, still_live = await svc.lookup_session(plain)
        assert not still_live, "preview URL must stop working after run delete"


async def test_waiting_run_archives_preview_after_build() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        svc = enable_preview(engine, store)
        run = Run(
            id="preview-waiting-build",
            status="waiting",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            nodes={
                constants.PreviewBuildNodeID: NodeRun(
                    node_id=constants.PreviewBuildNodeID, status="succeeded"
                ),
                "confirm-demo": NodeRun(node_id="confirm-demo", status="waiting_approval"),
            },
        )
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(os.path.join(workspace, "dist"), mode=0o755, exist_ok=True)
        index = os.path.join(workspace, "dist", "index.html")
        with open(index, "w", encoding="utf-8") as handle:
            handle.write("<html>demo</html>")

        await engine.recover_built_preview_archives()
        ready = await _wait_preview_status(store, run.id, (constants.PreviewReady,))
        assert ready.status == constants.PreviewReady, (
            "preview not ready while the run is still waiting: %r" % (ready,)
        )
        assert not await svc.begin_finalization(run), (
            "a ready preview must not be archived again when the run later succeeds"
        )
        await engine.reconcile_terminal_workspace_cleanup()
        assert os.path.exists(index), "workspace must stay until the run itself finishes"
        kept = await store.runs.run(run.id)
        assert kept is not None
        assert kept.status == "waiting" and _is_zero(kept.workspace_cleaned_at), (
            "waiting run was cleaned: status=%s cleaned=%r" % (kept.status, kept.workspace_cleaned_at)
        )


async def test_waiting_runner_preview_does_not_skip_empty_control_plane() -> None:
    root = tempfile.mkdtemp(prefix="hhcortex-preview-")
    async with _preview_engine(root) as (engine, store):
        enable_preview(engine, store)
        await store.runners.put_runner(
            Runner(id="runner-preview", status=constants.RunnerStatusOnline)
        )
        run = Run(
            id="preview-waiting-runner",
            status="waiting",
            execution_context=TelemetryContext(
                execution_mode=constants.ExecutionModeRunner,
                execution_runner_id="runner-preview",
                workspace_run_id="parent-preview",
                runner_workspace_layout=constants.RunnerWorkspaceLayoutShared,
            ),
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            repositories=[
                RepositoryContext(name="shop", workspace_dir="shop"),
                RepositoryContext(name="admin", workspace_dir="admin"),
            ],
            nodes={
                constants.PreviewBuildNodeID: NodeRun(
                    node_id=constants.PreviewBuildNodeID, status="succeeded", attempt=1
                )
            },
        )
        build = run_repository_preview_build(run, 1)
        assert build is not None
        artifact = repository_preview_build_artifact(build)
        run.artifacts = [
            Artifact(
                id="runner-site-index",
                run_id=run.id,
                node_id=constants.PreviewBuildNodeID,
                attempt=1,
                name=artifact.name,
                path=artifact.path,
            )
        ]
        await store.runs.put_run(run)
        workspace = engine.sandboxes.run_workspace(run.id)
        os.makedirs(workspace, mode=0o755, exist_ok=True)
        with open(os.path.join(workspace, "go.mod"), "w", encoding="utf-8") as handle:
            handle.write("module demo\n")

        await engine.recover_built_preview_archives()
        preview = await store.previews.preview_by_run(run.id)
        assert preview is not None and preview.status == constants.PreviewArchiving, (
            "runner preview = %r" % (preview,)
        )
        task = await store.runners.runner_task("rt-preview-archive-" + run.id)
        assert task is not None, "archive task missing"
        assert task.status == constants.RunnerTaskQueued and task.action == constants.RunnerTaskActionArchivePreview, (
            "archive task = %r" % (task,)
        )
        archive = task.preview_archive
        assert (
            archive is not None
            and archive.source_path == build.source_path
            and archive.workspace_run_id == "parent-preview"
            and task.workspace == "runs/parent-preview/workspace"
        ), "archive task did not use the build's source in the shared runner checkout: %r" % (task,)
        kept = await store.runs.run(run.id)
        assert kept is not None
        assert _is_zero(kept.workspace_cleaned_at), "queueing the runner archive cleaned a waiting run"


async def test_skipped_preview_is_not_revived_while_waiting() -> None:
    async with _preview_engine() as (engine, store):
        enable_preview(engine, store)
        run = Run(
            id="preview-waiting-skip",
            status="waiting",
            workflow_snapshot=WorkflowDefinition(
                preview=PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
            nodes={
                constants.PreviewBuildNodeID: NodeRun(
                    node_id=constants.PreviewBuildNodeID, status="succeeded"
                )
            },
        )
        await store.runs.put_run(run)
        await store.previews.put_preview(
            RunPreview(
                id="preview-preview-waiting-skip",
                run_id=run.id,
                kind="static",
                status=constants.PreviewSkipped,
                source_path="dist",
                entry_file="index.html",
            )
        )
        await engine.recover_built_preview_archives()
        preview = await store.previews.preview_by_run(run.id)
        assert preview is not None and preview.status == constants.PreviewSkipped, (
            "recovery revived a skipped preview: %r" % (preview,)
        )


async def test_multi_repository_preview_build_archives_its_attempt(
    tmp_path, monkeypatch
) -> None:
    store = await repo_mod.open_test(tmp_path / "hhcortex.db")
    engine = Engine(store, FakeSandboxManager(str(tmp_path / "sandbox")))
    svc = enable_preview(engine, store)
    wf = WorkflowDefinition(
        id="multi-preview",
        name="Multi preview",
        sandbox_profile_id="test-native",
        preview=PreviewContract(enabled=True, executor_id="mock"),
        nodes=[WorkflowNode(id="approve", type="approval", name="Approve")],
    )
    await store.catalog.put_workflow(wf)
    repositories = []
    for name in ("shop", "admin"):
        source = tmp_path / ("source-" + name)
        source.mkdir(parents=True, exist_ok=True)
        (source / "index.html").write_text(f"<html>{name}</html>", encoding="utf-8")
        repositories.append(
            RepositoryContext(repository_id=name, name=name, local_path=str(source))
        )

    async def fake_prepare_repositories(ctx, workspace, repository_contexts, conversation):
        del ctx, conversation
        for rc in repository_contexts:
            source = getattr(rc, "local_path", "") or ""
            rel = (rc.workspace_dir or "").strip() or rc.name or rc.repository_id
            dest = os.path.join(workspace, *rel.split("/"))
            os.makedirs(dest, exist_ok=True)
            if source and os.path.isdir(source):
                for entry in os.listdir(source):
                    src = os.path.join(source, entry)
                    dst = os.path.join(dest, entry)
                    if os.path.isdir(src):
                        shutil.copytree(src, dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(src, dst)

    monkeypatch.setattr(
        "hhcortex.engine.node_execute.prepare_repositories", fake_prepare_repositories
    )
    dummy_binary = tmp_path / "gate-mcp"
    dummy_binary.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setattr(
        "hhcortex.runtime.gate_mcp.resolve_gate_mcp_binary",
        lambda target_os, target_arch: str(dummy_binary),
    )
    try:
        started = await engine.start_with_repositories_context(
            wf.id, "", repositories, TelemetryContext()
        )
        await _wait_scheduler_tasks(engine)
        waiting = await store.runs.run(started.id)
        assert waiting is not None and waiting.status == "waiting", (
            "run did not park at the approval gate: %r" % (waiting,)
        )
        plan = run_repository_preview_build(waiting, 1)
        assert plan is not None
        workspace = engine.sandboxes.run_workspace(started.id)
        for i, repository in enumerate(repositories):
            entry = os.path.join(
                workspace,
                *plan.source_path.split("/"),
                *repository_preview_site_dir(i).split("/"),
                plan.index_file,
            )
            os.makedirs(os.path.dirname(entry), exist_ok=True)
            with open(entry, "w", encoding="utf-8") as handle:
                handle.write("<html>" + repository.name + "</html>")
        await engine.approve(started.id, "approve", "")
        await _wait_scheduler_tasks(engine)
        finished = await store.runs.run(started.id)
        assert finished is not None and finished.status == "succeeded", (
            "preview build run did not succeed: %r" % (finished,)
        )
        assert run_built_preview_source(finished) == plan.source_path
        build_node = finished.nodes.get(constants.PreviewBuildNodeID)
        assert build_node is not None and "admin" in (build_node.output or ""), (
            "build did not publish its repository plan: %r" % (build_node,)
        )
        await _wait_preview_tasks(svc)
        archived = await store.previews.preview_by_run(started.id)
        assert archived is not None, "preview row was not created"
        assert (
            archived.status == constants.PreviewReady
            and archived.source_path == plan.source_path
            and archived.file_count == 3
        ), "archive did not include both sites and their index: %r" % (archived,)
    finally:
        await _close_preview_engine(engine, store)
