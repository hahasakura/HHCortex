"""Repository patch inventory and baseline recording."""

from __future__ import annotations

import os
import sys
import threading
from dataclasses import dataclass
from typing import Any

from .exclude import ExcludePathspecs, unquote_ls_files_path
from .util import filepath_to_slash, go_quote
from .workspace_exec import RunWorkspaceCommand, WorkspaceCommand
from .worktree_metadata import (
    BASELINE_NAME,
    linked_worktree_git_args,
    open_checkout_workspace,
    workspace_checkout_metadata,
)

MAX_PATCH_BYTES = 1 << 20
MaxPatchBytes = MAX_PATCH_BYTES


@dataclass
class PatchFileSummary:
    path: str = ""
    status: str = "M"
    added: int = 0
    deleted: int = 0
    binary: bool = False
    rename_from: str = ""

    @property
    def Path(self) -> str:
        return self.path

    @property
    def Status(self) -> str:
        return self.status

    @property
    def Added(self) -> int:
        return self.added

    @property
    def Deleted(self) -> int:
        return self.deleted

    @property
    def Binary(self) -> bool:
        return self.binary

    @property
    def RenameFrom(self) -> str:
        return self.rename_from


def baseline_path(workspace: str) -> str:
    return os.path.join(workspace, ".git", BASELINE_NAME)


BaselinePath = baseline_path


async def record_baseline(workspace: str, base_branch: str) -> None:
    await record_baseline_context(None, workspace, base_branch)


RecordBaseline = record_baseline


async def record_baseline_context(ctx: Any, workspace: str, base_branch: str) -> None:
    root, checkout = open_checkout_workspace(ctx, workspace)
    metadata = workspace_checkout_metadata(root, checkout)
    path = os.path.join(metadata.dir, BASELINE_NAME)
    try:
        info = root.lstat(path)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise OSError(f"{exc}") from exc
    if info is not None:
        import stat as statmod

        if not statmod.S_ISREG(info.st_mode):
            raise ValueError("repository baseline is not a regular file")
        return
    git_args: list[str] = []
    if metadata.common != "":
        git_args = linked_worktree_git_args(checkout, metadata)
    try:
        sha = await resolve_baseline_sha(ctx, workspace, base_branch, *git_args)
    except Exception as exc:
        raise ValueError(f"resolve repository baseline: {exc}") from exc
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = root.open_file(path, flags, 0o600)
    except FileExistsError:
        try:
            info = root.lstat(path)
        except OSError:
            info = None
        if info is not None:
            import stat as statmod

            if statmod.S_ISREG(info.st_mode):
                return
        raise ValueError(f"record repository baseline: file exists: {path}") from None
    except OSError as exc:
        raise ValueError(f"record repository baseline: {exc}") from exc
    try:
        os.write(fd, sha.encode("utf-8"))
    except OSError as exc:
        os.close(fd)
        raise ValueError(f"record repository baseline: {exc}") from exc
    os.close(fd)


RecordBaselineContext = record_baseline_context


async def resolve_baseline_sha(
    ctx: Any, workspace: str, base_branch: str, *git_args: str
) -> str:
    refs: list[str] = []
    ref = (base_branch or "").strip()
    if ref != "":
        refs.append("origin/" + ref)
    refs.extend(["origin/master", "origin/main", "HEAD"])
    last_error: Exception | None = None
    for candidate in refs:
        try:
            return await resolve_commit_sha(ctx, workspace, candidate, *git_args)
        except Exception as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


ResolveBaselineSHA = resolve_baseline_sha


async def resolve_commit_sha(ctx: Any, workspace: str, ref: str, *git_args: str) -> str:
    if "\r" in ref or "\n" in ref:
        raise ValueError(f"invalid ref {go_quote(ref)}")
    args = [*git_args, "cat-file", "--batch-check=%(objectname)"]
    try:
        out = await RunWorkspaceCommand(
            ctx,
            workspace,
            WorkspaceCommand(args=args, stdin=(ref + "^{commit}\n").encode("utf-8")),
        )
    except Exception as exc:
        text = ""
        output = getattr(exc, "output", "") or str(exc)
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        text = str(output).strip()
        raise ValueError(f"{exc}: {text}") from exc
    sha = (out or "").strip()
    if not is_object_id(sha):
        raise ValueError(f"resolve {ref}: {sha}")
    return sha


ResolveCommitSHA = resolve_commit_sha


async def patch_inventory(workspace: str) -> bytes | None:
    return await patch_inventory_context(None, workspace)


PatchInventory = patch_inventory


async def patch_inventory_context(ctx: Any, workspace: str) -> bytes | None:
    from .workspace_inspection import open_workspace_inspection

    release = lock_patch_workspace(workspace)
    try:
        try:
            inspection = await open_workspace_inspection(ctx, workspace)
        except FileNotFoundError:
            return None
        try:
            sha = inspection.baseline()
        except FileNotFoundError:
            return None
        if sha == "":
            return None
        if not is_object_id(sha):
            raise ValueError("invalid repository baseline")
        sha = await nearest_patch_baseline(inspection, sha)
        await inspection.stage_untracked()
        name_status = await diff_against_baseline(inspection, sha, "--name-status")
        numstat = await diff_against_baseline(inspection, sha, "--numstat")
        if name_status.strip() == b"" and numstat.strip() == b"":
            return None
        summary = render_patch_inventory(parse_name_status_numstat(name_status, numstat)).encode("utf-8")
        if summary.strip() == b"":
            return None
        if len(summary) > MAX_PATCH_BYTES:
            raise ValueError(f"repository-patch exceeds {MAX_PATCH_BYTES} bytes")
        return summary
    finally:
        release()


PatchInventoryContext = patch_inventory_context


async def diff_against_baseline(inspection: Any, sha: str, *extra: str) -> bytes:
    args = ["diff", *extra, sha, "--", ".", *ExcludePathspecs]
    try:
        return await inspection.git(None, *args)
    except Exception as exc:
        if getattr(exc, "returncode", None) != 1:
            raise ValueError(f"git diff baseline: {exc}") from exc
        out = getattr(exc, "output", b"") or b""
        if isinstance(out, str):
            out = out.encode("utf-8", errors="replace")
        return out


DiffAgainstBaseline = diff_against_baseline


async def _rev_list_count(inspection: Any, from_ref: str, to_ref: str) -> tuple[int, bool]:
    from_ref, to_ref = from_ref.strip(), to_ref.strip()
    if not is_object_id(from_ref) or not is_object_id(to_ref):
        return 0, False
    try:
        out = await inspection.git(None, "rev-list", "--count", from_ref + ".." + to_ref)
    except Exception:
        return 0, False
    try:
        return int(out.decode("utf-8", errors="replace").strip()), True
    except ValueError:
        return 0, False


async def nearest_patch_baseline(inspection: Any, recorded: str) -> str:
    try:
        head_out = await inspection.git(None, "rev-parse", "HEAD")
    except Exception:
        return recorded
    head = head_out.decode("utf-8", errors="replace").strip()
    best = recorded.strip()
    best_count, best_ok = await _rev_list_count(inspection, best, head)
    if not best_ok:
        best_count = sys.maxsize
    try:
        refs_out = await inspection.git(
            None, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/remotes/origin"
        )
    except Exception:
        return best
    refs = refs_out.decode("utf-8", errors="replace")
    for line in refs.split("\n"):
        entry = line.strip()
        sha, sep, name = entry.partition(" ")
        if not sep or not is_object_id(sha) or sha == head:
            continue
        if name.casefold() == "origin/head":
            continue
        try:
            await inspection.git(None, "merge-base", "--is-ancestor", sha, head)
        except Exception:
            continue
        count, ok = await _rev_list_count(inspection, sha, head)
        if not ok:
            continue
        if count < best_count:
            best, best_count = sha, count
    if best == "":
        return recorded
    return best


NearestPatchBaseline = nearest_patch_baseline


def render_patch_inventory(files: list[PatchFileSummary]) -> str:
    added = sum(f.added for f in files)
    deleted = sum(f.deleted for f in files)
    lines = [
        "repository-patch summary",
        "full unified diff is not stored; read the workspace with git status / git diff",
        f"files {len(files)}  +{added}/-{deleted}",
    ]
    if len(files) == 0:
        return "\n".join(lines).strip()
    lines.append("")
    max_files = 400
    for index, item in enumerate(files):
        if index == max_files:
            lines.append(f"… and {len(files) - max_files} more files")
            break
        path = item.path
        if item.rename_from != "":
            path = item.rename_from + " -> " + item.path
        if item.binary:
            lines.append(f"{item.status}\t{path}\tbinary")
            continue
        lines.append(f"{item.status}\t{path}\t+{item.added}/-{item.deleted}")
    return "\n".join(lines).strip()


RenderPatchInventory = render_patch_inventory


def _decode_text(value: bytes | str) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _patch_summary_for(files: dict[str, PatchFileSummary], raw_path: str) -> PatchFileSummary | None:
    path = filepath_to_slash(unquote_ls_files_path(raw_path))
    if path == "":
        return None
    summary = files.get(path)
    if summary is None:
        summary = PatchFileSummary(path=path, status="M")
        files[path] = summary
    return summary


def _parse_name_status_line(line: str) -> tuple[str, str, str, bool]:
    line = line.rstrip("\r")
    if line.strip() == "":
        return "", "", "", False
    parts = line.split("\t")
    if len(parts) < 2 or parts[0] == "":
        return "", "", "", False
    status = parts[0][0]
    path = parts[-1]
    from_path = ""
    if status in ("R", "C") and len(parts) >= 3:
        from_path = filepath_to_slash(unquote_ls_files_path(parts[1]))
        path = parts[2]
    return path, status, from_path, True


def _parse_numstat_line(line: str) -> tuple[str, int, int, bool, bool]:
    parts = line.rstrip("\r").split("\t")
    if len(parts) < 3:
        return "", 0, 0, False, False
    path = parts[-1]
    if parts[0] == "-" or parts[1] == "-":
        return path, 0, 0, True, True
    try:
        added = int(parts[0])
    except ValueError:
        added = 0
    try:
        deleted = int(parts[1])
    except ValueError:
        deleted = 0
    return path, added, deleted, False, True


def parse_name_status_numstat(name_status: bytes | str, numstat: bytes | str) -> list[PatchFileSummary]:
    files: dict[str, PatchFileSummary] = {}
    for line in _decode_text(name_status).split("\n"):
        path, status, from_path, ok = _parse_name_status_line(line)
        if not ok:
            continue
        summary = _patch_summary_for(files, path)
        if summary is not None:
            summary.status = status
            summary.rename_from = from_path
    for line in _decode_text(numstat).split("\n"):
        path, added, deleted, binary, ok = _parse_numstat_line(line)
        if not ok:
            continue
        summary = _patch_summary_for(files, path)
        if summary is None:
            continue
        if binary:
            summary.binary = True
            if summary.status == "M":
                summary.status = "B"
            continue
        summary.added, summary.deleted = added, deleted
    return sorted(files.values(), key=lambda item: item.path)


ParseNameStatusNumstat = parse_name_status_numstat

_PATCH_LOCKS: dict[str, threading.Lock] = {}
_PATCH_LOCKS_GUARD = threading.Lock()


def lock_patch_workspace(workspace: str) -> Any:
    key = os.path.normpath(workspace)
    try:
        key = os.path.abspath(key)
    except OSError:
        pass
    with _PATCH_LOCKS_GUARD:
        lock = _PATCH_LOCKS.setdefault(key, threading.Lock())
    lock.acquire()

    def release() -> None:
        lock.release()

    return release


LockPatchWorkspace = lock_patch_workspace


def is_object_id(value: str) -> bool:
    if len(value) not in (40, 64):
        return False
    return all(ch in "0123456789abcdef" for ch in value)


IsObjectID = is_object_id
