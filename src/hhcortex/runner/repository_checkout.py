"""Repository checkout preparation and clean refresh."""

from __future__ import annotations

import os
import shutil
import tempfile

from hhcortex.domain.models import RunnerRepository


async def checkout_repository_for_preparation(ctx, workspace: str, repository: RunnerRepository, refresh: bool = False) -> None:
    from hhcortex.gitwork import checkouts as gw_checkouts
    from hhcortex.gitwork import git as gw_git
    from hhcortex.gitwork import workbranch, workspace_exec
    from hhcortex.runtime import git_isolation

    if repository.require_existing_work_branch and not (repository.work_branch or "").strip():
        raise RuntimeError("继续已有分支时必须指定工作分支")
    if repository.create_new_work_branch and repository.require_existing_work_branch:
        raise RuntimeError("工作分支不能既继续已有分支又新建")
    if repository.preserve_checkout:
        if not workspace_exec.has_workspace_executor(ctx):
            raise RuntimeError("shared checkout preparation requires the LOOP sandbox")
        existing = await gw_checkouts.ExistingSOPCheckout(ctx, workspace, repository.clone_url or "")
        if existing and not repository.require_existing_work_branch:
            await git_isolation.restore_legacy_project_agent_config(ctx, workspace)
            if repository.create_new_work_branch:
                from .daemon import repository_git_context

                repo_ctx = repository_git_context(ctx, repository)
                _, created = await gw_git.RevParse(repo_ctx, workspace, "refs/heads/" + (repository.work_branch or ""))
                if not created:
                    await workbranch.require_new_remote_work_branch(repo_ctx, workspace, repository.work_branch or "")
            await gw_checkouts.ContinueSOPCheckout(ctx, workspace, repository.work_branch or "")
            return
    git_dir = os.path.join(workspace, ".git")
    try:
        info = os.lstat(git_dir)
    except FileNotFoundError:
        from .daemon import clone_repository

        await clone_repository(ctx, workspace, repository)
        return
    except OSError:
        raise
    import stat as stat_mod

    if not stat_mod.S_ISDIR(info.st_mode):
        raise RuntimeError("repository .git is not a real directory")
    await git_isolation.restore_legacy_project_agent_config(ctx, workspace)
    head, ok = await gw_git.RevParse(ctx, workspace, "HEAD")
    if not ok:
        await remove_incomplete_clone(ctx, workspace)
        from .daemon import clone_repository

        await clone_repository(ctx, workspace, repository)
        return
    if repository.require_existing_work_branch:
        from .daemon import checkout_existing_repository_branch

        await checkout_existing_repository_branch(ctx, workspace, repository)
        return
    if repository.create_new_work_branch:
        from .daemon import checkout_created_repository_branch

        await checkout_created_repository_branch(ctx, workspace, repository)
        return
    ref, branch = (repository.ref or "").strip(), (repository.work_branch or "").strip()
    if ref and branch and branch != ref:
        from .daemon import checkout_generated_repository_branch, repository_git_context

        repo_ctx = repository_git_context(ctx, repository)
        _, created = await gw_git.RevParse(repo_ctx, workspace, "refs/heads/" + branch)
        if not created:
            base, _ = await gw_git.RevParse(repo_ctx, workspace, "refs/remotes/origin/" + ref)
            if head == base:
                await checkout_generated_repository_branch(repo_ctx, workspace, branch, True)
                return
    if refresh:
        await refresh_clean_repository(ctx, workspace, repository)
    return


async def remove_incomplete_clone(ctx, workspace: str) -> None:
    from hhcortex.gitwork import git as gw_git

    try:
        names = os.listdir(workspace)
    except OSError:
        raise
    for name in names:
        if name != ".git":
            raise RuntimeError(
                f"repository checkout is incomplete but contains files; preserving workspace {workspace}"
            )
    for name in ("index", "agentflow-baseline"):
        try:
            os.lstat(os.path.join(workspace, ".git", name))
            exists = True
        except FileNotFoundError:
            exists = False
        if exists:
            raise RuntimeError(
                f"repository checkout is incomplete but has {name}; preserving workspace {workspace}"
            )
    try:
        refs = await gw_git.C(ctx, workspace, "for-each-ref", "--format=%(objectname)")
    except Exception as exc:
        raise RuntimeError(
            f"repository checkout is incomplete but refs cannot be safely discarded; preserving workspace {workspace}"
        ) from exc
    if (refs or "").strip() != "":
        raise RuntimeError(
            f"repository checkout is incomplete but refs cannot be safely discarded; preserving workspace {workspace}"
        )
    git_dir = os.path.join(workspace, ".git")
    if os.path.islink(git_dir):
        raise RuntimeError("repository .git is not a real directory")
    shutil.rmtree(git_dir)


async def repository_can_refresh(ctx, workspace: str, repository: RunnerRepository) -> tuple[bool, BaseException | None]:
    from hhcortex.gitwork import git as gw_git

    try:
        status = await gw_git.C(
            ctx,
            workspace,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignored=matching",
        )
    except Exception as exc:
        return False, exc
    if status != "":
        return False, None
    head, ok = await gw_git.RevParse(ctx, workspace, "HEAD")
    if not ok:
        return False, RuntimeError("resolve repository HEAD before refreshing")
    baseline = ""
    baseline_path = os.path.join(workspace, ".git", "agentflow-baseline")
    try:
        info = os.lstat(baseline_path)
    except FileNotFoundError:
        ref = (repository.ref or "").strip()
        if ref:
            baseline, _ = await gw_git.RevParse(ctx, workspace, "refs/remotes/origin/" + ref)
    except OSError as exc:
        return False, exc
    else:
        import stat as stat_mod

        if not stat_mod.S_ISREG(info.st_mode):
            return False, RuntimeError("repository baseline is not a regular file")
        if os.path.islink(os.path.join(workspace, ".git")):
            return False, RuntimeError("repository baseline is not a regular file")
        try:
            with open(baseline_path, "rb") as handle:
                baseline = handle.read().decode("utf-8", errors="replace").strip()
        except OSError as exc:
            return False, exc
    if baseline == "" or head != baseline:
        return False, None
    try:
        refs = await gw_git.C(ctx, workspace, "for-each-ref", "--format=%(objectname)", "refs/stash")
    except Exception as exc:
        return False, exc
    if refs != "":
        return False, None
    try:
        commits = await gw_git.C(ctx, workspace, "rev-list", "--max-count=1", "--branches", "--not", baseline)
        return commits == "", None
    except Exception as exc:
        return False, exc


async def refresh_clean_repository(ctx, workspace: str, repository: RunnerRepository) -> None:
    from .daemon import clone_repository

    clean, err = await repository_can_refresh(ctx, workspace, repository)
    if err is not None or not clean:
        if err is not None:
            raise err
        return
    parent = os.path.dirname(os.path.abspath(workspace))
    replacement = tempfile.mkdtemp(prefix=".agentflow-checkout-", dir=parent)
    try:
        try:
            await clone_repository(ctx, replacement, repository)
        except Exception:
            raise
        clean, err = await repository_can_refresh(ctx, workspace, repository)
        if err is not None:
            raise err
        if not clean:
            return
        replace_checkout_contents(workspace, replacement)
    finally:
        shutil.rmtree(replacement, ignore_errors=True)
    return


def _move_entries(src: str, dst: str) -> BaseException | None:
    try:
        names = os.listdir(src)
    except OSError as exc:
        return exc
    for name in names:
        try:
            os.rename(os.path.join(src, name), os.path.join(dst, name))
        except OSError as exc:
            return exc
    return None


def replace_checkout_contents(workspace: str, replacement: str) -> None:
    parent = os.path.dirname(os.path.abspath(workspace))
    backup = tempfile.mkdtemp(prefix=".agentflow-checkout-backup-", dir=parent)
    err = _move_entries(workspace, backup)
    if err is not None:
        rollback = _move_entries(backup, workspace)
        if rollback is not None:
            raise RuntimeError(
                f"checkout refresh failed; original files retained at {backup}: {err}; {rollback}"
            )
        shutil.rmtree(backup, ignore_errors=True)
        raise err
    err = _move_entries(replacement, workspace)
    if err is not None:
        rollback = _move_entries(workspace, replacement)
        rollback2 = _move_entries(backup, workspace)
        problems = [p for p in (err, rollback, rollback2) if p is not None]
        if rollback is not None or rollback2 is not None:
            raise RuntimeError(
                f"checkout refresh failed; original files retained at {backup}: "
                + "; ".join(str(p) for p in problems)
            )
        shutil.rmtree(backup, ignore_errors=True)
        raise err
    shutil.rmtree(backup, ignore_errors=True)


__all__ = [
    "checkout_repository_for_preparation",
    "refresh_clean_repository",
    "remove_incomplete_clone",
    "replace_checkout_contents",
    "repository_can_refresh",
]