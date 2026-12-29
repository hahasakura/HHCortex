"""Runner selection, workspace ownership and sandbox migration tests."""

from __future__ import annotations

import pytest

from hhcortex import locale
from hhcortex.domain import runner, runner_workspace
from hhcortex.domain.bot_node_question import node_answer_hint
from hhcortex.domain.constants import (
    CodeBuddyCloudHosted,
    CodeBuddySelfHosted,
    RunnerStatusOffline,
    RunnerStatusOnline,
    RunnerVersionCodeBuddyEnterprise,
    RunnerVersionReworkArtifacts,
    RuntimeAuthLocal,
    RuntimeAuthPersonal,
    RuntimeCapabilityManagedUpdate,
    RuntimeStatusDisabled,
    RuntimeStatusOnline,
)
from hhcortex.domain.models import (
    BrowserRequest,
    GitHTTPExecutionCredential,
    Runner,
    RunnerInvocation,
    RunnerRepository,
    RunnerRuntime,
    RunnerSandboxSpec,
    RunnerTask,
    RunnerWorkspaceRequest,
    SandboxProfile,
    WorkflowDefinition,
)
from hhcortex.domain.user import DomainError


def test_public_runner_task_scrubs_multi_repository_tokens():
    task = RunnerTask(
        id="task-1",
        invocation=RunnerInvocation(
            code_buddy_api_key="cb-secret",
            repository=RunnerRepository(
                clone_url="git@example.com:a.git",
                git_token="single-token",
            ),
            repositories=[
                RunnerRepository(clone_url="git@example.com:a.git", git_token="token-a"),
                RunnerRepository(clone_url="git@example.com:b.git", git_token="token-b"),
            ],
        ),
    )
    public = runner.public_runner_task(task)
    inv = public.invocation
    assert inv is not None
    assert inv.code_buddy_api_key == ""
    assert inv.repository is not None and inv.repository.git_token == ""
    assert len(inv.repositories) == 2
    for repo in inv.repositories:
        assert repo.git_token == ""
        assert repo.clone_url != ""
    # Source task keeps credentials for the claiming runner.
    assert task.invocation.repositories[0].git_token == "token-a"
    assert task.invocation.repositories[1].git_token == "token-b"
    assert task.invocation.repository.git_token == "single-token"


def test_public_runner_task_strips_clone_url_credentials():
    legacy_url = "https://user:s3cret-token@github.com/acme/app.git"
    task = RunnerTask(
        id="task-legacy",
        invocation=RunnerInvocation(
            repository=RunnerRepository(clone_url=legacy_url),
            repositories=[
                RunnerRepository(clone_url=legacy_url),
                RunnerRepository(clone_url="https://ghp_tokenAsUser@github.com/acme/b.git"),
            ],
        ),
    )
    inv = runner.public_runner_task(task).invocation
    assert inv.repository.clone_url == "https://github.com/acme/app.git"
    assert inv.repositories[0].clone_url == "https://github.com/acme/app.git"
    assert inv.repositories[1].clone_url == "https://github.com/acme/b.git"
    assert task.invocation.repository.clone_url == legacy_url
    assert task.invocation.repositories[0].clone_url == legacy_url


def test_agent_cli_runtime_auth_mode_is_personal():
    r = Runner(
        runtimes=[
            RunnerRuntime(provider="opencode", auth_mode=RuntimeAuthLocal),
            RunnerRuntime(provider="codex", auth_mode=RuntimeAuthLocal),
        ]
    )
    assert runner.runner_runtime_auth_mode(r, "opencode") == RuntimeAuthPersonal
    assert runner.runner_runtime_auth_mode(r, "codex") == RuntimeAuthLocal
    assert runner.runner_runtime_auth_mode(r, "codebuddy") == RuntimeAuthPersonal
    assert runner.runner_runtime_auth_mode(r, "agy") == RuntimeAuthLocal
    r.runtimes.append(RunnerRuntime(provider="agy", auth_mode=RuntimeAuthPersonal))
    assert runner.runner_runtime_auth_mode(r, "agy") == RuntimeAuthPersonal


def test_runner_code_buddy_endpoint_compatibility():
    endpoint = "https://enterprise.example.test"
    old = Runner(runner_version=RunnerVersionReworkArtifacts)
    current = Runner(runner_version=RunnerVersionCodeBuddyEnterprise)
    runner.runner_check_code_buddy_endpoint(old, "internal", endpoint)
    for edition in (CodeBuddyCloudHosted, CodeBuddySelfHosted):
        with pytest.raises(DomainError):
            runner.runner_check_code_buddy_endpoint(old, edition, endpoint)
        runner.runner_check_code_buddy_endpoint(current, edition, endpoint)


@pytest.mark.parametrize(
    ("version", "want"),
    [
        ("", False),
        ("dev", False),
        ("0.1.0", False),
        ("0.1.9", False),
        ("0.2.0", True),
        ("v0.2.0", True),
        ("0.2", True),
        ("0.10.0", True),
        ("1.0.0", True),
    ],
)
def test_runner_supports_work_branch_sync(version, want):
    assert runner.runner_supports_work_branch_sync(Runner(runner_version=version)) is want


@pytest.mark.parametrize(
    ("version", "want"),
    [
        ("", False),
        ("dev", False),
        ("0.9.9", False),
        ("0.10.0", False),
        ("0.10.1", True),
        ("v0.10.1", True),
        ("0.11.0", True),
    ],
)
def test_runner_supports_conversation_cli(version, want):
    assert runner.runner_supports_conversation_cli(Runner(runner_version=version)) is want


@pytest.mark.parametrize(
    ("version", "want"),
    [("0.12.2", False), ("0.12.3", True), ("0.13.0", True)],
)
def test_runner_supports_conversation_sop_workspace(version, want):
    assert runner.runner_supports_conversation_sop_workspace(Runner(runner_version=version)) is want


@pytest.mark.parametrize(
    ("version", "want"),
    [
        ("", False),
        ("dev", False),
        ("0.13.0", False),
        ("0.13.1", True),
        ("v0.13.1", True),
        ("0.14.0", True),
    ],
)
def test_runner_supports_evolution_replay_disable_browser(version, want):
    assert runner.runner_supports_evolution_replay_disable_browser(Runner(runner_version=version)) is want


@pytest.mark.parametrize(
    ("version", "want"),
    [
        ("", False),
        ("dev", False),
        ("0.9.0", False),
        ("0.9.1", True),
        ("0.10.0", True),
        ("1.0.0", True),
    ],
)
def test_runner_supports_create_new_work_branch(version, want):
    assert runner.runner_supports_create_new_work_branch(Runner(runner_version=version)) is want


@pytest.mark.parametrize(
    ("version", "want"),
    [
        ("", False),
        ("dev", False),
        ("0.6.0", False),
        ("0.6.99", False),
        ("0.7.0", True),
        ("v0.7.0", True),
        ("0.7", True),
        ("0.10.0", True),
        ("1.0.0", True),
    ],
)
def test_runner_supports_existing_work_branch(version, want):
    assert runner.runner_supports_existing_work_branch(Runner(runner_version=version)) is want


def test_public_runner_repository_scrubs_credentials_only():
    source = RunnerRepository(
        repository_id="repo-1",
        name="app",
        clone_url="https://user:s3cret@github.com/acme/app.git",
        ref="main",
        work_branch="feature/x",
        git_token="token",
        use_ssh=True,
        dir="app",
    )
    got = runner.public_runner_repository(source)
    assert got.git_token == ""
    assert got.clone_url == "https://github.com/acme/app.git"
    assert got.repository_id == "repo-1"
    assert got.use_ssh is True
    assert source.git_token == "token"
    assert source.clone_url == "https://user:s3cret@github.com/acme/app.git"


@pytest.mark.parametrize(
    ("status", "version", "ok"),
    [
        (RunnerStatusOnline, "0.8.0", True),
        (RunnerStatusOnline, "v0.9.2", True),
        (RunnerStatusOnline, "0.7.9", False),
        (RunnerStatusOnline, "dev", False),
        (RunnerStatusOffline, "0.9.2", False),
    ],
)
def test_runner_default_selection_blocker(status, version, ok):
    got = runner.runner_default_selection_blocker(Runner(status=status, runner_version=version))
    assert (got == "") is ok


@pytest.mark.parametrize(
    ("version", "want"),
    [("0.6.0", False), ("0.6.1", False), ("0.7.0", False), ("0.7.1", True), ("0.8.0", True)],
)
def test_workspace_owner_preparation_requires_new_runner_version(version, want):
    assert runner.runner_supports_workspace_owner_preparation(Runner(runner_version=version)) is want


def test_public_runner_strips_session_material():
    r = Runner(id="r1", session_token_hash="hash", status=RunnerStatusOnline)
    got = runner.public_runners([r])
    assert got[0].session_token_hash == ""
    assert got[0].id == "r1"
    assert r.session_token_hash == "hash"


def test_runner_runtime_selection_from_domain_cases():
    r = Runner(
        runtimes=[
            RunnerRuntime(provider="x", status=RuntimeStatusOnline, auth_mode=RuntimeAuthPersonal),
            RunnerRuntime(provider="off", status=RuntimeStatusDisabled),
        ]
    )
    assert runner.runner_supports_provider(r, "X")
    assert not runner.runner_supports_provider(r, "off")
    assert not runner.runner_supports_provider(r, "")
    assert runner.runner_runtime_auth_mode(r, "x") == RuntimeAuthPersonal
    assert runner.runner_runtime_auth_mode(r, "codebuddy") == RuntimeAuthPersonal


def test_runner_misc_helpers():
    assert runner.runner_runtime_supports_cli_update(RunnerRuntime(capabilities=[RuntimeCapabilityManagedUpdate]))
    assert not runner.runner_runtime_supports_cli_update(RunnerRuntime())
    assert runner.runner_shared_with_project(
        Runner(owner_user_id=7, shared_project_ids=["p1"]), "p1"
    )
    assert not runner.runner_shared_with_project(Runner(owner_user_id=0, shared_project_ids=["p1"]), "p1")
    assert runner.runner_runtime_auth_mode_for_user(
        Runner(owner_user_id=7, runtimes=[RunnerRuntime(provider="codex", auth_mode=RuntimeAuthLocal)]),
        "codex",
        8,
    ) == RuntimeAuthPersonal
    inv = RunnerInvocation(
        repository=RunnerRepository(clone_url="git@a:b.git", use_ssh=True),
    )
    assert runner.runner_invocation_git_ssh_remotes(inv) == ["git@a:b.git"]
    assert runner.runner_invocation_git_ssh_remotes(None) == []
    creds = {"http://h": "v", "https://h2": "v2"}
    old = Runner(runner_version="0.12.3")
    assert runner.runner_filter_git_http_credentials(old, creds) == {"https://h2": "v2"}
    new = Runner(runner_version="0.12.4")
    assert runner.runner_filter_git_http_credentials(new, creds) == creds
    with pytest.raises(DomainError):
        runner.runner_validate_privileged_sandbox_version(
            Runner(runner_version="0.13.1"), SandboxProfile(privileged=True)
        )
    runner.runner_validate_privileged_sandbox_version(
        Runner(runner_version="0.13.2"), SandboxProfile(privileged=True)
    )


def test_safe_workspace_rel_path():
    for good in ("a", "a/b.txt", "dir/file-1"):
        assert runner.safe_workspace_rel_path(good), good
    for bad in ("", "/abs", "a\\b", "a/../b", "../a", ".", "..", "a//b", "./a"):
        assert not runner.safe_workspace_rel_path(bad), bad


def test_runner_workspace_request_operations():
    assert runner_workspace.runner_workspace_request_reads_git(RunnerWorkspaceRequest(operation="info"))
    assert runner_workspace.runner_workspace_request_reads_git(RunnerWorkspaceRequest(operation="file", ref="HEAD"))
    assert not runner_workspace.runner_workspace_request_reads_git(RunnerWorkspaceRequest(operation="file"))
    assert runner_workspace.runner_workspace_request_is_file_operation(RunnerWorkspaceRequest(operation="tree"))
    assert not runner_workspace.runner_workspace_request_is_file_operation(RunnerWorkspaceRequest(operation="diff"))
    assert runner_workspace.runner_workspace_request_is_browser_preview(
        RunnerWorkspaceRequest(operation="browser", browser=BrowserRequest(operation="http"))
    )
    assert not runner_workspace.runner_workspace_request_is_browser_preview(
        RunnerWorkspaceRequest(operation="browser", browser=BrowserRequest(operation="snapshot"))
    )
    assert runner_workspace.runner_workspace_request_cancel_with_caller(
        RunnerWorkspaceRequest(operation="browser", browser=BrowserRequest(operation="file"))
    )
    assert runner_workspace.is_cancelable_runner_workspace_operation("preview_service")
    assert not runner_workspace.is_cancelable_runner_workspace_operation("diff")
    assert runner_workspace.is_workspace_checkpoint_transfer_operation("checkpoint_upload")
    assert not runner_workspace.is_workspace_checkpoint_transfer_operation("checkpoint_status")


def test_frozen_native_sandbox_carries_legacy_environment_variables():
    for driver in ("native", "seatbelt", "bwrap", "docker", "local"):
        raw = {
            "profile": {"driver": driver, "environment": {"HTTPS_PROXY": "inline"}},
            "environment": {
                "id": "tools",
                "variables": {
                    "JAVA_HOME": "/opt/java",
                    "HTTPS_PROXY": "legacy",
                    "PATH": "old-path",
                    "BIN": "${PREFIX}/bin",
                    "LIB": "$AGENTFLOW_ENVIRONMENT_ROOT/lib",
                },
                "installScript": "old script",
            },
        }
        spec = RunnerSandboxSpec.from_wire(raw)
        want = {"HTTPS_PROXY": "inline"}
        if driver in ("native", "seatbelt", "bwrap"):
            want["JAVA_HOME"] = "/opt/java"
        assert spec.profile.environment == want


def test_sandbox_migration_workflow_legacy_profile():
    wf = WorkflowDefinition.from_wire(
        {
            "id": "legacy",
            "nodes": [
                {"id": "a", "sandboxProfileId": "test-native"},
                {"id": "b", "sandboxProfileId": "test-native"},
            ],
        }
    )
    assert wf.sandbox_profile_id == "test-native"
    with pytest.raises(ValueError, match="conflicting legacy node sandbox profiles"):
        WorkflowDefinition.from_wire(
            {
                "id": "legacy",
                "nodes": [
                    {"id": "a", "sandboxProfileId": "test-native"},
                    {"id": "b", "sandboxProfileId": "container"},
                ],
            }
        )


def test_node_answer_hint_copy():
    assert node_answer_hint("wecom", "single") == "回答方式：发送「回答：你的答案」，或引用本条消息回复。答案会提交给这个节点，节点按流程继续。"
    assert node_answer_hint("dingtalk", "group") == "回答方式：@我 发送「回答：你的答案」。答案会提交给这个节点，节点按流程继续。"
    assert node_answer_hint("wecom", "group", locale.ENGLISH) == (
        "Mention the bot and send “Answer: your answer” or reply to this message. The node will continue with your answer."
    )
    assert node_answer_hint("dingtalk", "single", locale.ENGLISH) == (
        "Send “Answer: your answer”. The node will continue with your answer."
    )
    assert GitHTTPExecutionCredential is not None