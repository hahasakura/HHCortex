"""Integration merge helpers."""

from __future__ import annotations

from typing import Any

from .exclude import IsSOPDeliverableOrControlFile, PatchExcludeBasenames, is_sop_deliverable_or_control_file  # noqa: F401
from .git import C, FetchBranchHistory, fetch_branch_history


async def ensure_identity(ctx: Any, workspace: str) -> None:
    try:
        name = await C(ctx, workspace, "config", "user.name")
    except Exception:
        name = ""
    if name.strip() == "":
        try:
            await C(ctx, workspace, "config", "user.name", "HHCortex")
        except Exception:
            pass
    try:
        email = await C(ctx, workspace, "config", "user.email")
    except Exception:
        email = ""
    if email.strip() == "":
        try:
            await C(ctx, workspace, "config", "user.email", "hhcortex@local")
        except Exception:
            pass


EnsureIdentity = ensure_identity


def labelled(msg: str, label: str) -> str:
    if label:
        return msg + " (" + label + ")"
    return msg


Labelled = labelled


async def merge_latest_integration(
    ctx: Any, w: str, work: str, integrate: str, label: str
) -> list[str]:
    work, integrate = (work or "").strip(), (integrate or "").strip()
    try:
        branch = await C(ctx, w, "branch", "--show-current")
    except Exception:
        branch = ""
    if branch.strip() != work:
        await C(ctx, w, "checkout", work)
    conflicts = await resolve_excluded_merge_conflicts(ctx, w)
    if conflicts:
        return conflicts
    try:
        await C(ctx, w, "rev-parse", "--verify", "MERGE_HEAD")
    except Exception:
        pass
    else:
        try:
            await C(ctx, w, "add", "-A")
        except Exception:
            pass
        await drop_sop_deliverables_from_index(ctx, w)
        await commit_staged(ctx, w, labelled("HHCortex: resolve integration conflicts", label))
    try:
        status = await C(ctx, w, "status", "--porcelain")
    except Exception:
        status = ""
    if status.strip() != "":
        try:
            await C(ctx, w, "add", "-A")
        except Exception:
            pass
        await drop_sop_deliverables_from_index(ctx, w)
        await commit_staged(ctx, w, labelled("HHCortex: save scheduled LOOP work", label))
    await FetchBranchHistory(ctx, w, integrate)
    merge_msg = labelled("HHCortex: merge latest " + integrate, label)
    try:
        await C(ctx, w, "merge", "--no-edit", "-m", merge_msg, "origin/" + integrate)
    except Exception as err:
        try:
            await C(ctx, w, "rev-parse", "--verify", "MERGE_HEAD")
        except Exception:
            raise err from None
        conflicts = await finish_merge_after_excluded_conflicts(ctx, w, merge_msg)
        if conflicts:
            return conflicts
        try:
            await C(ctx, w, "rev-parse", "--verify", "MERGE_HEAD")
        except Exception:
            pass
        else:
            return await unmerged_files(ctx, w)
        leftover = await unmerged_files(ctx, w)
        if leftover:
            return leftover
    await drop_sop_deliverables_from_index(ctx, w)
    await commit_staged(ctx, w, labelled("HHCortex: drop LOOP deliverables", label))
    return []


MergeLatestIntegration = merge_latest_integration


async def merge_latest_remote_branch(ctx: Any, w: str, branch: str) -> list[str]:
    branch = (branch or "").strip()
    if branch == "":
        return []
    await FetchBranchHistory(ctx, w, branch)
    merge_msg = "HHCortex: merge latest " + branch
    try:
        await C(ctx, w, "merge", "--no-edit", "-m", merge_msg, "origin/" + branch)
    except Exception as err:
        try:
            await C(ctx, w, "rev-parse", "--verify", "MERGE_HEAD")
        except Exception:
            raise err from None
        conflicts = await finish_merge_after_excluded_conflicts(ctx, w, merge_msg)
        if conflicts:
            return conflicts
        leftover = await unmerged_files(ctx, w)
        if leftover:
            return leftover
        try:
            await C(ctx, w, "rev-parse", "--verify", "MERGE_HEAD")
        except Exception:
            pass
        else:
            return await unmerged_files(ctx, w)
    return []


MergeLatestRemoteBranch = merge_latest_remote_branch


async def resolve_excluded_merge_conflicts(ctx: Any, w: str) -> list[str]:
    for path in await unmerged_files(ctx, w):
        if is_sop_deliverable_or_control_file(path):
            try:
                await C(ctx, w, "rm", "-f", "--", path)
            except Exception:
                pass
    return await unmerged_files(ctx, w)


ResolveExcludedMergeConflicts = resolve_excluded_merge_conflicts


async def finish_merge_after_excluded_conflicts(ctx: Any, w: str, msg: str) -> list[str]:
    remaining = await resolve_excluded_merge_conflicts(ctx, w)
    if remaining:
        return remaining
    try:
        await C(ctx, w, "rev-parse", "--verify", "MERGE_HEAD")
    except Exception:
        return []
    await drop_sop_deliverables_from_index(ctx, w)
    await commit_staged(ctx, w, msg)
    return []


FinishMergeAfterExcludedConflicts = finish_merge_after_excluded_conflicts


async def unmerged_files(ctx: Any, w: str) -> list[str]:
    try:
        out = await C(ctx, w, "diff", "--name-only", "--diff-filter=U")
    except Exception:
        out = ""
    files: list[str] = []
    for x in out.split("\n"):
        value = x.strip()
        if value != "":
            files.append(value)
    return files


UnmergedFiles = unmerged_files


async def drop_sop_deliverables_from_index(ctx: Any, w: str) -> None:
    names = sorted(PatchExcludeBasenames)
    for name in names:
        try:
            await C(ctx, w, "rm", "-f", "--cached", "--ignore-unmatch", "--", name)
        except Exception:
            pass


DropSOPDeliverablesFromIndex = drop_sop_deliverables_from_index


async def commit_staged(ctx: Any, w: str, msg: str) -> None:
    try:
        await C(ctx, w, "diff", "--cached", "--quiet")
    except Exception:
        pass
    else:
        return
    await C(ctx, w, "commit", "-m", msg, "--quiet")


CommitStaged = commit_staged

# keep import for callers expecting the lowercase name
fetch_branch_history = fetch_branch_history  # noqa: PLW0127
