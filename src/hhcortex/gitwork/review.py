"""Read-only review diff between a checkout baseline and committed HEAD."""

from __future__ import annotations

import asyncio
import os
import shutil
from dataclasses import dataclass
from typing import Any

from .checkouts import checkout_argv
from .exclude import ExcludePathspecs
from .patch import MAX_PATCH_BYTES, is_object_id
from .review_objects import review_snapshot
from .util import env_to_map, from_slash, is_local_path
from .worktree_metadata import (
    BASELINE_NAME,
    WorkspaceMetadataError,
    WorkspaceRoot,
    read_metadata_file,
    workspace_checkout_metadata,
)

REVIEW_GLOB_EXCLUDES = (
    "**/.agentflow/**",
    "**/.ssh/**",
    "**/.gnupg/**",
    "**/.env",
    "**/.env.*",
    "**/.netrc",
    "**/.npmrc",
    "**/.git-credentials",
    "**/.pypirc",
    "**/.dockercfg",
    "**/id_rsa",
    "**/id_ed25519",
    "**/mcporter.json",
)


@dataclass
class ReviewDiff:
    repository: str = ""
    diff: str = ""
    truncated: bool = False
    problem: str = ""

    @property
    def Repository(self) -> str:
        return self.repository

    @property
    def Diff(self) -> str:
        return self.diff

    @property
    def Truncated(self) -> bool:
        return self.truncated

    @property
    def Problem(self) -> str:
        return self.problem

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"repository": self.repository}
        if self.diff:
            data["diff"] = self.diff
        if self.truncated:
            data["truncated"] = self.truncated
        if self.problem:
            data["problem"] = self.problem
        return data


async def workspace_review_diff(
    ctx: Any, root: str, repositories: list[Any]
) -> list[ReviewDiff]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    results: list[ReviewDiff] = []
    try:
        absolute = os.path.abspath(root)
    except OSError:
        return results
    if not os.path.isdir(absolute):
        return results
    workspace = WorkspaceRoot(absolute)
    remaining = MAX_PATCH_BYTES
    for repository in repositories:
        workspace_dir = getattr(repository, "workspace_dir", "") or ""
        path = from_slash(workspace_dir) if workspace_dir else "."
        result = ReviewDiff(repository=getattr(repository, "name", ""))
        if remaining == 0:
            result.truncated = True
        else:
            left = deadline - loop.time()
            if left <= 0:
                result.problem = "diff_unavailable"
            else:
                try:
                    async with asyncio.timeout(left):
                        diff, truncated, problem = await read_review_diff(
                            ctx, workspace, path, remaining
                        )
                except TimeoutError:
                    diff, truncated, problem = "", False, "diff_unavailable"
                if not path:
                    path = "."
                result.diff, result.truncated, result.problem = diff, truncated, problem
                remaining -= len(diff.encode("utf-8"))
        results.append(result)
    return results


WorkspaceReviewDiff = workspace_review_diff


async def read_review_diff(
    ctx: Any, workspace: WorkspaceRoot, path: str, limit: int
) -> tuple[str, bool, str]:
    if not is_local_path(path):
        return "", False, "checkout_unavailable"
    try:
        metadata = workspace_checkout_metadata(workspace, path)
    except Exception:
        return "", False, "checkout_unavailable"
    try:
        sha = review_baseline(workspace, metadata.dir)
    except Exception:
        return "", False, "baseline_unavailable"
    try:
        snapshot, head = await review_snapshot(ctx, workspace, metadata, sha)
    except Exception:
        return "", False, "diff_unavailable"
    try:
        args = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--ignore-submodules=all",
            "--no-renames",
            sha,
            head,
            "--",
            ".",
            *ExcludePathspecs,
        ]
        for pattern in REVIEW_GLOB_EXCLUDES:
            args.append(":(exclude,glob,icase)" + pattern)
        argv = checkout_argv(snapshot, snapshot, args)
        env: dict[str, str] = {
            key: value for key, value in os.environ.items() if not key.startswith("GIT_")
        }
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_ATTR_NOSYSTEM": "1",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_NO_REPLACE_OBJECTS": "1",
            }
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=snapshot,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return "", False, "diff_unavailable"
        chunks = bytearray()
        read_error = False
        try:
            assert proc.stdout is not None
            while len(chunks) <= limit:
                need = limit + 1 - len(chunks)
                chunk = await proc.stdout.read(min(65536, need))
                if not chunk:
                    break
                chunks.extend(chunk)
            if len(chunks) > limit:
                try:
                    proc.kill()
                except OSError:
                    pass
                await proc.wait()
                return bytes(chunks[:limit]).decode("utf-8", errors="ignore"), True, ""
            await proc.wait()
        except Exception:
            read_error = True
            try:
                proc.kill()
            except OSError:
                pass
        if proc.returncode != 0 or read_error:
            return "", False, "diff_unavailable"
        return bytes(chunks).decode("utf-8", errors="ignore"), False, ""
    finally:
        shutil.rmtree(snapshot, ignore_errors=True)


ReadReviewDiff = read_review_diff


def review_baseline(workspace: WorkspaceRoot, git_dir: str) -> str:
    raw = read_metadata_file(workspace, os.path.join(git_dir, BASELINE_NAME), 80)
    sha = raw.strip()
    if not is_object_id(sha):
        raise WorkspaceMetadataError("invalid baseline")
    return sha


ReviewBaseline = review_baseline
reviewBaseline = review_baseline

_ = env_to_map