"""Runner connection model helpers: versions, credentials, task views."""

from __future__ import annotations

import copy
import posixpath
import re

from .assets import resolve_sandbox_driver
from .clone_url import strip_url_credentials
from .constants import (
    RunnerPrivilegedSandboxUpgradeMessage,
    RunnerStatusOnline,
    RunnerVersionAlignBaseline,
    RunnerVersionArtifactTransfer,
    RunnerVersionCLISettings,
    RunnerVersionCodeBuddyBaseURL,
    RunnerVersionCodeBuddyEnterprise,
    RunnerVersionConversationCLI,
    RunnerVersionConversationSOPWorkspace,
    RunnerVersionConversationWorkspace,
    RunnerVersionCreateNewWorkBranch,
    RunnerVersionDefaultSelection,
    RunnerVersionDockerSandboxLimits,
    RunnerVersionEvolutionReplay,
    RunnerVersionExistingWorkBranch,
    RunnerVersionGitHTTP,
    RunnerVersionGitPlainHTTP,
    RunnerVersionGitSSH,
    RunnerVersionIntegrate,
    RunnerVersionPrivilegedSandbox,
    RunnerVersionProjectCredentials,
    RunnerVersionReportedOutputs,
    RunnerVersionSharedPush,
    RunnerVersionWorkBranchSync,
    RunnerVersionWorkspaceOwnerPreparation,
    RunnerVersionWorkspacePreparation,
    RunnerVersionWorkspaceRootSettings,
    RuntimeAuthLocal,
    RuntimeAuthPersonal,
    RuntimeCapabilityManagedUpdate,
    RuntimeCapabilityNativeUpdate,
    RuntimeStatusDisabled,
    SandboxDriverBwrap,
    SandboxDriverSeatbelt,
)
from .models import Runner, RunnerInvocation, RunnerRepository, RunnerRuntime, RunnerTask
from .user import DomainError, codebuddy_uses_enterprise_endpoint, is_agent_cli_kind

_GO_INT_RE = re.compile(r"[+-]?[0-9]+")


def _go_atoi(part: str) -> int | None:
    if not _GO_INT_RE.fullmatch(part):
        return None
    try:
        return int(part, 10)
    except ValueError:
        return None


def _parse_version(value: str) -> list[int] | None:
    trimmed = (value or "").strip().removeprefix("v")
    parts = trimmed.split(".")
    out: list[int] = []
    for part in parts:
        number = _go_atoi(part)
        if number is None:
            return None
        out.append(number)
    return out


def version_at_least(have: str, want: str) -> bool:
    parsed_have = _parse_version(have)
    if parsed_have is None:
        return False
    parsed_want = _parse_version(want) or []
    for i, wv in enumerate(parsed_want):
        hv = parsed_have[i] if i < len(parsed_have) else 0
        if hv != wv:
            return hv > wv
    return True


def supports_runner_login(provider: str) -> bool:
    value = (provider or "").strip().lower()
    return value in ("codex", "claude-code", "agy")


# --- Runner helpers ---


def runner_supports_cli_settings(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionCLISettings)


def runner_supports_conversation_cli(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionConversationCLI)


def runner_supports_native_sandbox(runner: Runner, driver: str) -> bool:
    if not runner.native_sandbox_available:
        return False
    goos = (runner.os or "").strip().lower()
    try:
        resolved = resolve_sandbox_driver(driver, goos)
    except DomainError:
        return False
    return (resolved == SandboxDriverSeatbelt and goos == "darwin") or (
        resolved == SandboxDriverBwrap and goos == "linux"
    )


def runner_supports_conversation_workspace(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionConversationWorkspace)


def runner_default_selection_blocker(runner: Runner) -> str:
    if runner.status != RunnerStatusOnline:
        return "机器离线，不能设为默认执行机器，请先在该机器上启动执行机器服务"
    if not version_at_least(runner.runner_version, RunnerVersionDefaultSelection):
        version = (runner.runner_version or "").strip()
        if version == "":
            version = "未知"
        return f"执行机器版本 {version} 过低，需升级至 {RunnerVersionDefaultSelection} 及以上才能设为默认"
    return ""


def runner_supports_git_ssh(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionGitSSH)


def runner_supports_git_http(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionGitHTTP)


def runner_supports_code_buddy_base_url(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionCodeBuddyBaseURL)


def runner_check_code_buddy_endpoint(runner: Runner, environment: str, base_url: str) -> None:
    if codebuddy_uses_enterprise_endpoint(environment):
        if not version_at_least(runner.runner_version, RunnerVersionCodeBuddyEnterprise):
            raise DomainError(f"执行机器需升级至 {RunnerVersionCodeBuddyEnterprise} 才能使用 CodeBuddy 企业域")
    elif base_url != "" and not runner_supports_code_buddy_base_url(runner):
        raise DomainError(f"执行机器需升级至 {RunnerVersionCodeBuddyBaseURL} 才能使用 CodeBuddy Base URL")


def runner_supports_git_plain_http(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionGitPlainHTTP)


def runner_validate_privileged_sandbox_version(runner: Runner, profile) -> None:
    if profile.privileged and not runner_supports_privileged_sandbox_settings(runner):
        raise DomainError(RunnerPrivilegedSandboxUpgradeMessage)


def runner_supports_privileged_sandbox_settings(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionPrivilegedSandbox)


def runner_supports_workspace_root_settings(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionWorkspaceRootSettings)


def runner_supports_docker_sandbox_limits(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionDockerSandboxLimits)


def runner_filter_git_http_credentials(runner: Runner, credentials: dict | None) -> dict:
    source = credentials or {}
    if runner_supports_git_plain_http(runner):
        return dict(source)
    return {scope: value for scope, value in source.items() if not scope.startswith("http://")}


def runner_supports_project_credentials(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionProjectCredentials)


def runner_supports_artifact_transfer(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionArtifactTransfer)


def runner_supports_evolution_replay_disable_browser(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionEvolutionReplay)


def runner_supports_conversation_sop_workspace(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionConversationSOPWorkspace)


def runner_supports_shared_push(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionSharedPush)


def runner_supports_existing_work_branch(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionExistingWorkBranch)


def runner_supports_create_new_work_branch(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionCreateNewWorkBranch)


def runner_supports_workspace_preparation(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionWorkspacePreparation)


def runner_supports_workspace_owner_preparation(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionWorkspaceOwnerPreparation)


def runner_supports_align_baseline(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionAlignBaseline)


def runner_supports_integrate(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionIntegrate)


def runner_supports_work_branch_sync(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionWorkBranchSync)


def runner_supports_reported_outputs(runner: Runner) -> bool:
    return version_at_least(runner.runner_version, RunnerVersionReportedOutputs)


def runner_supports_provider(runner: Runner, provider: str) -> bool:
    provider = (provider or "").strip()
    if provider == "":
        return False
    return any(
        (rt.provider or "").casefold() == provider.casefold() and rt.status != RuntimeStatusDisabled
        for rt in runner.runtimes
    )


def runner_runtime_auth_mode(runner: Runner, provider: str) -> str:
    if is_agent_cli_kind(provider) and not supports_runner_login(provider):
        return RuntimeAuthPersonal
    trimmed = (provider or "").strip()
    for rt in runner.runtimes:
        if (rt.provider or "").casefold() == trimmed.casefold():
            if rt.auth_mode == RuntimeAuthPersonal:
                return RuntimeAuthPersonal
            if rt.auth_mode == RuntimeAuthLocal:
                return RuntimeAuthLocal
            break
    if trimmed.casefold() == "codebuddy":
        return RuntimeAuthPersonal
    return RuntimeAuthLocal


def runner_runtime_auth_mode_for_user(runner: Runner, provider: str, user_id: int) -> str:
    if runner.owner_user_id > 0 and runner.owner_user_id != user_id and supports_runner_login(provider):
        return RuntimeAuthPersonal
    return runner_runtime_auth_mode(runner, provider)


def runner_runtime_supports_cli_update(runtime: RunnerRuntime) -> bool:
    return any(
        capability in (RuntimeCapabilityManagedUpdate, RuntimeCapabilityNativeUpdate)
        for capability in runtime.capabilities
    )


def public_runner(runner: Runner) -> Runner:
    out = copy.copy(runner)
    out.session_token_hash = ""
    out.session_expires_at = None
    return out


def public_runners(items: list[Runner]) -> list[Runner]:
    return [public_runner(item) for item in items]


def runner_shared_with_project(runner: Runner, project_id: str) -> bool:
    return runner.owner_user_id > 0 and project_id != "" and project_id in runner.shared_project_ids


def runner_invocation_git_ssh_remotes(invocation: RunnerInvocation | None) -> list[str]:
    remotes: list[str] = []
    if invocation is None:
        return remotes
    for repository in invocation.repositories:
        if repository.use_ssh:
            remotes.append(repository.clone_url)
    if not invocation.repositories and invocation.repository is not None and invocation.repository.use_ssh:
        remotes.append(invocation.repository.clone_url)
    return remotes


def public_runner_repository(repository: RunnerRepository) -> RunnerRepository:
    out = copy.copy(repository)
    out.git_token = ""
    out.clone_url = strip_url_credentials(repository.clone_url)
    return out


def public_runner_task(task: RunnerTask) -> RunnerTask:
    out = copy.copy(task)
    out.git_ssh_known_hosts = None
    if out.preview_archive is not None:
        spec = copy.copy(out.preview_archive)
        spec.upload_token = ""
        out.preview_archive = spec
    if out.invocation is None:
        return out
    invocation = copy.copy(out.invocation)
    invocation.code_buddy_api_key = ""
    invocation.code_buddy_base_url = ""
    invocation.code_buddy_internet_environment = ""
    invocation.codex_api_key = ""
    invocation.codex_base_url = ""
    invocation.claude_code_api_key = ""
    invocation.claude_code_base_url = ""
    invocation.agent_cliapi_key = ""
    invocation.agent_cli_base_url = ""
    invocation.agent_cli_protocol = ""
    invocation.agent_cli_models = []
    invocation.git_ssh_user_id = 0
    invocation.git_ssh_keys = {}
    invocation.git_http_user_id = 0
    invocation.git_http_credentials = {}
    if invocation.repository is not None:
        invocation.repository = public_runner_repository(invocation.repository)
    if invocation.repositories:
        invocation.repositories = [public_runner_repository(repo) for repo in invocation.repositories]
    out.invocation = invocation
    return out


def _path_clean(value: str) -> str:
    # POSIX path cleaning semantics without volume handling.
    if value == "":
        return "."
    cleaned = posixpath.normpath(value)
    if cleaned.startswith("//"):
        cleaned = "/" + cleaned.lstrip("/")
    return cleaned


def safe_workspace_rel_path(p: str) -> bool:
    if p == "" or "\\" in p or p.startswith("/"):
        return False
    clean = _path_clean(p)
    return clean == p and clean not in (".", "..") and not clean.startswith("../")


__all__ = [
    "public_runner",
    "public_runner_repository",
    "public_runner_task",
    "public_runners",
    "runner_check_code_buddy_endpoint",
    "runner_default_selection_blocker",
    "runner_filter_git_http_credentials",
    "runner_invocation_git_ssh_remotes",
    "runner_runtime_auth_mode",
    "runner_runtime_auth_mode_for_user",
    "runner_runtime_supports_cli_update",
    "runner_shared_with_project",
    "runner_supports_align_baseline",
    "runner_supports_artifact_transfer",
    "runner_supports_cli_settings",
    "runner_supports_code_buddy_base_url",
    "runner_supports_conversation_cli",
    "runner_supports_conversation_sop_workspace",
    "runner_supports_conversation_workspace",
    "runner_supports_create_new_work_branch",
    "runner_supports_docker_sandbox_limits",
    "runner_supports_evolution_replay_disable_browser",
    "runner_supports_existing_work_branch",
    "runner_supports_git_http",
    "runner_supports_git_plain_http",
    "runner_supports_git_ssh",
    "runner_supports_integrate",
    "runner_supports_native_sandbox",
    "runner_supports_privileged_sandbox_settings",
    "runner_supports_project_credentials",
    "runner_supports_provider",
    "runner_supports_reported_outputs",
    "runner_supports_shared_push",
    "runner_supports_work_branch_sync",
    "runner_supports_workspace_owner_preparation",
    "runner_supports_workspace_preparation",
    "runner_supports_workspace_root_settings",
    "runner_validate_privileged_sandbox_version",
    "safe_workspace_rel_path",
    "supports_runner_login",
    "version_at_least",
]