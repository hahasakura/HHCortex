"""Detection of uncommitted and unpushed workspace work."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from .exclude import ExcludePathspecs
from .patch import (
    PatchFileSummary,
    diff_against_baseline,
    is_object_id,
    lock_patch_workspace,
    parse_name_status_numstat,
)
from .util import GitError


@dataclass
class UndeliveredWork:
    files: list[PatchFileSummary] = field(default_factory=list)
    unpushed_commits: int = 0
    base: str = ""
    base_commit: str = ""
    base_ref: str = ""
    diff: bytes = b""

    @property
    def Files(self) -> list[PatchFileSummary]:
        return self.files

    @property
    def UnpushedCommits(self) -> int:
        return self.unpushed_commits

    @property
    def Base(self) -> str:
        return self.base

    @property
    def BaseCommit(self) -> str:
        return self.base_commit

    @property
    def BaseRef(self) -> str:
        return self.base_ref

    @property
    def Diff(self) -> bytes:
        return self.diff

    def empty(self) -> bool:
        return len(self.files) == 0 and self.unpushed_commits == 0

    Empty = empty


async def detect_undelivered_work(workspace: str) -> UndeliveredWork:
    return await detect_undelivered_work_context(None, workspace)


DetectUndeliveredWork = detect_undelivered_work


async def detect_undelivered_work_context(ctx: Any, workspace: str) -> UndeliveredWork:
    from .workspace_inspection import open_workspace_inspection

    release = lock_patch_workspace(workspace)
    try:
        try:
            inspection = await open_workspace_inspection(ctx, workspace)
        except FileNotFoundError:
            return UndeliveredWork()
        work = UndeliveredWork()
        try:
            await inspection.git(None, "rev-parse", "--verify", "HEAD^{commit}")
            has_head = True
        except Exception:
            has_head = False
        if has_head:
            unpushed = await inspection.git(None, "rev-list", "--count", "HEAD", "--not", "--remotes")
            try:
                work.unpushed_commits = int(unpushed.strip())
            except ValueError:
                work.unpushed_commits = 0
            if work.unpushed_commits > 0:
                work.base, work.base_commit = await delivered_base(inspection)
            else:
                try:
                    head = await inspection.git(None, "rev-parse", "HEAD")
                except Exception:
                    head = b""
                work.base = head.decode("utf-8", errors="replace").strip()
                work.base_commit = work.base
        else:
            work.base = await empty_tree(inspection)
        if work.base == "":
            raise GitError(f"resolve delivered base of {workspace}")
        if work.base_commit != "":
            work.base_ref = await remote_ref_containing(inspection, work.base_commit)
        await inspection.stage_untracked()
        name_status = await diff_against_baseline(inspection, work.base, "--name-status")
        numstat = await diff_against_baseline(inspection, work.base, "--numstat")
        work.files = parse_name_status_numstat(name_status, numstat)
        if work.empty():
            return UndeliveredWork()
        args = ["diff", "--binary", work.base, "--", ".", *ExcludePathspecs]
        try:
            work.diff = await inspection.git(None, *args)
        except Exception as exc:
            raise GitError(f"git diff undelivered work: {exc}") from exc
        return work
    finally:
        release()


DetectUndeliveredWorkContext = detect_undelivered_work_context


async def delivered_base(inspection: Any) -> tuple[str, str]:
    try:
        out = await inspection.git(None, "rev-list", "--boundary", "HEAD", "--not", "--remotes")
    except Exception:
        return "", ""
    boundary: list[str] = []
    for line in out.decode("utf-8", errors="replace").split("\n"):
        value = line.strip()
        if value.startswith("-") and value[1:] != "":
            boundary.append(value[1:])
    if not boundary:
        return await empty_tree(inspection), ""
    if len(boundary) > 1:
        try:
            out = await inspection.git(None, "merge-base", "--independent", *boundary)
            independent = out.decode("utf-8", errors="replace").split()
            if independent:
                boundary = independent
        except Exception:
            pass
    chosen = await preferred_boundary(inspection, boundary)
    return chosen, chosen


DeliveredBase = delivered_base


async def preferred_boundary(inspection: Any, boundary: list[str]) -> str:
    if len(boundary) == 1:
        return boundary[0]
    try:
        upstream = await inspection.git(None, "rev-parse", "--verify", "--quiet", "@{upstream}")
        tip = upstream.decode("utf-8", errors="replace").strip()
        for item in boundary:
            try:
                await inspection.git(None, "merge-base", "--is-ancestor", item, tip)
            except Exception:
                continue
            return item
    except Exception:
        pass
    try:
        out = await inspection.git(None, "rev-list", "--no-walk", *boundary)
        newest = out.decode("utf-8", errors="replace").split()
        if newest:
            return newest[0]
    except Exception:
        pass
    return boundary[0]


PreferredBoundary = preferred_boundary


async def remote_ref_containing(inspection: Any, commit: str) -> str:
    try:
        out = await inspection.git(
            None, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
        )
        upstream = out.decode("utf-8", errors="replace").strip()
        try:
            await inspection.git(None, "merge-base", "--is-ancestor", commit, upstream)
        except Exception:
            pass
        else:
            return upstream
    except Exception:
        pass
    try:
        out = await inspection.git(
            None,
            "for-each-ref",
            "--contains",
            commit,
            "--format=%(refname:short)",
            "refs/remotes",
        )
    except Exception:
        return ""
    for ref in out.decode("utf-8", errors="replace").split():
        if not ref.endswith("/HEAD"):
            return ref
    return ""


RemoteRefContaining = remote_ref_containing


async def empty_tree(inspection: Any) -> str:
    try:
        out = await inspection.git(None, "hash-object", "-t", "tree", os.devnull)
    except Exception:
        return ""
    return out.decode("utf-8", errors="replace").strip()


EmptyTree = empty_tree

_ = is_object_id
