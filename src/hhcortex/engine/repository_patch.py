"""Repository patch inventory, summarization and application helpers."""

from __future__ import annotations

import asyncio
import os
import tempfile


async def collect_repository_patch(workspace: str, checkout: str) -> bytes | None:
    try:
        from hhcortex.gitwork.patch import patch_inventory_context
        from hhcortex.gitwork.worktree_metadata import with_workspace_checkout_root
    except Exception:
        return None
    ctx = with_workspace_checkout_root(None, workspace)
    return await patch_inventory_context(ctx, checkout)


collectRepositoryPatch = collect_repository_patch


def repository_patch_apply_body(artifact) -> str:
    content = getattr(artifact, "content", "") or ""
    if looks_like_git_diff(content):
        return content
    return ""


repositoryPatchApplyBody = repository_patch_apply_body


def repository_patch_summary(artifact) -> str:
    content = getattr(artifact, "content", "") or ""
    body = content.strip()
    if body != "" and not looks_like_git_diff(body):
        return body
    raw = repository_patch_apply_body(artifact)
    if raw != "":
        return summarize_repository_patch(raw.encode("utf-8"))
    return content.strip()


repositoryPatchSummary = repository_patch_summary


def looks_like_git_diff(patch: str) -> bool:
    s = (patch or "").lstrip("\ufeff \t\r\n")
    return s.startswith("diff --git ") or s.startswith("--- ")


looksLikeGitDiff = looks_like_git_diff


def summarize_repository_patch(diff: bytes | str) -> str:
    try:
        from hhcortex.gitwork.patch import render_patch_inventory
    except Exception:
        return ""
    text = diff.decode("utf-8", errors="replace") if isinstance(diff, bytes) else str(diff or "")
    return render_patch_inventory(parse_unified_diff_files(text))


summarizeRepositoryPatch = summarize_repository_patch


def _summary(path: str, status: str = "M"):
    try:
        from hhcortex.gitwork.patch import PatchFileSummary
    except Exception:
        class PatchFileSummary:  # type: ignore[no-redef]
            def __init__(self) -> None:
                self.path = ""
                self.status = "M"
                self.added = 0
                self.deleted = 0
                self.binary = False
                self.rename_from = ""

    item = PatchFileSummary()
    item.path = path
    item.status = status
    return item


def parse_unified_diff_files(diff: bytes | str):
    text = diff.decode("utf-8", errors="replace") if isinstance(diff, bytes) else str(diff or "")
    files = []
    cur = None

    def flush() -> None:
        nonlocal cur
        if cur is None or cur.path == "":
            cur = None
            return
        if cur.status == "":
            cur.status = "M"
        files.append(cur)
        cur = None

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            flush()
            src, dst = split_git_diff_header(line)
            cur = _summary(dst, "M")
            if dst == "":
                cur.path = src
        elif cur is None:
            continue
        elif line.startswith("new file mode"):
            cur.status = "A"
        elif line.startswith("deleted file mode"):
            cur.status = "D"
        elif line.startswith("rename from "):
            cur.status = "R"
            cur.rename_from = line[len("rename from ") :].strip()
        elif line.startswith("rename to "):
            cur.status = "R"
            cur.path = line[len("rename to ") :].strip()
        elif line.startswith("GIT binary patch") or line.startswith("Binary files "):
            cur.binary = True
            cur.status = "B"
        elif line.startswith("+++ ") or line.startswith("--- "):
            continue
        elif not cur.binary and line.startswith("+"):
            cur.added += 1
        elif not cur.binary and line.startswith("-"):
            cur.deleted += 1
    flush()
    return files


parseUnifiedDiffFiles = parse_unified_diff_files


def split_git_diff_header(line: str) -> tuple[str, str]:
    rest = line.strip()
    rest = rest.removeprefix("diff --git ")
    a = rest.find("a/")
    b = rest.rfind(" b/")
    if a < 0 or b <= a:
        return "", ""
    src = rest[a + 2 : b].strip('"')
    dst = rest[b + 3 :].strip().strip('"')
    return src, dst


splitGitDiffHeader = split_git_diff_header


async def apply_repository_patch(workspace: str, patch: str) -> None:
    if (patch or "").strip() == "" or not looks_like_git_diff(patch):
        return
    fd, path = tempfile.mkstemp(prefix="agentflow-patch-", suffix=".diff", dir=workspace)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(patch)
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            workspace,
            "apply",
            "--whitespace=nowarn",
            path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            detail = (out or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"exit status {proc.returncode}: {detail}")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return


applyRepositoryPatch = apply_repository_patch


class RepositoryPatchMixin:
    pass


__all__ = [
    "RepositoryPatchMixin",
    "applyRepositoryPatch",
    "apply_repository_patch",
    "collectRepositoryPatch",
    "collect_repository_patch",
    "looksLikeGitDiff",
    "looks_like_git_diff",
    "parseUnifiedDiffFiles",
    "parse_unified_diff_files",
    "repositoryPatchApplyBody",
    "repositoryPatchSummary",
    "repository_patch_apply_body",
    "repository_patch_summary",
    "splitGitDiffHeader",
    "split_git_diff_header",
    "summarizeRepositoryPatch",
    "summarize_repository_patch",
]