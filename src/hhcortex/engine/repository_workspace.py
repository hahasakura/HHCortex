"""Repository checkout preparation for local and shared workspaces."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import shutil
import subprocess
import time

from hhcortex.domain.constants import DefaultWorkBranchPrefix

from .git_auth import (
    apply_workspace_git_auth,
    apply_workspace_git_identity,
    clone_remote_for_git,
    with_repository_git,
)


def _gitw():
    from hhcortex import gitwork

    return gitwork


def normalize_repositories(repositories) -> list:
    seen: set[str] = set()
    out = []
    for rc in repositories or []:
        ident = getattr(rc, "repository_id", "") or ""
        if ident.strip() == "" or ident in seen:
            continue
        seen.add(ident)
        out.append(rc)
    return out


normalizeRepositories = normalize_repositories


def repository_workspace_path(workspace: str, rc) -> str:
    directory = (getattr(rc, "workspace_dir", "") or "").strip()
    if directory != "":
        return os.path.join(workspace, directory.replace("/", os.sep))
    return workspace


repositoryWorkspacePath = repository_workspace_path


def repository_workspace_dirs(workspace: str, repositories) -> list[str]:
    repos = list(repositories or [])
    if len(repos) == 0:
        return [workspace]
    return [repository_workspace_path(workspace, rc) for rc in repos]


repositoryWorkspaceDirs = repository_workspace_dirs


def repository_checkout_remote(repository) -> str:
    clone_url = (getattr(repository, "clone_url", "") or "").strip()
    if clone_url != "":
        return clone_url
    return (getattr(repository, "local_path", "") or "").strip()


repositoryCheckoutRemote = repository_checkout_remote


def repository_base_branch(repository) -> str:
    branch = (getattr(repository, "base_branch", "") or "").strip()
    if branch != "":
        return branch
    branch = (getattr(repository, "default_branch", "") or "").strip()
    if branch != "":
        return branch
    return "master"


repositoryBaseBranch = repository_base_branch


def existing_development_branch(repository) -> bool:
    branch = (getattr(repository, "work_branch", "") or "").strip()
    if branch == "" or getattr(repository, "align_only", False):
        return False
    for shared in (
        getattr(repository, "base_branch", ""),
        getattr(repository, "default_branch", ""),
        getattr(repository, "integrate_branch", ""),
        "master",
        "main",
    ):
        if branch == (shared or "").strip():
            return False
    return True


existingDevelopmentBranch = existing_development_branch


def should_shallow_clone(repository) -> bool:
    return (
        not getattr(repository, "read_only", False)
        and not getattr(repository, "require_existing_work_branch", False)
        and existing_development_branch(repository)
    )


shouldShallowClone = should_shallow_clone


async def _ensure_identity(ctx, workspace: str) -> None:
    from hhcortex.gitwork.integrate import ensure_identity

    try:
        await ensure_identity(ctx, workspace)
    except Exception:
        pass


async def _should_seed_integrate_branch(repository, base_branch: str) -> bool:
    integrate = (getattr(repository, "integrate_branch", "") or "").strip()
    return integrate != "" and integrate == (base_branch or "").strip()


async def _publish_integrate_branch(ctx, workspace: str, branch: str) -> None:
    from hhcortex.gitwork.git import c as git_c

    await _ensure_identity(ctx, workspace)
    await git_c(ctx, workspace, "checkout", "-B", branch)
    await git_c(ctx, workspace, "push", "-u", "origin", branch)


async def prepare_repositories(ctx, workspace: str, repositories, preserve_checkout: bool = False) -> None:
    gitw = _gitw()
    ctx = gitw.with_workspace_checkout_root(ctx, workspace)
    prepare = prepare_repository
    if preserve_checkout:
        if not gitw.has_workspace_executor(ctx):
            raise RuntimeError("shared checkout preparation requires the LOOP sandbox")
        prepare = prepare_shared_repository
    try:
        from hhcortex.runtime.git_isolation import restore_legacy_workspace_agent_config

        await restore_legacy_workspace_agent_config(ctx, workspace, repositories)
    except ImportError:
        pass
    for rc in repositories or []:
        directory = repository_workspace_path(workspace, rc)
        try:
            await prepare(ctx, directory, rc)
        except Exception as err:
            raise RuntimeError(f"repository {getattr(rc, 'name', '')}: {err}") from err


prepareRepositories = prepare_repositories


async def prepare_shared_repository(ctx, directory: str, repository) -> None:
    from hhcortex.gitwork.checkouts import continue_sop_checkout, existing_sop_checkout
    from hhcortex.gitwork.patch import record_baseline_context

    existing = await existing_sop_checkout(ctx, directory, repository_checkout_remote(repository))
    if existing:
        try:
            from hhcortex.runtime.git_isolation import restore_legacy_project_agent_config

            await restore_legacy_project_agent_config(ctx, directory)
        except ImportError:
            pass
    if not existing or getattr(repository, "require_existing_work_branch", False):
        await prepare_repository(ctx, directory, repository)
        return
    ctx = with_repository_git(ctx, repository)
    await apply_workspace_git_auth(ctx, directory)
    await apply_workspace_git_identity(ctx, directory)
    if getattr(repository, "create_new_work_branch", False):
        _, created = await git_rev_parse(ctx, directory, "refs/heads/" + repository.work_branch)
        if not created:
            from hhcortex.gitwork.workbranch import require_new_remote_work_branch

            await require_new_remote_work_branch(ctx, directory, repository.work_branch)
    await continue_sop_checkout(ctx, directory, repository.work_branch)
    await record_baseline_context(ctx, directory, repository_base_branch(repository))


prepareSharedRepository = prepare_shared_repository


async def prepare_repository(ctx, workspace: str, repository) -> None:
    if (getattr(repository, "repository_id", "") or "") == "":
        return
    ctx = with_repository_git(ctx, repository)
    if getattr(repository, "require_existing_work_branch", False) and not existing_development_branch(repository):
        raise RuntimeError(
            "continuing an existing branch requires a development branch distinct from the main and integration branches"
        )
    if getattr(repository, "create_new_work_branch", False):
        if getattr(repository, "require_existing_work_branch", False):
            raise RuntimeError("a work branch cannot both continue an existing branch and be newly created")
        if not existing_development_branch(repository):
            raise RuntimeError(
                "creating a work branch requires a development branch name distinct from the main and integration branches"
            )
    try:
        os.makedirs(workspace, mode=0o755, exist_ok=True)
    except OSError as err:
        raise RuntimeError(f"create repository directory: {err}") from err
    if os.path.exists(os.path.join(workspace, ".git")):
        await resume_repository(ctx, workspace, repository)
        return
    local_path = (getattr(repository, "local_path", "") or "").strip()
    clone_url = (getattr(repository, "clone_url", "") or "").strip()
    local_is_dir = False
    local_is_git = False
    if local_path != "":
        if not os.path.isdir(local_path):
            if clone_url == "":
                raise RuntimeError(f"localPath is not a readable directory: {local_path}")
            local_path = ""
        else:
            local_is_dir = True
            local_is_git = os.path.exists(os.path.join(local_path, ".git"))
    if local_is_dir and not local_is_git and clone_url == "":
        await prepare_local_snapshot_repository(ctx, workspace, local_path, repository)
        return
    remote = clone_url or local_path
    if remote == "":
        raise RuntimeError("repository has neither localPath nor cloneUrl")
    gitw = _gitw()
    try:
        gitw.validate_remote_url(remote, True)
    except Exception as err:
        raise RuntimeError(f"git clone: {err}") from err
    base_branch = repository_base_branch(repository)
    options = gitw.CloneOptions(single_branch=True, shallow=should_shallow_clone(repository))

    async def clone(branch: str, use_reference: bool) -> None:
        if use_reference:
            cloned, err = await clone_from_repository_cache(ctx, workspace, repository, branch, options)
            if err is not None:
                raise err
            if cloned:
                return
        args = ["--no-hardlinks", "--branch", branch]
        watch = clone_watch(repository)
        if use_reference and local_is_git and clone_url != "" and local_path != clone_url:
            args.extend(["--reference", local_path, "--dissociate"])
            watch.stall = 0.0
        args.extend(["--", clone_remote_for_git(ctx, remote), "."])
        try:
            await gitw.watch_clone(ctx, workspace, watch, options, *args)
        except Exception as err:
            raise RuntimeError(f"git clone: {err}") from err

    def reset(path: str) -> None:
        reset_clone_destination(path)

    reset_fn = (lambda path: None) if live_docker_sandbox(workspace) else reset
    try:
        reset_fn(workspace)
        try:
            await clone(base_branch, True)
        except Exception as err:
            procwatch = _procwatch()
            if procwatch.stopped(err) or _ctx_cancelled(ctx):
                raise
            if gitw.uses_ssh(ctx) and not local_is_git:
                raise
            try:
                reset_fn(workspace)
            except Exception as clear_err:
                raise clear_err from err
            try:
                await clone(base_branch, False)
            except Exception as retry_err:
                if gitw.uses_ssh(ctx):
                    raise retry_err from err
                seeded, seed_err = await seed_empty_repository(
                    ctx,
                    workspace,
                    clone_remote_for_git(ctx, remote),
                    getattr(repository, "default_branch", ""),
                    base_branch,
                    reset_fn,
                )
                if seeded:
                    if seed_err is not None:
                        raise seed_err
                elif not await _should_seed_integrate_branch(repository, base_branch):
                    raise err
                else:
                    reset_fn(workspace)
                    seed = (getattr(repository, "default_branch", "") or "").strip() or "master"
                    try:
                        await clone(seed, False)
                    except Exception:
                        raise err from None
                    try:
                        await _publish_integrate_branch(ctx, workspace, base_branch)
                    except Exception as pub:
                        reset_fn(workspace)
                        try:
                            await clone(base_branch, False)
                        except Exception:
                            raise RuntimeError(f"create integration branch {base_branch}: {pub}") from pub
        await apply_workspace_git_auth(ctx, workspace)
        await apply_workspace_git_identity(ctx, workspace)
        if clone_url != "":
            try:
                await git_c(ctx, workspace, "remote", "set-url", "--", "origin", clone_url)
            except Exception as err:
                raise RuntimeError(f"set origin url: {err}") from err
        await gitw.track_remote_branches(ctx, workspace)
        _, exists = await git_rev_parse(ctx, workspace, "refs/remotes/origin/" + base_branch)
        if not exists:
            try:
                await gitw.fetch_branch(ctx, workspace, base_branch)
            except Exception as err:
                raise RuntimeError(f"refresh base branch {base_branch}: {err}") from err
        try:
            await git_c(ctx, workspace, "checkout", "--force", "-B", "agentflow-base", "origin/" + base_branch)
        except Exception as err:
            raise RuntimeError(f"checkout base branch {base_branch}: {err}") from err
        if getattr(repository, "work_branch", "") != "":
            await fetch_repository_work_branch(ctx, workspace, repository, options.shallow)
            if getattr(repository, "require_existing_work_branch", False):
                await checkout_continued_work_branch(ctx, workspace, repository.work_branch)
            elif getattr(repository, "create_new_work_branch", False):
                await checkout_new_work_branch(ctx, workspace, repository.work_branch)
            else:
                await checkout_work_branch(ctx, workspace, repository.work_branch, base_branch, True)
        await gitw.record_baseline_context(ctx, workspace, base_branch)
    except Exception:
        raise


prepareRepository = prepare_repository


async def prepare_local_snapshot_repository(ctx, workspace: str, local_path: str, repository) -> None:
    if getattr(repository, "require_existing_work_branch", False):
        raise RuntimeError(
            f'cannot continue branch "{getattr(repository, "work_branch", "")}": local source is not a Git repository'
        )
    base = (getattr(repository, "base_branch", "") or "").strip()
    default_branch = (getattr(repository, "default_branch", "") or "").strip()
    legacy_default = default_branch == "" and base in ("master", "main")
    if base != "" and base != default_branch and not legacy_default:
        raise RuntimeError(f'cannot check out base branch "{base}": local source is not a Git repository')
    src = os.path.normpath(local_path) + os.sep + "."
    proc = await asyncio.create_subprocess_exec(
        "cp", "-a", src, workspace, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        detail = (out or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"copy local source: exit status {proc.returncode}: {detail}")
    commands = (
        ("init", "-b", "agentflow-base"),
        ("config", "user.email", "hhcortex@local"),
        ("config", "user.name", "HHCortex"),
        ("add", "-A"),
        ("commit", "-m", "HHCortex baseline", "--quiet"),
    )
    for args in commands:
        try:
            await git_c(ctx, workspace, *args)
        except Exception as err:
            raise RuntimeError(f"snapshot local source: {err}") from err
    await apply_workspace_git_identity(ctx, workspace)
    await _gitw().record_baseline_context(ctx, workspace, "")


prepareLocalSnapshotRepository = prepare_local_snapshot_repository


async def seed_empty_repository(
    ctx, workspace: str, remote: str, default_branch: str, base_branch: str, reset
) -> tuple[bool, Exception | None]:
    try:
        heads = await run_git(ctx, workspace, "ls-remote", "--heads", "--", remote)
    except Exception:
        return False, None
    if (heads or "").strip() != "":
        return False, None
    try:
        reset(workspace)
    except Exception as err:
        return True, err
    first = (default_branch or "").strip() or "master"
    for args in (
        ("init", "-q", "."),
        ("symbolic-ref", "HEAD", "refs/heads/" + first),
        ("remote", "add", "--", "origin", remote),
    ):
        try:
            await run_git(ctx, workspace, *args)
        except Exception as err:
            return True, RuntimeError(f"initialize empty repository: {err}")
    await _ensure_identity(ctx, workspace)
    try:
        await git_c(ctx, workspace, "commit", "-q", "--allow-empty", "-m", "Initialize repository")
    except Exception as err:
        return True, RuntimeError(f"initialize empty repository: {err}")
    branches = [first]
    if base_branch != first:
        try:
            await git_c(ctx, workspace, "branch", base_branch)
        except Exception as err:
            return True, RuntimeError(f"initialize empty repository: {err}")
        branches.append(base_branch)
    for branch in branches:
        try:
            await git_c(ctx, workspace, "push", "-u", "origin", branch)
        except Exception as err:
            return True, RuntimeError(f"publish {branch} to the empty repository: {err}")
    return True, None


seedEmptyRepository = seed_empty_repository


def live_docker_sandbox(workspace: str) -> bool:
    workspace = os.path.normpath(workspace) if workspace else ""
    if workspace in ("", "."):
        return False
    name = "agentflow-" + os.path.basename(workspace)
    try:
        from hhcortex.runtime.container_command import resolve_container_argv

        result = subprocess.run(
            resolve_container_argv(["docker", "inspect", name]),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, RuntimeError):
        return False
    return result.returncode == 0


liveDockerSandbox = live_docker_sandbox


def reset_clone_destination(workspace: str) -> None:
    if not os.path.exists(workspace):
        try:
            os.makedirs(workspace, mode=0o700, exist_ok=True)
        except OSError as err:
            raise RuntimeError(f"create workspace: {err}") from err
        return
    if not os.path.isdir(workspace):
        raise RuntimeError(f"workspace is not a directory: {workspace}")
    for entry in os.scandir(workspace):
        try:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.remove(entry.path)
        except OSError as err:
            raise RuntimeError(f"clear workspace {entry.name}: {err}") from err


resetCloneDestination = reset_clone_destination


async def resume_repository(ctx, workspace: str, repository) -> None:
    gitw = _gitw()
    await apply_workspace_git_auth(ctx, workspace)
    await apply_workspace_git_identity(ctx, workspace)
    origin = (getattr(repository, "clone_url", "") or "").strip()
    if origin != "":
        try:
            gitw.validate_remote_url(origin, True)
        except Exception as err:
            raise RuntimeError(f"set origin url: {err}") from err
        try:
            await git_c(ctx, workspace, "remote", "set-url", "--", "origin", origin)
        except Exception:
            pass
    base_branch = repository_base_branch(repository)
    work_branch = getattr(repository, "work_branch", "") or ""
    if (getattr(repository, "integrate_branch", "") or "") != "" and work_branch != "":
        try:
            branch = await git_c(ctx, workspace, "branch", "--show-current")
        except Exception:
            branch = ""
        if (branch or "").strip() == work_branch:
            try:
                await git_c(ctx, workspace, "rev-parse", "--verify", "MERGE_HEAD")
                await gitw.record_baseline_context(ctx, workspace, base_branch)
                return
            except Exception:
                pass
    has_origin = True
    try:
        await git_c(ctx, workspace, "remote", "get-url", "origin")
    except Exception:
        has_origin = False
    if has_origin:
        try:
            await git_c(ctx, workspace, "fetch", "--prune", "origin", base_branch)
        except Exception:
            try:
                await git_c(ctx, workspace, "fetch", "--prune", "origin")
            except Exception as fallback:
                if gitw.uses_ssh(ctx):
                    raise RuntimeError(f"git fetch: {fallback}") from fallback
        if work_branch != "":
            shallow = await gitw.is_shallow_repository(ctx, workspace)
            if shallow:
                await gitw.track_remote_branches(ctx, workspace)
            _, branch_exists = await git_rev_parse(ctx, workspace, "refs/heads/" + work_branch.strip())
            await fetch_repository_work_branch(ctx, workspace, repository, shallow and not branch_exists)
    elif getattr(repository, "require_existing_work_branch", False):
        raise RuntimeError(f'cannot continue branch "{work_branch}": workspace has no origin remote')
    if work_branch != "":
        if getattr(repository, "require_existing_work_branch", False):
            await checkout_continued_work_branch(ctx, workspace, work_branch)
        elif getattr(repository, "create_new_work_branch", False):
            _, created = await git_rev_parse(ctx, workspace, "refs/heads/" + work_branch.strip())
            if created:
                await git_c(ctx, workspace, "checkout", "--quiet", work_branch)
            else:
                await checkout_new_work_branch(ctx, workspace, work_branch)
        else:
            await checkout_work_branch(ctx, workspace, work_branch, base_branch, False)
    await gitw.record_baseline_context(ctx, workspace, base_branch)


resumeRepository = resume_repository


async def checkout_continued_work_branch(ctx, workspace: str, branch: str) -> None:
    remote_ref = "refs/remotes/origin/" + branch
    _, ok = await git_rev_parse(ctx, workspace, remote_ref)
    if not ok:
        raise RuntimeError(f'existing work branch "{branch}" is unavailable')
    try:
        current = await git_c(ctx, workspace, "branch", "--show-current")
    except Exception:
        current = ""
    if (current or "").strip() != branch:
        args = ["checkout", branch]
        _, local = await git_rev_parse(ctx, workspace, "refs/heads/" + branch)
        if not local:
            try:
                await git_c(ctx, workspace, "config", "--add", "remote.origin.fetch", "+refs/heads/" + branch + ":" + remote_ref)
            except Exception as err:
                raise RuntimeError(f"configure existing work branch tracking: {err}") from err
            args = ["checkout", "-b", branch, "--track", remote_ref]
        try:
            await git_c(ctx, workspace, *args)
        except Exception as err:
            raise RuntimeError(f"checkout existing work branch {branch}: {err}") from err
    try:
        status = await git_c(ctx, workspace, "status", "--porcelain")
    except Exception as err:
        raise err
    if (status or "").strip() != "":
        return
    try:
        await git_c(ctx, workspace, "merge", "--ff-only", remote_ref)
    except Exception:
        pass


checkoutContinuedWorkBranch = checkout_continued_work_branch


async def checkout_new_work_branch(ctx, workspace: str, work_branch: str) -> None:
    from hhcortex.gitwork.workbranch import require_new_remote_work_branch

    work_branch = (work_branch or "").strip()
    if work_branch == "":
        raise RuntimeError("creating a work branch requires its name")
    _, ok = await git_rev_parse(ctx, workspace, "refs/heads/" + work_branch)
    if ok:
        raise RuntimeError(f"本地已存在分支 {work_branch}，不能按新建分支处理")
    await require_new_remote_work_branch(ctx, workspace, work_branch)
    await create_work_branch_from_base(ctx, workspace, work_branch)


checkoutNewWorkBranch = checkout_new_work_branch


async def fetch_repository_work_branch(ctx, workspace: str, repository, shallow_clone: bool) -> None:
    gitw = _gitw()
    branch = (getattr(repository, "work_branch", "") or "").strip()
    if getattr(repository, "create_new_work_branch", False) or branch == "":
        return
    if getattr(repository, "require_existing_work_branch", False):
        try:
            await gitw.fetch_branch_history(ctx, workspace, branch)
        except Exception as err:
            raise RuntimeError(f"继续开发的分支 \"{branch}\" 不存在或无法读取，请确认已有分支名称和权限：{err}") from err
    elif shallow_clone:
        try:
            await gitw.fetch_work_branch_history_if_exists(ctx, workspace, branch)
        except Exception as err:
            raise RuntimeError(f"无法读取远端工作分支 \"{branch}\"：{err}") from err
    else:
        try:
            await gitw.fetch_branch(ctx, workspace, branch)
        except Exception:
            pass


fetchRepositoryWorkBranch = fetch_repository_work_branch


async def git_rev_parse(ctx, workspace: str, ref: str) -> tuple[str, bool]:
    return await _gitw().rev_parse(ctx, workspace, ref)


gitRevParse = git_rev_parse


async def is_work_branch_namesake_of_base(ctx, workspace: str, local_sha: str, base_branch: str) -> bool:
    refs = ["agentflow-base", "origin/" + base_branch]
    if base_branch != "master":
        refs.append("origin/master")
    if base_branch != "main":
        refs.append("origin/main")
    for ref in refs:
        sha, ok = await git_rev_parse(ctx, workspace, ref)
        if ok and sha == local_sha:
            return True
    return False


isWorkBranchNamesakeOfBase = is_work_branch_namesake_of_base


async def create_work_branch_from_base(ctx, workspace: str, work_branch: str) -> None:
    base = "agentflow-base"
    try:
        await git_c(ctx, workspace, "rev-parse", "--verify", base + "^{commit}")
    except Exception:
        base = "HEAD"
    try:
        await git_c(ctx, workspace, "checkout", "-B", work_branch, base)
    except Exception as err:
        raise RuntimeError(f"create work branch {work_branch}: {err}") from err


createWorkBranchFromBase = create_work_branch_from_base


async def checkout_work_branch(ctx, workspace: str, work_branch: str, base_branch: str, from_fresh_clone: bool) -> None:
    if (work_branch or "") == "":
        return
    if (base_branch or "") == "":
        base_branch = "master"
    origin_ref = "origin/" + work_branch
    origin_sha, origin_ok = await git_rev_parse(ctx, workspace, origin_ref)
    if from_fresh_clone:
        if origin_ok:
            try:
                await git_c(ctx, workspace, "checkout", "--force", "-B", work_branch, origin_ref)
            except Exception as err:
                raise RuntimeError(f"checkout origin/{work_branch}: {err}") from err
            return
        await create_work_branch_from_base(ctx, workspace, work_branch)
        return
    local_sha, local_ok = await git_rev_parse(ctx, workspace, work_branch)
    if local_ok:
        try:
            await git_c(ctx, workspace, "checkout", work_branch)
        except Exception as err:
            raise RuntimeError(f"checkout existing work branch {work_branch}: {err}") from err
        if origin_ok and local_sha != origin_sha:
            if await is_work_branch_namesake_of_base(ctx, workspace, local_sha, base_branch):
                try:
                    await git_c(ctx, workspace, "checkout", "--force", "-B", work_branch, origin_ref)
                except Exception as err:
                    raise RuntimeError(f"reset namesake work branch {work_branch} to origin: {err}") from err
                return
            try:
                await git_c(ctx, workspace, "merge", "--ff-only", origin_ref)
            except Exception:
                pass
        return
    if origin_ok:
        try:
            await git_c(ctx, workspace, "checkout", "-B", work_branch, origin_ref)
        except Exception as err:
            raise RuntimeError(f"checkout origin/{work_branch}: {err}") from err
        return
    await create_work_branch_from_base(ctx, workspace, work_branch)


checkoutWorkBranch = checkout_work_branch


def clone_watch(repository):
    from hhcortex import procwatch
    from hhcortex.gitwork.clone import CloneOptions  # noqa: F401
    from hhcortex.gitwork.git import CLONE_STALL_ENV, CLONE_TIMEOUT_ENV

    name = (getattr(repository, "name", "") or "").strip()
    if name == "":
        name = getattr(repository, "repository_id", "") or ""
    return procwatch.Options(
        stage="clone",
        label="克隆仓库 " + name,
        stall=procwatch.duration_env(CLONE_STALL_ENV, 300.0),
        stall_env=CLONE_STALL_ENV,
        timeout=procwatch.duration_env(CLONE_TIMEOUT_ENV, 0.0),
        timeout_env=CLONE_TIMEOUT_ENV,
    )


cloneWatch = clone_watch


async def run_git(ctx, workspace: str, *args) -> str:
    return await _gitw().run(ctx, workspace, *args)


runGit = run_git


async def git_c(ctx, workspace: str, *args) -> str:
    return await _gitw().c(ctx, workspace, *args)


gitC = git_c


def persistent_sandbox_id(run) -> str:
    return run.id


persistentSandboxID = persistent_sandbox_id


async def workspace_has_repo_work(workspace: str, checkout: str) -> bool:
    gitw = _gitw()
    ctx = gitw.with_workspace_checkout_root(None, workspace)
    return await gitw.workspace_has_repo_work(ctx, checkout)


workspaceHasRepoWork = workspace_has_repo_work


def default_work_branch(issue_number: int, issue_id: str, now) -> str:
    branch_owner = "fix"
    if issue_number > 0:
        branch_owner = f"fix-issue-{issue_number}"
    elif issue_id:
        from hhcortex.domain.workflow import safe_git_ref_segment

        branch_owner = "fix-" + safe_git_ref_segment(issue_id)
    local_now = now.astimezone() if isinstance(now, dt.datetime) and now.tzinfo is not None else now
    branch = DefaultWorkBranchPrefix + branch_owner + "-" + local_now.strftime("%Y%m%d-%H%M")
    if issue_number <= 0 and not issue_id:
        branch += "-" + work_branch_nonce()
    return branch


defaultWorkBranch = default_work_branch


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value <= 0:
        return "0"
    out = ""
    while value:
        value, rem = divmod(value, 36)
        out = digits[rem] + out
    return out


def work_branch_nonce() -> str:
    try:
        return os.urandom(3).hex()
    except OSError:
        return _base36(time.time_ns() % (1 << 24))


workBranchNonce = work_branch_nonce


def _ctx_cancelled(ctx) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


def _procwatch():
    from hhcortex import procwatch

    return procwatch


def _load_clone_cache():
    from .repository_cache import clone_from_repository_cache

    return clone_from_repository_cache


async def clone_from_repository_cache(ctx, workspace, repository, branch, options):
    fn = _load_clone_cache()
    return await fn(ctx, workspace, repository, branch, options)


class RepositoryWorkspaceMixin:
    pass


__all__ = [
    "RepositoryWorkspaceMixin",
    "checkoutContinuedWorkBranch",
    "checkoutNewWorkBranch",
    "checkoutWorkBranch",
    "checkout_continued_work_branch",
    "checkout_new_work_branch",
    "checkout_work_branch",
    "cloneWatch",
    "clone_from_repository_cache",
    "clone_watch",
    "createWorkBranchFromBase",
    "create_work_branch_from_base",
    "defaultWorkBranch",
    "default_work_branch",
    "existingDevelopmentBranch",
    "existing_development_branch",
    "fetchRepositoryWorkBranch",
    "fetch_repository_work_branch",
    "gitC",
    "gitRevParse",
    "git_c",
    "git_rev_parse",
    "isWorkBranchNamesakeOfBase",
    "is_work_branch_namesake_of_base",
    "liveDockerSandbox",
    "live_docker_sandbox",
    "normalizeRepositories",
    "normalize_repositories",
    "persistentSandboxID",
    "persistent_sandbox_id",
    "prepareLocalSnapshotRepository",
    "prepareRepositories",
    "prepareRepository",
    "prepareSharedRepository",
    "prepare_local_snapshot_repository",
    "prepare_repositories",
    "prepare_repository",
    "prepare_shared_repository",
    "repositoryBaseBranch",
    "repositoryCheckoutRemote",
    "repositoryWorkspaceDirs",
    "repositoryWorkspacePath",
    "repository_base_branch",
    "repository_checkout_remote",
    "repository_workspace_dirs",
    "repository_workspace_path",
    "resetCloneDestination",
    "reset_clone_destination",
    "resumeRepository",
    "resume_repository",
    "runGit",
    "run_git",
    "seedEmptyRepository",
    "seed_empty_repository",
    "shouldShallowClone",
    "should_shallow_clone",
    "workBranchNonce",
    "work_branch_nonce",
    "workspaceHasRepoWork",
    "workspace_has_repo_work",
]