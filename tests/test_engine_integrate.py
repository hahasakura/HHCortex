"""Integration/git workflow tests."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from hhcortex import repo as repo_mod
from hhcortex.domain.models import (
    NodeRun,
    RepositoryContext,
    Run,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.domain.project import assign_repository_dirs
from hhcortex.engine import Engine
from hhcortex.engine.align import (
    AlignConflictError,
    align_integrate_baseline,
)
from hhcortex.engine.integrate import (
    integrate_mr_title,
    integration_commit_label,
)
from hhcortex.engine.repository_workspace import (
    prepare_repositories,
    prepare_repository,
)
from hhcortex.engine.run_environment import RunEnvironment
from hhcortex.gitwork.context import Context
from hhcortex.gitwork.integrate import (
    merge_latest_integration,
    merge_latest_remote_branch,
)
from hhcortex.runtime.core import RunCredentials
from hhcortex.runtime.sandbox_manager import new_manager_with_limit


def _run_git(args: list[str], cwd: Any = None) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"git {args}: {completed.returncode}: "
            f"{completed.stdout}{completed.stderr}"
        )
    return completed.stdout.strip()


def _git(directory: Any, *args: str) -> str:
    return _run_git(["-C", str(directory), *args])


def _git_ok(args: list[str]) -> bool:
    completed = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return completed.returncode == 0


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _init_source_repo(
    source: Path,
    base_files: dict[str, str],
    branch: str = "master",
) -> None:
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", branch)
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    for name, content in base_files.items():
        _write_text(source / name, content)
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")


def _clone_bare(source: Path, remote: Path) -> None:
    _run_git(["clone", "--bare", str(source), str(remote)])


def _setup_integrate_repo(tmp_path: Path) -> tuple[str, str]:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    _init_source_repo(source, {"app.go": "package app\n"})
    _git(source, "branch", "agentflow/integration")
    _clone_bare(source, remote)
    work = root / "work"
    _run_git(["clone", "--branch", "agentflow/integration", str(remote), str(work)])
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-b", "feature/fix-issue-30")
    _write_text(work / "app.go", "package app\nfunc Fix() {}\n")
    _write_text(work / "fix-plan.md", "# plan\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "issue work plus sop report")
    return str(work), str(remote)


def _setup_multi_repo_remote(root: Path, name: str) -> str:
    source = root / f"{name}-source"
    _init_source_repo(source, {f"{name}.txt": "base\n"})
    _git(source, "branch", "agentflow/integration")
    remote = root / f"{name}-remote.git"
    _clone_bare(source, remote)
    return str(remote)


class _StubWorkspaceSandbox:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace

    def id(self) -> str:
        return "stub"

    async def close(self, ctx: Any = None) -> None:
        del ctx


def _install_env(engine: Engine, run_id: str, workspace: str) -> None:
    env = RunEnvironment(sandbox=_StubWorkspaceSandbox(workspace))
    with engine.run_env_mu:
        engine.run_envs[run_id] = env


async def test_scheduled_integration_serializes_and_returns_conflict_to_work_branch(
    tmp_path: Path,
) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "app.txt", "base\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    _git(source, "branch", "agentflow/integration")
    _clone_bare(source, remote)

    def clone_work(name: str) -> str:
        directory = root / name
        _run_git(
            [
                "clone",
                "--branch",
                "agentflow/integration",
                str(remote),
                str(directory),
            ]
        )
        _git(directory, "config", "user.email", "test@example.com")
        _git(directory, "config", "user.name", "Test")
        _git(directory, "checkout", "-b", name)
        return str(directory)

    first, second = clone_work("work-one"), clone_work("work-two")
    _write_text(Path(first) / "app.txt", "first\n")
    _write_text(Path(second) / "app.txt", "second\n")
    ctx = Context()
    conflicts = await merge_latest_integration(
        ctx, first, "work-one", "agentflow/integration", "issue #1 first"
    )
    assert conflicts == []
    _git(first, "push", "origin", "HEAD:refs/heads/agentflow/integration")
    conflicts = await merge_latest_integration(
        ctx, second, "work-two", "agentflow/integration", "issue #2 second"
    )
    assert conflicts == ["app.txt"]
    assert _git(second, "branch", "--show-current") == "work-two"
    _write_text(Path(second) / "app.txt", "first\nsecond\n")
    _git(second, "add", "app.txt")
    conflicts = await merge_latest_integration(
        ctx, second, "work-two", "agentflow/integration", "issue #2 second"
    )
    assert conflicts == []
    _git(second, "push", "origin", "HEAD:refs/heads/agentflow/integration")


async def test_merge_latest_integration_auto_resolves_sop_deliverable_conflicts(
    tmp_path: Path,
) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "app.go", "package app\n")
    _write_text(source / "fix-plan.md", "# plan v1\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base with sop report")
    _git(source, "branch", "agentflow/integration")
    _git(source, "checkout", "agentflow/integration")
    _git(source, "rm", "fix-plan.md")
    _git(source, "commit", "-m", "drop sop reports from baseline")
    _git(source, "checkout", "master")
    _git(source, "commit", "--allow-empty", "-m", "advance base past the fork")
    _clone_bare(source, remote)
    work = root / "work"
    _run_git(
        [
            "clone",
            "--depth=1",
            "--no-local",
            "--branch",
            "master",
            str(remote),
            str(work),
        ]
    )
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "checkout", "-b", "feature/fix-issue-31")
    _write_text(work / "app.go", "package app\nfunc Fix() {}\n")
    _write_text(work / "fix-plan.md", "# plan v2\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "issue work plus updated sop report")
    conflicts = await merge_latest_integration(
        Context(),
        str(work),
        "feature/fix-issue-31",
        "agentflow/integration",
        "issue #31",
    )
    assert conflicts == []
    assert _git(work, "rev-parse", "--is-shallow-repository") == "false"
    assert _git(work, "ls-files", "--", "fix-plan.md") == ""
    assert "func Fix" in _git(work, "show", "HEAD:app.go")


async def test_integration_conflict_requeues_repair_node_and_descendants() -> None:
    store = await repo_mod.open_test()
    try:
        wf = WorkflowDefinition(
            id="wf",
            nodes=[
                WorkflowNode(id="implement", type="agent"),
                WorkflowNode(id="review", type="agent", reject_to="implement"),
                WorkflowNode(id="mr", type="agent"),
            ],
            edges=[
                WorkflowEdge(source="implement", target="review"),
                WorkflowEdge(source="review", target="mr"),
            ],
        )
        run = Run(
            id="run",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            repository=RepositoryContext(integrate_branch="agentflow/integration"),
            nodes={
                "implement": NodeRun(node_id="implement", status="succeeded"),
                "review": NodeRun(node_id="review", status="succeeded"),
                "mr": NodeRun(node_id="mr", status="succeeded"),
            },
        )
        await store.runs.put_run(run)
        engine = Engine(store, new_manager_with_limit(tempfile.mkdtemp(), 1))
        err = await engine.requeue_integration_conflict(
            run.id, "release/2026", ["app.go"]
        )
        assert err is None
        got = await store.runs.run_state(run.id)
        assert got is not None
        for node_id in ("implement", "review", "mr"):
            assert got.nodes[node_id].status == "pending"
        assert got.repository.integration_reworks == 1
        assert "app.go" in got.nodes["implement"].feedback
        assert "release/2026" in got.nodes["implement"].feedback
    finally:
        await store.close()


async def test_scheduled_integration_prepares_configured_main_branch_without_direct_push(
    tmp_path: Path,
) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "release")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "app.txt", "base\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    _git(source, "branch", "agentflow/integration")
    _clone_bare(source, remote)
    workspace = root / "workspace"
    _run_git(["clone", "--branch", "agentflow/integration", str(remote), str(workspace)])
    _git(workspace, "config", "user.email", "test@example.com")
    _git(workspace, "config", "user.name", "Test")
    _git(workspace, "checkout", "-b", "scheduled-work")
    _write_text(workspace / "scheduled.txt", "delivered\n")
    ctx = Context()
    rc = RepositoryContext(
        work_branch="scheduled-work",
        integrate_branch="agentflow/integration",
        default_branch="release",
    )
    conflicts = await merge_latest_integration(
        ctx,
        str(workspace),
        rc.work_branch,
        rc.integrate_branch,
        "scheduled-work",
    )
    assert conflicts == []
    conflicts = await merge_latest_remote_branch(
        ctx, str(workspace), rc.default_branch
    )
    assert conflicts == []
    _git(workspace, "push", "origin", "HEAD:refs/heads/" + rc.integrate_branch)
    integration_sha = _git(
        workspace,
        "ls-remote",
        "origin",
        "refs/heads/" + rc.integrate_branch,
    ).split()[0]
    main_sha = _git(
        workspace, "ls-remote", "origin", "refs/heads/" + rc.default_branch
    ).split()[0]
    assert integration_sha != main_sha


async def test_prepare_repository_does_not_realign_baseline(tmp_path: Path) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    workspace = root / "workspace"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "base.txt", "shared\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "shared")
    _git(source, "branch", "agentflow/integration")
    _write_text(source / "mainline.txt", "from-master\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "master moved")
    _clone_bare(source, remote)
    ctx = RepositoryContext(
        repository_id="skillhub",
        clone_url=str(remote),
        base_branch="agentflow/integration",
        integrate_branch="agentflow/integration",
        default_branch="master",
        work_branch="feature/fix-issue-31",
    )
    integrate_before = _git(remote, "rev-parse", "agentflow/integration").split()[0]
    master_before = _git(remote, "rev-parse", "master").split()[0]
    await prepare_repository(Context(), str(workspace), ctx)
    assert not (workspace / "mainline.txt").exists()
    assert _git(remote, "rev-parse", "agentflow/integration").split()[0] == integrate_before
    assert _git(remote, "rev-parse", "master").split()[0] == master_before


async def test_prepare_repository_continues_when_default_conflicts_with_integrate(
    tmp_path: Path,
) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    workspace = root / "workspace"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "same.txt", "shared\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "shared")
    _git(source, "branch", "agentflow/integration")
    _write_text(source / "same.txt", "master\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "master side")
    _git(source, "checkout", "agentflow/integration")
    _write_text(source / "same.txt", "integrate\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "integrate side")
    _clone_bare(source, remote)
    await prepare_repository(
        Context(),
        str(workspace),
        RepositoryContext(
            repository_id="skillhub",
            clone_url=str(remote),
            base_branch="agentflow/integration",
            integrate_branch="agentflow/integration",
            default_branch="master",
            work_branch="feature/fix-issue-31",
        ),
    )
    assert (workspace / "same.txt").read_text(encoding="utf-8") == "integrate\n"
    remote_integrate = _git(
        workspace, "ls-remote", "origin", "refs/heads/agentflow/integration"
    ).split()[0]
    head = _git(workspace, "rev-parse", "HEAD")
    assert head == remote_integrate


async def test_align_integrate_baseline_pushes_clean_merge(tmp_path: Path) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "base.txt", "shared\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "shared")
    _git(source, "branch", "agentflow/integration")
    _write_text(source / "mainline.txt", "from-master\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "master moved")
    _clone_bare(source, remote)
    await align_integrate_baseline(
        RepositoryContext(
            repository_id="skillhub",
            clone_url=str(remote),
            base_branch="agentflow/integration",
            integrate_branch="agentflow/integration",
            default_branch="master",
        ),
        RunCredentials(),
        None,
    )
    assert _git_ok(
        [
            "--git-dir",
            str(remote),
            "cat-file",
            "-e",
            "agentflow/integration:mainline.txt",
        ]
    )


async def test_align_integrate_baseline_reports_conflict_without_push(
    tmp_path: Path,
) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "same.txt", "shared\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "shared")
    _git(source, "branch", "agentflow/integration")
    _write_text(source / "same.txt", "master\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "master side")
    _git(source, "checkout", "agentflow/integration")
    _write_text(source / "same.txt", "integrate\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "integrate side")
    _clone_bare(source, remote)
    before = _git(remote, "rev-parse", "agentflow/integration").split()[0]
    with pytest.raises(AlignConflictError) as excinfo:
        await align_integrate_baseline(
            RepositoryContext(
                repository_id="skillhub",
                clone_url=str(remote),
                base_branch="agentflow/integration",
                integrate_branch="agentflow/integration",
                default_branch="master",
            ),
            RunCredentials(),
            None,
        )
    assert len(excinfo.value.files) > 0
    after = _git(remote, "rev-parse", "agentflow/integration").split()[0]
    assert before == after


async def test_align_integrate_baseline_noops_without_remote() -> None:
    await align_integrate_baseline(
        RepositoryContext(
            repository_id="skillhub",
            base_branch="agentflow/integration",
            integrate_branch="agentflow/integration",
            default_branch="master",
        ),
        RunCredentials(),
        None,
    )


async def test_integrate_scheduled_run_does_not_touch_default_branch(
    tmp_path: Path,
) -> None:
    work, remote = _setup_integrate_repo(tmp_path)
    master_before = _git(remote, "rev-parse", "refs/heads/master")
    store = await repo_mod.open_test()
    try:
        run = Run(
            id="run-no-promote",
            status="running",
            input="timeout spike",
            execution_context=TelemetryContext(
                schedule_job_id="job-1", issue_number=32
            ),
            repository=RepositoryContext(
                gongfeng_project_id="team/skillhub",
                work_branch="feature/fix-issue-30",
                integrate_branch="agentflow/integration",
                default_branch="master",
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        engine = Engine(store, new_manager_with_limit(tempfile.mkdtemp(), 1))
        targets: list[str] = []

        async def merge_hook(
            project_id: str,
            source_branch: str,
            target_branch: str,
            title: str,
            description: str,
        ) -> tuple[str, None]:
            del project_id, title, description
            targets.append(target_branch)
            if target_branch == "master" or target_branch == run.repository.default_branch:
                raise AssertionError(
                    f"must not merge into default branch: {source_branch} -> {target_branch}"
                )
            return "!12", None

        engine.MergeIntoBranch = merge_hook
        _install_env(engine, run.id, work)
        rework, err = await engine.integrate_scheduled_run(run.id)
        assert err is None and not rework
        assert targets == ["agentflow/integration"]
        assert _git(remote, "rev-parse", "refs/heads/master") == master_before
    finally:
        await store.close()


async def test_prepare_repository_seeds_missing_integration_branch(
    tmp_path: Path,
) -> None:
    root = tmp_path
    source = root / "source"
    remote = root / "remote.git"
    workspace = root / "workspace"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "master")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _write_text(source / "base.txt", "base\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    _clone_bare(source, remote)
    await prepare_repository(
        Context(),
        str(workspace),
        RepositoryContext(
            repository_id="repo",
            clone_url=str(remote),
            default_branch="master",
            base_branch="agentflow/integration",
            integrate_branch="agentflow/integration",
            work_branch="agentflow/issue-1",
        ),
    )
    heads = _git(
        workspace, "ls-remote", "--heads", "origin", "agentflow/integration"
    )
    assert "refs/heads/agentflow/integration" in heads


async def test_integration_commit_label_includes_issue() -> None:
    got = integration_commit_label(
        Run(
            input="sandbox_sessions deadlock\n\nlong body",
            execution_context=TelemetryContext(issue_number=31),
            repository=RepositoryContext(
                work_branch="feature/fix-issue-31-20260903-1030"
            ),
        )
    )
    assert got == "issue #31 sandbox_sessions deadlock"


async def test_merge_latest_integration_drops_sop_reports(tmp_path: Path) -> None:
    work, _remote = _setup_integrate_repo(tmp_path)
    conflicts = await merge_latest_integration(
        Context(),
        work,
        "feature/fix-issue-30",
        "agentflow/integration",
        "issue #30 title",
    )
    assert conflicts == []
    assert _git(work, "ls-files", "--", "fix-plan.md") == ""
    assert os.path.exists(os.path.join(work, "fix-plan.md"))
    assert "drop LOOP deliverables" in _git(work, "log", "-1", "--pretty=%s")


async def test_integrate_scheduled_run_uses_mr_and_keeps_integrate_untouched(
    tmp_path: Path,
) -> None:
    work, remote = _setup_integrate_repo(tmp_path)
    before = _git(remote, "rev-parse", "refs/heads/agentflow/integration")
    store = await repo_mod.open_test()
    try:
        run = Run(
            id="run-mr",
            status="running",
            input="timeout spike",
            execution_context=TelemetryContext(
                schedule_job_id="job-1", issue_number=30
            ),
            repository=RepositoryContext(
                gongfeng_project_id="team/skillhub",
                work_branch="feature/fix-issue-30",
                integrate_branch="agentflow/integration",
                default_branch="master",
            ),
            nodes={},
        )
        await store.runs.put_run(run)
        engine = Engine(store, new_manager_with_limit(tempfile.mkdtemp(), 1))
        got: dict[str, str] = {}

        async def merge_hook(
            project_id: str,
            source_branch: str,
            target_branch: str,
            title: str,
            description: str,
        ) -> tuple[str, None]:
            del description
            got["project"] = project_id
            got["src"] = source_branch
            got["tgt"] = target_branch
            got["title"] = title
            return "!12", None

        engine.MergeIntoBranch = merge_hook
        _install_env(engine, run.id, work)
        rework, err = await engine.integrate_scheduled_run(run.id)
        assert err is None and not rework
        assert got["project"] == "team/skillhub"
        assert got["src"] == "feature/fix-issue-30"
        assert got["tgt"] == "agentflow/integration"
        assert "issue #30" in got["title"]
        assert _git(remote, "rev-parse", "refs/heads/agentflow/integration") == before
        assert _git(remote, "rev-parse", "refs/heads/feature/fix-issue-30") != ""
    finally:
        await store.close()


async def test_integrate_mr_title_includes_issue() -> None:
    got = integrate_mr_title(
        Run(
            input="timeout spike\nbody",
            execution_context=TelemetryContext(issue_number=30),
            repository=RepositoryContext(work_branch="feature/fix-issue-30"),
        ),
        RepositoryContext(),
        "feature/fix-issue-30",
        "agentflow/integration",
    )
    assert got == "HHCortex: issue #30 timeout spike → agentflow/integration"


async def test_prepare_repositories_multi_directory_layout(tmp_path: Path) -> None:
    root = tmp_path
    remote_a = _setup_multi_repo_remote(root, "alpha")
    remote_b = _setup_multi_repo_remote(root, "beta")
    workspace = root / "workspace"
    repositories = [
        RepositoryContext(
            repository_id="repo-a",
            name="alpha",
            clone_url=remote_a,
            base_branch="master",
            work_branch="feature/multi",
        ),
        RepositoryContext(
            repository_id="repo-b",
            name="beta",
            clone_url=remote_b,
            base_branch="master",
            work_branch="feature/multi",
        ),
    ]
    assign_repository_dirs(repositories)
    await prepare_repositories(Context(), str(workspace), repositories)
    for rc in repositories:
        directory = workspace / rc.workspace_dir
        assert _git(directory, "rev-parse", "--is-inside-work-tree") == "true"
        assert _git(directory, "branch", "--show-current") == "feature/multi"
        assert not (workspace / ".git").exists()


async def test_prepare_repositories_single_directory_layout(tmp_path: Path) -> None:
    root = tmp_path
    remote = _setup_multi_repo_remote(root, "gateway")
    workspace = root / "workspace"
    repositories = [
        RepositoryContext(
            repository_id="repo-a",
            name="gateway",
            clone_url=remote,
            base_branch="master",
            work_branch="feature/single",
        )
    ]
    assign_repository_dirs(repositories)
    assert repositories[0].workspace_dir == "gateway"
    await prepare_repositories(Context(), str(workspace), repositories)
    directory = workspace / repositories[0].workspace_dir
    assert _git(directory, "rev-parse", "--is-inside-work-tree") == "true"
    assert _git(directory, "branch", "--show-current") == "feature/single"
    assert not (workspace / ".git").exists()


async def test_integrate_scheduled_run_multi_repository(tmp_path: Path) -> None:
    root = tmp_path
    remote_a = _setup_multi_repo_remote(root, "frontend")
    remote_b = _setup_multi_repo_remote(root, "backend")
    workspace = root / "workspace"

    def checkout(remote: str, directory: Path) -> None:
        _run_git(["clone", "--branch", "agentflow/integration", remote, str(directory)])
        _git(directory, "config", "user.email", "test@example.com")
        _git(directory, "config", "user.name", "Test")

    dir_a = workspace / "frontend"
    dir_b = workspace / "backend"
    checkout(remote_a, dir_a)
    checkout(remote_b, dir_b)
    _git(dir_a, "checkout", "-b", "feature/multi-1")
    _git(dir_b, "checkout", "-b", "feature/multi-1")
    _write_text(dir_a / "frontend.txt", "changed\n")
    _write_text(dir_b / "backend.txt", "changed\n")
    store = await repo_mod.open_test()
    try:
        run = Run(
            id="run-multi-repo",
            status="running",
            input="multi repo change",
            execution_context=TelemetryContext(
                schedule_job_id="job-9", issue_number=9
            ),
            repository=RepositoryContext(
                repository_id="repo-a",
                gongfeng_project_id="team/frontend",
                work_branch="feature/multi-1",
                integrate_branch="agentflow/integration",
            ),
            repositories=[
                RepositoryContext(
                    repository_id="repo-a",
                    gongfeng_project_id="team/frontend",
                    work_branch="feature/multi-1",
                    integrate_branch="agentflow/integration",
                    workspace_dir="frontend",
                ),
                RepositoryContext(
                    repository_id="repo-b",
                    gongfeng_project_id="team/backend",
                    work_branch="feature/multi-1",
                    integrate_branch="agentflow/integration",
                    workspace_dir="backend",
                ),
            ],
            nodes={},
        )
        await store.runs.put_run(run)
        engine = Engine(store, new_manager_with_limit(tempfile.mkdtemp(), 1))
        remotes = {"team/frontend": remote_a, "team/backend": remote_b}
        calls: list[tuple[str, str, str]] = []

        async def merge_hook(
            project_id: str,
            source_branch: str,
            target_branch: str,
            title: str,
            description: str,
        ) -> tuple[str, None]:
            del title, description
            calls.append((project_id, source_branch, target_branch))
            return "!9", None

        engine.MergeIntoBranch = merge_hook
        _install_env(engine, run.id, str(workspace))
        rework, err = await engine.integrate_scheduled_run(run.id)
        assert err is None and not rework
        assert len(calls) == 2
        seen: set[str] = set()
        for project, source, target in calls:
            seen.add(project)
            assert source == "feature/multi-1"
            assert target == "agentflow/integration"
            assert _git(remotes[project], "rev-parse", "refs/heads/feature/multi-1")
        assert seen == {"team/frontend", "team/backend"}
    finally:
        await store.close()
