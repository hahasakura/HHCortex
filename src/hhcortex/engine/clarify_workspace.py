"""Clarify workspace checkout helpers."""

from __future__ import annotations

import os
import shutil

from hhcortex.domain.constants import RepositoryProviderSSH
from hhcortex.runtime.core import RunCredentials

from ._common import repo_call
from .git_auth import apply_workspace_git_auth, clone_remote_for_git, with_run_git_credentials


def _gitw():
    from hhcortex import gitwork

    return gitwork


async def prepare_clarify_workspace(ctx, cache_dir: str, repository, credentials) -> str:
    return await prepare_clarify_workspace_at_branch(ctx, cache_dir, repository, "", credentials)


PrepareClarifyWorkspace = prepare_clarify_workspace


async def prepare_clarify_workspace_at_branch(
    ctx, cache_dir: str, repository, base_branch: str, credentials
) -> str:
    gitw = _gitw()
    clone_url = (getattr(repository, "clone_url", "") or "").strip()
    if clone_url == "":
        raise RuntimeError(f'repository "{getattr(repository, "id", "")}" has no cloneUrl')
    try:
        gitw.validate_remote_url(clone_url, True)
    except Exception as err:
        raise RuntimeError(f'repository "{getattr(repository, "id", "")}": {err}') from err
    base_branch = (base_branch or "").strip()
    if base_branch == "":
        base_branch = (getattr(repository, "default_branch", "") or "").strip()
    if base_branch == "":
        base_branch = "master"
    if getattr(repository, "provider", "") == RepositoryProviderSSH:
        ctx = gitw.with_ssh_remote(ctx, clone_url)
    ctx = with_run_git_credentials(ctx, credentials)
    ctx = gitw.with_http_remote(ctx, clone_url)
    if os.path.exists(os.path.join(cache_dir, ".git")):
        await refresh_clarify_workspace(ctx, cache_dir, clone_url, base_branch)
        return cache_dir
    try:
        os.makedirs(os.path.dirname(cache_dir) or ".", mode=0o700, exist_ok=True)
    except OSError as err:
        raise err
    if os.path.exists(cache_dir):
        shutil.rmtree(cache_dir, ignore_errors=True)
    args = [
        "clone",
        "--no-hardlinks",
        "--single-branch",
        "--depth",
        "1",
        "--branch",
        base_branch,
        "--",
        clone_remote_for_git(ctx, clone_url),
        cache_dir,
    ]
    try:
        await gitw.run(ctx, cache_dir, *args)
    except Exception as err:
        shutil.rmtree(cache_dir, ignore_errors=True)
        raise RuntimeError(f"clone clarify workspace: {err}") from err
    await apply_workspace_git_auth(ctx, cache_dir)
    try:
        await gitw.c(ctx, cache_dir, "remote", "set-url", "--", "origin", clone_url)
    except Exception as err:
        raise RuntimeError(f"set origin url: {err}") from err
    try:
        await gitw.c(ctx, cache_dir, "rev-parse", "--verify", "refs/remotes/origin/" + base_branch + "^{commit}")
    except Exception as err:
        shutil.rmtree(cache_dir, ignore_errors=True)
        raise RuntimeError(f'clarify base branch "{base_branch}" is not a remote branch: {err}') from err
    return cache_dir


PrepareClarifyWorkspaceAtBranch = prepare_clarify_workspace_at_branch


async def refresh_clarify_workspace(ctx, cache_dir: str, clone_url: str, base_branch: str) -> None:
    gitw = _gitw()
    await apply_workspace_git_auth(ctx, cache_dir)
    try:
        await gitw.c(ctx, cache_dir, "remote", "set-url", "--", "origin", clone_url)
    except Exception as err:
        raise RuntimeError(f"set origin url: {err}") from err
    steps = (
        ["fetch", "--prune", "--depth", "1", "origin", "+refs/heads/" + base_branch + ":refs/remotes/origin/" + base_branch],
        ["checkout", "--force", "-B", base_branch, "origin/" + base_branch],
        ["reset", "--hard", "origin/" + base_branch],
    )
    for args in steps:
        try:
            await gitw.c(ctx, cache_dir, *args)
        except Exception as err:
            raise RuntimeError(f"refresh clarify workspace ({' '.join(args)}): {err}") from err


refreshClarifyWorkspace = refresh_clarify_workspace


async def resolve_clarify_git_credentials(store, responsible_user_id: int) -> RunCredentials:
    secrets = await repo_call(
        store, "git_http_credential_secrets", responsible_user_id, domain="users"
    )
    return RunCredentials(git_http_credentials=secrets or {})


ResolveClarifyGitCredentials = resolve_clarify_git_credentials
resolveClarifyGitCredentials = resolve_clarify_git_credentials


class ClarifyWorkspaceMixin:
    pass


__all__ = [
    "ClarifyWorkspaceMixin",
    "PrepareClarifyWorkspace",
    "PrepareClarifyWorkspaceAtBranch",
    "ResolveClarifyGitCredentials",
    "prepare_clarify_workspace",
    "prepare_clarify_workspace_at_branch",
    "refreshClarifyWorkspace",
    "refresh_clarify_workspace",
    "resolveClarifyGitCredentials",
    "resolve_clarify_git_credentials",
]